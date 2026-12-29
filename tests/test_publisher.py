import copy
import sys
import time
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))
from publisher import build_snapshot, semantic_digest, should_publish  # noqa: E402
from congress_votes_local.session_gate import SessionGate, house_open, senate_open
import datetime as dt


class PublisherTests(unittest.TestCase):
    def setUp(self):
        self.state = {
            "votes": [{"key": "senate-119-2-316", "chamber": "Senate", "measure": "H.R. 185", "status": "live",
                       "source": "https://senate.gov/vote", "private_note": "secret",
                       "vote_type": "YEA-AND-NAY", "choice_totals": {"Yea": 2, "Nay": 1},
                       "members": {"S1": {"choice": "Yea", "name": "Member"}}}],
            "events": [{"id": "e1", "vote_key": "senate-119-2-316", "kind": "tally", "occurred_at": "2026-12-17T21:00:00Z", "source": "http://localhost/caption", "text": "Ayes 67"}],
            "decisions": [],
            "sources": {"Senate webcast": {"status": "connected", "detail": "segment 1", "checked": "2026-12-17T21:00:01Z"}},
        }

    def test_public_snapshot_drops_private_fields_and_urls(self):
        snapshot = build_snapshot(self.state)
        self.assertNotIn("private_note", snapshot["votes"][0])
        self.assertIsNone(snapshot["events"][0]["source"])
        self.assertEqual(snapshot["active_votes"], ["senate-119-2-316"])
        self.assertEqual(snapshot["observed_at"], "2026-12-17T21:00:00Z")
        self.assertEqual(snapshot["votes"][0]["vote_type"], "YEA-AND-NAY")
        self.assertEqual(snapshot["votes"][0]["choice_totals"], {"Yea": 2, "Nay": 1})
        self.assertEqual(snapshot["votes"][0]["members"]["S1"]["choice"], "Yea")

    def test_publication_keeps_final_corrections_after_adjournment(self):
        live = build_snapshot(self.state)
        digest = semantic_digest(live)
        self.assertTrue(should_publish(live, digest, None, 0, False))
        self.assertTrue(should_publish(live, digest, None, 0, True))
        idle = copy.deepcopy(live)
        idle["active_votes"] = []
        idle["status"] = "idle"
        idle_digest = semantic_digest(idle)
        self.assertFalse(should_publish(idle, idle_digest, idle_digest, time.monotonic(), True))
        self.assertFalse(should_publish(idle, idle_digest, idle_digest, time.monotonic(), False))
        self.assertTrue(should_publish(idle, idle_digest, digest, 0, False))
        self.assertTrue(should_publish(live, digest, digest, time.monotonic() - 11, True))
        self.assertFalse(should_publish(live, digest, digest, time.monotonic() - 11, False))
        self.assertFalse(should_publish(idle, idle_digest, idle_digest, time.monotonic() - 59, True))
        self.assertTrue(should_publish(idle, idle_digest, idle_digest, time.monotonic() - 61, True))
        self.assertTrue(should_publish({**idle, "monitoring_status": "paused"}, "paused", idle_digest, 0, False))

    def test_check_timestamp_does_not_create_new_event(self):
        one = build_snapshot(self.state)
        later = copy.deepcopy(self.state)
        later["sources"]["Senate webcast"]["checked"] = "2026-12-17T21:00:02Z"
        two = build_snapshot(later)
        self.assertEqual(semantic_digest(one), semantic_digest(two))
        later["sources"]["Senate webcast"]["detail"] = "segment 2"
        self.assertEqual(semantic_digest(one), semantic_digest(build_snapshot(later)))
        later["sources"]["Senate webcast"]["status"] = "error"
        self.assertNotEqual(semantic_digest(one), semantic_digest(build_snapshot(later)))

    def test_old_live_vote_and_history_do_not_bloat_publication(self):
        state = copy.deepcopy(self.state)
        state["votes"][0]["started_at"] = "2026-12-17T21:00:00Z"
        state["votes"].extend([
            {"key": "house-2026-1", "chamber": "House", "measure": "H.R. 1", "status": "final", "final_at": "2026-12-18T20:00:00Z"},
            {"key": "house-2026-2", "chamber": "House", "measure": "H.R. 2", "status": "final", "final_at": "2026-12-18T21:00:00Z"},
        ])
        state["events"].append({"id": "e2", "vote_key": "house-2026-1", "kind": "official", "time": "2026-12-18T20:00:00Z"})
        snapshot = build_snapshot(state, dt.date(2026, 12, 24))
        self.assertEqual([v["key"] for v in snapshot["votes"]], ["house-2026-2"])
        self.assertEqual(snapshot["active_votes"], [])
        self.assertEqual(snapshot["events"], [])

    def test_caption_ids_are_normalized_in_vote_and_events(self):
        state = copy.deepcopy(self.state)
        state["votes"][0]["key"] = "senate-live-stv121926-09:18:36"
        state["events"][0]["vote_key"] = state["votes"][0]["key"]
        snapshot = build_snapshot(state)
        self.assertEqual(snapshot["votes"][0]["key"], "senate-live-stv121926-091836")
        self.assertEqual(snapshot["events"][0]["vote_key"], snapshot["votes"][0]["key"])

    def test_session_gate_recognizes_current_floor_sources(self):
        current = dt.datetime(2026, 12, 24, 21, tzinfo=dt.timezone.utc)
        house = "The Speaker announced that the House do now adjourn pursuant to clause 13 of Rule I. The next meeting is scheduled for 10:30 a.m. on December 28, 2026."
        self.assertFalse(house_open(house, current))
        schedule = '{"floorProceedings":[{"conveneYear":"2026","conveneMonth":"12","conveneDay":"28","conveneHour":"13","conveneMinutes":"00"}]}'
        self.assertFalse(senate_open(schedule, "", current))

    def test_session_gate_checks_on_first_call(self):
        calls = []
        def fetch(url):
            calls.append(url)
            return b'{"floorProceedings":[{"conveneYear":"2026","conveneMonth":"12","conveneDay":"28","conveneHour":"13","conveneMinutes":"00"}]}' if "json" in url else b""
        gate = SessionGate(fetch)
        gate.is_open("Senate")
        self.assertEqual(len(calls), 2)


if __name__ == "__main__":
    unittest.main()
