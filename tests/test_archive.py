"""Isolated tests for official archive eligibility, index merging, and retry."""
from __future__ import annotations

import json
import hashlib
import os
from pathlib import Path
import sqlite3
import subprocess
import sys
import tempfile
import textwrap
import unittest
from unittest import mock

from scripts import archive


FIXTURE = json.loads((Path(__file__).parent / "fixtures" / "2026-12-17-rolls.json").read_text())
HOUSE_FIXTURE = next(vote for vote in FIXTURE["votes"] if vote["chamber"] == "House" and vote["roll_number"] == 380)
SENATE_FIXTURE = next(vote for vote in FIXTURE["votes"] if vote["chamber"] == "Senate")
IDENTITY = HOUSE_FIXTURE["key"]
SOURCE_URL = HOUSE_FIXTURE["final_source"]
TEMP_KEY = "senate-live-stv-test-caption-id"


def house_xml(yeas=405, nays=7):
    return f"""<roll-call-vote>
      <vote-metadata><congress-num>119</congress-num><rollcall-num>380</rollcall-num>
        <vote-totals><totals-by-vote>
        <yea-total>{yeas}</yea-total><nay-total>{nays}</nay-total>
        <present-total>1</present-total><not-voting-total>19</not-voting-total>
        </totals-by-vote></vote-totals>
      </vote-metadata>
      <vote-data></vote-data>
    </roll-call-vote>""".encode()


class ArchiveExporterTest(unittest.TestCase):
    def setUp(self):
        self.temporary = tempfile.TemporaryDirectory()
        self.root = Path(self.temporary.name)
        self.database = self.root / "archive.sqlite"
        self.data = self.root / "data"
        with self.connect() as db:
            db.executescript("""
                CREATE TABLE vote_snapshots (
                    id INTEGER PRIMARY KEY AUTOINCREMENT, recorded_at TEXT,
                    vote_key TEXT, payload TEXT
                );
                CREATE TABLE vote_events (
                    id INTEGER PRIMARY KEY AUTOINCREMENT, recorded_at TEXT,
                    chamber TEXT, vote_key TEXT, payload TEXT
                );
                CREATE TABLE official_publication_queue (
                    pair_id TEXT PRIMARY KEY, official_identity TEXT,
                    vote_key TEXT, created_at TEXT, published_at TEXT,
                    previous_pair_id TEXT, evidence_json TEXT NOT NULL DEFAULT '{}'
                );
            """)

    def tearDown(self):
        self.temporary.cleanup()

    def connect(self):
        import sqlite3
        return sqlite3.connect(self.database)

    def add_result(self, pair="pair-1", yeas=405, nays=7, event=True, pending=True):
        vote = {
            "key": TEMP_KEY, "chamber": "House", "roll_number": 380,
            "measure": "H.R. 8730", "description": "Synthetic official test roll",
            "question": "On passage", "status": "final", "yeas": yeas, "nays": nays,
            "present": 1, "absent": 19, "result": "Passed",
            "final_at": "2026-12-17T10:55:00-05:00", "final_source": SOURCE_URL,
            "members": {}, "official_identity": IDENTITY, "official_pair_id": pair,
            "vote_type": "Yea/Nay", "choice_totals": {"Present": 1},
        }
        detail = house_xml(yeas, nays).decode()
        evidence = {
            "url": SOURCE_URL, "observed_at": "2026-12-17T15:55:00+00:00",
            "sha256": hashlib.sha256(detail.encode()).hexdigest(), "detail": detail,
        }
        vote["official_evidence"] = evidence
        official_event = {
            "id": pair, "kind": "correction" if pair != "pair-1" else "official",
            "chamber": "House", "vote_key": TEMP_KEY,
            "time": "2026-12-17T15:55:00+00:00", "occurred_at": "2026-12-17T10:55:00-05:00",
            "source": SOURCE_URL, "label": "Official", "yeas": yeas, "nays": nays,
            "official_identity": IDENTITY, "official_pair_id": pair,
            "official_evidence_sha256": evidence["sha256"],
        }
        with self.connect() as db:
            if pending:
                db.execute(
                    "INSERT INTO official_publication_queue"
                    "(pair_id,official_identity,vote_key,created_at,published_at,previous_pair_id,evidence_json) "
                    "VALUES (?,?,?,?,NULL,?,?)",
                    (pair, IDENTITY, TEMP_KEY, official_event["time"], None, json.dumps(evidence)),
                )
            db.execute(
                "INSERT INTO vote_snapshots(recorded_at,vote_key,payload) VALUES (?,?,?)",
                (official_event["time"], TEMP_KEY, json.dumps(vote)),
            )
            if event:
                db.execute(
                    "INSERT INTO vote_events(recorded_at,chamber,vote_key,payload) VALUES (?,?,?,?)",
                    (official_event["time"], "House", TEMP_KEY, json.dumps(official_event)),
                )
        return vote, official_event

    def export(self, xml=None):
        xml = xml or house_xml()
        return archive.export(
            source=self.database, data_dir=self.data,
            detail_fetcher=lambda url: xml,
        )

    def test_caption_only_final_is_not_exported(self):
        caption_vote = {
            "key": TEMP_KEY, "chamber": "Senate", "status": "final",
            "measure": "H.R. 8730", "yeas": 405, "nays": 7,
            "final_at": "2026-12-17T10:55:00-05:00",
            "final_source": "https://www.senate.gov/live-captions",
        }
        caption_event = {
            "id": 1, "kind": "final", "vote_key": TEMP_KEY, "chamber": "Senate",
            "source": "https://www.senate.gov/live-captions",
        }
        with self.connect() as db:
            db.execute("INSERT INTO vote_snapshots(recorded_at,vote_key,payload) VALUES (?,?,?)",
                       ("2026-12-17T15:55:00Z", TEMP_KEY, json.dumps(caption_vote)))
            db.execute("INSERT INTO vote_events(recorded_at,chamber,vote_key,payload) VALUES (?,?,?,?)",
                       ("2026-12-17T15:55:00Z", "Senate", TEMP_KEY, json.dumps(caption_event)))
        changed, count, pairs = self.export()
        self.assertEqual((changed, count, pairs), (0, 0, set()))
        self.assertFalse((self.data / "index.json").exists())

    def test_committed_pair_exports_under_official_identity(self):
        self.add_result()
        _, count, pairs = self.export()
        self.assertEqual(count, 1)
        self.assertEqual(pairs, {"pair-1"})
        record = json.loads((self.data / "2026-12-17" / f"{IDENTITY}.json").read_text())
        self.assertEqual(record["vote"]["key"], IDENTITY)
        self.assertEqual(record["vote"]["vote_type"], "Yea/Nay")
        self.assertEqual(record["vote"]["choice_totals"], {"Present": 1})
        self.assertEqual(record["events"][0]["vote_key"], IDENTITY)

    def test_senate_detail_matches_official_fixture_identity_not_caption_key(self):
        identity = SENATE_FIXTURE["key"]
        source_url = SENATE_FIXTURE["final_source"]
        key = "senate-live-stv121726-10:55:00"
        vote = {
            **SENATE_FIXTURE, "key": key, "status": "final",
            "official_identity": identity, "official_pair_id": "senate-pair",
            "members": {},
        }
        event = {
            "id": "senate-pair", "kind": "official", "chamber": "Senate",
            "vote_key": key, "source": source_url,
            "time": "2026-12-17T18:15:00Z",
            "official_identity": identity, "official_pair_id": "senate-pair",
        }
        senate_xml = """<rollcall-vote>
          <congress>119th CONGRESS</congress><session>2nd SESSION</session>
          <vote_number>316</vote_number><count><yeas>98</yeas><nays>1</nays>
          <present>0</present><absent>1</absent></count><members/>
        </rollcall-vote>"""
        evidence = {
            "url": source_url, "observed_at": event["time"],
            "sha256": hashlib.sha256(senate_xml.encode()).hexdigest(), "detail": senate_xml,
        }
        vote["official_evidence"] = evidence
        event["official_evidence_sha256"] = evidence["sha256"]
        with self.connect() as db:
            db.execute(
                "INSERT INTO official_publication_queue"
                "(pair_id,official_identity,vote_key,created_at,published_at,previous_pair_id,evidence_json) "
                "VALUES (?,?,?,?,NULL,?,?)",
                ("senate-pair", identity, key, event["time"], None, json.dumps(evidence)),
            )
            db.execute("INSERT INTO vote_snapshots(recorded_at,vote_key,payload) VALUES (?,?,?)",
                       (event["time"], key, json.dumps(vote)))
            db.execute("INSERT INTO vote_events(recorded_at,chamber,vote_key,payload) VALUES (?,?,?,?)",
                       (event["time"], "Senate", key, json.dumps(event)))
        _, count, pairs = archive.export(
            self.database, self.data, lambda url: senate_xml.encode(),
        )
        self.assertEqual((count, pairs), (1, {"senate-pair"}))
        record = json.loads((self.data / "2026-12-17" / f"{identity}.json").read_text())
        self.assertEqual(record["vote"]["key"], identity)

    def test_intermediate_snapshot_without_committed_event_is_deferred(self):
        self.add_result(event=False)
        self.assertEqual(self.export()[1], 0)
        self.add_result(pair="pair-1", event=True, pending=False)
        self.assertEqual(self.export()[1], 1)

    def test_corrupted_receipt_is_not_exported_or_acknowledged(self):
        self.add_result()
        with self.connect() as db:
            db.execute(
                "UPDATE official_publication_queue SET evidence_json=? WHERE pair_id='pair-1'",
                (json.dumps({"url": SOURCE_URL, "sha256": "wrong", "detail": house_xml().decode()}),),
            )
        self.assertEqual(self.export()[1], 0)
        self.assertFalse((self.data / "index.json").exists())
        with self.connect() as db:
            self.assertIsNone(db.execute(
                "SELECT published_at FROM official_publication_queue WHERE pair_id='pair-1'"
            ).fetchone()[0])

    def test_bounded_revalidation_records_known_official_correction(self):
        self.add_result()
        invalid_identity = "house-2026-001"
        invalid_vote = {
            "key": invalid_identity, "chamber": "House", "roll_number": 1,
            "status": "final", "official_identity": invalid_identity,
            "official_pair_id": "invalid-pair",
            "final_source": "https://example.invalid/roll.xml",
        }
        other_identity = "house-2026-379"
        other_url = "https://clerk.house.gov/evs/2026/roll379.xml"
        other_detail = house_xml(415, 5).decode().replace("rollcall-num>380", "rollcall-num>379")
        other_evidence = {
            "url": other_url, "observed_at": "2026-12-17T15:54:00+00:00",
            "sha256": hashlib.sha256(other_detail.encode()).hexdigest(),
            "detail": other_detail,
        }
        other_vote = {
            "key": other_identity, "chamber": "House", "roll_number": 379,
            "measure": "H.R. 185", "description": "Fixture roll 379",
            "question": "On passage", "status": "final", "yeas": 415, "nays": 5,
            "present": 1, "absent": 19, "result": "Passed",
            "final_at": "2026-12-17T10:46:00-05:00", "final_source": other_url,
            "source": other_url, "members": {}, "official_identity": other_identity,
            "official_pair_id": "pair-379", "official_evidence": other_evidence,
        }
        other_event = {
            "id": "pair-379", "kind": "official", "chamber": "House",
            "vote_key": other_identity, "time": other_evidence["observed_at"],
            "source": other_url, "official_identity": other_identity,
            "official_pair_id": "pair-379",
            "official_evidence_sha256": other_evidence["sha256"],
        }
        with self.connect() as db:
            db.execute(
                "INSERT INTO vote_snapshots(recorded_at,vote_key,payload) VALUES (?,?,?)",
                ("2026-12-17T15:53:00+00:00", invalid_identity, json.dumps(invalid_vote)),
            )
            db.execute(
                "INSERT INTO official_publication_queue"
                "(pair_id,official_identity,vote_key,created_at,published_at,previous_pair_id,evidence_json) "
                "VALUES (?,?,?,?,NULL,?,?)",
                ("pair-379", other_identity, other_identity, other_event["time"],
                 None, json.dumps(other_evidence)),
            )
            db.execute(
                "INSERT INTO vote_snapshots(recorded_at,vote_key,payload) VALUES (?,?,?)",
                (other_event["time"], other_identity, json.dumps(other_vote)),
            )
            db.execute(
                "INSERT INTO vote_events(recorded_at,chamber,vote_key,payload) VALUES (?,?,?,?)",
                (other_event["time"], "House", other_identity, json.dumps(other_event)),
            )

        observed_detail = house_xml(406, 6)
        fetched = []

        def fetch_detail(url):
            fetched.append(url)
            return (other_detail.encode() if url == other_url else observed_detail)

        self.assertEqual(archive.revalidate_known(
            self.database, fetch_detail, limit=1,
        ), 0)
        self.assertEqual(fetched, [])
        detected = archive.revalidate_known(
            self.database, fetch_detail, limit=1,
        )
        self.assertEqual(fetched, [other_url])
        self.assertEqual(detected, 0)
        fetched.clear()
        detected = archive.revalidate_known(self.database, fetch_detail, limit=1)
        self.assertEqual(fetched, [SOURCE_URL])
        self.assertEqual(detected, 1)
        self.assertEqual(archive.revalidate_known(
            self.database, fetch_detail, limit=1,
        ), 0)
        with self.connect() as db:
            transitions = db.execute(
                "SELECT pair_id,previous_pair_id,evidence_json FROM official_publication_queue "
                "WHERE official_identity=? ORDER BY rowid", (IDENTITY,)
            ).fetchall()
        self.assertEqual(len(transitions), 2)
        self.assertEqual(transitions[1][1], transitions[0][0])
        self.assertEqual(json.loads(transitions[0][2])["detail"], house_xml().decode())
        self.assertEqual(json.loads(transitions[1][2])["detail"], observed_detail.decode())

        _, exported, pairs = archive.export(self.database, self.data)
        self.assertEqual(exported, 3)
        self.assertEqual(len(pairs), 3)
        record = json.loads((self.data / "2026-12-17" / f"{IDENTITY}.json").read_text())
        self.assertEqual(record["vote"]["yeas"], 406)
        self.assertEqual(len(record["revisions"]), 1)

    def test_repeat_is_byte_identical_and_correction_adds_one_revision(self):
        self.add_result()
        self.export()
        before = {
            path.relative_to(self.data): path.read_bytes()
            for path in self.data.rglob("*") if path.is_file()
        }
        self.assertEqual(self.export()[0], 0)
        after = {
            path.relative_to(self.data): path.read_bytes()
            for path in self.data.rglob("*") if path.is_file()
        }
        self.assertEqual(before, after)

        self.add_result(pair="pair-2", yeas=406, nays=6)
        self.export(xml=house_xml(406, 6))
        record_path = self.data / "2026-12-17" / f"{IDENTITY}.json"
        revised = json.loads(record_path.read_text())
        self.assertEqual(revised["vote"]["yeas"], 406)
        self.assertEqual(len(revised["revisions"]), 1)
        revised_bytes = record_path.read_bytes()
        self.export(xml=house_xml(406, 6))
        self.assertEqual(record_path.read_bytes(), revised_bytes)
        self.assertEqual(len(json.loads(record_path.read_text())["revisions"]), 1)

    def test_outage_replay_preserves_a_b_unchanged_b_a_transitions(self):
        collector_data = self.root / "collector-data"
        script = textwrap.dedent("""
            import json
            from congress_votes_local import collector
            store = collector.Store()
            identity = "house-2026-380"
            url = "https://clerk.house.gov/evs/2026/roll380.xml"
            details = {
                "A": (405, 7),
                "B": (406, 6),
            }
            sequence = ["A", "B", "B", "A"]
            inserted = []
            for label in sequence:
                yeas, nays = details[label]
                xml = f'''<roll-call-vote><vote-metadata><congress-num>119</congress-num>
                    <rollcall-num>380</rollcall-num><vote-totals><totals-by-vote>
                    <yea-total>{yeas}</yea-total><nay-total>{nays}</nay-total>
                    <present-total>1</present-total><not-voting-total>19</not-voting-total>
                    </totals-by-vote></vote-totals></vote-metadata></roll-call-vote>'''
                event = store.official_result(
                    "senate-live-stv-test-caption-id", identity, xml,
                    chamber="House", measure="H.R. 8730", status="final",
                    roll_number=380, yeas=yeas, nays=nays, present=1, absent=19,
                    final_at="2026-12-17T10:55:00-05:00",
                    final_source=url, source=url, members={}, result="Passed")
                inserted.append(event["official_pair_id"])
            assert inserted[0] != inserted[1]
            assert inserted[1] == inserted[2]
            assert inserted[2] != inserted[3]
        """)
        env = {
            **os.environ,
            "CONGRESS_VOTES_DATA_DIR": str(collector_data),
            "PYTHONPATH": str(Path(__file__).resolve().parents[1]),
        }
        subprocess.run([sys.executable, "-c", script], check=True, env=env)
        with sqlite3.connect(collector_data / "archive.sqlite") as db:
            queue = db.execute(
                "SELECT pair_id,previous_pair_id,published_at FROM official_publication_queue "
                "ORDER BY rowid"
            ).fetchall()
            self.assertEqual(len(queue), 3)
            self.assertEqual([row[1] for row in queue], [None, queue[0][0], queue[1][0]])
            self.assertTrue(all(row[2] is None for row in queue))

        changed, count, pairs = archive.export(
            source=collector_data / "archive.sqlite",
            data_dir=self.data,
        )
        self.assertEqual(count, 3)
        self.assertEqual(pairs, {row[0] for row in queue})
        record_path = self.data / "2026-12-17" / f"{IDENTITY}.json"
        record = json.loads(record_path.read_text())
        self.assertEqual(record["vote"]["yeas"], 405)
        self.assertEqual([event["yeas"] for event in record["events"]], [405, 406, 405])
        self.assertEqual([revision["vote"]["yeas"] for revision in record["revisions"]], [405, 406])

        archive.acknowledge(collector_data / "archive.sqlite", pairs)
        self.assertEqual(archive.export(
            source=collector_data / "archive.sqlite", data_dir=self.data,
        )[2], set())

    def test_partial_database_merges_existing_indexes_and_records(self):
        self.add_result()
        old_day = "2026-12-16"
        self.data.mkdir(parents=True)
        (self.data / old_day).mkdir()
        historic_record = {"schema_version": 1, "date_utc": old_day, "vote": {"key": "house-2026-377"}}
        (self.data / old_day / "house-2026-377.json").write_text(json.dumps(historic_record))
        (self.data / old_day / "index.json").write_text(json.dumps({
            "schema_version": 1, "date_utc": old_day, "votes": [
                {"key": "house-2026-377", "chamber": "House", "path": f"{old_day}/house-2026-377.json"}
            ],
        }))
        (self.data / "index.json").write_text(json.dumps({
            "schema_version": 1, "days": [
                {"date_utc": old_day, "vote_count": 1, "path": f"{old_day}/index.json"}
            ],
        }))

        self.export()
        root = json.loads((self.data / "index.json").read_text())
        self.assertEqual({day["date_utc"] for day in root["days"]}, {old_day, "2026-12-17"})
        historic = json.loads((self.data / old_day / "house-2026-377.json").read_text())
        self.assertEqual(historic, historic_record)

    def test_rejected_push_retries_from_durable_worktree(self):
        bare = self.root / "remote.git"
        repository = self.root / "repo"
        worktree = self.root / "archive-worktree"
        subprocess.run(["git", "init", "--bare", "--initial-branch=main", str(bare)],
                       check=True, stdout=subprocess.DEVNULL)
        subprocess.run(["git", "init", "--initial-branch=main", str(repository)],
                       check=True, stdout=subprocess.DEVNULL)
        for key, value in (("user.name", "Archive Test"), ("user.email", "archive@example.test")):
            subprocess.run(["git", "config", key, value], cwd=repository, check=True)
        (repository / "README").write_text("test\n")
        subprocess.run(["git", "add", "README"], cwd=repository, check=True)
        subprocess.run(["git", "commit", "-m", "initial"], cwd=repository, check=True,
                       stdout=subprocess.DEVNULL)
        subprocess.run(["git", "remote", "add", "origin", str(bare)], cwd=repository, check=True)
        subprocess.run(["git", "push", "-u", "origin", "main"], cwd=repository, check=True,
                       stdout=subprocess.DEVNULL)
        self.add_result()

        original_run_git = archive._run_git
        rejected = {"once": True}

        def reject_first_push(args, cwd):
            if args[0] == "push" and rejected["once"]:
                rejected["once"] = False
                raise subprocess.CalledProcessError(1, ["git", *args], stderr="simulated rejection")
            return original_run_git(args, cwd)

        with mock.patch.object(archive, "STATE", self.root / "state"), \
                mock.patch.object(archive, "LOCK", self.root / "state" / "lock"), \
                mock.patch.object(archive, "_run_git", side_effect=reject_first_push):
            with self.assertRaises(subprocess.CalledProcessError):
                archive.run_once(True, self.database, lambda url: house_xml(),
                                 repository, worktree)
            with self.connect() as db:
                self.assertIsNone(db.execute(
                    "SELECT published_at FROM official_publication_queue WHERE pair_id='pair-1'"
                ).fetchone()[0])
            _, count, pushed = archive.run_once(
                True, self.database, lambda url: house_xml(), repository, worktree,
            )
            self.assertEqual((count, pushed), (1, True))
            _, count, pushed = archive.run_once(
                True, self.database, lambda url: house_xml(), repository, worktree,
            )
            self.assertEqual((count, pushed), (0, True))
            with self.connect() as db:
                self.assertIsNotNone(db.execute(
                    "SELECT published_at FROM official_publication_queue WHERE pair_id='pair-1'"
                ).fetchone()[0])

        pushed_ref = subprocess.check_output(
            ["git", "--git-dir", str(bare), "rev-parse", "refs/heads/archive/official-votes"],
            text=True,
        ).strip()
        self.assertTrue(pushed_ref)
        self.assertFalse((repository / "data" / "index.json").exists())

    def test_collector_commits_snapshot_event_and_queue_atomically(self):
        script = textwrap.dedent("""
            import sqlite3
            from congress_votes_local import collector
            archive = collector.archive
            vote = {"key": "house-2026-380", "chamber": "House", "status": "final",
                    "final_source": "https://clerk.house.gov/evs/2026/roll380.xml",
                    "yeas": 405, "nays": 7}
            event = {"time": "2026-12-17T15:55:00Z", "chamber": "House",
                     "vote_key": vote["key"], "kind": "official"}
            detail = "<roll-call-vote/>"
            archive.db.execute("CREATE TRIGGER reject_event BEFORE INSERT ON vote_events "
                               "BEGIN SELECT RAISE(ABORT, 'fixture failure'); END")
            archive.db.commit()
            try:
                archive.official_result(vote, event, "house-2026-380", detail)
            except sqlite3.IntegrityError:
                pass
            else:
                raise AssertionError("trigger should abort the evidence transaction")
            assert archive.db.execute("SELECT COUNT(*) FROM vote_snapshots").fetchone()[0] == 0
            assert archive.db.execute("SELECT COUNT(*) FROM vote_events").fetchone()[0] == 0
            assert archive.db.execute("SELECT COUNT(*) FROM official_publication_queue").fetchone()[0] == 0
            archive.db.execute("DROP TRIGGER reject_event")
            archive.db.commit()
            vote, event, inserted = archive.official_result(vote, event, "house-2026-380", detail)
            assert inserted
            vote, event, inserted = archive.official_result(vote, event, "house-2026-380", detail)
            assert not inserted
            assert archive.db.execute("SELECT COUNT(*) FROM vote_snapshots").fetchone()[0] == 1
            assert archive.db.execute("SELECT COUNT(*) FROM vote_events").fetchone()[0] == 1
            assert archive.db.execute("SELECT COUNT(*) FROM official_publication_queue").fetchone()[0] == 1
        """)
        collector_data = self.root / "collector-data"
        env = {
            **os.environ,
            "CONGRESS_VOTES_DATA_DIR": str(collector_data),
            "PYTHONPATH": str(Path(__file__).resolve().parents[1]),
        }
        subprocess.run([sys.executable, "-c", script], check=True, env=env)


if __name__ == "__main__":
    unittest.main()
