import unittest

from congress_votes_local import mcp


class LocalWatchChoicesTest(unittest.TestCase):
    def test_watch_preserves_official_member_choices(self):
        vote = {"key": "house-2025-2", "chamber": "House", "status": "final",
                "vote_type": "YEA-AND-NAY", "choice_totals": {"Johnson (LA)": 218, "Jeffries": 215},
                "members": {"A000055": {"choice": "Johnson (LA)"}}, "parties": {}}
        result = mcp.watch({"votes": [vote], "events": []}, {"vote_key": vote["key"]})
        self.assertEqual(result["votes"][0], vote)


if __name__ == "__main__":
    unittest.main()
