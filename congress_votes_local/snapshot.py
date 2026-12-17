"""Read-only public view of the collector's local state."""

from __future__ import annotations

import datetime as dt


def timestamp(value):
    try:
        return dt.datetime.fromisoformat(value.replace("Z", "+00:00")).timestamp()
    except (AttributeError, ValueError):
        return 0


def public_snapshot(state):
    if not state:
        return {"schema_version": 1, "status": "unavailable", "votes": [], "events": [],
                "active_votes": [], "source_status": {}, "freshness": {"status": "unavailable", "age_seconds": None}}
    votes = state.get("votes", [])
    events = state.get("events", [])
    sources = state.get("sources", {})
    active = [vote["key"] for vote in votes if vote.get("status") == "live"]
    last_checked = max((item.get("checked") for item in sources.values() if isinstance(item, dict) and item.get("checked")),
                       key=timestamp, default=state.get("updated"))
    age = max(0, round(dt.datetime.now(dt.timezone.utc).timestamp() - timestamp(last_checked))) if timestamp(last_checked) else None
    window = 30 if active else 120
    failed = [name for name, item in sources.items() if isinstance(item, dict) and item.get("status") not in {"connected", "paused"}]
    freshness = {"status": "unavailable" if age is None else "stale" if age > window or failed else "current",
                 "age_seconds": age, "window_seconds": window, "failed_sources": failed}
    return {"schema_version": 1, "status": "active" if active else "idle", "votes": votes, "events": events,
            "decisions": state.get("decisions", []), "active_votes": active, "source_status": sources,
            "last_checked_at": last_checked, "published_at": state.get("updated"), "freshness": freshness}
