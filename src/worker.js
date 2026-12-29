import { watchHtml } from "./watch.js";
import { widgetHtml } from "./generated-widget.js";
import { dailyHtml } from "./generated-daily.js";

const PROTOCOL_VERSION = "2025-11-25";
const MAX_BODY_BYTES = 900_000;
const WIDGET_URI = "ui://congress-votes/watch-v2.html";
const DAILY_URI = "ui://congress-votes/daily-v1.html";
const TOOL_DEFS = [
  {
    name: "watch_votes",
    description: "Show every observed House and Senate floor vote for a selected Eastern date in one live inline dashboard. Use for requests such as 'show all today's votes', 'watch today's votes', or 'show all House votes on a date'. Defaults to today in America/New_York and both chambers. The widget refreshes today's tallies and discovers new votes.",
    inputSchema: { type: "object", properties: { date: { type: "string", pattern: "^\\d{4}-\\d{2}-\\d{2}$", description: "Vote date in America/New_York; defaults to today" }, chamber: { type: "string", enum: ["House", "Senate"] } }, additionalProperties: false },
    _meta: { ui: { resourceUri: DAILY_URI }, "openai/outputTemplate": DAILY_URI }
  },
  {
    name: "watch_vote",
    description: "Show one named or currently live congressional vote inside the chat. Use when someone asks to watch a specific House or Senate vote, not for all votes on a day. The widget refreshes observed counts and events; current data remains available as text in clients without MCP Apps UI.",
    inputSchema: { type: "object", properties: { chamber: { type: "string", enum: ["House", "Senate"] }, vote_key: { type: "string" } }, additionalProperties: false },
    _meta: { ui: { resourceUri: WIDGET_URI }, "openai/outputTemplate": WIDGET_URI }
  },
  {
    name: "get_live_vote",
    description: "Get the latest observed congressional floor vote, its current tally, source links and freshness. Returns an idle status when no vote is active. For a visual watch page, open /watch?chamber=House or /watch?chamber=Senate on this server.",
    inputSchema: { type: "object", properties: { chamber: { type: "string", enum: ["House", "Senate"] } }, additionalProperties: false }
  },
  {
    name: "get_vote_timeline",
    description: "Get timestamped observations and corrections for one stable vote key, oldest first. Results are bounded and paginated.",
    inputSchema: { type: "object", properties: { vote_key: { type: "string" }, limit: { type: "integer", minimum: 1, maximum: 100 }, cursor: { type: "integer", minimum: 0 } }, required: ["vote_key"], additionalProperties: false }
  },
  {
    name: "search_past_votes",
    description: "Search published final vote records by measure or description. Results are bounded and paginated.",
    inputSchema: { type: "object", properties: { query: { type: "string" }, chamber: { type: "string", enum: ["House", "Senate"] }, limit: { type: "integer", minimum: 1, maximum: 20 }, cursor: { type: "integer", minimum: 0 } }, required: ["query"], additionalProperties: false }
  }
];

function json(data, status = 200, extra = {}) {
  return new Response(JSON.stringify(data), { status, headers: { "Content-Type": "application/json; charset=utf-8", "Cache-Control": "no-store", ...extra } });
}
function error(message, status = 400) { return json({ error: message }, status); }
function dateMs(value) { const n = Date.parse(value || ""); return Number.isFinite(n) ? n : 0; }
function bounded(value, fallback, max) { return Number.isInteger(value) ? Math.max(1, Math.min(value, max)) : fallback; }
function sourceUrl(value) { return typeof value === "string" && /^https:\/\//.test(value); }
const easternFormatter = new Intl.DateTimeFormat("en-US", { timeZone: "America/New_York", year: "numeric", month: "2-digit", day: "2-digit" });
function easternDay(value) {
  const date = new Date(value);
  if (!Number.isFinite(date.getTime())) return null;
  const parts = Object.fromEntries(easternFormatter.formatToParts(date).map(part => [part.type, part.value]));
  return `${parts.year}-${parts.month}-${parts.day}`;
}
function voteDate(vote) { return easternDay(vote.final_at || vote.started_at); }
function validDay(value) {
  if (typeof value !== "string" || !/^\d{4}-\d{2}-\d{2}$/.test(value)) return false;
  const parsed = new Date(`${value}T12:00:00Z`);
  return Number.isFinite(parsed.getTime()) && parsed.toISOString().slice(0, 10) === value;
}
function validChoiceTotals(value) {
  if (!value || typeof value !== "object" || Array.isArray(value)) return false;
  const entries = Object.entries(value);
  return entries.every(([label, count]) => label.trim().length > 0 && Number.isSafeInteger(count) && count >= 0);
}
function publicVote(vote) { return { ...vote }; }
function validateSnapshot(s) {
  if (!s || s.schema_version !== 1 || !Array.isArray(s.votes) || !Array.isArray(s.events) || !Array.isArray(s.active_votes)) return "Invalid schema v1 snapshot";
  if (!dateMs(s.published_at) || !dateMs(s.last_checked_at)) return "Missing or invalid publication/check timestamp";
  if (s.votes.length > 100 || s.events.length > 1000) return "Snapshot exceeds record limits";
  for (const v of s.votes) {
    if (typeof v.key !== "string" || !/^(house|senate)-[a-zA-Z0-9-]{1,80}$/.test(v.key) || !["House", "Senate"].includes(v.chamber) || typeof v.measure !== "string") return "Invalid vote record";
    if (v.vote_type !== undefined && (typeof v.vote_type !== "string" || v.vote_type.length > 100)) return "Invalid vote type";
    if (v.choice_totals !== undefined && !validChoiceTotals(v.choice_totals)) return "Invalid choice totals";
    for (const url of [v.source, v.final_source].filter(Boolean)) if (!sourceUrl(url)) return "Invalid vote source URL";
  }
  for (const e of s.events) {
    if (typeof e.vote_key !== "string" || typeof e.kind !== "string") return "Invalid event record";
    if (e.source && !sourceUrl(e.source)) return "Invalid event source URL";
  }
  return null;
}
async function getSnapshot(db) {
  const row = await db.prepare("SELECT payload FROM live_snapshot WHERE id = 1").first();
  return row ? JSON.parse(row.payload) : null;
}
function freshness(snapshot) {
  if (!snapshot) return { status: "unavailable", age_seconds: null, window_seconds: 30 };
  const active = snapshot.active_votes.length > 0;
  const window = active ? snapshot.freshness_window_seconds || 30 : 120;
  const age = Math.max(0, Math.round((Date.now() - dateMs(snapshot.last_checked_at)) / 1000));
  const failed = Object.entries(snapshot.source_status || {}).filter(([, info]) => !["connected", "paused"].includes(info.status)).map(([name]) => name);
  const paused = snapshot.monitoring_status === "paused" && !active && !failed.length;
  return { status: paused ? "paused" : age > window || failed.length || (snapshot.monitoring_status === "paused" && active) ? "stale" : "current", age_seconds: age, window_seconds: window, failed_sources: failed };
}
function publicSnapshot(snapshot) {
  if (!snapshot) return { schema_version: 1, status: "unavailable", freshness: freshness(null), votes: [], events: [] };
  return { ...snapshot, votes: snapshot.votes.map(publicVote), freshness: freshness(snapshot) };
}
function recordFor(vote, snapshot) {
  const events = snapshot.events.filter(e => e.vote_key === vote.key);
  return { vote, events, archived_at: snapshot.published_at };
}
async function putSnapshot(request, env) {
  if (!env.PUBLISH_TOKEN) return error("Publisher is not configured", 503);
  if (request.headers.get("Authorization") !== `Bearer ${env.PUBLISH_TOKEN}`) return error("Unauthorized", 401);
  if (Number(request.headers.get("Content-Length") || 0) > MAX_BODY_BYTES) return error("Snapshot too large", 413);
  const raw = await request.text();
  if (new TextEncoder().encode(raw).length > MAX_BODY_BYTES) return error("Snapshot too large", 413);
  let incoming;
  try { incoming = JSON.parse(raw); } catch { return error("Invalid JSON"); }
  const problem = validateSnapshot(incoming);
  if (problem) return error(problem);
  const previous = await getSnapshot(env.DB);
  if (previous && dateMs(incoming.published_at) <= dateMs(previous.published_at)) return error("Older or duplicate publication", 409);
  const oldVotes = new Map((previous?.votes || []).map(v => [v.key, v]));
  const oldEvents = previous?.events || [];
  const statements = [env.DB.prepare("INSERT INTO live_snapshot(id,published_at,payload) VALUES(1,?,?) ON CONFLICT(id) DO UPDATE SET published_at=excluded.published_at,payload=excluded.payload").bind(incoming.published_at, raw)];
  for (const vote of incoming.votes) {
    if (vote.status !== "final") continue;
    const currentRecord = recordFor(vote, incoming);
    const previousRecord = oldVotes.has(vote.key) ? { vote: oldVotes.get(vote.key), events: oldEvents.filter(e => e.vote_key === vote.key) } : null;
    if (previousRecord && JSON.stringify(previousRecord.vote) === JSON.stringify(currentRecord.vote) && JSON.stringify(previousRecord.events) === JSON.stringify(currentRecord.events)) continue;
    statements.push(env.DB.prepare("INSERT INTO vote_history(vote_key,updated_at,chamber,measure,description,payload,vote_date) VALUES(?,?,?,?,?,?,?) ON CONFLICT(vote_key) DO UPDATE SET updated_at=excluded.updated_at,chamber=excluded.chamber,measure=excluded.measure,description=excluded.description,payload=excluded.payload,vote_date=excluded.vote_date")
      .bind(vote.key, incoming.published_at, vote.chamber, vote.measure, vote.description || "", JSON.stringify(currentRecord), voteDate(vote)));
  }
  await env.DB.batch(statements);
  return json({ ok: true, published_at: incoming.published_at, archived_votes_changed: statements.length - 1 });
}
async function voteTimeline(db, snapshot, args) {
  const key = args?.vote_key;
  if (typeof key !== "string" || key.length > 100) return { error: "vote_key is required" };
  const liveVote = snapshot?.votes.find(v => v.key === key);
  const stored = liveVote ? null : await db.prepare("SELECT payload FROM vote_history WHERE vote_key = ?").bind(key).first();
  const record = liveVote ? recordFor(liveVote, snapshot) : stored ? JSON.parse(stored.payload) : null;
  if (!record) return { vote_key: key, found: false, events: [], next_cursor: null };
  const all = [...record.events].sort((a, b) => dateMs(a.occurred_at || a.time) - dateMs(b.occurred_at || b.time));
  const cursor = Math.max(0, Number.isInteger(args.cursor) ? args.cursor : 0);
  const limit = bounded(args.limit, 50, 100);
  return { vote_key: key, found: true, vote: record.vote, events: all.slice(cursor, cursor + limit), next_cursor: cursor + limit < all.length ? cursor + limit : null, freshness: freshness(snapshot) };
}
async function searchVotes(db, args) {
  const query = typeof args?.query === "string" ? args.query.trim() : "";
  if (!query || query.length > 100) return { error: "query must be 1–100 characters" };
  const limit = bounded(args.limit, 10, 20);
  const cursor = Math.max(0, Number.isInteger(args.cursor) ? args.cursor : 0);
  const pattern = `%${query.toUpperCase().replace(/[\\%_]/g, "\\$&")}%`;
  let sql = "SELECT payload FROM vote_history WHERE (upper(measure) LIKE ? ESCAPE '\\' OR upper(description) LIKE ? ESCAPE '\\')";
  const bindings = [pattern, pattern];
  if (args.chamber === "House" || args.chamber === "Senate") { sql += " AND chamber = ?"; bindings.push(args.chamber); }
  sql += " ORDER BY updated_at DESC LIMIT ? OFFSET ?";
  const rows = await db.prepare(sql).bind(...bindings, limit + 1, cursor).all();
  const records = rows.results.slice(0, limit).map(r => JSON.parse(r.payload));
  return { query, results: records.map(r => ({ ...r.vote, timeline_event_count: r.events.length })), next_cursor: rows.results.length > limit ? cursor + limit : null };
}
async function allHistoryPages(db, where, bindings) {
  const records = [];
  const pageSize = 100;
  for (let offset = 0; ; offset += pageSize) {
    const rows = await db.prepare(`SELECT payload FROM vote_history WHERE ${where} ORDER BY vote_key LIMIT ? OFFSET ?`).bind(...bindings, pageSize, offset).all();
    records.push(...rows.results.map(row => JSON.parse(row.payload)));
    if (rows.results.length < pageSize) break;
  }
  return records;
}
async function watchVotes(db, snapshot, args) {
  const day = args?.date ?? easternDay(Date.now());
  if (!validDay(day)) return { error: "date must be a valid YYYY-MM-DD vote date" };
  if (args?.chamber !== undefined && !["House", "Senate"].includes(args.chamber)) return { error: "chamber must be House or Senate" };
  const today = day === easternDay(Date.now());
  const history = [
    ...await allHistoryPages(db, "vote_date = ?", [day]),
    ...await allHistoryPages(db, "vote_date IS NULL", []),
  ];
  const byKey = new Map();
  for (const record of history) if (record?.vote?.key) byKey.set(record.vote.key, record);
  for (const vote of snapshot?.votes || []) byKey.set(vote.key, recordFor(vote, snapshot));
  let missingDates = 0;
  const records = [];
  for (const record of byKey.values()) {
    const vote = record.vote;
    const actualDay = voteDate(vote);
    if (!actualDay) { missingDates++; continue; }
    if (actualDay !== day || (args.chamber && vote.chamber !== args.chamber)) continue;
    records.push({ ...publicVote(vote), vote_date: actualDay,
      events: (record.events || []).slice(-8) });
  }
  records.sort((a, b) => (a.chamber === b.chamber ? (Number(b.roll_number || 0) - Number(a.roll_number || 0)) : a.chamber === "House" ? -1 : 1));
  const sources = Object.fromEntries(Object.entries(snapshot?.source_status || {}).filter(([name]) => !args.chamber || name.startsWith(args.chamber)));
  const fresh = freshness(snapshot);
  const failed = Object.entries(sources).filter(([, info]) => !["connected", "paused"].includes(info.status)).map(([name]) => name);
  const expected = args.chamber === "House" ? ["House Clerk"] : args.chamber === "Senate" ? ["Senate roll calls", "Senate webcast"] : ["House Clerk", "Senate roll calls", "Senate webcast"];
  const missingSources = expected.filter(name => !sources[name]);
  const updatesDelayed = today && fresh.status === "stale";
  const incomplete = !snapshot || missingDates > 0 || (today && (failed.length > 0 || missingSources.length > 0 ||
    (updatesDelayed && (!records.length || records.some(v => v.status === "live")))));
  const status = !snapshot && !records.length ? "unavailable" : incomplete ? "incomplete" : records.some(v => v.status === "live") ? "active" : records.length ? "available" : today ? "no_votes" : "unknown";
  return { schema_version: 1, date: day, chamber: args.chamber || null, status, votes: records,
    vote_count: records.length, missing_vote_dates: missingDates, freshness: fresh,
    source_status: sources, missing_sources: missingSources, published_at: snapshot?.published_at || null,
    monitoring_status: snapshot?.monitoring_status || "unknown",
    updates_delayed: updatesDelayed,
    coverage: status === "unknown" ? "No archived votes found; historical coverage is not guaranteed" : incomplete ? "Some sources or vote dates are unavailable" : !today ? "Historical archive coverage is unverified" : updatesDelayed ? "Observed final votes; live updates delayed" : "Observed votes",
    complete_page: true };
}
function rpcError(id, code, message) { return json({ jsonrpc: "2.0", id, error: { code, message } }); }
function toolResult(value) { return { content: [{ type: "text", text: JSON.stringify(value) }], structuredContent: value, isError: Boolean(value?.error) }; }
async function mcp(request, env) {
  const origin = request.headers.get("Origin");
  const self = new URL(request.url).origin;
  const allowed = new Set((env.ALLOWED_ORIGINS || "").split(",").map(x => x.trim()).filter(Boolean));
  allowed.add(self);
  if (origin && !allowed.has(origin)) return error("Origin not allowed", 403);
  if (request.method === "OPTIONS") return new Response(null, { status: 204, headers: {
    "Access-Control-Allow-Methods": "POST, OPTIONS",
    "Access-Control-Allow-Headers": "Content-Type, Accept, MCP-Protocol-Version, MCP-Session-Id, Last-Event-ID",
    "Access-Control-Max-Age": "600"
  } });
  if (request.method === "GET" || request.method === "DELETE") return new Response(null, { status: 405, headers: { Allow: "POST" } });
  if (request.method !== "POST") return new Response(null, { status: 405, headers: { Allow: "POST" } });
  const accept = request.headers.get("Accept") || "";
  if (!accept.includes("application/json") || !accept.includes("text/event-stream")) return error("Accept must include application/json and text/event-stream", 406);
  let body;
  try { body = await request.json(); } catch { return rpcError(null, -32700, "Invalid JSON"); }
  if (!body || body.jsonrpc !== "2.0" || typeof body.method !== "string") return rpcError(body?.id ?? null, -32600, "Invalid request");
  if (body.id === undefined) return new Response(null, { status: 202 });
  let result;
  if (body.method === "initialize") result = { protocolVersion: PROTOCOL_VERSION, capabilities: { tools: {}, resources: {}, extensions: { "io.modelcontextprotocol/ui": { mimeTypes: ["text/html;profile=mcp-app"] } } }, serverInfo: { name: "dev.congress-votes-mcp/congress-votes", version: "0.1.0" }, instructions: "Public congressional vote observations. Call watch_votes for all votes on a day and watch_vote for one vote. Compatible clients show an inline widget. Check freshness and source links; caption tallies are preliminary until official rolls publish." };
  else if (body.method === "ping") result = {};
  else if (body.method === "tools/list") result = { tools: TOOL_DEFS };
  else if (body.method === "resources/list") result = { resources: [{ uri: WIDGET_URI, name: "Congress Votes live watch", description: "Inline live House or Senate vote display", mimeType: "text/html;profile=mcp-app" }, { uri: DAILY_URI, name: "Congress Votes daily dashboard", description: "All observed votes for an Eastern date", mimeType: "text/html;profile=mcp-app" }] };
  else if (body.method === "resources/read") {
    if (![WIDGET_URI, DAILY_URI].includes(body.params?.uri)) return rpcError(body.id, -32002, "Resource not found");
    result = { contents: [{ uri: body.params.uri, mimeType: "text/html;profile=mcp-app", text: body.params.uri === DAILY_URI ? dailyHtml : widgetHtml,
      _meta: { ui: { domain: self, csp: { connectDomains: [self] } } } }] };
  }
  else if (body.method === "tools/call") {
    const args = body.params?.arguments || {};
    let value;
    let snapshot;
    try { snapshot = await getSnapshot(env.DB); }
    catch (e) {
      if (body.params?.name !== "watch_votes") throw e;
      result = toolResult({ schema_version: 1, date: args.date || easternDay(Date.now()), status: "unavailable", votes: [], vote_count: 0, error: "Vote data store unavailable", freshness: freshness(null), source_status: {} });
      return json({ jsonrpc: "2.0", id: body.id, result });
    }
    switch (body.params?.name) {
      case "watch_votes": {
        try { value = await watchVotes(env.DB, snapshot, args); }
        catch { value = { schema_version: 1, date: args.date || easternDay(Date.now()), status: "unavailable", votes: [], vote_count: 0, error: "Vote archive unavailable", freshness: freshness(snapshot), source_status: snapshot?.source_status || {} }; }
        break;
      }
      case "watch_vote": {
        const votes = (snapshot?.votes || []).filter(v => (!args.chamber || v.chamber === args.chamber) && (!args.vote_key || v.key === args.vote_key));
        const vote = votes.find(v => v.status === "live") || votes[0] || null;
        const archived = !vote && args.vote_key ? await env.DB.prepare("SELECT payload FROM vote_history WHERE vote_key = ?").bind(args.vote_key).first() : null;
        const record = archived ? JSON.parse(archived.payload) : null;
        if (record && args.chamber && record.vote.chamber !== args.chamber) return rpcError(body.id, -32602, "Vote does not match chamber");
        const selectedVote = vote ? publicVote(vote) : record?.vote ? publicVote(record.vote) : null;
        value = { schema_version: 1, status: selectedVote?.status === "live" ? "active" : "idle", votes: selectedVote ? [selectedVote] : [],
          events: vote ? (snapshot?.events || []).filter(e => e.vote_key === vote.key).slice(0, 20) : (record?.events || []).slice(0, 20),
          freshness: freshness(snapshot), source_status: snapshot?.source_status || {}, published_at: snapshot?.published_at || null };
        break;
      }
      case "get_live_vote": {
        const votes = (snapshot?.votes || []).filter(v => !args.chamber || v.chamber === args.chamber);
        const active = votes.find(v => v.status === "live") || null;
        const latest = active || votes[0] || null;
        value = { status: active ? "active" : "idle", vote: latest, freshness: freshness(snapshot), source_status: snapshot?.source_status || {}, published_at: snapshot?.published_at || null };
        break;
      }
      case "get_vote_timeline": value = await voteTimeline(env.DB, snapshot, args); break;
      case "search_past_votes": value = await searchVotes(env.DB, args); break;
      default: return rpcError(body.id, -32602, "Unknown tool");
    }
    result = toolResult(value);
  } else return rpcError(body.id, -32601, "Method not found");
  return json({ jsonrpc: "2.0", id: body.id, result });
}
function index(origin) {
  return { schema_version: 1, name: "Congress Votes", description: "Public congressional floor vote observations with source links and freshness.", endpoints: { latest: `${origin}/v1/latest.json`, daily_votes: `${origin}/v1/votes`, watch: `${origin}/watch`, mcp: `${origin}/mcp`, mcp_server_card: `${origin}/mcp/server-card`, archive_index: "https://raw.githubusercontent.com/spacecowboyian/congress-votes-mcp/main/data/index.json" }, freshness: { active_window_seconds: 30, idle_window_seconds: 120 } };
}
function card(origin) {
  return { "$schema": "https://static.modelcontextprotocol.io/schemas/v1/server-card.schema.json", name: "dev.congress-votes-mcp/congress-votes", title: "Congress Votes", description: "Current and historical congressional floor votes with source links and freshness.", version: "0.1.0", remotes: [{ type: "streamable-http", url: `${origin}/mcp`, supportedProtocolVersions: [PROTOCOL_VERSION] }], repository: { source: "github", url: "https://github.com/spacecowboyian/congress-votes-mcp" } };
}
function catalog(origin) {
  return { specVersion: "0.9", host: { displayName: "Congress Votes" }, entries: [{ identifier: "urn:air:congress-votes-mcp.workers.dev:congress-votes:mcp", type: "application/mcp-server-card+json", displayName: "Congress Votes MCP", description: "Read-only congressional vote observations and final results. A live watch page is available at /watch.", version: "0.1.0", url: `${origin}/mcp/server-card`, representativeQueries: ["Show all today's House and Senate votes.", "Watch the House vote as it happens.", "What is the latest observed House or Senate vote?", "How did this roll call change while it was open?", "Find final votes on H.R. 185."] }] };
}
export default {
  async fetch(request, env) {
    const url = new URL(request.url);
    try {
      if (url.pathname === "/v1/latest.json") {
        if (request.method === "PUT") return putSnapshot(request, env);
        if (request.method !== "GET") return new Response(null, { status: 405, headers: { Allow: "GET, PUT" } });
        return json(publicSnapshot(await getSnapshot(env.DB)), 200, { "Access-Control-Allow-Origin": "*" });
      }
      if (url.pathname === "/v1/votes" && request.method === "GET") {
        const args = { date: url.searchParams.get("date") || undefined, chamber: url.searchParams.get("chamber") || undefined };
        const data = await watchVotes(env.DB, await getSnapshot(env.DB), args);
        return json(data, data.error ? 400 : 200, { "Access-Control-Allow-Origin": "*" });
      }
      if (url.pathname === "/v1/index.json" && request.method === "GET") return json(index(url.origin));
      if (url.pathname === "/watch") {
        if (request.method !== "GET") return new Response(null, { status: 405, headers: { Allow: "GET" } });
        return new Response(watchHtml(), { headers: { "Content-Type": "text/html; charset=utf-8", "Cache-Control": "no-store" } });
      }
      if (url.pathname === "/mcp/server-card" && request.method === "GET") return json(card(url.origin), 200, { "Content-Type": "application/mcp-server-card+json" });
      if (["/.well-known/ai-catalog.json", "/.well-known/ard.json"].includes(url.pathname) && request.method === "GET") return json(catalog(url.origin), 200, { "Content-Type": "application/ai-catalog+json" });
      if (url.pathname === "/mcp") {
        const response = await mcp(request, env);
        const origin = request.headers.get("Origin");
        const allowed = new Set((env.ALLOWED_ORIGINS || "").split(",").map(x => x.trim()).filter(Boolean));
        allowed.add(url.origin);
        if (origin && allowed.has(origin)) {
          response.headers.set("Access-Control-Allow-Origin", origin);
          response.headers.set("Vary", "Origin");
        }
        return response;
      }
      return error("Not found", 404);
    } catch (e) { return error(`Server error: ${e.message}`, 500); }
  }
};
