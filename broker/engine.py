"""The engine moves simulated time forward, event by event, and applies the rules at each event.

One step does, in order: finish due jobs -> apply provider events -> schedule -> start jobs on
ready nodes -> reap idle nodes. Every step is committed, so a restart resumes from the last one.
"""
from sqlalchemy import func, select
from sqlalchemy.orm import Session

from . import jobs, reaper
from .catalog import ACTIVE_STATUSES, CANCELLED, FINAL_STATUSES, QUEUED, READY, RUNNING, SUCCEEDED
from .config import Settings
from .models import Job, Node
from .provider import FakeProvider
from .scheduler import Scheduler
from .schemas import JobIn
from .state import get_now, get_state


class Engine:
    def __init__(self, db: Session, settings: Settings):
        self.db, self.settings = db, settings
        self.provider = FakeProvider(db, settings)
        self.scheduler = Scheduler(db, settings, self.provider)

    @property
    def now(self) -> int:
        return get_now(self.db)

    # ---- time -----------------------------------------------------------------------

    def advance_to(self, target: int) -> None:
        """Run every event up to `target`, then set the clock to `target`."""
        while True:
            t = self.next_event_time()
            if t is None or t > target:
                break
            self._step(max(t, self.now))
        if target > self.now:
            get_state(self.db).now = target
            self.db.commit()

    def drain(self) -> None:
        """Run until nothing is left to happen (all jobs done, idle nodes reaped)."""
        while (t := self.next_event_time()) is not None:
            self._step(max(t, self.now))

    def tick(self) -> None:
        """Re-run the rules at the current time (after a submit/cancel/complete)."""
        self._step(self.now)

    def next_event_time(self) -> int | None:
        times = [
            self.provider.next_event_time(),
            self.db.scalar(select(func.min(Job.finish_at)).where(Job.status == RUNNING)),
            reaper.next_reap_time(self.db, self.settings),
        ]
        state = get_state(self.db)
        waiting = self.db.scalar(select(Job.id).where(Job.status == QUEUED, Job.node_id.is_(None)).limit(1))
        if waiting and state.launch_backoff_until > state.now:
            times.append(state.launch_backoff_until)  # retry launching after a capacity outage
        return min((t for t in times if t is not None), default=None)

    # ---- the commands the API offers (submit, cancel) --------------------------------------------------

    def submit(self, req: JobIn) -> tuple[Job, bool]:
        job, created = jobs.create_job(self.db, req, self.now)
        if created:
            self.tick()
        return job, created

    def cancel(self, job: Job) -> None:
        if job.status in FINAL_STATUSES:
            raise jobs.InvalidTransition(f"job is already {job.status}")
        jobs.finish_job(self.db, job, CANCELLED, self.now)
        self.tick()

    # ---- one step ---------------------------------------------------------------------

    def _step(self, t: int) -> None:
        get_state(self.db).now = t
        self._finish_due_jobs(t)
        failed, reclaimed = self.provider.poll(t)
        for node in failed + reclaimed:
            self._release_jobs(node, t, reason=node.end_reason)
        self.scheduler.run_pass(t)
        self._start_reserved_jobs(t)
        reaper.refresh_idle(self.db, t)
        reaper.reap_idle_nodes(self.db, self.provider, self.settings, t)
        self.db.commit()

    def _finish_due_jobs(self, t: int) -> None:
        due = self.db.scalars(select(Job).where(Job.status == RUNNING, Job.finish_at <= t))
        for job in due:
            jobs.finish_job(self.db, job, job.sim_outcome or SUCCEEDED, t)

    def _release_jobs(self, node: Node, t: int, reason: str) -> None:
        """A node vanished: its jobs go back to the queue (running ones restart from scratch)."""
        for job in self.db.scalars(select(Job).where(Job.node_id == node.id, Job.status.in_(ACTIVE_STATUSES))):
            jobs.requeue_job(self.db, job, t, reason)

    def _start_reserved_jobs(self, t: int) -> None:
        ready = self.db.scalars(
            select(Job).join(Node, Job.node_id == Node.id).where(Job.status == QUEUED, Node.state == READY)
        ).all()
        for job in ready:
            jobs.start_job(self.db, job, job.node, t)
