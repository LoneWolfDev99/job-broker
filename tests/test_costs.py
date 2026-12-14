import pytest

from broker.costs import cost_report

from .conftest import MIN, nodes, submit


def test_minimum_billing_and_exact_cost(engine, db):
    submit(engine, gpus=1, sim_duration_minutes=1)  # gpu-s, $1/hour
    engine.drain()
    node = nodes(db)[0]
    billed = max(node.terminated_at - node.launched_at, 10 * MIN)
    assert cost_report(db)["total_cost"] == pytest.approx(billed / 3600 * 1.00, abs=1e-3)


def test_spot_nodes_cost_35_percent(db, settings):
    from dataclasses import replace

    from broker.engine import Engine
    engine = Engine(db, replace(settings, use_spot=True, spot_interruptions_per_hour=0.0001))
    submit(engine, gpus=1, est=10, sim_duration_minutes=10)
    engine.drain()
    node = nodes(db)[0]
    assert node.interruptible
    billed = node.terminated_at - node.launched_at
    assert cost_report(db)["total_cost"] == pytest.approx(billed / 3600 * 0.35, abs=1e-3)


def test_every_billed_dollar_is_attributed_exactly_once(engine, db):
    for team, gpus in (("a", 1), ("a", 2), ("b", 4), ("c", 8), ("b", 1)):
        submit(engine, team=team, gpus=gpus, sim_duration_minutes=25)
        engine.advance_to(engine.now + 7 * MIN)
    engine.drain()
    report = cost_report(db)
    parts = sum(t["total_cost"] for t in report["teams"].values()) + report["unattributed_cost"]
    assert parts == pytest.approx(report["total_cost"], abs=1e-3)
    assert report["teams"]["c"]["gpu_hours"] == pytest.approx(8 * 25 / 60, abs=1e-3)


def test_idle_time_is_charged_to_the_last_user_and_stranded_gpus_to_the_holder(engine, db):
    submit(engine, team="a", gpus=1, sim_duration_minutes=10)
    engine.drain()
    a = cost_report(db)["teams"]["a"]
    assert a["idle_cost"] > 0 and a["busy_cost"] > 0 and a["total_cost"] == pytest.approx(
        a["idle_cost"] + a["busy_cost"], abs=1e-3)
    submit(engine, team="b", gpus=2, sim_duration_minutes=10)  # 2 GPUs on a 4-GPU node
    engine.drain()
    b = cost_report(db)["teams"]["b"]
    assert b["stranded_cost"] == pytest.approx(b["busy_cost"] / 2, abs=1e-3)


def test_window_limits_the_report(engine, db):
    start = engine.now
    submit(engine, gpus=1, sim_duration_minutes=30)
    engine.drain()
    whole = cost_report(db)["total_cost"]
    first_half = cost_report(db, start, start + 20 * MIN)["total_cost"]
    rest = cost_report(db, start + 20 * MIN, engine.now + 1)["total_cost"]
    assert 0 < first_half < whole and first_half + rest == pytest.approx(whole, abs=1e-3)


def test_shared_node_cost_is_split_by_gpus_in_use(engine, db):
    submit(engine, team="a", gpus=2, sim_duration_minutes=30)  # gpu-m (4 GPUs)
    submit(engine, team="b", gpus=1, sim_duration_minutes=30)  # joins the same node
    engine.drain()
    assert len(nodes(db)) == 1
    teams = cost_report(db)["teams"]
    assert teams["a"]["busy_cost"] == pytest.approx(2 * teams["b"]["busy_cost"], rel=0.01)
    # 3 of 4 GPUs in use: a quarter of the busy cost is stranded, shared 2:1 like the rest
    busy = teams["a"]["busy_cost"] + teams["b"]["busy_cost"]
    assert teams["a"]["stranded_cost"] + teams["b"]["stranded_cost"] == pytest.approx(busy / 4, rel=0.01)
