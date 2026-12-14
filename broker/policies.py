"""Queue-ordering policies. A policy is a function: (job, context) -> sort key (smaller = sooner)."""
from collections import defaultdict
from dataclasses import dataclass, field

from sqlalchemy import select
from sqlalchemy.orm import Session

from .catalog import PRIORITY_RANK
from .models import Job, JobRun


@dataclass
class PolicyContext:
    now: int
    aging_seconds: int
    usage: dict = field(default_factory=lambda: defaultdict(float))  # team -> recent GPU-hours


def fifo(job: Job, ctx: PolicyContext) -> tuple:
    """Alternative policy: strictly first come, first served. Ignores priority and team."""
    return (job.submitted_at, job.id)


def fair(job: Job, ctx: PolicyContext) -> tuple:
    """Default policy.

    1. Priority first, but waiting jobs age: +1 level per `aging_minutes`, so low can reach high
       and nothing starves.
    2. Within a level, the team that has used the fewest GPU-hours recently goes first (fair share),
       so one busy team cannot crowd out the others.
    3. Then first come, first served.
    """
    waited_levels = (ctx.now - job.submitted_at) // ctx.aging_seconds
    level = min(PRIORITY_RANK[job.priority] + waited_levels, max(PRIORITY_RANK.values()))
    return (-level, ctx.usage[job.team], job.submitted_at, job.id)


POLICIES = {"fair": fair, "fifo": fifo}


def recent_usage(db: Session, now: int, window_seconds: int) -> dict:
    """GPU-hours each team consumed in the trailing window (running jobs count up to `now`)."""
    usage: dict = defaultdict(float)
    since = now - window_seconds
    rows = db.execute(
        select(Job.team, Job.gpus, JobRun.started_at, JobRun.ended_at)
        .join(JobRun, JobRun.job_id == Job.id)
        .where((JobRun.ended_at.is_(None)) | (JobRun.ended_at > since))
    )
    for team, gpus, start, end in rows:
        seconds = min(end or now, now) - max(start, since)
        usage[team] += gpus * max(seconds, 0) / 3600
    return usage
