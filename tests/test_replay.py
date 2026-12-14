from collections import defaultdict
from dataclasses import replace
from pathlib import Path

import pytest
from sqlalchemy import select

from broker.config import Settings
from broker.costs import cost_report
from broker.models import Job, JobRun, Node
from broker.replay import load_trace, run_replay, summarize

TRACE = Path(__file__).parent.parent / "data" / "01a_trace.csv"


@pytest.fixture(scope="module")
def replayed():
    rows, problems = load_trace(str(TRACE))
    return rows, problems, run_replay(rows, Settings())


def test_trace_cleaning(replayed):
    rows, problems, _ = replayed
    assert len(rows) == 479 and [r.t for r in rows] == sorted(r.t for r in rows)
    assert sum(1 for p in problems if p.startswith("invalid gpus")) == 2
    assert all(r.gpus in (1, 2, 4, 8) for r in rows)


def test_every_job_finishes_and_costs_add_up(replayed):
    rows, _, db = replayed
    jobs = db.scalars(select(Job)).all()
    assert len(jobs) == len(rows) and all(j.status in ("succeeded", "failed", "cancelled") for j in jobs)
    report = cost_report(db)
    parts = sum(t["total_cost"] for t in report["teams"].values()) + report["unattributed_cost"]
    assert parts == pytest.approx(report["total_cost"], abs=0.01)


@pytest.fixture(scope="module")
def replayed_isolated(replayed):
    rows = replayed[0]
    return run_replay(rows, replace(Settings(), share_nodes_across_teams=False))


def test_invariants_hold_over_the_whole_week(replayed):
    """Never more than 10 nodes alive; a node never runs more GPUs than it has."""
    _, _, db = replayed
    events = []
    for n in db.scalars(select(Node)):
        events += [(n.launched_at, 1), (n.terminated_at, -1)]
    alive = peak = 0
    for _, delta in sorted(events, key=lambda e: (e[0], e[1])):  # ends before starts at a tie
        alive += delta
        peak = max(peak, alive)
    assert peak <= 10

    capacity = {n.id: n.gpus for n in db.scalars(select(Node))}
    runs = defaultdict(list)
    for run, gpus in db.execute(select(JobRun, Job.gpus).join(Job)):
        runs[run.node_id].append((run.started_at, run.ended_at, gpus))
    for node_id, node_runs in runs.items():
        for start, _, _ in node_runs:  # the load only rises when a run starts: check each start
            in_use = sum(g for s, e, g in node_runs if s <= start < e)
            assert in_use <= capacity[node_id]


def test_strict_isolation_never_mixes_teams_on_a_node(replayed_isolated):
    db = replayed_isolated
    runs = defaultdict(list)
    for run, team in db.execute(select(JobRun, Job.team).join(Job)):
        runs[run.node_id].append((run.started_at, run.ended_at, team))
    for node_runs in runs.values():
        for s1, e1, t1 in node_runs:
            for s2, e2, t2 in node_runs:
                if t1 != t2:
                    assert e1 <= s2 or e2 <= s1


def test_summary_has_percentiles_per_team(replayed):
    _, _, db = replayed
    s = summarize(db)
    assert {"vision", "speech", "ALL"} <= set(s["waits"]) and s["waits"]["ALL"]["p99"] >= s["waits"]["ALL"]["p50"]
