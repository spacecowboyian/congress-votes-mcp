import copy
import json
import os
from pathlib import Path
import shutil
import subprocess
import tempfile
import unittest

from scripts.ci_routing import should_deploy
from scripts.validate_archive import validate_archive, validate_history


ROOT = Path(__file__).resolve().parents[1]


class ArchiveValidationTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name) / "data"
        shutil.copytree(ROOT / "data", self.root)
        self.path = self.root / "2026-12-17/house-2026-378.json"

    def update(self, path, mutate):
        obj = json.loads(path.read_text())
        mutate(obj)
        path.write_text(json.dumps(obj))

    def invalid(self):
        with self.assertRaises((ValueError, OSError)):
            validate_archive(self.root)

    def test_existing_archive_and_candidate_choices(self):
        self.assertEqual(validate_archive(self.root), 4)
        self.update(self.path, lambda r: next(iter(r["vote"]["members"].values())).update(choice="Candidate Name"))
        self.assertEqual(validate_archive(self.root), 4)

    def test_rejects_provisional_and_mismatched_official_source(self):
        for field, value in [("status", "live"), ("tally_label", "Unofficial"),
                             ("final_source", "https://clerk.house.gov/evs/2026/roll379.xml"),
                             ("final_source", "https://clerk.house.gov.evil.example/evs/2026/roll378.xml"),
                             ("roll_number", 379)]:
            with self.subTest(field=field, value=value):
                original = self.path.read_text()
                self.update(self.path, lambda r: r["vote"].update({field: value}))
                self.invalid()
                self.path.write_text(original)

    def test_rejects_invalid_indexes_and_orphans(self):
        index = self.root / "2026-12-17/index.json"
        original = index.read_text()
        for mutate in [
            lambda x: x["votes"].append(copy.deepcopy(x["votes"][0])),
            lambda x: x["votes"][0].update(path="../index.json"),
            lambda x: x["votes"][0].update(measure="wrong"),
            lambda x: x["votes"].pop(),
        ]:
            with self.subTest(mutate=mutate):
                self.update(index, mutate)
                self.invalid()
                index.write_text(original)
        (self.root / "extra.json").write_text("{}")
        self.invalid()

    def test_rejects_duplicate_days_json_keys_and_wrong_event_identity(self):
        top = self.root / "index.json"
        original = top.read_text()
        self.update(top, lambda x: x["days"].append(copy.deepcopy(x["days"][0])))
        self.invalid()
        top.write_text('{"schema_version":1,"schema_version":1,"days":[]}')
        self.invalid()
        top.write_text(original)
        self.update(self.path, lambda x: x["events"][0].update(vote_key="house-2026-379"))
        self.invalid()

    def test_correction_history(self):
        record = json.loads(self.path.read_text())
        previous = {"superseded_at": "2026-12-18T00:00:00+00:00",
                    "vote": copy.deepcopy(record["vote"]), "events": copy.deepcopy(record["events"])}
        previous["vote"]["result"] = "Older result"
        record["revisions"] = [previous]
        self.path.write_text(json.dumps(record))
        self.assertEqual(validate_archive(self.root), 4)
        for mutate in [
            lambda r: r["revisions"][0].update(superseded_at="bad"),
            lambda r: r["revisions"][0]["vote"].update(key="house-2026-379"),
            lambda r: r["revisions"].append(copy.deepcopy(r["revisions"][0])),
            lambda r: r["revisions"][0].update(vote=copy.deepcopy(r["vote"])),
        ]:
            with self.subTest(mutate=mutate):
                self.update(self.path, mutate)
                self.invalid()
                self.path.write_text(json.dumps(record))

    def test_base_history_cannot_be_removed_or_rewritten(self):
        git = lambda *args: subprocess.check_output(["git", "-C", self.tmp.name, *args], text=True).strip()
        git("init", "-q")
        git("config", "user.email", "test@example.invalid")
        git("config", "user.name", "Test")
        git("add", "data")
        git("commit", "-qm", "base")
        base = git("rev-parse", "HEAD")
        cwd = os.getcwd()
        self.addCleanup(os.chdir, cwd)
        os.chdir(self.tmp.name)
        validate_history(self.root, base)
        original = json.loads(self.path.read_text())
        changed = copy.deepcopy(original)
        changed["vote"]["result"] = "Corrected"
        self.path.write_text(json.dumps(changed))
        with self.assertRaisesRegex(ValueError, "missing previous version"):
            validate_history(self.root, base)
        changed["revisions"] = [{"superseded_at": "2026-12-18T00:00:00Z",
                                  "vote": original["vote"], "events": original["events"]}]
        self.path.write_text(json.dumps(changed))
        validate_archive(self.root)
        validate_history(self.root, base)
        changed["revisions"][0]["vote"]["result"] = "Rewritten"
        self.path.write_text(json.dumps(changed))
        with self.assertRaisesRegex(ValueError, "previous version changed"):
            validate_history(self.root, base)
        self.path.write_text(json.dumps(original))
        day_index = self.root / "2026-12-17/index.json"
        self.update(day_index, lambda r: r["votes"].pop(0))
        with self.assertRaisesRegex(ValueError, "archived vote removed"):
            validate_history(self.root, base)


class RoutingTests(unittest.TestCase):
    def test_pr_push_and_dispatch_routing_with_git_fixtures(self):
        with tempfile.TemporaryDirectory() as tmp:
            def git(*args):
                return subprocess.check_output(["git", *args], cwd=tmp, text=True).strip()

            git("init", "-q")
            git("config", "user.email", "test@example.invalid")
            git("config", "user.name", "Test")
            (Path(tmp) / "data").mkdir()
            (Path(tmp) / "data/a").write_text("a")
            (Path(tmp) / "app").write_text("a")
            git("add", ".")
            git("commit", "-qm", "base")
            base = git("rev-parse", "HEAD")
            cwd = os.getcwd()
            self.addCleanup(os.chdir, cwd)
            os.chdir(tmp)
            for name, changes, expected in [
                ("data-only", {"data/a": "b"}, False),
                ("code-only", {"app": "b"}, True),
                ("mixed", {"data/a": "c", "app": "c"}, True),
            ]:
                git("reset", "--hard", "-q", base)
                for path, content in changes.items():
                    (Path(tmp) / path).write_text(content)
                git("add", ".")
                git("commit", "-qm", name)
                head = git("rev-parse", "HEAD")
                with self.subTest(name=name):
                    self.assertFalse(should_deploy("pull_request", base, head))
                    self.assertEqual(should_deploy("push", base, head), expected)
            self.assertTrue(should_deploy("workflow_dispatch", "", head))
            self.assertTrue(should_deploy("push", "0" * 40, head))
            git("reset", "--hard", "-q", base)
            (Path(tmp) / "app").write_text("first commit")
            git("add", ".")
            git("commit", "-qm", "code")
            (Path(tmp) / "data/a").write_text("second commit")
            git("add", ".")
            git("commit", "-qm", "archive")
            self.assertTrue(should_deploy("push", base, git("rev-parse", "HEAD")))
            git("reset", "--hard", "-q", base)
            git("mv", "app", "data/app")
            git("commit", "-qm", "move code into data")
            self.assertTrue(should_deploy("push", base, git("rev-parse", "HEAD")))

    def test_workflow_keeps_required_check_and_guards_deploy(self):
        workflow = (ROOT / ".github/workflows/deploy.yml").read_text()
        self.assertNotIn("paths-ignore:", workflow)
        self.assertIn("  test:\n", workflow)
        self.assertIn("python3 scripts/validate_archive.py data", workflow)
        self.assertIn("needs.test.outputs.deploy == 'true'", workflow)
        self.assertIn("needs: test", workflow)


if __name__ == "__main__":
    unittest.main()
