from dataclasses import replace

from sqlalchemy import select

from broker.catalog import LAUNCH_FAILED, QUEUED, READY, RUNNING, SUCCEEDED, TERMINATED
from broker.engine import Engine
from broker.models import JobRun, SimState

from .conftest import MIN, nodes, submit


def test_idle_node_is_reaped_after_n_minutes(engine, db, settings):
    submit(engine, gpus=1, sim_duration_minutes=30)
    engine.advance_to(engine.now + 40 * MIN)  # job done at ~35-38 min
    assert nodes(db)[0].state == READY
    engine.drain()
    node = nodes(db)[0]
    assert node.state == TERMINATED and node.end_reason == "idle"
    assert node.terminated_at - node.idle_since >= settings.idle_minutes * 60


def test_node_is_not_reaped_before_the_ten_minute_minimum(db, settings):
    engine = Engine(db, replace(settings, idle_minutes=0))
    submit(engine, gpus=1, sim_duration_minutes=1)
    engine.drain()
    node = nodes(db)[0]
    assert node.terminated_at - node.launched_at >= 10 * MIN  # keeping it up was free


def test_capacity_outage_is_survived(engine, db):
    db.get(SimState, 1).capacity_burst_until = engine.now + 30 * MIN  # provider has nothing for 30 min
    job = submit(engine, gpus=1, sim_duration_minutes=5)
    assert nodes(db) == [] and job.status == QUEUED
    engine.advance_to(engine.now + 60 * MIN)
    assert job.status == SUCCEEDED and job.first_started_at >= 30 * MIN + 4 * MIN


def test_failed_launch_requeues_jobs_on_a_new_node(db, settings):
    engine = Engine(db, replace(settings, launch_failure_rate=1.0))  # every launch hangs
    job = submit(engine, gpus=1, sim_duration_minutes=5)
    engine.advance_to(engine.now + 16 * MIN)  # provider reports the failure after 15 minutes
    assert nodes(db)[0].state == LAUNCH_FAILED
    assert job.status == QUEUED and job.node_id == nodes(db)[1].id  # moved to a replacement node


def test_spot_node_reclaim_requeues_running_job(db, settings):
    engine = Engine(db, replace(settings, use_spot=True, spot_interruptions_per_hour=1000.0))
    job = submit(engine, gpus=1, est=30, sim_duration_minutes=30)
    assert nodes(db)[0].interruptible
    engine.advance_to(engine.now + 12 * MIN)  # ready, then reclaimed within seconds
    first = nodes(db)[0]
    assert first.end_reason == "reclaimed"
    runs = db.scalars(select(JobRun).where(JobRun.job_id == job.id)).all()
    assert runs[0].end_reason == "reclaimed"
    assert job.attempts == 1 and job.status == QUEUED  # retried, and next time on-demand
    engine.drain()
    assert job.status == SUCCEEDED and job.attempts == 2
    assert not nodes(db)[-1].interruptible


def test_high_priority_and_long_jobs_never_use_spot(db, settings):
    engine = Engine(db, replace(settings, use_spot=True))
    submit(engine, team="a", gpus=8, priority="high", est=10)  # 8 GPUs: each job needs its own node
    submit(engine, team="b", gpus=8, est=240)
    submit(engine, team="c", gpus=8, est=10)
    assert [n.interruptible for n in nodes(db)] == [False, False, True]


def test_restart_loses_nothing(settings, tmp_path):
    from fastapi.testclient import TestClient

    from broker.api import create_app

    from .conftest import advance

    file_settings = replace(settings, db_url=f"sqlite:///{tmp_path}/b.db")
    request = {"team": "a", "gpus": 2, "estimated_minutes": 30, "sim_duration_minutes": 30, "client_key": "x"}
    first = TestClient(create_app(file_settings))
    job = first.post("/jobs", json=request).json()
    advance(first, 15)
    before = (first.get("/nodes").json(), first.get(f"/jobs/{job['id']}").json())
    first.app.state.db_engine.dispose()

    second = TestClient(create_app(file_settings))  # "restart": new app, same database file
    after = (second.get("/nodes").json(), second.get(f"/jobs/{job['id']}").json())
    assert before == after and after[1]["status"] == RUNNING
    assert second.post("/jobs", json=request).json()["id"] == job["id"]  # still idempotent
    advance(second, 60)
    assert second.get(f"/jobs/{job['id']}").json()["status"] == "succeeded"
    assert second.get("/costs").json()["total_cost"] > 0
