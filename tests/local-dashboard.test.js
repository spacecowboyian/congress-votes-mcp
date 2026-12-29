import test from "node:test";
import assert from "node:assert/strict";
import { readFileSync } from "node:fs";
import vm from "node:vm";

const script = readFileSync(new URL("../congress_votes_local/app.js", import.meta.url), "utf8");

function dashboard(vote) {
  const elements = new Map();
  const document = {
    getElementById(id) {
      if (!elements.has(id)) elements.set(id, {
        innerHTML: "", textContent: "", value: "", style: {}, classList: { toggle() {} },
        setAttribute() {}, addEventListener() {},
      });
      return elements.get(id);
    },
    querySelectorAll() { return []; },
  };
  const context = vm.createContext({ document, Intl, Date, Number, Object, String, Set, Map,
    setInterval() {}, fetch: async () => ({ ok: false, status: 503 }) });
  vm.runInContext(script, context);
  context.inputVote = { ...vote, final_at: new Date().toISOString(), status: "final", chamber: "House" };
  vm.runInContext("state = {votes: [inputVote]}; selectedKey = inputVote.key; renderVotes(); renderDialog();", context);
  return document;
}

test("local dashboard shows candidate totals without invented binary votes", () => {
  const doc = dashboard({ key: "house-2025-2", vote_type: "YEA-AND-NAY", yeas: 0, nays: 0,
    choice_totals: { "Johnson (LA)": 218, Jeffries: 215, Emmer: 1 } });
  for (const id of ["voteCards", "dialogStats"]) {
    const markup = doc.getElementById(id).innerHTML;
    assert.match(markup, /Johnson \(LA\)/);
    assert.match(markup, /218/);
    assert.doesNotMatch(markup, /AYE|NAY|>Aye<|>Nay</);
  }
});

test("local dashboard retains the normal binary tally", () => {
  const doc = dashboard({ key: "house-2025-3", yeas: 216, nays: 210, present: 0 });
  assert.match(doc.getElementById("voteCards").innerHTML, /AYE<strong>216<\/strong>/);
  assert.match(doc.getElementById("voteCards").innerHTML, /NAY<strong>210<\/strong>/);
});

test("local dashboard shows the quorum choice totals even with published zeroes", () => {
  const doc = dashboard({ key: "house-2025-1", vote_type: "QUORUM", yeas: 0, nays: 0,
    choice_totals: { Yea: 0, Nay: 0, Present: 433, "Not Voting": 2 } });
  assert.match(doc.getElementById("voteCards").innerHTML, /Present<strong>433<\/strong>/);
  assert.match(doc.getElementById("dialogStats").innerHTML, /Not Voting.*2/);
});
