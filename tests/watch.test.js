import test from "node:test";
import assert from "node:assert/strict";
import { Script } from "node:vm";
import { ruleForVote, requiredYeas, watchHtml } from "../src/watch.js";
import worker from "../src/worker.js";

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
