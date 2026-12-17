#!/usr/bin/env python3
"""Read-only local web server for the Congress Vote Live collector."""

import argparse
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
import os
import pathlib
import sqlite3
import urllib.parse

from .snapshot import public_snapshot

ROOT = pathlib.Path(__file__).resolve().parent
DATA = pathlib.Path(os.environ.get("CONGRESS_VOTES_DATA_DIR", pathlib.Path.home() / ".local/share/congress-votes")).expanduser()
LIVE_STATE_FILE = DATA / "live_state.json"
ARCHIVE_FILE = DATA / "archive.sqlite"


class Handler(BaseHTTPRequestHandler):
    def log_message(self, fmt, *args):
        return

    def send_bytes(self, data, kind="application/json", code=200):
        self.send_response(code)
        self.send_header("Content-Type", kind + "; charset=utf-8")
        self.send_header("Cache-Control", "no-store")
        if self.path.startswith(("/api/", "/v1/", "/mcp")):
            self.send_header("Access-Control-Allow-Origin", "*")
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)

    def do_OPTIONS(self):
        if urllib.parse.urlparse(self.path).path != "/mcp":
            self.send_bytes(b"Not found", "text/plain", 404)
            return
        self.send_response(204)
        self.send_header("Access-Control-Allow-Origin", "*")
        self.send_header("Access-Control-Allow-Methods", "POST, OPTIONS")
        self.send_header("Access-Control-Allow-Headers", "Content-Type, Accept, MCP-Protocol-Version, MCP-Session-Id")
        self.end_headers()

    def do_POST(self):
        if urllib.parse.urlparse(self.path).path != "/mcp":
            self.send_bytes(b"Not found", "text/plain", 404)
            return
        from .mcp import dispatch
        message = None
        try:
            length = int(self.headers.get("Content-Length", "0"))
            if not 0 < length <= 1_000_000:
                raise ValueError("Invalid request length")
            message = json.loads(self.rfile.read(length))
            if not isinstance(message, dict) or message.get("jsonrpc") != "2.0":
                raise ValueError("Invalid JSON-RPC message")
            if "id" not in message:
                self.send_bytes(b"", code=202)
                return
            result = {"jsonrpc": "2.0", "id": message["id"], "result": dispatch(message, self.server.server_port)}
        except Exception as exc:
            code = -32601 if isinstance(exc, NotImplementedError) else -32602
            result = {"jsonrpc": "2.0", "id": message.get("id") if isinstance(message, dict) else None,
                      "error": {"code": code, "message": str(exc)}}
        self.send_bytes(json.dumps(result, ensure_ascii=False).encode())

    def do_GET(self):
        path = urllib.parse.urlparse(self.path).path
        if path == "/api/state":
            try:
                self.send_bytes(LIVE_STATE_FILE.read_bytes())
            except FileNotFoundError:
                self.send_bytes(b'{"error":"Collector has not written data yet"}', code=503)
        elif path == "/v1/latest.json":
            try:
                state = json.loads(LIVE_STATE_FILE.read_text())
                self.send_bytes(json.dumps(public_snapshot(state), ensure_ascii=False).encode())
            except (FileNotFoundError, ValueError):
                self.send_bytes(json.dumps(public_snapshot(None)).encode())
        elif path == "/v1/events.ndjson":
            try:
                state = json.loads(LIVE_STATE_FILE.read_text())
                events = state.get("events", [])
                data = "".join(json.dumps(event, ensure_ascii=False) + "\n" for event in events)
                self.send_bytes(data.encode(), "application/x-ndjson")
            except (FileNotFoundError, ValueError):
                self.send_bytes(b"", "application/x-ndjson")
        elif path == "/api/archive":
            if not ARCHIVE_FILE.exists():
                self.send_bytes(b'{"error":"Archive has not been created yet"}', code=503)
                return
            with sqlite3.connect(f"file:{ARCHIVE_FILE}?mode=ro", uri=True) as db:
                counts = {name: db.execute(f"SELECT COUNT(*) FROM {name}").fetchone()[0]
                          for name in ("caption_segments", "vote_events", "vote_snapshots", "measure_decisions")}
            self.send_bytes(json.dumps({"file": str(ARCHIVE_FILE), "counts": counts}).encode())
        elif path in {"/", "/index.html"}:
            self.send_bytes((ROOT / "index.html").read_bytes(), "text/html")
        elif path == "/style.css":
            self.send_bytes((ROOT / "style.css").read_bytes(), "text/css")
        elif path == "/app.js":
            self.send_bytes((ROOT / "app.js").read_bytes(), "text/javascript")
        else:
            self.send_bytes(b"Not found", "text/plain", 404)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--port", type=int, default=8766)
    args = parser.parse_args()
    server = ThreadingHTTPServer(("127.0.0.1", args.port), Handler)
    print(f"Congress Vote Live: http://127.0.0.1:{args.port}", flush=True)
    try:
        server.serve_forever(poll_interval=0.5)
    except KeyboardInterrupt:
        pass
    finally:
        server.server_close()


if __name__ == "__main__":
    main()
