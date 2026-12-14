from dataclasses import replace

from broker.catalog import CANCELLED, QUEUED, READY, RUNNING, SUCCEEDED
from broker.engine import Engine
from broker.models import Job

from .conftest import MIN, nodes, submit


def test_launches_a_node_and_starts_job_when_ready(engine, db):
    job = submit(engine, gpus=4, sim_duration_minutes=20)
    assert job.status == QUEUED and job.node_id is not None  # reserved on the launching node
    assert nodes(db)[0].node_type == "gpu-m"
    engine.advance_to(engine.now + 9 * MIN)  # startup is 4-8 minutes
    assert job.status == RUNNING and job.first_started_at - job.submitted_at <= 8 * MIN
    engine.advance_to(engine.now + 21 * MIN)
    assert job.status == SUCCEEDED


def test_same_team_shares_a_node(engine, db):
    submit(engine, team="a", gpus=2, est=60)
    submit(engine, team="a", gpus=2, est=60)
    assert len([n for n in nodes(db)]) == 1


def test_teams_share_a_node_when_they_fit(engine, db):
    a = submit(engine, team="a", gpus=2, est=240)  # gpu-m: 4 GPUs
    b = submit(engine, team="b", gpus=2, est=240)
    assert a.node_id == b.node_id and len(nodes(db)) == 1
    c = submit(engine, team="c", gpus=1, est=240)  # no room left: needs its own node
    assert c.node_id != a.node_id and len(nodes(db)) == 2


def test_strict_isolation_setting_keeps_one_team_per_node(db, settings):
    """With share_nodes_across_teams=False a node never hosts two teams at once."""
    engine = Engine(db, replace(settings, share_nodes_across_teams=False))
    a = submit(engine, team="a", gpus=1, est=240)
    engine.advance_to(engine.now + 10 * MIN)
    b = submit(engine, team="b", gpus=1, est=240)
    assert a.node_id != b.node_id and len(nodes(db, READY, "launching")) == 2


def test_empty_node_can_be_reused_by_another_team(engine, db):
    a = submit(engine, team="a", gpus=1, sim_duration_minutes=5)
    engine.advance_to(engine.now + 15 * MIN)  # a is done, node is idle but not yet reaped
    node = nodes(db)[0]
    assert node.state == READY and a.status == SUCCEEDED
    b = submit(engine, team="b", gpus=1)
    assert b.node_id == node.id and b.status == RUNNING and len(nodes(db)) == 1


def test_node_limit_is_respected(engine, db, settings):
    for i in range(15):
        submit(engine, team=f"t{i}", gpus=8, est=240)
    assert len(nodes(db)) == settings.max_nodes
    assert db.query(Job).filter(Job.node_id.is_(None)).count() == 5  # waiting for a free slot


def test_cancel_queued_and_running(engine, db):
    running = submit(engine, gpus=1, est=240)
    engine.advance_to(engine.now + 10 * MIN)
    queued = submit(engine, team="b", gpus=8)
    engine.cancel(queued)
    engine.cancel(running)
    assert (queued.status, running.status) == (CANCELLED, CANCELLED) and running.node_id is None


def test_priority_orders_the_queue_and_waiting_jobs_age(engine, db):
    from broker.policies import PolicyContext, fair
    low = submit(engine, team="a", priority="low")
    high = submit(engine, team="b", priority="high")
    ctx = PolicyContext(now=engine.now, aging_seconds=3600)
    assert fair(high, ctx) < fair(low, ctx)
    old_ctx = PolicyContext(now=engine.now + 2 * 3600, aging_seconds=3600)  # low aged to high
    assert fair(low, old_ctx)[0] == fair(high, old_ctx)[0]


def test_fair_share_prefers_the_team_that_used_less(engine):
    from broker.policies import PolicyContext, fair
    heavy = submit(engine, team="heavy")
    light = submit(engine, team="light")
    ctx = PolicyContext(now=engine.now, aging_seconds=3600)
    ctx.usage["heavy"] = 100.0
    assert fair(light, ctx) < fair(heavy, ctx)
