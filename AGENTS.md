# Agent guidance

When someone asks to **show all votes today or on a selected day**, call `watch_votes` once. Pass an Eastern `date` when provided and `chamber` only when the user limits the request to House or Senate. Its single MCP Apps widget shows every observed vote for that day, with a date picker and live refresh for today. A text result remains available to clients without widget support.

When someone asks to **watch one congressional vote happen**, call `watch_vote`. Pass `chamber` when known and `vote_key` when the user names a specific roll call. Its UI refreshes `/v1/latest.json` automatically. The separate `/watch` page remains available for clients that cannot render MCP Apps.

For questions about a vote rather than watching it, call `get_live_vote`, `get_vote_timeline`, or `search_past_votes` as appropriate. Check `freshness`, `source_status`, and source links. Treat caption tallies as preliminary until an official roll call appears.

Never invent vote arrivals or a replay sequence. Show a passing threshold only for a recognized motion rule; the number of yeas needed is based on yea and nay votes, excluding “Present” and “Not Voting.” A live threshold can change as votes arrive, and the result is final only when the official record says so.
