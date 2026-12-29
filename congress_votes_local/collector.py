#!/usr/bin/env python3
"""Local congressional floor-vote dashboard. No publishing or credentials."""

from __future__ import annotations

import concurrent.futures
import datetime as dt
import hashlib
import html
from html.parser import HTMLParser
import json
import os
import pathlib
import re
import shutil
import sqlite3
import subprocess
import tempfile
import threading
import time
import urllib.parse
import urllib.error
import urllib.request
import xml.etree.ElementTree as ET
from zoneinfo import ZoneInfo
from .session_gate import SessionGate

ROOT = pathlib.Path(__file__).resolve().parent
DATA = pathlib.Path(os.environ.get("CONGRESS_VOTES_DATA_DIR", pathlib.Path.home() / ".local/share/congress-votes")).expanduser()
STATE_FILE = DATA / "state.json"
LIVE_STATE_FILE = DATA / "live_state.json"
ARCHIVE_FILE = DATA / "archive.sqlite"
UA = "CongressVoteLive/0.1 (local read-only dashboard)"
SENATE_SCHEDULE = "https://www.senate.gov/legislative/schedule/floor_schedule.json"
SENATE_PRESS = "https://www.dailypress.senate.gov/"
HOUSE_FLOOR = "https://clerk.house.gov/Home/ViewFloorActions"
VOTE_RE = re.compile(r"\b(H\.?\s*CON\.?\s*RES\.?|H\.?\s*J\.?\s*RES\.?|H\.?\s*RES\.?|H\.?\s*R\.?|S\.?\s*CON\.?\s*RES\.?|S\.?\s*J\.?\s*RES\.?|S\.?\s*RES\.?|S\.?)\s*(\d+)\b", re.I)
SPOKEN_RE = re.compile(r"\b(?:MR|MRS|MS)\.\s+([A-Z][A-Z\s\-]{1,38}?),\s*(AYE|YEA|NAY|NO)\b")


def now() -> str:
    return dt.datetime.now(dt.timezone.utc).isoformat(timespec="seconds")


def eastern_time(date_text: str, time_text: str, fmt: str) -> str | None:
    try:
        value = dt.datetime.strptime(f"{date_text} {time_text}", fmt)
        return value.replace(tzinfo=ZoneInfo("America/New_York")).isoformat(timespec="minutes")
    except ValueError:
        return None


def timestamp(value):
    try:
        return dt.datetime.fromisoformat(value).timestamp()
    except (TypeError, ValueError):
        return 0


def fetch(url: str, timeout: int = 12) -> bytes:
    req = urllib.request.Request(url, headers={"User-Agent": UA, "Cache-Control": "no-cache"})
    with urllib.request.urlopen(req, timeout=timeout) as response:
        return response.read()


session_gate = SessionGate(fetch)


def clean(text: str) -> str:
    return " ".join(html.unescape(re.sub(r"<[^>]*>", " ", text)).split())


def measure_in(text: str) -> str:
    match = VOTE_RE.search(text)
    if not match:
        return ""
    kind = re.sub(r"[^A-Z]", "", match.group(1).upper())
    display = {"HR": "H.R.", "HRES": "H.Res.", "HJRES": "H.J.Res.", "HCONRES": "H.Con.Res.",
               "S": "S.", "SRES": "S.Res.", "SJRES": "S.J.Res.", "SCONRES": "S.Con.Res."}.get(kind, kind + ".")
    return f"{display} {match.group(2)}"


def congress_session(year: int) -> tuple[int, int]:
    return ((year - 1789) // 2 + 1, 1 if year % 2 else 2)


def optional_count(root: ET.Element, path: str) -> int | None:
    value = root.findtext(path)
    if value is None or not value.strip():
        return None
    try:
        count = int(value)
    except ValueError as exc:
        raise ValueError(f"Invalid official count at {path}") from exc
    if count < 0:
        raise ValueError(f"Negative official count at {path}")
    return count


class Paragraphs(HTMLParser):
    def __init__(self):
        super().__init__()
        self.depth = 0
        self.parts: list[str] = []
        self.items: list[str] = []

    def handle_starttag(self, tag, attrs):
        if tag == "p":
            self.depth += 1

    def handle_endtag(self, tag):
        if tag == "p" and self.depth:
            self.depth -= 1
            if not self.depth:
                value = clean("".join(self.parts))
                if value:
                    self.items.append(value)
                self.parts = []

    def handle_data(self, data):
        if self.depth:
            self.parts.append(data)


class Archive:
    def __init__(self):
        DATA.mkdir(parents=True, exist_ok=True)
        self.lock = threading.RLock()
        self.db = sqlite3.connect(ARCHIVE_FILE, check_same_thread=False)
        self.db.execute("PRAGMA journal_mode=WAL")
        self.db.executescript("""
            CREATE TABLE IF NOT EXISTS caption_segments (
                session TEXT NOT NULL, segment TEXT NOT NULL, observed_at TEXT NOT NULL,
                source_url TEXT NOT NULL, raw TEXT NOT NULL,
                PRIMARY KEY (session, segment)
            );
            CREATE TABLE IF NOT EXISTS vote_events (
                id INTEGER PRIMARY KEY AUTOINCREMENT, recorded_at TEXT NOT NULL,
                chamber TEXT NOT NULL, vote_key TEXT NOT NULL, payload TEXT NOT NULL
            );
            CREATE TABLE IF NOT EXISTS vote_snapshots (
                id INTEGER PRIMARY KEY AUTOINCREMENT, recorded_at TEXT NOT NULL,
                vote_key TEXT NOT NULL, payload TEXT NOT NULL
            );
            CREATE TABLE IF NOT EXISTS official_publication_queue (
                pair_id TEXT PRIMARY KEY, official_identity TEXT NOT NULL,
                vote_key TEXT NOT NULL, created_at TEXT NOT NULL,
                published_at TEXT, previous_pair_id TEXT,
                evidence_json TEXT NOT NULL DEFAULT '{}'
            );
            CREATE TABLE IF NOT EXISTS measure_decisions (
                key TEXT PRIMARY KEY, recorded_at TEXT NOT NULL, payload TEXT NOT NULL
            );
        """)
        columns = {row[1] for row in self.db.execute(
            "PRAGMA table_info(official_publication_queue)")}
        if "previous_pair_id" not in columns:
            self.db.execute("ALTER TABLE official_publication_queue ADD COLUMN previous_pair_id TEXT")
        if "evidence_json" not in columns:
            self.db.execute(
                "ALTER TABLE official_publication_queue ADD COLUMN evidence_json TEXT NOT NULL DEFAULT '{}'")
        self.db.commit()
        self.official = set()
        self.menu_only = set()
        for (payload,) in self.db.execute("""
            SELECT payload FROM vote_snapshots
            WHERE payload LIKE '%/roll_call_votes/%' OR payload LIKE '%/roll_call_lists/vote_menu_%'
               OR payload LIKE '%/evs/%/roll%' OR payload LIKE '%/evslegacy/%/roll%'
        """):
            self.remember_official(json.loads(payload))

    def remember_official(self, vote):
        source = vote.get("final_source") or ""
        if vote.get("status") != "final":
            return
        menu = re.search(r"/vote_menu_(\d+)_([12])\.xml$", source, re.I)
        if menu and vote.get("roll_number"):
            self.menu_only.add((int(menu[1]), int(menu[2]), int(vote["roll_number"])))
        if not vote.get("members"):
            return
        house = re.search(r"/evs(?:legacy)?/(\d{4})/roll0*(\d+)\.xml$", source, re.I)
        senate = re.search(r"/vote(\d+)([12])/vote_\1_\2_0*(\d+)\.(?:xml|htm)$", source, re.I)
        if house:
            self.official.add(("house", int(house[1]), int(house[2])))
        elif senate:
            self.official.add(("senate", int(senate[1]), int(senate[2]), int(senate[3])))

    def caption(self, session, segment, observed_at, source_url, raw):
        with self.lock:
            self.db.execute("INSERT OR IGNORE INTO caption_segments VALUES (?,?,?,?,?)",
                            (session, segment, observed_at, source_url, raw))
            self.db.commit()

    def saved_captions(self, session):
        with self.lock:
            return {row[0] for row in self.db.execute(
                "SELECT segment FROM caption_segments WHERE session=?", (session,))}

    def event(self, event):
        with self.lock:
            self.db.execute("INSERT INTO vote_events(recorded_at,chamber,vote_key,payload) VALUES (?,?,?,?)",
                            (event["time"], event["chamber"], event["vote_key"], json.dumps(event)))
            self.db.commit()

    def vote(self, vote):
        with self.lock:
            self.db.execute("INSERT INTO vote_snapshots(recorded_at,vote_key,payload) VALUES (?,?,?)",
                            (now(), vote["key"], json.dumps(vote)))
            self.db.commit()
            self.remember_official(vote)

    def official_result(self, vote, event, official_identity, official_detail):
        detail = official_detail if isinstance(official_detail, bytes) else official_detail.encode("utf-8")
        detail_text = detail.decode("utf-8", "replace")
        evidence = {
            "url": vote.get("final_source") or vote.get("source"),
            "observed_at": event["time"],
            "sha256": hashlib.sha256(detail).hexdigest(),
            "detail": detail_text,
        }
        stable_vote = {key: value for key, value in vote.items()
                       if key not in {"created", "updated_at", "started_at",
                                      "official_identity", "official_pair_id",
                                      "official_evidence"}}
        with self.lock:
            self.db.execute("BEGIN IMMEDIATE")
            try:
                previous = None
                for row in self.db.execute("SELECT payload FROM vote_snapshots ORDER BY id DESC"):
                    candidate = json.loads(row[0])
                    if candidate.get("official_identity") == official_identity:
                        previous = candidate
                        break
                previous_id = previous.get("official_pair_id") if previous else None
                previous_stable = ({key: value for key, value in previous.items()
                                    if key not in {"created", "updated_at", "started_at",
                                                   "official_identity", "official_pair_id",
                                                   "official_evidence"}}
                                   if previous else None)
                previous_receipt = previous.get("official_evidence", {}).get("sha256") if previous else None
                if previous_stable == stable_vote and previous_receipt == evidence["sha256"]:
                    row = self.db.execute(
                        "SELECT payload FROM vote_events WHERE vote_key=? ORDER BY id DESC",
                        (vote["key"],)).fetchall()
                    event = next((json.loads(item[0]) for item in row
                                  if json.loads(item[0]).get("official_pair_id") == previous_id), event)
                    self.db.commit()
                    self.remember_official(previous)
                    return previous, event, False

                digest_input = json.dumps({
                    "identity": official_identity,
                    "previous_pair_id": previous_id,
                    "vote": stable_vote,
                    "evidence_sha256": evidence["sha256"],
                }, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
                pair_id = hashlib.sha256(digest_input.encode()).hexdigest()
                vote = {**vote, "official_identity": official_identity,
                        "official_pair_id": pair_id, "official_evidence": evidence}
                if previous_stable is not None and previous_stable != stable_vote:
                    event["kind"] = "correction"
                event = {**event, "official_identity": official_identity,
                         "official_pair_id": pair_id, "official_evidence_sha256": evidence["sha256"]}
                self.db.execute(
                    "INSERT INTO official_publication_queue"
                    "(pair_id,official_identity,vote_key,created_at,previous_pair_id,evidence_json) "
                    "VALUES (?,?,?,?,?,?)",
                    (pair_id, official_identity, vote["key"], event["time"], previous_id,
                     json.dumps(evidence, ensure_ascii=False)))
                self.db.execute("INSERT INTO vote_snapshots(recorded_at,vote_key,payload) VALUES (?,?,?)",
                                (now(), vote["key"], json.dumps(vote, ensure_ascii=False)))
                self.db.execute("INSERT INTO vote_events(recorded_at,chamber,vote_key,payload) VALUES (?,?,?,?)",
                                (event["time"], event["chamber"], event["vote_key"],
                                 json.dumps(event, ensure_ascii=False)))
                self.db.commit()
            except Exception:
                self.db.rollback()
                raise
            self.remember_official(vote)
        return vote, event, True

    def decision(self, decision):
        with self.lock:
            self.db.execute("INSERT OR REPLACE INTO measure_decisions(key,recorded_at,payload) VALUES (?,?,?)",
                            (decision["key"], now(), json.dumps(decision)))
            self.db.commit()

    def counts(self):
        with self.lock:
            return {table: self.db.execute(f"SELECT COUNT(*) FROM {table}").fetchone()[0]
                    for table in ("caption_segments", "vote_events", "vote_snapshots", "measure_decisions")}


archive = Archive()


class Store:
    def __init__(self):
        DATA.mkdir(parents=True, exist_ok=True)
        try:
            self.value = json.loads(STATE_FILE.read_text())
        except (FileNotFoundError, ValueError):
            self.value = self.blank()
        if self.value.get("mode") == "replay":
            try:
                self.value = json.loads(LIVE_STATE_FILE.read_text())
            except (FileNotFoundError, ValueError):
                self.value = self.blank()
        if self.value.get("mode") == "live" and not LIVE_STATE_FILE.exists():
            LIVE_STATE_FILE.write_text(json.dumps(self.value, ensure_ascii=False, indent=2))
        if not archive.counts()["vote_events"]:
            for event in reversed(self.value.get("events", [])):
                archive.event(event)
        if not archive.counts()["vote_snapshots"]:
            for vote in self.value.get("votes", []):
                archive.vote(vote)
        self.value.setdefault("decisions", [])
        for vote in self.value.get("votes", []):
            normalized = measure_in(vote.get("measure", ""))
            if normalized:
                vote["measure"] = normalized
        self.lock = threading.RLock()

    @staticmethod
    def blank():
        return {"mode": "live", "events": [], "votes": [], "sources": {}, "meta": {}, "updated": now(), "sequence": 0}

    def save(self):
        self.value["updated"] = now()
        temp = STATE_FILE.with_suffix(".tmp")
        temp.write_text(json.dumps(self.value, ensure_ascii=False, indent=2))
        temp.replace(STATE_FILE)
        if self.value["mode"] == "live":
            temp = LIVE_STATE_FILE.with_suffix(".tmp")
            temp.write_text(json.dumps(self.value, ensure_ascii=False, indent=2))
            temp.replace(LIVE_STATE_FILE)

    def snapshot(self):
        with self.lock:
            return json.loads(json.dumps(self.value))

    def mode(self):
        with self.lock:
            return self.value["mode"]

    def reset(self, mode):
        with self.lock:
            if mode == "live":
                try:
                    self.value = json.loads(LIVE_STATE_FILE.read_text())
                except (FileNotFoundError, ValueError):
                    self.value = self.blank()
            else:
                self.value = self.blank()
                self.value["mode"] = mode
            self.save()

    def source(self, name, status, detail=""):
        with self.lock:
            new = {"status": status, "detail": detail, "checked": now()}
            old = self.value["sources"].get(name)
            if old and old.get("status") == status and old.get("detail") == detail:
                old["checked"] = new["checked"]
            else:
                self.value["sources"][name] = new
            self.save()

    def meta(self, key, default=None):
        with self.lock:
            return self.value["meta"].get(key, default)

    def set_meta(self, key, value):
        with self.lock:
            self.value["meta"][key] = value
            self.save()

    def vote(self, key):
        with self.lock:
            for vote in self.value["votes"]:
                if vote["key"] == key:
                    return json.loads(json.dumps(vote))
            return None

    def upsert_vote(self, key, *, backfill=False, clear_fields=(), **fields):
        with self.lock:
            vote = next((v for v in self.value["votes"] if v["key"] == key), None)
            if vote is None:
                vote = {"key": key, "members": {}, "status": "live", "created": now()}
                if backfill:
                    at = timestamp(fields.get("final_at"))
                    position = next((i for i, existing in enumerate(self.value["votes"])
                                     if timestamp(existing.get("final_at") or existing.get("updated_at")
                                                  or existing.get("created")) < at), len(self.value["votes"]))
                    self.value["votes"].insert(position, vote)
                else:
                    self.value["votes"].insert(0, vote)
            for field in clear_fields:
                vote.pop(field, None)
            vote.update(fields)
            vote["updated_at"] = now()
            self.value["votes"] = self.value["votes"][:30]
            if self.value["mode"] == "live":
                archive.vote(vote)
            self.save()

    def official_result(self, key, official_identity, official_detail, *,
                        backfill=False, clear_fields=(), official_text=None, **fields):
        with self.lock:
            vote_index = next((index for index, v in enumerate(self.value["votes"])
                               if v["key"] == key), None)
            vote = self.value["votes"][vote_index] if vote_index is not None else None
            if vote is None:
                vote = {"key": key, "members": {}, "status": "live", "created": now()}
                if backfill:
                    at = timestamp(fields.get("final_at"))
                    position = next((i for i, existing in enumerate(self.value["votes"])
                                     if timestamp(existing.get("final_at") or existing.get("updated_at")
                                                  or existing.get("created")) < at),
                                    len(self.value["votes"]))
                    self.value["votes"].insert(position, vote)
                else:
                    self.value["votes"].insert(0, vote)
            self.value["votes"] = self.value["votes"][:30]
            for field in clear_fields:
                vote.pop(field, None)
            vote.update(fields)
            vote["updated_at"] = now()
            vote["official_identity"] = official_identity
            self.value["sequence"] += 1
            event = {"id": self.value["sequence"], "kind": "official", "chamber": vote["chamber"],
                     "vote_key": key, "text": official_text or f"Official result for {official_identity}",
                     "time": now(), "source": vote.get("final_source"), "label": "Official",
                     "occurred_at": vote.get("final_at"), "time_kind": "official"}
            for tally in ("yeas", "nays"):
                if vote.get(tally) is not None:
                    event[tally] = vote[tally]
            if self.value["mode"] == "live":
                vote, event, inserted = archive.official_result(
                    vote, event, official_identity, official_detail)
                current_index = next((index for index, item in enumerate(self.value["votes"])
                                      if item["key"] == key), None)
                if current_index is None:
                    if backfill:
                        at = timestamp(vote.get("final_at"))
                        position = next((i for i, existing in enumerate(self.value["votes"])
                                         if timestamp(existing.get("final_at") or existing.get("updated_at")
                                                      or existing.get("created")) < at),
                                        len(self.value["votes"]))
                        if position < 30:
                            self.value["votes"].insert(position, vote)
                            self.value["votes"] = self.value["votes"][:30]
                    else:
                        self.value["votes"].insert(0, vote)
                        self.value["votes"] = self.value["votes"][:30]
                else:
                    self.value["votes"][current_index] = vote
                if inserted:
                    if backfill:
                        at = timestamp(event.get("occurred_at"))
                        position = next((i for i, existing in enumerate(self.value["events"])
                                         if timestamp(existing.get("occurred_at") or existing.get("time")) < at),
                                        len(self.value["events"]))
                        self.value["events"].insert(position, event)
                    else:
                        self.value["events"].insert(0, event)
                    self.value["events"] = self.value["events"][:700]
            elif self.value["mode"] != "live":
                if backfill:
                    at = timestamp(event.get("occurred_at"))
                    position = next((i for i, existing in enumerate(self.value["events"])
                                     if timestamp(existing.get("occurred_at") or existing.get("time")) < at),
                                    len(self.value["events"]))
                    self.value["events"].insert(position, event)
                else:
                    self.value["events"].insert(0, event)
                self.value["events"] = self.value["events"][:700]
            self.save()
            return event

    def member(self, key, member_id, info):
        with self.lock:
            vote = next((v for v in self.value["votes"] if v["key"] == key), None)
            if not vote:
                return None
            previous = vote["members"].get(member_id)
            if previous and previous["choice"] == info["choice"]:
                return "same"
            vote["members"][member_id] = info
            vote["updated_at"] = now()
            if self.value["mode"] == "live":
                archive.vote(vote)
            self.save()
            return "changed" if previous else "new"

    def upsert_decision(self, decision):
        with self.lock:
            previous = next((x for x in self.value["decisions"] if x["key"] == decision["key"]), None)
            if previous == decision:
                return
            if previous:
                previous.update(decision)
            else:
                self.value["decisions"].insert(0, decision)
            self.value["decisions"] = self.value["decisions"][:300]
            archive.decision(decision)
            self.save()

    def event(self, kind, chamber, key, text, *, backfill=False, **fields):
        with self.lock:
            self.value["sequence"] += 1
            event = {"id": self.value["sequence"], "kind": kind, "chamber": chamber,
                     "vote_key": key, "text": text, "time": now(), **fields}
            if backfill:
                at = timestamp(event.get("occurred_at"))
                position = next((i for i, existing in enumerate(self.value["events"])
                                 if timestamp(existing.get("occurred_at") or existing.get("time")) < at),
                                len(self.value["events"]))
                self.value["events"].insert(position, event)
            else:
                self.value["events"].insert(0, event)
            self.value["events"] = self.value["events"][:700]
            if self.value["mode"] == "live":
                archive.event(event)
            self.save()
            return event


store = Store()
replay_lock = threading.Lock()


def senate_roster(root: ET.Element) -> dict[str, list[dict]]:
    roster: dict[str, list[dict]] = {}
    for node in root.findall("./members/member"):
        surname = (node.findtext("last_name") or "").upper()
        info = {"name": " ".join(filter(None, [node.findtext("first_name"), node.findtext("last_name")])),
                "party": node.findtext("party") or "", "state": node.findtext("state") or "",
                "id": node.findtext("lis_member_id") or surname}
        roster.setdefault(surname, []).append(info)
    return roster


def resolve_senator(spoken: str, roster: dict[str, list[dict]]) -> dict | None:
    spoken = " ".join(spoken.upper().split())
    if "PRESIDENT" in spoken:
        spoken = spoken.replace("PRESIDENT", "").strip()
    state = ""
    if spoken.endswith(" OF FLORIDA"):
        spoken, state = spoken[:-11].strip(), "FL"
    elif spoken.endswith(" OF SOUTH CAROLINA"):
        spoken, state = spoken[:-18].strip(), "SC"
    options = roster.get(spoken, [])
    if state:
        options = [x for x in options if x["state"] == state]
    return options[0] if len(options) == 1 else None


def senate_stream() -> tuple[str, str, str]:
    schedule = json.loads(fetch(SENATE_SCHEDULE))["floorProceedings"][0]
    page = urllib.parse.urljoin("https://www.senate.gov", schedule["convenedSessionStream"])
    match = re.search(r"filename=([A-Za-z0-9]+)", page)
    if not match:
        raise ValueError("Senate stream filename missing")
    filename = match.group(1)
    body = fetch(page).decode("utf-8", "replace")
    sid = re.search(r'\["stv",\s*"[^"]*",\s*"[^"]*",\s*"(\d+)"', body)
    if not sid:
        raise ValueError("Senate stream ID missing")
    master = f"https://www-senate-gov-media-srs.akamaized.net/hls/live/{sid.group(1)}/stv/{filename}/master.m3u8"
    playlist = fetch(master).decode("utf-8", "replace")
    sub = re.search(r'#EXT-X-MEDIA:TYPE=SUBTITLES[^\n]*URI="([^"]+)"', playlist)
    video = re.search(r"#EXT-X-STREAM-INF:[^\n]*\n([^\n]+)", playlist)
    if not sub or not video:
        raise ValueError("Senate HLS tracks missing")
    return urllib.parse.urljoin(master, sub.group(1)), urllib.parse.urljoin(master, video.group(1)), page


def senate_press_context() -> tuple[str, str]:
    body = fetch(SENATE_PRESS).decode("utf-8", "replace")
    date_match = re.search(r"(?:Monday|Tuesday|Wednesday|Thursday|Friday|Saturday|Sunday),\s+([A-Za-z]+\s+\d{1,2},\s+\d{4})</a></h3>", body, re.I)
    if not date_match:
        return "", ""
    press_day = dt.datetime.strptime(date_match.group(1), "%B %d, %Y").date()
    if press_day != dt.datetime.now(ZoneInfo("America/New_York")).date():
        return "", ""
    parser = Paragraphs()
    parser.feed(body)
    collect_senate_press_decisions(parser.items, press_day)
    banner = re.search(r"The Senate is (?:now )?voting[^<]{0,240}", body, re.I)
    if banner:
        detail = clean(banner.group(0))
        if measure_in(detail):
            return measure_in(detail), detail
    for paragraph in parser.items[:12]:
        if re.search(r"began voting|is (?:now )?voting", paragraph, re.I):
            return measure_in(paragraph), paragraph
    return "", ""


def collect_senate_press_decisions(paragraphs: list[str], day: dt.date):
    for paragraph in paragraphs:
        if paragraph.startswith("*****"):
            break
        time_match = re.match(r"^(\d{1,2}:\d{2})\s*([ap])\.m\.\s+", paragraph, re.I)
        action = re.search(r"\bSenate (passed|agreed to|rejected|failed to pass)\b", paragraph, re.I)
        if not time_match or not action:
            continue
        measure = measure_in(paragraph[action.end():])
        if not measure:
            continue
        outcome = "failed" if action.group(1).lower() in {"rejected", "failed to pass"} else "passed"
        clock = f"{time_match.group(1)} {time_match.group(2).upper()}M"
        at = eastern_time(day.isoformat(), clock, "%Y-%m-%d %I:%M %p")
        description = paragraph[action.end():].split("-", 1)[-1].strip(" .")
        if description.upper().startswith(measure.upper()):
            description = ""
        key = f"senate-press-{day:%Y%m%d}-{re.sub(r'[^A-Z0-9]', '', measure.upper())}"
        store.upsert_decision({"key": key, "chamber": "Senate", "measure": measure,
                               "outcome": outcome, "description": description,
                               "method": "Unanimous consent" if "unanimous consent" in paragraph.lower() else "Floor action",
                               "at": at, "source": SENATE_PRESS})


def caption_text(raw: str) -> tuple[str, str]:
    cues = []
    first_time = ""
    for line in raw.splitlines():
        line = line.strip()
        if "-->" in line:
            if not first_time:
                first_time = line.split("-->")[0].strip()
            continue
        if not line or line.startswith(("WEBVTT", "X-TIMESTAMP-MAP", "NOTE")):
            continue
        cues.append(line)
    return " ".join(cues), first_time


def read_tally(video_url: str) -> tuple[int, int] | None:
    if not shutil.which("ffmpeg") or not shutil.which("tesseract"):
        return None
    with tempfile.TemporaryDirectory(prefix="vote-live-") as directory:
        folder = pathlib.Path(directory)
        ts = folder / "clip.ts"
        ts.write_bytes(fetch(video_url))
        image = folder / "tally.png"
        result = subprocess.run(["ffmpeg", "-v", "error", "-y", "-i", "clip.ts", "-ss", "00:00:06",
                                 "-vf", "crop=330:48:620:519,scale=1320:192", "-frames:v", "1", "tally.png"],
                                cwd=folder, capture_output=True, timeout=15)
        if result.returncode or not image.exists():
            return None
        result = subprocess.run(["tesseract", "tally.png", "stdout", "--psm", "6"],
                                cwd=folder, capture_output=True, timeout=15)
        text = result.stdout.decode("utf-8", "replace")
        match = re.search(r"YEA\D{0,10}(\d{1,3})\D{0,10}NAY\D{0,10}(\d{1,3})", text, re.I)
        if not match:
            return None
        yea, nay = map(int, match.groups())
        return (yea, nay) if yea <= 100 and nay <= 100 and yea + nay <= 100 else None


def process_senate_segment(raw: str, video_url: str, source_url: str, roster: dict[str, list[dict]],
                           press_measure: str, press_detail: str, observed_at: str | None = None):
    text, clock = caption_text(raw)
    if not text:
        return
    observed_at = observed_at or now()
    active = store.meta("senate_active")
    has_vote = bool(SPOKEN_RE.search(text))
    begins = bool(re.search(r"THE QUESTION IS,? SHALL|THE YEAS AND NAYS", text, re.I))
    if not active and (begins or has_vote):
        key = "senate-live-" + (store.meta("senate_stream_day") or dt.date.today().isoformat()) + "-" + clock[:8]
        active = key
        store.set_meta("senate_active", key)
        store.upsert_vote(key, chamber="Senate", measure=press_measure or "Vote in progress",
                          description=press_detail or "Senate floor vote", question="Roll call",
                          status="live", start_clock=clock, started_at=observed_at,
                          time_basis="Estimated from webcast segment", source=source_url,
                          tally_source="Senate webcast on-screen tally", tally_label="Unofficial")
        store.event("start", "Senate", key, "Senate roll call opened", source=source_url,
                    occurred_at=observed_at, time_kind="estimated")
    if not active:
        return
    vote = store.vote(active)
    if not vote or vote["status"] == "final":
        return
    # The broadcast labels these figures as unofficial. It may lag spoken votes.
    try:
        tally = read_tally(video_url)
    except Exception:
        tally = None
    if tally and [vote.get("yeas"), vote.get("nays")] != list(tally):
        store.upsert_vote(active, yeas=tally[0], nays=tally[1])
        store.event("tally", "Senate", active, f"Live board: {tally[0]} aye, {tally[1]} nay",
                    yeas=tally[0], nays=tally[1], source=source_url, label="Unofficial",
                    occurred_at=observed_at, time_kind="estimated")
    seen = set()
    for spoken, choice in SPOKEN_RE.findall(text):
        member = resolve_senator(spoken, roster)
        if not member:
            continue
        choice = "Aye" if choice in {"AYE", "YEA"} else "Nay"
        marker = (member["id"], choice)
        if marker in seen:
            continue
        seen.add(marker)
        outcome = store.member(active, member["id"], {**member, "choice": choice, "source": "Captions"})
        if outcome in {"new", "changed"}:
            latest = store.vote(active)
            wording = f'{member["name"]} changed to {choice}' if outcome == "changed" else f'{member["name"]}: {choice}'
            store.event("correction" if outcome == "changed" else "member", "Senate", active, wording,
                        member=member["name"], party=member["party"], state=member["state"], choice=choice,
                        yeas=latest.get("yeas"), nays=latest.get("nays"), source=source_url,
                        label="Caption + live board", occurred_at=observed_at, time_kind="estimated")
    final = re.search(r"ON THIS VOTE,? THE YEAS ARE\s*(\d{1,3}),?\s*THE NAYS ARE\s*(\d{1,3})", text, re.I)
    if final:
        yea, nay = map(int, final.groups())
        store.upsert_vote(active, status="final", yeas=yea, nays=nay, end_clock=clock,
                          final_at=observed_at,
                          tally_label="Announced by presiding officer", final_source=source_url,
                          duration_seconds=duration(clock, vote.get("start_clock", "")))
        store.event("final", "Senate", active, f"Presiding officer announced {yea} aye, {nay} nay",
                    yeas=yea, nays=nay, source=source_url, label="Floor announcement",
                    occurred_at=observed_at, time_kind="estimated")
        store.set_meta("senate_active", None)


def duration(end: str, start: str) -> int | None:
    try:
        def sec(value):
            h, m, s = value.split(":")
            return int(h) * 3600 + int(m) * 60 + float(s)
        delta = sec(end) - sec(start)
        return round(delta) if delta >= 0 else None
    except (ValueError, AttributeError):
        return None


backfill_started: dict[str, float] = {}


def backfill_senate_captions(caption_url: str, session: str, segment_names: list[str]):
    saved = archive.saved_captions(session)
    missing = [(pos, name) for pos, name in enumerate(segment_names) if name not in saved]
    captured_at = dt.datetime.now(dt.timezone.utc)

    def capture(item):
        pos, name = item
        url = urllib.parse.urljoin(caption_url, name)
        try:
            raw = fetch(url).decode("utf-8", "replace")
            observed = (captured_at - dt.timedelta(seconds=12 * (len(segment_names) - pos))).isoformat(timespec="seconds")
            archive.caption(session, name, observed, url, raw)
        except Exception:
            pass

    with concurrent.futures.ThreadPoolExecutor(max_workers=8) as pool:
        list(pool.map(capture, missing))


def senate_live_loop():
    roster = {}
    press_measure = press_detail = ""
    last_discover = last_press = 0.0
    caption_url = video_url = source_url = ""
    while True:
        if store.mode() != "live":
            time.sleep(2)
            continue
        if not session_gate.is_open("Senate"):
            time.sleep(60)
            continue
        try:
            if time.monotonic() - last_discover > 300 or not caption_url:
                caption_url, video_url, source_url = senate_stream()
                last_discover = time.monotonic()
                day = re.search(r"filename=([A-Za-z0-9]+)", source_url).group(1)
                if store.meta("senate_stream_day") != day:
                    store.set_meta("senate_stream_day", day)
                    store.set_meta("senate_caption_cursor", None)
                    store.set_meta("senate_active", None)
            if time.monotonic() - last_press > 60:
                press_measure, press_detail = senate_press_context()
                last_press = time.monotonic()
            playlist = fetch(caption_url).decode("utf-8", "replace")
            segment_names = re.findall(r"(?m)^(text_\d+_\d+\.vtt)$", playlist)
            if not segment_names:
                raise ValueError("Senate caption playlist is empty")
            session = store.meta("senate_stream_day") or dt.date.today().isoformat()
            if time.monotonic() - backfill_started.get(session, 0) > 600:
                backfill_started[session] = time.monotonic()
                threading.Thread(target=backfill_senate_captions,
                                 args=(caption_url, session, segment_names.copy()), daemon=True).start()
            cursor = store.meta("senate_caption_cursor")
            if cursor is None:
                cursor = max(0, len(segment_names) - 8)
            # Bound catch-up after sleep or network outage to recent 20 minutes.
            cursor = max(cursor, len(segment_names) - 100)
            if not roster:
                roster = load_latest_senate_roster()
            for pos in range(cursor, len(segment_names)):
                name = segment_names[pos]
                raw = fetch(urllib.parse.urljoin(caption_url, name)).decode("utf-8", "replace")
                number = re.search(r"_(\d+)\.vtt$", name).group(1)
                video_name = f"index_1_{number}.ts"
                observed = (dt.datetime.now(dt.timezone.utc) -
                            dt.timedelta(seconds=12 * (len(segment_names) - pos))).isoformat(timespec="seconds")
                archive.caption(session, name, observed, urllib.parse.urljoin(caption_url, name), raw)
                process_senate_segment(raw, urllib.parse.urljoin(video_url, video_name), source_url,
                                       roster, press_measure, press_detail, observed)
                store.set_meta("senate_caption_cursor", pos + 1)
            store.source("Senate webcast", "connected", f"Captions through segment {len(segment_names)}")
        except Exception as exc:
            store.source("Senate webcast", "retrying", str(exc)[:150])
        time.sleep(12)


def senate_menu(congress=None, session=None) -> tuple[ET.Element, int, int]:
    if congress is None:
        congress, session = congress_session(dt.datetime.now(ZoneInfo("America/New_York")).year)
    url = f"https://www.senate.gov/legislative/LIS/roll_call_lists/vote_menu_{congress}_{session}.xml"
    root = ET.fromstring(fetch(url))
    if (root.tag != "vote_summary" or root.findtext("congress") != str(congress)
            or root.findtext("session") != str(session) or root.find("votes") is None):
        raise ValueError(f"Invalid Senate menu for {congress}/{session}")
    return root, congress, session


class VoteDetailUnavailable(Exception):
    pass


def senate_vote_detail(congress: int, session: int, number: int) -> tuple[ET.Element, str]:
    url = f"https://www.senate.gov/legislative/LIS/roll_call_votes/vote{congress}{session}/vote_{congress}_{session}_{number:05d}.xml"
    raw = fetch(url)
    if b"Roll Call Vote Unavailable" in raw or not raw.lstrip().startswith(b"<?xml"):
        raise VoteDetailUnavailable(f"Roll {number} is listed; member detail has not been posted")
    return ET.fromstring(raw), url


def load_latest_senate_roster():
    menu, congress, session = senate_menu()
    for vote in menu.findall("./votes/vote")[:5]:
        try:
            root, _ = senate_vote_detail(congress, session, int(vote.findtext("vote_number")))
            return senate_roster(root)
        except VoteDetailUnavailable:
            continue
    return {}


def reconcile_official(chamber, scope, numbers, ingest):
    meta_key = f"{chamber}_official_scopes"
    scopes = json.loads(json.dumps(store.meta(meta_key, {})))
    name = "-".join(map(str, scope))
    state = scopes.setdefault(name, {"seen": [], "high_water": 0, "scan": 0, "errors": {}})
    state["seen"] = sorted(set(state["seen"]) | set(numbers))
    missing = [n for n in state["seen"] if (chamber, *scope, n) not in archive.official]
    for number in state["seen"]:
        if number not in missing:
            state["high_water"] = max(state["high_water"], number)
            state["errors"].pop(str(number), None)
    if missing:
        newest = missing[-1]
        older = [n for n in missing[:-1] if n > state["scan"]] or missing[:-1]
        selected = [newest] + (older[:1] if older else [])
        for number in selected:
            try:
                ingest(number)
                state["high_water"] = max(state["high_water"], number)
                state["errors"].pop(str(number), None)
            except Exception as exc:
                state["errors"][str(number)] = f"{type(exc).__name__}: {exc}"[:180]
            if number != newest:
                state["scan"] = number
    store.set_meta(meta_key, scopes)
    if state["errors"]:
        return "retrying", f"{name}: " + "; ".join(f"roll {n}: {e}" for n, e in state["errors"].items())
    return "connected", f"{name}: {len(state['seen'])} listed, high-water {state['high_water']}"


def parse_senate(root, congress, session, number, url):
    if (root.tag != "roll_call_vote" or root.findtext("congress") != str(congress)
            or root.findtext("session") != str(session) or root.findtext("vote_number") != str(number)
            or root.find("./count/yeas") is None or root.find("./count/nays") is None
            or not root.findall("./members/member")):
        raise ValueError(f"Invalid Senate detail {congress}/{session} roll {number}")
    measure = root.findtext("./document/document_name") or measure_in(root.findtext("vote_question_text") or "")
    key = f"senate-{congress}-{session}-{number}"
    members, parties = {}, {}
    for node in root.findall("./members/member"):
        party = node.findtext("party") or "?"
        choice = node.findtext("vote_cast") or "Not Voting"
        info = {"name": " ".join(filter(None, [node.findtext("first_name"), node.findtext("last_name")])),
                "party": party, "state": node.findtext("state") or "", "choice": choice,
                "id": node.findtext("lis_member_id") or ""}
        members[info["id"]] = info
        parties.setdefault(party, {"Aye": 0, "Nay": 0, "Present": 0, "Not Voting": 0})
        bucket = {"Yea": "Aye", "Nay": "Nay", "Present": "Present"}.get(choice, "Not Voting")
        parties[party][bucket] += 1
    yea, nay = int(root.findtext("./count/yeas")), int(root.findtext("./count/nays"))
    senate_date = " ".join((root.findtext("vote_date") or "").split())
    final_at = eastern_time("", senate_date, " %B %d, %Y, %I:%M %p")
    if not final_at:
        raise ValueError(f"Invalid Senate date for roll {number}")
    candidates = []
    for vote in store.snapshot()["votes"]:
        if (not measure or vote.get("chamber") != "Senate" or vote.get("status") != "final"
                or not vote["key"].startswith("senate-live-") or vote.get("roll_number")
                or vote.get("measure", "").replace(" ", "").upper() != measure.replace(" ", "").upper()
                or (vote.get("yeas"), vote.get("nays")) != (yea, nay)):
            continue
        try:
            elapsed = abs((dt.datetime.fromisoformat(vote["final_at"]) - dt.datetime.fromisoformat(final_at)).total_seconds())
        except (KeyError, TypeError, ValueError):
            continue
        if elapsed <= 3600:
            candidates.append(vote["key"])
    if len(candidates) == 1:
        key = candidates[0]
    store.official_result(
        key, f"senate-{congress}-{session}-{number}", ET.tostring(root, encoding="unicode"),
        backfill=True, chamber="Senate", measure=measure,
        description=root.findtext("./document/document_title") or "",
        question=root.findtext("vote_question_text") or "", status="final",
        yeas=yea, nays=nay,
        present=int(root.findtext("./count/present") or 0),
        absent=int(root.findtext("./count/absent") or 0),
        source=url, final_source=url, tally_label="Official roll call", members=members,
        parties=parties, roll_number=number, result=root.findtext("vote_result") or "",
        final_at=final_at, time_basis="Official roll-call time",
        official_text=f"Official roll call {number}: {yea} aye, {nay} nay",
    )


def reconcile_senate(congress, session):
    menu, _, _ = senate_menu(congress, session)
    numbers = []
    by_number = {}
    for vote in menu.findall("./votes/vote"):
        number = int(vote.findtext("vote_number") or "")
        if number < 1:
            raise ValueError("Invalid Senate roll number")
        numbers.append(number)
        by_number[number] = vote

    def ingest(number):
        try:
            root, url = senate_vote_detail(congress, session, number)
        except VoteDetailUnavailable:
            vote = by_number.get(number)
            today = dt.datetime.now(ZoneInfo("America/New_York"))
            if (vote is not None and congress_session(today.year) == (congress, session)
                    and (vote.findtext("vote_date") or "").lower() == today.strftime("%d-%b").lower()
                    and (congress, session, number) not in archive.menu_only):
                yea = int(vote.findtext("./vote_tally/yeas"))
                nay = int(vote.findtext("./vote_tally/nays"))
                menu_url = f"https://www.senate.gov/legislative/LIS/roll_call_lists/vote_menu_{congress}_{session}.xml"
                key = f"senate-{congress}-{session}-{number}"
                store.upsert_vote(key, chamber="Senate", measure=measure_in(vote.findtext("issue") or "") or vote.findtext("issue") or "",
                                  description=vote.findtext("title") or "", question=vote.findtext("question") or "",
                                  status="final", yeas=yea, nays=nay, source=menu_url, final_source=menu_url,
                                  tally_label="Official Senate vote list", roll_number=number,
                                  result=vote.findtext("result") or "",
                                  time_basis="Official vote list date; exact time unavailable")
                store.event("official", "Senate", key, f"Senate roll {number}: {yea} aye, {nay} nay",
                            yeas=yea, nays=nay, source=menu_url, label="Official vote list")
            raise
        parse_senate(root, congress, session, number, url)

    return reconcile_official("senate", (congress, session), numbers, ingest)


def latest_house_index(year):
    base = f"https://clerk.house.gov/evslegacy/{year}"
    page = fetch(f"{base}/index.asp").decode("utf-8", "replace")
    pages = sorted(set(re.findall(r'href=["\']?(ROLL_\d+\.asp)', page, re.I)),
                   key=lambda name: int(re.search(r"\d+", name).group()), reverse=True)
    numbers = {int(x) for x in re.findall(r"rollnumber=(\d+)", page, re.I)}
    if not pages and not numbers and not (str(year) in page and re.search(r"roll call votes", page, re.I)):
        raise ValueError(f"Invalid House index for {year}")
    if pages:
        key = f"house_index_page_{year}"
        position = store.meta(key, 0) % len(pages)
        subpage = fetch(f"{base}/{pages[position]}").decode("utf-8", "replace")
        found = {int(x) for x in re.findall(r"rollnumber=(\d+)", subpage, re.I)}
        if not found:
            raise ValueError(f"Invalid House index page {pages[position]}")
        numbers.update(found)
        store.set_meta(key, (position + 1) % len(pages))
    if any(n < 1 for n in numbers):
        raise ValueError(f"Invalid House roll number for {year}")
    return sorted(numbers)


def collect_house_floor_decisions():
    day = dt.datetime.now(ZoneInfo("America/New_York")).date()
    url = f"https://clerk.house.gov/floor/{day:%Y%m%d}.xml"
    try:
        root = ET.fromstring(fetch(url))
    except urllib.error.HTTPError as exc:
        if exc.code == 404:
            return
        raise
    for action in root.findall("./floor_actions/floor_action"):
        measure = measure_in(action.findtext("action_item") or "")
        description_node = action.find("action_description")
        if not measure or description_node is None:
            continue
        description = " ".join("".join(description_node.itertext()).split())
        if re.search(r"\bRoll no\.|rollnumber=", ET.tostring(description_node, encoding="unicode"), re.I):
            continue
        if not re.search(r"suspend.*(?:agree|pass)|bill is passed|resolution is agreed|on passage|on agreeing to the resolution|motion to concur", description, re.I):
            continue
        if re.search(r"\b(?:failed|rejected|not agreed to)\b", description, re.I):
            outcome = "failed"
        elif re.search(r"\b(?:passed|agreed to)\b", description, re.I):
            outcome = "passed"
        else:
            continue
        stamp = action.find("action_time")
        clock = stamp.get("for-search") if stamp is not None else ""
        at = eastern_time("", clock, " %Y%m%dT%H:%M:%S")
        store.upsert_decision({"key": f"house-floor-{action.get('unique-id')}",
                               "chamber": "House", "measure": measure,
                               "outcome": outcome, "description": "",
                               "method": "Voice vote" if "voice vote" in description.lower() else "Unanimous consent" if "without objection" in description.lower() else "Floor action",
                               "at": at, "source": url})


def parse_house(root: ET.Element, year: int, number: int, url: str, *, backfill=False):
    meta = root.find("vote-metadata")
    congress, session = congress_session(year)
    if (root.tag != "rollcall-vote" or meta is None or meta.findtext("rollcall-num") != str(number)
            or meta.findtext("congress") != str(congress)
            or meta.findtext("session") != ("1st" if session == 1 else "2nd")):
        return False
    totals = meta.find("./vote-totals/totals-by-vote")
    candidate_totals = meta.findall("./vote-totals/totals-by-candidate")
    if totals is None and not candidate_totals:
        return False
    def counts(node):
        values = [int(node.findtext(tag)) for tag in
                  ("yea-total", "nay-total", "present-total", "not-voting-total")]
        if any(value < 0 for value in values):
            raise ValueError("Negative House count")
        return values
    if totals is not None and backfill:
        try:
            counts(totals)
        except (TypeError, ValueError):
            return False
    members = {}
    for node in root.findall("./vote-data/recorded-vote"):
        legislator = node.find("legislator")
        if legislator is None:
            continue
        member_id = legislator.attrib.get("name-id") or legislator.text or ""
        members[member_id] = {"id": member_id, "name": clean(legislator.text or ""),
                              "party": legislator.attrib.get("party", ""), "state": legislator.attrib.get("state", ""),
                              "choice": node.findtext("vote") or ""}
    parties = {}
    try:
        for node in meta.findall("./vote-totals/totals-by-party"):
            party = {"Republican": "R", "Democratic": "D", "Independent": "I"}.get(node.findtext("party") or "", "?")
            party_totals = {}
            for tag, label in (("yea-total", "Aye"), ("nay-total", "Nay"),
                               ("present-total", "Present"), ("not-voting-total", "Not Voting")):
                count = optional_count(node, tag)
                if count is not None:
                    party_totals[label] = count
                elif node.find(tag) is not None:
                    return False
            parties[party] = party_totals
    except ValueError:
        return False
    key = f"house-{year}-{number}"
    vote_type = meta.findtext("vote-type")
    if vote_type is None:
        vote_type = meta.findtext("vote_type")
    vote_type = vote_type or ""
    choice_totals = {}
    try:
        if totals is not None:
            choice_labels = {"yea-total": "Yea", "nay-total": "Nay",
                             "present-total": "Present", "not-voting-total": "Not Voting"}
            for label_tag, label in choice_labels.items():
                count = optional_count(totals, label_tag)
                if count is not None:
                    choice_totals[label] = count
            for name in ("yeas", "nays", "present", "absent"):
                totals_tag = {"yeas": "yea-total", "nays": "nay-total",
                              "present": "present-total", "absent": "not-voting-total"}[name]
                if totals.find(totals_tag) is not None and optional_count(totals, totals_tag) is None:
                    return False
        else:
            for node in candidate_totals:
                label = node.findtext("candidate")
                count = optional_count(node, "candidate-total")
                if not label or count is None or label in choice_totals:
                    return False
                choice_totals[label] = count
    except ValueError:
        return False
    if not choice_totals:
        return False

    nonbinary = totals is None or vote_type.upper() == "QUORUM"
    action_time_node = meta.find("action-time")
    action_time = (action_time_node.attrib.get("time-etz") if action_time_node is not None else "") or ""
    final_at = eastern_time(meta.findtext("action-date") or "", action_time, "%d-%b-%Y %H:%M")
    if not final_at or not members:
        return False
    fields = {"chamber": "House",
              "measure": measure_in(meta.findtext("legis-num") or "") or meta.findtext("legis-num") or "",
              "description": meta.findtext("vote-desc") or "",
              "question": meta.findtext("vote-question") or "", "status": "final",
              "result": meta.findtext("vote-result") or "", "source": url, "final_source": url,
              "tally_label": "Official Clerk roll call", "roll_number": number,
              "members": members, "choice_totals": choice_totals,
              "vote_type": vote_type,
              "parties": parties, "final_at": final_at,
              "time_basis": "Official Clerk roll-call time"}
    clear_fields = []
    if totals is not None:
        for name, tag in (("present", "present-total"), ("absent", "not-voting-total")):
            value = optional_count(totals, tag)
            if value is not None:
                fields[name] = value
            else:
                clear_fields.append(name)
    else:
        clear_fields.extend(("yeas", "nays", "present", "absent"))
    yea = optional_count(totals, "yea-total") if totals is not None else None
    nay = optional_count(totals, "nay-total") if totals is not None else None
    if nonbinary:
        clear_fields.extend(("yeas", "nays"))
    if yea is not None and not nonbinary:
        fields["yeas"] = yea
    elif yea is None:
        clear_fields.append("yeas")
    if nay is not None and not nonbinary:
        fields["nays"] = nay
    elif nay is None:
        clear_fields.append("nays")
    wording = f"House roll {number} recorded"
    if yea is not None and nay is not None and not nonbinary:
        wording = f"House roll {number}: {yea} aye, {nay} nay"
    store.official_result(
        key, f"house-{year}-{number}", ET.tostring(root, encoding="unicode"),
        backfill=backfill, clear_fields=tuple(dict.fromkeys(clear_fields)),
        official_text=wording, **fields,
    )
    return True


def reconcile_house(year):
    numbers = latest_house_index(year)

    def ingest(number):
        url = f"https://clerk.house.gov/evs/{year}/roll{number:03d}.xml"
        root = ET.fromstring(fetch(url))
        if not parse_house(root, year, number, url, backfill=True):
            raise ValueError(f"Unable to parse House {year} roll {number}")

    status, detail = reconcile_official("house", (year,), numbers, ingest)
    scopes = json.loads(json.dumps(store.meta("house_official_scopes", {})))
    state = scopes[str(year)]
    archived = [identity[2] for identity in archive.official if identity[:2] == ("house", year)]
    number = max([state["high_water"], *state["seen"], *archived], default=0) + 1
    try:
        ingest(number)
    except urllib.error.HTTPError as exc:
        if exc.code == 404:
            state.pop("probe_error", None)
        else:
            state["probe_error"] = f"roll {number}: HTTPError: {exc}"[:180]
    except Exception as exc:
        state["probe_error"] = f"roll {number}: {type(exc).__name__}: {exc}"[:180]
    else:
        state["seen"] = sorted(set(state["seen"]) | {number})
        state["high_water"] = max(state["high_water"], number)
        state.pop("probe_error", None)
    store.set_meta("house_official_scopes", scopes)
    if state.get("probe_error"):
        return "retrying", f"{detail}; next-roll probe {state['probe_error']}"
    return status, detail


def poll_official(chamber, year, include_older):
    scopes = [congress_session(year) if chamber == "senate" else (year,)]
    if include_older:
        previous = congress_session(year - 1) if chamber == "senate" else (year - 1,)
        older = [previous]
        for name in store.meta(f"{chamber}_official_scopes", {}):
            scope = tuple(map(int, name.split("-")))
            if scope not in scopes and scope not in older:
                older.append(scope)
        key = f"{chamber}_older_scope_position"
        position = store.meta(key, 0) % len(older)
        scopes.append(older[position])
        store.set_meta(key, (position + 1) % len(older))
    results = []
    errors_key = f"{chamber}_source_errors"
    source_errors = dict(store.meta(errors_key, {}))
    for scope in scopes:
        name = "-".join(map(str, scope))
        try:
            results.append((reconcile_senate(*scope) if chamber == "senate" else reconcile_house(*scope)))
            source_errors.pop(name, None)
        except Exception as exc:
            source_errors[name] = f"{type(exc).__name__}: {exc}"[:180]
    store.set_meta(errors_key, source_errors)
    errors = [detail for status, detail in results if status != "connected"]
    errors.extend(f"{name}: {detail}" for name, detail in source_errors.items())
    for name, state in store.meta(f"{chamber}_official_scopes", {}).items():
        if tuple(map(int, name.split("-"))) not in scopes:
            if state.get("errors"):
                errors.append(f"{name}: " + "; ".join(
                    f"roll {number}: {error}" for number, error in state["errors"].items()))
            if state.get("probe_error"):
                errors.append(f"{name}: next-roll probe {state['probe_error']}")
    return ("retrying", "; ".join(errors)[:500]) if errors else ("connected", "; ".join(detail for _, detail in results)[:500])


def senate_official_loop():
    older_checked = 0.0
    while True:
        if store.mode() != "live":
            time.sleep(2)
            continue
        is_open = session_gate.is_open("Senate")
        include_older = not older_checked or time.monotonic() - older_checked >= 300
        status, detail = poll_official("senate", dt.datetime.now(ZoneInfo("America/New_York")).year, include_older)
        if include_older:
            older_checked = time.monotonic()
        store.source("Senate roll calls", status, detail)
        time.sleep(30 if is_open else 300)


def house_loop():
    older_checked = 0.0
    while True:
        if store.mode() != "live":
            time.sleep(2)
            continue
        is_open = session_gate.is_open("House")
        try:
            include_older = not older_checked or time.monotonic() - older_checked >= 300
            status, detail = poll_official("house", dt.datetime.now(ZoneInfo("America/New_York")).year, include_older)
            if include_older:
                older_checked = time.monotonic()
            if is_open:
                collect_house_floor_decisions()
            store.source("House Clerk", status, detail)
        except Exception as exc:
            store.source("House Clerk", "retrying", str(exc)[:150])
        time.sleep(20 if is_open else 300)



def main():
    for target in (senate_live_loop, senate_official_loop, house_loop):
        threading.Thread(target=target, daemon=True, name=target.__name__).start()
    print("Congress Vote Live collector started", flush=True)
    try:
        while True:
            time.sleep(3600)
    except KeyboardInterrupt:
        pass


if __name__ == "__main__":
    main()
