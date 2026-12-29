import { isNonBinaryVote } from "../src/watch.js";

// DOM rendering is separate from the MCP bridge so it can be tested directly.
export function renderDaily(document, data, selectedDate, selectedChamber, expanded) {
  const $ = id => document.getElementById(id);
  let active = false;
  function node(tag, text, className) {
    const el = document.createElement(tag);
    if (text != null) el.textContent = String(text);
    if (className) el.className = className;
    return el;
  }
  function line(parent, ...children) { parent.append(...children); return parent; }
  function safeSource(vote) {
    const value = vote.final_source || vote.source;
    return typeof value === "string" && value.startsWith("https://") ? value : null;
  }
  function choiceTotals(vote) {
    if (isNonBinaryVote(vote)) {
      return vote.choice_totals && typeof vote.choice_totals === "object" && !Array.isArray(vote.choice_totals)
        ? Object.entries(vote.choice_totals) : [];
    }
    return null;
  }
  function rememberExpanded() {
    for (const details of document.querySelectorAll("details[data-key]")) {
      if (details.open) expanded.add(details.dataset.key);
      else expanded.delete(details.dataset.key);
    }
  }
  function voteCard(vote) {
    const card = node("article", null, "vote-card");
    const head = node("div", null, "card-head");
    line(head, node("strong", `Roll ${vote.roll_number ?? "—"} · ${vote.measure || "Measure pending"}`), node("span", vote.status === "live" ? "Live observation" : "Final", "badge"));
    if (vote.result) head.append(node("span", vote.result, "badge"));
    card.append(head, node("p", vote.description || "Description pending", "description"), node("p", vote.question || "Question pending", "question"));
    const choices = choiceTotals(vote);
    if (choices !== null) {
      const choiceList = node("div", null, "choice-totals");
      for (const [label, count] of choices) choiceList.append(node("span", `${label}: ${count}`));
      card.append(choiceList);
      const total = choices.reduce((sum, [, count]) => sum + count, 0);
      if (total > 0) {
        const bar = node("div", null, "vote-bar choice-bar");
        bar.setAttribute("role", "img");
        bar.setAttribute("aria-label", `Recorded choices: ${choices.map(([label, count]) => `${label} ${count}`).join(", ")}`);
        for (const [, count] of choices) {
          if (!count) continue;
          const segment = node("div", null, "vote-bar-choice");
          segment.style.flexGrow = String(count);
          bar.append(segment);
        }
        card.append(bar);
      }
      if (!choices.length) card.append(node("div", "No choice totals reported", "meta"));
    } else {
      const tally = node("div", null, "tally");
      line(tally, node("span", `${vote.yeas ?? "—"} yea`, "yea"), node("span", `${vote.nays ?? "—"} nay`, "nay"), node("span", `${vote.present ?? "—"} present`));
      card.append(tally);
      const counts = [vote.yeas, vote.nays, vote.present].map(value =>
        value == null || !Number.isFinite(Number(value)) || Number(value) < 0 ? 0 : Number(value));
      const total = counts.reduce((sum, count) => sum + count, 0);
      if (total > 0) {
        const bar = node("div", null, "vote-bar");
        bar.setAttribute("role", "img");
        bar.setAttribute("aria-label", `Recorded vote share: ${counts[0]} yea, ${counts[1]} nay, ${counts[2]} present`);
        for (const [index, kind] of ["yea", "nay", "present"].entries()) {
          if (!counts[index]) continue;
          const segment = node("div", null, `vote-bar-${kind}`);
          segment.style.flexGrow = String(counts[index]);
          bar.append(segment);
        }
        card.append(bar);
      }
    }
    const source = safeSource(vote);
    if (source) { const a = node("a", vote.status === "final" ? "Official source" : "Live source (preliminary)"); a.href = source; a.target = "_blank"; a.rel = "noopener"; card.append(a); }
    else card.append(node("div", "Official source pending", "meta"));
    const details = node("details"); details.dataset.key = vote.key; details.open = expanded.has(vote.key);
    details.append(node("summary", "Details"));
    details.append(node("div", `Vote date: ${vote.vote_date} · ${vote.key}`, "meta"));
    if (vote.final_at || vote.started_at) details.append(node("div", `Time: ${vote.final_at || vote.started_at}`, "meta"));
    if (vote.events?.length) {
      const list = node("ul");
      for (const event of vote.events) list.append(node("li", `${event.occurred_at || event.time || ""} · ${event.text || event.kind}`));
      details.append(list);
    }
    details.addEventListener("toggle", () => { if (details.open) expanded.add(vote.key); else expanded.delete(vote.key); });
    card.append(details);
    return card;
  }
  function render() {
    if (!data || !Array.isArray(data.votes) || data.date !== selectedDate || (data.chamber || "") !== selectedChamber) return;
    rememberExpanded();
    active = data.votes.some(v => v.status === "live");
    const health = $("health");
    const failed = Object.entries(data.source_status || {}).filter(([, s]) => !["connected", "paused"].includes(s.status)).map(([name, s]) => `${name}: ${s.status}`);
    const freshness = data.freshness || {};
    const age = freshness.age_seconds == null ? "Source freshness unknown" :
      `Last source check ${freshness.age_seconds < 60 ? `${freshness.age_seconds}s` : freshness.age_seconds < 3600 ? `${Math.floor(freshness.age_seconds / 60)}m` : `${Math.floor(freshness.age_seconds / 3600)}h ${Math.floor(freshness.age_seconds % 3600 / 60)}m`} ago`;
    const state = data.status === "unavailable" ? "Data unavailable" : data.status === "incomplete" ? "Data incomplete" : data.status === "unknown" ? "No archived votes found; coverage unconfirmed" : data.status === "no_votes" ? "No votes observed" : `${data.vote_count} vote${data.vote_count === 1 ? "" : "s"}`;
    health.textContent = [state, freshness.status === "paused" ? "Monitoring paused between sessions" : data.updates_delayed ? "Updates delayed" : "", age, ...failed, ...(data.missing_sources || []).map(name => `${name}: unavailable`), data.coverage === "Historical archive coverage is unverified" ? data.coverage : "", data.error || ""].filter(Boolean).join(" · ");
    health.classList.toggle("warn", ["unavailable", "incomplete", "unknown"].includes(data.status) || data.updates_delayed || failed.length > 0);
    const groups = $("groups"); groups.replaceChildren();
    if (!data.votes.length) { groups.append(node("p", data.coverage || state, "empty")); return; }
    for (const chamber of ["House", "Senate"]) {
      if (selectedChamber && selectedChamber !== chamber) continue;
      const section = node("section");
      const votes = data.votes.filter(v => v.chamber === chamber);
      section.append(node("h2", `${chamber} · ${votes.length}`));
      if (votes.length) section.append(...votes.map(voteCard));
      else section.append(node("p", "No votes observed in this chamber.", "meta"));
      groups.append(section);
    }
  }
  render();
  return active;
}
