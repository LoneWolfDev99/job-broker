"""Settings. Every field can be overridden with a BROKER_<NAME> environment variable."""
import os
from dataclasses import dataclass, fields


@dataclass(frozen=True)
class Settings:
    # storage
    db_url: str = "sqlite:///data/broker.db"
    # scheduling
    policy: str = "fair"  # "fair" or "fifo"
    idle_minutes: int = 10  # reap a node idle for longer than this
    max_nodes: int = 10
    share_nodes_across_teams: bool = True  # False = one team per node at a time (strict isolation)
    size_for_team_load: bool = True  # bigger nodes for busy teams: faster, but more stranded GPUs
    aging_minutes: int = 60  # a waiting job gains one priority level per this many minutes
    fair_share_window_hours: int = 24
    capacity_backoff_seconds: int = 120  # pause launches after CapacityUnavailable
    # spot (interruptible) nodes
    use_spot: bool = True
    spot_max_estimate_minutes: int = 60  # only short jobs go on spot nodes
    # fake provider behaviour
    seed: int = 42
    launch_failure_rate: float = 0.03
    capacity_burst_prob: float = 0.03
    spot_interruptions_per_hour: float = 0.05
    # simulated clock
    sim_start: str = "2025-03-03T00:00:00Z"

    @classmethod
    def from_env(cls) -> "Settings":
        values = {}
        for f in fields(cls):
            raw = os.environ.get("BROKER_" + f.name.upper())
            if raw is None:
                continue
            kind = type(getattr(cls, f.name))
            values[f.name] = (raw.lower() in ("1", "true", "yes")) if kind is bool else kind(raw)
        return cls(**values)
