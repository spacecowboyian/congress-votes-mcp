#!/usr/bin/env python3
"""Export committed official vote results to a reviewable Git branch."""
from __future__ import annotations

import argparse
from collections import Counter
import datetime as dt
import fcntl
import hashlib
import json
import os
from pathlib import Path
from pathlib import PurePosixPath
import re
import sqlite3
import subprocess
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
import xml.etree.ElementTree as ET

ROOT = Path(__file__).resolve().parents[1]
SOURCE = Path(os.environ.get(
    "CONGRESS_VOTES_DATA_DIR", Path.home() / ".local/share/congress-votes",
)).expanduser() / "archive.sqlite"
DATA = ROOT / "data"
BRANCH = "archive/official-votes"
STATE = Path(os.environ.get(
    "CONGRESS_VOTES_ARCHIVE_STATE_DIR",
    Path.home() / ".local/state/congress-votes-archive",
)).expanduser()
WORKTREE = STATE / "worktree"
LOCK = STATE / "export.lock"
sys.path.insert(0, str(ROOT / "scripts"))
from publisher import build_snapshot  # noqa: E402


def write_if_changed(path: Path, content: dict) -> bool:
    text = json.dumps(content, ensure_ascii=False, indent=2, sort_keys=True) + "\n"
    if path.exists() and path.read_text() == text:
        return False
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = path.with_suffix(path.suffix + ".tmp")
    temporary.write_text(text)
    temporary.replace(path)
    return True


def utc_day(value: str) -> str:
    parsed = dt.datetime.fromisoformat(value.replace("Z", "+00:00"))
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=dt.timezone.utc)
    return parsed.astimezone(dt.timezone.utc).date().isoformat()


def _official_url(url: str) -> tuple[str, str] | None:
    parsed = urllib.parse.urlsplit(url or "")
    if parsed.scheme != "https" or parsed.query or parsed.fragment or parsed.port:
        return None
    match = re.fullmatch(r"/evs/(\d{4})/roll(\d{1,3})\.xml", parsed.path)
    if parsed.hostname == "clerk.house.gov" and match:
        year, roll = match.groups()
        return f"house-{int(year)}-{int(roll)}", "House"
    match = re.fullmatch(
        r"/legislative/LIS/roll_call_votes/vote(\d{3})(\d)/vote_(\d{3})_(\d)_([0-9]{5})\.xml",
        parsed.path,
    )
    if parsed.hostname == "www.senate.gov" and match:
        congress, session, congress_file, session_file, roll = match.groups()
        if congress != congress_file or session != session_file:
            return None
        return f"senate-{int(congress)}-{int(session)}-{int(roll)}", "Senate"
    return None


def fetch_detail(url: str) -> bytes:
    host = urllib.parse.urlsplit(url).hostname
    request = urllib.request.Request(
        url, headers={"User-Agent": "congress-votes-archive/1.0", "Cache-Control": "no-cache"},
    )
    with urllib.request.urlopen(request, timeout=15) as response:
        if urllib.parse.urlsplit(response.geturl()).hostname != host:
            raise ValueError("Official detail URL redirected to a different host")
        return response.read()


def _text(root: ET.Element, path: str) -> str | None:
    node = root.find(path)
    return " ".join((node.text or "").split()) if node is not None and node.text else None


def _choice(value: str) -> str:
    return {"aye": "yea", "yes": "yea", "no": "nay"}.get(value.strip().lower(), value.strip().lower())


def _verify_detail(url: str, identity: str, chamber: str, vote: dict,
                   fetcher=fetch_detail) -> bool:
    source_identity = _official_url(url)
    if source_identity != (identity, chamber):
        return False
    try:
        root = ET.fromstring(fetcher(url))
    except (OSError, ValueError, ET.ParseError, urllib.error.URLError):
        return False

    candidate_verified = False
    if chamber == "House":
        metadata = root.find("vote-metadata")
        totals = root.find("./vote-metadata/vote-totals/totals-by-vote")
        candidate_totals = root.findall("./vote-metadata/vote-totals/totals-by-candidate")
        if metadata is None or (totals is None and not candidate_totals):
            return False
        year, roll = identity.split("-")[1:]
        if metadata.findtext("rollcall-num") != str(int(roll)):
            return False
        if metadata.findtext("congress-num") and int(metadata.findtext("congress-num")) != (int(year) - 1789) // 2 + 1:
            return False
        values = {}
        if totals is not None:
            values = {
                "yeas": _text(totals, "yea-total") or "0",
                "nays": _text(totals, "nay-total") or "0",
                "present": _text(totals, "present-total") or "0",
                "absent": _text(totals, "not-voting-total") or "0",
            }
        else:
            choices = {}
            for node in candidate_totals:
                label = _text(node, "candidate")
                count = _text(node, "candidate-total")
                if not label or count is None:
                    return False
                try:
                    choices[label] = int(count)
                except ValueError:
                    return False
            for label, tags in (("Present", ("present-total",)),
                                ("Not Voting", ("not-voting-total", "absent-total"))):
                for tag in tags:
                    count = root.findtext(f"./vote-metadata/vote-totals/{tag}")
                    if count is not None:
                        choices[label] = int(count)
                        break
            if vote.get("choice_totals") != choices:
                return False
            candidate_verified = True
            values = {"yeas": None, "nays": None, "present": None, "absent": None}
        source_members = {}
        for node in root.findall("./vote-data/recorded-vote"):
            legislator = node.find("legislator")
            if legislator is not None:
                member_id = legislator.attrib.get("name-id") or (legislator.text or "")
                source_members[member_id] = _text(node, "vote") or "Not Voting"
    else:
        congress, session, roll = identity.split("-")[1:]
        source_congress = _text(root, ".//congress")
        source_session = _text(root, ".//session")
        source_roll = _text(root, ".//vote_number") or _text(root, ".//vote-number")
        if source_congress and not re.search(rf"\b{congress}(?:st|nd|rd|th)?\b", source_congress, re.I):
            return False
        if source_session and not re.search(rf"\b{session}(?:st|nd|rd|th)?\b", source_session, re.I):
            return False
        if source_roll and re.sub(r"\D", "", source_roll) != roll:
            return False
        if not source_roll:
            return False
        values = {
            "yeas": _text(root, ".//count/yeas") or "0",
            "nays": _text(root, ".//count/nays") or "0",
            "present": _text(root, ".//count/present") or "0",
            "absent": _text(root, ".//count/absent") or "0",
        }
        source_members = {}
        for node in root.findall(".//members/member"):
            member_id = _text(node, "lis_member_id")
            if member_id:
                source_members[member_id] = _text(node, "vote_cast") or "Not Voting"

    if vote.get("chamber") != chamber or int(vote.get("roll_number") or -1) != int(identity.split("-")[-1]):
        return False
    verified_counts = int(candidate_verified)
    for field, value in values.items():
        if vote.get(field) is not None:
            if value is None:
                return False
            try:
                if int(value) != int(vote[field]):
                    return False
            except (TypeError, ValueError):
                return False
            verified_counts += 1
    if not verified_counts:
        return False
    saved_members = vote.get("members") or {}
    if saved_members:
        if set(saved_members) != set(source_members):
            return False
        for member_id, member in saved_members.items():
            if _choice(member.get("choice", "")) != _choice(source_members[member_id]):
                return False
    return True


def _refreshed_vote(vote: dict, identity: str, detail: bytes) -> dict | None:
    source_url = vote.get("final_source") or vote.get("source")
    if _official_url(source_url or "") != (identity, vote.get("chamber")):
        return None
    try:
        root = ET.fromstring(detail)
    except ET.ParseError:
        return None
    updated = dict(vote)
    if vote["chamber"] == "House":
        metadata = root.find("vote-metadata")
        totals = root.find("./vote-metadata/vote-totals/totals-by-vote")
        if metadata is None or totals is None:
            return None
        year, roll = identity.split("-")[1:]
        if metadata.findtext("rollcall-num") != str(int(roll)):
            return None
        if metadata.findtext("congress-num") and int(metadata.findtext("congress-num")) != (int(year) - 1789) // 2 + 1:
            return None
        fields = {
            "yeas": "yea-total", "nays": "nay-total",
            "present": "present-total", "absent": "not-voting-total",
        }
        source_members = {}
        for node in root.findall("./vote-data/recorded-vote"):
            legislator = node.find("legislator")
            if legislator is not None:
                member_id = legislator.attrib.get("name-id") or (legislator.text or "")
                source_members[member_id] = _text(node, "vote") or "Not Voting"
        result = metadata.findtext("vote-result")
        vote_type = _text(metadata, "vote-type")
    else:
        congress, session, roll = identity.split("-")[1:]
        source_congress = _text(root, ".//congress")
        source_session = _text(root, ".//session")
        source_roll = _text(root, ".//vote_number") or _text(root, ".//vote-number")
        if source_congress and not re.search(rf"\b{congress}(?:st|nd|rd|th)?\b", source_congress, re.I):
            return None
        if source_session and not re.search(rf"\b{session}(?:st|nd|rd|th)?\b", source_session, re.I):
            return None
        if not source_roll or re.sub(r"\D", "", source_roll) != roll:
            return None
        fields = {
            "yeas": "yeas", "nays": "nays",
            "present": "present", "absent": "absent",
        }
        source_members = {}
        for node in root.findall(".//members/member"):
            member_id = _text(node, "lis_member_id")
            if member_id:
                source_members[member_id] = _text(node, "vote_cast") or "Not Voting"
        result = _text(root, ".//vote_result")
        vote_type = None
        totals = root.find(".//count")
        if totals is None:
            return None
    for field, source_field in fields.items():
        value = _text(totals, source_field)
        if value is not None:
            try:
                updated[field] = int(value)
            except ValueError:
                return None
    if result:
        updated["result"] = result
    if vote_type:
        updated["vote_type"] = vote_type
    if source_members:
        old_members = vote.get("members") or {}
        updated["members"] = {
            member_id: {
                **old_members.get(member_id, {"id": member_id}),
                "id": member_id,
                "choice": choice,
            }
            for member_id, choice in source_members.items()
        }
        if "choice_totals" in vote:
            updated["choice_totals"] = dict(sorted(Counter(source_members.values()).items()))
    return updated


def revalidate_known(source: Path = SOURCE, detail_fetcher=fetch_detail, limit: int = 20,
                     interval_seconds: int = 300) -> int:
    """Recheck a bounded rotating batch of previously committed official identities."""
    now = dt.datetime.now(dt.timezone.utc)
    cutoff = (now - dt.timedelta(seconds=interval_seconds)).isoformat(timespec="seconds")
    with sqlite3.connect(source) as db:
        db.execute("""
            CREATE TABLE IF NOT EXISTS official_revalidation (
                official_identity TEXT PRIMARY KEY, checked_at TEXT NOT NULL,
                detail_sha256 TEXT NOT NULL
            )
        """)
        db.execute("""
            CREATE TABLE IF NOT EXISTS official_revalidation_cursor (
                singleton INTEGER PRIMARY KEY CHECK (singleton=1),
                last_identity TEXT NOT NULL
            )
        """)
        db.execute(
            "INSERT OR IGNORE INTO official_revalidation_cursor(singleton,last_identity) VALUES (1,'')")
        last_identity = db.execute(
            "SELECT last_identity FROM official_revalidation_cursor WHERE singleton=1"
        ).fetchone()[0]
        query = """
            SELECT s.id,s.recorded_at,s.vote_key,s.payload
            FROM vote_snapshots s
            WHERE json_extract(s.payload,'$.official_identity') IS NOT NULL
              AND s.id=(SELECT MAX(s2.id) FROM vote_snapshots s2
                        WHERE json_extract(s2.payload,'$.official_identity')=
                              json_extract(s.payload,'$.official_identity'))
              AND json_extract(s.payload,'$.official_identity') {cursor_op} ?
              AND NOT EXISTS (SELECT 1 FROM official_revalidation r
                              WHERE r.official_identity=json_extract(s.payload,'$.official_identity')
                                AND r.checked_at>=?)
            ORDER BY COALESCE((SELECT checked_at FROM official_revalidation r
                               WHERE r.official_identity=json_extract(s.payload,'$.official_identity')),''),
                     json_extract(s.payload,'$.official_identity')
            LIMIT ?
        """
        rows = list(db.execute(query.format(cursor_op=">"), (last_identity, cutoff, limit)))
        if len(rows) < limit:
            rows.extend(db.execute(
                query.format(cursor_op="<="), (last_identity, cutoff, limit - len(rows))))
        changed = 0
        for row_id, recorded_at, stored_key, payload in rows:
            vote = json.loads(payload)
            identity = vote["official_identity"]
            url = vote.get("final_source") or vote.get("source")
            if _official_url(url or "") != (identity, vote.get("chamber")):
                with db:
                    db.execute(
                        "UPDATE official_revalidation_cursor SET last_identity=? WHERE singleton=1",
                        (identity,),
                    )
                continue
            try:
                detail = detail_fetcher(url)
                refreshed = _refreshed_vote(vote, identity, detail)
                if refreshed is None:
                    refreshed = vote
            except (OSError, ValueError, ET.ParseError, urllib.error.URLError):
                with db:
                    db.execute(
                        "UPDATE official_revalidation_cursor SET last_identity=? WHERE singleton=1",
                        (identity,),
                    )
                continue
            digest = hashlib.sha256(detail).hexdigest()
            stable = lambda item: {
                key: value for key, value in item.items()
                if key not in {"created", "updated_at", "started_at", "official_identity",
                               "official_pair_id", "official_evidence"}
            }
            if stable(refreshed) != stable(vote):
                evidence = {
                    "url": url, "observed_at": now.isoformat(timespec="seconds"),
                    "sha256": digest, "detail": detail.decode("utf-8", "replace"),
                }
                previous_pair_id = vote.get("official_pair_id")
                digest_input = json.dumps({
                    "identity": identity, "previous_pair_id": previous_pair_id,
                    "vote": stable(refreshed), "evidence_sha256": digest,
                }, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
                pair_id = hashlib.sha256(digest_input.encode()).hexdigest()
                refreshed.update({
                    "official_identity": identity, "official_pair_id": pair_id,
                    "official_evidence": evidence,
                })
                with db:
                    db.execute(
                        "INSERT INTO official_publication_queue"
                        "(pair_id,official_identity,vote_key,created_at,previous_pair_id,evidence_json) "
                        "VALUES (?,?,?,?,?,?)",
                        (pair_id, identity, stored_key, evidence["observed_at"], previous_pair_id,
                         json.dumps(evidence, ensure_ascii=False)),
                    )
                    event = {
                        "id": f"revalidation-{pair_id}", "kind": "correction",
                        "chamber": vote["chamber"], "vote_key": stored_key,
                        "text": f"Official source correction for {identity}",
                        "time": evidence["observed_at"], "occurred_at": vote.get("final_at"),
                        "time_kind": "official", "source": url, "label": "Official correction",
                        "yeas": refreshed.get("yeas"), "nays": refreshed.get("nays"),
                        "official_identity": identity, "official_pair_id": pair_id,
                        "official_evidence_sha256": digest,
                    }
                    db.execute(
                        "INSERT INTO vote_snapshots(recorded_at,vote_key,payload) VALUES (?,?,?)",
                        (evidence["observed_at"], stored_key,
                         json.dumps(refreshed, ensure_ascii=False)),
                    )
                    db.execute(
                        "INSERT INTO vote_events(recorded_at,chamber,vote_key,payload) VALUES (?,?,?,?)",
                        (evidence["observed_at"], vote["chamber"], stored_key,
                         json.dumps(event, ensure_ascii=False)),
                    )
                changed += 1
            with db:
                db.execute(
                    "INSERT INTO official_revalidation(official_identity,checked_at,detail_sha256) "
                    "VALUES (?,?,?) ON CONFLICT(official_identity) DO UPDATE SET "
                    "checked_at=excluded.checked_at,detail_sha256=excluded.detail_sha256",
                    (identity, now.isoformat(timespec="seconds"), digest),
                )
                db.execute(
                    "UPDATE official_revalidation_cursor SET last_identity=? WHERE singleton=1",
                    (identity,),
                )
    return changed


def _read_archive(data_dir: Path):
    root_path = data_dir / "index.json"
    try:
        root_index = json.loads(root_path.read_text())
    except (OSError, ValueError):
        root_index = {"schema_version": 1, "days": []}
    days = {item.get("date_utc"): item for item in root_index.get("days", [])
            if isinstance(item, dict) and item.get("date_utc") and item.get("path")}
    paths_by_key = {}
    indexes = {}
    for day, item in days.items():
        if item["path"] != f"{day}/index.json":
            continue
        try:
            index = json.loads((data_dir / item["path"]).read_text())
        except (OSError, ValueError):
            continue
        if index.get("date_utc") != day or not isinstance(index.get("votes"), list):
            continue
        indexes[day] = index
        days[day] = {
            "date_utc": day, "vote_count": len(index["votes"]),
            "path": f"{day}/index.json",
        }
        for entry in index.get("votes", []):
            if isinstance(entry, dict) and entry.get("key") and entry.get("path"):
                paths_by_key[entry["key"]] = entry["path"]
    for path in data_dir.glob("????-??-??/index.json"):
        day = path.parent.name
        if not re.fullmatch(r"\d{4}-\d{2}-\d{2}", day) or day in indexes:
            continue
        try:
            index = json.loads(path.read_text())
        except (OSError, ValueError):
            continue
        if index.get("date_utc") != day or not isinstance(index.get("votes"), list):
            continue
        indexes[day] = index
        days[day] = {
            "date_utc": day, "vote_count": len(index["votes"]),
            "path": f"{day}/index.json",
        }
        for entry in index.get("votes", []):
            if isinstance(entry, dict) and entry.get("key") and entry.get("path"):
                paths_by_key[entry["key"]] = entry["path"]
    return root_index, days, indexes, paths_by_key


def _readonly_db(source: Path):
    return sqlite3.connect(f"{source.resolve().as_uri()}?mode=ro", uri=True)


def export(source: Path = SOURCE, data_dir: Path = DATA, detail_fetcher=fetch_detail):
    """Export each verified, committed official transition in queue order."""
    db = _readonly_db(source)
    db.row_factory = sqlite3.Row
    try:
        db.execute("BEGIN")
        queue = list(db.execute(
            "SELECT rowid AS queue_order,* FROM official_publication_queue ORDER BY rowid"
        ))
        snapshots = {}
        for row in db.execute("SELECT id,recorded_at,vote_key,payload FROM vote_snapshots ORDER BY id"):
            vote = json.loads(row["payload"])
            pair_id = vote.get("official_pair_id")
            identity = vote.get("official_identity")
            if pair_id and identity:
                snapshots[pair_id] = (row["id"], row["recorded_at"], row["vote_key"], vote)
        events = {}
        for row in db.execute("SELECT id,recorded_at,vote_key,payload FROM vote_events ORDER BY id"):
            event = json.loads(row["payload"])
            pair_id = event.get("official_pair_id")
            if pair_id:
                events[pair_id] = (row["id"], row["recorded_at"], row["vote_key"], event)
        db.commit()
    except Exception:
        db.rollback()
        db.close()
        raise
    db.close()

    root_index, days, indexes, paths_by_key = _read_archive(data_dir)
    changed = 0
    published_pairs = set()
    exported_count = 0
    history_events = {}

    for queue_row in queue:
        pair_id = queue_row["pair_id"]
        identity = queue_row["official_identity"]
        snapshot_row = snapshots.get(pair_id)
        event_row = events.get(pair_id)
        if not snapshot_row or not event_row:
            continue
        snapshot_id, recorded_at, stored_key, vote = snapshot_row
        _, event_recorded_at, event_key, official_event = event_row
        try:
            evidence = json.loads(queue_row["evidence_json"] or "{}")
        except (TypeError, ValueError):
            continue
        source_url = vote.get("final_source") or vote.get("source")
        if (vote.get("status") != "final" or vote.get("official_identity") != identity
                or vote.get("official_pair_id") != pair_id
                or vote.get("key") != queue_row["vote_key"]
                or not re.fullmatch(r"(?:house-\d{4}-\d+|senate-\d+-\d+-\d+)", identity)
                or official_event.get("official_identity") != identity
                or official_event.get("official_pair_id") != pair_id
                or official_event.get("vote_key") != queue_row["vote_key"]
                or official_event.get("kind") not in {"official", "correction"}
                or official_event.get("source") != source_url
                or evidence.get("url") != source_url
                or not isinstance(evidence.get("detail"), str)
                or hashlib.sha256(evidence["detail"].encode("utf-8")).hexdigest() != evidence.get("sha256")
                or vote.get("official_evidence", {}).get("sha256") != evidence.get("sha256")
                or not _verify_detail(
                    source_url or "", identity, vote.get("chamber"), vote,
                    lambda _url, detail=evidence.get("detail", ""): detail.encode("utf-8"),
                )):
            continue
        if event_key != queue_row["vote_key"]:
            continue
        history_events.setdefault(identity, []).append(official_event)
        if queue_row["published_at"] is not None:
            continue
        eligible_events = history_events[identity]
        sanitized = build_snapshot({
            "votes": [vote],
            "events": eligible_events,
            "sources": {},
        })
        if not sanitized["votes"]:
            continue
        public_vote = sanitized["votes"][0]
        public_vote["key"] = identity
        for field in ("vote_type", "choice_totals"):
            if field in vote:
                public_vote[field] = vote[field]
        public_events = sorted(sanitized["events"], key=lambda item: (
            item.get("occurred_at") or item.get("time") or "", str(item.get("id", 0))))
        for event in public_events:
            event["vote_key"] = identity

        source_date = utc_day(vote.get("final_at") or recorded_at)
        relative = paths_by_key.get(identity, f"{source_date}/{identity}.json")
        parts = PurePosixPath(relative).parts
        if (len(parts) != 2 or not re.fullmatch(r"\d{4}-\d{2}-\d{2}", parts[0])
                or parts[1] != f"{identity}.json"):
            relative = f"{source_date}/{identity}.json"
        archive_day = relative.split("/", 1)[0]
        if not re.fullmatch(r"\d{4}-\d{2}-\d{2}", archive_day):
            continue
        if archive_day in days and archive_day not in indexes:
            continue
        record_path = data_dir / relative
        try:
            previous = json.loads(record_path.read_text())
        except (OSError, ValueError):
            previous = None
        prior_transition_ids = previous.get("official_transition_ids", []) if previous else []
        if pair_id in prior_transition_ids:
            published_pairs.add(pair_id)
            exported_count += 1
            continue
        record = {
            "schema_version": 1,
            "date_utc": archive_day,
            "source_date_utc": source_date,
            "vote": public_vote,
            "events": public_events,
            "official_transition_ids": [*prior_transition_ids, pair_id],
        }
        if previous:
            revisions = previous.get("revisions", [])
            if previous.get("vote") != public_vote or previous.get("events", []) != public_events:
                revision_at = official_event.get("time") or event_recorded_at or recorded_at
                revisions = [*revisions, {
                    "superseded_at": revision_at,
                    "vote": previous.get("vote"),
                    "events": previous.get("events", []),
                }]
            if revisions:
                record["revisions"] = revisions
        changed += write_if_changed(record_path, record)

        day_index = indexes.get(archive_day, {
            "schema_version": 1, "date_utc": archive_day, "votes": [],
        })
        entries = {entry.get("key"): entry for entry in day_index.get("votes", [])
                   if isinstance(entry, dict) and entry.get("key")}
        entries[identity] = {
            "key": identity, "chamber": vote.get("chamber"),
            "measure": vote.get("measure"), "path": relative,
        }
        day_index["votes"] = sorted(entries.values(), key=lambda entry: entry["key"])
        changed += write_if_changed(data_dir / archive_day / "index.json", day_index)
        indexes[archive_day] = day_index
        days[archive_day] = {
            "date_utc": archive_day,
            "vote_count": len(day_index["votes"]),
            "path": f"{archive_day}/index.json",
        }
        paths_by_key[identity] = relative
        published_pairs.add(pair_id)
        exported_count += 1

    if exported_count:
        root_index["schema_version"] = 1
        root_index["days"] = sorted(days.values(), key=lambda item: item["date_utc"], reverse=True)
        changed += write_if_changed(data_dir / "index.json", root_index)
    return changed, exported_count, published_pairs


def _run_git(args: list[str], cwd: Path):
    return subprocess.run(["git", *args], cwd=cwd, check=True, text=True,
                          stdout=subprocess.PIPE, stderr=subprocess.PIPE)


def _remote_branch_exists(repository: Path) -> bool:
    result = subprocess.run(
        ["git", "ls-remote", "--exit-code", "--heads", "origin", BRANCH],
        cwd=repository, text=True, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
    )
    if result.returncode not in (0, 2):
        raise subprocess.CalledProcessError(
            result.returncode, result.args, output=result.stdout, stderr=result.stderr,
        )
    return result.returncode == 0


def _local_branch_exists(repository: Path) -> bool:
    result = subprocess.run(
        ["git", "show-ref", "--verify", "--quiet", f"refs/heads/{BRANCH}"],
        cwd=repository, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
    )
    return result.returncode == 0


def prepare_worktree(repository: Path = ROOT, worktree: Path = WORKTREE):
    worktree.parent.mkdir(parents=True, exist_ok=True)
    _run_git(["fetch", "origin", "+refs/heads/main:refs/remotes/origin/main"], repository)
    exists = worktree.exists() and (worktree / ".git").exists()
    remote_branch = _remote_branch_exists(repository)
    if not exists:
        _run_git(["worktree", "prune"], repository)
        if _local_branch_exists(repository):
            _run_git(["worktree", "add", str(worktree), BRANCH], repository)
        elif remote_branch:
            _run_git(["fetch", "origin", f"+refs/heads/{BRANCH}:refs/remotes/origin/{BRANCH}"],
                     repository)
            _run_git(["worktree", "add", "-b", BRANCH, str(worktree),
                      f"origin/{BRANCH}"], repository)
        else:
            _run_git(["worktree", "add", "-b", BRANCH, str(worktree),
                      "origin/main"], repository)
    if remote_branch:
        _run_git(["fetch", "origin", f"+refs/heads/{BRANCH}:refs/remotes/origin/{BRANCH}"],
                 repository)
        _run_git(["rebase", f"origin/{BRANCH}"], worktree)
        _run_git(["merge", "--no-edit", "origin/main"], worktree)
    else:
        _run_git(["rebase", "origin/main"], worktree)
    return worktree


def publish(worktree: Path = WORKTREE) -> bool:
    staged = subprocess.check_output(
        ["git", "diff", "--cached", "--name-only"], cwd=worktree, text=True,
    ).splitlines()
    if any(not name.startswith("data/") for name in staged):
        raise RuntimeError("Unrelated staged changes; archive push paused")
    _run_git(["add", "data"], worktree)
    if subprocess.run(["git", "diff", "--cached", "--quiet", "--", "data"],
                      cwd=worktree).returncode:
        _run_git(["commit", "-m", "Archive official vote results"], worktree)
    _run_git(["push", "origin", f"HEAD:refs/heads/{BRANCH}"], worktree)
    return True


def acknowledge(source: Path, pair_ids: set[str]):
    if not pair_ids:
        return
    with sqlite3.connect(source) as db:
        db.executemany(
            "UPDATE official_publication_queue SET published_at=? WHERE pair_id=?",
            [(dt.datetime.now(dt.timezone.utc).isoformat(timespec="seconds"), pair_id)
             for pair_id in pair_ids],
        )


def run_once(push: bool = False, source: Path = SOURCE,
             detail_fetcher=fetch_detail, repository: Path = ROOT,
             worktree: Path = WORKTREE):
    STATE.mkdir(parents=True, exist_ok=True)
    with LOCK.open("a") as lock_file:
        fcntl.flock(lock_file, fcntl.LOCK_EX | fcntl.LOCK_NB)
        target = prepare_worktree(repository, worktree) if push else repository
        changed, total, pair_ids = export(
            source=source, data_dir=target / "data", detail_fetcher=detail_fetcher,
        )
        pushed = publish(target) if push else False
        if push and pushed:
            acknowledge(source, pair_ids)
        print(f"Archive: {total} verified official votes, {changed} changed files, pushed={pushed}",
              flush=True)
        return changed, total, pushed


def watch(push: bool = True, source: Path = SOURCE):
    last_run = 0.0
    last_revalidation = 0.0
    while True:
        try:
            with _readonly_db(source) as db:
                pending = db.execute(
                    "SELECT 1 FROM official_publication_queue WHERE published_at IS NULL LIMIT 1"
                ).fetchone()
            reconciliation_due = time.monotonic() - last_run >= 300
            if pending or reconciliation_due:
                if pending:
                    time.sleep(2)
                if time.monotonic() - last_revalidation >= 300:
                    revalidate_known(source)
                    last_revalidation = time.monotonic()
                run_once(push=push, source=source)
                last_run = time.monotonic()
        except (OSError, sqlite3.Error, subprocess.CalledProcessError, BlockingIOError,
                RuntimeError, ValueError) as exc:
            detail = exc.stderr.strip() if isinstance(exc, subprocess.CalledProcessError) and exc.stderr else str(exc)
            print(f"{dt.datetime.now(dt.timezone.utc).isoformat()} archive retrying: {detail}", flush=True)
        time.sleep(5)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--source", type=Path, default=SOURCE)
    parser.add_argument("--push", action="store_true",
                        help=f"publish through the reviewable {BRANCH} branch, never main")
    parser.add_argument("--watch", action="store_true",
                        help="watch the durable queue and reconcile every five minutes")
    parser.add_argument("--once", action="store_true", help="run one export/publish pass")
    args = parser.parse_args()
    if args.watch:
        watch(push=args.push, source=args.source)
    else:
        run_once(push=args.push, source=args.source)
