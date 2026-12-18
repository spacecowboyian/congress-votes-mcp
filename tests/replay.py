"""Replay vote stages into a local Wrangler server. Never point at production."""
import datetime as dt
import json
import os
import urllib.error
import urllib.request
from zoneinfo import ZoneInfo

BASE = os.getenv("ENDPOINT", "http://127.0.0.1:8788").rstrip("/")
TOKEN = os.getenv("PUBLISH_TOKEN", "test-token")
if BASE not in {"http://127.0.0.1:8788", "http://localhost:8788"}:
    raise SystemExit("Replay is restricted to local Wrangler on port 8788")


def request(path, method="GET", body=None, token=None):
    headers = {"Content-Type": "application/json"}
    if token:
        headers["Authorization"] = "Bearer " + token
    if path == "/mcp":
        headers["Accept"] = "application/json, text/event-stream"
    req = urllib.request.Request(BASE + path, data=json.dumps(body).encode() if body is not None else None, method=method, headers=headers)
    try:
        with urllib.request.urlopen(req, timeout=10) as response:
            return response.status, json.load(response)
    except urllib.error.HTTPError as exc:
        return exc.code, json.load(exc)


def main():
    now = dt.datetime.now(dt.timezone.utc) - dt.timedelta(seconds=45)
    stamp = lambda seconds: (now + dt.timedelta(seconds=seconds)).isoformat(timespec="seconds")
    key = "senate-test-1"
    vote = {"key": key, "chamber": "Senate", "measure": "S. Test", "description": "Local replay fixture", "question": "On passage", "status": "live", "yeas": 0, "nays": 0, "source": "https://www.senate.gov/"}
    snapshot = {"schema_version": 1, "status": "idle", "active_votes": [], "votes": [], "events": [], "decisions": [], "source_status": {"Senate webcast": {"status": "connected"}}, "freshness_window_seconds": 30, "last_checked_at": stamp(0)}
    stages = []
    for index, stage in enumerate(("idle", "active", "tally", "source_error", "official")):
        current = json.loads(json.dumps(snapshot))
        current["published_at"] = stamp(index * 2)
        current["last_checked_at"] = stamp(index * 2)
        if stage != "idle":
            current["votes"] = [{**vote, "yeas": 67 if index >= 2 else 0, "nays": 12 if index >= 2 else 0, "status": "final" if stage == "official" else "live", "started_at": stamp(2), **({"final_at": stamp(8)} if stage == "official" else {})}]
            current["active_votes"] = [] if stage == "official" else [key]
            current["status"] = "idle" if stage == "official" else "active"
            current["events"] = [{"id": "fixture-1", "vote_key": key, "kind": "tally", "occurred_at": stamp(2), "source": "https://www.senate.gov/"}]
        if stage == "source_error":
            current["source_status"]["Senate webcast"]["status"] = "error"
        if stage == "official":
            for number in (379, 380):
                current["votes"].append({"key": f"house-test-{number}", "chamber": "House", "measure": "H.R. 185", "description": f"Local House roll {number}", "question": "On passage", "status": "final", "yeas": 415, "nays": 5, "roll_number": number, "final_at": stamp(8), "source": f"https://clerk.house.gov/evs/2026/roll{number}.xml"})
            current["source_status"]["House Clerk"] = {"status": "connected"}
            current["source_status"]["Senate roll calls"] = {"status": "connected"}
        code, result = request("/v1/latest.json", "PUT", current, TOKEN)
        assert code == 200, (stage, code, result)
        code, readback = request("/v1/latest.json")
        assert code == 200 and readback["status"] == current["status"]
        if stage == "source_error":
            assert readback["freshness"]["status"] == "stale"
        stages.append(stage)
    assert request("/v1/latest.json", "PUT", current)[0] == 401
    assert request("/v1/latest.json", "PUT", current, TOKEN)[0] == 409
    assert request("/v1/latest.json", "PUT", {"bad": True}, TOKEN)[0] == 400
    rpc = {"jsonrpc": "2.0", "id": 1, "method": "tools/call", "params": {"name": "search_past_votes", "arguments": {"query": "S. Test"}}}
    code, result = request("/mcp", "POST", rpc)
    assert code == 200 and result["result"]["structuredContent"]["results"][0]["key"] == key
    day = now.astimezone(ZoneInfo("America/New_York")).date().isoformat()
    code, daily = request(f"/v1/votes?date={day}")
    assert code == 200 and {key, "house-test-379", "house-test-380"}.issubset({v["key"] for v in daily["votes"]})
    rpc = {"jsonrpc": "2.0", "id": 2, "method": "tools/call", "params": {"name": "watch_votes", "arguments": {"date": day}}}
    code, result = request("/mcp", "POST", rpc)
    assert code == 200 and len(result["result"]["structuredContent"]["votes"]) >= 3
    print("Replay passed:", " → ".join(stages), "; auth, stale, archive and daily multi-vote queries passed")


if __name__ == "__main__":
    main()
