import test from "node:test";
import assert from "node:assert/strict";
import { readFile } from "node:fs/promises";
import { Script } from "node:vm";
import { JSDOM } from "jsdom";
import { countIfKnown, isNonBinaryVote, ruleForVote, requiredYeas, watchHtml } from "../src/watch.js";
import { renderDaily } from "../ui/daily-view.js";
import worker from "../src/worker.js";
import { widgetHtml } from "../src/generated-widget.js";
import { dailyHtml } from "../src/generated-daily.js";

function mockEnv(snapshot, history = [], fail = false) {
  return { DB: { prepare(sql) { return { bind(...values) { this.values = values; return this; },
    async first() {
      if (fail) throw new Error("D1 unavailable");
      if (sql.includes("live_snapshot")) return snapshot ? { payload: JSON.stringify(snapshot) } : null;
      if (sql.includes("vote_history WHERE vote_key")) {
        const record = history.find(r => r.vote.key === this.values[0]);
        return record ? { payload: JSON.stringify({ vote: record.vote, events: record.events || [] }) } : null;
      }
      return null;
    },
    async all() {
      if (fail) throw new Error("D1 unavailable");
      const [filter, limit, offset] = sql.includes("vote_date = ?") ? this.values : [null, ...this.values];
      const rows = sql.includes("vote_date = ?") ? history.filter(r => r.vote_date === filter)
        : sql.includes("vote_date IS NULL") ? history.filter(r => r.vote_date == null) : [];
      return { results: rows.slice(offset, offset + limit).map(r => ({ payload: JSON.stringify({ vote: r.vote, events: r.events || [] }) })) };
    } }; } } };
}
async function rpc(env, method, params) {
  const response = await worker.fetch(new Request("https://example.test/mcp", { method: "POST", headers: { Accept: "application/json, text/event-stream", "Content-Type": "application/json" }, body: JSON.stringify({ jsonrpc: "2.0", id: 1, method, params }) }), env);
  assert.equal(response.status, 200);
  return (await response.json()).result;
}
function daySnapshot(votes = [], status = "connected") {
  return { schema_version: 1, published_at: new Date().toISOString(), last_checked_at: new Date().toISOString(), active_votes: votes.filter(v => v.status === "live").map(v => v.key), votes, events: [], source_status: { "House Clerk": { status }, "Senate roll calls": { status }, "Senate webcast": { status } } };
}
const vote = (key, chamber, time, status = "final", roll_number = 1) => ({ key, chamber, final_at: status === "final" ? time : undefined, started_at: status === "live" ? time : undefined, status, roll_number, measure: "H.R. 185", description: "Vote", question: "On Passage", yeas: 10, nays: 2 });

test("House suspension threshold excludes Present and Not Voting", () => {
  const rule = ruleForVote({ chamber: "House", question: "On Motion to Suspend the Rules and Concur in the Senate Amendments" });
  assert.equal(requiredYeas(rule, 405, 7), 275);
  assert.equal(rule.numerator, 2);
  assert.equal(rule.denominator, 3);
});

test("veto override and ordinary passage use their respective rules", () => {
  assert.equal(requiredYeas(ruleForVote({ chamber: "Senate", question: "On Overriding the Veto H.R. 185" }), 98, 1), 66);
  assert.equal(requiredYeas(ruleForVote({ chamber: "Senate", question: "On Passage" }), 50, 49), 50);
  assert.equal(ruleForVote({ chamber: "Senate", question: "On Passage", choice_totals: { Yea: 50, Nay: 49 } }).label, "Simple majority required");
});

test("Speaker choices override the generic YEA-AND-NAY type while binary choice totals remain binary", () => {
  const speaker = {
    chamber: "House", question: "On Passage", vote_type: "YEA-AND-NAY",
    choice_totals: { "Candidate A": 220, "Candidate B": 215 }
  };
  assert.equal(isNonBinaryVote(speaker), true);
  assert.equal(ruleForVote(speaker), null);
  const binary = { ...speaker, choice_totals: { Yea: 50, Nay: 49, Present: 1, "Not Voting": 2 } };
  assert.equal(isNonBinaryVote(binary), false);
  assert.equal(ruleForVote(binary).label, "Simple majority required");
});

test("missing yea/nay counts stay unknown and do not produce a required-yeas count", async () => {
  const rule = ruleForVote({ chamber: "House", question: "On Passage", vote_type: "YEA-AND-NAY" });
  assert.equal(countIfKnown(null), null);
  assert.equal(countIfKnown(undefined), null);
  assert.equal(countIfKnown(0), 0);
  assert.equal(requiredYeas(rule, null, 5), null);
  assert.equal(requiredYeas(rule, 5, undefined), null);

  const html = watchHtml();
  const dom = new JSDOM(html, {
    url: "https://example.test/watch",
    runScripts: "dangerously",
    beforeParse(window) {
      window.fetch = async () => ({
        ok: true,
        json: async () => ({
          votes: [{ key: "house-live", chamber: "House", status: "live", measure: "H.R. 1",
            question: "On Passage", vote_type: "YEA-AND-NAY", nays: 5 }],
          events: [], freshness: { status: "current", age_seconds: 1 }
        })
      });
      window.setInterval = () => 1;
    }
  });
  await new Promise(resolve => setTimeout(resolve, 0));
  assert.equal(dom.window.document.getElementById("yeas").textContent, "—");
  assert.equal(dom.window.document.getElementById("nays").textContent, "5");
  assert.match(dom.window.document.getElementById("threshold").textContent, /tally incomplete/);
  assert.equal(dom.window.document.getElementById("meter").hidden, true);
  dom.window.close();
});

test("unknown motions do not get a made-up threshold", () => {
  assert.equal(ruleForVote({ chamber: "Senate", question: "On the Motion to Concur" }), null);
  assert.equal(ruleForVote({ chamber: "House", question: "On Passage", vote_type: "QUORUM" }), null);
  assert.equal(ruleForVote({ chamber: "House", question: "On Passage", vote_type: "candidate" }), null);
  assert.equal(requiredYeas(null, 40, 20), null);
  const html = watchHtml();
  assert.match(html, /fetch\('\/v1\/latest\.json'/);
  assert.match(html, /Recorded choices only; no outcome is predicted/);
  assert.match(html, /\[hidden\]\s*\{\s*display:\s*none\s*!important/);
  assert.match(html, /\$\('support'\)\.textContent = ''/);
  assert.doesNotMatch(html, /Replay|\bPause\b|\bPlay\b/);
  assert.doesNotThrow(() => new Script(html.split("<script>")[1].split("</script>")[0]));
});

test("watch page is served and advertised by the endpoint directory", async () => {
  const page = await worker.fetch(new Request("https://example.test/watch"), {});
  assert.equal(page.status, 200);
  assert.match(page.headers.get("content-type"), /text\/html/);
  const directory = await worker.fetch(new Request("https://example.test/v1/index.json"), {});
  assert.equal((await directory.json()).endpoints.watch, "https://example.test/watch");
});

test("MCP watch tool exposes an inline app resource and a text fallback", async () => {
  const memberChoices = [{ name: "Rep Example", vote: "Yea" }];
  const snapshot = { schema_version: 1, published_at: new Date().toISOString(), last_checked_at: new Date().toISOString(), active_votes: ["senate-test"], votes: [{ key: "senate-test", chamber: "Senate", status: "live", measure: "H.R. 185", yeas: 67, nays: 31, members: memberChoices }], events: [{ vote_key: "senate-test", kind: "tally", text: "67–31" }], source_status: {} };
  const env = { DB: { prepare: () => ({ first: async () => ({ payload: JSON.stringify(snapshot) }) }) } };
  const rpc = async (method, params) => {
    const response = await worker.fetch(new Request("https://example.test/mcp", { method: "POST", headers: { Accept: "application/json, text/event-stream", "Content-Type": "application/json" }, body: JSON.stringify({ jsonrpc: "2.0", id: 1, method, params }) }), env);
    assert.equal(response.status, 200);
    return (await response.json()).result;
  };
  const tools = (await rpc("tools/list")).tools;
  const watch = tools.find(t => t.name === "watch_vote");
  assert.equal(watch._meta.ui.resourceUri, "ui://congress-votes/watch-v2.html");
  const resource = (await rpc("resources/read", { uri: watch._meta.ui.resourceUri })).contents[0];
  assert.equal(resource.mimeType, "text/html;profile=mcp-app");
  assert.match(resource.text, /Congress Votes live watch/);
  assert.equal(resource.text, widgetHtml);
  assert.doesNotMatch(resource.text, /__WIDGET_JS__/);
  const scripts = [...resource.text.matchAll(/<script>([\s\S]*?)<\/script>/g)];
  assert.equal(scripts.length, 1);
  assert.doesNotThrow(() => new Script(scripts[0][1]));
  assert.deepEqual(resource._meta.ui.csp.connectDomains, ["https://example.test"]);
  assert.equal(resource._meta.ui.domain, "https://example.test");
  const result = await rpc("tools/call", { name: "watch_vote", arguments: { chamber: "Senate" } });
  assert.equal(result.structuredContent.votes[0].yeas, 67);
  assert.deepEqual(result.structuredContent.votes[0].members, memberChoices);
  assert.match(result.content[0].text, /"yeas":67/);
  const latest = await worker.fetch(new Request("https://example.test/v1/latest.json"), env);
  assert.equal(latest.headers.get("access-control-allow-origin"), "*");
  const preflight = await worker.fetch(new Request("https://example.test/mcp", { method: "OPTIONS", headers: { Origin: "http://localhost:8080", "Access-Control-Request-Method": "POST" } }), { ...env, ALLOWED_ORIGINS: "http://localhost:8080" });
  assert.equal(preflight.status, 204);
  assert.equal(preflight.headers.get("access-control-allow-origin"), "http://localhost:8080");
});

test("non-binary choice totals validate and survive live, daily, single-watch, and archive reads", async () => {
  const choiceVote = {
    key: "house-candidate-17", chamber: "House", status: "final", roll_number: 17,
    measure: "H.R. 185", description: "Candidate selection", question: "On the nomination",
    vote_type: "candidate", choice_totals: { "Candidate A": 12, "Candidate B": 9, "Present": 1 },
    members: [{ name: "Rep Example", vote: "Candidate A" }],
    parties: { "Candidate A": "Independent" },
    yeas: 0, nays: 0,
    final_at: "2026-12-17T10:00:00-05:00"
  };
  const snapshot = daySnapshot([choiceVote]);
  const env = mockEnv(snapshot);
  const latest = await worker.fetch(new Request("https://example.test/v1/latest.json"), env);
  const latestVote = (await latest.json()).votes[0];
  assert.equal(latestVote.vote_type, "candidate");
  assert.deepEqual(latestVote.choice_totals, choiceVote.choice_totals);
  assert.deepEqual(latestVote.members, choiceVote.members);
  assert.deepEqual(latestVote.parties, choiceVote.parties);
  assert.equal(latestVote.yeas, 0);
  assert.equal(latestVote.nays, 0);

  const daily = (await rpc(env, "tools/call", { name: "watch_votes", arguments: { date: "2026-12-17" } })).structuredContent;
  assert.equal(daily.votes[0].vote_type, "candidate");
  assert.deepEqual(daily.votes[0].choice_totals, choiceVote.choice_totals);
  assert.deepEqual(daily.votes[0].members, choiceVote.members);
  assert.equal(daily.votes[0].yeas, 0);
  assert.equal(daily.votes[0].nays, 0);
  const single = (await rpc(env, "tools/call", { name: "watch_vote", arguments: { vote_key: choiceVote.key } })).structuredContent;
  assert.equal(single.votes[0].vote_type, "candidate");
  assert.deepEqual(single.votes[0].choice_totals, choiceVote.choice_totals);
  assert.deepEqual(single.votes[0].members, choiceVote.members);
  assert.equal(single.votes[0].yeas, 0);
  assert.equal(single.votes[0].nays, 0);
  const timeline = (await rpc(env, "tools/call", { name: "get_vote_timeline", arguments: { vote_key: choiceVote.key } })).structuredContent;
  assert.deepEqual(timeline.vote.members, choiceVote.members);

  const archived = mockEnv(daySnapshot(), [{ vote_date: "2026-12-17", vote: choiceVote, events: [] }]);
  const archivedSingle = (await rpc(archived, "tools/call", { name: "watch_vote", arguments: { vote_key: choiceVote.key } })).structuredContent;
  assert.equal(archivedSingle.votes[0].vote_type, "candidate");
  assert.deepEqual(archivedSingle.votes[0].choice_totals, choiceVote.choice_totals);
  assert.deepEqual(archivedSingle.votes[0].members, choiceVote.members);
  const searchEnv = {
    DB: {
      prepare(sql) {
        return { bind() { return this; },
          async first() { return sql.includes("live_snapshot") ? { payload: JSON.stringify(daySnapshot()) } : null; },
          async all() { return { results: [{ payload: JSON.stringify({ vote: choiceVote, events: [] }) }] }; }
        };
      }
    }
  };
  const searched = (await rpc(searchEnv, "tools/call", { name: "search_past_votes", arguments: { query: "Nomination" } })).structuredContent;
  assert.deepEqual(searched.results[0].members, choiceVote.members);
});

test("snapshot validation checks choice counts and accepts legacy binary fields on candidate/quorum votes", async () => {
  const stored = [];
  const env = {
    PUBLISH_TOKEN: "test-token",
    DB: {
      prepare() { return { bind() { return this; }, async first() { return null; } }; },
      async batch(statements) { stored.push(...statements); }
    }
  };
  const publish = voteRecord => worker.fetch(new Request("https://example.test/v1/latest.json", {
    method: "PUT", headers: { Authorization: ["Bearer", env.PUBLISH_TOKEN].join(" "), "Content-Type": "application/json" },
    body: JSON.stringify({ ...daySnapshot([voteRecord]), published_at: "2026-12-17T12:00:00Z" })
  }), env);
  const candidate = {
    key: "senate-candidate-1", chamber: "Senate", status: "final", measure: "Nomination",
    vote_type: "candidate", choice_totals: { "Candidate A": 4 }
  };
  assert.equal((await publish({ ...candidate, choice_totals: { "Candidate A": 1.5 } })).status, 400);
  assert.equal((await publish({ ...candidate, yeas: 4, nays: 2 })).status, 200);
  assert.equal((await publish(candidate)).status, 200);
  assert.equal((await publish({ ...candidate, key: "senate-quorum-1", vote_type: "QUORUM", yeas: 0, nays: 0 })).status, 200);
  assert.equal((await publish({ ...candidate, vote_type: "" })).status, 200);
  assert.equal(stored.length, 8);
});

test("local widget calls its MCP server instead of the public data endpoint", async () => {
  const html = await readFile(new URL("../congress_votes_local/widget.html", import.meta.url), "utf8");
  const scripts = [...html.matchAll(/<script>([\s\S]*?)<\/script>/g)];
  assert.equal(scripts.length, 1);
  assert.doesNotThrow(() => new Script(scripts[0][1]));
  assert.match(scripts[0][1], /poll_vote/);
  assert.doesNotMatch(scripts[0][1], /congress-votes-mcp\.workers\.dev/);
});

test("watch_votes metadata and one resource carry a complete multi-vote response", async () => {
  const votes = [vote("house-2026-379", "House", "2026-12-17T10:46:00-05:00", "final", 379), vote("house-2026-380", "House", "2026-12-17T10:55:00-05:00", "final", 380), vote("senate-119-2-316", "Senate", "2026-12-17T13:15:00-05:00", "final", 316)];
  const env = mockEnv(daySnapshot(votes));
  const tools = (await rpc(env, "tools/list")).tools;
  const descriptor = tools.find(t => t.name === "watch_votes");
  assert.match(descriptor.description, /all today's votes/);
  assert.equal(descriptor._meta.ui.resourceUri, "ui://congress-votes/daily-v1.html");
  assert.equal(descriptor._meta["openai/outputTemplate"], descriptor._meta.ui.resourceUri);
  const resource = (await rpc(env, "resources/read", { uri: descriptor._meta.ui.resourceUri })).contents[0];
  assert.equal(resource.mimeType, "text/html;profile=mcp-app");
  assert.equal(resource.text, dailyHtml);
  assert.deepEqual(resource._meta.ui.csp.connectDomains, ["https://example.test"]);
  assert.doesNotMatch(resource.text, /__DAILY_JS__/);
  const scripts = [...resource.text.matchAll(/<script>([\s\S]*?)<\/script>/g)];
  assert.equal(scripts.length, 1);
  assert.doesNotThrow(() => new Script(scripts[0][1]));
  const result = await rpc(env, "tools/call", { name: "watch_votes", arguments: { date: "2026-12-17" } });
  assert.deepEqual(result.structuredContent.votes.map(v => v.key), ["house-2026-380", "house-2026-379", "senate-119-2-316"]);
  assert.equal(result.structuredContent.vote_count, 3);
  assert.equal(JSON.parse(result.content[0].text).votes.length, 3);
  const dom = new JSDOM(await readFile(new URL("../ui/daily.html", import.meta.url), "utf8"));
  renderDaily(dom.window.document, result.structuredContent, "2026-12-17", "", new Set());
  assert.equal(dom.window.document.querySelectorAll(".vote-card").length, 3);
  dom.window.close();
});

test("watch_vote retrieves an older vote from the archive after live snapshot compaction", async () => {
  const old = vote("house-2026-379", "House", "2026-12-17T10:46:00-05:00", "final", 379);
  const env = mockEnv(daySnapshot([]), [{ vote_date: "2026-12-17", vote: old, events: [{ vote_key: old.key, kind: "official" }] }]);
  const result = (await rpc(env, "tools/call", { name: "watch_vote", arguments: { chamber: "House", vote_key: old.key } })).structuredContent;
  assert.equal(result.votes[0].key, old.key);
  assert.equal(result.events.length, 1);
});

test("watch_votes distinguishes no votes, incomplete sources, unavailable storage and unknown history", async () => {
  const today = new Intl.DateTimeFormat("en-CA", { timeZone: "America/New_York", year: "numeric", month: "2-digit", day: "2-digit" }).format(new Date());
  const call = (env, date) => rpc(env, "tools/call", { name: "watch_votes", arguments: { date } });
  assert.equal((await rpc(mockEnv(daySnapshot()), "tools/call", { name: "watch_votes", arguments: {} })).structuredContent.date, today);
  assert.equal((await call(mockEnv(daySnapshot()), today)).structuredContent.status, "no_votes");
  assert.equal((await call(mockEnv(daySnapshot([], "retrying")), today)).structuredContent.status, "incomplete");
  const noHouseSource = daySnapshot(); delete noHouseSource.source_status["House Clerk"];
  assert.equal((await call(mockEnv(noHouseSource), today)).structuredContent.status, "incomplete");
  assert.equal((await call(mockEnv(null, [], true), today)).structuredContent.status, "unavailable");
  assert.equal((await call(mockEnv(daySnapshot()), "2026-01-01")).structuredContent.status, "unknown");
  const one = vote("house-one", "House", `${today}T10:00:00-05:00`);
  assert.equal((await call(mockEnv(daySnapshot([one])), today)).structuredContent.vote_count, 1);
});

test("stale monitoring does not label observed final votes as missing data", async () => {
  const today = new Intl.DateTimeFormat("en-CA", { timeZone: "America/New_York", year: "numeric", month: "2-digit", day: "2-digit" }).format(new Date());
  const finalVote = vote("house-final", "House", `${today}T10:00:00-05:00`);
  const stale = daySnapshot([finalVote]);
  stale.last_checked_at = new Date(Date.now() - 3600_000).toISOString();
  const result = (await rpc(mockEnv(stale), "tools/call", { name: "watch_votes", arguments: { date: today } })).structuredContent;
  assert.equal(result.status, "available");
  assert.equal(result.updates_delayed, true);
  const dom = new JSDOM(await readFile(new URL("../ui/daily.html", import.meta.url), "utf8"));
  renderDaily(dom.window.document, result, today, "", new Set());
  assert.match(dom.window.document.getElementById("health").textContent, /1 vote · Updates delayed · Last source check 1h/);
  assert.doesNotMatch(dom.window.document.getElementById("health").textContent, /Data incomplete/);
  dom.window.close();
  const paused = (await rpc(mockEnv({ ...stale, monitoring_status: "paused" }), "tools/call", { name: "watch_votes", arguments: { date: today } })).structuredContent;
  assert.equal(paused.status, "available");
  assert.equal(paused.freshness.status, "paused");
  assert.equal(paused.updates_delayed, false);
  const pausedDom = new JSDOM(await readFile(new URL("../ui/daily.html", import.meta.url), "utf8"));
  renderDaily(pausedDom.window.document, paused, today, "", new Set());
  assert.match(pausedDom.window.document.getElementById("health").textContent, /Monitoring paused between sessions/);
  pausedDom.window.close();
  assert.equal((await rpc(mockEnv({ ...stale, votes: [] }), "tools/call", { name: "watch_votes", arguments: { date: today } })).structuredContent.status, "incomplete");
  const live = vote("house-live", "House", `${today}T10:00:00-05:00`, "live");
  assert.equal((await rpc(mockEnv({ ...stale, votes: [live], active_votes: [live.key] }), "tools/call", { name: "watch_votes", arguments: { date: today } })).structuredContent.status, "incomplete");
});

test("watch_votes pages history and selects Eastern vote dates, not ingestion dates", async () => {
  const history = [];
  for (let i = 1; i <= 205; i++) history.push({ vote_date: "2026-12-17", vote: vote(`house-${i}`, "House", "2026-12-17T10:00:00-05:00", "final", i) });
  history.push({ vote_date: null, vote: vote("senate-legacy", "Senate", "2026-12-17T13:00:00-05:00") });
  const boundary = vote("house-boundary", "House", "2026-12-17T00:30:00Z");
  const env = mockEnv(daySnapshot([boundary]), history);
  const result = (await rpc(env, "tools/call", { name: "watch_votes", arguments: { date: "2026-12-17" } })).structuredContent;
  assert.equal(result.vote_count, 206);
  assert.equal(result.complete_page, true);
  assert.equal(result.votes.some(v => v.key === "house-boundary"), false);
  const previous = (await rpc(env, "tools/call", { name: "watch_votes", arguments: { date: "2026-12-16", chamber: "House" } })).structuredContent;
  assert.deepEqual(previous.votes.map(v => v.key), ["house-boundary"]);
  assert.equal((await rpc(env, "tools/call", { name: "watch_votes", arguments: { date: "2026-12-18" } })).structuredContent.vote_count, 0);
});

test("watch_votes includes live and final votes and rejects invalid dates", async () => {
  const votes = [vote("house-final", "House", "2026-12-17T09:00:00-05:00"), vote("senate-live", "Senate", "2026-12-17T15:00:00-05:00", "live")];
  const env = mockEnv(daySnapshot(votes));
  const result = (await rpc(env, "tools/call", { name: "watch_votes", arguments: { date: "2026-12-17" } })).structuredContent;
  assert.deepEqual(result.votes.map(v => v.status), ["final", "live"]);
  assert.equal((await rpc(env, "tools/call", { name: "watch_votes", arguments: { date: "2026-02-30" } })).isError, true);
});

test("December 17 official roll regression excludes the prior day's ingested roll", async () => {
  const fixture = JSON.parse(await readFile(new URL("./fixtures/2026-12-17-rolls.json", import.meta.url), "utf8"));
  const result = (await rpc(mockEnv(daySnapshot(fixture.votes)), "tools/call", { name: "watch_votes", arguments: { date: "2026-12-17" } })).structuredContent;
  assert.deepEqual(result.votes.map(v => [v.key, v.yeas, v.nays]), [
    ["house-2026-380", 405, 7], ["house-2026-379", 415, 5], ["senate-119-2-316", 98, 1]
  ]);
  assert.equal(result.votes.every(v => fixture.verified_against.includes(v.final_source)), true);
});
