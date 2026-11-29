/* ---------- "Generate patch" in the Fix Proof panel (commands/serve.py POST /api/fix-proof). The panel (fix_proof.js)
   calls fpLiveMount(container, findingId, proof) with its .fp-live slot. Live only when the page is served by
   `repojudge serve --fix-proof` on 127.0.0.1 / localhost (GET /api/health, fetched once, 800 ms timeout, says
   fix_proof.enabled); on a file:// page a one-line muted hint names the command. Health also says which of the top cards
   can get a patch (fix_proof.eligible / not_eligible {id: reason}, computed once at server start): a card that cannot
   gets no button, only the reason and the cards that can ("Fix Proof · not eligible"). A click posts the finding, polls the job every
   700 ms and shows the Fix Proof stages. The new proof replaces the panel's proof sections after the slot
   (ecFixProofBody, else fpBuildProofSections of fix_proof.js) or, without either, a minimal verdict + diff link; a
   `fixproof:updated` event {finding, proof} bubbles from the slot either way. One job at a time: every Generate button
   is disabled while one runs. Text only via el()/textContent. */
const FPL_POLL_MS = 700;
const FPL_HEALTH_MS = 800;
const FPL_LOCAL_HOSTS = ['127.0.0.1', 'localhost'];
const FPL_STAGE_DOT = { done: '✓', failed: '✕', skipped: '–' };
const FPL = { health: null, fixProof: null, busy: false };

function fpLiveMount(container, findingId, proof) {
  if (!container || typeof document === 'undefined') return null;
  const box = el('div', 'fp-live-box'), fid = String(findingId || '');
  container.append(box);
  if (!proof && fplStaticNotEligibleReason(fid) != null) return box;   // fix_proof.js already shows "not eligible"
  if (fplIsFilePage()) { box.append(fplBuildHint('run')); return box; }
  if (!fplIsLocalServerPage()) return box;
  fplReadHealth().then(h => {
    const fp = h && h.fix_proof;
    if (!fp) return;
    if (!fp.enabled) { box.append(fplBuildHint('restart')); return; }
    const ui = { container, box, findingId: fid, proof };
    const why = proof ? null : fplLiveNotEligibleReason(fid, fp);
    if (why != null) fplShowNotEligible(ui, why, fp);
    else fplBuildControls(ui, fp);
  }).catch(err => console.error('fix proof live:', err));
  return box;
}

/* ---------- eligibility: the batch run's not_attempted (D.fix_proof) or the server's not_eligible (health) */
function fplStaticNotEligibleReason(fid) {
  const N = (typeof D !== 'undefined' && D && D.fix_proof && D.fix_proof.not_attempted) || {};
  return fid in N ? String(N[fid] || 'not eligible') : null;
}
function fplLiveNotEligibleReason(fid, fp) {
  const N = fp.not_eligible || {};
  return Object.prototype.hasOwnProperty.call(N, fid) ? String(N[fid] || 'not eligible') : null;
}
function fplShowNotEligible(ui, why, fp) {
  ui.box.append(el('p', 'fp-muted fp-ineligible', `Not eligible: ${why.replace(/\.$/, '')}.`));
  const names = fplEligibleCardNames(fp);
  if (names.length) ui.box.append(el('p', 'fp-muted fp-eligible-list', `Patches are generated for: ${fplCapNames(names)}`));
  fplRemoveSiblingsAfterSlot(ui.container);
  fplMarkPanelNotEligible(ui.container);
}
function fplCapNames(names) { return names.length > 6 ? names.slice(0, 6).join(', ') + ` and ${names.length - 6} more` : names.join(', '); }
function fplEligibleCardNames(fp) {
  const seen = new Map();
  (fp.eligible_targets || []).forEach(t => { if (t && t.id) seen.set(t.id, t); });
  const P = (typeof D !== 'undefined' && D && D.fix_proof && D.fix_proof.by_finding) || {};
  Object.keys(P).forEach(id => { const f = (P[id] || {}).finding || {}; if (!seen.has(id)) seen.set(id, { id, position: f.position, file: f.file }); });
  return Array.from(seen.values()).sort((a, b) => (a.position == null) - (b.position == null) || (a.position || 0) - (b.position || 0))
    .map(t => `${t.position != null ? '#' + t.position + ' ' : ''}${String(t.file || t.id).split('/').pop()}`);
}
function fplRemoveSiblingsAfterSlot(slot) {
  const parent = slot.parentNode; if (!parent) return;
  const kids = Array.from(parent.childNodes || []);
  kids.slice(kids.indexOf(slot) + 1).forEach(n => n.remove());
}
function fplMarkPanelNotEligible(slot) {
  const d = fplPanelOf(slot); if (!d) return;
  const old = d.querySelector('summary'); if (!old) return;
  const s = el('summary', 'fp-sum'); s.append(el('span', 'fp-name', 'Fix Proof'), document.createTextNode(' · not eligible'));
  d.insertBefore(s, old); old.remove();
}
function fplPanelOf(node) {
  let d = node && node.parentNode;
  while (d && !(d.classList && d.classList.contains('ec-proof'))) d = d.parentNode;
  return d || null;
}

/* ---------- where the page runs. fpIsLive(): may this page generate patches (local server, health not known yet or
   fix_proof.enabled)? fix_proof.js uses it to show the panel on cards that have no proof yet. */
function fpIsLive() { return fplIsLocalServerPage() && (FPL.fixProof == null || !!FPL.fixProof.enabled); }
function fplIsFilePage() { return typeof location !== 'undefined' && location.protocol === 'file:'; }
function fplIsLocalServerPage() {
  return typeof location !== 'undefined' && typeof fetch !== 'undefined' && /^https?:$/.test(location.protocol || '')
    && FPL_LOCAL_HOSTS.includes(location.hostname);
}
function fplReadHealth() {
  if (!FPL.health) {
    FPL.health = fplFetchJson('/api/health', null, FPL_HEALTH_MS).catch(() => null);
    FPL.health.then(h => { FPL.fixProof = (h && h.fix_proof) || { enabled: false }; });
  }
  return FPL.health;
}
function fplFetchJson(url, body, timeoutMs) {
  const ctl = typeof AbortController !== 'undefined' ? new AbortController() : null;
  const t = timeoutMs && ctl ? setTimeout(() => ctl.abort(), timeoutMs) : null;
  const opt = body ? { method: 'POST', headers: { 'Content-Type': 'application/json' }, body: JSON.stringify(body) } : {};
  if (ctl) opt.signal = ctl.signal;
  const stop = () => { if (t) clearTimeout(t); };
  return fetch(url, opt).then(r => r.json().then(j => { stop(); return Object.assign({ httpStatus: r.status }, j); }),
    err => { stop(); throw err; });
}
function fplBuildHint(kind) {   // one small muted line, only when no server can generate
  const line = el('div', 'fp-live-hint');
  const cmd = kind === 'run' ? 'repojudge serve <repo> --out <dir> --fix-proof' : 'repojudge serve … --fix-proof';
  line.append(el('span', null, kind === 'run' ? 'Live patches: ' : 'Live patches: restart with '), el('code', 'mono', cmd));
  return line;
}

/* ---------- button + server line */
function fplBuildControls(ui, fp) {
  const row = el('div', 'fp-live-row');
  ui.btn = el('button', 'xl-go fp-live-go', null, { type: 'button' });
  fplLabelButton(ui);
  ui.btn.disabled = FPL.busy;
  ui.btn.onclick = () => fplStart(ui);
  ui.meta = el('span', 'xl-muted fp-live-meta', fplMetaText(fp));
  row.append(ui.btn, document.createTextNode(' '), ui.meta);
  ui.run = el('div', 'fp-live-run', null, { 'aria-live': 'polite' });
  ui.box.append(row, ui.run);
}
function fplLabelButton(ui) {   // a card with a proof gets the compact "Generate again"
  ui.btn.textContent = ui.proof ? 'Generate again' : 'Generate patch';
  ui.btn.classList.toggle('is-again', !!ui.proof);
}
function fplMetaText(fp) {
  const model = fp.model || 'no LLM key (cached answers only)';
  const money = fp.budget_usd != null ? ` · $${fplUsd(fp.spent_usd)} of $${fplUsd(fp.budget_usd)} used` : '';
  const build = fp.build_env === 'ready' ? 'Gradle build env ready' : 'Gradle build env not prepared (L3 skipped)';
  return `Live · ${model}${money} · ${build}`;
}
function fplUsd(x) { return Number(x || 0).toFixed(2); }
function fplSetBusy(on) {
  FPL.busy = on;
  document.querySelectorAll('.fp-live-go').forEach(b => { b.disabled = on; });
}

/* ---------- run: POST, then poll the job every 700 ms */
function fplStart(ui) {
  if (FPL.busy) return;
  fplSetBusy(true);
  ui.run.replaceChildren(fplBuildProgress(null));
  fplFetchJson('/api/fix-proof', { finding: ui.findingId }).then(r => {
    if (r.error || !/^[0-9a-f]{12}$/.test(String(r.job || ''))) return fplShowError(ui, r.error || { message: 'The server did not start a job.' }, null);
    fplPoll(ui, r.job);
  }).catch(() => fplShowError(ui, { message: 'The local server did not answer.', hint: 'Is `repojudge serve` still running?' }, null));
}
function fplPoll(ui, jobId) {
  setTimeout(() => {
    fplFetchJson(`/api/jobs/${jobId}`).then(j => {
      if (j.state === 'done') return fplShowResult(ui, j);
      if (j.state === 'error') return fplShowError(ui, j.error || {}, j);
      if (j.httpStatus !== 200) return fplShowError(ui, { message: 'The server no longer knows this job.', hint: 'Click Generate again.' }, null);
      fplFillProgress(ui.run.querySelector('.xl-progress') || fplReplaceRun(ui, fplBuildProgress(null)), j);
      fplPoll(ui, jobId);
    }).catch(() => fplShowError(ui, { message: 'Lost the connection to the local server.', hint: 'Is `repojudge serve` still running?' }, null));
  }, FPL_POLL_MS);
}
function fplReplaceRun(ui, node) { ui.run.replaceChildren(node); return node; }

/* ---------- progress: stages with spinner / done / failed, elapsed seconds, the current stage detail */
function fplBuildProgress(job) {
  const box = el('div', 'xl-progress fp-live-progress');
  const top = el('div', 'xl-ptop'); top.append(el('span', 'xl-pmsg', 'Starting Fix Proof…'), el('span', 'xl-elapsed tnum', '0.0 s'));
  const bar = el('div', 'xl-bar', null, { role: 'progressbar', 'aria-valuemin': '0', 'aria-valuemax': '100', 'aria-valuenow': '0', 'aria-label': 'Fix Proof progress' });
  bar.append(el('div', 'xl-bar-fill'));
  box.append(top, bar, el('ol', 'xl-steps'), el('p', 'xl-muted fp-live-detail'));
  if (job) fplFillProgress(box, job);
  return box;
}
function fplFillProgress(box, job) {
  const steps = job.stages || [];
  const closedMs = steps.filter(s => s.state !== 'running' && s.ms != null).reduce((a, s) => a + s.ms, 0);
  const ol = box.querySelector('.xl-steps'); ol.replaceChildren();
  steps.forEach(s => {
    const li = el('li', `xl-step is-${s.state}`, null, { title: s.text || '' });
    const time = s.state === 'running' ? fplSeconds(Math.max(0, (job.elapsed || 0) - closedMs / 1000))
      : s.state === 'skipped' ? 'skipped' : s.ms != null ? fplSeconds(s.ms / 1000) : '';
    li.append(el('span', 'xl-step-dot', FPL_STAGE_DOT[s.state] || '', { 'aria-hidden': 'true' }), el('span', 'xl-step-name', s.label),
      el('span', 'xl-step-ms tnum', time));
    ol.append(li);
  });
  const closed = steps.filter(s => ['done', 'failed', 'skipped'].includes(s.state)).length;
  const pct = steps.length ? Math.round(100 * closed / steps.length) : 0;
  const bar = box.querySelector('.xl-bar'); bar.setAttribute('aria-valuenow', String(pct)); bar.firstChild.style.width = pct + '%';
  const run = steps.find(s => s.state === 'running');
  box.querySelector('.xl-pmsg').textContent = run ? `${run.label}…` : job.state === 'queued' ? 'Waiting for the server…' : 'Fix Proof';
  box.querySelector('.xl-elapsed').textContent = fplSeconds(job.elapsed || 0);
  box.querySelector('.fp-live-detail').textContent = fplDetailText(job, run);
}
function fplDetailText(job, run) {
  const text = (run && run.text) || job.detail || '';
  const attempt = job.attempt > 1 && !/attempt/i.test(text) ? `attempt ${job.attempt}` : '';
  return [attempt, text].filter(Boolean).join(' · ');
}
function fplSeconds(s) { return `${Number(s || 0).toFixed(1)} s`; }

/* ---------- result: the new proof replaces the panel body */
function fplShowResult(ui, job) {
  fplSetBusy(false);
  const proof = job.result || {};
  fplRememberProof(ui.findingId, proof);
  ui.proof = proof; fplLabelButton(ui);
  ui.run.replaceChildren(fplBuildRunSummary(job, proof));
  const sections = fplBuildProofSections(proof);
  if (sections) { fplReplaceSectionsAfterSlot(ui, sections); fplRefreshPanelSummary(ui, proof); }
  else ui.run.append(fplBuildMinimalVerdict(ui.findingId, proof));
  fplDispatchUpdated(ui, proof);
  fplRefreshMeta(ui);
}
function fplBuildProofSections(proof) {
  if (typeof ecFixProofBody === 'function') { const b = ecFixProofBody(proof); return b ? [b] : null; }
  if (typeof fpBuildProofSections === 'function') return fpBuildProofSections(proof).filter(Boolean);
  return null;
}
function fplReplaceSectionsAfterSlot(ui, sections) {
  const parent = ui.container.parentNode;
  if (!parent) { ui.run.append(...sections); return; }
  const kids = Array.from(parent.childNodes || []);
  kids.slice(kids.indexOf(ui.container) + 1).forEach(n => n.remove());
  sections.forEach(n => parent.append(n));
}
function fplRefreshPanelSummary(ui, proof) {
  const d = fplPanelOf(ui.container);
  if (!d) return;
  d.classList.remove('is-muted');
  const old = d.querySelector('summary');
  if (old && typeof fpBuildSummary === 'function') { d.insertBefore(fpBuildSummary(proof, null), old); old.remove(); }
}
function fplRememberProof(findingId, proof) {
  if (typeof D === 'undefined' || !D || !D.fix_proof) return;
  D.fix_proof.by_finding = D.fix_proof.by_finding || {};
  D.fix_proof.by_finding[findingId] = proof;
}
function fplBuildRunSummary(job, proof) {
  const cost = proof.cost || {};
  const bits = [`Done in ${fplSeconds(job.elapsed)}`];
  if (job.attempt) bits.push(`attempt ${job.attempt}`);
  if (cost.calls != null) bits.push(`${cost.calls} AI call${cost.calls === 1 ? '' : 's'}${cost.cache_hits ? ` (${cost.cache_hits} cached)` : ''}`);
  if (cost.usd != null) bits.push(`$${Number(cost.usd).toFixed(3)}`);
  return el('p', 'xl-muted fp-live-summary', bits.join(' · '));
}
function fplBuildMinimalVerdict(findingId, proof) {
  const v = proof.verdict || {}; const patch = proof.patch || {}; const files = patch.files || [];
  const box = el('div', 'fp-live-verdict');
  box.append(el('p', `fp-live-label is-${String(v.status || 'unknown').replace(/[^a-z_]/g, '')}`, `${v.label || 'No verdict'}. Tests not run.`));
  if (files.length) {
    const add = files.reduce((a, f) => a + (f.added || 0), 0); const rem = files.reduce((a, f) => a + (f.removed || 0), 0);
    box.append(el('p', 'xl-muted', `${files.length} file${files.length === 1 ? '' : 's'} · +${add} −${rem} lines`));
  }
  const link = fplBuildDiffLink(findingId, proof);
  if (link) box.append(link);
  return box;
}
function fplBuildDiffLink(findingId, proof) {
  const name = `fix-proof-${String(findingId).replace(/[^a-z0-9_]/gi, '_')}.diff`;
  let href = null;
  if (proof.diff && typeof Blob !== 'undefined' && typeof URL !== 'undefined' && URL.createObjectURL) {
    href = URL.createObjectURL(new Blob([proof.diff], { type: 'text/x-diff' }));
  } else if (proof.patch && /^[a-z_]+:[0-9a-f]{8}$/.test(findingId)) {
    href = `fix_proof/${findingId.replace(':', '_')}/patch.diff`;
  }
  if (!href) return null;
  return el('a', 'fp-live-diff', 'Download the patch (.diff)', { href, download: name });
}
function fplDispatchUpdated(ui, proof) {
  if (typeof CustomEvent !== 'function' || !ui.container.dispatchEvent) return;
  ui.container.dispatchEvent(new CustomEvent('fixproof:updated', { bubbles: true, detail: { finding: ui.findingId, proof } }));
}
function fplRefreshMeta(ui) {
  fplFetchJson('/api/health', null, FPL_HEALTH_MS).then(h => {
    if (h && h.fix_proof && ui.meta) { FPL.fixProof = h.fix_proof; ui.meta.textContent = fplMetaText(h.fix_proof); }
  }).catch(() => {});
}

/* ---------- errors: inline, reason + suggestion; the stage list stays when the job got that far */
function fplShowError(ui, err, job) {
  fplSetBusy(false);
  const box = el('div', 'xl-error', null, { role: 'alert' });
  box.append(el('p', 'xl-error-msg', err.message || 'Something went wrong.'));
  if (err.hint) box.append(el('p', 'xl-muted', err.hint));
  ui.run.replaceChildren(...(job ? [fplBuildProgress(job), box] : [box]));
}

if (fplIsLocalServerPage()) fplReadHealth();   // early, so fpIsLive() knows before the cards render
