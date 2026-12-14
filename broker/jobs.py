"""Job lifecycle operations: create, start, finish, requeue. No scheduling logic here."""
from sqlalchemy import select
from sqlalchemy.orm import Session

from .catalog import QUEUED, RUNNING
from .models import Job, JobRun, Node
from .schemas import JobIn


class KeyConflict(Exception):
    """The idempotency key was reused with a different request body."""


class InvalidTransition(Exception):
    """The job is not in a state that allows this operation."""


def create_job(db: Session, req: JobIn, now: int) -> tuple[Job, bool]:
    """Create a job. Repeating a (team, client_key) returns the original and created=False."""
    if req.client_key:
        existing = db.scalar(select(Job).where(Job.team == req.team, Job.client_key == req.client_key))
        if existing:
            same = (existing.gpus, existing.estimated_minutes, existing.priority) == (
                req.gpus, req.estimated_minutes, req.priority)
            if not same:
                raise KeyConflict(req.client_key)
            return existing, False
    job = Job(
        team=req.team, client_key=req.client_key, gpus=req.gpus,
        estimated_minutes=req.estimated_minutes, priority=req.priority, status=QUEUED,
        submitted_at=now, sim_duration_minutes=req.sim_duration_minutes, sim_outcome=req.sim_outcome,
    )
    db.add(job)
    db.flush()
    return job, True


def start_job(db: Session, job: Job, node: Node, now: int) -> None:
    minutes = job.sim_duration_minutes or job.estimated_minutes
    job.status = RUNNING
    job.finish_at = now + minutes * 60
    job.attempts += 1
    if job.first_started_at is None:
        job.first_started_at = now
    db.add(JobRun(job_id=job.id, node_id=node.id, started_at=now))


def _close_run(db: Session, job: Job, now: int, reason: str) -> None:
    run = db.scalar(select(JobRun).where(JobRun.job_id == job.id, JobRun.ended_at.is_(None)))
    if run:
        run.ended_at, run.end_reason = now, reason


def finish_job(db: Session, job: Job, status: str, now: int) -> None:
    """End a job as succeeded / failed / cancelled and free its node."""
    _close_run(db, job, now, status)
    job.status, job.ended_at, job.node_id, job.finish_at = status, now, None, None


def requeue_job(db: Session, job: Job, now: int, reason: str) -> None:
    """Put a job back in the queue (its node went away). A running job restarts from scratch."""
    _close_run(db, job, now, reason)
    job.status, job.node_id, job.finish_at = QUEUED, None, None
