#!/usr/bin/env python3
"""Export completed public votes from the collector archive to GitHub-ready JSON."""
from __future__ import annotations

import argparse
import datetime as dt
import json
from pathlib import Path
import sqlite3
import subprocess
import sys

ROOT = Path(__file__).resolve().parents[1]
SOURCE = Path.home() / "congress-vote-live/data/archive.sqlite"
DATA = ROOT / "data"
sys.path.insert(0, str(ROOT / "scripts"))
from publisher import build_snapshot  # noqa: E402


def write_if_changed(path: Path, content: dict) -> bool:
    text = json.dumps(content, ensure_ascii=False, indent=2, sort_keys=True) + "\n"
    if path.exists() and path.read_text() == text:
        return False
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text)
    return True


def utc_day(value: str) -> str:
    parsed = dt.datetime.fromisoformat(value.replace("Z", "+00:00"))
    return parsed.astimezone(dt.timezone.utc).date().isoformat()


def export() -> tuple[int, int]:
    db = sqlite3.connect(f"file:{SOURCE}?mode=ro", uri=True)
    latest = {}
    for key, recorded_at, payload in db.execute("SELECT vote_key,recorded_at,payload FROM vote_snapshots ORDER BY id"):
        latest[key] = (recorded_at, json.loads(payload))
    all_events = {}
    for key, payload in db.execute("SELECT vote_key,payload FROM vote_events ORDER BY id"):
        all_events.setdefault(key, []).append(json.loads(payload))
    by_day = {}
    changed = 0
    for key, (recorded_at, vote) in latest.items():
        if vote.get("status") != "final":
            continue
        sanitized = build_snapshot({"votes": [vote], "events": all_events.get(key, []), "sources": {}})
        if not sanitized["votes"]:
            continue
        date = utc_day(vote.get("final_at") or recorded_at)
        record = {"schema_version": 1, "date_utc": date, "vote": sanitized["votes"][0],
                  "events": sorted(sanitized["events"], key=lambda item: item.get("occurred_at") or item.get("time") or "")}
        relative = f"{date}/{key}.json"
        previous_path = DATA / relative
        if previous_path.exists():
            previous = json.loads(previous_path.read_text())
            revisions = previous.get("revisions", [])
            if previous.get("vote") != record["vote"] or previous.get("events") != record["events"]:
                revisions = [*revisions, {"superseded_at": recorded_at, "vote": previous.get("vote"),
                                          "events": previous.get("events", [])}]
            if revisions:
                record["revisions"] = revisions
        by_day.setdefault(date, []).append({"key": key, "chamber": vote.get("chamber"),
                                             "measure": vote.get("measure"), "path": relative})
        changed += write_if_changed(DATA / relative, record)
    db.close()
    for date, votes in by_day.items():
        changed += write_if_changed(DATA / date / "index.json", {"schema_version": 1, "date_utc": date, "votes": sorted(votes, key=lambda item: item["key"])})
    changed += write_if_changed(DATA / "index.json", {"schema_version": 1, "days": [
        {"date_utc": date, "vote_count": len(by_day[date]), "path": f"{date}/index.json"}
        for date in sorted(by_day, reverse=True)]})
    return changed, sum(map(len, by_day.values()))


def publish():
    staged = subprocess.check_output(["git", "diff", "--cached", "--name-only"], cwd=ROOT, text=True).splitlines()
    if any(not name.startswith("data/") for name in staged):
        raise RuntimeError("Unrelated staged changes; archive push paused")
    subprocess.run(["git", "add", "data"], cwd=ROOT, check=True)
    if subprocess.run(["git", "diff", "--cached", "--quiet", "--", "data"], cwd=ROOT).returncode == 0:
        return False
    subprocess.run(["git", "commit", "-m", "Archive completed vote records"], cwd=ROOT, check=True)
    subprocess.run(["git", "push", "origin", "main"], cwd=ROOT, check=True)
    return True


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--push", action="store_true", help="Commit and push changed data files")
    args = parser.parse_args()
    changed, total = export()
    pushed = publish() if args.push else False
    print(f"Archive: {total} completed votes, {changed} changed files, pushed={pushed}", flush=True)
