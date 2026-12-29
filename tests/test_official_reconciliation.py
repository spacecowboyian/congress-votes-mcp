"""Offline official-source reconciliation using isolated collector storage."""

import datetime as dt
import os
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch
from urllib.error import URLError
import xml.etree.ElementTree as ET


_import_data = tempfile.TemporaryDirectory()
_old_data = os.environ.get("CONGRESS_VOTES_DATA_DIR")
os.environ["CONGRESS_VOTES_DATA_DIR"] = _import_data.name
from congress_votes_local import collector
if _old_data is None:
    os.environ.pop("CONGRESS_VOTES_DATA_DIR")
else:
    os.environ["CONGRESS_VOTES_DATA_DIR"] = _old_data

FIXTURES = Path(__file__).parent / "fixtures" / "official-opening"


def synthetic_senate_menu(congress, session, numbers):
    votes = "".join(f"<vote><vote_number>{n}</vote_number></vote>" for n in numbers)
    return f"<vote_summary><congress>{congress}</congress><session>{session}</session><votes>{votes}</votes></vote_summary>".encode()


def synthetic_house_index(year, numbers):
    links = "".join(f'<a href="?year={year}&rollnumber={n}">{n}</a>' for n in numbers)
    return f"<html><title>{year} Roll Call Votes</title>{links}</html>".encode()


class OfficialReconciliationTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        root = Path(self.tmp.name)
        self.old = (collector.DATA, collector.STATE_FILE, collector.LIVE_STATE_FILE,
                    collector.ARCHIVE_FILE, collector.archive, collector.store)
        collector.DATA = root
        collector.STATE_FILE = root / "state.json"
        collector.LIVE_STATE_FILE = root / "live_state.json"
        collector.ARCHIVE_FILE = root / "archive.sqlite"
        collector.archive = collector.Archive()
        collector.store = collector.Store()
        self.responses = {}
        self.requests = []
        self.fetch_patch = patch.object(collector, "fetch", side_effect=self.fetch)
        self.fetch_patch.start()
        collector.store.set_meta("house_official_cursor", 383)
        collector.store.set_meta("senate_official_cursor", 340)

    def tearDown(self):
        self.fetch_patch.stop()
        collector.archive.db.close()
        (collector.DATA, collector.STATE_FILE, collector.LIVE_STATE_FILE,
         collector.ARCHIVE_FILE, collector.archive, collector.store) = self.old
        self.tmp.cleanup()

    def fetch(self, url, *args, **kwargs):
        self.requests.append(url)
        response = self.responses[url]
        if isinstance(response, Exception):
            raise response
        return response

    def senate(self, congress, session, numbers):
        menu = f"https://www.senate.gov/legislative/LIS/roll_call_lists/vote_menu_{congress}_{session}.xml"
        self.responses[menu] = synthetic_senate_menu(congress, session, numbers)
        for number in numbers:
            fixture = FIXTURES / f"senate-{congress}-{session}-roll{number:03d}.xml"
            url = f"https://www.senate.gov/legislative/LIS/roll_call_votes/vote{congress}{session}/vote_{congress}_{session}_{number:05d}.xml"
            self.responses[url] = fixture.read_bytes()

    def house(self, year, numbers):
        self.responses[f"https://clerk.house.gov/evslegacy/{year}/index.asp"] = synthetic_house_index(year, numbers)
        for number in numbers:
            self.responses[f"https://clerk.house.gov/evs/{year}/roll{number:03d}.xml"] = (
                FIXTURES / f"clerk-{year}-roll{number:03d}.xml").read_bytes()

    def snapshots(self):
        return collector.archive.db.execute("SELECT COUNT(*) FROM vote_snapshots").fetchone()[0]

    def test_senate_cold_start_gap_and_idempotence(self):
        self.senate(119, 2, [316, 315])
        self.assertEqual(collector.reconcile_senate(119, 2)[0], "connected")
        for number in (315, 316):
            vote = collector.store.vote(f"senate-119-2-{number}")
            self.assertEqual(vote["roll_number"], number)
            self.assertEqual(vote["final_at"][:10], "2026-12-17")
        self.assertNotEqual(collector.store.vote("senate-119-2-315")["final_at"],
                            collector.store.vote("senate-119-2-316")["final_at"])
        count, events = self.snapshots(), collector.archive.counts()["vote_events"]
        collector.reconcile_senate(119, 2)
        collector.reconcile_senate(119, 2)
        self.assertEqual((self.snapshots(), collector.archive.counts()["vote_events"]), (count, events))
        self.assertEqual(collector.store.meta("senate_official_cursor"), 340)

    def test_failed_detail_does_not_block_later_or_mark_gap_complete(self):
        self.senate(119, 2, [315, 316])
        url = next(url for url in self.responses if url.endswith("_00315.xml"))
        detail = self.responses[url]
        self.responses[url] = b"<broken"
        status, message = collector.reconcile_senate(119, 2)
        self.assertEqual(status, "retrying")
        self.assertIn("roll 315", message)
        self.assertIsNotNone(collector.store.vote("senate-119-2-316"))
        self.assertIsNone(collector.store.vote("senate-119-2-315"))
        state = collector.store.meta("senate_official_scopes")["119-2"]
        self.assertEqual(state["high_water"], 316)
        self.assertIn("315", state["errors"])
        self.responses[url] = detail
        self.assertEqual(collector.reconcile_senate(119, 2)[0], "connected")
        self.assertIsNotNone(collector.store.vote("senate-119-2-315"))

    def test_senate_outgoing_january_and_incoming_roll_one(self):
        self.senate(116, 2, [291])
        self.senate(117, 1, [])
        self.assertEqual(collector.poll_official("senate", 2021, True)[0], "connected")
        outgoing = collector.store.vote("senate-116-2-291")
        self.assertEqual(outgoing["final_at"], "2021-01-01T13:01-05:00")
        self.senate(119, 1, [1])
        self.assertEqual(collector.reconcile_senate(119, 1)[0], "connected")
        incoming = collector.store.vote("senate-119-1-1")
        self.assertEqual(incoming["final_at"], "2025-01-09T14:54-05:00")
        self.assertNotEqual(outgoing["key"], incoming["key"])
        self.assertEqual(collector.store.meta("senate_official_cursor"), 340)

    def test_empty_menu_is_not_network_or_parse_failure(self):
        self.senate(119, 1, [])
        self.assertEqual(collector.reconcile_senate(119, 1)[0], "connected")
        url = next(iter(self.responses))
        for invalid in (URLError("offline"), b"<html>failure</html>", b"<vote_summary/>"):
            self.responses[url] = invalid
            with self.assertRaises((URLError, ValueError, ET.ParseError)):
                collector.reconcile_senate(119, 1)

    def test_house_real_openings_gap_and_later_roll(self):
        self.house(2025, [1, 2, 3])
        self.house(2023, [18, 19, 20])
        for _ in range(3):
            result25 = collector.reconcile_house(2025)
            result23 = collector.reconcile_house(2023)
        self.assertEqual(result25[0], "retrying")
        self.assertEqual(result23[0], "retrying")
        for year, number in ((2025, 1), (2025, 3), (2023, 19)):
            self.assertIsNotNone(collector.store.vote(f"house-{year}-{number}"))
            self.assertIn(f"https://clerk.house.gov/evs/{year}/roll{number:03d}.xml", self.requests)
        self.assertIn("2", collector.store.meta("house_official_scopes")["2025"]["errors"])
        self.assertEqual(collector.store.meta("house_official_scopes")["2025"]["high_water"], 3)
        self.assertEqual(collector.store.meta("house_official_cursor"), 383)
        count = self.snapshots()
        collector.reconcile_house(2025)
        collector.reconcile_house(2023)
        self.assertEqual(self.snapshots(), count)

    def test_house_empty_and_bad_source(self):
        self.house(2025, [])
        self.assertEqual(collector.reconcile_house(2025)[0], "connected")
        url = "https://clerk.house.gov/evslegacy/2025/index.asp"
        self.responses[url] = b"<html>unavailable</html>"
        with self.assertRaises(ValueError):
            collector.reconcile_house(2025)


if __name__ == "__main__":
    unittest.main()
