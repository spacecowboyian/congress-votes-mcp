"""Local stdio MCP server. All vote data comes from this computer."""

from __future__ import annotations

import json
import os
import pathlib
import sqlite3
import sys
import urllib.error
import urllib.request

from .snapshot import public_snapshot

URI = "ui://congress-votes/local-watch-v1.html"
ROOT = pathlib.Path(__file__).resolve().parent
DATA = pathlib.Path(os.environ.get("CONGRESS_VOTES_DATA_DIR", pathlib.Path.home() / ".local/share/congress-votes")).expanduser()
TOOL_DEFS = [
    {"name": "watch_vote", "description": "Watch a live House or Senate vote from this computer's local collector in an inline widget. Start congress-votes-local serve first.",
     "inputSchema": {"type": "object", "properties": {"chamber": {"type": "string", "enum": ["House", "Senate"]}, "vote_key": {"type": "string"}}, "additionalProperties": False},
     "_meta": {"ui": {"resourceUri": URI}, "openai/outputTemplate": URI}},
    {"name": "get_live_vote", "description": "Get the latest local vote, tally, source and freshness.",
     "inputSchema": {"type": "object", "properties": {"chamber": {"type": "string", "enum": ["House", "Senate"]}}, "additionalProperties": False}},
    {"name": "get_vote_timeline", "description": "Get timestamped local observations for a vote key, oldest first.",
     "inputSchema": {"type": "object", "properties": {"vote_key": {"type": "string"}, "limit": {"type": "integer", "minimum": 1, "maximum": 100}, "cursor": {"type": "integer", "minimum": 0}}, "required": ["vote_key"], "additionalProperties": False}},
    {"name": "search_past_votes", "description": "Search completed votes saved on this computer.",
     "inputSchema": {"type": "object", "properties": {"query": {"type": "string"}, "chamber": {"type": "string", "enum": ["House", "Senate"]}, "limit": {"type": "integer", "minimum": 1, "maximum": 20}, "cursor": {"type": "integer", "minimum": 0}}, "required": ["query"], "additionalProperties": False}},
    {"name": "poll_vote", "description": "Refresh the inline widget from the local collector.",
     "inputSchema": {"type": "object", "properties": {"chamber": {"type": "string", "enum": ["House", "Senate"]}, "vote_key": {"type": "string"}}, "additionalProperties": False},
     "_meta": {"ui": {"visibility": ["app"]}}},
]


def load_snapshot(port):
    try:
        with urllib.request.urlopen(f"http://127.0.0.1:{port}/v1/latest.json", timeout=2) as response:
            return json.load(response)
    except (OSError, ValueError, urllib.error.URLError):
        result = public_snapshot(None)
        result["instructions"] = "Start the collector with: congress-votes-local serve"
        return result


def selected(snapshot, args):
    votes = [vote for vote in snapshot["votes"] if (not args.get("chamber") or vote.get("chamber") == args["chamber"])
             and (not args.get("vote_key") or vote.get("key") == args["vote_key"])]
    return next((vote for vote in votes if vote.get("status") == "live"), votes[0] if votes else None)


def watch(snapshot, args):
    vote = selected(snapshot, args)
    if not vote:
        return {**snapshot, "votes": [], "events": []}
    public_vote = {key: value for key, value in vote.items() if key not in {"members", "parties"}}
    return {**snapshot, "votes": [public_vote], "events": [event for event in snapshot["events"] if event.get("vote_key") == vote["key"]][:20]}


def timeline(snapshot, args):
    key = args.get("vote_key")
    if not isinstance(key, str) or not key or len(key) > 100:
        return {"error": "vote_key is required"}
    vote = next((vote for vote in snapshot["votes"] if vote.get("key") == key), None)
    events = [event for event in snapshot["events"] if event.get("vote_key") == key]
    archive = DATA / "archive.sqlite"
    if archive.exists():
        with sqlite3.connect(f"file:{archive}?mode=ro", uri=True) as db:
            if not vote:
                row = db.execute("SELECT payload FROM vote_snapshots WHERE vote_key=? ORDER BY id DESC LIMIT 1", (key,)).fetchone()
                vote = json.loads(row[0]) if row else None
            events = [json.loads(row[0]) for row in db.execute("SELECT payload FROM vote_events WHERE vote_key=? ORDER BY id", (key,))]
    cursor = max(0, args.get("cursor", 0)) if isinstance(args.get("cursor", 0), int) else 0
    limit = min(100, max(1, args.get("limit", 50))) if isinstance(args.get("limit", 50), int) else 50
    events.sort(key=lambda event: event.get("occurred_at") or event.get("time") or "")
    return {"vote_key": key, "found": bool(vote), "vote": vote, "events": events[cursor:cursor+limit],
            "next_cursor": cursor+limit if cursor+limit < len(events) else None, "freshness": snapshot["freshness"]}


def search(args):
    query = args.get("query")
    if not isinstance(query, str) or not 1 <= len(query.strip()) <= 100:
        return {"error": "query must be 1–100 characters"}
    archive = DATA / "archive.sqlite"
    matches = []
    if archive.exists():
        with sqlite3.connect(f"file:{archive}?mode=ro", uri=True) as db:
            rows = db.execute("SELECT payload FROM vote_snapshots WHERE id IN "
                              "(SELECT MAX(id) FROM vote_snapshots GROUP BY vote_key) ORDER BY id DESC")
            for row in rows:
                vote = json.loads(row[0])
                if vote.get("status") != "final" or (args.get("chamber") and vote.get("chamber") != args["chamber"]):
                    continue
                if query.casefold() in (vote.get("measure", "") + " " + vote.get("description", "")).casefold():
                    matches.append(vote)
    cursor = max(0, args.get("cursor", 0)) if isinstance(args.get("cursor", 0), int) else 0
    limit = min(20, max(1, args.get("limit", 10))) if isinstance(args.get("limit", 10), int) else 10
    return {"query": query, "results": matches[cursor:cursor+limit],
            "next_cursor": cursor+limit if cursor+limit < len(matches) else None}


def tool_result(value):
    return {"content": [{"type": "text", "text": json.dumps(value, ensure_ascii=False)}],
            "structuredContent": value, "isError": bool(value.get("error"))}


def dispatch(message, port):
    method = message.get("method")
    params = message.get("params") or {}
    if method == "initialize":
        return {"protocolVersion": "2025-11-25", "capabilities": {"tools": {}, "resources": {},
                "extensions": {"io.modelcontextprotocol/ui": {"mimeTypes": ["text/html;profile=mcp-app"]}}},
                "serverInfo": {"name": "congress-votes-local", "version": "0.1.0"},
                "instructions": "Local congressional vote observations. Start congress-votes-local serve. Check source and freshness; caption and video tallies are preliminary."}
    if method == "ping":
        return {}
    if method == "tools/list":
        return {"tools": TOOL_DEFS}
    if method == "resources/list":
        return {"resources": [{"uri": URI, "name": "Congress Votes local watch", "mimeType": "text/html;profile=mcp-app"}]}
    if method == "resources/read":
        if params.get("uri") != URI:
            raise ValueError("Resource not found")
        return {"contents": [{"uri": URI, "mimeType": "text/html;profile=mcp-app",
                 "text": (ROOT / "widget.html").read_text()}]}
    if method == "tools/call":
        name = params.get("name")
        args = params.get("arguments") or {}
        snapshot = load_snapshot(port)
        if name in {"watch_vote", "poll_vote"}:
            value = watch(snapshot, args)
        elif name == "get_live_vote":
            value = {"status": snapshot["status"], "vote": selected(snapshot, args), "freshness": snapshot["freshness"],
                     "source_status": snapshot["source_status"], "published_at": snapshot.get("published_at")}
        elif name == "get_vote_timeline":
            value = timeline(snapshot, args)
        elif name == "search_past_votes":
            value = search(args)
        else:
            raise ValueError("Unknown tool")
        return tool_result(value)
    raise NotImplementedError(method)


def serve_stdio(port):
    for line in sys.stdin.buffer:
        message = None
        try:
            message = json.loads(line)
            if not isinstance(message, dict) or message.get("jsonrpc") != "2.0":
                raise ValueError("Invalid JSON-RPC message")
            if "id" not in message:
                continue
            result = {"jsonrpc": "2.0", "id": message["id"], "result": dispatch(message, port)}
        except Exception as exc:
            code = -32601 if isinstance(exc, NotImplementedError) else -32602
            result = {"jsonrpc": "2.0", "id": message.get("id") if isinstance(message, dict) else None,
                      "error": {"code": code, "message": str(exc)}}
        sys.stdout.write(json.dumps(result, ensure_ascii=False, separators=(",", ":")) + "\n")
        sys.stdout.flush()
