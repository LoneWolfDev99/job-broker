"""Replay a trace through the simulator and print wait times and cost.

    python -m broker.replay data/01a_trace.csv --compare fair,fifo
"""
import argparse
import csv
import hashlib
import math
from collections import Counter, defaultdict
from dataclasses import dataclass, replace

from sqlalchemy import func, select
from sqlalchemy.orm import Session

from .catalog import PRIORITY_RANK, VALID_GPUS
from .config import Settings
from .costs import cost_report
from .database import init_db, make_engine, make_session_factory
from .engine import Engine
from .models import Job, Node
from .schemas import JobIn
from .timeutil import parse_time


@dataclass
class TraceRow:
    t: int
    team: str
    gpus: int
    estimated: int
    actual: int
    priority: str
    outcome: str
    key: str


def load_trace(path: str) -> tuple[list[TraceRow], Counter]:
    """Read and clean the trace. Returns (rows sorted by UTC time, counts of problems found)."""
    problems: Counter = Counter()
    rows, seen = [], set()
    with open(path, newline="") as f:
        for raw in csv.DictReader(f):
            try:
                row = TraceRow(
                    t=parse_time(raw["submitted_at"]), team=raw["team"].strip(), gpus=int(raw["gpus"]),
                    estimated=int(raw["estimated_minutes"]), actual=int(raw["actual_minutes"]),
                    priority=raw["priority"].strip().lower(), outcome=raw["outcome"].strip().lower(),
                    key="",
                )
            except (ValueError, KeyError):
                problems["unparseable row (skipped)"] += 1
                continue
            if not raw["submitted_at"].strip().endswith("Z"):
                problems["non-UTC timestamp (converted to UTC)"] += 1
            if row.gpus not in VALID_GPUS:
                problems[f"invalid gpus={row.gpus} (rejected)"] += 1
                continue
            if row.priority not in PRIORITY_RANK or row.estimated <= 0 or row.actual <= 0:
                problems["invalid priority/duration (skipped)"] += 1
                continue
            # An identical row is treated as a client retry: the same idempotency key.
            row.key = hashlib.sha1(",".join(raw.values()).encode()).hexdigest()[:16]
            if row.key in seen:
                problems["exact duplicate (deduplicated by idempotency key)"] += 1
                continue
            seen.add(row.key)
            rows.append(row)
    if any(rows[i].t > rows[i + 1].t for i in range(len(rows) - 1)):
        problems["rows out of time order (sorted)"] += 1
    rows.sort(key=lambda r: r.t)
    return rows, problems


def run_replay(rows: list[TraceRow], settings: Settings) -> Session:
    """Run the whole trace on a fresh in-memory database. Returns the session for inspection."""
    settings = replace(settings, db_url="sqlite://")
    db_engine = make_engine(settings.db_url)
    init_db(db_engine, settings, start=rows[0].t)
    db = make_session_factory(db_engine)()
    engine = Engine(db, settings)
    for r in rows:
        engine.advance_to(r.t)
        outcome = r.outcome if r.outcome in ("failed", "cancelled") else "succeeded"
        engine.submit(JobIn(team=r.team, gpus=r.gpus, estimated_minutes=r.estimated, priority=r.priority,
                            client_key=r.key, sim_duration_minutes=r.actual, sim_outcome=outcome))
    engine.drain()
    return db


def percentile(sorted_values: list[float], p: float) -> float:
    """Nearest-rank percentile."""
    return sorted_values[max(0, math.ceil(p / 100 * len(sorted_values)) - 1)]


def wait_stats(db: Session) -> dict:
    waits = defaultdict(list)
    never_started = Counter()
    for team, submitted, started in db.execute(select(Job.team, Job.submitted_at, Job.first_started_at)):
        if started is None:
            never_started[team] += 1
        else:
            waits[team].append((started - submitted) / 60)
    waits["ALL"] = [w for team in list(waits) if team != "ALL" for w in waits[team]]
    stats = {}
    for team, values in sorted(waits.items(), key=lambda kv: (kv[0] == "ALL", kv[0])):
        values.sort()
        stats[team] = {
            "jobs": len(values), "p50": percentile(values, 50), "p90": percentile(values, 90),
            "p99": percentile(values, 99), "max": values[-1],
            "within_10m": sum(v <= 10 for v in values) / len(values),
            "never_started": never_started[team],
        }
    return stats


def summarize(db: Session) -> dict:
    cost = cost_report(db)
    nodes = Counter(db.scalars(select(Node.end_reason)))
    return {
        "waits": wait_stats(db), "cost": cost,
        "nodes_launched": db.scalar(select(func.count()).select_from(Node)),
        "node_end_reasons": dict(nodes),
        "job_restarts": db.scalar(select(func.sum(Job.attempts - 1)).where(Job.attempts > 1)) or 0,
    }


def print_summary(label: str, s: dict) -> None:
    print(f"\n=== {label} ===")
    print(f"{'team':10} {'jobs':>5} {'p50':>7} {'p90':>7} {'p99':>7} {'max':>7} {'<=10m':>6}   (waits in minutes)")
    for team, w in s["waits"].items():
        print(f"{team:10} {w['jobs']:5d} {w['p50']:7.1f} {w['p90']:7.1f} {w['p99']:7.1f} {w['max']:7.1f} "
              f"{w['within_10m']:6.0%}" + (f"  never started: {w['never_started']}" if w["never_started"] else ""))
    c = s["cost"]
    print(f"\ntotal cost ${c['total_cost']:.2f}  | idle nodes ${c['idle_cost']:.2f} ({c['idle_share']:.0%}) "
          f"+ stranded GPUs ${c['stranded_cost']:.2f} = waste {c['waste_share']:.0%}  "
          f"| provider-fault (unattributed) ${c['unattributed_cost']:.2f}")
    for team, v in c["teams"].items():
        print(f"  {team:10} gpu-hours {v['gpu_hours']:8.1f}  busy ${v['busy_cost']:8.2f}  "
              f"stranded ${v['stranded_cost']:7.2f}  idle ${v['idle_cost']:7.2f}  total ${v['total_cost']:8.2f}")
    print(f"nodes launched {s['nodes_launched']}  ended by {s['node_end_reasons']}  job restarts {s['job_restarts']}")


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawTextHelpFormatter)
    parser.add_argument("trace")
    parser.add_argument("--compare", default="fair,fifo", help="comma-separated policies to run")
    parser.add_argument("--idle-minutes", type=int, default=None)
    parser.add_argument("--no-spot", action="store_true")
    parser.add_argument("--lean-nodes", action="store_true", help="size nodes for the job only (cheaper, slower)")
    parser.add_argument("--seed", type=int, default=None)
    args = parser.parse_args()

    rows, problems = load_trace(args.trace)
    print(f"{len(rows)} usable rows. Data problems handled:")
    for what, n in problems.items():
        print(f"  {n:4d}  {what}")

    base = Settings()
    if args.idle_minutes is not None:
        base = replace(base, idle_minutes=args.idle_minutes)
    if args.no_spot:
        base = replace(base, use_spot=False)
    if args.lean_nodes:
        base = replace(base, size_for_team_load=False)
    if args.seed is not None:
        base = replace(base, seed=args.seed)
    for policy in args.compare.split(","):
        db = run_replay(rows, replace(base, policy=policy))
        print_summary(f"policy={policy} idle={base.idle_minutes}m spot={base.use_spot}", summarize(db))


if __name__ == "__main__":
    main()
