"""HTTP API (FastAPI). Thin: it validates input, calls the engine, and formats output."""
import threading
from typing import Optional

from fastapi import Depends, FastAPI, HTTPException, Response
from sqlalchemy import func, select
from sqlalchemy.orm import Session

from .catalog import ACTIVE_STATUSES, ALIVE_STATES, QUEUED
from .config import Settings
from .costs import cost_report
from .database import init_db, make_engine, make_session_factory
from .engine import Engine
from .jobs import InvalidTransition, KeyConflict
from .models import Job, Node
from .policies import POLICIES, PolicyContext, recent_usage
from .schemas import AdvanceIn, JobIn, JobOut, SubmitResult
from .state import get_now
from .timeutil import iso, parse_time


def create_app(settings: Settings | None = None) -> FastAPI:
    settings = settings or Settings.from_env()
    db_engine = make_engine(settings.db_url)
    init_db(db_engine, settings)
    sessions = make_session_factory(db_engine)
    lock = threading.Lock()  # one writer at a time: the simulation is a single timeline

    app = FastAPI(title="Job Broker", version="1.0")
    app.state.settings, app.state.db_engine = settings, db_engine

    def read_db():
        with sessions() as db:
            yield db

    def write_db():
        with lock, sessions() as db:
            yield db

    def engine_for(db: Session = Depends(write_db)) -> Engine:
        return Engine(db, settings)

    def get_job_or_404(db: Session, job_id: int) -> Job:
        job = db.get(Job, job_id)
        if job is None:
            raise HTTPException(404, "job not found")
        return job

    # ---- jobs ---------------------------------------------------------------------------

    @app.post("/jobs", response_model=SubmitResult, status_code=201)
    def submit_job(req: JobIn, response: Response, engine: Engine = Depends(engine_for)):
        """Submit a job. Repeating a `client_key` for the same team returns the original (200)."""
        try:
            job, created = engine.submit(req)
        except KeyConflict:
            raise HTTPException(409, "client_key already used with a different request")
        if not created:
            response.status_code = 200
        return SubmitResult(**JobOut.of(job).model_dump(), created=created)

    @app.get("/jobs/{job_id}", response_model=JobOut)
    def get_job(job_id: int, db: Session = Depends(read_db)):
        return JobOut.of(get_job_or_404(db, job_id))

    @app.post("/jobs/{job_id}/cancel", response_model=JobOut)
    def cancel_job(job_id: int, engine: Engine = Depends(engine_for)):
        job = get_job_or_404(engine.db, job_id)
        try:
            engine.cancel(job)
        except InvalidTransition as e:
            raise HTTPException(409, str(e))
        return JobOut.of(job)

    # ---- queue, nodes, costs ----------------------------------------------------------------

    @app.get("/queue", response_model=list[JobOut])
    def queue(db: Session = Depends(read_db)):
        """Queued jobs in the order the scheduler will consider them."""
        now = get_now(db)
        ctx = PolicyContext(now, settings.aging_minutes * 60,
                            recent_usage(db, now, settings.fair_share_window_hours * 3600))
        order = POLICIES[settings.policy]
        queued = db.scalars(select(Job).where(Job.status == QUEUED)).all()
        return [JobOut.of(j) for j in sorted(queued, key=lambda j: order(j, ctx))]

    @app.get("/nodes")
    def nodes(all: bool = False, db: Session = Depends(read_db)):
        query = select(Node).order_by(Node.id)
        if not all:
            query = query.where(Node.state.in_(ALIVE_STATES))
        used = dict(db.execute(select(Job.node_id, func.sum(Job.gpus)).where(
            Job.status.in_(ACTIVE_STATUSES), Job.node_id.is_not(None)).group_by(Job.node_id)).all())
        teams: dict = {}
        for node_id, team in db.execute(select(Job.node_id, Job.team).where(
                Job.status.in_(ACTIVE_STATUSES), Job.node_id.is_not(None)).distinct()):
            teams.setdefault(node_id, []).append(team)
        return [
            {"id": n.id, "type": n.node_type, "state": n.state, "interruptible": n.interruptible,
             "gpus": n.gpus, "used_gpus": used.get(n.id, 0), "teams": sorted(teams.get(n.id, [])),
             "launched_at": iso(n.launched_at), "terminated_at": iso(n.terminated_at),
             "end_reason": n.end_reason}
            for n in db.scalars(query)
        ]

    @app.get("/costs")
    def costs(start: Optional[str] = None, end: Optional[str] = None, db: Session = Depends(read_db)):
        """GPU-hours and cost per team for [start, end). Defaults: everything up to now."""
        report = cost_report(db, parse_time(start) if start else None, parse_time(end) if end else None)
        report["window"] = {k: iso(v) for k, v in report["window"].items()}
        return report

    # ---- simulated clock ---------------------------------------------------------------------

    @app.post("/clock/advance")
    def advance_clock(body: AdvanceIn, engine: Engine = Depends(engine_for)):
        """Move simulated time forward: jobs finish, nodes start/stop, the queue is served."""
        engine.advance_to(engine.now + int(body.minutes * 60))
        return {"now": iso(engine.now)}

    return app
