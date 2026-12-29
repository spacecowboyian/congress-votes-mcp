const $ = id => document.getElementById(id);
const esc = value => String(value ?? '').replace(/[&<>"']/g, ch => ({'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;',"'":'&#39;'}[ch]));
let state = null;
let filter = 'all';
let newestFirst = true;
let selectedKey = null;
let lastSignature = '';
const easternDay = new Intl.DateTimeFormat('en-US', {timeZone:'America/New_York',year:'numeric',month:'2-digit',day:'2-digit'});

function clock() {
  $('clock').textContent = new Intl.DateTimeFormat('en-US', {hour:'numeric',minute:'2-digit',second:'2-digit',timeZone:'America/New_York',timeZoneName:'short'}).format(new Date());
}
clock(); setInterval(clock, 1000);

function sourceUrl(url) {
  return /^https:\/\//.test(url || '') ? url : '';
}
function timeLabel(iso) {
  if (!iso) return '';
  return new Intl.DateTimeFormat('en-US', {month:'short',day:'numeric',year:'numeric',hour:'numeric',minute:'2-digit',timeZone:'America/New_York',timeZoneName:'short'}).format(new Date(iso));
}
function ago(iso) {
  const sec = Math.max(0, Math.round((Date.now()-Date.parse(iso))/1000));
  if (sec < 60) return `${sec}s ago`;
  if (sec < 3600) return `${Math.floor(sec/60)}m ago`;
  return timeLabel(iso);
}
function countLabel(value) { return Number.isFinite(value) ? value : '—'; }
function specialChoices(vote) {
  if (!vote.choice_totals) return null;
  const choices = Object.entries(vote.choice_totals);
  const binary = new Set(['yea', 'yeas', 'nay', 'nays', 'aye', 'ayes', 'no', 'yes']);
  return /\b(candidate|quorum|speaker|election|nomination|selection)\b/i.test(vote.vote_type || '') ||
    (choices.length && !choices.some(([name]) => binary.has(name.trim().toLowerCase())))
    ? choices : null;
}
function measure(vote) { return vote?.measure || 'Floor vote'; }
function voteByKey(key) { return state?.votes?.find(v => v.key === key); }
function timestamp(iso) { const n = Date.parse(iso || ''); return Number.isFinite(n) ? n : 0; }
function todayKey() { return easternDay.format(new Date()); }
function isShownToday(iso) { return Boolean(timestamp(iso) && easternDay.format(new Date(iso)) === todayKey()); }
function voteTime(vote) { return vote.final_at || vote.started_at || vote.updated_at || vote.created; }
function eventTime(event) { return event.occurred_at || event.time; }
function sortByTime(a, b, getTime) {
  const difference = timestamp(getTime(b)) - timestamp(getTime(a));
  return newestFirst ? difference : -difference;
}
function renderSortButton() {
  const button = $('sortButton');
  const current = newestFirst ? 'newest first' : 'oldest first';
  const next = newestFirst ? 'oldest first' : 'newest first';
  button.setAttribute('aria-label', `Sort measures, vote activity and roll calls: ${current}. Activate to show ${next}.`);
  button.title = `${current[0].toUpperCase() + current.slice(1)}. Click to show ${next}.`;
  $('sortChevron').classList.toggle('oldest', !newestFirst);
}

function decisionFromVote(vote) {
  if (vote.status !== 'final' || !isShownToday(voteTime(vote))) return null;
  const question = vote.question || '';
  if (!/passage|overrid|objections.*notwithstanding|suspend.*(?:pass|concur|agree)|motion to concur|on the bill|on the (?:joint )?resolution|conference report|on agreeing to (?:the )?(?:bill|resolution)/i.test(question)) return null;
  const result = vote.result || '';
  const outcome = /not agreed|rejected|failed|veto sustained|not passed/i.test(result) ? 'failed'
    : /passed|agreed to|veto overridden|adopted/i.test(result) ? 'passed' : null;
  if (!outcome) return null;
  return {key:vote.key, chamber:vote.chamber, measure:vote.measure, description:vote.description,
    outcome, at:voteTime(vote), source:vote.final_source || vote.source};
}

function renderMeasures() {
  const decisions = [...(state.votes || []).map(decisionFromVote).filter(Boolean), ...(state.decisions || [])]
    .filter(d => d.measure && isShownToday(d.at));
  const groups = new Map();
  for (const decision of decisions) {
    const key = decision.measure.toUpperCase().replace(/[^A-Z0-9]/g, '');
    if (!groups.has(key)) groups.set(key, {measure:decision.measure, description:'', chambers:{}, at:decision.at});
    const group = groups.get(key);
    if (decision.chamber === 'House' && decision.description) group.description = decision.description;
    else if (!group.description && decision.description) group.description = decision.description;
    if (timestamp(decision.at) > timestamp(group.at)) group.at = decision.at;
    if (!group.chambers[decision.chamber] || timestamp(decision.at) > timestamp(group.chambers[decision.chamber].at)) {
      group.chambers[decision.chamber] = decision;
    }
  }
  const measures = [...groups.values()].sort((a,b) => sortByTime(a,b,x => x.at));
  $('measureCards').innerHTML = measures.length ? measures.map(m => {
    const house = m.chambers.House;
    const senate = m.chambers.Senate;
    const status = house && senate ? house.outcome === senate.outcome ? `${house.outcome === 'passed' ? 'Passed' : 'Failed'} both` : 'Split result'
      : `${(house || senate).outcome === 'passed' ? 'Passed' : 'Failed'} ${house ? 'House' : 'Senate'}`;
    const badges = [house,senate].filter(Boolean).map(d => {
      const method = d.method === 'Unanimous consent' ? ' · UC' : d.method === 'Voice vote' ? ' · voice' : '';
      const label = `${d.chamber} ${d.outcome}${method}`;
      const source = sourceUrl(d.source);
      return source ? `<a class="measure-chamber ${esc(d.outcome)}" href="${esc(source)}" target="_blank" rel="noopener noreferrer" aria-label="${esc(label)}; view source">${esc(label)} ↗</a>`
        : `<span class="measure-chamber ${esc(d.outcome)}">${esc(label)}</span>`;
    }).join('');
    return `<article class="measure-card"><div class="measure-card-top"><strong>${esc(m.measure)}</strong><span class="measure-result ${house && senate && house.outcome !== senate.outcome ? 'split' : esc((house || senate).outcome)}">${esc(status)}</span></div><p>${esc(m.description || 'Measure title pending')}</p><div class="measure-chambers">${badges}</div><time datetime="${esc(m.at)}">${esc(timeLabel(m.at))}</time></article>`;
  }).join('') : '<div class="empty-state">No measures decided today yet.</div>';
}

function renderSources() {
  const entries = Object.entries(state.sources || {});
  $('sourceStatus').innerHTML = entries.length ? entries.map(([name,s]) => `<span class="source ${esc(s.status)}" title="${esc(s.detail)}"><span class="dot"></span>${esc(name)} <small>${esc(s.status === 'connected' ? s.detail : s.status === 'waiting' ? 'detail pending' : 'retrying')}</small></span>`).join('') : '<span class="source-placeholder">Connecting to official feeds…</span>';
}

function renderEvents() {
  const finalized = new Set((state.events || []).filter(e => e.kind === 'official' && e.label === 'Official').map(e => e.vote_key));
  const events = (state.events || []).filter(e =>
    (filter === 'all' || e.chamber === filter) && isShownToday(eventTime(e)) &&
    !(e.label === 'Official vote list' && finalized.has(e.vote_key)))
    .sort((a,b) => sortByTime(a,b,eventTime) || (newestFirst ? 1 : -1) * ((b.id || 0) - (a.id || 0)));
  $('events').innerHTML = events.length ? events.map(e => {
    const vote = voteByKey(e.vote_key);
    const isFinal = ['final','official'].includes(e.kind);
    const tag = e.kind === 'correction' ? 'CORRECTION' : isFinal ? 'FINAL' : e.kind === 'start' ? 'VOTE OPEN' : e.kind === 'tally' ? 'TALLY' : 'MEMBER VOTE';
    const tally = Number.isFinite(e.yeas) && Number.isFinite(e.nays) ? `<span class="count">Aye ${e.yeas} · Nay ${e.nays}</span>` : '';
    const party = e.party ? `<span>${esc(e.party)}${e.state ? '–'+esc(e.state) : ''}</span>` : '';
    const source = sourceUrl(e.source);
    const stamp = eventTime(e);
    const timeText = `${e.time_kind === 'estimated' ? '≈ ' : ''}${timeLabel(stamp)}`;
    const timeNote = e.time_kind === 'estimated' ? 'Estimated from the webcast segment' : e.time_kind === 'official' ? 'Official roll-call time' : 'Received by this page';
    return `<article class="event ${esc(e.kind)}"><div class="event-accent"></div><div class="event-body"><div class="event-top"><div class="event-tags"><span class="tag ${e.chamber === 'House' ? 'house' : ''}">${esc(e.chamber)}</span><span class="tag ${isFinal ? 'final' : e.kind === 'correction' ? 'correction' : 'live'}">${tag}</span></div><time datetime="${esc(stamp)}" title="${esc(timeNote)}">${esc(timeText)}</time></div><div class="event-title">${esc(e.text)}</div><div class="event-meta"><strong>${esc(measure(vote))}</strong>${party}${tally}<span>${esc(e.label || '')}</span>${source ? `<a href="${esc(source)}" target="_blank" rel="noopener noreferrer">Source ↗</a>` : ''}</div></div></article>`;
  }).join('') : '<div class="empty-state">No vote activity today in this chamber. The page will update automatically.</div>';
}

function renderVotes() {
  const votes = (state.votes || []).filter(v => isShownToday(voteTime(v)))
    .sort((a,b) => sortByTime(a,b,voteTime));
  $('voteCards').innerHTML = votes.length ? votes.map(v => {
    const stamp = v.final_at || v.started_at;
    const when = stamp ? `<div class="vote-when">${v.status === 'final' ? 'FINAL' : 'OPENED'} · ${v.time_basis?.startsWith('Estimated') ? '≈ ' : ''}${esc(timeLabel(stamp))}</div>` : '';
    const choices = specialChoices(v);
    const tally = choices ? choices.map(([name, count]) => `<span>${esc(name)}<strong>${countLabel(count)}</strong></span>`).join('')
      : `<span>AYE<strong>${countLabel(v.yeas)}</strong></span><span class="nay">NAY<strong>${countLabel(v.nays)}</strong></span>`;
    return `<button class="vote-card" data-key="${esc(v.key)}"><div class="vote-card-top"><span class="measure">${esc(measure(v))}</span><span class="tag ${v.status === 'final' ? 'final' : 'live'}">${esc(v.status === 'final' ? 'FINAL' : 'LIVE')}</span></div><h3>${esc(v.description || v.question || 'Floor roll call')}</h3><div class="question">${esc(v.question || '')}</div>${when}<div class="vote-count">${tally}</div><small>${esc(v.chamber)} · ${esc(v.tally_label || 'Awaiting tally')} · ${Object.keys(v.members || {}).length} named positions</small></button>`;
  }).join('') : '<div class="empty-state">No roll calls today yet.</div>';
  document.querySelectorAll('.vote-card').forEach(button => button.addEventListener('click', () => openVote(button.dataset.key)));
}

function renderMode() {
  $('modeBadge').textContent = 'LIVE / LOCAL';
  $('modeNote').textContent = 'Showing today in Eastern time. Senate spoken votes are caption observations; running totals are from the webcast board. House member details appear when its official roll call is published.';
  $('refreshText').textContent = `Updated ${ago(state.updated)} · local page only`;
}

function render() {
  if (!state) return;
  const signature = `${state.sequence}-${state.updated}-${filter}-${newestFirst}-${todayKey()}`;
  if (signature === lastSignature) { $('refreshText').textContent = `Updated ${ago(state.updated)} · local page only`; return; }
  lastSignature = signature;
  renderMode(); renderSortButton(); renderSources(); renderEvents(); renderMeasures(); renderVotes();
  if (selectedKey && $('voteDialog').open) renderDialog();
}

function renderDialog() {
  const vote = voteByKey(selectedKey);
  if (!vote) { $('voteDialog').close(); return; }
  $('dialogChamber').textContent = `${vote.chamber} · ${vote.status === 'final' ? 'Final' : 'Live'}${vote.roll_number ? ' · Roll '+vote.roll_number : ''}`;
  $('dialogTitle').textContent = `${measure(vote)} — ${vote.description || 'Floor vote'}`;
  $('dialogDescription').textContent = vote.question || '';
  const stamp = vote.final_at || vote.started_at;
  $('dialogWhen').textContent = stamp ? `${vote.status === 'final' ? 'Final' : 'Opened'}: ${vote.time_basis?.startsWith('Estimated') ? 'approximately ' : ''}${timeLabel(stamp)}${Number.isFinite(vote.duration_seconds) ? ` · ${Math.round(vote.duration_seconds/60)} minutes` : ''}` : 'Source time unavailable';
  const choices = specialChoices(vote);
  const stats = (choices || [['Aye',vote.yeas],['Nay',vote.nays],['Present',vote.present],['Not voting',vote.absent]]).filter(([,n]) => Number.isFinite(n));
  $('dialogStats').innerHTML = stats.map(([name,n]) => `<div class="stat ${name === 'Nay' ? 'nay' : ''}"><span>${esc(name)}</span><b>${n}</b></div>`).join('');
  const parties = Object.entries(vote.parties || {});
  $('dialogParties').innerHTML = parties.length ? parties.map(([p,c]) => `<span class="party-line"><strong>${esc(p)}</strong> ${choices ? Object.entries(c).map(([name,n]) => `${esc(n)} ${esc(name)}`).join(' · ') : `${c.Aye || 0} aye · ${c.Nay || 0} nay · ${c['Not Voting'] || 0} not voting`}</span>`).join('') : '<span>Party breakdown appears with the official roll call.</span>';
  renderMembers(vote);
  const source = sourceUrl(vote.final_source || vote.source);
  $('dialogSource').href = source || '#';
  $('dialogSource').style.display = source ? '' : 'none';
}

function renderMembers(vote) {
  const q = $('memberSearch').value.trim().toLowerCase();
  const members = Object.values(vote.members || {}).filter(m => `${m.name} ${m.state} ${m.party}`.toLowerCase().includes(q)).sort((a,b) => a.name.localeCompare(b.name));
  $('memberTable').innerHTML = members.length ? members.map(m => `<div class="member-row"><span>${esc(m.name)}</span><span>${esc(m.party)}${m.state ? '–'+esc(m.state) : ''}</span><span class="${/nay|no/i.test(m.choice) ? 'nay' : ''}">${esc(m.choice)}</span></div>`).join('') : '<div class="empty-state">No matching member positions yet.</div>';
}

function openVote(key) { selectedKey = key; $('memberSearch').value = ''; renderDialog(); $('voteDialog').showModal(); }
$('dialogClose').addEventListener('click', () => $('voteDialog').close());
$('voteDialog').addEventListener('click', e => { if (e.target === $('voteDialog')) $('voteDialog').close(); });
$('memberSearch').addEventListener('input', () => { if (selectedKey) renderMembers(voteByKey(selectedKey)); });
document.querySelectorAll('.filter').forEach(button => button.addEventListener('click', () => { filter = button.dataset.filter; document.querySelectorAll('.filter').forEach(b => b.classList.toggle('active', b === button)); render(); }));
$('sortButton').addEventListener('click', () => { newestFirst = !newestFirst; render(); });

$('liveButton').addEventListener('click', () => {
  lastSignature = '';
  refresh();
});

async function refresh() {
  try {
    const response = await fetch('/api/state', {cache:'no-store'});
    if (!response.ok) throw new Error(`HTTP ${response.status}`);
    state = await response.json();
    render();
  } catch (error) {
    $('modeBadge').textContent = 'OFFLINE';
    $('refreshText').textContent = `Local server unavailable: ${error.message}`;
  }
}
refresh(); setInterval(refresh, 2200);
