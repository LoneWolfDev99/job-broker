"""SQLAlchemy engine/session setup and first-run initialisation."""
from pathlib import Path

from sqlalchemy import create_engine, event
from sqlalchemy.engine import Engine, make_url
from sqlalchemy.orm import Session, sessionmaker
from sqlalchemy.pool import StaticPool

from .config import Settings
from .models import Base, SimState
from .timeutil import parse_time


def make_engine(url: str) -> Engine:
    kwargs: dict = {"connect_args": {"check_same_thread": False}}
    path = make_url(url).database
    if not path or path == ":memory:":
        kwargs["poolclass"] = StaticPool  # one shared in-memory connection
    else:
        Path(path).parent.mkdir(parents=True, exist_ok=True)
    engine = create_engine(url, **kwargs)

    @event.listens_for(engine, "connect")
    def _pragmas(conn, _record):
        cur = conn.cursor()
        cur.execute("PRAGMA journal_mode=WAL")
        cur.execute("PRAGMA foreign_keys=ON")
        cur.close()

    return engine


def make_session_factory(engine: Engine) -> sessionmaker[Session]:
    return sessionmaker(engine)


def init_db(engine: Engine, settings: Settings, start: int | None = None) -> None:
    """Create tables and the single clock row (only if missing: restarts keep their state)."""
    Base.metadata.create_all(engine)
    with Session(engine) as db:
        if db.get(SimState, 1) is None:
            db.add(SimState(id=1, now=start if start is not None else parse_time(settings.sim_start)))
            db.commit()
