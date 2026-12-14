"""Fake cloud provider. Node rows are the provider's truth, so nodes survive a restart and keep billing.

Randomness is seeded from (seed, counter) and the counter is stored in the DB, so a run is
reproducible and a restart does not change what would have happened.
"""
import random

from sqlalchemy import select
from sqlalchemy.orm import Session

from .catalog import ALIVE_STATES, DRAINING, LAUNCH_FAILED, LAUNCHING, NODE_TYPES, READY, TERMINATED
from .config import Settings
from .models import Node
from .state import get_state

READY_SECONDS = (4 * 60, 8 * 60)  # launch -> ready
LAUNCH_TIMEOUT = 15 * 60  # provider reports a stuck launch as failed after this
RECLAIM_NOTICE = 2 * 60  # spot warning before the node is taken back
BURST_MINUTES = (5, 20)  # capacity outages come in bursts of this length


class CapacityUnavailable(Exception):
    """The provider has no node of this type to give right now."""


class FakeProvider:
    def __init__(self, db: Session, settings: Settings):
        self.db = db
        self.settings = settings

    def _rng(self) -> random.Random:
        state = get_state(self.db)
        state.rng_counter += 1
        return random.Random(f"{self.settings.seed}:{state.rng_counter}")

    # ---- calls the broker makes -------------------------------------------------------

    def launch_node(self, node_type: str, interruptible: bool, launch_team: str) -> Node:
        state = get_state(self.db)
        now, rng = state.now, self._rng()
        if now < state.capacity_burst_until:
            raise CapacityUnavailable(node_type)
        if rng.random() < self.settings.capacity_burst_prob:  # a new outage starts
            state.capacity_burst_until = now + 60 * rng.randint(*BURST_MINUTES)
            raise CapacityUnavailable(node_type)

        node = Node(
            node_type=node_type, gpus=NODE_TYPES[node_type].gpus, interruptible=interruptible,
            state=LAUNCHING, launch_team=launch_team, launched_at=now,
        )
        if rng.random() < self.settings.launch_failure_rate:
            node.fail_at = now + LAUNCH_TIMEOUT  # never becomes ready
        else:
            node.ready_at = now + rng.randint(*READY_SECONDS)
            if interruptible:  # Poisson interruptions, counted from the moment it is ready
                rate = self.settings.spot_interruptions_per_hour / 3600
                node.reclaim_notice_at = node.ready_at + int(rng.expovariate(rate))
                node.reclaim_at = node.reclaim_notice_at + RECLAIM_NOTICE
        self.db.add(node)
        self.db.flush()
        return node

    def terminate_node(self, node: Node, reason: str) -> None:
        node.state = TERMINATED
        node.terminated_at = get_state(self.db).now
        node.end_reason = reason

    # ---- the provider's own life: things that happen as time passes -------------------

    def poll(self, now: int) -> tuple[list[Node], list[Node]]:
        """Apply everything due by `now`. Returns (nodes that failed to launch, nodes reclaimed)."""
        failed, reclaimed = [], []
        for node in self.alive_nodes():
            if node.state == LAUNCHING:
                if node.fail_at is not None and node.fail_at <= now:
                    node.state, node.terminated_at, node.end_reason = LAUNCH_FAILED, node.fail_at, "launch_failed"
                    failed.append(node)
                    continue
                if node.ready_at is not None and node.ready_at <= now:
                    node.state = READY
            if node.interruptible and node.state in (READY, DRAINING):
                if node.reclaim_at <= now:
                    node.state, node.terminated_at, node.end_reason = TERMINATED, node.reclaim_at, "reclaimed"
                    reclaimed.append(node)
                elif node.state == READY and node.reclaim_notice_at <= now:
                    node.state = DRAINING  # no new jobs; running ones may finish
        return failed, reclaimed

    def next_event_time(self) -> int | None:
        times = []
        for node in self.alive_nodes():
            if node.state == LAUNCHING:
                times.append(node.fail_at if node.fail_at is not None else node.ready_at)
            elif node.interruptible:
                times.append(node.reclaim_notice_at if node.state == READY else node.reclaim_at)
        return min(times, default=None)

    def alive_nodes(self) -> list[Node]:
        return list(self.db.scalars(select(Node).where(Node.state.in_(ALIVE_STATES)).order_by(Node.id)))
