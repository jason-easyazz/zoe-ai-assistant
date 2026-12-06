/*
 * Panel review cards on the estate (ZOE_PANEL_REVIEW_CARDS) — no browser, no network.
 *
 * Runs the REAL js/touch-voice-session.js + js/touch-review-cards.js against a DOM shim whose innerHTML setter throws (every
 * server string is textContent) and a fake fetch. Pins: the card token travels in the X-Panel-Card HEADER (never a URL), a
 * row goes only after the server said yes, a refusal keeps the row and asks for the voice again, Remind / Someone I know open
 * their choices, "Someone new" shows the phone QR (never a text input), Play fetches the clip with the header, Not now sends
 * nothing, another member's card is never drawn and the session closing removes it all.
 * Negative controls: RC_SRC=<mutated copy> (e.g. put the token in the URL, or remove the row before the response) -> red.
 *
 * The notifications LIST (the orb press, no voice; docs/knowledge/notifications.md): the panel's own card is drawn with no voice
 * session, a tap on a row's words opens its screen (or the row's full words), Clear and Clear all go only after the server's yes
 * and re-read the dot, and the REAL orb block of touch/home.html opens the list on a press when the dot is lit by notifications,
 * keeps the mic one press away and never opens it on that first press. Each has a planted-mutation control inside this file.
 */
const fs = require('fs');
const path = require('path');
const assert = require('assert');
const vm = require('vm');

const vsSrc = fs.readFileSync(path.join(__dirname, 'js/touch-voice-session.js'), 'utf8');
const rcSrc = fs.readFileSync(process.env.RC_SRC || path.join(__dirname, 'js/touch-review-cards.js'), 'utf8');
const homeHtml = fs.readFileSync(path.join(__dirname, 'touch/home.html'), 'utf8');

function makeDom() {
  const all = new Set();
  function makeEl(tag) {
    const attrs = {};
    const el = {
      tagName: String(tag).toUpperCase(), id: '', className: '', children: [], parentNode: null, _text: '', listeners: {},
      setAttribute(k, v) { attrs[k] = String(v); }, getAttribute(k) { return k in attrs ? attrs[k] : null; },
      removeAttribute(k) { delete attrs[k]; }, hasAttribute(k) { return k in attrs; },
      appendChild(c) { c.parentNode = el; el.children.push(c); all.add(c); return c; },
      removeChild(c) { el.children = el.children.filter((x) => x !== c); c.parentNode = null; all.delete(c); return c; },
      addEventListener(t, fn) { (el.listeners[t] = el.listeners[t] || []).push(fn); },
      click() { (el.listeners.click || []).forEach((fn) => fn({})); },
      contains(n) { while (n) { if (n === el) return true; n = n.parentNode; } return false; },
      get textContent() { return el._text + el.children.map((c) => c.textContent).join(''); },
      set textContent(v) { el._text = String(v); },
      set innerHTML(_v) { throw new Error('innerHTML used: server strings must be set with textContent'); },
    };
    return el;
  }
  const head = makeEl('head'); const body = makeEl('body');
  const document = { head, body, documentElement: head, createElement: makeEl,
    getElementById: (id) => [...all].find((e) => e.id === id) || null };
  const find = (pred) => [...all].filter((e) => e.parentNode && attached(e) && pred(e));
  function attached(e) { let n = e; while (n.parentNode) n = n.parentNode; return n === body || n === head; }
  return { document, find };
}

function boot(responses, src, touch) {   // touch: the page says ZOE_NOTIFICATIONS_PANEL_TOUCH is on (default: off = main)
  const { document, find } = makeDom();
  const listeners = {};
  const calls = [];
  const emitted = [];
  const played = [];
  const fetch = (url, opts) => {
    calls.push({ url, opts: opts || {} });
    const r = (responses && responses(url, opts || {})) || { status: 200, json: { ok: true } };
    return Promise.resolve({ ok: r.status >= 200 && r.status < 300, status: r.status,
      json: () => Promise.resolve(r.json || {}), blob: () => Promise.resolve({ blob: url }) });
  };
  const window = {
    addEventListener: (t, fn) => { (listeners[t] = listeners[t] || []).push(fn); },
    localStorage: { getItem: () => JSON.stringify({ session_id: 'sess-guest' }) },
    CustomEvent: function (type, init) { this.type = type; this.detail = init && init.detail; },
    dispatchEvent: (ev) => { emitted.push(ev); (listeners[ev.type] || []).forEach((fn) => fn(ev)); },
    ZoeNotifyTouch: () => !!touch,          // the estate's word on ZOE_NOTIFICATIONS_PANEL_TOUCH: off unless a test of the touch list says on
  };
  function Audio(u) { this.src = u; } Audio.prototype.play = function () { played.push(this.src); };
  const ctx = { window, document, fetch, AbortController, setTimeout: () => 1, clearTimeout() {}, String, Array, JSON, Date, Promise, Audio,
    encodeURIComponent, URL: { createObjectURL: (b) => 'blob:' + b.blob, revokeObjectURL() {} } };
  vm.createContext(ctx);
  vm.runInContext((src && src.vs) || vsSrc, ctx);
  vm.runInContext((src && src.rc) || rcSrc, ctx);
  const fire = (type, detail) => (listeners[type] || []).forEach((fn) => fn({ detail }));
  const btn = (act, item) => find((e) => e.tagName === 'BUTTON' && e.getAttribute('data-act') === act
    && (!item || (e.parentNode && e.parentNode.parentNode && e.parentNode.parentNode.getAttribute('data-item') === item)))[0];
  const choice = (key) => find((e) => e.tagName === 'BUTTON' && e.getAttribute('data-choice') === key)[0];
  const card = () => document.getElementById('zvs-card');
  return { fire, btn, choice, card, calls, played, find, emitted, window };
}

const flush = () => new Promise((r) => setImmediate(r));
const P = 'zoe-touch-pi';
const TOKEN = 'tok-AbC123';
const remind = { key: 'remind', label: 'Remind me', choices: [{ key: 'tomorrow', label: 'Tomorrow, 9 AM' }] };
const LOOPS = { panel_id: P, member_id: 'casey', kind: 'open_loops', private: true, title: 'On your plate', card_token: TOKEN,
  items: [
    { id: '1', text: 'Call the plumber <b>now</b>', meta: 'today', actions: [{ key: 'done', label: 'Done' }, remind, { key: 'drop', label: 'Drop' }] },
    { id: '2', text: 'Book the gutter clean', meta: '2 days ago', actions: [{ key: 'done', label: 'Done' }, remind, { key: 'drop', label: 'Drop' }] },
  ] };

(async () => {
  // ── open loops: draw, tap Done, header-only token, row goes after the yes ──────────────────────────────────────────────
  {
    const s = boot();
    s.fire('zoe:voice-session', { panel_id: P, state: 'open', member_id: 'casey', display_name: 'Casey' });
    s.fire('zoe:voice-card', LOOPS);
    assert(s.card() && s.card().textContent.includes('Call the plumber <b>now</b>'), 'rows drawn as text');
    s.btn('done', '1').click();
    await flush(); await flush();
    const c = s.calls[0];
    assert.strictEqual(c.url, '/api/panel/cards/act');
    assert(!c.url.includes(TOKEN), 'the card token never rides in a URL');
    assert.strictEqual(c.opts.headers['X-Panel-Card'], TOKEN);
    assert.strictEqual(c.opts.headers['X-Session-ID'], 'sess-guest');
    assert.deepStrictEqual(JSON.parse(c.opts.body), { item: '1', action: 'done' });
    assert(!s.card().textContent.includes('Call the plumber'), 'done row removed after the server said yes');
    assert(s.card().textContent.includes('Book the gutter clean'));
    // Remind opens its choices; a choice sends its KEY.
    s.btn('remind', '2').click();
    s.choice('tomorrow').click();
    await flush(); await flush();
    assert.deepStrictEqual(JSON.parse(s.calls[1].opts.body), { item: '2', action: 'remind', choice: 'tomorrow' });
    assert(s.card().textContent.includes('All done.'));
    assert.strictEqual(s.find((e) => e.tagName === 'INPUT' || e.tagName === 'TEXTAREA').length, 0, 'no keyboard on the panel');
    // The session closing takes the card, buttons and all.
    s.fire('zoe:voice-session', { panel_id: P, state: 'closed', member_id: 'casey', reason: 'timeout' });
    assert.strictEqual(s.card(), null);
  }
  // ── a refusal keeps the row and asks for the voice again ──────────────────────────────────────────────────────────────
  {
    const s = boot(() => ({ status: 403 }));
    s.fire('zoe:voice-session', { panel_id: P, state: 'open', member_id: 'casey', display_name: 'Casey' });
    s.fire('zoe:voice-card', LOOPS);
    s.btn('drop', '1').click();
    await flush(); await flush();
    assert(s.card().textContent.includes('Call the plumber'), 'a refused tap never removes the row');
    assert(s.card().textContent.includes('Say it again so I know it'));
    // Another member's card is never drawn while casey's session is open.
    s.fire('zoe:voice-card', Object.assign({}, LOOPS, { member_id: 'dana', items: [{ id: '9', text: 'dana secret', actions: [] }] }));
    assert(!s.card().textContent.includes('dana secret'));
  }
  // ── the day review card: voices, play, someone new -> phone QR, not now ────────────────────────────────────────────────
  {
    const s = boot((url) => (url === '/api/panel/cards/phone-qr' || url.startsWith('/api/panel/cards/clip/') ? { status: 200 } : null));
    s.fire('zoe:voice-session', { panel_id: P, state: 'open', member_id: 'casey', display_name: 'Casey' });
    s.fire('zoe:voice-card', { panel_id: P, member_id: 'casey', kind: 'day_review', private: true, title: 'Your day', card_token: TOKEN,
      groups: { day: 'From your day', voices: 'New voices' },
      items: [
        { id: 'c1', group: 'day', text: 'Milk', meta: 'List', actions: [{ key: 'keep', label: 'Keep' }, { key: 'skip', label: 'Skip' }] },
        { id: 'v1', group: 'voices', text: 'Voice 1', meta: 'heard in 2 recordings', actions: [
          { key: 'play', label: 'Play' }, { key: 'me', label: "That's me" },
          { key: 'tag', label: 'Someone I know', choices: [{ key: 'p1', label: 'Sam' }, { key: 'new', label: 'Someone new', phone: true }] },
          { key: 'media', label: 'TV / radio' }, { key: 'later', label: 'Not now', local: true }] },
        { id: 'v2', group: 'voices', text: 'Voice 2', actions: [{ key: 'later', label: 'Not now', local: true }] },
      ] });
    const txt = s.card().textContent;
    assert(txt.includes('From your day') && txt.includes('New voices') && txt.includes('Voice 1'));
    s.btn('play', 'v1').click();
    await flush(); await flush();
    assert.strictEqual(s.calls[0].url, '/api/panel/cards/clip/v1');
    assert.strictEqual(s.calls[0].opts.headers['X-Panel-Card'], TOKEN);
    assert.strictEqual(s.played.length, 1, 'the clip plays from a blob URL');
    s.btn('tag', 'v1').click();
    s.choice('new').click();
    await flush(); await flush();
    assert.strictEqual(s.calls[1].url, '/api/panel/cards/phone-qr');
    assert(s.find((e) => e.tagName === 'IMG' && String(e.src).startsWith('blob:')).length === 1, 'the phone QR is shown');
    assert(s.card().textContent.includes('Scan with your phone'));
    s.btn('later', 'v2').click();
    assert(!s.card().textContent.includes('Voice 2'), 'Not now hides the voice');
    assert.strictEqual(s.calls.length, 2, 'Not now sends nothing');
    s.choice('p1') || s.btn('tag', 'v1').click();
    s.choice('p1').click();
    await flush(); await flush();
    assert.deepStrictEqual(JSON.parse(s.calls[2].opts.body), { item: 'v1', action: 'tag', choice: 'p1' });
    assert.strictEqual(s.find((e) => e.tagName === 'INPUT' || e.tagName === 'TEXTAREA').length, 0, 'no keyboard on the panel');
  }
  // ── a card without a token is drawn the old way (no buttons) ──────────────────────────────────────────────────────────────
  {
    const s = boot();
    s.fire('zoe:voice-card', { panel_id: P, member_id: 'casey', kind: 'calendar', private: true, title: 'c', items: [{ text: 'Dentist' }] });
    assert(s.card().textContent.includes('Dentist') && !s.btn('done'));
  }
  // ── the memories card (ZOE_MEMORIES_VOICE): its own routes, rows kept on "keep", the phone hint, soft rows, PIN first ──────
  {
    const MEM = '/api/panel/memories';
    const s = boot((url, opts) => {
      if (url === MEM + '/phone-qr') return { status: 200 };
      if (url !== MEM + '/act') return { status: 500 };
      const b = JSON.parse(opts.body);
      if (b.action === 'source') return { status: 200, json: { ok: true, keep: true, detail: 'You told me on Tuesday.' } };
      if (b.action === 'wrong') return { status: 200, json: { ok: true, keep: true, note: 'Okay - tell me what is right.' } };
      if (b.action === 'forget_person') return { status: 403, json: { detail: 'pin_needed' } };
      return { status: 200, json: { ok: true, note: 'Forgotten.' } };
    });
    const rowActs = [
      { key: 'wrong', label: "That's wrong", choices: [{ key: 'voice', label: "I'll say it" }, { key: 'phone', label: 'Fix on my phone', phone: true }] },
      { key: 'forget', label: 'Forget', choices: [{ key: 'yes', label: 'Yes, forget it' }] },
      { key: 'source', label: "Where's this from?" }];
    s.fire('zoe:voice-session', { panel_id: P, state: 'open', member_id: 'casey', display_name: 'Casey' });
    s.fire('zoe:voice-card', { panel_id: P, member_id: 'casey', kind: 'memories', private: true, title: 'What I know about you',
      card_token: TOKEN, endpoint: MEM, phone_hint: 'Scan with your phone to fix it there.', more: 3,
      more_label: '3 more on your phone', groups: { people: 'People', preferences: 'Preferences', about: 'About you' },
      items: [
        { id: 'p1', group: 'people', text: 'Robin (sister)', meta: 'lives in Eastvale',
          actions: [{ key: 'forget_person', label: 'Forget', choices: [{ key: 'yes', label: 'Yes, forget Robin' }] }] },
        { id: 'm1', group: 'preferences', text: 'You like dark roast <i>coffee</i>', meta: 'You told me on 3 Oct', actions: rowActs },
        { id: 'm2', group: 'about', text: 'You enjoy long hikes', meta: 'I worked this out', soft: true, actions: rowActs },
      ] });
    const txt = s.card().textContent;
    assert(txt.includes('People') && txt.includes('Preferences') && txt.includes('About you'), 'grouped');
    assert(txt.includes('You like dark roast <i>coffee</i>') && txt.includes('You told me on 3 Oct'), 'text + provenance as text');
    assert(txt.includes('3 more on your phone'), 'what only the phone shows is said');
    const soft = s.find((e) => e.getAttribute && e.getAttribute('data-item') === 'm2')[0];
    assert(soft && soft.className.includes('zrc-soft'), 'what Zoe worked out herself is marked');
    s.btn('source', 'm1').click();
    await flush(); await flush();
    assert.strictEqual(s.calls[0].url, MEM + '/act', 'the card uses its own routes');
    assert.strictEqual(s.calls[0].opts.headers['X-Panel-Card'], TOKEN);
    assert.deepStrictEqual(JSON.parse(s.calls[0].opts.body), { item: 'm1', action: 'source' });
    assert(s.card().textContent.includes('You told me on Tuesday.') && s.card().textContent.includes('dark roast'), 'kept + answered');
    s.btn('wrong', 'm1').click();
    s.choice('voice').click();
    await flush(); await flush();
    assert.deepStrictEqual(JSON.parse(s.calls[1].opts.body), { item: 'm1', action: 'wrong', choice: 'voice' });
    assert(s.card().textContent.includes('dark roast') && s.card().textContent.includes('tell me what is right'));
    s.btn('wrong', 'm1').click();
    s.choice('phone').click();
    await flush(); await flush();
    assert.strictEqual(s.calls[2].url, MEM + '/phone-qr');
    assert(s.card().textContent.includes('fix it there'), "the phone hint is the card's own");
    s.btn('forget', 'm1').click();
    assert.strictEqual(s.calls.length, 3, 'Forget asks first: nothing sent yet');
    s.choice('yes').click();
    await flush(); await flush();
    assert.deepStrictEqual(JSON.parse(s.calls[3].opts.body), { item: 'm1', action: 'forget', choice: 'yes' });
    assert(!s.card().textContent.includes('dark roast'), 'forgotten row goes after the yes');
    s.btn('forget_person', 'p1').click();
    s.choice('yes').click();
    await flush(); await flush();
    assert(s.card().textContent.includes('Robin') && s.card().textContent.includes('Unlock with your PIN first'), 'PIN first');
    assert.strictEqual(s.find((e) => e.tagName === 'INPUT' || e.tagName === 'TEXTAREA').length, 0, 'no keyboard on the panel');
  }
  // ── a card cannot point its taps off the panel routes ────────────────────────────────────────────────────────────────────
  {
    const s = boot();
    s.fire('zoe:voice-session', { panel_id: P, state: 'open', member_id: 'casey', display_name: 'Casey' });
    s.fire('zoe:voice-card', Object.assign({}, LOOPS, { endpoint: 'https://evil.example/x' }));
    s.btn('done', '1').click();
    await flush(); await flush();
    assert.strictEqual(s.calls[0].url, '/api/panel/cards/act');
  }
  // ── the notifications LIST: the panel's own card (an orb press, nobody identified) ───────────────────────────────────────
  const NOTE = '/api/panel/notifications';
  const done = [{ key: 'done', label: 'Clear' }];
  const LIST = { panel_id: P, member_id: '', kind: 'notifications', private: false, touch: true, title: 'Notifications',
    subtitle: 'Press the orb again to talk to me.', card_token: TOKEN, endpoint: NOTE, clear_all: 'Clear all', more: 4, more_label: 'And 4 more.',
    items: [
      { id: 'n1', text: 'Pendant battery is low', meta: 'Charge it tonight', open: 'settings', actions: done },
      { id: 'n2', text: 'Phone alerts are not getting through', meta: 'Zoe cannot warn...', detail: 'Zoe cannot warn your phone until the bot is fixed.', actions: done },
      { id: 'locked', text: 'Some are private', meta: 'Tap, then say what is up.', open: 'voice', actions: [] },
    ] };
  const words = (s, item) => s.find((e) => e.getAttribute('role') === 'button' && e.parentNode && e.parentNode.getAttribute('data-item') === item)[0];
  const opened = (s) => s.emitted.filter((e) => e.type === 'zoe:card-open').map((e) => e.detail.target);
  const acted = (s) => s.emitted.filter((e) => e.type === 'zoe:card-acted').length;
  async function listDraws(src) {                       // no voice session at all: the list is still drawn, with its buttons
    const s = boot(null, src, true);
    s.fire('zoe:voice-card', LIST);
    assert(s.card() && s.card().textContent.includes('Pendant battery is low') && s.btn('done', 'n1'), 'the list is drawn with no voice');
    s.fire('zoe:voice-session', { panel_id: P, state: 'closed', member_id: 'casey', reason: 'timeout' });
    assert(s.card() && s.btn('done', 'n1'), 'a voice session ending does not take the pressed list away');
    assert.strictEqual(s.window.ZoeVoiceSession.cardKind(), 'notifications');
  }
  async function listTaps(src) {                        // a tap on the words does something
    const s = boot(null, src, true);
    s.fire('zoe:voice-card', LIST);
    words(s, 'n1').click();
    assert.deepStrictEqual(opened(s), ['settings'], 'a row with a screen opens it');
    words(s, 'n2').click();
    assert(s.card().textContent.includes('until the bot is fixed.'), 'a row with no screen opens out to its full words');
    words(s, 'locked').click();
    assert.deepStrictEqual(opened(s), ['settings', 'voice'], 'the locked row asks for a voice');
    assert.strictEqual(s.calls.length, 0, 'opening a row sends nothing');
  }
  async function listClears(src) {                      // Clear, then Clear all: rows go after the yes, the dot is re-read
    const s = boot(null, src, true);
    s.fire('zoe:voice-card', LIST);
    s.btn('done', 'n1').click();
    await flush(); await flush();
    assert.strictEqual(s.calls[0].url, NOTE + '/act');
    assert.strictEqual(s.calls[0].opts.headers['X-Panel-Card'], TOKEN);
    assert.deepStrictEqual(JSON.parse(s.calls[0].opts.body), { item: 'n1', action: 'done' });
    assert(!s.card().textContent.includes('Pendant battery is low'), 'cleared row gone');
    assert.strictEqual(acted(s), 1, 'a cleared row re-reads the dot at once');
    s.btn('clear_all').click();
    await flush(); await flush();
    assert.deepStrictEqual(JSON.parse(s.calls[1].opts.body), { item: '*', action: 'clear_all' });
    assert(s.calls[1].opts.signal && typeof s.calls[1].opts.signal.aborted === 'boolean', 'clear all carries a deadline (an abort signal)');
    const txt = s.card().textContent;
    assert(!txt.includes('Phone alerts') && !txt.includes('And 4 more.'), 'clear all takes every clearable row and the hidden ones');
    assert(txt.includes('Some are private') && txt.includes('Cleared.'), 'the locked row is not cleared by a tap');
    assert.strictEqual(s.btn('clear_all'), undefined, 'nothing left to clear: the button goes');
    assert.strictEqual(acted(s), 2);
    assert.deepStrictEqual(s.emitted.filter((e) => e.type === 'zoe:card-more').map((e) => e.detail.kind), ['notifications'], 'more were waiting: Clear all asks for what it could not clear');
    assert.strictEqual(s.emitted.filter((e) => e.type === 'zoe:card-more')[0].detail.touch, true, 'a card the page opened says so');
  }
  async function aVoiceCardSaysItIsOne(src) {           // a card a verified voice opened (private, no `touch`): its events say so, so the page never swaps it
    const MINE = Object.assign({}, LIST, { touch: false, private: true, member_id: 'casey' });
    const open = (s) => { s.fire('zoe:voice-session', { panel_id: P, state: 'open', member_id: 'casey', display_name: 'Casey' }); s.fire('zoe:voice-card', MINE); };
    const v = boot(() => ({ status: 200, json: { ok: true } }), src, true);
    open(v);
    v.btn('done', 'n1').click(); await flush(); await flush(); v.btn('done', 'n2').click(); await flush(); await flush();
    assert.deepStrictEqual(v.emitted.filter((e) => e.type === 'zoe:card-more').map((e) => e.detail.touch), [false], 'a voice card is not the page\'s to reload');
    const o = boot(null, src, true);
    open(o);
    words(o, 'n1').click();
    assert.deepStrictEqual(o.emitted.filter((e) => e.type === 'zoe:card-open').map((e) => e.detail.voice), [true], 'a row tap on a voice card says it is one');
    const t = boot(null, src, true);
    t.fire('zoe:voice-card', LIST);
    words(t, 'n1').click();
    assert.deepStrictEqual(t.emitted.filter((e) => e.type === 'zoe:card-open').map((e) => e.detail.voice), [false], 'a row tap on a pressed-open card is not a voice card');
  }
  async function fullWordsOnlyForTheCardsOwnMember(src) {   // a row's full words open out only while the card is still its member's to read
    const MINE = Object.assign({}, LIST, { touch: false, private: true, member_id: 'casey' });
    const full = (s) => s.find((e) => String(e.className || '').includes('zrc-full')).length;
    const session = (s, who) => s.fire('zoe:voice-session', { panel_id: P, state: 'open', member_id: who, display_name: who });
    const a = boot(null, src, true);                            // casey's own voice session is open: casey reads the full words
    session(a, 'casey'); a.fire('zoe:voice-card', MINE); words(a, 'n2').click();
    assert.strictEqual(full(a), 1, 'the card\'s member, voice session open');
    const b = boot(null, src, true);                            // casey's card arrived with no session; someone else's session opens
    b.fire('zoe:voice-card', MINE);
    b.window.ZoeVoiceSession = { state: () => ({ open: true, member_id: 'dana' }) };   // the voice script itself now closes casey's card on dana's session
    words(b, 'n2').click();                               // (#2762); stand in for a session state the card outlived, so THIS check still reads it
    assert.strictEqual(full(b), 0, 'another member\'s session never opens casey\'s row out');
    const c = boot(null, src, true);                            // no session at all, and the page does not say the card is its member's
    c.fire('zoe:voice-card', MINE); words(c, 'n2').click();
    assert.strictEqual(full(c), 0, 'a card left up with no session opens nothing out');
    c.window.ZoeCardMine = () => true;                    // the estate says this page IS the card's member (a PIN card on their own page)
    words(c, 'n2').click();
    assert.strictEqual(full(c), 1, 'the member\'s own signed-in page');
    const t = boot(null, src, true);                            // the wall list the page opened by a press: rows the server judged safe
    t.fire('zoe:voice-card', LIST); words(t, 'n2').click();
    assert.strictEqual(full(t), 1, 'the pressed-open list opens out as before');
  }
  async function lastRowAsksForMore(src) {              // every shown clearable row cleared one by one, more waiting: the card asks for them
    const s = boot(() => ({ status: 200, json: { ok: true } }), src, true);
    s.fire('zoe:voice-card', LIST);
    const more = () => s.emitted.filter((e) => e.type === 'zoe:card-more');
    s.btn('done', 'n1').click(); await flush(); await flush();
    assert.strictEqual(more().length, 0, 'rows still shown: nothing is asked');
    s.btn('done', 'n2').click(); await flush(); await flush();
    assert.deepStrictEqual(more().map((e) => e.detail.kind), ['notifications'], 'the shown batch ran out: the next rows are asked for');
    const t = boot(() => ({ status: 200, json: { ok: true } }), src, true);
    t.fire('zoe:voice-card', Object.assign({}, LIST, { more: 0, more_label: '' }));
    t.btn('done', 'n1').click(); await flush(); await flush(); t.btn('done', 'n2').click(); await flush(); await flush();
    assert.strictEqual(t.emitted.filter((e) => e.type === 'zoe:card-more').length, 0, 'nothing waiting: nothing is asked');
  }
  async function listRefusal(src) {                     // a refused clear keeps everything and says how to get the list back
    const s = boot(() => ({ status: 403, json: { detail: 'not_your_card' } }), src, true);
    s.fire('zoe:voice-card', LIST);
    s.btn('clear_all').click();
    await flush(); await flush(); await flush();
    assert(s.card().textContent.includes('Pendant battery is low') && s.card().textContent.includes('Phone alerts'), 'a refusal clears nothing');
    assert(s.card().textContent.includes('Press the orb to open the list again.'));
    assert.strictEqual(acted(s), 0);
  }
  for (const fn of [listDraws, listTaps, listClears, listRefusal, lastRowAsksForMore, aVoiceCardSaysItIsOne]) await fn();
  const red = async (fn, src, what) => {
    let failed = false;
    try { await fn(src); } catch (_) { failed = true; }
    assert(failed, 'negative control did not go red: ' + what);
  };
  const plant = (text, a, b) => { assert(text.includes(a), 'control anchor missing: ' + a); return text.replace(a, b); };
  await red(listDraws, { vs: plant(vsSrc, 'var list = !d.private && d.touch && d.card_token', 'var list = false && d.card_token') }, 'a list that needs a voice session');
  await red(listTaps, { rc: plant(rcSrc, "if (it.open) { emit('zoe:card-open'", "if (false) { emit('zoe:card-open'") }, 'a row tap that does nothing');
  await red(listClears, { rc: plant(rcSrc, "rows.filter(clearable).forEach(function (row) { if (row.parentNode) row.parentNode.removeChild(row); });", '') }, 'clear all that leaves the rows');
  await red(listClears, { rc: plant(rcSrc, "            if (j && j.note) say(j.note);\n            emit('zoe:card-acted'", "            if (j && j.note) say(j.note);\n            (function () {})('zoe:card-acted'") }, 'a cleared row that leaves the dot lit');
  await red(listRefusal, { rc: plant(rcSrc, 'if (!r.ok) return refused(r);\n                    rows.filter(clearable)', 'rows.filter(clearable)') }, 'rows removed before the yes');
  await red(listClears, { rc: plant(rcSrc, "if (hadMore) emit('zoe:card-more'", "if (false) emit('zoe:card-more'") }, 'a Clear all that never reloads the rows it left');
  await red(lastRowAsksForMore, { rc: plant(rcSrc, "if (moreEl && !rows.some(clearable)) emit('zoe:card-more'", "if (false) emit('zoe:card-more'") }, 'an exhausted list that never asks for more');
  await red(aVoiceCardSaysItIsOne, { rc: plant(rcSrc, "if (moreEl && !rows.some(clearable)) emit('zoe:card-more', { kind: String(d.kind || ''), touch: !!d.touch });", "if (moreEl && !rows.some(clearable)) emit('zoe:card-more', { kind: String(d.kind || ''), touch: true });") }, 'a voice card that says the page opened it');
  await red(aVoiceCardSaysItIsOne, { rc: plant(rcSrc, "voice: !d.touch }", "voice: false }") }, 'a voice card whose row tap does not say so');
  // ZOE_NOTIFICATIONS_PANEL_TOUCH OFF (the page's `ZoeNotifyTouch` says no, or is absent): an act the server accepted makes NO event
  // object at all - not for another kind of card, not for a member's notifications card - and an exhausted card with more waiting
  // asks for nothing. Spies on the CustomEvent constructor and on dispatchEvent. Flag on: the same acts dispatch, as before.
  // ZOE_NOTIFICATIONS_PANEL_TOUCH OFF (the page's `ZoeNotifyTouch` says no, or is absent): ONE read per drawing (the voice script's,
  // which picks the drawing) and ONE per accepted action (which picks the follow-up), then MAIN'S OWN TEXT with no further test.
  // Checked: every main-side function (mainRow, mainFoot, gone, mainRefused, mainAccept, the voice script's mainShowCard) is main's
  // text line for line; the drawing's functions are selected exactly once per drawing (a counter planted on the selection); no
  // touch-side function is ever entered (a counter planted at the top of each); exactly one ZoeNotifyTouch() call per drawing and
  // per accepted action; and no CustomEvent is built or dispatched. Flag on: the touch side runs and the events go, as before.
  // main's own text (origin/main f3ece98a0), captured for the comparisons below; compared line by line, indentation ignored
  const MAIN_TEXT = {"mainRow(it)": "            if (!it || !it.id) return;\n            if (it.group && it.group !== lastGroup) {\n                lastGroup = it.group;\n                if (groups[it.group]) card.appendChild(el('div', 'zrc-g', groups[it.group]));\n            }\n            var row = el('div', 'zvs-r zrc-r' + (it.soft ? ' zrc-soft' : ''), null);\n            row.setAttribute('data-item', String(it.id));\n            var main = el('div', '', null);\n            main.appendChild(el('span', 'zvs-rt', it.text || ''));\n            if (it.meta) main.appendChild(el('span', 'zrc-m', it.meta));\n            row.appendChild(main);\n            var bar = el('div', 'zrc-acts', null);\n            var sub = el('div', 'zrc-sub', null);\n            (Array.isArray(it.actions) ? it.actions : []).forEach(function (a) {\n                if (!a || !a.key) return;\n                var b = el('button', 'zrc-b', a.label || a.key);\n                b.setAttribute('data-act', String(a.key));\n                b.addEventListener('click', function () { act(it, a, row, sub); });\n                bar.appendChild(b);\n            });\n            row.appendChild(bar);\n            row.appendChild(sub);\n            card.appendChild(row);\n            rows.push(row);", "mainFoot()": "if (d.more > 0 && d.more_label) card.appendChild(el('div', 'zvs-s', d.more_label));", "mainRefused(r)": "            return r.json().then(function (j) { return (j && j.detail) || ''; }, function () { return ''; }).then(function (detail) {\n                if (r.status === 403 && detail === 'pin_needed') say(PIN_FIRST);\n                else if (r.status === 409 && detail === 'curated') say(CURATED);\n                else say(r.status === 403 || r.status === 404 ? AGAIN : FAILED);\n            });", "mainAccept(j, row, sub)": "                        if (j && j.keep) {\n                            if (sub) { clear(sub); if (j.detail) sub.appendChild(el('span', 'zrc-d', j.detail)); }\n                        } else {\n                            gone(row);\n                        }\n                        if (j && j.note) say(j.note);"};
  const MAIN_SHOWCARD = "        clearCard();\n        ensureStyle();\n        cardEl = el('section', '', null);\n        cardEl.id = 'zvs-card';\n        cardEl.setAttribute('data-kind', String(d.kind || ''));\n        cardEl.setAttribute('data-private', d.private ? '1' : '0');\n        if (d.private) cardEl.setAttribute('data-member', String(d.member_id || ''));\n        var head = el('div', 'zvs-h', null);\n        head.appendChild(el('div', 'zvs-t', d.title || ''));\n        var close = el('button', 'zvs-x', '×');\n        close.setAttribute('aria-label', 'Close');\n        close.addEventListener('click', clearCard);\n        head.appendChild(close);\n        cardEl.appendChild(head);\n        if (d.subtitle) cardEl.appendChild(el('div', 'zvs-s', d.subtitle));\n        if (!d.private) {\n            cardEl.appendChild(el('div', 'zvs-b', d.body || ''));\n        } else if (d.kind === 'routine' && window.ZoeRoutineCard) {\n            // The routine card: one current step with Done / Not now, \"All done\" at the end (js/touch-routine-card.js).\n            window.ZoeRoutineCard.render(cardEl, d);\n        } else if (d.card_token && window.ZoeReviewCards) {\n            // A review card (open loops, the day review): rows with Done / Remind / Keep / \"That's me\" buttons, drawn by\n            // js/touch-review-cards.js inside THIS card, so it lives and dies with the session exactly like every other row.\n            window.ZoeReviewCards.render(cardEl, d);\n        } else {\n            var items = Array.isArray(d.items) ? d.items : [];\n            if (!items.length && d.empty) cardEl.appendChild(el('div', 'zvs-b', d.empty));\n            items.forEach(function (it) {\n                var row = el('div', 'zvs-r' + (it && it.done ? ' done' : ''), null);\n                if (it && it.meta) row.appendChild(el('span', 'zvs-m', it.meta));\n                row.appendChild(el('span', 'zvs-rt', (it && it.text) || ''));\n                cardEl.appendChild(row);\n            });\n            if (d.more > 0) cardEl.appendChild(el('div', 'zvs-s', '+' + d.more));\n        }\n        document.body.appendChild(cardEl);\n        // EVERY card has a lifetime (a card can never stick). The session closing / member change / a new turn / navigation /\n        // a tap outside also clear it, whichever comes first.\n        cardTimer = setTimeout(clearCard, !d.private ? LOCKED_CARD_MS : (state.open ? SESSION_CARD_MS : PIN_CARD_MS));";
  const MAIN_GONE = "        function gone(row) {\n            if (row.parentNode) row.parentNode.removeChild(row);\n" +
    "            rows = rows.filter(function (r) { return r !== row; });\n            if (!rows.length) note.textContent = 'All done.';\n        }\n";
  const norm = (t) => t.split('\n').map((l) => l.trim()).filter(Boolean).join('\n');
  const bodyOf = (text, header, indent) => {                // the text of a function: from its header to its closing brace
    const a = text.indexOf(indent + 'function ' + header + ' {\n');
    assert(a >= 0, 'function missing: ' + header);
    const from = text.indexOf('\n', a) + 1;
    return text.slice(from, text.indexOf('\n' + indent + '}\n', from));
  };
  const TOUCH_RC = ['touchRow(it)', 'touchFoot()', 'touchRefused(r)', 'touchAccept(j, row, sub)', 'touchAfterGone(j)', 'ensureTouchStyle()'];
  const instrument = (text, names) => names.reduce((t, f) =>
    plant(t, 'function ' + f + ' {', 'function ' + f + ' { window.__touchOnly = (window.__touchOnly || 0) + 1;'), text);
  const countPicks = (text) => plant(text, '        var rowFn = mainRow, footFn = mainFoot, refused = mainRefused;',
    '        window.__picks = (window.__picks || 0) + 1; var rowFn = mainRow, footFn = mainFoot, refused = mainRefused;');
  async function flagOffMakesNoCardEvents(src) {
    const rc = (src && src.rc) || rcSrc, vs = (src && src.vs) || vsSrc;
    assert(rc.includes(MAIN_GONE), 'gone() is not main\'s text');
    for (const [fn, text] of Object.entries(MAIN_TEXT)) assert.strictEqual(norm(bodyOf(rc, fn, '        ')), norm(text), fn + ' is not main\'s text');
    assert.strictEqual(norm(bodyOf(vs, 'mainShowCard(d)', '    ')), norm(MAIN_SHOWCARD), 'mainShowCard is not main\'s text');
    const MINE = Object.assign({}, LIST, { touch: false, private: true, member_id: 'casey', clear_all: '' });
    const spy = (s, say) => {
      const C = s.window.CustomEvent, D = s.window.dispatchEvent, seen = { built: 0, sent: 0, reads: 0 };
      s.window.CustomEvent = function (type, init) { seen.built += 1; C.call(this, type, init); };
      s.window.dispatchEvent = (ev) => { seen.sent += 1; return D(ev); };
      if (say === undefined) delete s.window.ZoeNotifyTouch; else s.window.ZoeNotifyTouch = () => { seen.reads += 1; return say; };
      return seen;
    };
    const kit = () => ({ vs: instrument(vs, ['touchShowCard(d)']), rc: countPicks(instrument(rc, TOUCH_RC)) });
    for (const say of [false, undefined]) {             // off, and a page that never says
      for (const [card, ids] of [[LOOPS, ['1']], [MINE, ['n1', 'n2']]]) {
        const s = boot(() => ({ status: 200, json: { ok: true } }), kit());
        const seen = spy(s, say);
        s.fire('zoe:voice-session', { panel_id: P, state: 'open', member_id: 'casey', display_name: 'Casey' });
        s.fire('zoe:voice-card', card);
        assert.strictEqual(s.window.__picks, 1, 'the drawing chose its functions ' + s.window.__picks + ' times (' + card.kind + ')');
        if (say === false) assert.strictEqual(seen.reads, 1, 'drawing the card read the flag ' + seen.reads + ' times (' + card.kind + ')');
        for (const id of ids) {
          seen.reads = 0;
          s.btn('done', id).click(); await flush(); await flush();
          if (say === false) assert.strictEqual(seen.reads, 1, 'an accepted act read the flag ' + seen.reads + ' times (' + card.kind + ')');
        }
        assert.strictEqual(s.calls.length, ids.length, 'the acts themselves went to the server and were accepted');
        assert.strictEqual(s.window.__touchOnly || 0, 0, 'flag off: a touch-side function was entered (' + card.kind + ', ' + say + ')');
        assert.deepStrictEqual([seen.built, seen.sent], [0, 0], 'flag off: no event object made or sent (' + card.kind + ', ' + say + ')');
      }
    }
    const on = boot(() => ({ status: 200, json: { ok: true } }), kit());   // control in-test: flag on
    const seenOn = spy(on, true);
    on.fire('zoe:voice-session', { panel_id: P, state: 'open', member_id: 'casey', display_name: 'Casey' });
    on.fire('zoe:voice-card', MINE);
    for (const id of ['n1', 'n2']) { on.btn('done', id).click(); await flush(); await flush(); }
    assert.deepStrictEqual(on.emitted.map((e) => e.type), ['zoe:card-acted', 'zoe:card-more', 'zoe:card-acted'], 'flag on: dispatched as now');
    assert.strictEqual(seenOn.built, 3);
    assert(on.window.__touchOnly > 0 && on.window.__picks === 1, 'flag on: the touch side runs, chosen once');
  }
  await flagOffMakesNoCardEvents();
  const CONTROLS = [
    ['a per-row flag test put back', { rc: plant(rcSrc, "            if (it.meta) main.appendChild(el('span', 'zrc-m', it.meta));\n            row.appendChild(main);",
      "            if (it.meta) main.appendChild(el('span', 'zrc-m', it.meta));\n            if (on) {}\n            row.appendChild(main);") }],
    ['one character of mainRow changed', { rc: plant(rcSrc, "            if (it.meta) main.appendChild(el('span', 'zrc-m', it.meta));\n            row.appendChild(main);",
      "            if (it.meta) main.appendChild(el('span', 'zrc-M', it.meta));\n            row.appendChild(main);") }],
    ['the touch follow-up chosen whatever the flag', { rc: plant(rcSrc, '(touchOn() ? touchAccept : mainAccept)', '(touchOn() ? touchAccept : touchAccept)') }],
    ['the flag consulted inside gone() again', { rc: plant(rcSrc, "            if (!rows.length) note.textContent = 'All done.';\n        }\n",
      "            if (!rows.length) note.textContent = 'All done.';\n            touchOn();\n        }\n") }],
    ['a drawing that reads the flag a second time', { rc: plant(rcSrc, '        if (on) { rowFn = touchRow;', '        if (on || touchOn()) { rowFn = touchRow;') }],
    ['the voice script that draws the touch card whatever the flag', { vs: plant(vsSrc, '(touchOn() ? touchShowCard : mainShowCard)(d);', '(touchOn() ? touchShowCard : touchShowCard)(d);') }],
    ['a card script that never asks the page', { rc: plant(rcSrc, 'try { return !!(window.ZoeNotifyTouch && window.ZoeNotifyTouch()); }', 'try { return true; }') }],
  ];
  for (const [what, src] of CONTROLS) {
    let msg = '';
    try { await flagOffMakesNoCardEvents(src); } catch (e) { msg = String(e && e.message || e).split('\n')[0]; }
    assert(msg, 'negative control did not go red: ' + what);
    console.log('control red: ' + what + ' -> ' + msg);
  }
  await fullWordsOnlyForTheCardsOwnMember();
  await red(fullWordsOnlyForTheCardsOwnMember, { rc: plant(rcSrc, "if (!mayExpand(d)) { note.textContent = NOT_YOURS; return; }", "") }, 'full words opened out on a card that is not the reader\'s');
  await red(fullWordsOnlyForTheCardsOwnMember, { rc: plant(rcSrc, "String(s.member_id || '').toLowerCase() === own) return true;", "true) return true;") }, 'any open voice session opens the row out');

  // "Not now" on a wearer ask clears its ONE shared notification: the server names every row of the ask (`gone`), and the card drops them all
  async function askSiblingsGoTogether(src) {
    const ask = [{ key: 'me', label: 'That is me' }, { key: 'clear', label: 'Not now' }];
    const WL = { panel_id: P, member_id: 'casey', kind: 'notifications', private: true, title: 'Notifications', card_token: TOKEN, endpoint: NOTE,
      items: [{ id: 'w1', text: 'Is this you?', actions: ask }, { id: 'w2', text: 'Is this you too?', actions: ask }, { id: 'n1', text: 'Pendant battery is low', actions: done }] };
    const s = boot(() => ({ status: 200, json: { ok: true, gone: ['w1', 'w2'] } }), src, true);
    s.fire('zoe:voice-card', WL);
    s.btn('clear', 'w1').click();
    await flush(); await flush();
    assert.deepStrictEqual(JSON.parse(s.calls[0].opts.body), { item: 'w1', action: 'clear' });
    const txt = s.card().textContent;
    assert(!txt.includes('Is this you?') && !txt.includes('Is this you too?'), 'every row of the ask went with the tap');
    assert(txt.includes('Pendant battery is low'), 'an unrelated row stays');
  }
  await askSiblingsGoTogether();
  // negative control: without the `gone` handling only the tapped row goes and the sibling stays on the card
  await red(askSiblingsGoTogether, { rc: plant(rcSrc, 'if (j && Array.isArray(j.gone)) {', 'if (false) {') }, 'a sibling row left behind');

  // ── the orb press itself: the REAL block of touch/home.html in a vm ──────────────────────────────────────────────────────
  function orbBoot(html, inbox, openReply, listIsOpen, extra) {   // extra: page globals the block reads (e.g. _cur, wireSetNotes)
    const a = html.indexOf('  var _pullT=null,_dotVoiceOnly=false,_dotNotes=false'), b = html.indexOf('  if(cmdin){', a);
    assert(a > 0 && b > a, 'orb block not found in home.html');
    const cls = new Set(); const log = { toasts: [], voice: [], shown: [], fetched: [], zf: [], cards: [], closed: 0 };
    const listeners = {}; const orbL = {};
    const classList = { contains: (c) => cls.has(c), add: (c) => cls.add(c), remove: (c) => cls.delete(c),
      toggle: (c, on) => { if (on) cls.add(c); else cls.delete(c); } };
    const ctx = {
      sessionMember: () => ctx._member, _member: { user_id: 'member-a' },   // a page with a member session; the kiosk test sets it to null
      orb: { classList, addEventListener: (t, fn) => { orbL[t] = fn; } },
      cmdbar: { classList: { add() {}, remove() {} } }, cmdin: null, _convLive: false, _orbBusy: false,
      FULL: { reminder: {}, settings: {}, checks: {} }, CARD: {}, show: (id) => log.shown.push(id), toast: (m) => log.toasts.push(m), sid: () => 'sess-guest', sessKey: () => 'sess-guest|g', sessLive: (k) => k === 'sess-guest|g',   // SESSCHECK: tested in test_touch_home_honest_panel.js
      _panelDevId: () => 'p1', reqSig: () => undefined, AbortSignal: { timeout: () => undefined },
      panelVoice: (m) => log.voice.push(m || ''), setInterval: () => 1, setTimeout: () => 1, clearTimeout() {}, JSON, String,
      document: { hidden: false, addEventListener() {}, getElementById: () => null },
      CustomEvent: function (type, init) { this.type = type; this.detail = init && init.detail; },
      fetch: (url) => { log.fetched.push(url); return Promise.resolve({ type: 'opaque' }); },
      zfetch: (url, opts) => {
        log.zf.push({ url, opts: opts || {} });
        const r = url === '/api/proactive/inbox' ? { status: 200, json: inbox } : openReply;
        return Promise.resolve({ ok: r.status === 200, status: r.status, json: () => Promise.resolve(r.json) });
      },
    };
    ctx.window = { __kiosk: true, addEventListener: (t, fn) => { (listeners[t] = listeners[t] || []).push(fn); },
      dispatchEvent: (ev) => { if (ev.type === 'zoe:voice-card') { log.cards.push(ev.detail); if (!log.rejects) log.drawn = true; } (listeners[ev.type] || []).forEach((fn) => fn(ev)); },
      ZoeVoiceSession: { cardKind: () => ((listIsOpen() || log.drawn) ? 'notifications' : ''), closeCard: () => { log.closed += 1; },
        state: () => ({ open: !!ctx._voiceMember, member_id: ctx._voiceMember }), cardMember: () => ctx._cardMember } };
    ctx._voiceMember = 'Member-A';                        // whose voice session is open now (ids are compared without case)
    ctx._cardMember = 'Member-A';                         // whose private card is on screen
    Object.assign(ctx, extra || {});
    vm.createContext(ctx);
    vm.runInContext(html.slice(a, b), ctx);
    const emit = (type, detail) => (listeners[type] || []).forEach((fn) => fn({ detail }));
    return { log, press: () => orbL.click(), emit, cls, ctx };
  }
  const FRAME = { status: 200, json: LIST };
  const opens = (o) => o.log.zf.filter((c) => c.url === NOTE + '/open');
  async function pressShowsTheList(html) {              // dot lit by notifications: the press shows the list, the mic stays shut
    for (const inbox of [{ notify_any: true, notify_touch: true }, { enabled: false, count: 0, notify: 2, notify_touch: true }]) {
      let open = false;
      const o = orbBoot(html, inbox, FRAME, () => open);
      await flush(); await flush();
      assert(o.cls.has('has'), 'the dot is lit');
      o.press();
      await flush(); await flush(); await flush();
      assert.strictEqual(opens(o).length, 1, 'the press asks for the list');
      assert.strictEqual(opens(o)[0].opts.method, 'POST');
      assert.deepStrictEqual(o.log.cards, [LIST], 'and the list is shown as the card');
      assert.deepStrictEqual(o.log.voice, [], 'the mic did not open: nothing has to be said');
      assert.deepStrictEqual(o.log.fetched, [], 'no spoken pull either');
      open = true;                                      // the list is on screen: the next press is the mic
      o.press();
      await flush();
      assert.strictEqual(o.log.voice.length, 1, 'the mic is one more press away');
      assert.strictEqual(opens(o).length, 1);
    }
  }
  async function pressFallsBack(html) {                 // nothing to list / refused / no dot / a selector item: as before
    let o = orbBoot(html, { notify_any: true, notify_touch: true }, { status: 200, json: { empty: true } }, () => false);
    await flush(); await flush(); o.press(); await flush(); await flush(); await flush();
    assert(o.log.cards.length === 0 && o.log.voice.length === 1, 'an empty list listens');
    o = orbBoot(html, { notify_any: true, notify_touch: true }, { status: 403, json: {} }, () => false);
    await flush(); await flush(); o.press(); await flush(); await flush(); await flush();
    assert(o.log.voice.length === 1 && /what's up/.test(o.log.voice[0]), 'a refused list asks for a voice');
    o = orbBoot(html, { enabled: false, count: 0, notify_touch: true }, FRAME, () => false);
    await flush(); await flush(); o.press(); await flush();
    assert(opens(o).length === 0 && o.log.voice.length === 1, 'no dot: the press listens, as ever');
    o = orbBoot(html, { enabled: true, count: 1, notify_touch: true }, FRAME, () => false);
    await flush(); await flush(); o.press(); await flush();
    assert(opens(o).length === 0 && o.log.fetched[0] === 'http://localhost:7777/pull', 'a selector item still pulls aloud');
  }
  async function listEventsReachTheEstate(html) {       // a cleared row re-reads the dot; a row tap opens its screen
    const o = orbBoot(html, { notify_any: true, notify_touch: true }, FRAME, () => true);
    await flush(); await flush();
    const before = o.log.zf.filter((c) => c.url === '/api/proactive/inbox').length;
    o.emit('zoe:card-acted', { kind: 'notifications' });
    assert.strictEqual(o.log.zf.filter((c) => c.url === '/api/proactive/inbox').length, before + 1, 'the dot is re-read at once');
    o.emit('zoe:card-open', { target: 'reminder' });
    assert.deepStrictEqual(o.log.shown, ['reminder']); assert.strictEqual(o.log.closed, 1, 'the list closes so the screen is seen');
    o.emit('zoe:card-open', { target: 'voice' });
    assert.strictEqual(o.log.voice.length, 1);
    o.emit('zoe:card-open', { target: '/people.html' });
    assert.deepStrictEqual(o.log.shown, ['reminder'], 'only an estate screen can be opened');
  }
  async function checksNeedAMemberSession(html) {      // a Transcript check row's tap: a member page opens it; a kiosk with no member session does not
    const m = orbBoot(html, { notify_any: true, notify_touch: true }, FRAME, () => true);
    await flush(); await flush();
    m.emit('zoe:card-open', { target: 'checks' });
    assert.deepStrictEqual(m.log.shown, ['checks'], 'a member page opens the screen');
    const k = orbBoot(html, { notify_any: true, notify_touch: true }, FRAME, () => true);
    k.ctx._member = null;
    await flush(); await flush();
    k.emit('zoe:card-open', { target: 'checks' });
    assert.deepStrictEqual(k.log.shown, [], 'a page with no member session is never walked into the screen');
    assert.strictEqual(k.log.closed, 0, 'and the list stays');
    assert.strictEqual(k.log.toasts.length, 1);
    k.emit('zoe:card-open', { target: 'reminder' });
    assert.deepStrictEqual(k.log.shown, ['reminder'], 'other rows keep their taps');
    // a VOICE-opened card is one member's: with no member session here its row must not walk into the guest view of that screen
    k.emit('zoe:card-open', { target: 'reminder', voice: true });
    assert.deepStrictEqual(k.log.shown, ['reminder'], 'a voice card\'s row is not opened into the guest view');
    assert.strictEqual(k.log.closed, 1, 'and the member\'s card stays up');
    assert.strictEqual(k.log.toasts.length, 2, 'with the reason said');
    m.emit('zoe:card-open', { target: 'reminder', voice: true });
    assert.deepStrictEqual(m.log.shown, ['checks', 'reminder'], 'the card\'s own member opens it as before (ids compared without case)');
    const refused = (why) => {
      const before = m.log.shown.length, toasts = m.log.toasts.length;
      m.emit('zoe:card-open', { target: 'reminder', voice: true });
      assert.strictEqual(m.log.shown.length, before, why);
      assert.strictEqual(m.log.toasts.length, toasts + 1, 'the card stays up and says why');
    };
    // the page is still signed in as member A; member B's voice opened B's card: B's row must not open A's screen
    m.ctx._voiceMember = 'member-b'; m.ctx._cardMember = 'member-b';
    refused('another member\'s session never opens this member\'s row');
    // A's card was already up (no session then); B's voice session opens; the page is signed in as B: A's row must not open B's screen
    m.ctx._member = { user_id: 'member-b' }; m.ctx._cardMember = 'member-a';
    refused('a card is its OWN member\'s, whoever\'s voice session is open now');
    // the page is A's, the card is A's, but the open voice session is B's
    m.ctx._member = { user_id: 'member-a' };
    refused('an open voice session that is someone else\'s');
    m.ctx._voiceMember = 'member-a'; m.ctx._cardMember = '';
    refused('a card whose member is not known');
    // no voice session open (a card opened by PIN): the card's member on that member's own page opens it
    m.ctx._voiceMember = ''; m.ctx._cardMember = 'member-a';
    m.emit('zoe:card-open', { target: 'reminder', voice: true });
    assert.deepStrictEqual(m.log.shown, ['checks', 'reminder', 'reminder'], 'the member\'s own card on the member\'s own page');
    m.ctx._cardMember = '';
    m.emit('zoe:card-open', { target: 'reminder' });      // a card the page itself opened by a press is unchanged
    assert.deepStrictEqual(m.log.shown, ['checks', 'reminder', 'reminder', 'reminder']);
  }
  async function anotherMembersCardGoesWhenASessionOpens(html) {   // flag on: a private card is dropped when SOMEONE ELSE's voice session opens
    const on = orbBoot(html, { notify_any: true, notify_touch: true }, FRAME, () => true);
    await flush(); await flush();
    const open = (o, who, state) => o.emit('zoe:voice-session', { state: state || 'open', member_id: who });
    on.ctx._cardMember = 'member-a';
    open(on, 'member-a'); open(on, 'member-a', 'renewed'); open(on, 'member-b', 'closed');
    assert.strictEqual(on.log.closed, 0, 'the card\'s own member\'s session (and a closing one) leaves it');
    open(on, 'member-b');
    assert.strictEqual(on.log.closed, 1, 'another member\'s session opening drops the card');
    on.ctx._cardMember = '';
    open(on, 'member-b');
    assert.strictEqual(on.log.closed, 1, 'no member\'s card on screen: nothing to drop');
    // flag off (no `notify_touch`): the card is left exactly as it was before this work
    const off = orbBoot(html, { notify_any: true }, FRAME, () => true);
    await flush(); await flush();
    off.ctx._cardMember = 'member-a';
    open(off, 'member-b');
    assert.strictEqual(off.log.closed, 0, 'flag off: another member\'s session leaves the card up, as on main');
  }
  async function flagOffIsTheOldPress(html) {           // ZOE_NOTIFICATIONS_PANEL_TOUCH off: the inbox has no notify_touch
    for (const inbox of [{ notify_any: true }, { enabled: false, count: 0, notify: 2 }]) {
      const o = orbBoot(html, inbox, FRAME, () => false);
      await flush(); await flush();
      o.press();                                        // NOT awaited: the mic must open in the same tick, with no round trip first
      assert.strictEqual(opens(o).length, 0, 'flag off: the press never asks for the list');
      assert.deepStrictEqual(o.log.voice, ['Say "what\'s up?" - I\'ll check it\'s you'], 'flag off: the old press, at once');
      assert(o.log.cards.length === 0 && o.log.fetched.length === 0);
    }
    const o = orbBoot(html, { enabled: true, count: 1 }, FRAME, () => true);   // a card on screen changes nothing with the flag off
    await flush(); await flush(); o.press(); await flush();
    assert(opens(o).length === 0 && o.log.fetched[0] === 'http://localhost:7777/pull', 'flag off: a selector item pulls, as before');
    // flag off: an accepted card action (any review card's Done) polls nothing extra - the dot is read by the minute poll, as before
    const q = orbBoot(html, { enabled: true, count: 1 }, FRAME, () => false);
    await flush(); await flush();
    const polls = () => q.log.zf.filter((c) => c.url === '/api/proactive/inbox').length;
    const before = polls();
    q.emit('zoe:card-acted', { kind: 'open_loops' });
    await flush();
    assert.strictEqual(polls(), before, 'flag off: a card action never triggers an inbox poll');
  }
  async function selectorItemAndNotesPullsAloud(html) {   // BOTH light the dot: the selector item is pulled aloud (the list does not win); notes alone still list
    const o = orbBoot(html, { enabled: true, count: 1, notify: 2, notify_touch: true }, FRAME, () => false);
    await flush(); await flush(); o.press(); await flush(); await flush();
    assert(opens(o).length === 0 && o.log.fetched[0] === 'http://localhost:7777/pull', 'a selector item plus notifications still pulls aloud');
    assert.deepStrictEqual(o.log.voice, [], 'and does not open the mic');
    const n = orbBoot(html, { enabled: true, count: 0, notify: 2, notify_touch: true }, FRAME, () => false);   // in-test control: notes alone list
    await flush(); await flush(); n.press(); await flush(); await flush(); await flush();
    assert(opens(n).length === 1 && n.log.fetched.length === 0, 'notifications alone still open the list');
  }
  async function aRejectedCardOpensTheMic(html) {       // the card is one member's, another member's voice session is open: not drawn
    const o = orbBoot(html, { notify_any: true, notify_touch: true }, FRAME, () => false);
    o.log.rejects = true;
    await flush(); await flush(); o.press(); await flush(); await flush(); await flush();
    assert.strictEqual(o.log.cards.length, 1, 'the card was sent');
    assert(o.log.voice.length === 1 && /what's up/.test(o.log.voice[0]), 'a card that was not drawn falls back to the checked mic');
    assert(!o.cls.has('busy'), 'and the orb is free again');
  }
  async function moreRowsAreFetched(html) {             // the shown rows ran out with more waiting: the next ones are fetched, no mic
    const o = orbBoot(html, { notify_any: true, notify_touch: true }, FRAME, () => true);
    await flush(); await flush();
    o.emit('zoe:card-more', { kind: 'notifications' });
    await flush(); await flush(); await flush();
    assert.strictEqual(opens(o).length, 0, 'a card a voice opened (no touch) is never swapped for this page\'s list');
    o.emit('zoe:card-more', { kind: 'notifications', touch: true });
    await flush(); await flush(); await flush();
    assert.strictEqual(opens(o).length, 1, 'the list is asked for again');
    assert.deepStrictEqual(o.log.cards, [LIST], 'and drawn');
    assert.deepStrictEqual(o.log.voice, [], 'the mic stays shut');
    o.emit('zoe:card-more', { kind: 'open_loops', touch: true });
    await flush();
    assert.strictEqual(opens(o).length, 1, 'another card kind is not this list');
    const e = orbBoot(html, { notify_any: true, notify_touch: true }, { status: 200, json: { empty: true } }, () => true);
    await flush(); await flush(); e.emit('zoe:card-more', { kind: 'notifications', touch: true }); await flush(); await flush(); await flush();
    assert(opens(e).length === 1 && e.log.voice.length === 0, 'nothing more after all: still no mic');
    let shown = true;                                  // Close is tapped while the next rows are on their way
    const c = orbBoot(html, { notify_any: true, notify_touch: true }, FRAME, () => shown);
    await flush(); await flush(); c.emit('zoe:card-more', { kind: 'notifications', touch: true }); shown = false; await flush(); await flush(); await flush();
    assert(opens(c).length === 1 && c.log.cards.length === 0 && c.log.voice.length === 0, 'a list closed meanwhile is not re-opened');
    const off = orbBoot(html, { notify_any: true }, FRAME, () => true);
    await flush(); await flush(); off.emit('zoe:card-more', { kind: 'notifications', touch: true }); await flush();
    assert.strictEqual(opens(off).length, 0, 'flag off: nothing is fetched');
  }
  for (const fn of [aRejectedCardOpensTheMic, moreRowsAreFetched]) await fn(homeHtml);
  await red(aRejectedCardOpensTheMic, plant(homeHtml, "if(listOpen()){_touchEl=document.getElementById('zvs-card');return;}\n          if(!more)listen(true);return;}", "_touchEl=document.getElementById('zvs-card');return;}"), 'a press that does nothing');
  await red(moreRowsAreFetched, plant(homeHtml, "if(more&&!listOpen())return;", ""), 'a closed list that re-opens');
  await red(moreRowsAreFetched, plant(homeHtml, "==='notifications')orbList('',true);", "==='notifications'){}"), 'an "And N more" that is a dead end');
  await red(moreRowsAreFetched, plant(homeHtml, "if(_listOn&&listOpen()&&String((e&&e.detail&&e.detail.kind)", "if(listOpen()&&String((e&&e.detail&&e.detail.kind)"), 'a flag-off page that fetches');
  // Settings opened before the first poll draws as main (not known = off). The first poll that says ON wires an open Settings list
  // again, ONCE, from the poll's touch side (paintTouch); a later poll does not, a poll that says off never does, nor with Settings shut.
  async function firstOnPollRewiresSettings(html) {
    const run = async (inbox, cur) => {
      let wired = 0;
      const o = orbBoot(html, inbox, FRAME, () => false, { _cur: cur, wireSetNotes: () => { wired += 1; } });
      await flush(); await flush(); await flush();
      o.ctx._orbPoll(); await flush(); await flush(); await flush();
      return wired;
    };
    assert.strictEqual(await run({ notify_any: true, notify_touch: true }, 'settings'), 1, 'the first on poll wires the open Settings list once');
    assert.strictEqual(await run({ notify_any: true }, 'settings'), 0, 'a poll that says off never wires it');
    assert.strictEqual(await run({ notify_any: true, notify_touch: true }, 'home'), 0, 'Settings shut: nothing wired');
  }
  for (const fn of [pressShowsTheList, pressFallsBack, listEventsReachTheEstate, flagOffIsTheOldPress, selectorItemAndNotesPullsAloud, checksNeedAMemberSession, firstOnPollRewiresSettings]) await fn(homeHtml);
  for (const [what, from, to, want] of [
    ['an open Settings list never wired again', "if(typeof _cur!=='undefined'&&_cur==='settings'&&typeof wireSetNotes==='function')wireSetNotes();", '', 'the first on poll wires the open Settings list once'],
    ['Settings wired again on every poll', 'if(!_touchSeen){_touchSeen=true;', 'if(true){_touchSeen=true;', 'the first on poll wires the open Settings list once'],
  ]) {
    let msg = '';
    try { await firstOnPollRewiresSettings(plant(homeHtml, from, to)); } catch (e) { msg = String(e && e.message || e).split('\n')[0]; }
    assert(msg.includes(want), 'negative control did not go red as expected: ' + what + ' -> ' + msg);
    console.log('control red: ' + what + ' -> ' + msg);
  }
  // negative control: take the member-session guard out and the kiosk is navigated into the screen
  await anotherMembersCardGoesWhenASessionOpens(homeHtml);
  await red(anotherMembersCardGoesWhenASessionOpens, plant(homeHtml, "function(e){if(!_listOn)return;var d=(e&&e.detail)||{},v=window.ZoeVoiceSession,", "function(e){var d=(e&&e.detail)||{},v=window.ZoeVoiceSession,"), 'a flag-off page that drops the card');
  await red(anotherMembersCardGoesWhenASessionOpens, plant(homeHtml, "&&own!==String(d.member_id||'')&&v.closeCard)v.closeCard();});", "&&false)v.closeCard();});"), 'another member\'s card left under a new session');
  await red(checksNeedAMemberSession, plant(homeHtml, "if(t==='checks'&&!sessionMember())", "if(false)"));
  await red(checksNeedAMemberSession, plant(homeHtml, "if(e.detail.voice===true&&!voiceCardIsMine())", "if(false)"), 'a voice card row walked into the guest view');
  await red(checksNeedAMemberSession, plant(homeHtml, "if(e.detail.voice===true&&!voiceCardIsMine())", "if(e.detail.voice===true&&!sessionMember())"),
    'a voice card row opened with another member\'s session');
  await red(checksNeedAMemberSession, plant(homeHtml, "if(!me||!own||own!==me)return false;", "if(!me)return false;"), 'a card judged by the open voice session, not by its own member');
  await red(checksNeedAMemberSession, plant(homeHtml, "return !(s&&s.open)||low(s.member_id)===me;}", "return true;}"), 'someone else\'s open voice session ignored');
  await red(checksNeedAMemberSession, plant(homeHtml, "if(!me||!own||own!==me)return false;", "if(!me||(own&&own!==me))return false;"), 'an unknown card member treated as a match');
  await red(moreRowsAreFetched, plant(homeHtml, "if(!(e&&e.detail&&e.detail.touch===true))return;", ""), 'a voice card swapped for the page list');
  // negative control: revert the fix (the list wins over a selector item) and the combined case is seen
  await red(selectorItemAndNotesPullsAloud, plant(homeHtml, "(ready&&_dotNotes&&!_dotPull)", "(ready&&_dotNotes)")); 
  await red(flagOffIsTheOldPress, plant(homeHtml, "if(_listOn&&orbPressList(idlePrompt))return;",
    "if(orbPressList(idlePrompt))return;"), 'a flag-off press that still asks the server');
  await red(flagOffIsTheOldPress, plant(homeHtml, "if(_listOn=!!(d&&d.notify_touch===true))", "if(_listOn=true)"), 'a page that does not read the flag');
  await red(pressShowsTheList, plant(homeHtml, "if(_listOn=!!(d&&d.notify_touch===true))", "if(_listOn=false)"), 'control: flag on but the page never learns it');
  await red(pressShowsTheList, plant(homeHtml, "if(free&&(idlePrompt||(ready&&_dotNotes&&!_dotPull))){orbList(idlePrompt&&'Nothing new — say “what’s up?” to hear the rest');return true;}", ''),
    'the old press (a dot lit by notifications opens the mic)');
  await red(pressShowsTheList, plant(homeHtml, "if(downOpen()||listOpen()){panelVoice();return true;}\n    if(free", "if(free"),
    'a list that swallows the mic for good');
  await red(listEventsReachTheEstate, plant(homeHtml, "window.addEventListener('zoe:card-acted',function(){if(_listOn)_orbPoll();});", ''), 'a dot that stays lit after a clear');
  await red(flagOffIsTheOldPress, plant(homeHtml, "function(){if(_listOn)_orbPoll();}", "function(){_orbPoll();}"), 'a flag-off card action that polls the inbox');
  // Settings > Notifications reads the same flag: off = every pending row listed and the card's button named "Done", as before
  assert(homeHtml.includes("ns=touch?raw.filter(function(n){return !/^reminder_(created|snoozed|acknowledged)$/") && homeHtml.includes("(touch?'Clear':'Done')"));
  await red(listEventsReachTheEstate, plant(homeHtml, "if(!FULL[t]&&!CARD[t])return;", ''), 'a row that can open anything');

  // ── a REAL tap: pointerdown, then click, through the orb block of touch/home.html AND js/touch-voice-session.js together ──
  // A browser delivers a tap as pointerdown (capture: window, then document; then the target; then bubbling back up) and only
  // after that the click. js/touch-voice-session.js closes a card on a capture-phase pointerdown that lands outside it - the orb
  // too - so by the time the orb's click runs the list is already gone. orbBoot above calls the click handler alone and cannot
  // see that; this boot replays both events, in that order, against the real modules in one page.
  function orbTapBoot(html, inbox, vs) {
    const a = html.indexOf('  var _pullT=null,_dotVoiceOnly=false,_dotNotes=false'), b = html.indexOf('  if(cmdin){', a);
    assert(a > 0 && b > a, 'orb block not found in home.html');
    const { document } = makeDom();
    const log = { voice: [], zf: [], fetched: [], shown: [] };
    const L = [];                                       // {node, t, fn, cap} for window + document
    const on = (node) => (t, fn, cap) => L.push({ node, t, fn, cap: !!cap });
    document.addEventListener = on('document');
    const cls = new Set();
    const orb = document.createElement('div'); orb.id = 'orb'; document.body.appendChild(orb);
    orb.classList = { contains: (c) => cls.has(c), add: (c) => cls.add(c), remove: (c) => cls.delete(c), toggle: (c, v) => { if (v) cls.add(c); else cls.delete(c); } };
    const wall = document.createElement('div'); document.body.appendChild(wall);            // anywhere else on the page
    const setBtn = document.createElement('button'); document.body.appendChild(setBtn);    // Settings > Notifications "Show the card"
    const CE = function (type, init) { this.type = type; this.detail = init && init.detail; };
    const window = { __kiosk: true, CustomEvent: CE, addEventListener: on('window'),
      localStorage: { getItem: () => JSON.stringify({ session_id: 'sess-guest' }) },
      dispatchEvent: (ev) => { L.filter((x) => x.node === 'window' && x.t === ev.type).forEach((x) => x.fn(ev)); } };
    const ctx = {
      window, document, orb, CustomEvent: CE, sessionMember: () => ({ user_id: 'member-a' }),
      cmdbar: { classList: { add() {}, remove() {} } }, cmdin: null, _convLive: false, _orbBusy: false,
      FULL: { reminder: {}, settings: {} }, CARD: {}, show: (id) => log.shown.push(id), toast() {}, sid: () => 'sess-guest',
      sessKey: () => 'sess-guest|g', sessLive: (k) => k === 'sess-guest|g', _panelDevId: () => 'p1', reqSig: () => undefined,
      AbortSignal: { timeout: () => undefined }, AbortController, panelVoice: (m) => log.voice.push(m || ''),
      setInterval: () => 1, setTimeout: () => 1, clearTimeout() {}, JSON, String, Array, Date, Promise, encodeURIComponent,
      URL: { createObjectURL: () => 'blob:', revokeObjectURL() {} }, Audio: function () {},
      fetch: (url) => { log.fetched.push(url); return Promise.resolve({ type: 'opaque', ok: true, status: 200, json: () => Promise.resolve({}) }); },
      zfetch: (url, opts) => {
        log.zf.push({ url, opts: opts || {} });
        const r = url === '/api/proactive/inbox' ? { status: 200, json: inbox } : FRAME;
        return Promise.resolve({ ok: r.status === 200, status: r.status, json: () => Promise.resolve(r.json) });
      },
    };
    vm.createContext(ctx);
    vm.runInContext(html.slice(a, b), ctx);             // the page's inline script runs first, as in home.html
    vm.runInContext(vs || vsSrc, ctx);
    vm.runInContext(rcSrc, ctx);
    setBtn.addEventListener('click', () => ctx.orbPress('Nothing new'));   // the Settings button's own press (wireSettings)
    function dispatch(t, target) {
      const ev = { type: t, target };
      const at = (node, cap) => L.filter((x) => x.node === node && x.t === t && x.cap === cap).forEach((x) => x.fn(ev));
      at('window', true); at('document', true);
      (target.listeners[t] || []).forEach((fn) => fn(ev));
      at('document', false); at('window', false);
    }
    const tap = (target) => { dispatch('pointerdown', target); dispatch('click', target); };
    const card = () => document.getElementById('zvs-card');
    return { log, tap, card, orb, wall, setBtn, cls, window, opens: () => log.zf.filter((c) => c.url === NOTE + '/open').length };
  }
  const settle = async () => { await flush(); await flush(); await flush(); };
  const ON = { notify_any: true, notify_touch: true };
  async function secondTapIsTheMic(html, vs) {          // dot lit, list open: the next tap on the orb is the microphone
    const o = orbTapBoot(html, ON, vs);
    await settle();
    assert(o.cls.has('has'), 'the dot is lit');
    o.tap(o.orb); await settle();
    assert.strictEqual(o.opens(), 1, 'the first tap asks for the list');
    assert(o.card() && o.card().getAttribute('data-kind') === 'notifications', 'and the list is on screen');
    assert.deepStrictEqual(o.log.voice, [], 'the first tap does not open the mic');
    o.tap(o.orb); await settle();
    assert.deepStrictEqual(o.log.voice, [''], 'the second tap opened the mic');
    assert.strictEqual(o.opens(), 1, 'exactly one /open overall: the second tap did not ask for the list again');
    assert.strictEqual(o.card(), null, 'and the card closed');
  }
  async function outsideTapStillCloses(html, vs) {      // the outside-tap close is unchanged; a closed list re-opens on the next orb tap
    const o = orbTapBoot(html, ON, vs);
    await settle();
    o.tap(o.orb); await settle();
    o.tap(o.card()); await settle();                    // a tap INSIDE the card leaves it
    assert(o.card(), 'a tap inside the card leaves it up');
    o.tap(o.wall); await settle();
    assert.strictEqual(o.card(), null, 'a tap outside the card closes it');
    assert(o.log.voice.length === 0 && o.opens() === 1, 'and does nothing else');
    o.tap(o.orb); await settle();
    assert.strictEqual(o.opens(), 2, 'the list was closed: the first orb tap opens it again');
    assert.deepStrictEqual(o.log.voice, [], 'not the mic');
    // another kind of card (not the list) still goes on an orb tap, and the press is the list's, as before
    o.tap(o.wall); await settle();
    o.window.dispatchEvent({ type: 'zoe:voice-card', detail: { panel_id: P, kind: 'reminders', private: false, title: 'Reminder', body: 'x' } });
    assert(o.card() && o.card().getAttribute('data-kind') === 'reminders');
    o.tap(o.orb); await settle();
    assert(o.card() && o.card().getAttribute('data-kind') === 'notifications', 'that card closed and the press drew the list');
    assert(o.opens() === 3 && o.log.voice.length === 0, 'an orb tap over another card is not the mic');
    // Settings "Show the card" pressed while the list is open: that tap was not on the orb, so it is not the orb's second tap
    o.tap(o.setBtn); await settle();
    assert(o.opens() === 4 && o.log.voice.length === 0, 'a press that began off the orb is not taken for the orb\'s second tap');
  }
  async function flagOffTapIsMains(html) {             // flag off: the tap is the old press, whatever card is up
    const o = orbTapBoot(html, { notify_any: true });
    await settle();
    o.window.dispatchEvent({ type: 'zoe:voice-card', detail: LIST });
    assert(o.card(), 'a card is up');
    o.tap(o.orb);
    assert.deepStrictEqual(o.log.voice, ['Say "what\'s up?" - I\'ll check it\'s you'], 'flag off: the old press, at once');
    assert.strictEqual(o.card(), null, 'the outside-tap close, as on main');
    await settle();
    assert(o.opens() === 0 && o.log.fetched.length === 0, 'flag off: nothing asked');
  }
  for (const fn of [secondTapIsTheMic, outsideTapStillCloses, flagOffTapIsMains]) await fn(homeHtml);
  // planted controls: each mutation must turn its test red
  const TAP_MUTANTS = [
    [secondTapIsTheMic, "if(downOpen()||listOpen()){panelVoice();return true;}", "if(listOpen()){panelVoice();return true;}", 'the click reads the list after the outside tap closed it'],
    [secondTapIsTheMic, "&&listOpen());},true);", "&&listOpen());},false);", 'the press state read after the document capture ran'],
    [outsideTapStillCloses, "(t===orb||(orb.contains&&orb.contains(t)))&&", "", 'a press that began anywhere taken for the orb\'s'],
  ];
  for (const [fn, from, to, what] of TAP_MUTANTS) await red(fn, plant(homeHtml, from, to), what);
  await red((h) => outsideTapStillCloses(h, plant(vsSrc, "cardEl.contains(e.target))) clearCard();", "cardEl.contains(e.target))) {}")), homeHtml, 'control: a tap outside that no longer closes the card');

  const vsAt = homeHtml.indexOf('/js/touch-voice-session.js');
  const rcAt = homeHtml.indexOf('/js/touch-review-cards.js');
  const exAt = homeHtml.indexOf('/js/touch-ui-executor.js');
  assert(vsAt > 0 && rcAt > 0 && exAt > rcAt, 'home.html loads touch-review-cards.js before the executor');
  console.log('review cards: all checks passed');
})().catch((e) => { console.error(e); process.exit(1); });
