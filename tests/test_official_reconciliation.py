"""Offline official-source reconciliation using isolated collector storage."""

import datetime as dt
import json
import os
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch
from urllib.error import HTTPError, URLError
import xml.etree.ElementTree as ET
from zoneinfo import ZoneInfo

from scripts import archive as archive_exporter
from scripts import publisher
from scripts.validate_archive import validate_archive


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
        if url not in self.responses and url.startswith("https://clerk.house.gov/evs/") and url.endswith(".xml"):
            raise HTTPError(url, 404, "synthetic not yet published", {}, None)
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

    def test_combined_openings_and_senate_reconciliation_replay(self):
        self.senate(116, 2, [291])
        self.senate(117, 1, [])
        self.assertEqual(collector.poll_official("senate", 2021, True)[0], "connected")
        self.senate(119, 1, [1])
        self.assertEqual(collector.reconcile_senate(119, 1)[0], "connected")
        expected = {
            (2025, 1): ({"Yea": 0, "Nay": 0, "Present": 433, "Not Voting": 2}, "Passed"),
            (2025, 2): ({"Johnson (LA)": 218, "Jeffries": 215, "Emmer": 1, "Present": 0, "Not Voting": 0}, "Johnson (LA)"),
            (2025, 3): ({"Yea": 216, "Nay": 210, "Present": 0, "Not Voting": 8}, "Passed"),
            (2023, 18): ({"McCarthy": 216, "Jeffries": 212, "Jordan": 2, "Biggs": 2, "Present": 2, "Not Voting": 0}, "McCarthy"),
            (2023, 19): ({"Yea": 155, "Nay": 279, "Present": 0, "Not Voting": 0}, "Failed"),
            (2023, 20): ({"McCarthy": 216, "Jeffries": 212, "Present": 6, "Not Voting": 0}, "McCarthy"),
        }
        for year, rolls in ((2025, [1, 2, 3]), (2023, [18, 19, 20])):
            for position in range(1, 4):
                self.house(year, rolls[:position])
                self.assertEqual(collector.reconcile_house(year)[0], "connected")
        self.senate(119, 2, [315, 316])
        self.assertEqual(collector.reconcile_senate(119, 2)[0], "connected")
        for (year, number), (choices, result) in expected.items():
            key = f"house-{year}-{number}"
            rows = collector.archive.db.execute(
                "SELECT payload FROM vote_snapshots WHERE vote_key=?", (key,)).fetchall()
            self.assertEqual(len(rows), 1)
            vote = json.loads(rows[0][0])
            self.assertEqual((vote["choice_totals"], vote["result"]), (choices, result))
            self.assertEqual(vote["final_source"], f"https://clerk.house.gov/evs/{year}/roll{number:03d}.xml")
            self.assertTrue(vote["members"])
        self.assertEqual(collector.store.vote("senate-116-2-291")["final_at"], "2021-01-01T13:01-05:00")
        self.assertEqual(collector.store.vote("senate-119-1-1")["final_at"], "2025-01-09T14:54-05:00")
        self.assertNotEqual(collector.store.vote("senate-119-2-315")["final_at"],
                            collector.store.vote("senate-119-2-316")["final_at"])
        self.assertEqual((collector.store.meta("house_official_cursor"), collector.store.meta("senate_official_cursor")), (383, 340))
        counts = collector.archive.counts()
        self.assertEqual((counts["vote_snapshots"], counts["vote_events"]), (10, 10))
        for _ in range(2):
            for year in (2023, 2025):
                self.assertEqual(collector.reconcile_house(year)[0], "connected")
            for congress, session in ((116, 2), (119, 1), (119, 2)):
                self.assertEqual(collector.reconcile_senate(congress, session)[0], "connected")
            self.assertEqual(collector.archive.counts(), counts)

        with tempfile.TemporaryDirectory() as output:
            data = Path(output)
            changed, exported, pairs = archive_exporter.export(
                collector.ARCHIVE_FILE, data,
            )
            self.assertEqual(exported, 10)
            self.assertEqual(len(pairs), 10)
            self.assertEqual(validate_archive(data), 10)
            archive_exporter.acknowledge(collector.ARCHIVE_FILE, pairs)
            for key in ("senate-119-2-315", "senate-119-2-316"):
                self.assertTrue(list(data.glob(f"*/{key}.json")))

            for key, choice_totals, vote_type in (
                ("house-2025-1", {"Yea": 0, "Nay": 0, "Present": 433, "Not Voting": 2}, "QUORUM"),
                ("house-2025-2", {"Johnson (LA)": 218, "Jeffries": 215, "Emmer": 1,
                                  "Present": 0, "Not Voting": 0}, "YEA-AND-NAY"),
            ):
                vote = collector.store.vote(key)
                response = publisher.build_snapshot({
                    "votes": [vote],
                    "events": [event for event in collector.store.snapshot()["events"]
                               if event.get("vote_key") == key],
                    "sources": {},
                }, today=dt.date.fromisoformat(vote["final_at"][:10]))
                public_vote = response["votes"][0]
                self.assertEqual(public_vote["choice_totals"], choice_totals)
                self.assertEqual(public_vote["vote_type"], vote_type)
                self.assertEqual(public_vote["key"], key)

            correction_url = "https://clerk.house.gov/evs/2025/roll003.xml"
            corrected_root = ET.fromstring(self.responses[correction_url])
            totals = corrected_root.find("./vote-metadata/vote-totals/totals-by-vote")
            yea = totals.find("yea-total")
            nay = totals.find("nay-total")
            member_vote = next(
                node.find("vote") for node in corrected_root.findall("./vote-data/recorded-vote")
                if node.findtext("vote") == "Nay"
            )
            member_vote.text = "Yea"
            yea.text = str(int(yea.text) + 1)
            nay.text = str(int(nay.text) - 1)
            corrected_detail = ET.tostring(corrected_root, encoding="utf-8")

            def revalidation_detail(url):
                if url == correction_url:
                    return corrected_detail
                raise URLError("Unavailable in isolated correction replay")

            self.assertEqual(archive_exporter.revalidate_known(
                collector.ARCHIVE_FILE, revalidation_detail, limit=20,
            ), 1)
            _, corrected_count, correction_pairs = archive_exporter.export(
                collector.ARCHIVE_FILE, data,
            )
            self.assertEqual(corrected_count, 1)
            self.assertEqual(len(correction_pairs), 1)
            self.assertEqual(validate_archive(data), 10)
            record = json.loads((data / "2025-01-03" / "house-2025-3.json").read_text())
            self.assertEqual((record["vote"]["yeas"], record["vote"]["nays"]), (217, 209))
            self.assertEqual(len(record["revisions"]), 1)
            self.assertEqual(
                (record["revisions"][0]["vote"]["yeas"], record["revisions"][0]["vote"]["nays"]),
                (216, 210),
            )
            self.assertEqual(record["revisions"][0]["events"][0]["kind"], "official")
            archive_exporter.acknowledge(collector.ARCHIVE_FILE, correction_pairs)
            self.assertEqual(archive_exporter.export(
                collector.ARCHIVE_FILE, data,
            )[2], set())

    def test_house_probe_before_index_and_later_listed_once(self):
        self.house(2025, [])
        url = "https://clerk.house.gov/evs/2025/roll001.xml"
        self.responses[url] = (FIXTURES / "clerk-2025-roll001.xml").read_bytes()
        self.assertEqual(collector.reconcile_house(2025)[0], "connected")
        self.assertEqual(self.requests.count(url), 1)
        self.assertEqual(collector.store.meta("house_official_scopes")["2025"]["high_water"], 1)
        self.assertEqual(self.snapshots(), 1)
        collector.archive.db.close()
        collector.archive = collector.Archive()
        collector.store = collector.Store()
        self.house(2025, [1])
        self.assertEqual(collector.reconcile_house(2025)[0], "connected")
        self.assertEqual(collector.reconcile_house(2025)[0], "connected")
        self.assertEqual(self.requests.count(url), 1)
        self.assertEqual((self.snapshots(), collector.archive.counts()["vote_events"]), (1, 1))
        self.assertNotIn("probe_error", collector.store.meta("house_official_scopes")["2025"])

    def test_house_probe_failures_and_listed_404_are_distinct(self):
        self.house(2025, [])
        url = "https://clerk.house.gov/evs/2025/roll001.xml"
        self.assertEqual(collector.reconcile_house(2025)[0], "connected")
        for response in (URLError("synthetic outage"), b"<broken", (FIXTURES / "clerk-2025-roll003.xml").read_bytes(),
                         HTTPError(url, 503, "synthetic outage", {}, None)):
            self.responses[url] = response
            status, detail = collector.reconcile_house(2025)
            self.assertEqual(status, "retrying")
            self.assertIn("next-roll probe", detail)
            self.assertEqual(self.snapshots(), 0)
        self.responses[url] = HTTPError(url, 404, "synthetic missing", {}, None)
        self.assertEqual(collector.reconcile_house(2025)[0], "connected")
        self.house(2025, [1])
        self.responses[url] = HTTPError(url, 404, "synthetic missing", {}, None)
        status, detail = collector.reconcile_house(2025)
        self.assertEqual(status, "retrying")
        self.assertIn("roll 1", detail)
        self.assertIn("1", collector.store.meta("house_official_scopes")["2025"]["errors"])

    def test_house_candidate_rejects_mismatched_source_identity(self):
        self.house(2025, [2])
        url = "https://clerk.house.gov/evs/2025/roll002.xml"
        original = self.responses[url]
        for field, value in (("congress", "118"), ("session", "2nd"), ("rollcall-num", "1")):
            root = ET.fromstring(original)
            root.find(f"./vote-metadata/{field}").text = value
            self.responses[url] = ET.tostring(root)
            self.assertEqual(collector.reconcile_house(2025)[0], "retrying")
            self.assertEqual(self.snapshots(), 0)
        self.responses[url] = original
        self.assertEqual(collector.reconcile_house(2025)[0], "connected")
        self.assertEqual(collector.store.vote("house-2025-2")["choice_totals"]["Johnson (LA)"], 218)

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

    def test_house_openings_with_synthetic_unparseable_details(self):
        self.house(2025, [1, 2, 3])
        self.house(2023, [18, 19, 20])
        for year, number in ((2025, 2), (2023, 18), (2023, 20)):
            self.responses[f"https://clerk.house.gov/evs/{year}/roll{number:03d}.xml"] = b"<rollcall-vote/>"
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

    def test_house_invalid_counts_are_not_guessed(self):
        self.house(2025, [3])
        url = "https://clerk.house.gov/evs/2025/roll003.xml"
        root = ET.fromstring(self.responses[url])
        totals = root.find("./vote-metadata/vote-totals/totals-by-vote")
        totals.remove(totals.find("yea-total"))
        self.responses[url] = ET.tostring(root)
        status, message = collector.reconcile_house(2025)
        self.assertEqual(status, "retrying")
        self.assertIn("roll 3", message)
        self.assertIsNone(collector.store.vote("house-2025-3"))

    def test_house_index_pages_are_discovered_incrementally(self):
        self.house(2025, [1, 3])
        index = "https://clerk.house.gov/evslegacy/2025/index.asp"
        self.responses[index] = b'<a href="ROLL_1.asp">older</a><a href="ROLL_2.asp">newer</a>'
        self.responses["https://clerk.house.gov/evslegacy/2025/ROLL_2.asp"] = synthetic_house_index(2025, [3])
        self.responses["https://clerk.house.gov/evslegacy/2025/ROLL_1.asp"] = synthetic_house_index(2025, [1])
        collector.reconcile_house(2025)
        self.assertIsNotNone(collector.store.vote("house-2025-3"))
        self.assertIsNone(collector.store.vote("house-2025-1"))
        collector.reconcile_house(2025)
        self.assertIsNotNone(collector.store.vote("house-2025-1"))
        self.assertEqual(collector.store.meta("house_official_scopes")["2025"]["seen"], [1, 3])

    def test_old_backfill_keeps_recent_snapshot_and_events(self):
        collector.store.value["votes"] = [
            {"key": f"recent-{n}", "final_at": "2030-01-01T12:00:00-05:00"}
            for n in range(30)
        ]
        collector.store.value["events"] = [
            {"id": n, "time": "2030-01-01T12:00:00-05:00"} for n in range(700)
        ]
        self.house(2025, [3])
        self.assertEqual(collector.reconcile_house(2025)[0], "connected")
        self.assertEqual(collector.store.value["votes"][-1]["key"], "recent-29")
        self.assertEqual(collector.store.value["events"][-1]["id"], 699)
        self.assertEqual(self.snapshots(), 1)
        self.assertEqual(collector.archive.counts()["vote_events"], 1)

    def test_persisted_official_alias_is_not_reimported_after_restart(self):
        self.senate(119, 2, [316])
        url = next(url for url in self.responses if url.endswith("_00316.xml"))
        collector.store.upsert_vote("senate-live-old", chamber="Senate", status="final",
                                    final_source=url, members={"S1": {"choice": "Yea"}})
        count = self.snapshots()
        collector.archive.db.close()
        collector.archive = collector.Archive()
        collector.store = collector.Store()
        self.assertEqual(collector.reconcile_senate(119, 2)[0], "connected")
        self.assertEqual(self.snapshots(), count)
        self.assertIsNotNone(collector.store.vote("senate-live-old"))
        self.assertIsNone(collector.store.vote("senate-119-2-316"))
        self.assertEqual(collector.store.meta("senate_official_cursor"), 340)

    def test_bounded_rotation_does_not_starve_older_failures(self):
        attempts = []

        def ingest(number):
            attempts.append(number)
            if number in (10, 40):
                raise ValueError("synthetic unavailable detail")
            collector.archive.official.add(("senate", 119, 2, number))

        for _ in range(4):
            before = len(attempts)
            status, _ = collector.reconcile_official("senate", (119, 2), [10, 20, 30, 40], ingest)
            self.assertLessEqual(len(attempts) - before, 2)
            self.assertEqual(status, "retrying")
        self.assertIn(20, attempts)
        self.assertIn(30, attempts)
        state = collector.store.meta("senate_official_scopes")["119-2"]
        self.assertEqual(state["high_water"], 30)
        self.assertEqual(set(state["errors"]), {"10", "40"})

    def test_previous_scope_network_error_remains_visible(self):
        self.senate(119, 1, [])
        self.senate(119, 2, [])
        old_url = "https://www.senate.gov/legislative/LIS/roll_call_lists/vote_menu_119_1.xml"
        self.responses[old_url] = URLError("synthetic offline")
        self.assertEqual(collector.poll_official("senate", 2026, True)[0], "retrying")
        self.assertEqual(collector.poll_official("senate", 2026, False)[0], "retrying")
        self.responses[old_url] = synthetic_senate_menu(119, 1, [])
        self.assertEqual(collector.poll_official("senate", 2026, True)[0], "connected")

    def test_matching_final_live_vote_keeps_its_key(self):
        self.senate(119, 2, [315])
        collector.store.upsert_vote("senate-live-example", chamber="Senate", measure="H.R. 11270",
                                    status="final", yeas=92, nays=7,
                                    final_at="2026-12-17T11:03:00-05:00")
        self.assertEqual(collector.reconcile_senate(119, 2)[0], "connected")
        vote = collector.store.vote("senate-live-example")
        self.assertEqual(vote["roll_number"], 315)
        self.assertTrue(vote["final_source"].endswith("_00315.xml"))
        self.assertIsNone(collector.store.vote("senate-119-2-315"))
        count = self.snapshots()
        collector.reconcile_senate(119, 2)
        self.assertEqual(self.snapshots(), count)

    def test_current_menu_fallback_retries_and_upgrades(self):
        today = dt.datetime.now(ZoneInfo("America/New_York"))
        congress, session = collector.congress_session(today.year)
        menu_url = f"https://www.senate.gov/legislative/LIS/roll_call_lists/vote_menu_{congress}_{session}.xml"
        detail_url = f"https://www.senate.gov/legislative/LIS/roll_call_votes/vote{congress}{session}/vote_{congress}_{session}_00001.xml"
        self.responses[menu_url] = (
            f"<vote_summary><congress>{congress}</congress><session>{session}</session><votes>"
            f"<vote><vote_number>1</vote_number><vote_date>{today:%d-%b}</vote_date>"
            "<vote_tally><yeas>84</yeas><nays>9</nays></vote_tally></vote></votes></vote_summary>"
        ).encode()
        self.responses[detail_url] = b"Roll Call Vote Unavailable"
        self.assertEqual(collector.reconcile_senate(congress, session)[0], "retrying")
        key = f"senate-{congress}-{session}-1"
        self.assertEqual(collector.store.vote(key)["final_source"], menu_url)
        count = self.snapshots()
        self.assertEqual(collector.reconcile_senate(congress, session)[0], "retrying")
        self.assertEqual(self.snapshots(), count)
        root = ET.fromstring((FIXTURES / "senate-119-1-roll001.xml").read_bytes())
        root.find("congress").text, root.find("session").text = str(congress), str(session)
        self.responses[detail_url] = b'<?xml version="1.0"?>' + ET.tostring(root)
        self.assertEqual(collector.reconcile_senate(congress, session)[0], "connected")
        self.assertEqual(collector.store.vote(key)["final_source"], detail_url)
        self.assertTrue(collector.store.vote(key)["members"])


if __name__ == "__main__":
    unittest.main()
