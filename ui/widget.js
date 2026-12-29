import { App } from "@modelcontextprotocol/ext-apps";
import { countIfKnown, isNonBinaryVote, ruleForVote, requiredYeas } from "../src/watch.js";

const API = "https://congress-votes-mcp.congress-votes-mcp.workers.dev/v1/latest.json";
const app = new App({ name: "Congress Votes live watch", version: "0.1.0" });
const element = id => document.getElementById(id);
let chamber = null;
let voteKey = null;
let active = false;
let timer = null;
let polling = false;

function formatTime(value) {
  const date = new Date(value || "");
  return Number.isFinite(date.getTime()) ? date.toLocaleTimeString([], { hour: "numeric", minute: "2-digit", second: "2-digit" }) : "";
}

function chooseVote(snapshot) {
  const votes = (snapshot.votes || []).filter(v => (!chamber || v.chamber === chamber) && (!voteKey || v.key === voteKey));
  return votes.find(v => v.status === "live") || votes[0] || null;
}

function render(snapshot) {
  if (!snapshot || !Array.isArray(snapshot.votes)) return;
  const vote = chooseVote(snapshot);
  if (!vote) {
    element("title").textContent = "No vote available";
    element("status").textContent = "Idle";
    element("freshness").textContent = snapshot.freshness?.status || "Unavailable";
    document.querySelector(".totals").hidden = false;
    element("choices").hidden = true;
    return;
  }
  active = vote.status === "live";
  const choiceMode = isNonBinaryVote(vote);
  const y = countIfKnown(vote.yeas), n = countIfKnown(vote.nays);
  const countsKnown = y !== null && n !== null;
  const cast = countsKnown ? y + n : null;
  const rule = ruleForVote(vote), required = requiredYeas(rule, y, n);
  element("title").textContent = vote.description || vote.measure || "Floor vote";
  element("subtitle").textContent = [vote.chamber, vote.measure, vote.question].filter(Boolean).join(" · ");
  element("status").textContent = active ? "Live observation" : "Final · " + (vote.result || "Vote complete");
  document.querySelector(".totals").hidden = choiceMode;
  element("choices").hidden = !choiceMode;
  element("choice-list").replaceChildren();
  element("choice-bar").replaceChildren();
  if (choiceMode) {
    const choices = Object.entries(vote.choice_totals || {});
    for (const [label, count] of choices) {
      const item = document.createElement("span");
      item.textContent = `${label}: ${count}`;
      element("choice-list").append(item);
      if (count > 0) {
        const segment = document.createElement("div");
        segment.style.flexGrow = String(count);
        element("choice-bar").append(segment);
      }
    }
    element("choice-list").textContent ||= "No choice totals reported";
    element("choice-bar").setAttribute("aria-label", `Recorded choices: ${choices.map(([label, count]) => `${label} ${count}`).join(", ") || "no choice totals reported"}`);
    element("threshold").textContent = `${vote.vote_type || "Non-binary"} vote · recorded choices`;
    element("meter").hidden = true;
    element("note").textContent = active ? "Observed choices may change. No outcome is predicted." : "Recorded choices from the published roll call. No outcome is predicted.";
  } else {
    element("yeas").textContent = y ?? "—";
    element("nays").textContent = n ?? "—";
    element("present").textContent = vote.present ?? "—";
    element("threshold").textContent = rule
      ? required != null ? `${required} yea needed · ${rule.label.toLowerCase()}` : countsKnown ? rule.label : `${rule.label} · tally incomplete`
      : "Threshold not verified for this motion";
    element("fill").style.width = cast > 0 ? `${100 * y / cast}%` : "0%";
    element("marker").style.display = rule ? "block" : "none";
    if (rule) element("marker").style.left = `${100 * rule.numerator / rule.denominator}%`;
    element("meter").setAttribute("aria-label", !countsKnown ? "Yea/nay tally incomplete; threshold not calculated"
      : `${y} yea and ${n} nay; ${required ?? "unknown"} yea needed`);
    element("meter").hidden = !countsKnown;
    element("note").textContent = active ? "Observed tally may change. Official result follows the roll call." : "Final result from the published roll call.";
  }
  element("time").textContent = formatTime(vote.final_at || vote.updated_at || snapshot.observed_at);
  const freshness = snapshot.freshness || {};
  element("freshness").textContent = freshness.status === "stale" ? `Source stale · checked ${freshness.age_seconds ?? "?"}s ago` : freshness.age_seconds != null ? `Checked ${freshness.age_seconds}s ago` : "Source unavailable";
  const source = vote.final_source || vote.source;
  element("source").replaceChildren();
  if (typeof source === "string" && source.startsWith("https://")) {
    const link = document.createElement("a"); link.href = source; link.textContent = "Source"; link.target = "_blank"; link.rel = "noopener"; element("source").append(link);
  }
  const events = (snapshot.events || []).filter(e => e.vote_key === vote.key)
    .sort((a, b) => Date.parse(b.occurred_at || b.time || 0) - Date.parse(a.occurred_at || a.time || 0))
    .slice(0, 6);
  element("events").replaceChildren();
  for (const event of events) {
    const item = document.createElement("li");
    item.textContent = `${formatTime(event.occurred_at || event.time)} · ${event.text || event.kind}`;
    element("events").append(item);
  }
}

app.ontoolinput = ({ arguments: input }) => {
  chamber = input?.chamber === "House" || input?.chamber === "Senate" ? input.chamber : null;
  voteKey = typeof input?.vote_key === "string" ? input.vote_key : null;
};
app.ontoolresult = result => render(result.structuredContent);

async function poll() {
  if (polling) return;
  polling = true;
  clearTimeout(timer);
  try {
    if (__LOCAL_MODE__) {
      const result = await app.callServerTool({ name: "poll_vote", arguments: { ...(chamber ? { chamber } : {}), ...(voteKey ? { vote_key: voteKey } : {}) } });
      if (!result.structuredContent) throw new Error("Missing local vote data");
      render(result.structuredContent);
    } else {
      const response = await fetch(API, { cache: "no-store" });
      if (!response.ok) throw new Error(`HTTP ${response.status}`);
      render(await response.json());
    }
  } catch {
    element("freshness").textContent = "Connection unavailable";
  } finally {
    polling = false;
    timer = setTimeout(poll, active && document.visibilityState !== "hidden" ? 5000 : 30000);
  }
}
app.connect().then(poll).catch(() => { element("status").textContent = "Connection unavailable"; });
document.addEventListener("visibilitychange", () => { if (document.visibilityState === "visible") poll(); });
