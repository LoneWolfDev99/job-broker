"""Placement: pick a node for each queued job, launching one when nothing fits."""
from dataclasses import dataclass

from sqlalchemy import select
from sqlalchemy.orm import Session

from .catalog import ACTIVE_STATUSES, LAUNCHING, NODE_TYPES, QUEUED, READY
from .config import Settings
from .models import Job, Node
from .policies import POLICIES, PolicyContext, recent_usage
from .provider import CapacityUnavailable, FakeProvider
from .state import get_state


@dataclass
class NodeView:
    """A node plus how many GPUs are already promised on it (and the last team placed there)."""

    node: Node
    used: int = 0
    team: str | None = None

    @property
    def free(self) -> int:
        return self.node.gpus - self.used


def spot_eligible(job: Job, settings: Settings) -> bool:
    """Only short, non-high-priority jobs may run on interruptible nodes."""
    return (
        settings.use_spot
        and job.priority != "high"
        and job.estimated_minutes <= settings.spot_max_estimate_minutes
        and job.attempts == 0  # estimates are unreliable: a job that was reclaimed once retries on-demand
    )


def choose_node_type(job_gpus: int, wanted_gpus: int) -> str:
    """Smallest node that fits the job; larger if waiting jobs could fill it."""
    target = min(max(job_gpus, wanted_gpus), max(t.gpus for t in NODE_TYPES.values()))
    fitting = [t for t in NODE_TYPES.values() if t.gpus >= target]
    return min(fitting, key=lambda t: t.gpus).name


class Scheduler:
    def __init__(self, db: Session, settings: Settings, provider: FakeProvider):
        self.db, self.settings, self.provider = db, settings, provider

    def run_pass(self, now: int) -> None:
        unplaced = list(self.db.scalars(select(Job).where(Job.status == QUEUED, Job.node_id.is_(None))))
        if not unplaced:
            return
        views = self._load_views()
        ctx = PolicyContext(now, self.settings.aging_minutes * 60,
                            recent_usage(self.db, now, self.settings.fair_share_window_hours * 3600))
        order = POLICIES[self.settings.policy]
        while unplaced:
            job = min(unplaced, key=lambda j: order(j, ctx))
            unplaced.remove(job)
            view = self._find_node(job, views) or self._launch_for(job, unplaced, views)
            if view is None:
                continue  # stays queued; a later, smaller job may still fit (backfill)
            job.node_id = view.node.id
            view.used += job.gpus
            view.team = job.team
            ctx.usage[job.team] += job.gpus * job.estimated_minutes / 60  # fair share updates as we place

    # ---- helpers ---------------------------------------------------------------------

    def _load_views(self) -> list[NodeView]:
        views = {n.id: NodeView(n) for n in self.provider.alive_nodes()}
        placed = self.db.scalars(select(Job).where(Job.status.in_(ACTIVE_STATUSES), Job.node_id.is_not(None)))
        for job in placed:
            views[job.node_id].used += job.gpus
            views[job.node_id].team = job.team
        return list(views.values())

    def _tenant_ok(self, view: NodeView, job: Job) -> bool:
        """Teams may share a node if they fit; with sharing off a node holds one team at a time."""
        return self.settings.share_nodes_across_teams or view.team in (None, job.team)

    def _find_node(self, job: Job, views: list[NodeView]) -> NodeView | None:
        """Best fit among nodes that have room, may host this team, and are safe for this job."""
        spot_ok = spot_eligible(job, self.settings)
        fits = [
            v for v in views
            if v.node.state in (READY, LAUNCHING)
            and v.free >= job.gpus
            and self._tenant_ok(v, job)
            and (spot_ok or not v.node.interruptible)
        ]
        # Prefer nodes that are ready now, then the tightest fit.
        return min(fits, key=lambda v: (v.node.state != READY, v.free - job.gpus, v.node.id), default=None)

    def _launch_for(self, job: Job, unplaced: list[Job], views: list[NodeView]) -> NodeView | None:
        state = get_state(self.db)
        if state.now < state.launch_backoff_until:
            return None
        if len(views) >= self.settings.max_nodes and not self._evict_idle_node(views):
            return None
        # Size the node for this job plus the queued jobs that could share it (everyone's, or just
        # this team's when sharing is off). With `size_for_team_load` (default) also count what those
        # tenants already run: node slots are scarce (max 10), so busy load gets bigger nodes
        # instead of eating every slot with small ones.
        same_pool = lambda team: self.settings.share_nodes_across_teams or team == job.team  # noqa: E731
        demand = job.gpus + sum(j.gpus for j in unplaced if same_pool(j.team))
        if self.settings.size_for_team_load:
            demand += sum(v.used for v in views if v.team is not None and same_pool(v.team))
        node_type = choose_node_type(job.gpus, demand)
        try:
            node = self.provider.launch_node(node_type, spot_eligible(job, self.settings), job.team)
        except CapacityUnavailable:
            state.launch_backoff_until = state.now + self.settings.capacity_backoff_seconds
            return None
        view = NodeView(node)
        views.append(view)
        return view

    def _evict_idle_node(self, views: list[NodeView]) -> bool:
        """At the node limit: give back an empty ready node (too small/wrong kind) to make room."""
        empty = [v for v in views if v.node.state == READY and v.used == 0]
        if not empty:
            return False
        victim = min(empty, key=lambda v: v.node.gpus)
        self.provider.terminate_node(victim.node, "evicted")
        views.remove(victim)
        return True
