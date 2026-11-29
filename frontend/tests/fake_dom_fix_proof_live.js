// Renders the live "Generate patch" control (frontend/js/judge/fix_proof_live.js) in node with a tiny fake DOM (FakeNode
// as in fake_dom_xray_live.js), a stubbed fetch and timers run by hand. Prints what came out as JSON.
// usage: node fake_dom_fix_proof_live.js <file|server|sections|disabled|refused> <app js files...>
//   file      page opened as file://            -> muted hint only, no fetch
//   server    127.0.0.1 + health enabled        -> button, POST, 2 polls, minimal verdict + fixproof:updated event
//   sections  as server, with fix_proof.js's fpBuildProofSections / fpBuildSummary stubbed -> panel sections replaced
//   disabled  health says fix_proof.enabled=false -> "restart with --fix-proof" hint
//   refused   POST answers 400 not_eligible      -> the reason, button enabled again
//   ineligible health lists the finding in not_eligible -> no button, calm reason, the cards that can, summary 'not eligible'
'use strict';
const fs = require('fs');
const vm = require('vm');

const [scenario, ...files] = process.argv.slice(2);

class FakeNode {
  constructor(tag, text) {
    this.tagName = tag.toUpperCase(); this.nodeType = tag === '#text' ? 3 : 1; this.childNodes = []; this.parentNode = null;
    this.attributes = {}; this.style = {}; this.dataset = {}; this._text = text || ''; this.className = ''; this.hidden = false;
    this.id = ''; this.value = ''; this.disabled = false; this.listeners = {};
    const self = this;
    this.classList = {
      contains: c => self.className.split(/\s+/).includes(c),
      add: c => self.setClass(c, true), remove: c => self.setClass(c, false),
      toggle: (c, on) => self.setClass(c, on === undefined ? !self.classList.contains(c) : !!on),
    };
  }
  setClass(c, on) { const s = new Set(this.className.split(/\s+/).filter(Boolean)); if (on) s.add(c); else s.delete(c); this.className = [...s].join(' '); return on; }
  get textContent() { return this.nodeType === 3 ? this._text : this.childNodes.map(n => n.textContent).join(''); }
  set textContent(v) { if (this.nodeType === 3) { this._text = String(v); return; } this.replaceChildren(); if (String(v) !== '') this.append(String(v)); }
  set innerHTML(v) { throw new Error('innerHTML used'); }
  setAttribute(k, v) {
    v = String(v); this.attributes[k] = v;
    if (k === 'id') this.id = v; else if (k === 'class') this.className = v; else if (k === 'value') this.value = v;
    else if (k.startsWith('data-')) this.dataset[k.slice(5).replace(/-(\w)/g, (_, c) => c.toUpperCase())] = v;
  }
  getAttribute(k) { if (k === 'id') return this.id || null; if (k === 'class') return this.className; return k in this.attributes ? this.attributes[k] : null; }
  removeAttribute(k) { delete this.attributes[k]; }
  append(...ns) { ns.forEach(n => this.appendChild(typeof n === 'string' ? new FakeNode('#text', n) : n)); }
  appendChild(n) { if (n.parentNode) n.remove(); n.parentNode = this; this.childNodes.push(n); return n; }
  insertBefore(n, ref) {
    if (n.parentNode) n.remove(); n.parentNode = this;
    const k = ref ? this.childNodes.indexOf(ref) : -1; if (k < 0) this.childNodes.push(n); else this.childNodes.splice(k, 0, n); return n;
  }
  replaceChildren(...ns) { this.childNodes.forEach(n => { n.parentNode = null; }); this.childNodes = []; this.append(...ns); }
  remove() { const p = this.parentNode; if (p) { p.childNodes = p.childNodes.filter(n => n !== this); this.parentNode = null; } }
  get children() { return this.childNodes.filter(n => n.nodeType === 1); }
  get firstChild() { return this.childNodes[0] || null; }
  focus() { document.activeElement = this; }
  click() { if (this.onclick && !this.disabled) this.onclick({ preventDefault() {}, stopPropagation() {}, target: this }); }
  addEventListener(t, f) { (this.listeners[t] = this.listeners[t] || []).push(f); }
  dispatchEvent(ev) { for (let n = this; n; n = ev.bubbles ? n.parentNode : null) (n.listeners[ev.type] || []).forEach(f => f(ev)); return true; }
  querySelector(sel) { return this.querySelectorAll(sel)[0] || null; }
  querySelectorAll(sel) { const out = []; walk(this, n => { if (n !== this && matches(n, sel)) out.push(n); }); return out; }
}
function walk(n, fn) { fn(n); n.childNodes.forEach(c => walk(c, fn)); }
function matches(n, sel) {   // "tag" or ".class"
  if (n.nodeType !== 1) return false;
  if (sel[0] === '.') return n.classList.contains(sel.slice(1));
  return n.tagName === sel.toUpperCase();
}
const document = { body: new FakeNode('body'), activeElement: null,
  createElement: t => new FakeNode(t), createElementNS: (_, t) => new FakeNode(t), createTextNode: t => new FakeNode('#text', String(t)),
  getElementById: id => { let hit = null; walk(document.body, n => { if (!hit && n.id === id) hit = n; }); return hit; },
  querySelectorAll: sel => document.body.querySelectorAll(sel), addEventListener() {}, removeEventListener() {} };
document.documentElement = new FakeNode('html');

const JOB = 'abcdef123456';
const STAGES = [['packet', 'Build packet'], ['llm', 'AI writes edits'], ['apply', 'Apply edits'], ['reanalyze', 'Re-analyze (L1)'],
  ['jdt', 'Source compile (L2)'], ['gradle', 'Gradle compile (L3)']];
const stages = states => STAGES.map(([key, label], i) => ({ key, label, state: states[i], ms: states[i] === 'done' ? 1200 : null, text: '' }));
const running = { id: JOB, kind: 'fix_proof', state: 'running', elapsed: 9.4, attempt: 2, detail: 'attempt 2 after G5',
  stages: stages(['done', 'running', 'pending', 'pending', 'pending', 'pending']), result: null, error: null };
const PROOF = { finding: { id: 'file:0dc58104' }, verdict: { status: 'verified', label: 'VERIFIED · structural + source-level compile', level: 2 },
  patch: { files: [{ path: 'a/TeamResource.java', status: 'modified', added: 12, removed: 70 }, { path: 'a/TeamService.java', status: 'modified', added: 60, removed: 2 }] },
  cost: { calls: 2, cache_hits: 0, usd: 0.0712 }, diff: 'diff --git a/x b/x\n', accepted_attempt: 2 };
const done = Object.assign({}, running, { state: 'done', elapsed: 31.5, stages: stages(['done', 'done', 'done', 'done', 'done', 'skipped']), result: PROOF });
const calls = []; const timers = []; const errors = []; const events = [];
let polls = 0;
const reply = (status, data) => Promise.resolve({ status, json: () => Promise.resolve(data) });
function fetch(url, opt) {
  calls.push({ url, method: (opt && opt.method) || 'GET', body: opt && opt.body ? JSON.parse(opt.body) : null, ct: opt && opt.headers ? opt.headers['Content-Type'] : null });
  if (url === '/api/health') return reply(200, { ok: true, fix_proof: Object.assign({ enabled: scenario !== 'disabled', model: 'claude-sonnet-5-5', budget_usd: 2, spent_usd: polls ? 0.07 : 0, build_env: 'not prepared' },
    scenario === 'ineligible' ? { eligible: ['file:aaaa1111', 'file:bbbb2222'], not_eligible: { 'file:0dc58104': 'the class is too large for one patch' },
      eligible_targets: [{ id: 'file:bbbb2222', position: 7, file: 'src/b/UserService.java' }, { id: 'file:aaaa1111', position: 2, file: 'src/a/TeamResource.java' }] }
      : { eligible: ['file:0dc58104'], not_eligible: { 'cycle:12345678': 'no single-file fix' }, eligible_targets: [] }) });
  if (url === '/api/fix-proof') {
    if (scenario === 'refused') return reply(400, { error: { code: 'not_eligible', message: 'No patch for this finding: a package cycle has no single-file fix.', hint: 'Fix Proof handles design findings.' } });
    return reply(202, { job: JOB });
  }
  if (url === `/api/jobs/${JOB}`) { polls += 1; return reply(200, polls < 2 ? running : done); }
  return reply(404, {});
}
const loc = scenario === 'file' ? { protocol: 'file:', hostname: '', hash: '', pathname: '/x/index.html', search: '' }
  : { protocol: 'http:', hostname: '127.0.0.1', host: '127.0.0.1:8780', hash: '', pathname: '/', search: '' };
const context = vm.createContext({
  document, window: { addEventListener() {} }, location: loc, fetch,
  console: { log: console.log, warn() {}, error: (...a) => errors.push(a.map(String).join(' ')) },
  setTimeout: f => { timers.push(f); return timers.length; }, clearTimeout() {}, requestAnimationFrame: () => 0,
  CustomEvent: class { constructor(type, init) { this.type = type; this.detail = (init || {}).detail; this.bubbles = !!(init || {}).bubbles; } },
});
const stubs = scenario === 'sections' ? `
function fpBuildProofSections(proof) { return [el('p', 'fp-new', 'NEW ' + proof.verdict.label), null]; }
function fpBuildSummary(proof) { return el('summary', 'fp-sum', 'Fix Proof · ' + proof.verdict.status); }` : '';
const app = files.map(f => fs.readFileSync(f, 'utf8')).join('\n');
vm.runInContext(`const D = { fix_proof: { by_finding: {} } };\n${app}\n${stubs}\nthis.__D = D;`, context, { filename: 'fix-proof-live-page.js' });

// the panel fix_proof.js builds: details.ec-proof > summary + div.fp-body > [div.fp-live slot, old proof section]
const details = new FakeNode('details'); details.className = 'ec-proof is-muted';
const summary = new FakeNode('summary'); summary.textContent = 'Fix Proof · not generated yet';
const body = new FakeNode('div'); body.className = 'fp-body';
const slot = new FakeNode('div'); slot.className = 'fp-live';
const oldSection = new FakeNode('p'); oldSection.className = 'fp-old'; oldSection.textContent = 'OLD proof';
body.append(slot, oldSection); details.append(summary, body); document.body.append(details);
details.addEventListener('fixproof:updated', ev => events.push(ev.detail.finding));

const tick = () => new Promise(r => setImmediate(r));
const runTimers = () => { const t = timers.splice(0); t.forEach(f => f()); };
(async () => {
  const out = { errors };
  out.isLiveBefore = vm.runInContext('fpIsLive()', context);
  vm.runInContext('fpLiveMount', context)(slot, 'file:0dc58104', null);
  for (let i = 0; i < 5; i++) await tick();
  out.isLiveAfter = vm.runInContext('fpIsLive()', context);
  out.slotText = slot.textContent;
  const btn = slot.querySelector('.fp-live-go');
  out.button = btn ? btn.textContent : null;
  out.summaryText = details.querySelector('summary').textContent; out.bodyText = body.textContent;
  if (btn) {
    btn.click();
    out.disabledWhileRunning = btn.disabled;
    for (let i = 0; i < 4; i++) await tick();
    runTimers(); for (let i = 0; i < 4; i++) await tick();                      // poll 1: running
    out.progressText = slot.textContent;
    out.stageClasses = slot.querySelectorAll('.xl-step').map(n => n.className);
    out.detail = (slot.querySelector('.fp-live-detail') || { textContent: null }).textContent;
    runTimers(); for (let i = 0; i < 6; i++) await tick();                      // poll 2: done
    out.finalText = slot.textContent;
    out.bodyText = body.textContent;
    out.summaryText = details.querySelector('summary').textContent;
    out.detailsClass = details.className;
    out.buttonAfter = btn.textContent; out.disabledAfter = btn.disabled;
    out.diffHref = (slot.querySelector('a') || { getAttribute: () => null }).getAttribute('href');
    out.events = events;
    out.remembered = !!context.__D.fix_proof.by_finding['file:0dc58104'];
  }
  out.calls = calls; out.polls = polls;
  process.stdout.write(JSON.stringify(out));
})();
