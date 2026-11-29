// Renders the Judge tab in node with a tiny fake DOM (no jsdom, no network) and prints what came out as JSON.
// usage: node fake_dom_judge.js <payload.json> <scenario: render | appeal | appeal-blocked | ai-twin | hero | hero-demo[-norender|-hidden] | saidvsdid | fixaudit> <app js files in APP_FILES order...>
'use strict';
const fs = require('fs');
const vm = require('vm');

const [payloadPath, scenario, ...files] = process.argv.slice(2);

class FakeNode {
  constructor(tag, text) {
    this.tagName = tag.toUpperCase(); this.nodeType = tag === '#text' ? 3 : 1; this.childNodes = []; this.parentNode = null;
    this.attributes = {}; this.style = {}; this.dataset = {}; this._text = text || ''; this.className = ''; this.hidden = false;
    this.id = ''; this.value = ''; this.checked = false;
    const self = this;
    this.classList = {
      contains: c => self.className.split(/\s+/).includes(c),
      add: c => self.setClass(c, true), remove: c => self.setClass(c, false),
      toggle: (c, on) => self.setClass(c, on === undefined ? !self.classList.contains(c) : !!on),
    };
  }
  setClass(c, on) { const s = new Set(this.className.split(/\s+/).filter(Boolean)); if (on) s.add(c); else s.delete(c); this.className = [...s].join(' '); return on; }
  get textContent() { return this.nodeType === 3 ? this._text : this.childNodes.map(n => n.textContent).join(''); }
  set textContent(v) {
    if (this.nodeType === 3) { this._text = String(v); return; }
    this.replaceChildren(); if (String(v) !== '') this.append(String(v));
  }
  setAttribute(k, v) {
    v = String(v); this.attributes[k] = v;
    if (k === 'id') this.id = v; else if (k === 'class') this.className = v; else if (k === 'value') this.value = v;
    else if (k.startsWith('data-')) this.dataset[k.slice(5).replace(/-(\w)/g, (_, c) => c.toUpperCase())] = v;
  }
  getAttribute(k) { return k === 'id' ? (this.id || null) : (k in this.attributes ? this.attributes[k] : null); }
  removeAttribute(k) { delete this.attributes[k]; }
  append(...ns) { ns.forEach(n => this.appendChild(typeof n === 'string' ? new FakeNode('#text', n) : n)); }
  appendChild(n) { if (n.parentNode) n.remove(); n.parentNode = this; this.childNodes.push(n); return n; }
  replaceChildren(...ns) { this.childNodes.forEach(n => { n.parentNode = null; }); this.childNodes = []; this.append(...ns); }
  remove() { const p = this.parentNode; if (p) { p.childNodes = p.childNodes.filter(n => n !== this); this.parentNode = null; } }
  get children() { return this.childNodes.filter(n => n.nodeType === 1); }
  get firstChild() { return this.childNodes[0] || null; }
  focus() { document.activeElement = this; }
  click() { if (this.onclick) this.onclick({ preventDefault() {}, stopPropagation() {}, target: this }); }
  scrollIntoView() {}
  addEventListener() {}
  querySelector(sel) { return this.querySelectorAll(sel)[0] || null; }
  querySelectorAll(sel) { const out = []; walk(this, n => { if (n !== this && matches(n, sel)) out.push(n); }); return out; }
}
function walk(n, fn) { fn(n); n.childNodes.forEach(c => walk(c, fn)); }
function matches(n, sel) {   // enough for the page: "tag", ".class", "[name=x]"
  if (n.nodeType !== 1) return false;
  if (sel[0] === '.') return n.classList.contains(sel.slice(1));
  const a = /^\[(\w+)=(\w+)\]$/.exec(sel); if (a) return n.getAttribute(a[1]) === a[2];
  return n.tagName === sel.toUpperCase();
}
function makeStorage(isBlocked) {
  const m = new Map();
  const guard = () => { if (isBlocked) throw new Error('SecurityError: storage blocked'); };
  return { getItem: k => { guard(); return m.has(k) ? m.get(k) : null; }, setItem: (k, v) => { guard(); m.set(k, String(v)); },
    removeItem: k => { guard(); m.delete(k); }, clear: () => { guard(); m.clear(); } };
}

const document = { body: new FakeNode('body'), activeElement: null,
  createElement: t => new FakeNode(t), createElementNS: (_, t) => new FakeNode(t), createTextNode: t => new FakeNode('#text', String(t)),
  getElementById: id => { let hit = null; walk(document.body, n => { if (!hit && n.id === id) hit = n; }); return hit; },
  querySelectorAll: sel => document.body.querySelectorAll(sel), addEventListener() {} };
const viewJudge = new FakeNode('main'); viewJudge.id = 'view-judge'; document.body.append(viewJudge);
const downloads = [];
const storage = makeStorage(scenario === 'appeal-blocked');
const errors = [];
const timers = [];   // hero-demo: setTimeout callbacks run by the scenario on a fake clock
const isHeroDemo = scenario.startsWith('hero-demo');
if (scenario === 'hero-demo-hidden') document.hidden = true;   // tab in the background when the page loads
const context = vm.createContext({
  document, window: { localStorage: storage, addEventListener() {} }, localStorage: storage, console,
  Blob: class { constructor(parts, opts) { this.text = parts.join(''); this.type = (opts || {}).type; } },
  URL: { createObjectURL: b => { downloads.push(b); return 'blob:fake/' + downloads.length; }, revokeObjectURL() {} },
  setTimeout: isHeroDemo ? (f, ms) => { timers.push([f, ms || 0]); return timers.length; } : () => 0, clearTimeout() {},
  location: { hash: '#judge', pathname: '/index.html', search: isHeroDemo ? '?demo=1' : '' }, history: { replaceState() {} },
  __downloads: downloads, __errors: errors, __timers: timers,
  requestAnimationFrame: scenario === 'hero-demo-norender' ? () => 0 : scenario === 'saidvsdid' ? f => { f(); return 0; } : undefined,   // norender: frames never fire; saidvsdid: the code panel scrolls in a frame
});

const scenarios = {
  render: `
    openJudge();
    const sections = {};
    $('view-judge').querySelectorAll('section').forEach(s => {
      const bad = s.querySelectorAll('.j-empty').find(n => /^Not available/.test(n.textContent));
      sections[s.id] = { text: s.textContent, error: bad ? (bad.title || 'error') : null };
    });
    globalThis.__out = { sections, home: $('view-judge').querySelector('.j-home').textContent,
      appeal_buttons: $('view-judge').querySelectorAll('.j-apbtn').length, what_if_lines: $('view-judge').querySelectorAll('.j-whatif').length };`,
  passport: `
    openJudge();
    const root = $('view-judge'); const sec = $('js-modules'); const rows = sec.querySelectorAll('.j-pass-row');
    rows[0].click();
    globalThis.__out = { error: sec.querySelector('.j-empty') ? sec.querySelector('.j-empty').textContent : null,
      rows: rows.length, modules_text: sec.textContent, panel: $('j-code').textContent,
      rule_breaks: $('j-code').querySelectorAll('.j-rulebreak').length, quiz: sec.querySelectorAll('.j-quiz').length };`,
  appeal: `
    openJudge();
    const root = $('view-judge'); const card = root.querySelectorAll('.j-card')[0]; const btn = card.querySelector('.j-apbtn');
    const submit = form => form.onsubmit({ preventDefault() {} });
    btn.click();
    const form = card.querySelector('form'); const inputs = form.querySelectorAll('input');
    const focusedFirstRadio = document.activeElement === inputs[0];
    inputs.filter(i => i.attributes.type === 'radio').forEach((r, i) => { r.checked = i === 3; });   // "other" ...
    submit(form);                                                                                       // ... without details
    const err = form.querySelector('.j-apf-err');
    const afterError = { shown: !err.hidden, text: err.textContent, stored: localStorage.getItem(appealStoreKey()) };
    form.querySelector('[name=details]').value = '  generated code, we never edit it ';
    form.querySelector('[name=by]').value = 'Ziya';
    submit(form);
    const bar = root.querySelector('.j-apbar');
    const afterSubmit = { stored: JSON.parse(localStorage.getItem(appealStoreKey())), name: localStorage.getItem(APPEAL_NAME_KEY),
      card_muted: card.classList.contains('is-appealed'), button: btn.textContent, form_closed: !card.querySelector('form'),
      focus_on_button: document.activeElement === btn, rows_muted: root.querySelectorAll('tr').filter(r => r.classList.contains('is-appealed')).length,
      bar_hidden: bar.hidden, bar: bar.textContent, panel: root.querySelector('.j-userapps').textContent };
    bar.querySelector('button').click();
    const file = JSON.parse(__downloads[0].text);
    btn.click();                                                                                        // undo
    const afterUndo = { stored: JSON.parse(localStorage.getItem(appealStoreKey())), card_muted: card.classList.contains('is-appealed'),
      button: btn.textContent, bar_hidden: bar.hidden };
    globalThis.__out = { focusedFirstRadio, afterError, afterSubmit, file, download_type: __downloads[0].type, afterUndo, key: appealStoreKey() };`,
  hero: `
    openJudge();
    const hero = $('view-judge').querySelector('.j-hero'); const err = $('js-hero');
    globalThis.__out = { error: err ? err.textContent : null, panels: hero ? hero.querySelectorAll('.j-hp').map(p => p.textContent) : [],
      badge: hero ? (hero.querySelector('.j-hr-badge') || {}).textContent : null,
      bar_titles: hero ? hero.querySelectorAll('.j-sl-bar').map(b => b.attributes.title) : [],
      ticks: hero ? hero.querySelectorAll('.j-sl-tick').map(t => [t.attributes.title, t.style.left]) : [], timers: __timers.length };`,
  'hero-demo': `
    let now = 0; Date.now = () => now;
    openJudge();
    const hero = $('view-judge').querySelector('.j-hero');
    const atStart = hero.querySelectorAll('.j-count').map(c => c.textContent);
    const playing = [];
    for (let i = 0; i < 5000 && __timers.length; i++) {
      const [f, ms] = __timers.shift(); now += Math.max(ms, 16); f();
      const on = hero.querySelectorAll('.j-hp').findIndex(p => p.classList.contains('is-playing'));
      if (on >= 0 && playing[playing.length - 1] !== on) playing.push(on);
    }
    globalThis.__out = { atStart, atEnd: hero.querySelectorAll('.j-count').map(c => c.textContent), playing, ms: now, left: __timers.length,
      still_playing: hero.querySelectorAll('.j-hp').some(p => p.classList.contains('is-playing')) };`,
  saidvsdid: `
    openJudge();
    const s = $('js-saidvsdid'); const cards = s.querySelectorAll('.svd-card');
    const ev = cards.length ? cards[0].querySelectorAll('.j-ev') : [];
    if (ev.length) ev[0].click();
    const code = $('j-code');
    const nav = $('view-judge').querySelectorAll('nav')[0];
    const d = J.change.dsm; const k = d.cells.findIndex(c => c.s === 'new');
    const bad = s.querySelector('.j-empty');
    globalThis.__out = { err: bad ? bad.title : null, text: s.textContent, cards: cards.length, evidence: ev.length, code: code ? code.textContent : '',
      nav: nav ? nav.textContent : '', cell: k >= 0 ? dsmCellText(d, d.cells[k]) : null,
      box: k >= 0 && svdCellBox(d.modules[d.cells[k].r].id, d.modules[d.cells[k].c].id) ? svdCellBox(d.modules[d.cells[k].r].id, d.modules[d.cells[k].c].id).textContent : null,
      restored: !Object.keys(D.code || {}).some(x => /@/.test(x)) };`,
};
scenarios['ai-twin'] = `
    openJudge();
    const box = $('js-ai-twin'); const chart = () => box.querySelector('.j-tw-chart').textContent;
    const btn = box.querySelector('.j-tw-toggle'); const before = chart(); const pressed0 = btn.getAttribute('aria-pressed');
    btn.click();
    globalThis.__out = { text: box.textContent, before, after: chart(), pressed0, pressed1: btn.getAttribute('aria-pressed'),
      button: btn.textContent, links: box.querySelectorAll('a').map(a => a.href), details: box.querySelectorAll('details').length,
      panel: $('js-ai-risk').textContent };`;
// fixaudit: How it works page built by shell.js (fake), Fix Audit mounts once at its end (frontend/js/judge/fix_audit.js)
scenarios.fixaudit = `
    const how = el('main'); how.id = 'view-how'; const art = el('article', 'doc'); art.append(el('h1', null, 'How it works')); how.append(art);
    document.body.append(how);
    faMountIfReady(how); const before = !!$('how-fix-audit');
    how.dataset.ready = '1'; faMountIfReady(how); faMountIfReady(how);
    const s = $('how-fix-audit'); const kids = art.children;
    globalThis.__out = { before, mounted: art.querySelectorAll('section').filter(n => n.id === 'how-fix-audit').length, last: kids[kids.length - 1] === s,
      text: s.textContent, counts: s.querySelector('.fa-counts') ? s.querySelector('.fa-counts').textContent : null,
      badges: s.querySelectorAll('.fa-case').map(r => r.querySelector('.j-verdict').textContent),
      rows: s.querySelectorAll('.fa-case').map(r => r.textContent), links: s.querySelectorAll('a').map(a => a.href),
      empty: s.querySelector('.j-empty') ? s.querySelector('.j-empty').textContent : null };`;
scenarios['hero-demo-norender'] = scenarios['hero-demo-hidden'] = scenarios['hero-demo'];
scenarios['appeal-blocked'] = scenarios.appeal.replace(/localStorage\.getItem\([^)]*\)\)?/g, 'null');
// passport-map: map box -> group facts + module chips -> chip -> passport; Enter on a one-module box; Modules list, filter, quote click, quiz
scenarios['fixplan-ec'] = `
    (D.judge.findings || []).slice(0, Math.min(3, F.length)).forEach((c, k) => JCARD.set(F[k].id, c));   // toy ids differ: pin cards 0..2
    const idx = F.map((f, i) => i).filter(i => jcardOf(F[i]));
    const cards = idx.map(i => evidenceCard(i));
    const plans = cards.map(b => b.querySelectorAll('details').find(n => n.classList.contains('ec-plan')) || null);
    const secs = cards.map(b => b.querySelectorAll('details').find(n => n.classList.contains('ec-sec')) || null);
    const detailClasses = cards.map(b => b.querySelectorAll('details').map(n => n.className));
    if ($('view-judge')) $('view-judge').hidden = true;   // as in template.html: the Judge view is hidden in the redesign
    const codeCalls = []; const realShow = Code.show; Code.show = (...a) => { codeCalls.push(a.slice(0, 3)); return null; };
    secLink({ file: 'build.gradle', start: 12, end: 12 }).querySelector('button').click(); Code.show = realShow;
    globalThis.__out = { n: cards.length, plans: plans.map(d => d ? { summary: d.querySelector('summary').textContent, open: !!d.open, text: d.textContent } : null),
      secs: secs.map(d => d ? { summary: d.querySelector('summary').textContent, open: !!d.open, text: d.textContent, id: d.querySelector('section').id } : null), detailClasses, codeCalls };`;
// fixproof-ec: Fix Proof block on the evidence cards (frontend/js/judge/fix_proof.js); toy ids differ: pin judge cards 0..2 as in fixplan-ec
scenarios['fixproof-ec'] = `
    (D.judge.findings || []).slice(0, Math.min(3, F.length)).forEach((c, k) => JCARD.set(F[k].id, c));
    const idx = F.map((f, i) => i).filter(i => jcardOf(F[i]));
    const cards = idx.map(i => evidenceCard(i));
    const detailClasses = cards.map(b => b.querySelectorAll('details').map(n => n.className));
    const proofs = cards.map(b => {
      const d = b.querySelectorAll('details').find(n => n.classList.contains('ec-proof')); if (!d) return null;
      const diff = d.querySelector('.fp-diff');
      return { cid: jcardOf(F[idx[cards.indexOf(b)]]).id, open: !!d.open, cls: d.className, summary: d.querySelector('summary').textContent, text: d.textContent,
        gates: d.querySelectorAll('.fp-gate').map(g => [g.dataset.gate, g.className]), levels: d.querySelectorAll('.fp-level').map(l => l.className),
        rows: diff ? diff.children.map(r => r.className) : [], copy: d.querySelectorAll('.fp-copy').length, download: d.querySelectorAll('.fp-download').length,
        atts: d.querySelectorAll('.fp-att').map(a => a.querySelector('summary').textContent), imgs: d.querySelectorAll('img').length,
        live: d.querySelectorAll('.fp-live').map(x => x.dataset.fid), apply: (d.querySelector('.fp-apply') || {}).textContent || null };
    });
    const ok = cards.map(b => b.querySelectorAll('details').find(n => n.classList.contains('ec-proof')));
    const btn = ok.find(Boolean) ? ok.find(Boolean).querySelector('.fp-download') : null; if (btn) btn.click();
    const proofParents = ok.map(d => d ? d.parentNode.className : null);   // the block sits directly in the card's text column
    globalThis.__out = { n: cards.length, detailClasses, proofs, proofParents, downloads: __downloads.map(x => ({ type: x.type, head: x.text.slice(0, 40), len: x.text.length })) };`;
scenarios['passport-map'] = `
    globalThis.requestAnimationFrame = () => 0;   // the code panel scrolls to the cited line in a frame; frames never fire here
    openJudge();
    const sec = $('js-modules'); const code = () => $('j-code'); const names = () => sec.querySelectorAll('.j-pass-row').map(r => r.querySelector('b').textContent);
    const boxes = $('j-map') ? $('j-map').querySelectorAll('.j-box') : [];
    const many = boxes.find(b => passportsInGroup(b.dataset.g).length >= 2), one = boxes.find(b => passportsInGroup(b.dataset.g).length === 1);
    const out = { boxes: boxes.length };
    if (many) {
      many.click(); const chips = code().querySelectorAll('.j-pass-chip');
      out.group = { text: code().textContent, chips: chips.map(c => c.querySelector('span').textContent), order: code().children.map(n => n.className || n.tagName),
        slot_empty: code().querySelector('.j-pass-slot').childNodes.length === 0 };
      if (chips.length > 1) {
        chips[1].click(); const slot = code().querySelector('.j-pass-slot');
        out.chip = { slot: slot.textContent, rung: slot.querySelector('.j-prung').textContent, pressed: chips.map(c => c.getAttribute('aria-pressed')), panel: code().textContent };
      }
    }
    if (one) {
      one.onkeydown({ key: 'Enter', preventDefault() {} }); const slot = code().querySelector('.j-pass-slot');
      out.single = { chips: code().querySelectorAll('.j-pass-chip').length, slot: slot ? slot.textContent : null };
    }
    out.rows = names();
    const check = sec.querySelector('input'); check.checked = true; check.onchange(); out.rows_new = names(); check.checked = false; check.onchange();
    for (const r of sec.querySelectorAll('.j-pass-row')) { r.click(); if (code().querySelector('.j-pass-qbtn')) break; }
    out.passport = code().textContent; out.links = code().querySelectorAll('.j-ev').map(b => b.textContent);
    out.rule_breaks = code().querySelectorAll('.j-rulebreak').length;
    code().querySelectorAll('.j-pass-link').forEach(b => b.click());
    const q = code().querySelector('.j-pass-qbtn');
    if (q) { q.click(); const back = code().querySelector('.j-pass-back'); out.quote_click = { panel: code().textContent, back: !!back }; if (back) { back.click(); out.back = code().textContent; } }
    const bad = sec.querySelector('.j-empty'); out.err = bad && /^Not available/.test(bad.textContent) ? (bad.title || 'error') : null;
    out.summary = (sec.querySelector('.j-pass-sum') || {}).textContent || null; out.llmoff = (sec.querySelector('.j-pass-llmoff') || {}).textContent || null;
    const quiz = sec.querySelector('.j-quiz'); const key = quiz ? quiz.querySelector('.j-quiz-key') : null;
    out.quiz = quiz ? { open: 'open' in quiz.attributes, questions: quiz.querySelector('.j-quiz-qs') ? quiz.querySelector('.j-quiz-qs').children.length : 0,
      options: quiz.querySelectorAll('.j-quiz-opts').map(u => u.children.length), key_nested: !!key && key.parentNode === quiz,
      key_open: !!key && 'open' in key.attributes, key: key ? key.textContent : null, human: (quiz.querySelector('.j-quiz-human') || {}).textContent || null } : null;
    globalThis.__out = out;`;

const app = files.map(f => fs.readFileSync(f, 'utf8')).join('\n');
const code = `const D = ${fs.readFileSync(payloadPath, "utf8")};\n${app}\n{\n${scenarios[scenario]}\n}`;  // block: scenario names must not clash with page globals
vm.runInContext(code, context, { filename: 'judge-page.js' });
process.stdout.write(JSON.stringify(context.__out));
