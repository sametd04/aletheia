/* ---------- Fix Proof block on an evidence card (commands/fixproof.py -> D.fix_proof, report/fix_proof_view.py).
   An LLM wrote a patch for this finding; deterministic gates checked it. The block is the receipt: verdict, levels
   L1-L4, every gate with its evidence, predicted vs measured metric, the diff, and what was NOT checked.
   Collapsed by default so the card keeps its 1280x720 fit. Text only via el()/textContent (LLM and repo strings).
   Live generation (js/judge/fix_proof_live.js, `repojudge serve`) mounts into .fp-live when fpLiveMount exists. */
const FP_CHIP = { verified: 'VERIFIED', rejected: 'REJECTED', unverified: 'NOT VERIFIED', no_answer: 'NO ANSWER', not_attempted: 'NOT ATTEMPTED' };
const FP_TONE = { verified: 'is-ok', rejected: 'is-bad', unverified: 'is-warn', no_answer: 'is-warn', not_attempted: 'is-muted' };
const FP_LEVEL_SHORT = { 1: 'Structural', 2: 'Source compile', 3: 'Project build', 4: 'Tests' };
const FP_ICON = { passed: '✓', failed: '✗', not_run: '–', not_applicable: '–' };
const FP_ROW_CAP = 400;   // diff rows drawn before "Show all"

const fpIdOf = (card, f) => (card && card.id) || (f && f.id) || '';   // the judge finding id (what fix-proof and serve use)
function fpProofOf(card, f) {
  const P = (D.fix_proof && D.fix_proof.by_finding) || {};
  return P[card && card.id] || P[f && f.id] || null;
}
function fpNotAttemptedReason(card, f) {
  const N = (D.fix_proof && D.fix_proof.not_attempted) || {};
  const k = [card && card.id, f && f.id].find(x => x != null && x in N);
  return k == null ? null : String(N[k] || 'not eligible');
}
function fpIsLiveAvailable() { return typeof fpLiveMount === 'function' && typeof fpIsLive === 'function' && !!fpIsLive(); }

function ecFixProof(card, f) {
  const proof = fpProofOf(card, f), skip = fpNotAttemptedReason(card, f), live = fpIsLiveAvailable();
  if (!proof && skip == null && !live) return null;
  const d = el('details', 'ec-proof' + (proof ? '' : ' is-muted'));
  d.dataset.fid = fpIdOf(card, f);
  d.append(fpBuildSummary(proof, skip));
  const body = el('div', 'fp-body');
  body.append(fpBuildLiveSlot(card, f, proof));
  if (proof) fpBuildProofSections(proof).forEach(n => { if (n) body.append(n); });
  else if (skip != null) fpBuildNotEligible(skip).forEach(n => body.append(n));
  else body.append(el('p', 'fp-muted', 'No Fix Proof for this finding yet.'));
  d.append(body);
  if (proof) fpFollowOpenState(d, proof);
  return d;
}

/* ---------- summary line: Fix Proof · CHIP · label rest · 2 files +96 −78 · $0.07 */
function fpBuildSummary(proof, skip) {
  const s = el('summary', 'fp-sum');
  s.append(el('span', 'fp-name', 'Fix Proof'));
  if (!proof) { s.append(document.createTextNode(skip != null ? ' · not eligible' : ' · not generated yet')); return s; }
  const v = proof.verdict || {}, chip = FP_CHIP[v.status] || String(v.status || '').toUpperCase();
  s.append(fpSep(), fpChip(v.status));
  const rest = fpLabelRest(v.label, chip); if (rest) s.append(fpSep(), el('span', 'fp-rest', rest));
  const st = fpPatchStats(proof);
  if (st.files) { s.append(fpSep()); s.append(el('span', 'fp-size', `${st.files} file${st.files === 1 ? '' : 's'} `), el('span', 'fp-plus', `+${st.added}`), document.createTextNode(' '), el('span', 'fp-minus', `−${st.removed}`)); }
  const usd = fpUsd((proof.cost || {}).usd); if (usd) s.append(fpSep(), el('span', 'fp-usd', usd));
  return s;
}
const fpSep = () => el('span', 'fp-dot', ' · ', { 'aria-hidden': 'true' });
function fpChip(status) { return el('span', 'fp-chip ' + (FP_TONE[status] || 'is-warn'), FP_CHIP[status] || String(status || '?').toUpperCase()); }
function fpLabelRest(label, chip) {
  const t = String(label || '');
  return t.startsWith(chip) ? t.slice(chip.length).replace(/^\s*·\s*/, '').trim() : t;
}
function fpUsd(x) { if (x == null || isNaN(+x)) return ''; x = +x; return '$' + (x > 0 && x < 0.01 ? x.toFixed(4) : x.toFixed(2)); }
function fpPatchStats(proof) {
  const files = (proof.patch && proof.patch.files) || null;
  if (files && files.length) return { files: files.length, added: files.reduce((a, x) => a + (+x.added || 0), 0), removed: files.reduce((a, x) => a + (+x.removed || 0), 0) };
  const parsed = fpParseDiff(fpDiffOf(proof));
  return { files: parsed.length, added: parsed.reduce((a, x) => a + x.added, 0), removed: parsed.reduce((a, x) => a + x.removed, 0) };
}

/* ---------- not eligible: the reason, calm, and the cards that did get a patch (#2 TeamResource.java, …) */
function fpBuildNotEligible(skip) {
  const out = [el('p', 'fp-muted fp-ineligible', `Not eligible: ${String(skip).replace(/\.$/, '')}.`)];
  const names = fpProofCardNames();
  if (names.length) out.push(el('p', 'fp-muted fp-eligible-list', `Patches are generated for: ${fpCapNames(names)}`));
  return out;
}
function fpCapNames(names) { return names.length > 6 ? names.slice(0, 6).join(', ') + ` and ${names.length - 6} more` : names.join(', '); }
function fpProofCardNames() {
  const P = (D.fix_proof && D.fix_proof.by_finding) || {};
  return Object.keys(P).map(id => Object.assign({ id }, (P[id] || {}).finding || {}))
    .sort((a, b) => (a.position == null) - (b.position == null) || (a.position || 0) - (b.position || 0))
    .map(t => `${t.position != null ? '#' + t.position + ' ' : ''}${String(t.file || t.id).split('/').pop()}`);
}

/* ---------- body */
function fpBuildLiveSlot(card, f, proof) {
  const live = el('div', 'fp-live'); live.dataset.fid = fpIdOf(card, f);
  if (typeof fpLiveMount === 'function') { try { fpLiveMount(live, live.dataset.fid, proof); } catch (err) { console.error('fix proof live:', err); } }
  return live;
}
/* the report view carries `diff` (report/fix_proof_view.py); a fresh proof.json from the live server has it per attempt */
function fpDiffOf(proof) { if (proof.diff != null) return proof.diff; const a = fpShownAttempt(proof); return (a && a.diff) || ''; }
function fpShownAttempt(proof) {
  const A = proof.attempts || [];
  return A.find(a => a.n === proof.shown_attempt) || A.find(a => a.n === proof.accepted_attempt) || A[A.length - 1] || null;
}
function fpBuildProofSections(proof) {
  const shown = fpShownAttempt(proof), verified = (proof.verdict || {}).status === 'verified';
  return [fpBuildVerdictHeader(proof), fpBuildLevelPills((proof.verdict || {}).levels || []), fpBuildMetricLine(proof),
    fpBuildAiSummary(shown), fpBuildReceipt(shown), fpBuildPatchView(proof, shown, verified),
    verified ? fpBuildActions(proof) : null, fpBuildEarlierAttempts(proof, shown), fpBuildFooter(proof)];
}
function fpBuildVerdictHeader(proof) {
  const v = proof.verdict || {}, h = el('div', 'fp-verdict');
  h.append(fpChip(v.status), el('span', 'fp-label', fpLabelRest(v.label, FP_CHIP[v.status] || '') || v.label || ''));
  const tests = (v.levels || []).find(l => +l.level === 4);
  if (!tests || tests.status !== 'passed') h.append(el('span', 'fp-tests', 'Tests not run.'));
  return h;
}
function fpBuildLevelPills(levels) {
  const ul = el('ul', 'fp-levels', null, { 'aria-label': 'Verification levels' });
  [1, 2, 3, 4].forEach(n => {
    const l = levels.find(x => +x.level === n) || { level: n, status: 'not_run', reason: '' };
    const st = l.status === 'passed' ? 'is-passed' : l.status === 'failed' ? 'is-failed' : 'is-notrun';
    const word = l.status === 'passed' ? 'passed' : l.status === 'failed' ? 'failed' : 'not run';
    const li = el('li', 'fp-level ' + st, null, { title: `L${n} ${l.name || FP_LEVEL_SHORT[n]}: ${word}${l.reason ? ' — ' + l.reason : ''}` });
    li.append(el('b', null, `L${n}`), document.createTextNode(` ${FP_LEVEL_SHORT[n]} `), el('span', 'fp-lv-st', word));
    ul.append(li);
  });
  return ul;
}
function fpBuildMetricLine(proof) {
  const p = proof.predicted, m = proof.measured; if (!p && !m) return null;
  const metric = String((m || p).metric || '').toUpperCase(), parts = [];
  if (p && p.before != null) parts.push(`${metric} ${fmt(p.before)} → ${fmt(p.after)} predicted`);
  if (m && m.before != null) parts.push(`${p ? '' : metric + ' '}${fmt(m.before)} → ${fmt(m.after)} measured`);
  if (p && p.bar != null) parts.push(`bar ${p.bar}`);
  const box = el('div', 'fp-metric');
  box.append(el('p', 'fp-metric-line', parts.join(' · ')));
  const det = x => String(x).replace(/_/g, ' ');
  const cl = (m && m.detectors_cleared) || [], keep = (m && m.card_keeps) || [];
  if (cl.length || keep.length) box.append(el('p', 'fp-muted', [cl.length ? `cleared: ${cl.map(det).join(', ')}` : '', keep.length ? `card keeps: ${keep.map(det).join(', ')}` : ''].filter(Boolean).join(' · ')));
  return box;
}
function fpBuildAiSummary(a) {
  if (!a || (!a.summary && !(a.moved || []).length)) return null;
  const box = el('div', 'fp-ai');
  if (a.summary) { const p = el('p'); p.append(el('span', 'fp-ai-lab', 'AI patch '), document.createTextNode(a.summary)); box.append(p); }
  (a.moved || []).slice(0, 6).forEach(x => box.append(el('p', 'fp-muted fp-mono', `moved ${x.from || '?'} → ${x.to || '?'}`)));
  return box;
}

/* ---------- receipt: one row per gate, click to see its evidence */
function fpBuildReceipt(a) {
  const gates = (a && a.gates) || []; if (!gates.length) return a && a.error ? el('p', 'fp-muted', `No gates ran: ${a.error}`) : null;
  const box = el('div', 'fp-receipt');
  box.append(el('p', 'fp-lab', `Receipt · attempt ${a.n} · ${gates.filter(g => g.status === 'passed').length} of ${gates.length} gates passed`));
  const ol = el('ol', 'fp-gates');
  gates.forEach(g => ol.append(fpBuildGateRow(g)));
  box.append(ol);
  return box;
}
function fpGateClass(status) { return status === 'passed' ? 'is-passed' : status === 'failed' ? 'is-failed' : 'is-notrun'; }
function fpBuildGateRow(g) {
  const li = el('li', 'fp-gate ' + fpGateClass(g.status), null, { 'data-gate': g.id || '' });
  const head = el('span', 'fp-gh');
  head.append(el('span', 'fp-ic', FP_ICON[g.status] || '–', { 'aria-hidden': 'true' }), el('b', 'fp-gid', g.id || ''), el('span', 'fp-gname', g.name || ''));
  if (g.status !== 'passed') head.append(el('span', 'fp-gst', g.status === 'not_applicable' ? 'n/a' : String(g.status || '').replace('_', ' ')));
  const sum = el('span', 'fp-gsum', g.summary || '');
  const ev = g.evidence && typeof g.evidence === 'object' ? Object.keys(g.evidence) : [];
  if (!ev.length) { li.append(head, sum); return li; }
  const d = el('details', 'fp-gd'); const s = el('summary'); s.append(head, sum); d.append(s, fpBuildEvidenceList(g.evidence)); li.append(d);
  return li;
}
function fpBuildEvidenceList(ev) {
  const dl = el('dl', 'fp-ev');
  Object.keys(ev).forEach(k => { dl.append(el('dt', null, k.replace(/_/g, ' ')), el('dd', null, fpEvidenceText(ev[k]))); });
  return dl;
}
function fpEvidenceText(v) {
  if (v == null) return '–';
  if (Array.isArray(v)) return v.length ? v.map(x => x && typeof x === 'object' ? fpObjectText(x) : String(x)).join('\n') : 'none';
  if (typeof v === 'object') return fpObjectText(v);
  return String(v);
}
function fpObjectText(o) {
  if (o.file && (o.line != null || o.message)) return `${o.file}${o.line != null ? ':' + o.line : ''}${o.message ? '  ' + o.message : ''}`;
  return Object.keys(o).map(k => `${k}: ${o[k] && typeof o[k] === 'object' ? JSON.stringify(o[k]) : o[k]}`).join(' · ');
}

/* ---------- diff viewer: per file header, rows .ln.add|del|ctx|hunk with old/new line numbers, syntax colour */
function fpParseDiff(text) {
  const files = []; let cur = null, o = 0, n = 0;
  String(text || '').split('\n').forEach((line, k, all) => {
    if (line.startsWith('diff --git ')) { const m = /^diff --git a\/(.+?) b\/(.+)$/.exec(line); cur = { path: m ? m[2] : line.slice(11), status: 'modified', added: 0, removed: 0, rows: [] }; files.push(cur); return; }
    if (!cur) return;
    if (line.startsWith('new file mode')) { cur.status = 'added'; return; }
    if (line.startsWith('deleted file mode')) { cur.status = 'deleted'; return; }
    if (/^(index |--- |\+\+\+ |similarity |rename |old mode|new mode|Binary files)/.test(line) && !cur.rows.length) return;
    const h = /^@@ -(\d+)(?:,\d+)? \+(\d+)(?:,\d+)? @@(.*)$/.exec(line);
    if (h) { o = +h[1]; n = +h[2]; cur.rows.push({ t: 'hunk', text: line }); return; }
    if (line.startsWith('+')) { cur.rows.push({ t: 'add', n: n++, text: line.slice(1) }); cur.added++; return; }
    if (line.startsWith('-')) { cur.rows.push({ t: 'del', o: o++, text: line.slice(1) }); cur.removed++; return; }
    if (line.startsWith('\\')) { cur.rows.push({ t: 'hunk', text: line }); return; }
    if (line === '' && k === all.length - 1) return;
    cur.rows.push({ t: 'ctx', o: o++, n: n++, text: line.slice(1) });
  });
  return files;
}
function fpBuildDiff(text, truncated) {
  const files = fpParseDiff(text), total = fpDiffRowCount(files);
  const wrap = el('div', 'fp-diff-wrap');
  let pre = fpBuildDiffPre(files, FP_ROW_CAP); wrap.append(pre);
  if (total > FP_ROW_CAP) {
    const more = el('button', 'fp-btn fp-more', `Show all ${fmt(total)} lines`, { type: 'button' });
    more.onclick = ev => { if (ev) ev.stopPropagation(); const full = fpBuildDiffPre(files, Infinity); pre.replaceWith(full); pre = full; more.remove(); };
    wrap.append(more);
  }
  if (truncated) wrap.append(el('p', 'fp-muted', 'Diff cut to fit the report; the full patch is in fix_proof/<id>/proof.json.'));
  return wrap;
}
const fpDiffRowCount = files => files.reduce((a, x) => a + x.rows.length + 1, 0);
function fpBuildDiffPre(files, cap) {
  const pre = el('pre', 'code fp-diff', null, { tabindex: '0', 'aria-label': 'Patch diff' }); let left = cap;
  for (const f of files) {
    if (left <= 0) break;
    pre.append(fpBuildFileHeader(f)); left--;
    const lang = langOf(f.path); let stOld = {}, stNew = {};
    for (const r of f.rows) {
      if (left <= 0) break;
      if (r.t === 'hunk') { stOld = {}; stNew = {}; }
      pre.append(fpBuildDiffRow(r, lang, stOld, stNew)); left--;
    }
  }
  return pre;
}
function fpBuildFileHeader(f) {
  const fh = el('div', 'fp-fh'), parts = String(f.path).split('/'), fn = parts.pop();   // counts first: the row may be wider than the panel
  fh.append(el('span', 'fp-plus', `+${f.added}`), el('span', 'fp-minus', `−${f.removed}`));
  const path = el('span', 'fp-fpath', null, { title: f.path });
  if (parts.length) path.append(el('span', 'fp-fdir', (parts.length > 3 ? '…/' + parts.slice(-3).join('/') : parts.join('/')) + '/'));
  path.append(el('span', 'fp-fname', fn)); fh.append(path);
  if (f.status !== 'modified') fh.append(el('span', 'fp-fstat', f.status));
  return fh;
}
function fpBuildDiffRow(r, lang, stOld, stNew) {
  const row = el('div', 'ln ' + r.t);
  row.append(el('span', 'no o', r.o != null ? r.o : ''), el('span', 'no n', r.n != null ? r.n : ''),
    el('span', 'sg', r.t === 'add' ? '+' : r.t === 'del' ? '−' : '', { 'aria-hidden': 'true' }));
  const tx = el('span', 'tx');
  if (r.t === 'hunk' || !lang) tx.textContent = r.text;
  else {
    if (r.t === 'ctx') tokenize(r.text, lang, stOld);   // keep the old side's comment state in step
    for (const [cls, t] of tokenize(r.text, lang, r.t === 'del' ? stOld : stNew)) tx.append(cls ? el('span', cls, t) : document.createTextNode(t));
  }
  row.append(tx);
  return row;
}
function fpBuildPatchView(proof, shown, verified) {
  const diff = fpDiffOf(proof); if (!diff) return null;
  const box = el('div', 'fp-patch'), st = (proof.verdict || {}).status;
  const lab = el('p', 'fp-lab fp-patch-h'); lab.append(el('span', null, `Patch · attempt ${shown ? shown.n : '?'}`));
  if (st === 'rejected') lab.append(el('span', 'fp-warn', 'rejected — do not apply'));
  else if (!verified) lab.append(el('span', 'fp-warn', 'not verified — review before applying'));
  const side = el('button', 'fp-btn fp-side', 'Show beside the code', { type: 'button', title: 'Show this diff in the code panel on the right' });
  side.onclick = ev => { if (ev) ev.stopPropagation(); fpShowDiffBeside(side, proof); };
  lab.append(side);
  box.append(lab, fpBuildDiff(diff, proof.diff_truncated));
  return box;
}
/* the card's code panel (.ec-code) shows the whole diff; Code.show (detail.js) replaces our pre.code + .cd-h on the next
   line-chip click, and "Back to code" / closing the block calls it for the card's first cited range */
function fpCodeHostOf(node) { const ec = node && node.closest ? node.closest('.ec') : null; return ec ? ec.querySelector('.ec-code') : null; }
function fpShowDiffBeside(anchor, proof) {
  const host = fpCodeHostOf(anchor), diff = fpDiffOf(proof); if (!host || !diff) return false;
  const files = fpParseDiff(diff), pre = fpBuildDiffPre(files, Infinity), st = fpPatchStats(proof), a = fpShownAttempt(proof);
  pre.dataset.fpSide = '1';
  const head = el('div', 'cd-h fp-side-h');
  const title = el('span', 'cd-path'); title.append(el('span', 'cd-fn', `Patch · attempt ${a ? a.n : '?'}`), el('span', 'cd-dir', ` · ${st.files} file${st.files === 1 ? '' : 's'}`));
  const vs = (proof.verdict || {}).status;
  head.append(title, el('span', 'fp-plus', `+${st.added}`), el('span', 'fp-minus', `−${st.removed}`), fpChip(vs));
  if (vs !== 'verified') head.append(el('span', 'fp-warn', vs === 'rejected' ? 'do not apply' : 'review first'));
  const back = el('button', 'cd-btn', 'Back to code', { type: 'button', title: 'Show the cited lines again' });
  back.onclick = ev => { if (ev) ev.stopPropagation(); fpRestoreCodePanel(host, anchor); };
  const acts = el('span', 'cd-acts'); acts.append(back); head.append(acts);
  const old = host.querySelector('pre.code') || host.querySelector('.nocode'), oh = host.querySelector('.cd-h');
  if (oh) oh.remove();
  if (old) old.replaceWith(pre); else { const rw = host.querySelector('.ec-rows'); if (rw) rw.before(pre); else host.append(pre); }
  pre.before(head);
  if (typeof Code === 'object') Code.cur = null;
  return true;
}
function fpIsDiffBeside(host) { const pre = host && host.querySelector('pre.code'); return !!(pre && pre.dataset.fpSide); }
function fpRestoreCodePanel(host, anchor) {
  const ec = anchor && anchor.closest ? anchor.closest('.ec') : null, fid = ec ? ec.dataset.fid : null;
  const i = typeof FBYID !== 'undefined' && fid ? FBYID.get(fid) : null, f = i != null ? F[i] : null, e0 = f && f.evidence ? f.evidence[0] : null;
  if (e0 && typeof Code === 'object') { Code.cur = null; Code.show(e0.file, e0.start, e0.end, null, host); }
}
function fpFollowOpenState(d, proof) {   // opening the block shows the diff beside the code; closing it brings the code back
  if (!d.addEventListener || !fpDiffOf(proof)) return;
  d.addEventListener('toggle', () => {
    const host = fpCodeHostOf(d); if (!host) return;
    if (d.open) fpShowDiffBeside(d, proof); else if (fpIsDiffBeside(host)) fpRestoreCodePanel(host, d);
  });
}

/* ---------- actions (verified only): copy, download, the apply line */
function fpBuildActions(proof) {
  const box = el('div', 'fp-actions'), diff = fpDiffOf(proof);
  if (proof.diff_truncated) { box.append(el('p', 'fp-muted', 'Patch too large for the report: use fix_proof/<id>/patch.diff next to judge.json.')); return box; }
  const cp = el('button', 'fp-btn fp-copy', 'Copy patch', { type: 'button' });
  cp.onclick = ev => { if (ev) ev.stopPropagation(); fpCopyText(diff, ok => { cp.textContent = ok ? 'Copied' : 'Copy failed'; setTimeout(() => { cp.textContent = 'Copy patch'; }, 1400); }); };
  const dl = el('button', 'fp-btn fp-download', 'Download patch.diff', { type: 'button' });
  dl.onclick = ev => { if (ev) ev.stopPropagation(); fpDownloadText(diff, 'patch.diff'); };
  const apply = (proof.patch && proof.patch.apply) || `git apply patch.diff   # on ${String((proof.repo || {}).b_sha || '').slice(0, 10)}`;
  box.append(cp, dl, el('code', 'fp-apply', apply, { title: 'Apply on the judged commit' }));
  return box;
}
function fpCopyText(text, done) {
  const fallback = () => {
    try { const ta = el('textarea', 'fp-sr'); ta.value = text; ta.setAttribute('readonly', ''); document.body.append(ta); ta.select(); const ok = document.execCommand('copy'); ta.remove(); done(!!ok); }
    catch (err) { done(false); }
  };
  if (typeof navigator !== 'undefined' && navigator.clipboard && navigator.clipboard.writeText) navigator.clipboard.writeText(text).then(() => done(true), fallback);
  else fallback();
}
function fpDownloadText(text, name) {
  const url = URL.createObjectURL(new Blob([text], { type: 'text/x-diff' }));
  const a = el('a', null, null, { href: url, download: name }); document.body.append(a); a.click(); a.remove();
  setTimeout(() => URL.revokeObjectURL(url), 1000);
}

/* ---------- earlier (rejected) attempts and footer */
function fpBuildEarlierAttempts(proof, shown) {
  const rest = (proof.attempts || []).filter(a => a !== shown); if (!rest.length) return null;
  const box = el('div', 'fp-atts');
  box.append(el('p', 'fp-lab', rest.length === 1 ? 'Earlier attempt' : `${rest.length} earlier attempts`));
  rest.forEach(a => {
    const d = el('details', 'fp-att'), g = (a.gates || []).find(x => x.id === a.failed_gate);
    const verdict = a.failed_gate ? `REJECTED at ${a.failed_gate}${g ? ' · ' + g.name : ''}` : a.error ? 'NO ANSWER' : 'not accepted';
    d.append(el('summary', null, `Attempt ${a.n} · ${verdict}${a.summary ? ' · ' + clipT(a.summary, 90) : a.error ? ' · ' + clipT(a.error, 90) : ''}`));
    d.append(el('p', 'fp-warn', 'rejected — do not apply'));
    if (g && g.summary) d.append(el('p', 'fp-muted', `${g.id}: ${g.summary}`));
    if (a.diff) d.append(fpBuildDiff(a.diff, a.diff_truncated));
    box.append(d);
  });
  return box;
}
function fpBuildFooter(proof) {
  const c = proof.cost || {}, box = el('div', 'fp-foot');
  const bits = [c.model, c.calls != null ? `${fmt(c.calls)} call${c.calls === 1 ? '' : 's'}${c.cache_hits ? ` (${fmt(c.cache_hits)} cached)` : ''}` : null,
    c.tokens_in != null ? `${fmt(c.tokens_in)} in / ${fmt(c.tokens_out)} out tokens` : null, fpUsd(c.usd) || null].filter(Boolean);
  if (bits.length) box.append(el('p', 'fp-cost', 'Cost · ' + bits.join(' · ')));
  const nc = proof.not_checked || [];
  if (nc.length) { const p = el('div', 'fp-nc'); p.append(el('b', null, 'Not checked: ')); const ul = el('ul'); nc.forEach(t => ul.append(el('li', null, t))); p.append(ul); box.append(p); }
  return box;
}
