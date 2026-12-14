"""Cost report, computed from the records (nodes + job runs), so it is always consistent.

Attribution rules (every billed second goes to exactly one bucket, so the parts add up to the bill):
  * Seconds when a node is running jobs -> the teams running them ("busy"), split in proportion to the
    GPUs each has on the node at that moment. Unused GPUs on a busy node are shared the same way.
  * Seconds when a node is empty -> the team that used it last ("idle"); before its first job, the
    team whose job caused the launch (warm-up). The 10-minute minimum top-up counts as idle.
  * Nodes that never became ready -> "unattributed" (a provider fault, not any team's decision).
"stranded" is the part of a team's busy cost spent on GPUs that sat unused on a node it was using.
Idle + stranded is the true waste (the "idle time" Finance asks about).
"""
from collections import defaultdict

from sqlalchemy import select
from sqlalchemy.orm import Session

from .catalog import LAUNCH_FAILED, MIN_BILLED_SECONDS, price_per_second
from .models import Job, JobRun, Node
from .state import get_now


def _billed_end(node: Node, now: int) -> int:
    if node.terminated_at is None:
        return now
    return max(node.terminated_at, node.launched_at + MIN_BILLED_SECONDS)


def _segments(node: Node, runs: list[tuple], lo: int, hi: int):
    """Split the node's billed time into [a, b) pieces; yield (a, b, owner_team, {team: gpus_in_use})."""
    cuts = sorted({lo, hi} | {t for r in runs for t in (r[0], r[1]) if lo < t < hi})
    owner = node.launch_team
    for a, b in zip(cuts, cuts[1:]):
        in_use: dict = defaultdict(int)
        for start, end, team, gpus in runs:
            if start <= a < end:
                in_use[team] += gpus
        if in_use:
            owner = max(in_use, key=in_use.get)  # whoever held most of the node pays any idle tail
        yield a, b, owner, in_use


def cost_report(db: Session, start: int | None = None, end: int | None = None) -> dict:
    now = get_now(db)
    start = 0 if start is None else start
    end = now if end is None else end

    runs_by_node = defaultdict(list)  # node_id -> [(start, end, team, gpus)]
    teams = defaultdict(lambda: {"gpu_hours": 0.0, "busy_cost": 0.0, "idle_cost": 0.0, "stranded_cost": 0.0})
    rows = db.execute(select(JobRun, Job.team, Job.gpus).join(Job, Job.id == JobRun.job_id))
    for run, team, gpus in rows:
        run_end = run.ended_at if run.ended_at is not None else now
        runs_by_node[run.node_id].append((run.started_at, run_end, team, gpus))
        overlap = max(0, min(run_end, end) - max(run.started_at, start))
        teams[team]["gpu_hours"] += gpus * overlap / 3600

    unattributed = 0.0
    for node in db.scalars(select(Node)):
        rate = price_per_second(node.node_type, node.interruptible)
        billed_end = _billed_end(node, now)
        for a, b, owner, in_use in _segments(node, runs_by_node[node.id], node.launched_at, billed_end):
            seconds = max(0, min(b, end) - max(a, start))
            cost = seconds * rate
            if node.state == LAUNCH_FAILED:
                unattributed += cost
            elif in_use:
                used = sum(in_use.values())
                for team, gpus in in_use.items():
                    share = cost * gpus / used
                    teams[team]["busy_cost"] += share
                    teams[team]["stranded_cost"] += share * (1 - used / node.gpus)
            else:
                teams[owner]["idle_cost"] += cost

    for t in teams.values():
        t["total_cost"] = t["busy_cost"] + t["idle_cost"]
    total = sum(t["total_cost"] for t in teams.values()) + unattributed
    idle = sum(t["idle_cost"] for t in teams.values()) + unattributed
    stranded = sum(t["stranded_cost"] for t in teams.values())
    r4 = lambda x: round(x, 4)  # noqa: E731
    return {
        "window": {"start": start, "end": end},
        "teams": {name: {k: r4(v) for k, v in vals.items()} for name, vals in sorted(teams.items())},
        "unattributed_cost": r4(unattributed),
        "total_cost": r4(total),
        "idle_cost": r4(idle),
        "idle_share": r4(idle / total) if total else 0.0,
        "stranded_cost": r4(stranded),
        "waste_share": r4((idle + stranded) / total) if total else 0.0,
    }
