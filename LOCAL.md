# Congress Votes local edition

This edition runs the collector and data server on your computer. It saves vote observations in `~/.local/share/congress-votes/`, serves a local dashboard and JSON feed, and provides the `watch_vote` MCP App for compatible clients. It does not upload data or post to X. The public Cloudflare service is separate.

## Install

You need Python 3.10 or newer and, for Senate webcast tally OCR, `ffmpeg` and `tesseract`. On a Mac with Homebrew:

```sh
brew install python ffmpeg tesseract
python3 -m venv .venv
.venv/bin/python -m pip install .
```

Run those commands from a checkout of this repository. On Linux, install Python, ffmpeg, and tesseract with your distribution's package manager, then create a virtual environment and install the same way. On Windows, install Python and the two command-line programs, make sure they are on `PATH`, and use the Windows virtual environment's `python -m pip install .`. The official House and Senate roll calls and Senate captions still work when OCR tools are missing, but webcast board tallies will not.

The container image includes all three programs:

```sh
docker build -f Dockerfile.local -t congress-votes-local .
docker run --rm -p 127.0.0.1:8767:8767 -v congress-votes-data:/data congress-votes-local
```

Bind the Docker port to `127.0.0.1` as shown to keep the feed on the host computer. Persist `/data` so restarting the container retains the archive.

## Run

Start the collector and local server in one terminal:

```sh
.venv/bin/congress-votes-local serve
```

Open <http://127.0.0.1:8767/> for today's dashboard. The feed is <http://127.0.0.1:8767/v1/latest.json>; timestamped events are at <http://127.0.0.1:8767/v1/events.ndjson>. The SQLite archive is `~/.local/share/congress-votes/archive.sqlite`. These are read-only HTTP endpoints; scripts can use them for graphics or analysis. `CONGRESS_VOTES_DATA_DIR` changes the storage directory. `--port` changes the port. `serve --no-collect` displays saved data without requesting source updates.

The dashboard refreshes every 2.2 seconds. The widget refreshes every five seconds. The collector checks the Senate webcast about every 12 seconds, House roll calls about every 20 seconds, and Senate roll calls about every 30 seconds while their chambers are in session. A schedule gate checks each chamber at most once every five minutes and pauses its collection when it has a reliable adjournment signal. On schedule errors or ambiguous source pages, collection continues so it does not silently miss a vote. Caption and webcast observations are preliminary until an official roll call arrives; always inspect `source`, `source_status`, and `freshness` before publication.

## Connect an MCP client

Keep `serve` running. A desktop MCP client that supports local stdio servers can start this program as a separate process:

```json
{
  "mcpServers": {
    "congress-votes-local": {
      "command": "/absolute/path/to/congress-votes-mcp/.venv/bin/congress-votes-local",
      "args": ["mcp"]
    }
  }
}
```

The MCP server reads the local feed and offers `watch_vote`, `get_live_vote`, `get_vote_timeline`, and `search_past_votes`. If the client implements MCP Apps, `watch_vote` displays the vote widget and refreshes it through the local `poll_vote` tool. Plain MCP clients receive the same vote as text. The HTML resource is `ui://congress-votes/local-watch-v1.html`. The server also supports Streamable HTTP at `http://127.0.0.1:8767/mcp` for clients that accept loopback MCP endpoints; stdio is the portable local option. A remote ChatGPT session cannot access your computer's loopback address without a local connection or tunnel, and discovery of this repository does not install software automatically.

The HTTP feed and stdio MCP process share the saved collector state. The widget never needs access to `localhost` from inside its iframe; it asks the MCP server for updates. A client must support MCP Apps to mount the inline UI.

## Verify without collecting

Use `congress-votes-local serve --no-collect` and open the local dashboard. Run `npm ci`, `npm run build:widget`, and `npm test` to check feed and MCP behavior with an offline fixture. The tests do not poll Congress. Stop either local process with Ctrl-C. No background service is installed by the package.

## Data and limitations

The local data remains on your computer. SQLite retains caption segments and observed vote events for later analysis; `/v1/latest.json` is a current snapshot, and `/v1/events.ndjson` is the current event window, not a full archive export. For complete history, query `archive.sqlite` or call `get_vote_timeline` for a known vote key. The feed may be delayed by upstream captions, webcast video, OCR, or official posting. Member-level House votes become available when the Clerk publishes them. This edition requires a computer that stays on during votes; it does not run itself when the computer is asleep.

The optional `scripts/publisher.py` can publish this local collector's sanitized snapshot to an existing Cloudflare Worker. Set `CONGRESS_VOTES_DATA_DIR` to the local storage directory for its process, and keep its `PUBLISH_TOKEN` in a mode-0600 `~/.config/congress-votes-mcp/publisher.env` file outside the repository. The publisher is separate from the dashboard and MCP server.

## Archive exporter rollout and recovery

The archive writer is independent of the collector and Worker publisher. Its tests use temporary SQLite databases, temporary repositories, and synthetic XML; they do not touch the production archive or push to a remote.

After review and merge, install the new source and restart the local collector so its SQLite schema includes the atomic official-result queue. The exporter uses the collector's `CONGRESS_VOTES_DATA_DIR` (default `~/.local/share/congress-votes`); if the collector uses a custom directory, set the same value in the launch agent's `EnvironmentVariables`. Replace `IAN_HOME` in `ops/com.ian.congress-votes-archive.plist` with the checkout's absolute home path, then reload the launch agent (macOS):

```sh
launchctl bootout "gui/$(id -u)" "$HOME/Library/LaunchAgents/com.ian.congress-votes-archive.plist"
mkdir -p "$HOME/.local/state/congress-votes-archive"
cp /absolute/path/to/congress-votes-mcp/ops/com.ian.congress-votes-archive.plist \
  "$HOME/Library/LaunchAgents/com.ian.congress-votes-archive.plist"
launchctl bootstrap "gui/$(id -u)" "$HOME/Library/LaunchAgents/com.ian.congress-votes-archive.plist"
```

Check `~/.local/state/congress-votes-archive/archive.log` and `archive-error.log`. The watcher polls the durable queue every five seconds, waits two seconds after a new result to debounce related writes, and revalidates up to 20 previously seen official identities every five minutes. The exact parsed House Clerk/Senate detail used for each committed transition is retained in the local archive database as its evidence receipt. To run one manual export/publish pass, use `python3 scripts/archive.py --once --push`; correction revalidation is performed by the watcher. Inspect and open a PR from `archive/official-votes`; do not change branch protections or deploy archived data directly.

If a push is rejected, leave the state directory and worktree intact. The committed data remains on the local archive branch and the queue remains pending; the watcher rebases against the remote archive branch, merges in `main`, then retries. A rebase/merge conflict or unavailable official detail is reported and retried without acknowledging the queue. Resolve persistent conflicts by reviewing the archive branch and current indexes; do not delete the backlog or force-push. Provisional caption-only finals and legacy rows without the committed pair marker are not eligible for export.

## Official cursor migration and rollback

Before upgrading, stop all collector and publisher processes and make a consistent backup of the entire data directory, including `archive.sqlite`, `state.json`, and `live_state.json`. If SQLite WAL files exist, use SQLite's backup API or copy the directory only after all database connections are closed. Keep this backup outside the data directory. No schema conversion or deletion of old keys is required.

The collector retains the legacy `house_official_cursor` and `senate_official_cursor` values but does not trust them to identify a year or session. New `house_official_scopes` are keyed by Clerk source year, and `senate_official_scopes` by Congress and session. Their `high_water` is the highest successfully imported or already archived roll, **not** proof that lower rolls are complete. `seen`, `scan`, and `errors` track listed IDs, backfill progress, and unresolved failures; existing archive records and live keys are retained. The collector checks the current Eastern calendar year's source and periodically rotates through the previous and previously encountered source periods, so a January vote in an outgoing session remains eligible. Empty validated lists are healthy; unavailable or invalid lists and details report `retrying`.

Reconciliation fetches at most two missing listed details per scope per pass, prioritizing the newest and rotating older gaps; House index subpages are scanned one per pass. After a successful House index read it also probes one padded next-roll URL, allowing collection ahead of a lagging index. A probe 404 means not yet published; a listed-roll 404 or other probe failure remains visible as `retrying`. Past periods are checked one at a time at least five minutes apart. When a chamber is closed, collection runs at five-minute intervals. Inspect the source status and scope errors until backfill finishes; do not assume a high-water mark means no gaps. A current-day Senate menu tally can be shown while detail is pending, but is retried until the detail is parsed. Neither a pending roll nor a failed parse prevents later listed rolls from being attempted.

For rollback, first stop collection and back up the **current** data directory separately, including the SQLite database and state files. Older collector versions use unscoped cursors and are not safe to resume collecting across a transition. Use an older version only in read-only `serve --no-collect` mode until a corrected collector is available. Do not overwrite the current archive with the pre-upgrade backup: doing so loses observations collected after that backup. If recovery from a backup is necessary, retain both copies and reconcile them offline before resuming collection.
