"""Exercise the local JSON feed and MCP tools without polling Congress."""

import datetime as dt
from http.server import ThreadingHTTPServer
import json
import os
from pathlib import Path
import tempfile
import threading
import unittest
import urllib.request
import xml.etree.ElementTree as ET
from unittest.mock import patch

from congress_votes_local import app, mcp

_collector_test_data = tempfile.TemporaryDirectory(
    dir=Path(__file__).parent, prefix=".collector-test-data-"
)
_old_data_env = os.environ.get("CONGRESS_VOTES_DATA_DIR")
os.environ["CONGRESS_VOTES_DATA_DIR"] = _collector_test_data.name
from congress_votes_local import collector  # noqa: E402
if _old_data_env is None:
    os.environ.pop("CONGRESS_VOTES_DATA_DIR", None)
else:
    os.environ["CONGRESS_VOTES_DATA_DIR"] = _old_data_env


def tearDownModule():
    collector.archive.db.close()
    _collector_test_data.cleanup()


class LocalEditionTest(unittest.TestCase):
    def test_local_http_and_mcp_share_one_vote_snapshot(self):
        with tempfile.TemporaryDirectory(dir=_collector_test_data.name) as directory:
            old_state, old_archive = app.LIVE_STATE_FILE, mcp.DATA
            app.LIVE_STATE_FILE = Path(directory) / "live_state.json"
            mcp.DATA = Path(directory)
            stamp = dt.datetime.now(dt.timezone.utc).isoformat()
            app.LIVE_STATE_FILE.write_text(json.dumps({
                "mode": "live", "updated": stamp,
                "votes": [{"key": "house-2026-379", "chamber": "House", "measure": "H.R. 185",
                           "description": "Epstein Files Transparency Act II", "status": "live", "yeas": 67, "nays": 12,
                           "vote_type": "YEA-AND-NAY",
                           "choice_totals": {"Yea": 67, "Nay": 12, "Present": 0, "Not Voting": 0},
                           "source": "https://clerk.house.gov/example"}],
                "events": [{"id": 1, "vote_key": "house-2026-379", "chamber": "House", "kind": "tally",
                            "text": "67 yea, 12 nay", "time": stamp}],
                "sources": {"House Clerk": {"status": "connected", "checked": stamp}},
            }))
            server = ThreadingHTTPServer(("127.0.0.1", 0), app.Handler)
            thread = threading.Thread(target=server.serve_forever, daemon=True)
            thread.start()
            base = f"http://127.0.0.1:{server.server_port}"
            try:
                with urllib.request.urlopen(base + "/v1/latest.json") as response:
                    latest = json.load(response)
                    self.assertEqual(response.headers["Access-Control-Allow-Origin"], "*")
                self.assertEqual(latest["votes"][0]["yeas"], 67)
                self.assertEqual(latest["votes"][0]["vote_type"], "YEA-AND-NAY")
                self.assertEqual(latest["votes"][0]["choice_totals"]["Yea"], 67)
                self.assertEqual(latest["freshness"]["status"], "current")

                def rpc(method, params=None):
                    request = urllib.request.Request(base + "/mcp", data=json.dumps({"jsonrpc": "2.0", "id": 1,
                         "method": method, "params": params or {}}).encode(),
                         headers={"Content-Type": "application/json"})
                    with urllib.request.urlopen(request) as response:
                        return json.load(response)["result"]

                metadata = rpc("tools/list")
                watch = next(tool for tool in metadata["tools"] if tool["name"] == "watch_vote")
                self.assertEqual(watch["_meta"]["ui"]["resourceUri"], mcp.URI)
                resource = rpc("resources/read", {"uri": mcp.URI})["contents"][0]
                self.assertEqual(resource["mimeType"], "text/html;profile=mcp-app")
                self.assertEqual(resource["text"].count("<script>"), 1)
                first = rpc("tools/call", {"name": "watch_vote", "arguments": {"chamber": "House"}})
                polled = rpc("tools/call", {"name": "poll_vote", "arguments": {"chamber": "House"}})
                self.assertEqual(first["structuredContent"]["votes"][0]["yeas"], 67)
                self.assertEqual(polled["structuredContent"]["events"][0]["text"], "67 yea, 12 nay")
                self.assertEqual(rpc("initialize")["capabilities"]["extensions"]["io.modelcontextprotocol/ui"]["mimeTypes"],
                                 ["text/html;profile=mcp-app"])
            finally:
                server.shutdown()
                server.server_close()
                thread.join()
                app.LIVE_STATE_FILE, mcp.DATA = old_state, old_archive


class HouseCollectorTests(unittest.TestCase):
    FIXTURES = Path(__file__).parent / "fixtures"

    def parse_fixture(self, filename, year, number, existing=None, root=None):
        root = root if root is not None else ET.parse(self.FIXTURES / filename).getroot()
        state = {"mode": "replay", "votes": [existing] if existing else [],
                 "events": [], "sequence": 0}
        store = collector.Store.__new__(collector.Store)
        store.value = state
        store.lock = threading.RLock()
        with patch.object(collector, "store", store), patch.object(collector.Store, "save", lambda self: None):
            source = f"https://clerk.house.gov/evs/{year}/roll{number:03d}.xml"
            accepted = collector.parse_house(root, year, number, source)
        return accepted, store.value

    @staticmethod
    def synthetic_root(row):
        root = ET.Element("rollcall-vote")
        metadata = ET.SubElement(root, "vote-metadata")
        for field, value in (("rollcall-num", str(row["roll_number"])),
                             ("vote-question", row["question"]),
                             ("vote-type", row["vote_type"]),
                             ("vote-result", row["result"])):
            ET.SubElement(metadata, field).text = value
        totals_parent = ET.SubElement(metadata, "vote-totals")
        vote_labels = {"Yea": "yea-total", "Nay": "nay-total",
                       "Present": "present-total", "Not Voting": "not-voting-total"}
        if all(label in vote_labels for label in row["choice_totals"]):
            totals = ET.SubElement(totals_parent, "totals-by-vote")
            for label, count in row["choice_totals"].items():
                ET.SubElement(totals, vote_labels[label]).text = str(count)
        else:
            for label, count in row["choice_totals"].items():
                candidate_totals = ET.SubElement(totals_parent, "totals-by-candidate")
                ET.SubElement(candidate_totals, "candidate").text = label
                ET.SubElement(candidate_totals, "candidate-total").text = str(count)
        ET.SubElement(root, "vote-data")
        return root

    def test_quorum_keeps_official_choice_totals_but_omits_legacy_binary_tally(self):
        existing = {"key": "house-2025-1", "yeas": 123, "nays": 45, "present": 9, "absent": 8}
        accepted, state = self.parse_fixture("clerk-2025-roll001.xml", 2025, 1, existing)
        self.assertTrue(accepted)
        vote = state["votes"][0]
        self.assertEqual(vote["vote_type"], "QUORUM")
        self.assertEqual(vote["choice_totals"], {"Yea": 0, "Nay": 0, "Present": 433, "Not Voting": 2})
        self.assertEqual(vote["result"], "Passed")
        self.assertNotIn("yeas", vote)
        self.assertNotIn("nays", vote)
        self.assertEqual((vote["present"], vote["absent"]), (433, 2))
        self.assertNotIn("yeas", state["events"][0])
        self.assertNotIn("nays", state["events"][0])

    def test_candidate_ballot_uses_official_candidate_totals_and_member_choices(self):
        accepted, state = self.parse_fixture("clerk-2025-roll002.xml", 2025, 2)
        self.assertTrue(accepted)
        vote = state["votes"][0]
        self.assertEqual(vote["choice_totals"], {
            "Johnson (LA)": 218, "Jeffries": 215, "Emmer": 1, "Present": 0, "Not Voting": 0,
        })
        self.assertEqual(vote["members"]["A000055"]["choice"], "Johnson (LA)")
        self.assertEqual(vote["result"], "Johnson (LA)")
        self.assertNotIn("yeas", vote)
        self.assertNotIn("nays", vote)

    def test_ordinary_roll_preserves_official_fields_and_party_breakdown(self):
        accepted, state = self.parse_fixture("clerk-2026-roll009.xml", 2026, 9)
        self.assertTrue(accepted)
        vote = state["votes"][0]
        self.assertEqual(vote["vote_type"], "2/3 YEA-AND-NAY")
        self.assertEqual(vote["choice_totals"], {"Yea": 248, "Nay": 177, "Present": 1, "Not Voting": 5})
        self.assertEqual((vote["yeas"], vote["nays"]), (248, 177))
        self.assertEqual(vote["parties"]["R"].keys(), {"Aye", "Nay", "Present", "Not Voting"})

    def test_synthetic_blank_result_overlay_stays_blank(self):
        scenario = json.loads((self.FIXTURES / "special-house-rolls-synthetic.json").read_text())["blank_result_scenario"]
        root = ET.parse(self.FIXTURES / scenario["source_fixture"]).getroot()
        self.assertEqual(root.findtext("vote-metadata/vote-result"), "Johnson (LA)")
        root.find("vote-metadata/vote-result").text = scenario["result"]
        state = {"mode": "replay", "votes": [], "events": [], "sequence": 0}
        store = collector.Store.__new__(collector.Store)
        store.value, store.lock = state, threading.RLock()
        with patch.object(collector, "store", store), patch.object(collector.Store, "save", lambda self: None):
            self.assertTrue(collector.parse_house(root, 2025, 2, scenario["source"]))
        self.assertEqual(store.value["votes"][0]["result"], "")

    def test_malformed_and_missing_totals_do_not_leak_or_invent_yeas_nays(self):
        root = ET.parse(self.FIXTURES / "clerk-2026-roll009.xml").getroot()
        root.find("vote-metadata/vote-totals/totals-by-vote/yea-total").text = "bad"
        state = {"mode": "replay", "votes": [], "events": [], "sequence": 0}
        store = collector.Store.__new__(collector.Store)
        store.value, store.lock = state, threading.RLock()
        with patch.object(collector, "store", store), patch.object(collector.Store, "save", lambda self: None):
            self.assertFalse(collector.parse_house(root, 2026, 9, "https://clerk.house.gov/fixture.xml"))
        self.assertEqual(store.value["votes"], [])

        root = ET.parse(self.FIXTURES / "clerk-2026-roll009.xml").getroot()
        totals = root.find("vote-metadata/vote-totals/totals-by-vote")
        totals.remove(totals.find("yea-total"))
        totals.remove(totals.find("nay-total"))
        existing = {"key": "house-2026-9", "yeas": 248, "nays": 177}
        accepted, state = self.parse_fixture("clerk-2026-roll009.xml", 2026, 9, existing, root=root)
        self.assertTrue(accepted)
        self.assertNotIn("yeas", state["votes"][0])
        self.assertNotIn("nays", state["votes"][0])

    def test_sequential_replay_retains_each_special_house_roll(self):
        synthetic = json.loads((self.FIXTURES / "special-house-rolls-synthetic.json").read_text())
        entries = [
            (ET.parse(self.FIXTURES / "clerk-2025-roll001.xml").getroot(), 2025, 1,
             "https://clerk.house.gov/evs/2025/roll001.xml",
             {"Yea": 0, "Nay": 0, "Present": 433, "Not Voting": 2}, "Passed"),
            (ET.parse(self.FIXTURES / "clerk-2025-roll002.xml").getroot(), 2025, 2,
             "https://clerk.house.gov/evs/2025/roll002.xml",
             {"Johnson (LA)": 218, "Jeffries": 215, "Emmer": 1, "Present": 0, "Not Voting": 0},
             "Johnson (LA)"),
        ]
        entries.extend((self.synthetic_root(row), row["year"], row["roll_number"], row["source"],
                        row["choice_totals"], row["result"]) for row in synthetic["rolls"])
        state = {"mode": "replay", "votes": [], "events": [], "sequence": 0}
        store = collector.Store.__new__(collector.Store)
        store.value, store.lock = state, threading.RLock()
        with patch.object(collector, "store", store), patch.object(collector.Store, "save", lambda self: None):
            for root, year, number, source, expected_choices, expected_result in entries:
                self.assertTrue(collector.parse_house(root, year, number, source))
                vote = next(v for v in store.value["votes"] if v["key"] == f"house-{year}-{number}")
                self.assertEqual(vote["source"], source)
                self.assertEqual(vote["final_source"], source)
                self.assertEqual(vote["choice_totals"], expected_choices)
                self.assertEqual(vote["result"], expected_result)

        expected_keys = {f"house-{year}-{number}" for _, year, number, *_ in entries}
        self.assertEqual({vote["key"] for vote in store.value["votes"]}, expected_keys)
        self.assertEqual(len(store.value["votes"]), len(entries))
        self.assertEqual(store.value["votes"][0]["key"], "house-2023-20")


if __name__ == "__main__":
    unittest.main()
