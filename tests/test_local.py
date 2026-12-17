"""Exercise the local JSON feed and MCP tools without polling Congress."""

import datetime as dt
from http.server import ThreadingHTTPServer
import json
from pathlib import Path
import tempfile
import threading
import unittest
import urllib.request

from congress_votes_local import app, mcp


class LocalEditionTest(unittest.TestCase):
    def test_local_http_and_mcp_share_one_vote_snapshot(self):
        with tempfile.TemporaryDirectory() as directory:
            old_state, old_archive = app.LIVE_STATE_FILE, mcp.DATA
            app.LIVE_STATE_FILE = Path(directory) / "live_state.json"
            mcp.DATA = Path(directory)
            stamp = dt.datetime.now(dt.timezone.utc).isoformat()
            app.LIVE_STATE_FILE.write_text(json.dumps({
                "mode": "live", "updated": stamp,
                "votes": [{"key": "house-2026-379", "chamber": "House", "measure": "H.R. 185",
                           "description": "Epstein Files Transparency Act II", "status": "live", "yeas": 67, "nays": 12,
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


if __name__ == "__main__":
    unittest.main()
