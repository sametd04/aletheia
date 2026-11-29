/* ---------- detail panel: finding, module, start here; code with line numbers + highlighting */
const KW = {
  java: 'abstract assert boolean break byte case catch char class const continue default do double else enum extends final finally float for if implements import instanceof int interface long native new package private protected public return short static super switch synchronized this throw throws transient try void volatile while var record yield null true false',
  ts: 'abstract any as async await boolean break case catch class const constructor continue debugger declare default delete do else enum export extends false finally for from function get if implements import in instanceof interface let module namespace new null number of private protected public readonly return set static string super switch this throw true try type typeof undefined var void while yield',
  py: 'False None True and as assert async await break class continue def del elif else except finally for from global if import in is lambda nonlocal not or pass raise return try while with yield self',
};
const KWS = {}; for (const k in KW) KWS[k] = new Set(KW[k].split(' '));
function langOf(file) { const m = /\.([a-z]+)$/i.exec(file); const x = m ? m[1].toLowerCase() : ''; return x === 'java' ? 'java' : x === 'py' ? 'py' : ['ts', 'tsx', 'js', 'jsx', 'mjs'].includes(x) ? 'ts' : null; }
/* tokenizer -> [cls, text] pairs; state carries block comments / py triple strings across lines */
function tokenize(line, lang, st) {
  const out = []; let i = 0; const n = line.length; const kws = KWS[lang];
  const push = (c, t) => { if (t) out.push([c, t]); };
  if (st.block) {
    const endTok = st.block; const j = line.indexOf(endTok);
    if (j < 0) { push(st.cls, line); return out; }
    push(st.cls, line.slice(0, j + endTok.length)); i = j + endTok.length; st.block = null;
  }
  let plain = '';
  const flush = () => { push('', plain); plain = ''; };
  while (i < n) {
    const c = line[i], two = line.substr(i, 2), three = line.substr(i, 3);
    if (lang !== 'py' && two === '//') { flush(); push('t-c', line.slice(i)); break; }
    if (lang === 'py' && c === '#') { flush(); push('t-c', line.slice(i)); break; }
    if (lang !== 'py' && two === '/*') { flush(); const j = line.indexOf('*/', i + 2); if (j < 0) { push('t-c', line.slice(i)); st.block = '*/'; st.cls = 't-c'; break; } push('t-c', line.slice(i, j + 2)); i = j + 2; continue; }
    if (lang === 'py' && (three === '"""' || three === "'''")) { flush(); const j = line.indexOf(three, i + 3); if (j < 0) { push('t-s', line.slice(i)); st.block = three; st.cls = 't-s'; break; } push('t-s', line.slice(i, j + 3)); i = j + 3; continue; }
    if (c === '"' || c === "'" || c === '`') { flush(); let j = i + 1; while (j < n && line[j] !== c) j += line[j] === '\\' ? 2 : 1; push('t-s', line.slice(i, j + 1)); i = j + 1; continue; }
    if (c === '@' && /[A-Za-z]/.test(line[i + 1] || '')) { flush(); const m = /^@[\w.]+/.exec(line.slice(i)); push('t-a', m[0]); i += m[0].length; continue; }
    if (/[A-Za-z_$]/.test(c)) { const m = /^[A-Za-z_$][\w$]*/.exec(line.slice(i)); if (kws && kws.has(m[0])) { flush(); push('t-k', m[0]); } else plain += m[0]; i += m[0].length; continue; }
    if (/[0-9]/.test(c) && !/[\w$]/.test(line[i - 1] || '')) { flush(); const m = /^[0-9][0-9_.xXa-fA-FlLn]*/.exec(line.slice(i)); push('t-n', m[0]); i += m[0].length; continue; }
    plain += c; i++;
  }
  flush(); return out;
}
function codeBlock(e) {
  const c = (D.code || {})[`${e.file}:${e.start}:${e.end}`];
  if (!c) { const p = el('div', 'nocode', 'Code not embedded for this rank (size budget). '); const h = permalink(e); if (h) { const a = el('a', null, 'Open these lines on GitHub', { href: h, target: '_blank', rel: 'noopener' }); p.append(a); } else p.append(document.createTextNode('See results.json for the location.')); return p; }
  const pre = el('pre', 'code', null, { tabindex: '0', 'aria-label': `${e.file} lines ${e.start} to ${e.end}` });
  const lang = langOf(e.file); const st = {}; const lines = c.t.split('\n');
  let first = null;
  lines.forEach((ln, k) => {
    const no = c.s + k; const row = el('div', 'ln' + (no >= c.a && no <= c.b ? ' hit' : ''));
    row.append(el('span', 'no', no));
    const tx = el('span', 'tx');
    if (lang) for (const [cls, t] of tokenize(ln, lang, st)) tx.append(cls ? el('span', cls, t) : document.createTextNode(t));
    else tx.textContent = ln;
    row.append(tx); pre.append(row);
    if (first == null && no >= c.a) first = row;
  });
  const last = c.s + lines.length - 1;
  if (c.b > last) { const r = el('div', 'ln cut'); r.append(el('span', 'no', '…'), el('span', 'tx', `lines ${last + 1}–${c.b} not embedded`)); pre.append(r); }
  if (first) requestAnimationFrame(() => { pre.scrollTop = Math.max(0, first.offsetTop - 3 * first.offsetHeight); });
  return pre;
}
/* ---------- code panel: Code.show(file, start, end, hits).
   Text = the analyzed commit's lines (D.code, else the judge view's cited code); .ln.hit only on the cited lines;
   the panel scrolls itself to the first cited line. Never caches the pre.code element (probes delete it between clicks). */
function codeEntry(file, start, end) {
  const pools = [D.code || {}, ((D.judge || {}).view || {}).code || {}];
  for (const P of pools) { const c = P[`${file}:${start}:${end}`]; if (c && c.t != null) return c; }
  let best = null;   // any embedded window of this file that contains the first cited line (smallest window wins)
  for (const P of pools) for (const k in P) {
    if (!k.startsWith(file + ':') || k.slice(file.length + 1).includes('/')) continue;
    const c = P[k]; if (!c || c.t == null) continue; const n = c.t.split('\n').length;
    if (c.s <= start && start <= c.s + n - 1 && (!best || n < best.n)) best = { c, n };
  }
  return best ? best.c : null;
}
function hitSetOf(start, end, hits) {
  const H = new Set();
  const add = (a, b) => { for (let x = a; x <= (b == null ? a : b) && x - a < 5000; x++) H.add(x); };
  if (Array.isArray(hits) && hits.length) hits.forEach(h => Array.isArray(h) ? add(+h[0], +h[1]) : (h && typeof h === 'object') ? add(+h.start, +h.end) : add(+h));
  else add(+start, +end);
  return H;
}
function codePre(file, c, start, end, H) {
  const pre = el('pre', 'code', null, { tabindex: '0', 'aria-label': `${file} lines ${start} to ${end}` });
  const lang = langOf(file); const st = {}; const lines = c.t.split('\n');
  const NT = Code.notes && Code.notes.file === file ? Code.notes.m : null;
  lines.forEach((ln, k) => {
    const no = c.s + k; const row = el('div', 'ln' + (H.has(no) ? ' hit' : ''), null, { 'data-no': no });
    if (H.has(no) && !H.has(no - 1)) row.classList.add('h0');
    if (H.has(no) && !H.has(no + 1)) row.classList.add('h1');
    row.append(el('span', 'no', no));
    const tx = el('span', 'tx');
    if (lang) for (const [cls, t] of tokenize(ln, lang, st)) tx.append(cls ? el('span', cls, t) : document.createTextNode(t));
    else tx.textContent = ln;
    row.append(tx);
    { const ws = /^[\t ]*/.exec(ln)[0]; const ind = ws.replace(/\t/g, '    ').length + 4; if (ln.length > 40) tx.style.setProperty('--ind', ind + 'ch'); }   // wrapped rows hang under the code, 4ch deeper
    if (NT && NT.has(no)) { row.append(el('span', 'nt', NT.get(no), { 'aria-hidden': 'true' })); pre.classList.add('has-nt'); }
    pre.append(row);
  });
  const last = c.s + lines.length - 1;
  if (end > last) { const r = el('div', 'ln cut'); r.append(el('span', 'no', '…'), el('span', 'tx', `lines ${last + 1}–${end} not embedded`)); pre.append(r); }
  return pre;
}
/* scroll pre to its first .ln.hit (3 lines of context), then the nearest scrolling ancestor so that line is in view; never the page */
function scrollToHit(pre) {
  const row = pre && pre.querySelector('.ln.hit'); if (!row) return;
  pre.scrollTop = Math.max(0, row.offsetTop - 3 * row.offsetHeight);
  for (let p = pre.parentElement; p && p !== document.body && p !== document.documentElement; p = p.parentElement) {
    const cs = getComputedStyle(p); if (!/(auto|scroll)/.test(cs.overflowY) || p.scrollHeight <= p.clientHeight) continue;
    const pr = p.getBoundingClientRect(), rr = row.getBoundingClientRect();
    const bottom = Math.min(pr.bottom, window.innerHeight), need = rr.bottom + row.offsetHeight - bottom;
    if (need > 0) p.scrollTop += Math.min(need, Math.max(0, rr.top - pr.top - row.offsetHeight));
    break;
  }
}
/* editor header over pre.code: path breadcrumb (dirs quiet, file name ink), cited range, copy + open on GitHub */
function codeHead(file, start, end, c, H, full) {
  const h = el('div', 'cd-h'), p = el('span', 'cd-path', null, { title: file });
  const parts = String(file).split('/'), fn = parts.pop();
  if (parts.length) p.append(el('span', 'cd-dir', (parts.length > 3 ? '…/' + parts.slice(-3).join('/') : parts.join('/')) + '/'));
  p.append(el('span', 'cd-fn', fn));
  h.append(p, el('span', 'cd-rg', `L${start}${end !== start ? '–' + end : ''}`));
  const acts = el('span', 'cd-acts');
  const cp = el('button', 'cd-btn', 'Copy', { type: 'button', title: `Copy lines ${start}–${end}` });
  cp.onclick = ev => { ev.stopPropagation(); const L = c.t.split('\n').filter((_, k) => c.s + k >= start && c.s + k <= end).join('\n');
    const ok = () => { cp.textContent = 'Copied'; setTimeout(() => { cp.textContent = 'Copy'; }, 1200); };
    if (navigator.clipboard) navigator.clipboard.writeText(L).then(ok, () => {}); };
  acts.append(cp);
  const href = permalink({ file, start, end });
  if (href) acts.append(el('a', 'cd-btn', 'GitHub ↗', { href, target: '_blank', rel: 'noopener', title: 'Open these lines in the repository' }));
  if (full) { const x = el('button', 'cd-btn cd-full', 'Collapse', { type: 'button', title: 'Back to the card (Esc)', 'aria-label': 'Collapse code' }); x.onclick = ev => { ev.stopPropagation(); codeClose(); }; acts.append(x); }
  else if (H) { const x = el('button', 'cd-btn cd-full', 'Full screen', { type: 'button', title: 'Read the code full screen (Esc closes)', 'aria-label': `Open ${base(file)} lines ${start} to ${end} full screen`, 'aria-haspopup': 'dialog' });
    x.onclick = ev => { ev.stopPropagation(); codeOpen(file, start, end, c, H, x); }; acts.append(x); }
  h.append(acts); return h;
}
/* full-screen code: the same lines, the same cited band, unwrapped at full width; Esc, Collapse or a click outside closes it
   and focus returns to the button that opened it */
let CODE_FULL = null;
function codeOpen(file, start, end, c, H, from) {
  codeClose(true);
  const back = el('div', 'cd-modal', null, { role: 'dialog', 'aria-modal': 'true', 'aria-label': `${file} lines ${start} to ${end}` });
  const sheet = el('div', 'cd-sheet'), pre = codePre(file, c, start, end, H);
  pre.classList.add('full');
  sheet.append(codeHead(file, start, end, c, H, true), pre); back.append(sheet);
  back.addEventListener('mousedown', ev => { if (ev.target === back) codeClose(); });
  const key = ev => { if (ev.key === 'Escape') { ev.preventDefault(); ev.stopPropagation(); codeClose(); }
    else if (ev.key === 'Tab') { const f = [...sheet.querySelectorAll('button, a[href], pre[tabindex]')]; if (!f.length) return;
      const i = f.indexOf(document.activeElement), n = ev.shiftKey ? (i <= 0 ? f.length - 1 : i - 1) : (i === f.length - 1 ? 0 : i + 1); ev.preventDefault(); f[n].focus(); } };
  document.addEventListener('keydown', key, true);
  CODE_FULL = { back, key, from, ov: document.body.style.overflow };
  document.body.style.overflow = 'hidden'; document.body.append(back);
  requestAnimationFrame(() => { back.classList.add('on'); scrollToHit(pre); pre.focus({ preventScroll: true }); });
}
function codeClose(now) {
  const m = CODE_FULL; if (!m) return; CODE_FULL = null;
  document.removeEventListener('keydown', m.key, true); document.body.style.overflow = m.ov || '';
  const gone = () => m.back.remove();
  if (now || (typeof matchMedia === 'function' && matchMedia('(prefers-reduced-motion: reduce)').matches)) gone();
  else { m.back.classList.remove('on'); m.back.classList.add('off'); setTimeout(gone, 160); }
  if (m.from && m.from.isConnected) m.from.focus({ preventScroll: true });
}
/* a line note never covers code: hidden when its line is too long for the visible panel width */
function fitNotes(pre) {
  const ns = pre.querySelectorAll('.nt'); if (!ns.length) return;
  const W = pre.clientWidth;
  ns.forEach(n => { const r = n.parentElement, no = r.querySelector('.no'), tx = r.querySelector('.tx');
    n.classList.toggle('off', W > 0 && no.offsetWidth + tx.offsetWidth + n.offsetWidth > W); });
}
const Code = {
  cur: null, notes: null,
  host() { return $('code') || document.querySelector('.ec .ec-code') || $('evidence') || $('insp'); },
  show(file, start, end, hits, host) {
    start = parseInt(start, 10); end = parseInt(end == null ? start : end, 10) || start;
    host = host || Code.host(); if (!host || !file) return null;
    const key = `${file}:${start}:${end}`;
    const old = host.querySelector('pre.code, .nocode');
    if (old && old.tagName === 'PRE' && Code.cur === key && !hits) { scrollToHit(old); return old; }   // idempotent (Motion.trace may call it again)
    Code.cur = key;
    const c = codeEntry(file, start, end);
    let node, H = null;
    if (!c) {
      node = el('div', 'nocode', `Code not embedded for ${base(file)} lines ${start}–${end} (size budget). `);
      const h = permalink({ file, start, end });
      if (h) node.append(el('a', null, 'Open these lines on GitHub', { href: h, target: '_blank', rel: 'noopener' })); else node.append(document.createTextNode('results.json has the location.'));
    } else { H = hitSetOf(start, end, hits); node = codePre(file, c, start, end, H); }
    const rw = host.querySelector(':scope > .ec-rows');
    if (old) old.replaceWith(node); else if (rw) rw.before(node); else host.append(node);
    const oh = host.querySelector('.cd-h'); if (oh) oh.remove();
    if (c) node.before(codeHead(file, start, end, c, H));
    if (node.tagName === 'PRE') { scrollToHit(node); fitNotes(node); }
    (host.closest('.ec, .fc') || host).querySelectorAll('.ln-chip').forEach(b => b.setAttribute('aria-pressed', String(b.dataset.key === key)));
    return node.tagName === 'PRE' ? node : null;
  },
};
/* ---------- evidence card: facts → one LLM judgment → code → witnesses → origin → fix.
   Works for any finding id (Fix first, Findings tab): judge findings use their judge card, others their own facts. */
const clipT = (s, n) => { s = String(s == null ? '' : s); return s.length > n ? s.slice(0, n - 1) + '…' : s; };
const rangeTxt = e => `${e.start}${e.end !== e.start ? '–' + e.end : ''}`;
function factLines(f) {
  const card = jcardOf(f), out = [];
  detFacts(f).forEach(([, lines]) => lines.forEach(t => { if (t && !out.includes(t)) out.push(t); }));
  const h = histChanges(card);
  if (h) out.push(`${plural(h[0], 'change')} to this file${SINCE_A ? ' since ' + monYear(((D.judge || {}).a || {}).spec, true) : ''}${h[1] ? ' (' + h[1].replace(/^top quarter starts at (\d+)$/, 'top quarter: $1+') + ')' : ''}`);
  const tw = card && card.witnesses && card.witnesses.team;
  if (tw) out.push(`breaks a ${String(tw.type || 'rule').replace(/\brule\b/, 'repo rule')}`);
  if (!out.length) keyNums(f).forEach(([v, k]) => out.push(`${v} ${k}`));
  if (!out.length && (f.evidence[0] || {}).why) out.push(f.evidence[0].why);
  return out;
}
function judgmentOf(f) {
  const card = jcardOf(f);
  return (card && card.judgment) || f.judgment || null;
}
/* judgment text with inline line references ("lines 98–102", "L121") turned into chips that scroll the code */
function judgText(text, file) {
  const p = el('p'); const re = /\b(lines?\s+|L)(\d+)(?:\s*[–-]\s*L?(\d+))?/g; let i = 0, m;
  while ((m = re.exec(text))) {
    p.append(document.createTextNode(text.slice(i, m.index)));
    const a = +m[2], b = m[3] ? +m[3] : a; p.append(lineChip({ file, start: a, end: b }, m[0])); i = m.index + m[0].length;
  }
  p.append(document.createTextNode(text.slice(i))); return p;
}
function lineChip(e, label) {
  const b = el('button', 'ln-chip', label || rangeTxt(e), { type: 'button', 'data-key': `${e.file}:${e.start}:${e.end}`, 'aria-pressed': 'false', title: `Show ${base(e.file)} lines ${rangeTxt(e)} in the code panel` });
  b.onclick = ev => { ev.stopPropagation(); Code.show(e.file, e.start, e.end); };
  return b;
}
/* per-line code note, a word or two: "POST", "constructor", "updateTeam", "co-change" (full text in the chip title) */
function codeNote(e) {
  const w = String(e.why || ''); let m;
  if ((m = /endpoint: @(Get|Post|Put|Patch|Delete|Request)Mapping/.exec(w))) return m[1] === 'Request' ? 'route' : m[1].toUpperCase();
  if (/constructor injects/.test(w)) return 'constructor';
  if ((m = /method ([\w$]+)/.exec(w))) return m[1];
  if (/changed together/.test(w)) return 'co-change';
  return clipT(w.split(/[;,(]/)[0].trim(), 14);
}
const sinceA = s => SINCE_A ? String(s || '').replace(/\bsince A\b/g, 'since ' + SINCE_A) : String(s || '');
function witnessBox(card) {   // contract: ul.ec-wit > li (li.off = no witness)
  const w = (card && card.witnesses) || {}, ul = el('ul', 'ec-wit');
  const row = (name, ok, ...parts) => { const li = el('li', ok ? null : 'off'); li.append(el('span', null, ok ? '✓ ' : '✗ ', { 'aria-hidden': 'true' }), el('b', null, name + ' '));
    if (ok) parts.forEach(p => li.append(typeof p === 'string' ? document.createTextNode(p) : p));
    li.title = `${name}: ${parts.map(p => typeof p === 'string' ? p : p.textContent).join('')}`; ul.append(li); };
  const t = w.team;
  if (t) { const c = t.cite, h = c && permalink(c), s = c ? `${base(c.file)}:${rangeTxt(c)}` : '';
    row('Team', true, `${t.type ? t.type + ': ' : ''}“${t.source || ''}”`, c ? ' · ' : '', c ? (h ? el('a', null, s, { href: h, target: '_blank', rel: 'noopener', title: c.file }) : el('code', null, s)) : ''); }
  else row('Team', false, 'no rule the repo itself states covers this');
  if (w.science) row('Science', true, `${w.science.type ? w.science.type + ': ' : ''}${w.science.source || ''}`); else row('Science', false, 'no published definition matched');
  if (w.history) row('History', true, sinceA(w.history.why)); else row('History', false, 'its files do not change often enough');
  return ul;
}
function originNodes(card) {   // [p.ec-pr, p.ec-said] or []
  const o = card && card.origin; const cb = ((o && o.caused_by) || []).filter(x => x.pr || x.sha); if (!cb.length) return [];
  const x = cb[0], out = [];
  const l = el('p', 'ec-pr'); l.append(el('b', null, 'Caused by '));
  const href = x.pr && typeof prLink === 'function' ? prLink(x.pr) : null; const lab = x.pr ? `PR #${x.pr}` : `commit ${x.short || String(x.sha).slice(0, 8)}`;
  l.append(href ? el('a', null, lab, { href, target: '_blank', rel: 'noopener', title: x.title || '' }) : el('span', null, lab, { title: x.title || '' }));
  const more = cb.length - 1 + (o.caused_more || 0);
  l.append(document.createTextNode(` (${x.date || ''}${x.what ? ': ' + x.what : ''})${more > 0 ? ` and ${more} more` : ''}`));
  out.push(l);
  const claims = ((((D.judge || {}).said_vs_did) || {}).claims || []).filter(c => x.pr && c.pr === x.pr);
  const sc = claims.find(c => c.verdict && c.verdict !== 'NOT CHECKABLE') || claims[0];
  if (sc) { const s = el('p', 'ec-said'); s.append(el('b', null, 'Said vs. Did '), el('span', 'eff', sc.verdict), document.createTextNode(` PR said “${clipT(sc.quote, 90)}”; measured: ${clipT(sc.reason || '', 100)}`)); s.title = `PR #${sc.pr} said: ${sc.quote}\nMeasured (${sc.verdict}): ${sc.reason || ''}`; out.push(s); }
  return out;
}
/* verdict badge: how clear the fix is (every Fix-first card is worth fixing; the verdict says whether the team must choose how) */
const VBADGE = { 'FIX': ['a repo rule backs a small fix', 'Clear fix'], 'DECISION NEEDED': ['worth fixing, but the team chooses how (no repo rule backs one small fix)', 'Team picks the fix'],
  'DECISION (deliberate)': ['the team recorded this trade-off', 'Trade-off on record'] };
/* contract: article.ec > .ec-h, .ec-text (.ec-facts > .ec-lab + ul, .ec-judg > .ec-lab + p with button.ln-chip, ul.ec-wit, .ec-pr, .ec-said, .ec-fix), .ec-code > pre.code */
function evidenceCard(i) {
  const f = F[i], a = actOf(i), card = jcardOf(f), e0 = f.evidence[0] || null, k = FIX.indexOf(i);
  const ef = f.effort || a.effort, ew = f.effort_why || a.effortWhy;
  const box = el('article', 'ec', null, { 'data-fid': f.id, 'aria-label': `Evidence for ${e0 ? base(e0.file) : f.title}` });
  const h = el('div', 'ec-h');
  h.append(el('span', 'fx-n', k >= 0 ? k + 1 : '·', { title: k >= 0 ? `Fix first #${k + 1} of ${FIX.length}` : `Finding, rank ${i + 1} of ${fmt(NFIND)}` }));
  h.append(el('h2', null, e0 ? base(e0.file) : a.target, { tabindex: '-1', title: e0 ? e0.file : f.title }));
  if (card && card.verdict) { const vb = VBADGE[card.verdict] || ['', card.verdict]; h.append(el('span', 'eff', vb[1] || card.verdict, { title: `Judge verdict ${card.verdict}${vb[0] ? ': ' + vb[0] : ''}` })); }
  if (ef) h.append(el('span', 'eff', `Effort ${ef}`, { title: ew || '' }));
  const smell = String(f.title || '').split(': ').slice(1).join(': ') || KIND1[f.kind] || String(f.kind).replace(/_/g, ' ');
  h.append(el('span', 'ec-smell', smell, { title: `${smell}${e0 ? ` · ${e0.file}:${rangeTxt(e0)}` : ''}` }));   // on the header line: the judgment fits at 1280x720
  h.append(cardCtl());
  box.append(h);
  const tx = el('div', 'ec-text');
  const facts = factLines(f);
  const fb = el('div', 'ec-facts'); const ul = el('ul'); facts.forEach(t => { const li = el('li'); li.append(el('span', 'ar', '→ ', { 'aria-hidden': 'true' }), document.createTextNode(t)); ul.append(li); });
  fb.append(el('p', 'ec-lab', `${plural(facts.length, 'fact')} from static analysis`), ul); tx.append(fb);
  const j = judgmentOf(f), llmOn = !!((D.judge || {}).llm_enabled || (D.metrics || {}).llm_enabled);
  const jb = el('div', 'ec-judg');
  if (j && j.status === 'ok' && j.judgment) {
    const lab = el('p', 'ec-lab', 'LLM judgment · '); lab.append(el('span', 'ok', '✓', { 'aria-hidden': 'true' }), document.createTextNode(' citations checked')); if (j.agreement) lab.title = `${j.agreement} samples agree; confidence ${j.confidence || '–'}; every cited line was checked against the evidence`;
    const p = judgText(j.judgment, e0 ? e0.file : '');
    const cited = (j.cited || []).filter(c => c && c.file);
    if (cited.length) { p.append(document.createTextNode(' Cites ')); cited.forEach(c => p.append(lineChip(c, `${c.file !== (e0 || {}).file ? base(c.file) + ':' : ''}${rangeTxt(c)}`))); }
    jb.append(lab, p);
  } else if (j && j.status !== 'skipped_no_code') {   // a failure is never content: one quiet line, the reason in its tooltip
    jb.classList.add('off', 'ec-quiet');
    const why = [j.status, j.reason || j.error, j.dropped_bad_citation ? `${j.dropped_bad_citation} sample(s) cited lines outside the evidence` : '', j.agreement ? `${j.agreement} samples agree` : '']
      .filter(Boolean).join('; ');
    jb.append(el('p', 'ec-none', 'No LLM text: it did not pass the citation check', { title: clipT(why, 300) }));
  } else {
    jb.classList.add('off');
    const [lab, txt] = j ? ['No LLM judgment', 'No code lines to judge for this kind.']
      : ['No LLM judgment', llmOn ? 'The LLM judges only the Fix-first top 5.' : 'The LLM was off for this run.'];
    jb.append(el('p', 'ec-lab', lab), el('p', null, txt, j && (j.reason || j.error) ? { title: clipT(j.reason || j.error, 300) } : {}));
  }
  tx.append(jb);
  const rows = el('div', 'ec-rows');
  const rowOf = (k, ...v) => { const r = el('div', 'ec-row'), vv = el('div', 'v'); r.append(el('span', 'k', k)); v.forEach(n => vv.append(n)); r.append(vv); rows.append(r); return r; };
  if (card) rowOf(`Witnesses ${card.n_witnesses || Object.values(card.witnesses || {}).filter(Boolean).length}/3`, witnessBox(card));
  originNodes(card).forEach(n => { const b = n.querySelector(':scope > b'); const k = b ? b.textContent.trim() : ''; if (b) b.remove(); rowOf(k, n).title = n.title || n.textContent; });
  const wi = card && card.what_if; const fixTxt = wi && wi.action ? wi.action : (a.steps[0] || {}).text;
  if (fixTxt) { const p = el('p', 'ec-fix', fixTxt.charAt(0).toUpperCase() + fixTxt.slice(1) + (ew ? ` (${ew})` : '')); const r = rowOf(`Fix${ef ? ' · effort ' + ef : ''}`, p); r.title = wi && wi.effect ? wi.effect : p.textContent; }
  // witnesses, origin and fix: one collapsible block in the middle column (like "All measurements"), its summary names what is inside
  if (rows.children.length) {
    const nw = card ? (card.n_witnesses || Object.values(card.witnesses || {}).filter(Boolean).length) : 0;
    const keys = [...rows.querySelectorAll(':scope > .ec-row > .k')].map(x => x.textContent.replace(/\s*·.*$/, '').replace(/\s+\d+\/\d+$/, '').trim()).filter(Boolean);
    const d = el('details', 'ec-more'), sm = el('summary', 'ec-more-s');
    sm.append(el('span', null, nw ? `Witnesses ${nw}/3` : 'Details'), el('span', 'ec-more-k', keys.filter(k => !/^Witnesses/.test(k)).join(' · ')));
    d.append(sm, rows); tx.append(d);
  }
  if (typeof ecFixPlan === 'function') { const fp = ecFixPlan(card); if (fp) tx.append(fp); }   // js/judge/fix_plan.js, collapsed
  if (typeof ecSecurity === 'function') { const sc = ecSecurity(e0 ? e0.file : null); if (sc) tx.append(sc); }   // js/judge/security.js, only when this file imports a vulnerable library
  if (typeof ecFixProof === 'function') { const fp = ecFixProof(card, f); if (fp) tx.append(fp); }   // js/judge/fix_proof.js
  box.append(tx);
  const cw = el('div', 'ec-code');
  const notes = f.evidence.filter(e => e0 && e.file === e0.file).sort((p, q) => p.start - q.start).slice(0, 6);
  if (notes.length > 1) { const nr = el('p', 'ec-lines ec-tabs', null, { 'aria-label': 'Cited lines' }); notes.forEach(e => { const b = lineChip(e); b.replaceChildren(el('b', null, rangeTxt(e)), document.createTextNode(' ' + codeNote(e))); b.title = `${base(e.file)}:${rangeTxt(e)}: ${e.why || ''}`; nr.append(b); }); cw.append(nr); }
  box.append(cw);
  return box;
}
function noteMap(f) {   // first line of each evidence range of evidence[0]'s file -> its one-word note
  const e0 = f.evidence[0]; if (!e0) return null; const m = new Map();
  f.evidence.filter(e => e.file === e0.file).forEach(e => { const s = +e.start; if (!m.has(s)) { const n = codeNote(e); if (n) m.set(s, n); } });
  return m.size ? { file: e0.file, m } : null;
}
/* render the card into #insp (the shell hides its hero facts while #insp holds .ec / pre.code) and open evidence[0] in the code panel */
function showEvidence(i) {
  const f = F[i]; if (!f) return null;
  const host = $('evidence') || $('insp'); if (!host) return null;
  const card = evidenceCard(i);
  host.replaceChildren(card); host.scrollTop = 0; Code.cur = null; Code.notes = noteMap(f);
  const e0 = f.evidence[0];
  if (e0) Code.show(e0.file, e0.start, e0.end, null, $('code') || card.querySelector('.ec-code'));
  [140, 450].forEach(t => setTimeout(() => fitTrace(card), t));   // after the trace layout's map resize (metro refits on the next frame)
  return card;
}
/* trace state: the mini map shows the lit path (the finding's station + its neighbours), not the whole district */
function fitTrace(card) {
  try {
    const ov = $('view-overview'); if (!card.isConnected || !ov || !ov.classList.contains('d4-tr') || typeof dm === 'undefined' || !dm || !dm.width()) return;
    if (typeof MapApi === 'object' && MapApi && typeof MapApi.fit === 'function') { MapApi.fit(); return; }   // metro.js frames the lit path legibly
    let eles = dm.nodes('.hl, .nb').filter(n => n.visible() && !n.isParent());
    if (!eles.length) eles = dm.nodes('.hl').filter(n => n.visible());
    if (!eles.length) return;
    dm.resize(); dm.fit(eles, 18);
    if (dm.zoom() > 1) dm.zoom({ level: 1, renderedPosition: { x: dm.width() / 2, y: dm.height() / 2 } });
  } catch (e) { /* the map is optional here */ }
}
/* ---------- Findings list: frontend/js/findings.js owns renderList, renderChips, stepIssue, showIssueEmpty, openFinding */
/* ---------- key numbers of a finding (Fix-first why and the evidence facts fall back to them) */
function keyNums(f) {
  const x = f.facts || {}, out = [];
  const add = (v, k) => { if (v != null && v !== '') out.push([v, k]); };
  if (f.kind === 'cycle') { add(fmt(cycleMods(f).length), 'modules in loop'); add(fmt(x.n_import_edges), 'imports'); add(fmt(((x.cuts || [])[0] || {}).imports), 'to cut first'); }
  else if (f.kind === 'quick_win') { add(fmt(x.effort_imports), 'imports to change'); add(fmt(x.modules_freed), 'modules freed'); add(`${x.tangle_before}→${x.tangle_after}`, 'cycle size'); }
  else if (f.kind === 'complex_function') { add(x.ccn, 'CCN (limit 15)'); add(fmt(x.nloc), 'lines'); add(x.file_commits, 'commits'); }
  else if (f.kind === 'hotspot_file') { add(x.commits, 'commits'); add(x.authors, 'authors'); add(fmt(x.decisions), 'decision points'); }
  else if (f.kind === 'hub_file') { add(fmt(x.fan_in_prod), 'dependent files'); add(x.dependent_modules, 'modules'); add(x.commits, 'commits'); }
  else if (f.kind === 'large_file') { add(fmt(x.loc), 'lines (limit 1,000)'); add(x.n_functions, 'functions'); }
  else if (f.kind === 'hidden_coupling') { add(x.co_commits, 'shared commits'); add(Math.round((x.confidence || 0) * 100) + '%', 'together'); }
  return out.slice(0, 3);
}
function escBack() {
  if (S.view === 'issues' && typeof Findings === 'object' && Findings.sel) { Findings.sel = null; Findings.mark(); setHash('issues'); showIssueEmpty(); return; }
  if (S.view === 'overview') { const insp = $('insp'); if (insp && insp.querySelector('.ec, .fc')) { goHome(); return; } mapUp(); return; }
}

/* ---------- R3 cards: the way back from a card, and the file card (a [data-file] row → what we know about that file) */
function cardCtl(back) {   // [Back to <list>] · Back to overview · ×; every way out restores the landing (goHome, app.js)
  const c = el('span', 'ec-ctl');
  if (back) { const b = el('button', 'link sm', back[0], { type: 'button' }); b.onclick = back[1]; c.append(b); }
  const h = el('button', 'link sm ec-home', 'Back to overview', { type: 'button', title: 'Close this card and show the overview as it opened (Esc)' });
  const x = el('button', 'ec-x', '×', { type: 'button', 'aria-label': 'Close, back to the overview', title: 'Close (Esc)' });
  h.onclick = x.onclick = () => goHome();
  c.append(h, x); return c;
}
const LANGNAME = { java: 'Java', kt: 'Kotlin', ts: 'TypeScript', tsx: 'TypeScript (TSX)', js: 'JavaScript', jsx: 'JavaScript (JSX)', mjs: 'JavaScript', cjs: 'JavaScript',
  py: 'Python', go: 'Go', rb: 'Ruby', cs: 'C#', vue: 'Vue', html: 'HTML', css: 'CSS', scss: 'SCSS', json: 'JSON', xml: 'XML', yml: 'YAML', yaml: 'YAML',
  sql: 'SQL', sh: 'Shell', groovy: 'Groovy', scala: 'Scala', swift: 'Swift', rs: 'Rust', php: 'PHP', c: 'C', cpp: 'C++', h: 'C header', md: 'Markdown' };
const langName = p => { const m = /\.([a-z0-9]+)$/i.exec(p || ''); return m ? LANGNAME[m[1].toLowerCase()] || m[1].toUpperCase() : null; };
let FILEIX = null;   // path -> { loc, mod } from the station plans' payload (D.dom.subs)
function fileInfo(path) {
  if (!FILEIX) { FILEIX = new Map(); const SB = (D.dom && D.dom.subs) || {};
    for (const m in SB) for (const r of SB[m] || []) for (const x of (r && r.files) || []) if (Array.isArray(x)) FILEIX.set(x[0], { loc: x[1], mod: m }); }
  return FILEIX.get(path) || {};
}
const touches = (f, path) => (f.evidence || []).some(e => e.file === path) || (((jcardOf(f) || {}).evidence) || []).some(e => e && e.file === path);
function fileIssues(path) {   // Fix first first (their order), then by rank
  const ix = []; F.forEach((f, i) => { if (touches(f, path)) ix.push(i); });
  const r = i => (FIX.indexOf(i) + 1 || 1e6) * 1e6 + i; return ix.sort((a, b) => r(a) - r(b));
}
function fileImports(path, ix) {   // [imported by, imports, partial?] from the measured facts, else the drawn edges' top files
  for (const i of ix) { const f = F[i], x = f.facts || {}; if ((f.evidence[0] || {}).file !== path) continue;
    const c = x.fan_in != null ? x : (x.crossing && x.crossing.fan_in != null ? x.crossing : null); if (c) return [c.fan_in, c.fan_out, false]; }
  const ef = D.dom && D.dom.edge_files; if (!ef) return null; let a = 0, b = 0;
  for (const k in ef) for (const t of (ef[k] && ef[k].top) || []) { if (t[2] === path) a += +t[3] || 0; if (t[0] === path) b += +t[3] || 0; }
  return a || b ? [a, b, true] : null;
}
function fileWindow(path, ix) {   // the lines to open: the first issue's evidence here, else the most complex function, else the first 40 lines
  for (const i of ix) { const e = F[i].evidence.find(x => x.file === path); if (e) return [e.start, e.end, null, `cited by ${clipT(F[i].title, 60)}`]; }
  const pools = [D.code || {}, ((D.judge || {}).view || {}).code || {}]; let w = null;
  for (const P of pools) for (const k in P) if (k.startsWith(path + ':') && P[k] && P[k].t != null && (!w || P[k].s < w.s)) w = P[k];
  return w ? [w.s, w.s + Math.min(39, w.t.split('\n').length - 1), [-1], 'first embedded lines'] : [1, 40, [-1], 'first 40 lines'];
}
const FC = { click: false, el: null, hid: [], obs: null };
function closeFile(back) {
  const c = FC.el; FC.el = null; if (FC.obs) { FC.obs.disconnect(); FC.obs = null; }
  FC.hid.forEach(h => { h.hidden = false; }); const hid = FC.hid; FC.hid = []; if (c) c.remove();
  if (back) { const r = hid.map(h => h.querySelector(`[data-file="${CSS.escape(back)}"] button`)).find(Boolean); if (r) r.focus({ preventScroll: true }); }
}
function fileCard(path, ix) {
  const fi = fileInfo(path), dom = fi.mod ? DOMOF[fi.mod] : null, lang = langName(path), imp = fileImports(path, ix);
  const box = el('article', 'fc', null, { 'data-path': path, 'aria-label': `File ${base(path)}` });
  const h = el('div', 'ec-h');
  h.append(el('h2', null, base(path), { tabindex: '-1', title: path }));
  const dn = dom && DOM[dom] ? (typeof MapApi === 'object' && MapApi && typeof MapApi.name === 'function' ? MapApi.name(dom) : DOM[dom].label || dom) : null;
  h.append(el('span', 'ec-smell', [dn, lang].filter(Boolean).join(' · ') || 'file', { title: path }));
  h.append(cardCtl(FC.hid.length ? ['Back to files', () => closeFile(path)] : null));
  box.append(h);
  const tx = el('div', 'ec-text'), fb = el('div', 'ec-facts'), ul = el('ul');
  ul.append(el('li', 'fc-path', path));
  const f1 = [fi.loc != null ? plural(fi.loc, 'line') : null, lang].filter(Boolean).join(' · '); if (f1) ul.append(el('li', null, '→ ' + f1));
  if (fi.mod) ul.append(el('li', null, `→ module ${nice(fi.mod)}${dn ? ' · on the map: ' + dn : ''}`));
  if (imp) ul.append(el('li', null, `→ imported by ${plural(imp[0], 'file')}, imports ${fmt(imp[1])}${imp[2] ? ' (cross-module lines on the map only)' : ''}`));
  fb.append(el('p', 'ec-lab', 'From static analysis'), ul); tx.append(fb);
  tx.append(el('p', 'ec-lab', ix.length ? `${plural(ix.length, 'issue')} in this file` : 'No issue cites this file'));
  if (ix.length) {
    const il = el('ul', 'fc-iss');
    ix.slice(0, 12).forEach(i => { const f = F[i], k = FIX.indexOf(i), e = f.evidence.find(x => x.file === path);
      const li = el('li'), b = el('button', 'fc-go', null, { type: 'button', title: `${f.title}\nShow its evidence card and trace` });
      b.append(el('span', 'fx-n' + (k >= 0 ? '' : ' off'), k >= 0 ? k + 1 : '·', { 'aria-label': k >= 0 ? `Fix first #${k + 1}` : `rank ${i + 1}` }),
        el('span', 'fc-k', KIND1[f.kind] || String(f.kind).replace(/_/g, ' ')), el('span', 'fc-t', clipT(String(f.title || '').split(': ').slice(1).join(': ') || f.title, 90)));
      b.onclick = () => Fix.select(f.id); li.append(b); if (e) li.append(lineChip(e)); il.append(li); });
    tx.append(il);
    if (ix.length > 12) tx.append(el('p', null, `and ${fmt(ix.length - 12)} more in the Findings tab`));
  } else tx.append(el('p', null, 'None of the findings cites this file; the code below is its start.'));
  box.append(tx);
  const cw = el('div', 'ec-code'); box.append(cw);
  return box;
}
function showFile(path) {
  const insp = $('insp'); if (!insp || !path) return null;
  closeFile(); const ec = insp.querySelector(':scope > .ec'); if (ec) ec.remove();
  FC.hid = [...insp.children].filter(c => !c.hidden); FC.hid.forEach(c => { c.hidden = true; });
  const ix = fileIssues(path), card = fileCard(path, ix), [s, e, hits, why] = fileWindow(path, ix);
  insp.append(card); FC.el = card; insp.scrollTop = 0; Code.cur = null; Code.notes = null;
  const cw = card.querySelector('.ec-code'); cw.append(el('p', 'ec-lines', `Lines ${s}–${e}: ${why}`));
  Code.show(path, s, e, hits, cw);
  // the map redrew the hidden list (another station, a level up): the file card goes, the list shows again
  FC.obs = new MutationObserver(ms => { if (ms.some(m => FC.hid.some(hd => hd.contains(m.target)) || [...m.removedNodes].some(n => FC.hid.includes(n)))) closeFile(); });
  FC.hid.forEach(hd => FC.obs.observe(hd, { childList: true, subtree: true })); FC.obs.observe(insp, { childList: true });
  requestAnimationFrame(() => { const t = card.querySelector('h2'); if (t && card.isConnected) t.focus({ preventScroll: true }); });
  return card;
}
(() => {   // a click on any [data-file] row in #insp (the map's station plan): mark it, open the file card; the row's own trace waits
  const insp = $('insp'); if (!insp) return;
  insp.addEventListener('click', ev => {
    const r = ev.target.closest && ev.target.closest('[data-file]'); if (!r || !insp.contains(r) || r.closest('.fc')) return;
    FC.click = true;
    setTimeout(() => { FC.click = false; document.querySelectorAll('[data-file].hit').forEach(x => x.classList.toggle('hit', x === r)); r.classList.add('hit'); showFile(r.dataset.file); }, 0);
  }, true);
})();
