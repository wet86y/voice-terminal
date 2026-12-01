"""Model-facing event times; delivery time never substitutes capture time."""
from datetime import datetime, timezone


def event_time(value):
    if isinstance(value, (float, int)):
        moment = datetime.fromtimestamp(value, timezone.utc).astimezone()
    else:
        moment = datetime.fromisoformat(value.replace("Z", "+00:00"))
        if moment.tzinfo is None:
            raise ValueError("事件时间必须携带时区")
        moment = moment.astimezone()
    return moment.isoformat(timespec="milliseconds")
