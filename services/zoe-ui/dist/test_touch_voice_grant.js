/*
 * A verified voice unlocks the screens you tap (server flag ZOE_VOICE_SESSION_SCREENS) — no browser, no network.
 * Record: docs/knowledge/voice-unlocks-screens.md.
 *
 * Part A  the REAL connectPushWebSocket (js/touch-ui-executor.js): a voice_screen frame is relayed as zoe:voice-screen only
 *         when it names THIS panel.
 * Part B  the REAL js/touch-voice-grant.js: the grant is held in memory only (storage shims throw), replaced for another
 *         member, dropped on close; every change is announced AFTER the state moved.
 * Part C  the REAL MEMBER + SESSCHECK + VGRANT blocks of touch/home.html in a vm: the grant rides on READS only and only for a
 *         guest page; the session key moves with it; a close or a member change clears private content AT ONCE and leaves a
 *         private screen for Home; a refused read is a sign-in BUTTON that opens the card with the likely member.
 * Part D  the REAL initAuthCard: with a preselect the PIN pad is up at once with that name picked; without one the names show
 *         and the pad waits for a tap (unchanged).
 * Part E  the page text: the people domain lands on Contacts only with the server's screens=1 (flag on), a voice_screen frame opens Contacts, the grant script loads.
 * Every part ends with NEGATIVE CONTROLS: the fault is planted into a copy of the source and the same check must go red.
 * Run: node services/zoe-ui/dist/test_touch_voice_grant.js
 */
const fs = require('fs');
const path = require('path');
const assert = require('assert');
const vm = require('vm');

const execSrc = fs.readFileSync(path.join(__dirname, 'js/touch-ui-executor.js'), 'utf8');
const grantSrc = fs.readFileSync(path.join(__dirname, 'js/touch-voice-grant.js'), 'utf8');
const HOME = fs.readFileSync(path.join(__dirname, 'touch/home.html'), 'utf8');
let n = 0;
function check(name, fn) { fn(); n++; console.log('ok  ' + name); }
function red(name, fn) { let threw = false; try { fn(); } catch (_e) { threw = true; } assert(threw, 'negative control stayed green: ' + name); n++; console.log('ok  control: ' + name); }
function plant(src, from, to) { assert(src.includes(from), 'control anchor missing: ' + from.slice(0, 70)); return src.replace(from, to); }
class CE { constructor(type, init) { this.type = type; this.detail = init && init.detail; } }

// ── Part A: the executor relays voice_screen for THIS panel only ─────────────────────────────────────────────────────
function extractFn(src, name) {
  const start = src.indexOf('function ' + name + '(');
  assert(start >= 0, 'missing function ' + name);
  let depth = 0;
  for (let j = src.indexOf('{', start); j < src.length; j++) {
    if (src[j] === '{') depth++;
    else if (src[j] === '}' && --depth === 0) return src.slice(start, j + 1);
  }
  throw new Error('unbalanced braces for ' + name);
}
function relayRun(src) {
  const sockets = []; const relayed = [];
  function FakeWS(url) { this.url = url; this.sent = []; this.readyState = 1; sockets.push(this); }
  FakeWS.prototype.send = function (d) { this.sent.push(d); };
  const cv = (name) => Number(src.match(new RegExp('const ' + name + '\\s*=\\s*(\\d+);'))[1]);
  const env = {
    state: { panelId: 'panel-a', pushWs: null, pushPing: null, pushRetry: null, pushAttempts: 0, unloading: false },
    PUSH_PING_MS: cv('PUSH_PING_MS'), PUSH_RETRY_MAX_MS: cv('PUSH_RETRY_MAX_MS'),
    window: { location: { protocol: 'https:', host: 'zoe.test' }, dispatchEvent: (e) => relayed.push(e) },
    CustomEvent: CE, WebSocket: FakeWS, setTimeout: () => 1, clearTimeout() {}, setInterval: () => 1, clearInterval() {},
    console: { warn() {}, log() {} },
    panelMatches: (id) => !String(id || '').trim() || String(id).trim() === 'panel-a',
    panelMatchesStrict: (id) => String(id || '').trim() === 'panel-a',
    addressedToThisPanel: () => false, panelMatchesAuthTarget: () => true,
    setOrbMode() {}, showAmbientStatus: undefined, _attemptVoiceNavigation() {},
    VoiceOverlay: { onListeningStarted() {}, onTranscript() {}, onThinking() {}, onResponding() {}, onDone() {} },
  };
  const names = Object.keys(env);
  const fns = new Function(...names, extractFn(src, 'schedulePushReconnect') + '\n' + extractFn(src, 'connectPushWebSocket') +
    '\nreturn { connectPushWebSocket };')(...names.map((k) => env[k]));
  fns.connectPushWebSocket();
  const send = (type, data) => sockets[0].onmessage({ data: JSON.stringify({ type, data }) });
  send('voice_screen', { screen: 'person' });
  send('voice_screen', { panel_id: 'panel-b', screen: 'person' });
  send('voice_screen', { panel_id: 'panel-a', screen: 'person' });
  // Session tags (flag on): A's late close after B opened is dropped; B's own close passes; untagged frames pass (flag off).
  send('voice_session', { panel_id: 'panel-a', state: 'open', member_id: 'member-a', session: 5 });
  send('voice_session', { panel_id: 'panel-a', state: 'open', member_id: 'member-b', session: 6 });
  send('voice_session', { panel_id: 'panel-a', state: 'closed', member_id: 'member-a', session: 5 });
  send('voice_session', { panel_id: 'panel-a', state: 'closed', member_id: 'member-b', session: 6 });
  send('voice_session', { panel_id: 'panel-a', state: 'open', member_id: 'member-a' });
  send('voice_session', { panel_id: 'panel-a', state: 'closed', member_id: 'member-a' });
  return relayed;
}
function relayChecks(src) {
  const r = relayRun(src);
  const screens = r.filter((e) => e.type === 'zoe:voice-screen');
  assert.strictEqual(screens.length, 1, 'only the frame naming THIS panel is relayed');
  assert.strictEqual(screens[0].detail.screen, 'person');
  const vs = r.filter((e) => e.type === 'zoe:voice-session').map((e) => e.detail.state + ':' + e.detail.member_id + ':' + (e.detail.session == null ? '-' : e.detail.session));
  assert.deepStrictEqual(vs, ['open:member-a:5', 'open:member-b:6', 'closed:member-b:6', 'open:member-a:-', 'closed:member-a:-'],
    'a late close for an older session is dropped; the current one and untagged frames pass');
}
check('A: a voice_screen frame is relayed as zoe:voice-screen only when it names THIS panel (absent / another panel dropped)', () => relayChecks(execSrc));
red('A: the executor without the voice_screen relay', () => relayChecks(plant(execSrc, " || msg.type === 'voice_screen')", ')')));
red('A: a late close for an older session relayed (it would take down the newer session)', () => relayChecks(plant(execSrc,
  'if (state.voiceSessionId != null && state.voiceSessionId !== _sess) _vsStale = true;', 'if (false) _vsStale = true;')));

// ── Part B: the grant holder ─────────────────────────────────────────────────────────────────────────────────────────────
function grantBox(src) {
  const listeners = {}; const events = [];
  const throwing = { getItem() { throw new Error('storage touched'); }, setItem() { throw new Error('storage touched'); } };
  const window = {
    addEventListener(t, fn) { (listeners[t] = listeners[t] || []).push(fn); },
    dispatchEvent(e) { events.push({ type: e.type, detail: e.detail, header: window.ZoeVoiceGrant.header() }); },
  };
  Object.defineProperty(window, 'localStorage', { get() { throw new Error('localStorage touched'); } });
  Object.defineProperty(window, 'sessionStorage', { get() { throw new Error('sessionStorage touched'); } });
  let now = 0; let seq = 0; const timers = new Map();
  const clock = {
    setTimeout(fn, ms) { const id = ++seq; timers.set(id, { at: now + (ms || 0), fn }); return id; },
    clearTimeout(id) { timers.delete(id); },
    advance(ms) { const end = now + ms; for (;;) { let nx = null; for (const [id, t] of timers) if (t.at <= end && (!nx || t.at < nx[1].at)) nx = [id, t];
      if (!nx) break; timers.delete(nx[0]); now = nx[1].at; nx[1].fn(); } now = end; },
  };
  const box = { window, CustomEvent: CE, localStorage: throwing, sessionStorage: throwing, setTimeout: clock.setTimeout, clearTimeout: clock.clearTimeout };
  vm.createContext(box); vm.runInContext(src, box);
  const emit = (t, d) => (listeners[t] || []).forEach((fn) => fn({ detail: d }));
  const frame = (d) => emit('zoe:voice-session', d);
  return { G: window.ZoeVoiceGrant, frame, events, emit, clock };
}
function grantChecks(src) {
  const b = grantBox(src);
  b.frame({ panel_id: 'panel-a', state: 'open', member_id: 'member-a', grant: 'g-one', expires_in_s: 120 });
  assert.strictEqual(b.G.header(), 'g-one'); assert.strictEqual(b.G.member(), 'member-a'); assert(b.G.live());
  assert.strictEqual(b.events.length, 1); assert.strictEqual(b.events[0].header, 'g-one', 'announced after the state moved');
  b.frame({ panel_id: 'panel-a', state: 'renewed', member_id: 'member-a', grant: 'g-one', expires_in_s: 120 });
  assert.strictEqual(b.events.length, 1, 'a renew with the same grant is not a change');
  b.frame({ panel_id: 'panel-a', state: 'open', member_id: 'member-b', grant: 'g-two', session: 6, expires_in_s: 120 });
  assert.strictEqual(b.G.header(), 'g-two'); assert.strictEqual(b.events[1].detail.changed_member, true);
  b.frame({ panel_id: 'panel-a', state: 'closed', member_id: 'member-a', reason: 'timeout', session: 5 });
  assert.strictEqual(b.G.header(), 'g-two', 'a late close for another session keeps the new grant');
  b.frame({ panel_id: 'panel-a', state: 'closed', member_id: 'member-b', reason: 'lock', session: 6 });
  assert.strictEqual(b.G.header(), '');
  b.frame({ panel_id: 'panel-a', state: 'open', member_id: 'member-b', grant: 'g-two', expires_in_s: 120 });
  b.frame({ panel_id: 'panel-a', state: 'closed', member_id: 'member-b', reason: 'lock' });
  assert.strictEqual(b.G.header(), ''); assert.strictEqual(b.G.member(), ''); assert(!b.G.live());
  assert.strictEqual(b.events[2].detail.closed, true);
  b.frame({ panel_id: 'panel-a', state: 'open', member_id: 'member-c' });       // flag off server side: no grant in the frame
  assert.strictEqual(b.G.header(), '', 'a frame without a grant carries none');
}
check('B: the grant is held in memory only, replaced for another member, gone on close; storage is never touched', () => grantChecks(grantSrc));
// The page's own clock and its reaction to a lost push socket (a `closed` frame that never arrives).
const OPEN = (exp, g) => ({ panel_id: 'panel-a', state: 'open', member_id: 'member-a', grant: g || 'g-one', session: 5, expires_in_s: exp });
function expiryChecks(src) {
  const b = grantBox(src);
  b.frame(OPEN(120));
  b.clock.advance(119000); assert(b.G.live(), 'still live a second before the deadline');
  b.clock.advance(1000);
  assert(!b.G.live() && b.G.header() === '', 'close frame lost: the grant is gone by the deadline');
  assert.strictEqual(b.events[b.events.length - 1].detail.closed, true, 'announced as a close, so the page clears and goes Home');
}
check('B: close frame lost: content gone by expiry (the page\'s own clock, from the server\'s expires_in_s)', () => expiryChecks(grantSrc));
red('B: no page clock (only a frame can end it)', () => expiryChecks(plant(grantSrc, 'deadlineT = setTimeout(end, Math.min(secs, MAX_S) * 1000);', 'deadlineT = null;')));
function dropChecks(src) {
  for (const [t, d] of [['zoe:push-closed', undefined], ['zoe:push-dropped', undefined], ['zoe:push-frame', { type: 'connected' }]]) {
    const b = grantBox(src);
    b.frame(OPEN(120));
    b.emit('zoe:push-frame', { type: 'alarms_ringing_beat' });                 // any other frame changes nothing
    assert(b.G.live());
    b.emit(t, d);
    assert(!b.G.live(), 'push dropped (' + t + '): the grant is gone at once');
    assert.strictEqual(b.events[b.events.length - 1].detail.closed, true);
  }
}
check('B: push dropped: content gone at once (close, replaced/stopped socket, and the reconnect hello)', () => dropChecks(grantSrc));
red('B: a dropped push socket ignored', () => dropChecks(plant(grantSrc, "    window.addEventListener('zoe:push-closed', end);\n", '')));
red('B: a reconnect that keeps the old grant', () => dropChecks(plant(grantSrc, "if (e && e.detail && e.detail.type === 'connected') end();", '')));
function renewChecks(src) {
  const b = grantBox(src);
  b.frame(OPEN(120));
  b.clock.advance(100000);
  b.frame(Object.assign(OPEN(120), { state: 'renewed' }));                    // a verified turn: the deadline moves to t=220 s
  b.clock.advance(119000); assert(b.G.live(), 'the renew moved the deadline');
  b.clock.advance(1000); assert(!b.G.live(), 'and it still ends at the new deadline');
  assert.deepStrictEqual(Object.keys(b.G).sort(), ['header', 'live', 'member'], 'the page has no way to extend a grant');
  const c = grantBox(src);
  c.frame(Object.assign(OPEN(120), { expires_in_s: undefined }));
  assert(!c.G.live(), 'a frame without a server deadline grants nothing');
  c.frame(OPEN(5000)); c.clock.advance(900000); assert(!c.G.live(), 'never longer than the server TTL ceiling');
}
check('B: a renew moves the deadline but the page cannot', () => renewChecks(grantSrc));
red('B: a renew that keeps the old deadline', () => renewChecks(plant(grantSrc, '            if (deadlineT) clearTimeout(deadlineT);\n            deadlineT = setTimeout', '            deadlineT = setTimeout')));
red('B: a grant with no server deadline accepted', () => renewChecks(plant(grantSrc, "d.grant && d.member_id && secs > 0)", "d.grant && d.member_id)")));
red('B: a late close for another session dropping the new grant', () => grantChecks(plant(grantSrc,
  "if (d.state === 'closed' && d.session != null && st.session != null && String(d.session) !== st.session) return;", '')));
red('B: a grant kept after the session closed', () => grantChecks(plant(grantSrc, "            st.grant = ''; st.member = '';", '')));
red('B: a grant written to localStorage', () => grantChecks(plant(grantSrc, 'st.grant = d.grant; st.member = String(d.member_id);',
  "st.grant = d.grant; st.member = String(d.member_id); window.localStorage.setItem('g', d.grant);")));

// ── Part C: the page blocks ──────────────────────────────────────────────────────────────────────────────────────────────
function block(text, name) { const m = new RegExp('// ' + name + '-BEGIN[\\s\\S]*?// ' + name + '-END').exec(text); assert(m, name + ' block missing'); return m[0]; }
function pageBox(text, opts) {
  opts = opts || {};
  const els = {}; const shown = []; const authCalls = []; const winL = {}; const docL = {};
  ['hToday', 'ctGrid', 'ctAZ', 'ctDetail', 'lstItems', 'memBody', 'tcBody', 'setSecs'].forEach((id) => { els[id] = { innerHTML: '<b>private ' + id + '</b>', onclick: () => {} }; });
  let grant = opts.grant || ''; let member = opts.member || null;
  const box = {
    JSON, String, Object, Date, Promise,
    localStorage: { getItem: (k) => (k === 'zoe_session' ? (member ? JSON.stringify(member) : JSON.stringify({ session_id: 'G1', role: 'guest', user_id: 'guest' })) : (k === 'zoe_last_member' ? 'member-last' : null)) },
    sid: () => (member ? member.session_id : 'G1'),
    document: { getElementById: (id) => els[id] || null, addEventListener(t, fn) { (docL[t] = docL[t] || []).push(fn); } },
    window: {
      ZoeVoiceGrant: { header: () => grant, live: () => !!grant },
      ZoeVoiceSession: { state: () => ({ open: !!opts.vsMember, member_id: opts.vsMember || '' }) },
      __showAuthCard: (o) => authCalls.push(o),
      addEventListener(t, fn) { (winL[t] = winL[t] || []).push(fn); },
    },
    esc: (s) => String(s == null ? '' : s).replace(/[&<>"]/g, (c) => ({ '&': '&amp;', '<': '&lt;', '>': '&gt;', '"': '&quot;' })[c]),
    loadErr: (w, e) => (e && e.message === 'auth' ? 'Sign in to see your ' + w + '.' : 'Couldn’t load your ' + w + '.'),
    estClose() {}, _tmMemo: {}, _lst: {}, _calEvents: {}, setInterval: () => 1,
    show(id) { shown.push(id); box._cur = id; }, _cur: opts.cur || 'person',
  };
  vm.createContext(box);
  vm.runInContext(block(text, 'MEMBER') + '\n' + block(text, 'SESSCHECK') + '\n' + block(text, 'VGRANT'), box);
  return {
    box, els, shown, authCalls,
    setGrant(g) { grant = g; }, setMember(m) { member = m; },
    fire(d) { (winL['zoe:voice-grant'] || []).forEach((fn) => fn({ detail: d })); },
    click(target) { (docL.click || []).forEach((fn) => fn({ target, stopPropagation() {}, preventDefault() {} })); },
    run: (code) => vm.runInContext(code, box),
  };
}
const MEMBER = { session_id: 'M1', role: 'user', user_id: 'member-a', username: 'member-a' };
function headerChecks(text) {
  const p = pageBox(text, { grant: 'g-one', expires_in_s: 120 });
  assert.strictEqual(p.run("JSON.stringify(vgRead('GET',{'X-Session-ID':'G1'}))"), JSON.stringify({ 'X-Session-ID': 'G1', 'X-Voice-Grant': 'g-one' }));
  ['POST', 'PUT', 'DELETE', 'PATCH'].forEach((m) => assert.strictEqual(p.run("vgRead('" + m + "',{})['X-Voice-Grant']"), undefined, m + ' must never carry the grant'));
  assert(p.run('sessKey()').endsWith('|g|vg-one'), 'the paint key is tied to the grant');
  p.setGrant('g-two'); assert(p.run('sessKey()').endsWith('|vg-two'));
  p.setGrant(''); assert(p.run('sessKey()').endsWith('|g'));
  const h = pageBox(text, { grant: 'g-one', cur: 'home' });
  assert.strictEqual(h.run("vgRead('GET',{})['X-Voice-Grant']"), undefined, 'the ambient Home never sends the grant');
  const m = pageBox(text, { grant: 'g-one', member: MEMBER });
  assert.strictEqual(m.run("vgRead('GET',{})['X-Voice-Grant']"), undefined, 'a PIN-signed-in member page never sends a grant');
}
check('C: the grant rides on GET reads only, never on a write, never beside a PIN member; the paint key moves with it', () => headerChecks(HOME));
red('C: a write that carries the grant', () => headerChecks(plant(HOME, "function vgRead(method,h){return method==='GET'?vgHdr(h):h;}", 'function vgRead(method,h){return vgHdr(h);}')));
red('C: the ambient Home sending the grant', () => headerChecks(plant(HOME, "if(g&&VG_SCREENS[_cur])h['X-Voice-Grant']=g;", "if(g)h['X-Voice-Grant']=g;")));
red('C: a paint key that ignores the grant', () => headerChecks(plant(HOME, "(sessionMember()?'|m':'|g'+vgKey())", "(sessionMember()?'|m':'|g')")));

function clearChecks(text) {
  for (const ev of [{ closed: true, live: false }, { changed_member: true, live: true }]) {
    const p = pageBox(text, { grant: 'g-one', cur: 'person' });
    p.fire({ live: true, member_id: 'member-a' });             // the grant arrives: the page now paints for it
    p.els.ctGrid.innerHTML = '<b>member-a contacts</b>'; p.els.memBody.innerHTML = '<b>member-a memories</b>';
    p.shown.length = 0;
    if (ev.closed) p.setGrant(''); else p.setGrant('g-two');
    p.fire(ev);
    assert.strictEqual(p.els.ctGrid.innerHTML, '', 'contacts cleared at once on ' + JSON.stringify(ev));
    assert.strictEqual(p.els.memBody.innerHTML, '', 'the Memories host is in the private clear');
    assert.strictEqual(p.els.tcBody.innerHTML, '', 'the Transcript check host is in the private clear');
    assert.strictEqual(p.shown[0], 'home', 'a private screen goes back to Home on ' + JSON.stringify(ev));
  }
  const g = pageBox(text, { cur: 'list' });                      // a guest page that never had a grant: a stranger's close changes nothing
  g.els.lstItems.innerHTML = '<b>household list</b>';
  g.fire({ closed: true, live: false });
  assert.strictEqual(g.shown.length, 0, 'no grant was in use: the screen stays');
}
check('C: a close or a member change clears private content at once (Memories and Transcript check too) and leaves for Home', () => clearChecks(HOME));
red('C: a close that waits for the 2 s poll', () => clearChecks(plant(HOME, "      clearPrivate();\n      if(PRIVATE_BOXES[_cur]&&_cur!=='home')show('home');}", '}')));
red('C: the Memories host left out of the private clear', () => clearChecks(plant(HOME, ",memories:['memBody'],checks:['tcBody']}", '}')));

function signInChecks(text) {
  const p = pageBox(text, { vsMember: 'member-a' });
  const html = p.run("errHtml('contacts',new Error('auth'))");
  assert(/^<button type="button" class="ldsign" data-what="contacts">Sign in to see your contacts<\/button>$/.test(html), html);
  assert.strictEqual(p.run("errHtml('contacts',new Error('http 500'))"), 'Couldn’t load your contacts.', 'a failure is not a sign-in');
  const btn = { closest: (sel) => (sel === '.ldsign' ? btn : null), getAttribute: (k) => (k === 'data-what' ? 'contacts' : null) };
  p.click(btn);
  assert.strictEqual(JSON.stringify(p.authCalls[0]), JSON.stringify({ reason: 'Sign in to see your contacts', preselect: 'member-a' }), 'the voice member is the likely name');
  const q = pageBox(text, {});
  q.click(btn);
  assert.strictEqual(q.authCalls[0].preselect, 'member-last', 'else the last member who signed in here');
}
check('C: a refused read is a sign-in button; it opens the card with the voice member (else the last member) picked', () => signInChecks(HOME));
red('C: the sign-in line as plain text', () => signInChecks(plant(HOME, "function errHtml(what,e){if(e&&e.message==='auth')return", "function errHtml(what,e){if(false)return")));

// ── Part D: the who + PIN card ───────────────────────────────────────────────────────────────────────────────────────────
function authBox(text) {
  const a = text.indexOf('  var AUTH_CARD_TTL_MS='); const b = text.indexOf("  if(window.__needAuth)initAuthCard();");
  assert(a > 0 && b > a, 'auth card block missing');
  function cl() { const s = new Set(); return { add: (...c) => c.forEach((x) => s.add(x)), remove: (...c) => c.forEach((x) => s.delete(x)), toggle: (c, v) => { if (v === undefined ? !s.has(c) : v) s.add(c); else s.delete(c); }, contains: (c) => s.has(c) }; }
  function el(id) { return { id, classList: cl(), textContent: '', innerHTML: '', children: [], listeners: {}, addEventListener(t, fn) { (this.listeners[t] = this.listeners[t] || []).push(fn); }, querySelector: () => null }; }
  const list = el('auList');
  Object.defineProperty(list, 'innerHTML', { set(v) { list.children = [...String(v).matchAll(/<div class="au" data-u="([^"]*)" data-n="([^"]*)">/g)].map((m) => { const c = el(''); c.attrs = { 'data-u': m[1], 'data-n': m[2] }; c.getAttribute = (k) => c.attrs[k]; return c; }); }, get() { return ''; } });
  const lead = el('auLead'); let leadHtml = '';
  Object.defineProperty(lead, 'innerHTML', { set(v) { leadHtml = v; }, get() { return leadHtml; } });
  const els = { authov: el('authov'), auList: list, auLead: lead, auPin: el('auPin'), auDots: { children: [el(''), el(''), el(''), el('')] }, auPad: el('auPad'), auBack: el('auBack') };
  const box = {
    window: { __kiosk: true }, document: { getElementById: (id) => els[id] || null }, esc: (s) => String(s), setTimeout: () => 1, clearTimeout() {},
    zfetch: () => Promise.resolve({ json: () => [{ user_id: 'member-a', username: 'Ann' }, { user_id: 'member-b', username: 'Bo' }] }),
    sessionStorage: { getItem: () => null, removeItem() {} }, localStorage: { setItem() {} }, sid: () => 'G1', convEnsureSession() {}, JSON, Date, Promise, String,
  };
  vm.createContext(box); vm.runInContext(text.slice(a, b), box);
  return { box, els, lead: () => leadHtml || lead.textContent };
}
async function padChecks(text) {
  const a = authBox(text);
  a.box.window.__showAuthCard({ reason: 'Sign in to see your contacts', preselect: 'member-b' });
  await new Promise((r) => setImmediate(r)); await new Promise((r) => setImmediate(r));
  assert(a.els.auPin.classList.contains('on'), 'the PIN pad is up at once');
  assert(a.els.auList.children[1].classList.contains('sel') && !a.els.auList.children[0].classList.contains('sel'), 'the likely name is picked');
  assert(/Bo/.test(a.lead()), 'the card greets the picked name');
  const b = authBox(text);
  b.box.window.__showAuthCard();
  await new Promise((r) => setImmediate(r)); await new Promise((r) => setImmediate(r));
  assert(!b.els.auPin.classList.contains('on'), 'with no likely name the pad takes digits only once a name is tapped');
  assert(b.els.auPin.classList.contains('ready'), 'with no likely name the pad is still SHOWN beside the names');
  assert.strictEqual(b.els.auLead.textContent, 'Pick your name');
}

(async () => {
  await padChecks(HOME); n++; console.log('ok  D: with a likely name the pad is up at once with that name picked; without one, names first');
  let threw = false;
  try { await padChecks(plant(HOME, "if(want&&!_au.sel)", 'if(false)')); } catch (_e) { threw = true; }
  assert(threw, 'negative control stayed green: D preselect removed'); n++; console.log('ok  control: D: the card without the preselect');
  threw = false;
  try { await padChecks(plant(HOME, "pin.classList.remove('on','err');pin.classList.add('ready');", "pin.classList.remove('on','err');")); } catch (_e) { threw = true; }
  assert(threw, 'negative control stayed green: D pad hidden'); n++; console.log('ok  control: D: names with the pad hidden (dimmed) until a tap');

  // ── Part E: the page text ──
  const textChecks = (t) => {
    // The REAL arrival line, run twice: flag on (the server added screens=1) lands on Contacts; flag off (no param) lands on Home, as main.
    const line = /\n(\s*var dest=\(dom==='people'[^\n]*)/.exec(t);
    assert(line, 'arrival dest line missing');
    const dest = (q) => { const sp = new URLSearchParams(q); const box = { sp, dom: sp.get('domain'), DOMAIN_SCREEN: { calendar: 'day' }, FULL: { person: 1, home: 1 } };
      vm.createContext(box); vm.runInContext(line[1] + '\nthis.out=dest;', box); return box.out; };
    assert.strictEqual(dest('domain=people&screens=1'), 'person', 'flag on: people lands on Contacts');
    assert.strictEqual(dest('domain=people'), 'home', 'flag off: people lands on Home, exactly as main');
    assert.strictEqual(dest('domain=calendar'), 'day', 'other domains unchanged');
    assert(/addEventListener\('zoe:voice-screen',function\(e\)\{var d=e&&e\.detail\|\|\{\};if\(d\.screen==='person'\)show\('person'\);\}\)/.test(t), 'a voice_screen frame opens Contacts');
    assert(/<script src="\/js\/touch-voice-grant\.js\?v=[^"]+"><\/script>/.test(t), 'the grant holder loads');
    assert(!/localStorage\.setItem\([^)]*[Gg]rant/.test(t), 'the grant is never stored');
  };
  check('E: people lands on Contacts only with the server\'s screens=1 (flag on), on Home without it; voice_screen opens it, the grant script loads, the grant is never stored', () => textChecks(HOME));
  red('E: the people mapping without the flag channel (flag off would land on Contacts)', () => textChecks(plant(HOME, "(dom==='people'&&sp.get('screens')==='1')", "(dom==='people')")));
  red('E: no people mapping at all', () => textChecks(plant(HOME, "(dom==='people'&&sp.get('screens')==='1')", "(false)")));
  red('E: the grant written to storage', () => textChecks(plant(HOME, "function vgKey(){", "function vgStore(g){localStorage.setItem('vgrant',g);}\n  function vgKey(){")));
  // ── Part F: a late Contacts answer after a session change paints nothing ──
  const contactsChecks = async (t) => {
    const fn = extractFn(t, 'wireContacts');
    const mk = (id) => { const a = {}; return { id, innerHTML: '', onclick: null, classList: (() => { const c = new Set(); return { add: (x) => c.add(x), remove: (x) => c.delete(x), contains: (x) => c.has(x) }; })(),
      setAttribute: (k, v) => { a[k] = String(v); }, getAttribute: (k) => (k in a ? a[k] : null), querySelector: () => null, querySelectorAll: () => [] }; };
    const els = { ctGrid: mk('ctGrid'), ctDetail: mk('ctDetail'), ctAZ: mk('ctAZ'), ctRels: mk('ctRels') };
    const pending = {};
    let key = 'K1';
    const box = { document: { getElementById: (id) => els[id] || null }, esc: (x) => String(x == null ? '' : x), PAVC: ['#000'], _openPerson: null,
      _cur: 'person', sessKey: () => key, sessLive: (k0) => k0 === key, toast() {}, actFail() {}, estConfirm() {}, editContact() {}, String, Object,
      encodeURIComponent, errHtml: () => '', apiJson: (m, url) => new Promise((res) => { pending[url] = res; }) };
    vm.createContext(box); vm.runInContext(fn + '\nwireContacts();', box);
    pending['/api/people/']({ people: [{ id: 'p1', name: 'Ann' }] });
    await new Promise((r) => setImmediate(r));
    const tile = { getAttribute: () => '0' };
    els.ctGrid.onclick({ target: { closest: (sel) => (sel === '.cttile' ? tile : null) } });
    els.ctRels.innerHTML = 'Loading';
    key = 'K2';                                                       // the grant closed / another member signed in
    pending['/api/people/p1/relationships']({ relationships: { friend: [{ person_id: 'p9', name: 'Previous member link', rel_id: 'r1' }] } });
    await new Promise((r) => setImmediate(r));
    assert.strictEqual(els.ctRels.innerHTML, 'Loading', 'a late links answer after a session change paints nothing');
    // control inside: the same answer for the SAME session paints
    key = 'K1';
    els.ctGrid.onclick({ target: { closest: (sel) => (sel === '.cttile' ? tile : null) } });
    pending['/api/people/p1/relationships']({ relationships: { friend: [{ person_id: 'p9', name: 'Link', rel_id: 'r1' }] } });
    await new Promise((r) => setImmediate(r));
    assert(/Link/.test(els.ctRels.innerHTML), 'same session: the links paint');
  };
  await contactsChecks(HOME); n++; console.log('ok  F: a late Contacts links answer after a session change paints nothing (same session paints)');
  threw = false;
  try { await contactsChecks(plant(HOME, "          if(!stillShown())return;\n", '')); } catch (_e) { threw = true; }
  assert(threw, 'negative control stayed green: F guard removed'); n++; console.log('ok  control: F: the links read without the session-and-selection guard');
  const listGuard = /apiJson\('GET','\/api\/lists\/'\+sel\.list_type\+'\/'\+sel\.id\+'\/items'\)\.then\(function\(d\)\{if\(_cur!=='list'\|\|_lst\.sel!==sel\.id\|\|!sessLive\(s0\)\)return;/;
  check('F: the list items read is session-guarded too', () => assert(listGuard.test(HOME)));
  console.log(n + ' checks passed');
})().catch((e) => { console.error(e); process.exit(1); });
