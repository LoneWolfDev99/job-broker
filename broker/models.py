"""Database tables. All state lives here, so a restart loses nothing."""
from typing import Optional

from sqlalchemy import ForeignKey, UniqueConstraint
from sqlalchemy.orm import DeclarativeBase, Mapped, mapped_column, relationship

from .catalog import QUEUED


class Base(DeclarativeBase):
    pass


class SimState(Base):
    """Single row: the simulated clock plus the fake provider's persistent state."""

    __tablename__ = "sim_state"
    id: Mapped[int] = mapped_column(primary_key=True)
    now: Mapped[int]  # simulated epoch seconds
    rng_counter: Mapped[int] = mapped_column(default=0)  # makes provider randomness restart-safe
    capacity_burst_until: Mapped[int] = mapped_column(default=0)  # provider out of capacity until
    launch_backoff_until: Mapped[int] = mapped_column(default=0)  # broker pauses launches until


class Node(Base):
    __tablename__ = "nodes"
    id: Mapped[int] = mapped_column(primary_key=True)
    node_type: Mapped[str]
    gpus: Mapped[int]
    interruptible: Mapped[bool]
    state: Mapped[str] = mapped_column(index=True)
    launch_team: Mapped[str]  # team whose job caused the launch (pays for warm-up)
    launched_at: Mapped[int]  # billing starts here
    ready_at: Mapped[Optional[int]]  # when it will become ready (None if launch will fail)
    fail_at: Mapped[Optional[int]]  # when the provider will report a failed launch
    reclaim_notice_at: Mapped[Optional[int]]  # spot: 2-minute warning
    reclaim_at: Mapped[Optional[int]]  # spot: node taken back
    idle_since: Mapped[Optional[int]]
    terminated_at: Mapped[Optional[int]]  # billing stops here (subject to 10-minute minimum)
    end_reason: Mapped[Optional[str]]  # idle | reclaimed | launch_failed | evicted


class Job(Base):
    __tablename__ = "jobs"
    __table_args__ = (UniqueConstraint("team", "client_key"),)
    id: Mapped[int] = mapped_column(primary_key=True)
    team: Mapped[str] = mapped_column(index=True)
    client_key: Mapped[Optional[str]]
    gpus: Mapped[int]
    estimated_minutes: Mapped[int]
    priority: Mapped[str]
    status: Mapped[str] = mapped_column(index=True, default=QUEUED)
    submitted_at: Mapped[int]
    first_started_at: Mapped[Optional[int]]  # wait time = this - submitted_at
    ended_at: Mapped[Optional[int]]
    finish_at: Mapped[Optional[int]]  # when the simulated clock will end the running job
    node_id: Mapped[Optional[int]] = mapped_column(ForeignKey("nodes.id"))  # reserved or running on
    attempts: Mapped[int] = mapped_column(default=0)  # runs started (>1 after a reclaim)
    sim_duration_minutes: Mapped[Optional[int]]  # simulation hint (trace "actual_minutes")
    sim_outcome: Mapped[Optional[str]]  # simulation hint: how the job ends

    node: Mapped[Optional[Node]] = relationship()


class JobRun(Base):
    """One attempt of a job on a node. Cost attribution is computed from these."""

    __tablename__ = "job_runs"
    id: Mapped[int] = mapped_column(primary_key=True)
    job_id: Mapped[int] = mapped_column(ForeignKey("jobs.id"), index=True)
    node_id: Mapped[int] = mapped_column(ForeignKey("nodes.id"), index=True)
    started_at: Mapped[int]
    ended_at: Mapped[Optional[int]]
    end_reason: Mapped[Optional[str]]  # succeeded | failed | cancelled | reclaimed

    job: Mapped[Job] = relationship()
