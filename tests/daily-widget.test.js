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
  const three = [vote("house-379", "House", 379), vote("house-380", "House", 380), vote("senate-316", "Senate", 316)];
  assert.equal(renderDaily(document, snapshot(three), date, "", expanded), false);
  assert.equal(document.querySelectorAll(".vote-card").length, 3);
  assert.deepEqual([...document.querySelectorAll("h2")].map(x => x.textContent), ["House · 2", "Senate · 1"]);
  assert.equal(document.querySelectorAll(".vote-card a[href^='https://']").length, 3);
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
  assert.equal(document.getElementById("date").value, date);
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
