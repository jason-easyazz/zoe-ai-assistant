/*
 * Panel voice session on the estate (ZOE_VOICE_SESSION) — no browser, no network.
 *
 * Part A runs the REAL connectPushWebSocket from js/touch-ui-executor.js against a fake WebSocket: a
 *   voice_session / voice_card frame for THIS panel is relayed as a window event; one with no panel_id or another
 *   panel's id is dropped (unlike voice:*, absent is not "any panel": the frame carries one member's data); voice:*
 *   handling is unchanged.
 * Part B runs the REAL js/touch-voice-session.js against a DOM shim whose innerHTML setter throws (rows are set with
 *   textContent only): the "<name> · voice" badge, the private card with the real rows, a card for another member
 *   ignored, everything private gone on close, the privacy-safe card, and the PIN-path card fading on its own.
 */
const fs = require('fs');
const path = require('path');
const assert = require('assert');
const vm = require('vm');

const execSrc = fs.readFileSync(path.join(__dirname, 'js/touch-ui-executor.js'), 'utf8');
const vsSrc = fs.readFileSync(path.join(__dirname, 'js/touch-voice-session.js'), 'utf8');
const homeHtml = fs.readFileSync(path.join(__dirname, 'touch/home.html'), 'utf8');

function makeClock() {
  let now = 0; let seq = 0; const timers = new Map();
  return {
    setTimeout(fn, ms) { const id = ++seq; timers.set(id, { at: now + (ms || 0), fn }); return id; },
    clearTimeout(id) { timers.delete(id); },
    advance(ms) {
      const end = now + ms;
      for (;;) {
        let next = null;
        for (const [id, t] of timers) if (t.at <= end && (!next || t.at < next[1].at)) next = [id, t];
        if (!next) break;
        timers.delete(next[0]); now = next[1].at; next[1].fn();
      }
      now = end;
    },
  };
}

// ── Part A: the executor relay ────────────────────────────────────────────────
function extract(name) {
  const start = execSrc.indexOf('function ' + name + '(');
  assert(start >= 0, 'missing function ' + name);
  let depth = 0;
  for (let j = execSrc.indexOf('{', start); j < execSrc.length; j++) {
    if (execSrc[j] === '{') depth++;
    else if (execSrc[j] === '}' && --depth === 0) return execSrc.slice(start, j + 1);
  }
  throw new Error('unbalanced braces for ' + name);
}
function constValue(name) {
  const m = execSrc.match(new RegExp('const ' + name + '\\s*=\\s*(\\d+);'));
  assert(m, 'missing const ' + name);
  return Number(m[1]);
}

{
  const clock = makeClock();
  const sockets = [];
  function FakeWS(url) { this.url = url; this.sent = []; this.readyState = 1; sockets.push(this); }
  FakeWS.prototype.send = function (d) { this.sent.push(d); };
  const relayed = [];
  const done = [];
  class CE { constructor(type, init) { this.type = type; this.detail = init && init.detail; } }
  const env = {
    state: { panelId: 'zoe-touch-pi', pushWs: null, pushPing: null, pushRetry: null, pushAttempts: 0, unloading: false },
    PUSH_PING_MS: constValue('PUSH_PING_MS'),
    PUSH_RETRY_MAX_MS: constValue('PUSH_RETRY_MAX_MS'),
    window: { location: { protocol: 'https:', host: 'zoe.local' }, dispatchEvent: (e) => relayed.push(e) },
    CustomEvent: CE,
    WebSocket: FakeWS,
    setTimeout: clock.setTimeout, clearTimeout: clock.clearTimeout,
    setInterval: () => 1, clearInterval() {},
    console: { warn() {}, log() {} },
    // The real matcher's rule for a KNOWN identity: only this panel's ids match; '' matches anything.
    panelMatches: (id) => !String(id || '').trim() || String(id).trim() === 'zoe-touch-pi',
    panelMatchesStrict: (id) => String(id || '').trim() === 'zoe-touch-pi',
    addressedToThisPanel: () => false,
    panelMatchesAuthTarget: () => true,
    setOrbMode() {}, showAmbientStatus: undefined, _attemptVoiceNavigation() {},
    VoiceOverlay: { onListeningStarted() {}, onTranscript() {}, onThinking() {}, onResponding() {}, onDone: (d) => done.push(d) },
  };
  const names = Object.keys(env);
  const fns = new Function(...names,
    extract('schedulePushReconnect') + '\n' + extract('connectPushWebSocket') +
    '\nreturn { connectPushWebSocket };')(...names.map((n) => env[n]));
  fns.connectPushWebSocket();
  const ws = sockets[0];
  const send = (type, data) => ws.onmessage({ data: JSON.stringify({ type, data }) });

  send('voice_session', { panel_id: 'zoe-touch-pi', state: 'open', member_id: 'casey', display_name: 'Casey' });
  assert.strictEqual(relayed.length, 1);
  assert.strictEqual(relayed[0].type, 'zoe:voice-session');
  assert.strictEqual(relayed[0].detail.member_id, 'casey');
  send('voice_card', { panel_id: 'zoe-touch-pi', member_id: 'casey', kind: 'calendar', private: true, items: [] });
  assert.strictEqual(relayed.length, 2);
  assert.strictEqual(relayed[1].type, 'zoe:voice-card');
  // Absent panel_id: dropped (since A11, 2026-10-18, a voice:* frame without one is dropped too — checked below).
  send('voice_card', { member_id: 'casey', kind: 'calendar', private: true, items: [{ text: 'Dentist' }] });
  send('voice_card', { panel_id: 'kitchen-panel', member_id: 'casey', kind: 'calendar', private: true, items: [] });
  send('voice_session', { panel_id: 'kitchen-panel', state: 'open', member_id: 'dana' });
  assert.strictEqual(relayed.length, 2, 'a private frame without THIS panel\'s id must never be relayed');
  send('voice:done', { text: 'ok' });
  assert.strictEqual(done.length, 0, 'a voice:* frame that names no panel is a turn on SOME panel: never acted on (A11)');
  send('voice:done', { panel_id: 'kitchen-panel', text: 'ok' });
  assert.strictEqual(done.length, 0, 'another panel\'s voice:* frame is ignored');
  send('voice:done', { panel_id: 'zoe-touch-pi', text: 'ok' });
  assert.strictEqual(done.length, 1, 'this panel\'s voice:* frame is handled');
}

// ── Part B: the estate badge + cards ─────────────────────────────────────────
function makeDom() {
  const all = new Set();
  const docListeners = {};
  function makeEl(tag) {
    const attrs = {};
    const el = {
      tagName: tag, id: '', className: '', children: [], parentNode: null, _text: '', listeners: {},
      setAttribute(k, v) { attrs[k] = String(v); }, getAttribute(k) { return k in attrs ? attrs[k] : null; },
      appendChild(c) { c.parentNode = el; el.children.push(c); all.add(c); return c; },
      removeChild(c) { el.children = el.children.filter((x) => x !== c); c.parentNode = null; all.delete(c); return c; },
      addEventListener(t, fn) { (el.listeners[t] = el.listeners[t] || []).push(fn); },
      contains(n) { return n === el || el.children.some((c) => c.contains(n)); },
      get textContent() { return el._text + el.children.map((c) => c.textContent).join(''); },
      set textContent(v) { el._text = String(v); },
      set innerHTML(_v) { throw new Error('innerHTML used: rows must be set with textContent'); },
    };
    return el;
  }
  const head = makeEl('head'); const body = makeEl('body');
  const document = {
    head, body, documentElement: head,
    createElement: makeEl,
    addEventListener(t, fn) { (docListeners[t] = docListeners[t] || []).push(fn); },
    getElementById: (id) => [...all].find((e) => e.id === id) || null,
  };
  return { document, all, docListeners };
}

function bootVs(src) {
  const clock = makeClock();
  const { document, docListeners } = makeDom();
  const listeners = {};
  const window = { addEventListener: (t, fn) => { (listeners[t] = listeners[t] || []).push(fn); } };
  const ctx = { window, document, setTimeout: clock.setTimeout, clearTimeout: clock.clearTimeout, String, Array };
  vm.createContext(ctx);
  vm.runInContext(src || vsSrc, ctx);
  const fire = (type, detail) => (listeners[type] || []).forEach((fn) => fn({ detail }));
  const byId = (id) => document.getElementById(id);
  const fireDoc = (type, e) => (docListeners[type] || []).forEach((fn) => fn(e || {}));
  return { fire, fireDoc, byId, clock, window };
}

{
  const s = bootVs();
  const P = 'zoe-touch-pi';
  s.fire('zoe:voice-session', { panel_id: P, state: 'open', member_id: 'casey', display_name: 'Casey', badge: 'voice' });
  assert.strictEqual(s.byId('zvs-badge').textContent, 'Casey · voice');
  s.fire('zoe:voice-card', { panel_id: P, member_id: 'casey', kind: 'calendar', private: true, title: 'Your calendar',
    subtitle: 'today', items: [{ text: 'Dentist', meta: '9 AM' }, { text: '<img src=x onerror=alert(1)>', meta: '' }] });
  const card = s.byId('zvs-card');
  assert(card, 'private card shown inside the session');
  assert(card.textContent.includes('Dentist') && card.textContent.includes('9 AM'));
  assert(card.textContent.includes('<img src=x onerror=alert(1)>'), 'markup in a row is text, never HTML');
  assert.strictEqual(card.getAttribute('data-member'), 'casey');
  // A card for ANOTHER member while casey's session is open is never shown.
  s.fire('zoe:voice-card', { panel_id: P, member_id: 'dana', kind: 'lists', private: true, title: 'x', items: [{ text: 'secret' }] });
  assert(!s.byId('zvs-card').textContent.includes('secret'));
  // A renewed session does NOT extend the card: it has its own lifetime (45 s), so it can never sit there for minutes.
  s.clock.advance(30000);
  s.fire('zoe:voice-session', { panel_id: P, state: 'renewed', member_id: 'casey', display_name: 'Casey' });
  assert(s.byId('zvs-card'), 'a private card is still up inside its lifetime, even after a renew');
  s.clock.advance(15001);
  assert.strictEqual(s.byId('zvs-card'), null, 'a private card under an open session fades after 45 s (the stuck-card bug)');
  s.fire('zoe:voice-card', { panel_id: P, member_id: 'casey', kind: 'calendar', private: true, title: 'Your calendar', items: [{ text: 'Dentist' }] });
  // Close: badge AND every private card go.
  s.fire('zoe:voice-session', { panel_id: P, state: 'closed', member_id: 'casey', reason: 'unverified_voice' });
  assert.strictEqual(s.byId('zvs-badge'), null);
  assert.strictEqual(s.byId('zvs-card'), null, 'private rows must disappear when the session closes');
  assert.strictEqual(s.window.ZoeVoiceSession.state().open, false);
}

{
  const s = bootVs();
  const P = 'zoe-touch-pi';
  // The privacy-safe card: body only, no rows, and it fades.
  s.fire('zoe:voice-card', { panel_id: P, kind: 'locked', private: false, title: 'This is private',
    body: "Say it again so I know it's you, or unlock with your PIN.", items: [{ text: 'leak' }] });
  const lc = s.byId('zvs-card');
  assert(lc && lc.textContent.includes('Say it again') && !lc.textContent.includes('leak'));
  s.clock.advance(20001);
  assert.strictEqual(s.byId('zvs-card'), null, 'the locked card is a hint, not a fixture');
  // A private card without a member id is never shown.
  s.fire('zoe:voice-card', { panel_id: P, kind: 'calendar', private: true, items: [{ text: 'x' }] });
  assert.strictEqual(s.byId('zvs-card'), null);
  // PIN path (no voice session): the card shows, then fades on its own.
  s.fire('zoe:voice-card', { panel_id: P, member_id: 'casey', kind: 'reminders', private: true, title: 'Your reminders', items: [] , empty: 'No reminders set.' });
  assert(s.byId('zvs-card').textContent.includes('No reminders set.'));
  s.clock.advance(90001);
  assert.strictEqual(s.byId('zvs-card'), null);
  // The card can land a moment BEFORE its session's open frame: it still has a lifetime, and still goes on close.
  s.fire('zoe:voice-card', { panel_id: P, member_id: 'casey', kind: 'calendar', private: true, title: 'c', items: [{ text: 'Dentist' }] });
  s.fire('zoe:voice-session', { panel_id: P, state: 'open', member_id: 'casey', display_name: 'Casey' });
  s.clock.advance(20000);
  assert(s.byId('zvs-card'), 'an early card is not cut short by its own session frame');
  s.fire('zoe:voice-session', { panel_id: P, state: 'renewed', member_id: 'casey', display_name: 'Casey' });
  s.clock.advance(26001);                                // 46 s after the open: the session lifetime, not the 90 s PIN one, and a renew did not extend it
  assert.strictEqual(s.byId('zvs-card'), null, 'an early card takes the 45 s session lifetime once its session opens');
  s.fire('zoe:voice-card', { panel_id: P, member_id: 'casey', kind: 'reminders', private: true, title: 'c', items: [{ text: 'Dentist' }] });
  s.fire('zoe:voice-session', { panel_id: P, state: 'closed', member_id: 'casey', reason: 'timeout' });
  assert.strictEqual(s.byId('zvs-card'), null);
  // An early private card for ONE member, then a session opens for ANOTHER: the card is gone at once (never 45 s of A's rows for B).
  s.fire('zoe:voice-card', { panel_id: P, member_id: 'casey', kind: 'reminders', private: true, title: 'c', items: [{ text: 'Dentist' }] });
  assert(s.byId('zvs-card'), 'the early card shows');
  s.fire('zoe:voice-session', { panel_id: P, state: 'open', member_id: 'robin', display_name: 'Robin' });
  assert.strictEqual(s.byId('zvs-card'), null, 'an early card for one member closes when another member\'s session opens');
  s.fire('zoe:voice-session', { panel_id: P, state: 'closed', member_id: 'robin', reason: 'timeout' });
  // A locked card is cleared when the member's session opens.
  s.fire('zoe:voice-card', { panel_id: P, kind: 'locked', private: false, title: 't', body: 'b' });
  s.fire('zoe:voice-session', { panel_id: P, state: 'open', member_id: 'casey', display_name: 'Casey' });
  assert.strictEqual(s.byId('zvs-card'), null);
}

// The card's member is readable (the panel's own list is no member's; a member's card names them). Since #2762 THIS script drops
// a member's card when ANOTHER member's session opens, and keeps it when the same member's does.
{
  const P = 'zoe-touch-pi';
  const s = bootVs();
  s.fire('zoe:voice-card', { panel_id: P, member_id: 'casey', kind: 'reminders', private: true, title: 'r', items: [{ text: 'Dentist' }] });
  assert.strictEqual(s.window.ZoeVoiceSession.cardMember(), 'casey');
  s.fire('zoe:voice-session', { panel_id: P, state: 'open', member_id: 'casey', display_name: 'Casey' });
  assert(s.byId('zvs-card'), 'the same member\'s session keeps their card');
  s.fire('zoe:voice-session', { panel_id: P, state: 'open', member_id: 'dana', display_name: 'Dana' });
  assert.strictEqual(s.byId('zvs-card'), null, 'another member\'s session closes the card (main, #2762)');
  const t = bootVs();
  t.fire('zoe:voice-card', { panel_id: P, kind: 'locked', private: false, title: 't', body: 'b' });
  assert.strictEqual(t.window.ZoeVoiceSession.cardMember(), '', 'a card that is no member\'s has no member');
}

// ── Part C: a spoken request with a built screen opens it; every overlay card has a lifetime ─────────────────────
const P2 = 'zoe-touch-pi';
function openSession(s, who) { s.fire('zoe:voice-session', { panel_id: P2, state: 'open', member_id: who || 'casey', display_name: 'Casey' }); }
function privCard(kind) { return { panel_id: P2, member_id: 'casey', kind, private: true, title: 'T', items: [{ text: 'Eggs' }] }; }

// The REAL page hook from home.html, run against stubs.
function bootHook(over, mutate) {
  const m = homeHtml.match(/window\.__zoeVoiceCardScreen=function\(d\)\{[\s\S]*?armAutoHome\(\);return true;\};/);
  assert(m, 'home.html must define window.__zoeVoiceCardScreen');
  const shown = [];
  const env = Object.assign({
    window: {}, shown,
    DOMAIN_SCREEN: { calendar: 'day', lists: 'list' }, FULL: { day: {}, list: {} }, CARD: {},
    sessionMember: () => ({ user_id: 'Casey', role: 'user' }),
    sid: () => 'page-session', _lst: { sel: null }, _voiceScreen: false, armAutoHome: () => {},
    show: (id) => shown.push(id),
  }, over || {});
  const src = mutate ? mutate(m[0]) : m[0];   // `mutate` is for in-test controls: a weakened hook must make a check fail
  if (mutate) assert.notStrictEqual(src, m[0], 'the control must actually change the hook');
  new Function(...Object.keys(env), src)(...Object.values(env));
  return { hook: env.window.__zoeVoiceCardScreen, shown, lst: env._lst };
}

{ // C1: a private lists card opens the list screen and draws NO overlay (control: drop the hook call in onCard).
  const s = bootVs(); const h = bootHook(); s.window.__zoeVoiceCardScreen = h.hook;
  openSession(s); s.fire('zoe:voice-card', privCard('lists'));
  assert.deepStrictEqual(h.shown, ['list']);
  assert.strictEqual(s.byId('zvs-card'), null, 'no generic overlay over the built list screen');
}
function isoDay(offset) { const n = new Date(); n.setDate(n.getDate() + (offset || 0)); return n.getFullYear() + '-' + ('0' + (n.getMonth() + 1)).slice(-2) + '-' + ('0' + n.getDate()).slice(-2); }
function calCard(start, end) { return Object.assign(privCard('calendar'), start === undefined ? {} : { start_date: start, end_date: end === undefined ? start : end }); }
{ // C2: a private calendar card ABOUT TODAY opens the day screen, no overlay.
  const s = bootVs(); const h = bootHook(); s.window.__zoeVoiceCardScreen = h.hook;
  openSession(s); s.fire('zoe:voice-card', calCard(isoDay(0)));
  assert.deepStrictEqual(h.shown, ['day']); assert.strictEqual(s.byId('zvs-card'), null);
}
{ // C2b: a calendar card about ANOTHER day or a range keeps the card with the rows that were asked for: the day screen shows today only
  //      (control: drop the `d.kind==='calendar'` date check in home.html and tomorrow opens the day screen).
  for (const card of [calCard(isoDay(1)), calCard(isoDay(0), isoDay(6)), calCard(isoDay(-1)), calCard(), calCard('')]) {
    const s = bootVs(); const h = bootHook(); s.window.__zoeVoiceCardScreen = h.hook;
    openSession(s); s.fire('zoe:voice-card', card);
    assert.deepStrictEqual(h.shown, [], 'not today -> no screen: ' + JSON.stringify([card.start_date, card.end_date]));
    assert(s.byId('zvs-card'), 'not today -> the card that holds the requested rows');
  }
}
{ // C3: another kind (reminders) still draws the card and opens nothing.
  const s = bootVs(); const h = bootHook(); s.window.__zoeVoiceCardScreen = h.hook;
  openSession(s); s.fire('zoe:voice-card', privCard('reminders'));
  assert.deepStrictEqual(h.shown, []); assert(s.byId('zvs-card'), 'reminders keep the card');
}
{ // C4: fallbacks keep today's card: no hook (not home.html), screen missing, guest panel, a different signed-in member.
  const s0 = bootVs(); openSession(s0); s0.fire('zoe:voice-card', privCard('lists'));
  assert(s0.byId('zvs-card'), 'no page hook -> the card');
  for (const over of [{ FULL: {} }, { sessionMember: () => null }, { sessionMember: () => ({ user_id: 'dana' }) }]) {   // none of these cards is household
    const s = bootVs(); const h = bootHook(over); s.window.__zoeVoiceCardScreen = h.hook;
    openSession(s); s.fire('zoe:voice-card', privCard('lists'));
    assert.deepStrictEqual(h.shown, []); assert(s.byId('zvs-card'), 'declined -> the overlay card, as before');
  }
}
{ // C5: a card for the PRIVACY path: a locked (non-private) card never goes through the screen hook.
  const s = bootVs(); const h = bootHook(); s.window.__zoeVoiceCardScreen = h.hook;
  s.fire('zoe:voice-card', { panel_id: P2, kind: 'lists', private: false, title: 'x', body: 'b' });
  assert.deepStrictEqual(h.shown, []);
}
{ // C6: lifetime: 45 s with the session open (control: restore `if (!d.private) ... else if (!state.open)`).
  const s = bootVs(); openSession(s); s.fire('zoe:voice-card', privCard('reminders'));
  s.clock.advance(44000); assert(s.byId('zvs-card'));
  s.clock.advance(1001); assert.strictEqual(s.byId('zvs-card'), null);
}
{ // C7: a new turn (wake) clears it; so does a tap outside; a tap INSIDE does not.
  const s = bootVs(); openSession(s); s.fire('zoe:voice-card', privCard('reminders'));
  s.fireDoc('zoe:voice:wake'); assert.strictEqual(s.byId('zvs-card'), null, 'wake clears the card');
  s.fire('zoe:voice-card', privCard('reminders'));
  s.fireDoc('pointerdown', { target: s.byId('zvs-card').children[0] }); assert(s.byId('zvs-card'), 'tap inside keeps it');
  s.fireDoc('pointerdown', { target: { id: 'elsewhere' } }); assert.strictEqual(s.byId('zvs-card'), null, 'tap outside clears it');
}
{ // C8: navigation clears it: show() in home.html calls ZoeVoiceSession.clearCard (control: remove that line); and it works.
  assert(/function show\(id\)\{[\s\S]*?ZoeVoiceSession\.clearCard\(\)/.test(homeHtml), 'show() must clear the overlay card');
  const s = bootVs(); openSession(s); s.fire('zoe:voice-card', privCard('reminders'));
  s.window.ZoeVoiceSession.clearCard(); assert.strictEqual(s.byId('zvs-card'), null);
}
{ // C9: close and member change still clear private content; the x still works.
  const s = bootVs(); openSession(s); s.fire('zoe:voice-card', privCard('reminders'));
  s.fire('zoe:voice-session', { panel_id: P2, state: 'open', member_id: 'dana', display_name: 'Dana' });
  assert.strictEqual(s.byId('zvs-card'), null, 'member change clears private rows');
  s.fire('zoe:voice-card', Object.assign(privCard('reminders'), { member_id: 'dana' }));
  const x = s.byId('zvs-card').children[0].children[1]; x.listeners.click[0]();
  assert.strictEqual(s.byId('zvs-card'), null, 'x closes');
  s.fire('zoe:voice-card', Object.assign(privCard('reminders'), { member_id: 'dana' }));
  s.fire('zoe:voice-session', { panel_id: P2, state: 'closed', member_id: 'dana' });
  assert.strictEqual(s.byId('zvs-card'), null, 'session close clears private rows');
}

{ // C10: KIOSK (guest page session) + a HOUSEHOLD list: opens the list screen, selects that list, no overlay.
  // Control: drop `house` from the `!mine&&!house` test in home.html -> the card is drawn.
  const s = bootVs(); const h = bootHook({ sessionMember: () => null }); s.window.__zoeVoiceCardScreen = h.hook;
  openSession(s); s.fire('zoe:voice-card', Object.assign(privCard('lists'), { list_id: 'l-house', household: true }));
  assert.deepStrictEqual(h.shown, ['list']); assert.strictEqual(h.lst.sel, 'l-house', 'lands on that list');
  assert.strictEqual(s.byId('zvs-card'), null);
}
{ // C11: KIOSK + a PERSONAL list: the card (with its lifetime), nothing selected or opened.
  const s = bootVs(); const h = bootHook({ sessionMember: () => null }); s.window.__zoeVoiceCardScreen = h.hook;
  openSession(s); s.fire('zoe:voice-card', Object.assign(privCard('lists'), { list_id: 'l-mine', household: false }));
  assert.deepStrictEqual(h.shown, []); assert.strictEqual(h.lst.sel, null); assert(s.byId('zvs-card'));
  s.clock.advance(45001); assert.strictEqual(s.byId('zvs-card'), null, 'and it expires');
  // a card with no household field (an older server) is treated as personal
  const s2 = bootVs(); const h2 = bootHook({ sessionMember: () => null }); s2.window.__zoeVoiceCardScreen = h2.hook;
  openSession(s2); s2.fire('zoe:voice-card', privCard('lists')); assert.deepStrictEqual(h2.shown, []); assert(s2.byId('zvs-card'));
}
{ // C12: KIOSK + a calendar card ABOUT TODAY: always the card (the guest day screen would not show the member's own events), even if
  //      marked household. The card carries today's dates so the date check passes and the member check is what refuses.
  const today = Object.assign(calCard(isoDay(0)), { household: true });
  const s = bootVs(); const h = bootHook({ sessionMember: () => null }); s.window.__zoeVoiceCardScreen = h.hook;
  openSession(s); s.fire('zoe:voice-card', today);
  assert.deepStrictEqual(h.shown, []); assert(s.byId('zvs-card'));
  // the same for a different signed-in member
  const o = bootVs(); const ho = bootHook({ sessionMember: () => ({ user_id: 'dana' }) }); o.window.__zoeVoiceCardScreen = ho.hook;
  openSession(o); o.fire('zoe:voice-card', today);
  assert.deepStrictEqual(ho.shown, []); assert(o.byId('zvs-card'));
  // Controls: with the household allowance widened past lists, or the member check dropped, this same card DOES open the day screen.
  for (const weaken of [(src) => src.replace("var house=d.kind==='lists'&&d.household===true", 'var house=d.household===true'),
    (src) => src.replace('if(!mine&&!house)return false;', '')]) {
    const c = bootVs(); const hc = bootHook({ sessionMember: () => null }, weaken); c.window.__zoeVoiceCardScreen = hc.hook;
    openSession(c); c.fire('zoe:voice-card', today);
    assert.deepStrictEqual(hc.shown, ['day'], 'a weakened hook must be caught by this card');
  }
}
{ // C13: household card but the page has NO session at all: the card (the screen would only ask to sign in).
  const s = bootVs(); const h = bootHook({ sessionMember: () => null, sid: () => '' }); s.window.__zoeVoiceCardScreen = h.hook;
  openSession(s); s.fire('zoe:voice-card', Object.assign(privCard('lists'), { list_id: 'l-house', household: true }));
  assert.deepStrictEqual(h.shown, []); assert(s.byId('zvs-card'));
}
{ // C14: MEMBER page (as before): a personal list opens the screen and selects it.
  const s = bootVs(); const h = bootHook(); s.window.__zoeVoiceCardScreen = h.hook;
  openSession(s); s.fire('zoe:voice-card', Object.assign(privCard('lists'), { list_id: 'l-mine', household: false }));
  assert.deepStrictEqual(h.shown, ['list']); assert.strictEqual(h.lst.sel, 'l-mine'); assert.strictEqual(s.byId('zvs-card'), null);
}

// The REAL hook + the REAL responding handler + the REAL askShowAnswer + show()'s REAL card-clear line, wired as the page wires them.
function bootTurn(o) {
  o = o || {};
  const grab = (re, what) => { const m = homeHtml.match(re); assert(m, 'home.html must contain ' + what); return m[0]; };
  let hook = grab(/window\.__zoeVoiceCardScreen=function\(d\)\{[\s\S]*?armAutoHome\(\);return true;\};/, 'the card-screen hook');
  let ask = grab(/function askShowAnswer\(q,a\)\{[\s\S]*?_voiceScreen=true;armAutoHome\(\);[\s\S]*?\n  \}/, 'askShowAnswer');
  let clearLine = grab(/if\(!_keepTurnCard&&window\.ZoeVoiceSession&&window\.ZoeVoiceSession\.clearCard\)window\.ZoeVoiceSession\.clearCard\(\);/, 'the clear in show()');
  const responding = grab(/responding:function\(t,d\)\{[\s\S]*?askShowAnswer\(heardNow,t\);\},1200\);\}/, 'responding');
  for (const [name, fn] of Object.entries(o.mutate || {})) {
    const before = { hook, ask, clearLine }[name], after = fn(before);
    assert.notStrictEqual(after, before, 'the control must actually change ' + name);
    if (name === 'hook') hook = after; else if (name === 'ask') ask = after; else clearLine = after;
  }
  const s = bootVs(); const timers = [];
  const src = `
    var _cur='home',_askFallT=null,_turnTxt='',_keepTurnCard=false,_voiceScreen=false,_lst={sel:null},_ansTurn=0,_turnSeq=0,_pendCard=null;
    var DOMAIN_SCREEN={calendar:'day',lists:'list'},FULL={day:{},list:{},ask:{}},CARD={};
    var orb={classList:{add(){},remove(){}}},document={getElementById(){return null;}};
    function askShell(x){return x;} function dockHeard(){} function dockSaid(h,t){docked.push(t);} function armAutoHome(){} function voiceConvTouch(){}
    function show(id){ if(_askFallT){clearTimeout(_askFallT);_askFallT=null;} ${clearLine} _cur=id; shown.push(id); }
    ${ask}
    ${hook}
    var ev={ ${responding} };
    return { responding: ev.responding, cur: function(){return _cur;} };`;
  const shown = [], docked = [];
  const page = new Function('window', 'shown', 'docked', 'sessionMember', 'sid', 'setTimeout', 'clearTimeout', src)(
    s.window, shown, docked, o.sessionMember || (() => ({ user_id: 'Casey' })), () => 'page-session',
    (fn, ms) => { timers.push({ fn, ms }); return timers.length; }, (id) => { if (id) timers[id - 1] = null; });
  const runTimers = () => { for (let i = 0; i < timers.length; i++) { const t = timers[i]; timers[i] = null; if (t) t.fn(); } };
  s.window.__voiceArrivedAt = 0;
  return { s, page, shown, docked, runTimers };
}
{ // C15: the hook OPENS a screen, then the same turn's answer arrives: the screen stays and the answer goes in the dock.
  //      Run in both orders (card first; first sentence first). Control: without the arrival mark the panel flips to Ask.
  for (const cardFirst of [true, false]) {
    const t = bootTurn(); openSession(t.s);
    if (!cardFirst) t.page.responding('You have eggs.', {});
    t.s.fire('zoe:voice-card', privCard('lists'));
    t.page.responding(cardFirst ? 'You have eggs.' : 'And milk.', {}); t.runTimers();
    assert.deepStrictEqual(t.shown, ['list'], 'the opened screen stays (cardFirst=' + cardFirst + ')');
    assert.strictEqual(t.page.cur(), 'list'); assert(t.docked.length >= 1, 'the answer is shown in the dock');
  }
  const c = bootTurn({ mutate: { hook: (h) => h.replace('window.__voiceArrivedAt=Date.now();', '') } }); openSession(c.s);
  c.s.fire('zoe:voice-card', privCard('lists')); c.page.responding('You have eggs.', {}); c.runTimers();
  assert.deepStrictEqual(c.shown, ['list', 'ask'], 'control: with no arrival mark the answer takes the screen to Ask');
}
{ // C16: a read that KEEPS its card (another day's calendar; a personal list on a guest page) on Home: the answer moves to Ask and
  //      the card is still there. Controls: drop the keep flag in askShowAnswer, or the flag test in show(), and the card is deleted.
  const kept = [[calCard(isoDay(1)), undefined], [Object.assign(privCard('lists'), { list_id: 'l-mine', household: false }), () => null]];
  for (const [card, member] of kept) {
    const t = bootTurn({ sessionMember: member }); openSession(t.s);
    t.s.fire('zoe:voice-card', card); assert(t.s.byId('zvs-card'), 'the card is kept');
    t.page.responding('Here it is.', {}); t.runTimers();
    assert.deepStrictEqual(t.shown, ['ask'], 'the chat fallback still shows the answer on Ask');
    assert(t.s.byId('zvs-card'), 'the same turn\'s card survives its own answer');
    t.s.window.ZoeVoiceSession.clearCard(); assert.strictEqual(t.s.byId('zvs-card'), null);
  }
  for (const mutate of [{ ask: (a) => a.replace('_keepTurnCard=true;', '') }, { clearLine: (l) => l.replace('!_keepTurnCard&&', '') }]) {
    const c = bootTurn({ mutate }); openSession(c.s);
    c.s.fire('zoe:voice-card', calCard(isoDay(1))); c.page.responding('Here it is.', {}); c.runTimers();
    assert.strictEqual(c.s.byId('zvs-card'), null, 'control: without the keep the answer deletes the card');
  }
  // Later navigation still clears it (the keep flag is back off after askShowAnswer), and so does the next turn's transcript.
  assert(/_keepTurnCard=true;try\{show\('ask'\);\}finally\{_keepTurnCard=false;\}/.test(homeHtml), 'the keep is scoped to that one show()');
  assert(/transcript:function\(t\)\{[^\n]*\n\s*window\.__voiceArrivedAt=0;[^\n]*\n\s*if\(window\.ZoeVoiceSession&&window\.ZoeVoiceSession\.clearCard\)window\.ZoeVoiceSession\.clearCard\(\);/.test(homeHtml),
    'a new turn\'s transcript clears the last turn\'s card');
}

// The estate loads the script, before the executor that relays to it.
{
  const vsAt = homeHtml.indexOf('/js/touch-voice-session.js');
  const exAt = homeHtml.indexOf('/js/touch-ui-executor.js');
  assert(vsAt > 0 && exAt > vsAt, 'home.html must load touch-voice-session.js (before the executor)');
}

console.log('voice session: all checks passed');
