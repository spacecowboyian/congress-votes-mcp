# Congress Votes MCP

For a self-contained collector, local JSON feed, and local MCP Apps widget, see the [local edition guide](LOCAL.md). It runs on the reader's own computer and does not need the Cloudflare publisher.

Public, read-only congressional vote data from the local Mac collector. The collector and publisher run independently of the website. A Cloudflare Worker stores the latest sanitized snapshot in D1 and serves JSON and MCP over HTTPS. Completed votes remain searchable in D1.

Live endpoint: <https://congress-votes-mcp.congress-votes-mcp.workers.dev/v1/latest.json>. MCP: <https://congress-votes-mcp.congress-votes-mcp.workers.dev/mcp>.

To see all votes for a day inside an AI chat, ask for “all today's votes.” `watch_votes` returns one inline dashboard with House and Senate cards, a date picker, source status, and live updates for today. `watch_vote` remains available for one specific vote, with current totals, threshold, freshness, source, and recent observations. Clients without MCP Apps support receive the same observations as text. The in-chat widget requires the client to support MCP Apps; a plain MCP connection alone cannot force a chat client to display it.

Illustrative ChatGPT conversation preview with the December 17, 2026 vote data:

| Desktop | Mobile |
| :--- | :--- |
| ![Desktop chat preview showing a vote request and the Congress Votes widget with House and Senate cards](docs/images/chatgpt-conversation-2026-12-17-desktop.png) | ![Mobile chat preview showing the same request and widget in a 390 px viewport](docs/images/chatgpt-conversation-2026-12-17-mobile.png) |

Watch page: <https://congress-votes-mcp.congress-votes-mcp.workers.dev/watch> (or `?chamber=House` / `?chamber=Senate`). It catches up through actual recorded tally observations on load and then refreshes the current snapshot every five seconds. It has no playback controls and never fabricates a vote sequence. When the motion's rule is recognized, it marks the required support share and computes the needed yeas from the votes cast so far. The live number can change; final results come from the official roll call. Agent guidance is in [AGENTS.md](AGENTS.md).

## Endpoints

- `GET /v1/latest.json`: current snapshot, source links, timestamps, and computed freshness (`Cache-Control: no-store`).
- `GET /v1/votes?date=YYYY-MM-DD&chamber=House|Senate`: all observed votes for an Eastern date; the widget uses this to refresh.
- `GET /v1/index.json`: endpoint directory.
- `GET /watch`: live vote watch page.
- `POST /mcp`: stateless MCP Streamable HTTP, protocol `2025-11-25`, with `watch_votes`, `watch_vote`, `get_live_vote`, `get_vote_timeline`, and `search_past_votes`. Each watch tool links to its own `ui://` MCP Apps resource.
- `GET /mcp/server-card` and `GET /.well-known/ai-catalog.json`: machine discovery.
- `PUT /v1/latest.json`: authenticated publisher only. Older or duplicate snapshots are rejected.

Caption observations may be preliminary. Official roll calls are retained as final records. Clients should inspect `freshness`, `source_status`, and each record's `source`.

Official House records include the Clerk's `vote_type` and `choice_totals` when available. Named-candidate and quorum rolls are not ordinary yea/nay votes; use the published choices and result rather than inferring a winner or threshold. An empty result is a valid published result.

The daily query uses `final_at` for completed votes and `started_at` for live votes, converted to America/New_York. It does not use ingestion time. New final records have an indexed `vote_date` in D1; older records without that column are scanned in pages so they remain visible. Historical coverage began with this collector and is not guaranteed complete. A past day without records is marked unknown rather than asserting that Congress held no votes. Missing source checks or vote dates mark today's result incomplete. A stale feed with only final votes keeps those records available and separately reports delayed updates; a stale live vote or empty current day remains incomplete.

## Local development

Requires Node 22+ and Python 3.9+. `npm ci`, then `npm run db:migrate:local`. Put `PUBLISH_TOKEN=test-token` in an untracked `.dev.vars` file and run `npm run dev`. The collector state defaults to `~/.local/share/congress-votes/live_state.json`.

Run `python3 scripts/publisher.py --once --dry-run` to write and inspect the sanitized local snapshot. To publish to local Wrangler, set `ENDPOINT=http://127.0.0.1:8788` and `PUBLISH_TOKEN=test-token` as environment variables and run the publisher once. Public deployment requires HTTPS; HTTP is accepted only for loopback testing.

`npm test` checks snapshot sanitization, date selection, history pagination, multi-card rendering, and source failures. `npm run test:integration` replays idle → active → tally → source error → official against local Wrangler after applying the local migrations and verifies the daily D1 query. The replay refuses any non-local endpoint.

Run `npm run build:widget` after editing either widget; commit the updated generated files. CI verifies that generated files match their sources.
The resource URIs are versioned because ChatGPT can cache widget HTML by URI. The build test parses the served inline scripts and rejects unexpanded template markers. After deployment, clients with cached `tools/list` descriptors may need to reconnect the MCP integration to discover `watch_votes`.

## Deploys from GitHub

Pushes to `main` run tests, apply D1 migrations, deploy the Worker, and smoke test its public endpoints. Pull requests run the tests without deployment. Set the repository variable `CLOUDFLARE_ACCOUNT_ID` and the repository secret `CLOUDFLARE_API_TOKEN`. The token needs account scope for Workers Scripts Edit and D1 Edit. Keep the token out of the repository. Revert a merged commit to redeploy the previous Worker version.

## Cloudflare deployment

1. Authenticate with `npx wrangler login` and create the free D1 database: `npx wrangler d1 create congress-votes`.
2. Replace the placeholder `database_id` in `wrangler.jsonc` with the returned UUID.
3. Apply `npm run db:migrate:remote` and deploy with `npm run deploy`.
4. Generate a random token, set it as the Worker secret with `npx wrangler secret put PUBLISH_TOKEN`, and save the same token in `~/.config/congress-votes-mcp/publisher.env` with mode `0600`:

   ```text
   ENDPOINT=https://congress-votes-mcp.<your-subdomain>.workers.dev
   PUBLISH_TOKEN=<random-token>
   ```

5. Run `python3 scripts/publisher.py --once`, check the public GET readback, then load the supplied launch agent from `ops/com.ian.congress-votes-publisher.plist` after replacing `IAN_HOME` with the absolute home path.

The separate `scripts/archive.py` exports only official results whose House Clerk or Senate detail XML still matches a committed snapshot/event pair in the collector's SQLite archive. The collector commits each pair and its durable publication-queue entry in one SQLite transaction, retaining the source detail receipt for each transition. The watcher debounces new queue entries, retries failures, and revalidates up to 20 known official identities every five minutes so later corrections are not missed by a new-roll cursor. It merges existing daily/root indexes and retains corrections as revisions. `--push` publishes only to the reviewable `archive/official-votes` branch; it never pushes to protected `main` and does not open or merge a PR. A failed push leaves the commit and queue entry available for retry. See `LOCAL.md` for rollout and local activation steps.

### Reviewing archive catch-up

The required `test` check runs on every PR, including data-only changes. It validates the complete archive and its history against the base commit, and runs the normal code checks. A data-only push does not deploy; a push containing non-data changes still deploys after tests pass. To check a candidate locally, run `ARCHIVE_BASE=<base-commit> python3 scripts/validate_archive.py data`. The base must be available locally. This is an offline consistency check, not independent verification of official results.

For [PR #13](https://github.com/spacecowboyian/congress-votes-mcp/pull/13), use this order:

1. Review and land the workflow/validation change through normal CI first. Do not merge or modify #13's branch without review.
2. Compare #13 with current main and review any necessary branch update. At original head `82a3eae2a925907ee76f49aac6aeed2d01543136`, the archive has 31 records across December 17–21, 2026: 27 additions and the four existing December 17 records unchanged. Senate 119/2 roll 315 is absent. Recheck these facts against the updated candidate and main; retain every prior day and record, and review each correction and its preserved revision against the official roll call. Run the validator with the current main base and require the `test` check before normal review/merge. Do not replace historical results merely to make the check pass.
3. Independently review and complete collector reconciliation in [#16](https://github.com/spacecowboyian/congress-votes-mcp/issues/16), including the [official Senate roll 315](https://www.senate.gov/legislative/LIS/roll_call_votes/vote1192/vote_119_2_00315.htm). Only after the collector has reconciled it, review a data-only candidate adding 315 alongside all previously archived records; validate and compare the entire archive again. Export scheduling, official gating, and atomic/retry behavior belong to [#18](https://github.com/spacecowboyian/congress-votes-mcp/issues/18), not this workflow change.

These steps do not authorize a manual deployment, production changes, or bypassing review and required checks.

Never commit the token, the local state, or raw caption captures. The publisher stores a local snapshot and append-only publication log at `~/.local/state/congress-votes-publisher/` before uploading. It checks the collector every 5 seconds and sends changed state immediately, including final corrections after adjournment. While a chamber is in session, it sends a heartbeat every 10 seconds for active votes or 60 seconds while idle. On adjournment it publishes a paused state once, then stops heartbeats until monitoring resumes.

## Rollback

Unload the publisher launch agent to stop writes. Revert and redeploy the Worker commit to restore the previous endpoint code. The D1 database can be left in place so historical vote records are preserved.

## Sources and formats

This implements the [Notion public MCP plan](https://app.notion.com/p/439d817c970381b99cc9ef0b2fcdd5a7). Discovery follows the [AI Catalog 0.9 release candidate](https://ai-catalog.io/spec/) and [MCP Server Card v1 schema](https://github.com/modelcontextprotocol/ext-server-card/blob/main/schema.json). The endpoint uses [MCP Streamable HTTP](https://modelcontextprotocol.io/specification/2025-11-25/basic/transports).
