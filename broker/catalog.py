"""Static facts: node types, prices, job statuses, priorities."""
from dataclasses import dataclass


@dataclass(frozen=True)
class NodeType:
    name: str
    gpus: int
    price_per_hour: float


NODE_TYPES = {
    t.name: t
    for t in (
        NodeType("gpu-s", 1, 1.00),
        NodeType("gpu-m", 4, 4.50),
        NodeType("gpu-l", 8, 8.50),
    )
}

SPOT_PRICE_FACTOR = 0.35  # interruptible nodes cost 35% of on-demand
MIN_BILLED_SECONDS = 10 * 60  # every node is billed at least 10 minutes
VALID_GPUS = (1, 2, 4, 8)
MAX_NODES_HARD_LIMIT = 10

PRIORITY_RANK = {"low": 0, "normal": 1, "high": 2}

# Job statuses
QUEUED, RUNNING, SUCCEEDED, FAILED, CANCELLED = (
    "queued", "running", "succeeded", "failed", "cancelled",
)
ACTIVE_STATUSES = (QUEUED, RUNNING)
FINAL_STATUSES = (SUCCEEDED, FAILED, CANCELLED)

# Node states
LAUNCHING, READY, DRAINING, TERMINATED, LAUNCH_FAILED = (
    "launching", "ready", "draining", "terminated", "failed",
)
ALIVE_STATES = (LAUNCHING, READY, DRAINING)


def price_per_second(node_type: str, interruptible: bool) -> float:
    price = NODE_TYPES[node_type].price_per_hour
    if interruptible:
        price *= SPOT_PRICE_FACTOR
    return price / 3600
