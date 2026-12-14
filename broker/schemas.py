"""Request/response models for the HTTP API."""
from typing import Literal, Optional

from pydantic import BaseModel, Field

from .models import Job
from .timeutil import iso


class JobIn(BaseModel):
    team: str = Field(min_length=1, max_length=64)
    gpus: Literal[1, 2, 4, 8]
    estimated_minutes: int = Field(gt=0, le=7 * 24 * 60)
    priority: Literal["low", "normal", "high"] = "normal"
    client_key: Optional[str] = Field(default=None, max_length=128, description="idempotency key")
    # Simulation hints: when the simulated clock ends the job. Default: at the estimate, succeeded.
    sim_duration_minutes: Optional[int] = Field(default=None, gt=0)
    sim_outcome: Optional[Literal["succeeded", "failed", "cancelled"]] = None


class JobOut(BaseModel):
    id: int
    team: str
    gpus: int
    estimated_minutes: int
    priority: str
    status: str
    client_key: Optional[str]
    submitted_at: str
    first_started_at: Optional[str]
    ended_at: Optional[str]
    node_id: Optional[int]
    attempts: int

    @classmethod
    def of(cls, job: Job) -> "JobOut":
        return cls(
            id=job.id, team=job.team, gpus=job.gpus, estimated_minutes=job.estimated_minutes,
            priority=job.priority, status=job.status, client_key=job.client_key,
            submitted_at=iso(job.submitted_at), first_started_at=iso(job.first_started_at),
            ended_at=iso(job.ended_at), node_id=job.node_id, attempts=job.attempts,
        )


class SubmitResult(JobOut):
    created: bool


class AdvanceIn(BaseModel):
    minutes: float = Field(gt=0, le=7 * 24 * 60)
