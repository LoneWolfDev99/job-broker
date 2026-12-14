from dataclasses import replace

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import select

from broker.api import create_app
from broker.config import Settings
from broker.database import init_db, make_engine, make_session_factory
from broker.engine import Engine
from broker.models import Node
from broker.schemas import JobIn

MIN = 60


@pytest.fixture
def settings() -> Settings:
    """Deterministic: no random launch failures, outages or spot, so tests control what happens."""
    return Settings(db_url="sqlite://", use_spot=False, launch_failure_rate=0.0, capacity_burst_prob=0.0,
                    sim_start="2025-03-03T00:00:00Z")


@pytest.fixture
def db(settings):
    engine = make_engine(settings.db_url)
    init_db(engine, settings)
    with make_session_factory(engine)() as session:
        yield session


@pytest.fixture
def engine(db, settings) -> Engine:
    return Engine(db, settings)


@pytest.fixture
def client(settings):
    return TestClient(create_app(settings))


def advance(client: TestClient, minutes: float) -> None:
    assert client.post("/clock/advance", json={"minutes": minutes}).status_code == 200


def submit(engine: Engine, team="a", gpus=1, est=30, priority="normal", **kw):
    job, _ = engine.submit(JobIn(team=team, gpus=gpus, estimated_minutes=est, priority=priority, **kw))
    return job


def nodes(db, *states):
    query = select(Node).order_by(Node.id)
    if states:
        query = query.where(Node.state.in_(states))
    return list(db.scalars(query))


__all__ = ["MIN", "replace", "submit", "nodes"]
