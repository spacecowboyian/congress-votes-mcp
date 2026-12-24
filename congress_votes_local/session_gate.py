"""Pause floor collection while official schedules say a chamber is adjourned."""

from __future__ import annotations

import datetime as dt
import html
import json
import re
import threading
import time
from zoneinfo import ZoneInfo

EASTERN = ZoneInfo("America/New_York")
HOUSE_FLOOR = "https://clerk.house.gov/Home/ViewFloorActions"
SENATE_SCHEDULE = "https://www.senate.gov/legislative/schedule/floor_schedule.json"
SENATE_PRESS = "https://www.dailypress.senate.gov/"


def plain(raw: str) -> str:
    return " ".join(html.unescape(re.sub(r"<[^>]*>", " ", raw)).split())


def house_open(raw: str, current: dt.datetime) -> bool:
    text = plain(raw)
    match = re.search(
        r"(?:The House adjourned|The Speaker announced that the House do now adjourn)"
        r".{0,200}?next meeting is scheduled for "
        r"(\d{1,2}:\d{2}\s*[ap]\.m\.) on ([A-Z][a-z]+ \d{1,2}, \d{4})",
        text, re.I,
    )
    if not match:
        return True  # No reliable adjournment signal; keep checking for votes.
    when = dt.datetime.strptime(
        f"{match.group(2)} {match.group(1).replace('.', '').upper()}",
        "%B %d, %Y %I:%M %p",
    ).replace(tzinfo=EASTERN)
    return current.astimezone(EASTERN) >= when


def senate_open(schedule_raw: str, press_raw: str, current: dt.datetime) -> bool:
    current = current.astimezone(EASTERN)
    schedule = json.loads(schedule_raw)["floorProceedings"][0]
    convene = dt.datetime(
        int(schedule["conveneYear"]), int(schedule["conveneMonth"]),
        int(schedule["conveneDay"]), int(schedule["conveneHour"]),
        int(schedule["conveneMinutes"]), tzinfo=EASTERN,
    )
    if current < convene:
        return False
    # The Daily Press lists the current day's updates newest first. Limit the
    # search to that day so yesterday's adjournment cannot close today's floor.
    heading = re.search(
        rf"(?:Monday|Tuesday|Wednesday|Thursday|Friday|Saturday|Sunday), "
        rf"{current.strftime('%B')} {current.day}, {current.year}</a></h3>",
        press_raw, re.I,
    )
    if heading:
        section = press_raw[heading.end():]
        next_day = re.search(r"(?:Monday|Tuesday|Wednesday|Thursday|Friday|Saturday|Sunday), "
                             r"[A-Z][a-z]+ \d{1,2}, \d{4}</a></h3>", section)
        if next_day:
            section = section[:next_day.start()]
        matches = re.findall(r"The Senate (adjourned|convened)\b", plain(section), re.I)
        if matches:
            return matches[0].lower() != "adjourned"
    return True


class SessionGate:
    def __init__(self, fetch):
        self.fetch = fetch
        self.lock = threading.Lock()
        self.cache: dict[str, tuple[float, bool]] = {}

    def is_open(self, chamber: str) -> bool:
        with self.lock:
            checked, result = self.cache.get(chamber, (0.0, True))
            if chamber in self.cache and time.monotonic() - checked < 300:
                return result
            current = dt.datetime.now(dt.timezone.utc)
            try:
                if chamber == "House":
                    result = house_open(self.fetch(HOUSE_FLOOR).decode("utf-8", "replace"), current)
                elif chamber == "Senate":
                    result = senate_open(
                        self.fetch(SENATE_SCHEDULE).decode("utf-8", "replace"),
                        self.fetch(SENATE_PRESS).decode("utf-8", "replace"), current,
                    )
                else:
                    raise ValueError(f"Unknown chamber: {chamber}")
            except Exception:
                result = True  # Do not silently miss votes when a schedule source fails.
            self.cache[chamber] = (time.monotonic(), result)
            return result
