import test from "node:test";
import assert from "node:assert/strict";
import { readFile } from "node:fs/promises";
import { Script } from "node:vm";
import { ruleForVote, requiredYeas, watchHtml } from "../src/watch.js";
import worker from "../src/worker.js";
import { widgetHtml } from "../src/generated-widget.js";

test("House suspension threshold excludes Present and Not Voting", () => {
  const rule = ruleForVote({ chamber: "House", question: "On Motion to Suspend the Rules and Concur in the Senate Amendments" });
  assert.equal(requiredYeas(rule, 405, 7), 275);
  assert.equal(rule.numerator, 2);
  assert.equal(rule.denominator, 3);
});

test("veto override and ordinary passage use their respective rules", () => {
  assert.equal(requiredYeas(ruleForVote({ chamber: "Senate", question: "On Overriding the Veto H.R. 185" }), 98, 1), 66);
  assert.equal(requiredYeas(ruleForVote({ chamber: "Senate", question: "On Passage" }), 50, 49), 50);
});

test("unknown motions do not get a made-up threshold", () => {
  assert.equal(ruleForVote({ chamber: "Senate", question: "On the Motion to Concur" }), null);
  assert.equal(requiredYeas(null, 40, 20), null);
  const html = watchHtml();
  assert.match(html, /fetch\('\/v1\/latest\.json'/);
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
  const snapshot = { schema_version: 1, published_at: new Date().toISOString(), last_checked_at: new Date().toISOString(), active_votes: ["senate-test"], votes: [{ key: "senate-test", chamber: "Senate", status: "live", measure: "H.R. 185", yeas: 67, nays: 31, members: [{ name: "private" }] }], events: [{ vote_key: "senate-test", kind: "tally", text: "67–31" }], source_status: {} };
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
  assert.equal(result.structuredContent.votes[0].members, undefined);
  assert.match(result.content[0].text, /"yeas":67/);
  const latest = await worker.fetch(new Request("https://example.test/v1/latest.json"), env);
  assert.equal(latest.headers.get("access-control-allow-origin"), "*");
  const preflight = await worker.fetch(new Request("https://example.test/mcp", { method: "OPTIONS", headers: { Origin: "http://localhost:8080", "Access-Control-Request-Method": "POST" } }), { ...env, ALLOWED_ORIGINS: "http://localhost:8080" });
  assert.equal(preflight.status, 204);
  assert.equal(preflight.headers.get("access-control-allow-origin"), "http://localhost:8080");
});

test("local widget calls its MCP server instead of the public data endpoint", async () => {
  const html = await readFile(new URL("../congress_votes_local/widget.html", import.meta.url), "utf8");
  const scripts = [...html.matchAll(/<script>([\s\S]*?)<\/script>/g)];
  assert.equal(scripts.length, 1);
  assert.doesNotThrow(() => new Script(scripts[0][1]));
  assert.match(scripts[0][1], /poll_vote/);
  assert.doesNotMatch(scripts[0][1], /congress-votes-mcp\.workers\.dev/);
});
