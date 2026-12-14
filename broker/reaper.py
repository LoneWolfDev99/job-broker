"""Idle reaper: give back nodes that sit empty."""
from sqlalchemy import select
from sqlalchemy.orm import Session

from .catalog import ACTIVE_STATUSES, DRAINING, MIN_BILLED_SECONDS, READY
from .config import Settings
from .models import Job, Node
from .provider import FakeProvider


def _usable_nodes(db: Session) -> list[Node]:
    return list(db.scalars(select(Node).where(Node.state.in_((READY, DRAINING)))))


def refresh_idle(db: Session, now: int) -> None:
    """Record since when each node has had no jobs (running or reserved)."""
    busy = set(db.scalars(select(Job.node_id).where(Job.status.in_(ACTIVE_STATUSES), Job.node_id.is_not(None))))
    for node in _usable_nodes(db):
        if node.id in busy:
            node.idle_since = None
        elif node.idle_since is None:
            node.idle_since = now


def reap_time(node: Node, settings: Settings) -> int:
    """Idle limit, but never before the 10-minute minimum is paid: that time is free to keep."""
    return max(node.idle_since + settings.idle_minutes * 60, node.launched_at + MIN_BILLED_SECONDS)


def next_reap_time(db: Session, settings: Settings) -> int | None:
    return min((reap_time(n, settings) for n in _usable_nodes(db) if n.idle_since is not None), default=None)


def reap_idle_nodes(db: Session, provider: FakeProvider, settings: Settings, now: int) -> None:
    for node in _usable_nodes(db):
        if node.idle_since is not None and reap_time(node, settings) <= now:
            provider.terminate_node(node, "idle")
