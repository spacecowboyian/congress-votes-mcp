import test from "node:test";
import assert from "node:assert/strict";
import { readFile } from "node:fs/promises";
import { JSDOM } from "jsdom";
import { renderDaily } from "../ui/daily-view.js";

const html = await readFile(new URL("../ui/daily.html", import.meta.url), "utf8");
const date = "2026-12-17";
const vote = (key, chamber, roll, status = "final") => ({ key, chamber, roll_number: roll, vote_date: date,
  measure: "H.R. 185", description: "Epstein Files Transparency Act II", question: "On overriding the veto",
  yeas: 415, nays: 5, present: 0, status, result: status === "final" ? "Passed" : null,
  final_source: status === "final" ? "https://clerk.house.gov/evs/2026/roll379.xml" : null });
const snapshot = votes => ({ date, chamber: null, status: "available", vote_count: votes.length, votes,
  freshness: { status: "current", age_seconds: 2 }, source_status: { "House Clerk": { status: "connected" } } });

test("one daily widget renders House and Senate cards from one complete tool result", () => {
  const dom = new JSDOM(html);
  const { document } = dom.window;
  document.getElementById("date").value = date;
  const expanded = new Set();
  const three = [
    { ...vote("house-379", "House", 379), choice_totals: { Yea: 415, Nay: 5, Present: 0 } },
    vote("house-380", "House", 380), vote("senate-316", "Senate", 316)
  ];
  assert.equal(renderDaily(document, snapshot(three), date, "", expanded), false);
  assert.equal(document.querySelectorAll(".vote-card").length, 3);
  assert.deepEqual([...document.querySelectorAll("h2")].map(x => x.textContent), ["House · 2", "Senate · 1"]);
  assert.equal(document.querySelectorAll(".vote-card a[href^='https://']").length, 3);
  assert.equal(document.querySelectorAll(".vote-card .vote-bar").length, 3);
  assert.equal(document.querySelector(".vote-bar").getAttribute("aria-label"), "Recorded vote share: 415 yea, 5 nay, 0 present");
  assert.deepEqual([...document.querySelector(".vote-bar").children].map(x => x.style.flexGrow), ["415", "5"]);
  assert.match(document.querySelector(".vote-card").textContent, /Roll 379.*H.R. 185/);
  assert.match(document.querySelector(".vote-card").textContent, /On overriding the veto/);
  dom.window.close();
});

test("refresh adds new votes and changes active tallies without collapsing details or resetting date", () => {
  const dom = new JSDOM(html);
  const { document } = dom.window;
  document.getElementById("date").value = date;
  const expanded = new Set();
  const first = vote("house-379", "House", 379, "live");
  assert.equal(renderDaily(document, snapshot([first]), date, "", expanded), true);
  document.querySelector("details").open = true;
  const changed = { ...first, yeas: 416 };
  renderDaily(document, snapshot([changed, vote("senate-316", "Senate", 316)]), date, "", expanded);
  assert.equal(document.querySelectorAll(".vote-card").length, 2);
  assert.equal(document.querySelector("details[data-key='house-379']").open, true);
  assert.match(document.querySelector(".vote-card").textContent, /416 yea/);
  assert.equal(document.querySelector(".vote-bar-yea").style.flexGrow, "416");
  assert.equal(document.getElementById("date").value, date);
  dom.window.close();
});

test("daily bar includes present votes and omits a chart when no tally exists", () => {
  const dom = new JSDOM(html);
  const { document } = dom.window;
  renderDaily(document, snapshot([{ ...vote("house-380", "House", 380), yeas: 405, nays: 7, present: 1 }]), date, "", new Set());
  assert.deepEqual([...document.querySelectorAll(".vote-bar > div")].map(x => x.style.flexGrow), ["405", "7", "1"]);
  assert.equal(document.querySelector(".vote-bar").getAttribute("aria-label"), "Recorded vote share: 405 yea, 7 nay, 1 present");
  renderDaily(document, snapshot([{ ...vote("house-380", "House", 380), yeas: null, nays: null, present: null }]), date, "", new Set());
  assert.equal(document.querySelector(".vote-bar"), null);
  dom.window.close();
});

test("candidate and quorum cards show recorded choice labels without yes/no tallies", () => {
  const dom = new JSDOM(html);
  const { document } = dom.window;
  const candidate = {
    ...vote("house-quorum", "House", 380), vote_type: "QUORUM", yeas: 0, nays: 0,
    present: 433, choice_totals: { Present: 433, "Not Voting": 2 }
  };
  renderDaily(document, snapshot([candidate]), date, "", new Set());
  const card = document.querySelector(".vote-card");
  assert.match(card.textContent, /Present: 433/);
  assert.match(card.textContent, /Not Voting: 2/);
  assert.doesNotMatch(card.textContent, /\b0 yea\b|\b0 nay\b/);
  assert.equal(card.querySelector(".tally"), null);
  assert.equal(card.querySelector(".vote-bar").getAttribute("aria-label"), "Recorded choices: Present 433, Not Voting 2");
  dom.window.close();
});

test("official Speaker ballots and intervening ordinary roll remain distinct in the daily widget", async () => {
  const dom = new JSDOM(html);
  const { document, DOMParser } = dom.window;
  const rolls = [];
  for (const number of [18, 19, 20]) {
    const xml = await readFile(new URL(`./fixtures/clerk-2023-roll0${number}.xml`, import.meta.url), "utf8");
    const source = new DOMParser().parseFromString(xml, "text/xml");
    const text = selector => source.querySelector(selector)?.textContent || "";
    const candidates = [...source.querySelectorAll("totals-by-candidate")];
    const totals = candidates.length
      ? Object.fromEntries(candidates.map(node => [node.querySelector("candidate").textContent, Number(node.querySelector("candidate-total").textContent)]))
      : Object.fromEntries([["Yea", "yea-total"], ["Nay", "nay-total"], ["Present", "present-total"], ["Not Voting", "not-voting-total"]]
        .map(([label, tag]) => [label, Number(text(`totals-by-vote > ${tag}`))]));
    rolls.push({
      key: `house-2023-${number}`, chamber: "House", roll_number: number, status: "final",
      vote_type: text("vote-type"), question: text("vote-question"), result: text("vote-result"),
      choice_totals: totals, final_source: `https://clerk.house.gov/evs/2023/roll0${number}.xml`,
      ...(candidates.length ? {} : { yeas: totals.Yea, nays: totals.Nay, present: totals.Present }),
    });
  }
  renderDaily(document, snapshot(rolls), date, "", new Set());
  const cards = [...document.querySelectorAll(".vote-card")];
  assert.equal(cards.length, 3);
  assert.match(cards[0].textContent, /Roll 18/);
  assert.match(cards[0].textContent, /McCarthy: 216/);
  assert.match(cards[0].textContent, /Jordan: 2/);
  assert.match(cards[1].textContent, /Roll 19/);
  assert.match(cards[1].textContent, /155 yea.*279 nay/);
  assert.match(cards[1].textContent, /Failed/);
  assert.match(cards[2].textContent, /Roll 20/);
  assert.match(cards[2].textContent, /Present: 6/);
  assert.doesNotMatch(cards[0].textContent + cards[2].textContent, /elected/i);
  dom.window.close();
});

test("widget shows source failures and keeps an incomplete empty day distinct from no votes", () => {
  const dom = new JSDOM(html);
  const { document } = dom.window;
  const incomplete = { ...snapshot([]), status: "incomplete", source_status: { "Senate webcast": { status: "retrying" } }, coverage: "Some sources are unavailable" };
  renderDaily(document, incomplete, date, "", new Set());
  assert.match(document.getElementById("health").textContent, /Data incomplete.*Senate webcast: retrying/);
  assert.match(document.querySelector(".empty").textContent, /Some sources are unavailable/);
  renderDaily(document, { ...snapshot([]), status: "no_votes", coverage: "Observed votes" }, date, "", new Set());
  assert.match(document.getElementById("health").textContent, /No votes observed/);
  dom.window.close();
});
