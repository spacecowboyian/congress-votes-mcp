#!/usr/bin/env python3
"""Publish a sanitized vote snapshot from the Mac collector to the public Worker."""
from __future__ import annotations

import argparse
import datetime as dt
import hashlib
import json
import os
from pathlib import Path
import time
import urllib.error
import urllib.request

from congress_votes_local.session_gate import SessionGate

DATA = Path(os.environ.get("CONGRESS_VOTES_DATA_DIR", Path.home() / "congress-vote-live/data")).expanduser()
STATE = DATA / "live_state.json"
OUT = Path.home() / ".local/state/congress-votes-publisher"
CONFIG = Path.home() / ".config/congress-votes-mcp/publisher.env"
VOTE_FIELDS = {"key", "chamber", "measure", "description", "question", "status", "yeas", "nays", "present", "absent", "result", "source", "final_source", "tally_source", "tally_label", "started_at", "final_at", "updated_at", "created", "duration_seconds", "time_basis", "roll_number", "members", "parties"}
EVENT_FIELDS = {"id", "vote_key", "chamber", "kind", "text", "time", "occurred_at", "time_kind", "source", "label", "yeas", "nays", "member", "party", "state", "choice"}
session_gate = SessionGate(lambda url: urllib.request.urlopen(url, timeout=12).read())
DECISION_FIELDS = {"key", "chamber", "measure", "description", "outcome", "method", "at", "source"}


def utc_now() -> str:
    return dt.datetime.now(dt.timezone.utc).isoformat(timespec="seconds")


def public_url(value):
    return value if isinstance(value, str) and value.startswith("https://") else None


def select(obj, fields):
    return {key: obj[key] for key in sorted(fields) if key in obj}


def latest_time(values):
    parsed = []
    for value in values:
        if not isinstance(value, str):
            continue
        try:
            parsed.append((dt.datetime.fromisoformat(value.replace("Z", "+00:00")).astimezone(dt.timezone.utc), value))
        except ValueError:
            continue
    return max(parsed)[1] if parsed else None


def build_snapshot(state: dict) -> dict:
    votes = []
    for source in state.get("votes", []):
        vote = select(source, VOTE_FIELDS)
        if not vote.get("key") or vote.get("chamber") not in {"House", "Senate"}:
            continue
        vote["source"] = public_url(vote.get("source"))
        vote["final_source"] = public_url(vote.get("final_source"))
        vote["tally_source"] = public_url(vote.get("tally_source"))
        members = {}
        for member_id, member in (vote.get("members") or {}).items():
            if isinstance(member, dict):
                public_member = select(member, {"name", "party", "state", "choice", "id", "source"})
                if "source" in public_member:
                    public_member["source"] = public_url(public_member["source"])
                members[str(member_id)] = public_member
        vote["members"] = members
        votes.append(vote)
    events = []
    for item in state.get("events", []):
        event = select(item, EVENT_FIELDS)
        event["source"] = public_url(event.get("source"))
        if event.get("vote_key") and event.get("kind"):
            events.append(event)
    decisions = []
    for item in state.get("decisions", []):
        decision = select(item, DECISION_FIELDS)
        decision["source"] = public_url(decision.get("source"))
        if decision.get("measure"):
            decisions.append(decision)
    sources = {name: select(info, {"status", "detail", "checked"}) for name, info in state.get("sources", {}).items() if isinstance(info, dict)}
    checks = [value.get("checked") for value in sources.values() if value.get("checked")]
    last_checked = latest_time(checks) or state.get("updated") or utc_now()
    observed = latest_time(e.get("occurred_at") or e.get("time") for e in events)
    active = [v["key"] for v in votes if v.get("status") == "live"]
    return {"schema_version": 1, "publisher": "congress-votes-mcp", "status": "active" if active else "idle",
            "observed_at": observed, "last_checked_at": last_checked,
            "freshness_window_seconds": 30, "active_votes": active, "source_status": sources,
            "votes": votes, "events": events, "decisions": decisions}


def semantic_digest(snapshot: dict) -> str:
    semantic = {**snapshot, "source_status": {
        name: {"status": info.get("status")}
        for name, info in snapshot["source_status"].items()
    }}
    semantic.pop("last_checked_at")
    data = json.dumps(semantic, ensure_ascii=False, sort_keys=True, separators=(",", ":")).encode()
    return hashlib.sha256(data).hexdigest()


def config() -> dict:
    values = {}
    try:
        for line in CONFIG.read_text().splitlines():
            line = line.strip()
            if not line or line.startswith("#") or "=" not in line:
                continue
            key, value = line.split("=", 1)
            values[key.strip()] = value.strip().strip('"').strip("'")
    except FileNotFoundError:
        pass
    for key in ("ENDPOINT", "PUBLISH_TOKEN"):
        if os.environ.get(key):
            values[key] = os.environ[key]
    return values


def save_local(snapshot: dict, meaningful_hash: str, previous_hash: str | None):
    OUT.mkdir(parents=True, exist_ok=True)
    temp = OUT / "latest.json.tmp"
    temp.write_text(json.dumps(snapshot, ensure_ascii=False, separators=(",", ":")))
    temp.replace(OUT / "latest.json")
    if meaningful_hash != previous_hash:
        entry = {"recorded_at": snapshot["published_at"], "snapshot_id": meaningful_hash,
                 "status": snapshot["status"], "active_votes": snapshot["active_votes"],
                 "vote_count": len(snapshot["votes"]), "event_count": len(snapshot["events"])}
        with (OUT / "publication-events.jsonl").open("a") as stream:
            stream.write(json.dumps(entry) + "\n")


def upload(snapshot: dict, settings: dict):
    endpoint = settings.get("ENDPOINT", "")
    token = settings.get("PUBLISH_TOKEN", "")
    if not (endpoint.startswith("https://") or endpoint.startswith("http://127.0.0.1:") or endpoint.startswith("http://localhost:")) or not token:
        raise RuntimeError("Publisher endpoint or token is not configured")
    data = json.dumps(snapshot, ensure_ascii=False, separators=(",", ":")).encode()
    request = urllib.request.Request(endpoint.rstrip("/") + "/v1/latest.json", data=data, method="PUT",
                                     headers={"Authorization": "Bearer " + token,
                                              "Content-Type": "application/json", "User-Agent": "congress-votes-publisher/0.1"})
    with urllib.request.urlopen(request, timeout=15) as response:
        if response.status != 200:
            raise RuntimeError(f"Unexpected HTTP {response.status}")
        return json.load(response)


def should_publish(snapshot: dict, digest: str, previous_hash: str | None,
                   last_success: float, gate_open: bool) -> bool:
    # Sync once after startup and whenever the vote record changes, including
    # official results or corrections published after a chamber adjourns.
    if previous_hash is None or digest != previous_hash:
        return True
    if not gate_open:
        return False
    interval = 10 if snapshot["active_votes"] else 60
    return time.monotonic() - last_success >= interval


def run(once=False, dry_run=False):
    previous_hash = None
    last_success = 0.0
    while True:
        try:
            state = json.loads(STATE.read_text())
            snapshot = build_snapshot(state)
            gate_open = session_gate.is_open("House") or session_gate.is_open("Senate")
            snapshot["monitoring_status"] = "open" if gate_open else "paused"
            digest = semantic_digest(snapshot)
            active = bool(snapshot["active_votes"])
            due = should_publish(snapshot, digest, previous_hash, last_success, gate_open)
            if due or (once and dry_run):
                snapshot["snapshot_id"] = digest
                snapshot["published_at"] = utc_now()
                save_local(snapshot, digest, previous_hash)
                if dry_run:
                    print(json.dumps({"snapshot_id": digest, "bytes": len(json.dumps(snapshot).encode()), "votes": len(snapshot["votes"]), "events": len(snapshot["events"]), "active": active}))
                else:
                    result = upload(snapshot, config())
                    last_success = time.monotonic()
                    print(f"Published {snapshot['published_at']} · {len(snapshot['votes'])} votes · {len(snapshot['events'])} events · {result['archived_votes_changed']} history changes", flush=True)
                previous_hash = digest
        except (OSError, ValueError, RuntimeError, urllib.error.URLError) as exc:
            print(f"{utc_now()} publisher retrying: {exc}", flush=True)
            if once:
                raise
        if once:
            return
        time.sleep(5)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--once", action="store_true")
    parser.add_argument("--dry-run", action="store_true")
    args = parser.parse_args()
    run(args.once, args.dry_run)
