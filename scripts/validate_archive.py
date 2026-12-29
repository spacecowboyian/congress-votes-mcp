#!/usr/bin/env python3
"""Validate the static archive without accessing the collector or the network."""

import datetime as dt
import json
from pathlib import Path
import re
import sys
from urllib.parse import urlsplit


def require(condition, message):
    if not condition:
        raise ValueError(message)


def timestamp(value):
    require(isinstance(value, str), "timestamp must be a string")
    try:
        parsed = dt.datetime.fromisoformat(value.replace("Z", "+00:00"))
        require(parsed.utcoffset() is not None, "timestamp must include a timezone")
        return parsed
    except ValueError as exc:
        raise ValueError(f"invalid timestamp {value!r}") from exc


def date(value):
    require(isinstance(value, str) and re.fullmatch(r"\d{4}-\d{2}-\d{2}", value), "invalid date")
    require(dt.date.fromisoformat(value).isoformat() == value, "invalid date")
    return value


def read(path):
    def unique_object(pairs):
        result = {}
        for key, value in pairs:
            require(key not in result, f"{path}: duplicate JSON key {key}")
            result[key] = value
        return result

    with path.open(encoding="utf-8") as file:
        return json.load(file, object_pairs_hook=unique_object)


def validate_vote(vote, events, key, day):
    require(isinstance(vote, dict) and isinstance(events, list), f"{key}: invalid vote or events")
    match = re.fullmatch(r"house-(\d{4})-(\d+)|senate-(\d+)-(\d+)-(\d+)", key)
    require(match is not None, f"{key}: invalid key")
    house = match.group(1) is not None
    chamber = "House" if house else "Senate"
    roll = int(match.group(2) if house else match.group(5))
    require(vote.get("key") == key and vote.get("chamber") == chamber, f"{key}: vote identity mismatch")
    require(type(vote.get("roll_number")) is int and vote["roll_number"] == roll and roll > 0, f"{key}: roll mismatch")
    require(vote.get("status") == "final", f"{key}: vote is not final")
    require(vote.get("tally_label") in ("Official roll call", "Official Clerk roll call"), f"{key}: tally is not an official roll call")
    require(isinstance(vote.get("measure"), str), f"{key}: invalid measure")
    require(timestamp(vote.get("final_at")).astimezone(dt.timezone.utc).date().isoformat() == day, f"{key}: final date mismatch")
    source = vote.get("final_source")
    require(isinstance(source, str), f"{key}: missing official source")
    url = urlsplit(source)
    require(url.scheme == "https" and not url.query and not url.fragment and not url.username and not url.password and url.port is None, f"{key}: invalid official source")
    if house:
        source_match = re.fullmatch(r"/evs/(\d{4})/roll(\d+)\.(?:xml|htm)", url.path)
        require(url.hostname == "clerk.house.gov" and source_match and source_match.group(1) == match.group(1) and int(source_match.group(2)) == roll, f"{key}: official source mismatch")
    else:
        source_match = re.fullmatch(r"/legislative/LIS/roll_call_votes/vote(\d+)(\d)/vote_(\d+)_(\d+)_(\d+)\.(?:xml|htm)", url.path)
        require(url.hostname == "www.senate.gov" and source_match and source_match.group(1) == match.group(3) and source_match.group(2) == match.group(4) and source_match.group(3) == match.group(3) and source_match.group(4) == match.group(4) and int(source_match.group(5)) == roll, f"{key}: official source mismatch")
    for event in events:
        require(isinstance(event, dict) and event.get("vote_key") == key and event.get("chamber") == chamber and isinstance(event.get("kind"), str) and event["kind"], f"{key}: invalid event")
    for field in ("yeas", "nays", "present", "absent"):
        require(vote.get(field) is None or (type(vote[field]) is int and vote[field] >= 0), f"{key}: invalid {field}")
    if "members" in vote:
        require(isinstance(vote["members"], dict), f"{key}: invalid members")
        for member_id, member in vote["members"].items():
            require(isinstance(member_id, str) and isinstance(member, dict) and member.get("id") == member_id and isinstance(member.get("choice"), str), f"{key}: invalid member")


def validate_archive(root):
    root = Path(root)
    top = read(root / "index.json")
    require(isinstance(top, dict) and top.get("schema_version") == 1 and isinstance(top.get("days"), list), "invalid archive index")
    expected = {"index.json"}
    days, keys = set(), set()
    for entry in top["days"]:
        require(isinstance(entry, dict), "invalid day entry")
        day = date(entry.get("date_utc"))
        require(day not in days, f"duplicate day: {day}")
        days.add(day)
        path = f"{day}/index.json"
        require(entry.get("path") == path, f"{day}: invalid index path")
        expected.add(path)
        index = read(root / path)
        require(isinstance(index, dict) and index.get("schema_version") == 1 and index.get("date_utc") == day and isinstance(index.get("votes"), list), f"{day}: invalid index")
        require(type(entry.get("vote_count")) is int and entry["vote_count"] == len(index["votes"]), f"{day}: vote count mismatch")
        for item in index["votes"]:
            require(isinstance(item, dict) and isinstance(item.get("key"), str), f"{day}: invalid vote entry")
            key = item["key"]
            require(re.fullmatch(r"(?:house-\d{4}-\d+|senate-\d+-\d+-\d+)", key) is not None, f"{key}: invalid key")
            require(key not in keys, f"duplicate vote: {key}")
            keys.add(key)
            path = f"{day}/{key}.json"
            require(item.get("path") == path, f"{key}: invalid record path")
            expected.add(path)
            record = read(root / path)
            require(isinstance(record, dict) and record.get("schema_version") == 1 and record.get("date_utc") == day, f"{key}: invalid record")
            validate_vote(record.get("vote"), record.get("events"), key, day)
            require(item.get("chamber") == record["vote"]["chamber"] and item.get("measure") == record["vote"]["measure"], f"{key}: index mismatch")
            revisions = record.get("revisions", [])
            require(isinstance(revisions, list), f"{key}: invalid revisions")
            previous_time = None
            previous_content = None
            for revision in revisions:
                require(isinstance(revision, dict), f"{key}: invalid revision")
                when = timestamp(revision.get("superseded_at"))
                require(previous_time is None or when >= previous_time, f"{key}: revisions out of order")
                validate_vote(revision.get("vote"), revision.get("events"), key, day)
                content = (revision["vote"], revision["events"])
                require(content != previous_content, f"{key}: duplicate revision")
                previous_content, previous_time = content, when
            require(previous_content != (record["vote"], record["events"]), f"{key}: redundant latest revision")
    actual = {str(path.relative_to(root)) for path in root.rglob("*") if path.is_file()}
    require(actual == expected, f"orphan or missing files: {sorted(actual ^ expected)}")
    return len(keys)


if __name__ == "__main__":
    try:
        print(f"Archive valid: {validate_archive(sys.argv[1])} votes")
    except (ValueError, OSError, TypeError, IndexError) as exc:
        sys.exit(f"Archive invalid: {exc}")
