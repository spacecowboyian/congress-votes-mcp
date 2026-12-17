"""Commands for the local collector, JSON feed, and MCP server."""

from __future__ import annotations

import argparse
from http.server import ThreadingHTTPServer
import os
import threading


def main():
    parser = argparse.ArgumentParser(prog="congress-votes-local", description=__doc__)
    commands = parser.add_subparsers(dest="command", required=True)
    server = commands.add_parser("serve", help="Collect votes and serve the local JSON feed")
    server.add_argument("--port", type=int, default=int(os.environ.get("CONGRESS_VOTES_PORT", "8767")))
    server.add_argument("--bind", default="127.0.0.1", help="HTTP bind address (default: loopback only)")
    server.add_argument("--no-collect", action="store_true", help="Serve saved data without polling sources")
    mcp = commands.add_parser("mcp", help="Run the local MCP server over stdio")
    mcp.add_argument("--port", type=int, default=int(os.environ.get("CONGRESS_VOTES_PORT", "8767")))
    args = parser.parse_args()
    if args.command == "mcp":
        from .mcp import serve_stdio
        serve_stdio(args.port)
        return
    if not args.no_collect:
        from . import collector
        threading.Thread(target=collector.main, daemon=True, name="collector-supervisor").start()
    from .app import Handler
    http = ThreadingHTTPServer((args.bind, args.port), Handler)
    print(f"Congress Votes local feed: http://{args.bind}:{args.port}/v1/latest.json", flush=True)
    try:
        http.serve_forever(poll_interval=0.5)
    except KeyboardInterrupt:
        pass
    finally:
        http.server_close()


if __name__ == "__main__":
    main()
