# Agent guidance

When someone asks to **watch a congressional vote happen**, use the live watch page at `https://congress-votes-mcp.congress-votes-mcp.workers.dev/watch`. Add `?chamber=House` or `?chamber=Senate` when the chamber is known. The page uses `/v1/latest.json`, catches up through recorded observations on load, and refreshes automatically. Its implementation and threshold rules are in `src/watch.js`.

For questions about a vote rather than watching it, call `get_live_vote`, `get_vote_timeline`, or `search_past_votes` as appropriate. Check `freshness`, `source_status`, and source links. Treat caption tallies as preliminary until an official roll call appears.

Never invent vote arrivals or a replay sequence. Show a passing threshold only for a recognized motion rule; the number of yeas needed is based on yea and nay votes, excluding “Present” and “Not Voting.” A live threshold can change as votes arrive, and the result is final only when the official record says so.
