"""Time is stored as integer UTC epoch seconds; these helpers convert at the edges."""
from datetime import datetime, timezone


def parse_time(text: str) -> int:
    """ISO-8601 -> epoch seconds. Accepts 'Z' and any UTC offset; naive times are UTC."""
    dt = datetime.fromisoformat(text.strip().replace("Z", "+00:00"))
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return int(dt.timestamp())


def iso(epoch: int | None) -> str | None:
    if epoch is None:
        return None
    return datetime.fromtimestamp(epoch, tz=timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
