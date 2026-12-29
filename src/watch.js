// Rules are intentionally narrow. An unrecognized question has no threshold marker.
export function isNonBinaryVote(vote) {
  const type = String(vote?.vote_type || "").toLowerCase().replace(/[_-]+/g, " ");
  if (/\b(candidate|quorum|speaker|election|nomination|selection)\b/.test(type)) return true;
  const totals = vote?.choice_totals;
  if (totals && typeof totals === "object" && !Array.isArray(totals)) {
    const binaryChoices = new Set(["yea", "yeas", "nay", "nays", "aye", "ayes", "no", "yes", "present", "not voting", "absent"]);
    const labels = Object.keys(totals).map(label => label.toLowerCase().trim().replace(/[_-]+/g, " "));
    if (labels.some(label => !binaryChoices.has(label))) return true;
  }
  return false;
}

export function countIfKnown(value) {
  if (value == null || value === "") return null;
  const count = Number(value);
  return Number.isFinite(count) ? count : null;
}

export function ruleForVote(vote) {
  if (isNonBinaryVote(vote)) return null;
  const question = String(vote?.question || "").toLowerCase();
  if (question.includes("overriding the veto") || question.includes("objections of the president")) {
    return { numerator: 2, denominator: 3, label: "Two thirds required" };
  }
  if (vote?.chamber === "House" && question.includes("suspend the rules")) {
    return { numerator: 2, denominator: 3, label: "Two thirds required" };
  }
  if (question === "on passage" || question.startsWith("on passage ")) {
    return { numerator: 1, denominator: 2, label: "Simple majority required" };
  }
  return null;
}

export function requiredYeas(rule, yeas, nays) {
  if (!rule) return null;
  const y = countIfKnown(yeas), n = countIfKnown(nays);
  if (y === null || n === null) return null;
  const voting = Math.max(0, y) + Math.max(0, n);
  if (!voting) return null;
  if (rule.numerator === 1 && rule.denominator === 2) return Math.floor(voting / 2) + 1;
  return Math.ceil(voting * rule.numerator / rule.denominator);
}

export function watchHtml() {
  return `<!doctype html>
<html lang="en"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width, initial-scale=1">
<title>Watch Congress vote</title>
<style>
  :root { color-scheme: light dark; font: 16px/1.45 system-ui, sans-serif; --ink: light-dark(#172235,#ecf2fa); --muted: light-dark(#52647a,#aab9c9); --panel: light-dark(#fff,#182332); --page: light-dark(#f3f6fa,#101923); --track: light-dark(#dbe4ee,#334354); --yea: light-dark(#1871c2,#69b8fa); --nay: light-dark(#bf5b32,#f49b76); --present: light-dark(#7d59b9,#bea2f2); }
  * { box-sizing: border-box; } [hidden] { display: none !important; } body { margin: 0; background: var(--page); color: var(--ink); }
  main { max-width: 740px; margin: 32px auto; padding: 0 16px; }
  .panel { background: var(--panel); border: 1px solid var(--track); border-radius: 18px; padding: clamp(18px,4vw,30px); }
  .top, .bottom { display: flex; justify-content: space-between; align-items: start; gap: 12px; flex-wrap: wrap; }
  h1 { font-size: clamp(1.35rem,4vw,1.8rem); line-height: 1.18; margin: 8px 0 4px; }
  .eyebrow { color: var(--muted); font-weight: 700; font-size: .75rem; letter-spacing: .1em; text-transform: uppercase; }
  .sub, .small { color: var(--muted); font-size: .86rem; }
  .switch { display: flex; gap: 6px; } .switch a { color: var(--ink); text-decoration: none; border: 1px solid var(--track); border-radius: 999px; padding: 5px 11px; font-size: .85rem; }
  .switch a[aria-current] { background: var(--ink); color: var(--panel); }
  .badge { font-size: .74rem; font-weight: 700; letter-spacing: .06em; text-transform: uppercase; margin-top: 12px; }
  .tallies { display: grid; grid-template-columns: repeat(3,1fr); gap: 12px; margin: 26px 0 20px; }
  .number { font-size: clamp(2.4rem,10vw,4.6rem); font-weight: 750; line-height: 1; font-variant-numeric: tabular-nums; }
  .yea { color: var(--yea); } .nay { color: var(--nay); } .present { color: var(--present); }
  .choices { margin: 20px 0; } .choice-list { display: flex; flex-wrap: wrap; gap: 8px 18px; font-weight: 700; font-variant-numeric: tabular-nums; }
  .choice-bar { display: flex; height: 22px; margin: 10px 0; border-radius: 999px; overflow: hidden; background: var(--track); }
  .choice-bar > div { flex-basis: 0; min-width: 0; } .choice-bar > div:nth-child(4n+1) { background: var(--yea); }
  .choice-bar > div:nth-child(4n+2) { background: var(--nay); } .choice-bar > div:nth-child(4n+3) { background: var(--present); }
  .choice-bar > div:nth-child(4n) { background: #8c6fc1; }
  .support-label { display: flex; justify-content: space-between; gap: 10px; flex-wrap: wrap; font-size: .86rem; margin-bottom: 8px; }
  .meter { position: relative; height: 22px; border-radius: 999px; background: var(--track); overflow: visible; }
  .fill { height: 100%; border-radius: 999px; background: var(--yea); transition: width .4s ease; }
  .marker { position: absolute; top: -5px; height: 32px; width: 3px; background: var(--ink); transform: translateX(-50%); display: none; }
  .bottom { margin-top: 18px; align-items: baseline; }
  .source { color: var(--muted); overflow-wrap: anywhere; } .source a { color: inherit; }
  .note { margin-top: 18px; font-size: .83rem; color: var(--muted); }
  @media (max-width: 420px) { main { margin: 16px auto; } .top { display: block; } .switch { margin-top: 16px; } }
</style></head><body><main><section class="panel">
  <div class="top"><div><div class="eyebrow">Congress Votes · floor vote</div><h1 id="title">Looking for a vote…</h1><div class="sub" id="subtitle"></div></div>
  <nav class="switch" aria-label="Chamber"><a href="?chamber=House" id="house-link">House</a><a href="?chamber=Senate" id="senate-link">Senate</a></nav></div>
  <div class="badge" id="state" aria-live="polite">Connecting</div>
  <div class="tallies" id="tallies" aria-label="Vote tally"><div><div class="number yea" id="yeas">—</div><div>Yea</div></div><div><div class="number nay" id="nays">—</div><div>Nay</div></div><div><div class="number present" id="present">—</div><div>Present</div></div></div>
  <div class="choices" id="choices" hidden><div class="choice-list" id="choice-list"></div><div class="choice-bar" id="choice-bar" role="img"></div></div>
  <div class="support-label"><strong id="threshold">Waiting for tally</strong><span id="support"></span></div>
  <div class="meter" role="img" id="meter" aria-label="Vote support"><div class="fill" id="fill"></div><div class="marker" id="marker"></div></div>
  <div class="bottom"><span class="small" id="time"></span><span class="small" id="freshness"></span></div>
  <div class="note" id="note">Recorded observations play through on load. Current data refreshes automatically.</div>
  <div class="source small" id="source"></div>
</section></main>
<script>
  const isNonBinaryVote = ${isNonBinaryVote.toString()};
  const countIfKnown = ${countIfKnown.toString()};
  const ruleForVote = ${ruleForVote.toString()};
  const requiredYeas = ${requiredYeas.toString()};
  const $ = id => document.getElementById(id);
  const chamber = new URLSearchParams(location.search).get('chamber');
  if (chamber === 'House' || chamber === 'Senate') $(chamber.toLowerCase() + '-link').setAttribute('aria-current', 'page');
  let currentKey = null, firstLoad = true, replayToken = 0, updating = false;
  const sleep = ms => new Promise(resolve => setTimeout(resolve, ms));
  function render(vote, snapshot, tally, replaying = false) {
    const choiceMode = isNonBinaryVote(vote);
    const y = countIfKnown(tally?.yeas ?? vote.yeas), n = countIfKnown(tally?.nays ?? vote.nays);
    const p = countIfKnown(replaying ? tally?.present : vote.present);
    $('title').textContent = vote.description || vote.measure || 'Floor vote';
    $('subtitle').textContent = [vote.chamber, vote.measure, vote.question].filter(Boolean).join(' · ');
    $('state').textContent = replaying ? 'Recorded observation' : vote.status === 'final' ? 'Final · ' + (vote.result || 'Vote complete') : 'Live observation';
    $('tallies').hidden = choiceMode;
    $('choices').hidden = !choiceMode;
    $('choice-list').replaceChildren(); $('choice-bar').replaceChildren();
    if (choiceMode) {
      const choices = Object.entries(vote.choice_totals || {});
      for (const [label, count] of choices) {
        const item = document.createElement('span'); item.textContent = label + ': ' + count; $('choice-list').append(item);
        if (count > 0) { const segment = document.createElement('div'); segment.style.flexGrow = String(count); $('choice-bar').append(segment); }
      }
      if (!choices.length) $('choice-list').textContent = 'No choice totals reported';
      $('choice-bar').setAttribute('aria-label', 'Recorded choices: ' + (choices.map(([label, count]) => label + ' ' + count).join(', ') || 'no choice totals reported'));
      $('threshold').textContent = (vote.vote_type || 'Non-binary') + ' vote · recorded choices';
      $('support').textContent = '';
      $('meter').hidden = true;
    } else {
      $('yeas').textContent = y ?? '—'; $('nays').textContent = n ?? '—'; $('present').textContent = p ?? '—';
      const rule = ruleForVote(vote), countsKnown = y !== null && n !== null;
      const needed = requiredYeas(rule, y, n), cast = countsKnown ? y + n : null;
      $('fill').style.width = cast > 0 ? (100 * y / cast) + '%' : '0%';
      $('support').textContent = cast ? Math.round(100 * y / cast) + '% yea among yea/nay votes' : '';
      $('threshold').textContent = rule ? (needed !== null ? needed + ' yea needed · ' + rule.label.toLowerCase() : countsKnown ? rule.label : rule.label + ' · tally incomplete') : 'Threshold not verified for this motion';
      $('marker').style.display = rule ? 'block' : 'none';
      if (rule) $('marker').style.left = (100 * rule.numerator / rule.denominator) + '%';
      $('meter').setAttribute('aria-label', !countsKnown ? 'Yea/nay tally incomplete; threshold not calculated' : cast ? y + ' yea and ' + n + ' nay; ' + (needed === null ? 'threshold pending' : needed + ' yea needed') : 'No yea or nay votes recorded');
      $('meter').hidden = !countsKnown;
    }
    $('time').textContent = vote.final_at || tally?.occurred_at || tally?.time || vote.updated_at || '';
    const fresh = snapshot.freshness || {};
    $('freshness').textContent = fresh.status === 'stale' ? 'Source stale · last checked ' + fresh.age_seconds + 's ago' : fresh.age_seconds != null ? 'Checked ' + fresh.age_seconds + 's ago' : 'Source unavailable';
    const source = vote.final_source || vote.tally_source || vote.source;
    $('source').replaceChildren();
    if (source && source.startsWith('https://')) { const a = document.createElement('a'); a.href = source; a.textContent = 'Official/source record'; a.target = '_blank'; a.rel = 'noopener'; $('source').append(a); }
    $('note').textContent = choiceMode ? replaying ? 'Recorded choices only; no outcome is predicted.' : 'Recorded choices only; no outcome is predicted.' : replaying ? 'Catching up through recorded observations; no votes are simulated.' : vote.status === 'final' ? 'Final official result. “Present” and “not voting” do not count as yea or nay.' : 'Observed tally; it may change or be corrected. The threshold uses yea and nay votes recorded so far.';
  }
  async function update() {
    if (updating) return;
    updating = true;
    try {
      const response = await fetch('/v1/latest.json', { cache: 'no-store' });
      if (!response.ok) throw new Error('HTTP ' + response.status);
      const snapshot = await response.json();
      const votes = (snapshot.votes || []).filter(v => !chamber || v.chamber === chamber);
      const vote = votes.find(v => v.status === 'live') || votes[0];
      if (!vote) { $('title').textContent = 'No vote available'; $('state').textContent = 'Idle'; $('freshness').textContent = ''; return; }
      const isNew = vote.key !== currentKey;
      currentKey = vote.key;
      const events = (snapshot.events || []).filter(e => e.vote_key === vote.key && Number.isFinite(e.yeas) && Number.isFinite(e.nays))
        .sort((a,b) => Date.parse(a.occurred_at || a.time || 0) - Date.parse(b.occurred_at || b.time || 0));
      const choiceMode = isNonBinaryVote(vote);
      if (!choiceMode && (firstLoad || isNew)) {
        firstLoad = false; const token = ++replayToken;
        if (events.length > 1) {
          for (const event of events) { if (token !== replayToken) return; render(vote, snapshot, event, true); await sleep(400); }
        }
      }
      render(vote, snapshot, vote);
    } catch (error) { $('freshness').textContent = 'Connection unavailable'; $('state').textContent = 'Waiting to reconnect'; }
    finally { updating = false; }
  }
  update(); setInterval(update, 5000);
</script></body></html>`;
}
