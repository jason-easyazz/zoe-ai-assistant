/*
 * The routine card on the estate (ZOE_ROUTINES + ZOE_VOICE_SESSION) — no browser, no network.
 *
 * Runs the REAL js/touch-voice-session.js + js/touch-routine-card.js against a DOM shim whose innerHTML setter throws (every
 * server string is textContent) and a fake fetch. Pins: one step in large type with Done / Not now; the token travels in the
 * X-Panel-Card HEADER only (never the URL or the body); the answer's next step replaces the old one and its new token is used
 * next; the end says "All done"; a refusal keeps the step and says so; another member's card is never drawn; the session closing
 * removes it; home.html loads the module before the executor; nothing says a streak, a score or a count.
 * Negative controls: RT_SRC=<mutated copy> (e.g. put the token in the URL, or drop the next step) -> red.
 */
const fs = require('fs');
const path = require('path');
const assert = require('assert');
const vm = require('vm');

const vsSrc = fs.readFileSync(path.join(__dirname, 'js/touch-voice-session.js'), 'utf8');
const rtSrc = fs.readFileSync(process.env.RT_SRC || path.join(__dirname, 'js/touch-routine-card.js'), 'utf8');
const homeHtml = fs.readFileSync(path.join(__dirname, 'touch/home.html'), 'utf8');

function makeDom() {
  const all = new Set();
  function makeEl(tag) {
    const attrs = {};
    const el = {
      tagName: String(tag).toUpperCase(), id: '', className: '', children: [], parentNode: null, _text: '', listeners: {},
      disabled: false,
      setAttribute(k, v) { attrs[k] = String(v); }, getAttribute(k) { return k in attrs ? attrs[k] : null; },
      appendChild(c) { c.parentNode = el; el.children.push(c); all.add(c); return c; },
      removeChild(c) { el.children = el.children.filter((x) => x !== c); c.parentNode = null; return c; },
      get firstChild() { return el.children[0] || null; },
      addEventListener(t, fn) { (el.listeners[t] = el.listeners[t] || []).push(fn); },
      click() { (el.listeners.click || []).forEach((fn) => fn({})); },
      get textContent() { return el._text + el.children.map((c) => c.textContent).join(''); },
      set textContent(v) { el._text = String(v); },
      set innerHTML(_v) { throw new Error('innerHTML used: server strings must be set with textContent'); },
    };
    return el;
  }
  const head = makeEl('head'); const body = makeEl('body');
  const document = { head, body, createElement: makeEl, getElementById: (id) => [...all].find((e) => e.id === id && attached(e)) || null };
  function attached(e) { let n = e; while (n.parentNode) n = n.parentNode; return n === body || n === head; }
  const find = (pred) => [...all].filter((e) => attached(e) && pred(e));
  return { document, find };
}

function boot(responses) {
  const { document, find } = makeDom();
  const listeners = {};
  const calls = [];
  const fetch = (url, opts) => {
    calls.push({ url, opts: opts || {} });
    const r = responses(calls.length, url, opts || {});
    return Promise.resolve({ ok: r.status >= 200 && r.status < 300, status: r.status, json: () => Promise.resolve(r.json || {}) });
  };
  const window = { addEventListener: (t, fn) => { (listeners[t] = listeners[t] || []).push(fn); },
    localStorage: { getItem: () => JSON.stringify({ session_id: 'sess-guest' }) } };
  const ctx = { window, document, fetch, setTimeout: () => 1, clearTimeout() {}, String, Array, JSON, Date, Promise };
  vm.createContext(ctx);
  vm.runInContext(vsSrc, ctx);
  vm.runInContext(rtSrc, ctx);
  const fire = (type, detail) => (listeners[type] || []).forEach((fn) => fn({ detail }));
  const buttons = () => find((e) => e.tagName === 'BUTTON' && /zrt-b/.test(e.className));
  const card = () => document.getElementById('zvs-card');
  return { fire, buttons, card, calls, find };
}

const flush = () => new Promise((r) => setImmediate(r));
const P = 'panel-x';
const frame = (extra) => Object.assign({ panel_id: P, member_id: 'member-k', kind: 'routine', private: true, title: 'Your routine',
  endpoint: '/api/routines/card', card_token: 'tok-1', step: { text: 'Brush teeth' }, end: '', done_label: 'Done',
  later_label: 'Not now' }, extra || {});
let passed = 0;
const ok = (c, m) => { assert.ok(c, m); passed += 1; };

(async () => {
  // 1. one step, two big buttons; a Done tap sends the token in the header only, then shows the next step with its new token
  let t = boot((n) => (n === 1 ? { status: 200, json: { ok: true, step: { text: 'Pack the bag' }, card_token: 'tok-2', end: '' } }
    : { status: 200, json: { ok: true, step: null, card_token: '', end: 'All done' } }));
  t.fire('zoe:voice-card', frame());
  ok(t.card() && /Brush teeth/.test(t.card().textContent), 'the step is shown');
  ok(t.buttons().map((b) => b.textContent).join('|') === 'Done|Not now', 'Done and Not now');
  t.buttons()[0].click();
  await flush(); await flush();
  const c1 = t.calls[0];
  ok(c1.url === '/api/routines/card' && c1.opts.headers['X-Panel-Card'] === 'tok-1', 'the token is in the header');
  ok(!/tok-1/.test(c1.url) && !/tok-1/.test(c1.opts.body) && JSON.parse(c1.opts.body).action === 'done', 'never in the URL or the body');
  ok(/Pack the bag/.test(t.card().textContent) && !/Brush teeth/.test(t.card().textContent), 'the next step replaces it');
  t.buttons()[0].click();
  await flush(); await flush();
  ok(t.calls[1].opts.headers['X-Panel-Card'] === 'tok-2', 'the new token is used next');
  ok(/All done/.test(t.card().textContent) && t.buttons().length === 0, 'All done at the end, no buttons');

  // 2. Not now sends "later"; a refusal keeps the step and says so
  t = boot(() => ({ status: 409, json: { detail: 'moved_on' } }));
  t.fire('zoe:voice-card', frame());
  t.buttons()[1].click();
  await flush(); await flush();
  ok(JSON.parse(t.calls[0].opts.body).action === 'later', 'Not now is later');
  ok(/Brush teeth/.test(t.card().textContent) && /didn/.test(t.card().textContent), 'a refusal keeps the step and says so');
  ok(t.buttons().every((b) => !b.disabled), 'the buttons work again');

  // 3. another member's card is never drawn under an open session; the session closing removes the card
  t = boot(() => ({ status: 200, json: {} }));
  t.fire('zoe:voice-session', { panel_id: P, state: 'open', member_id: 'member-a', display_name: 'A' });
  t.fire('zoe:voice-card', frame());
  ok(!t.card(), "another member's card is not drawn");
  t.fire('zoe:voice-card', frame({ member_id: 'member-a' }));
  ok(!!t.card(), 'the open member sees theirs');
  t.fire('zoe:voice-session', { panel_id: P, state: 'closed' });
  ok(!t.card(), 'the session closing removes it');

  // 3b. the OTHER arrival order (landing review of 0b05ff79): a private card shown while no session is open, then a DIFFERENT
  // member's session opens: the card goes. The same member's session keeps it. Control run: with the member check dropped
  // from onSession in touch-voice-session.js, the first member's card stays under the second member's session.
  t = boot(() => ({ status: 200, json: {} }));
  t.fire('zoe:voice-card', frame());
  ok(!!t.card(), 'a private card with no session open is drawn');
  t.fire('zoe:voice-session', { panel_id: P, state: 'open', member_id: 'member-a', display_name: 'A' });
  ok(!t.card(), "another member's session opening removes it");
  t = boot(() => ({ status: 200, json: {} }));
  t.fire('zoe:voice-card', frame());
  t.fire('zoe:voice-session', { panel_id: P, state: 'open', member_id: frame().member_id, display_name: 'K' });
  ok(!!t.card(), "the card's own member's session keeps it");
  t.fire('zoe:voice-session', { panel_id: P, state: 'renewed', member_id: 'member-a', display_name: 'A' });
  ok(!t.card(), 'the session changing member removes it');

  // 2b. a refusal answered with HTTP 200 and ok:false (another session ticked it first) keeps the step and shows the reason,
  // never a silent close (review threads). Control run: RT_SRC with the ok:false branch dropped removes the card.
  t = boot(() => ({ status: 200, json: { ok: false, said: 'That one\'s already sorted.', step: null, end: '', card_token: '' } }));
  t.fire('zoe:voice-card', frame());
  t.buttons()[0].click();
  await flush(); await flush();
  ok(!!t.card() && /Brush teeth/.test(t.card().textContent) && /already sorted/.test(t.card().textContent), 'kept, with the reason');
  ok(!/All done/.test(t.card().textContent), 'a refusal is never All done');

  // 2c. a double tap on Done or Not now is ONE tap (review thread on f60f4958, the class: every mutating button has an in-flight
  // guard). The answer is held back. Control run: RT_SRC with the ``state.busy`` check and the disabling dropped sends two.
  for (const i of [0, 1]) {
    t = boot(() => ({ status: 200, json: {} }));
    t.fire('zoe:voice-card', frame());
    const b = t.buttons()[i];
    const fetchHeld = t.calls;                                   // the boot's fetch records here; hold the answer by not flushing
    b.click(); b.click();
    ok(fetchHeld.length === 1, `a double tap on ${i ? 'Not now' : 'Done'} is one tap`);
    ok(t.buttons().every((x) => x.disabled), 'both buttons wait for the answer');
  }

  // 4. home.html loads the module ONLY when the panel config says routines are on (flag off = main: no fetch, no code); no streak /
  // score words anywhere in it. Control run: the static <script> tag back fails the first check.
  ok(!/<script src="\/js\/touch-routine-card\.js/.test(homeHtml), 'no static script tag');
  const iOn = homeHtml.indexOf('function routinesOn()'), iRt = homeHtml.indexOf('/js/touch-routine-card.js?v=');
  ok(iOn > 0 && iRt > iOn && iRt - iOn < 400, 'loaded by routinesOn()');
  ok(!/streak|score|points|stars|missed/i.test(rtSrc.replace(/\/\*[\s\S]*?\*\//, '')), 'no streaks, scores or counts');
  console.log(`routine card: ${passed} checks passed`);
})().catch((e) => { console.error(e); process.exit(1); });
