"""Access to the single simulated-clock row."""
from sqlalchemy.orm import Session

from .models import SimState


def get_state(db: Session) -> SimState:
    return db.get(SimState, 1)


def get_now(db: Session) -> int:
    return get_state(db).now
