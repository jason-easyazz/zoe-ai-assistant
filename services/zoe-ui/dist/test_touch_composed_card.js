/*
 * Controlled test for the panel's COMPOSED CARD (no browser, no network).
 *
 *   node dist/test_touch_composed_card.js        (CI: services/zoe-data/tests/test_panel_compose_page.py)
 *
 * Owner (2026-11-28): Zoe may compose a card for an answer that has no built screen. This pins, against the REAL
 * js/touch-composed-card.js, the real touch/home.html estate script and the real js/touch-ui-executor.js text:
 *   Part A (the renderer): every catalogue primitive draws; server text only ever lands in textContent (a hostile
 *     string stays text); an unknown component, an unknown prop, a button that carries an intent or a route, a
 *     cross-origin image and anything over the panel's bounds reject the WHOLE card; the card has a fixed height with
 *     no inner scroll and 56px buttons; the stylesheet holds no hex/rgb colour and every colour resolves through the
 *     page's tokens (both themes); a tap only says its phrase.
 *   Part B (the estate): a card replaces the text of the SAME turn's answer; a card for an old turn is dropped; a
 *     card never wakes or navigates a panel that is not showing that answer; a card that arrives before the answer
 *     lands waits for it; an undrawable card leaves the text exactly as it was; only one card per answer; the card
 *     path never wakes, navigates or lights the panel (the idle screen stays dark).
 *   Part C (wiring): the script tag, its order before the executor, and the executor's panel-named relay.
 * Negative controls: the same suite is run against deliberately broken copies of the module, the page and the
 * executor, and MUST go red for each (NC1-NC30 below; invented data only: this repo is public).
 */
const fs = require('fs');
const path = require('path');
const vm = require('vm');

const MOD_SRC = fs.readFileSync(path.join(__dirname, 'js/touch-composed-card.js'), 'utf8');
const HOME = fs.readFileSync(path.join(__dirname, 'touch/home.html'), 'utf8');
const EXEC = fs.readFileSync(path.join(__dirname, 'js/touch-ui-executor.js'), 'utf8');

// ── a small DOM: enough to see what was built ────────────────────────────────
function makeEl(tag) {
  const cls = new Set();
  const e = {
    tagName: String(tag || '').toLowerCase(), id: '', style: {}, dataset: {}, children: [], _text: '', _html: '', _attrs: {}, _on: {},
    classList: {
      add: (...c) => c.forEach((x) => cls.add(x)), remove: (...c) => c.forEach((x) => cls.delete(x)),
      toggle: (c, on) => (on === undefined ? (cls.has(c) ? cls.delete(c) : cls.add(c)) : (on ? cls.add(c) : cls.delete(c))),
      contains: (c) => cls.has(c),
    },
    get className() { return [...cls].join(' '); },
    set className(v) { cls.clear(); String(v || '').split(/\s+/).filter(Boolean).forEach((x) => cls.add(x)); },
    setAttribute(k, v) { this._attrs[k] = String(v); }, getAttribute(k) { return this._attrs[k] === undefined ? null : this._attrs[k]; },
    addEventListener(t, fn) { (this._on[t] = this._on[t] || []).push(fn); }, removeEventListener() {},
    appendChild(c) { this.children.push(c); return c; }, remove() {}, focus() {}, closest() { return null; },
    get lastChild() { return this.children[this.children.length - 1] || null; },
    querySelectorAll() { return []; },
    querySelector(sel) { return sel === '[data-panel-card]' ? (all(this).slice(1).find((x) => x._attrs['data-panel-card']) || null) : null; },
    get textContent() { return this._text; },
    set textContent(v) { this._text = String(v == null ? '' : v); this.children = []; },
    get innerHTML() { return this._html; }, set innerHTML(v) { this._html = v; this.children = []; },
    getContext: () => new Proxy({}, { get: () => () => ({ addColorStop() {} }) }),
    getBoundingClientRect: () => ({ top: 0, left: 0, width: 1280, height: 720 }),
  };
  return e;
}
function all(e) { return [e].concat(...e.children.map(all)); }
function texts(e) { return all(e).map((x) => x._text).filter(Boolean); }
function makeDoc() {
  const els = {};
  const made = [];
  return {
    els, made,
    getElementById: (i) => (els[i] || (els[i] = Object.assign(makeEl('div'), { id: i }))),
    querySelector: () => null, querySelectorAll: () => [], addEventListener() {},
    createElement: (t) => { const e = makeEl(t); made.push(e); return e; },
    createElementNS: (_ns, t) => { const e = makeEl(t); made.push(e); return e; },
    head: makeEl('head'), body: makeEl('body'),
  };
}
function loadModule(src) {
  const sandbox = { module: { exports: {} }, console };
  vm.runInNewContext(src, sandbox, { timeout: 5000 });
  return sandbox.module.exports;
}

// ── fixtures (invented) ──────────────────────────────────────────────────────
const stack = (...children) => ({ component: 'Stack', children });
const HOSTILE = '<img src=x onerror="womble()"><script>snark()</script>';
const ONE_OF_EACH = {
  Stack: stack({ component: 'Text', text: 'in a stack' }),
  Row: { component: 'Row', gap: 'lg', align: 'between', children: [{ component: 'Text', text: 'in a row' }] },
  Grid: { component: 'Grid', columns: 2, children: [{ component: 'Text', text: 'in a grid' }] },
  Text: stack({ component: 'Text', role: 'title', text: 'Paper womble' }),
  Hero: stack({ component: 'Hero', value: '42', unit: 'snarks', caption: 'counted today', glyph: 'star', tone: 'warm' }),
  Stat: stack({ component: 'Stat', value: '340 km', label: 'reef length' }),
  Badge: stack({ component: 'Badge', text: 'tidy', tone: 'success' }),
  ListRow: stack({ component: 'ListRow', title: 'Leeks', detail: 'two', icon: 'leaf' }, { component: 'ListRow', title: 'Beans', variant: 'check', checked: true }),
  Steps: stack({ component: 'Steps', children: [{ component: 'Step', title: 'Crease it', detail: 'in half' }] }),
  Step: stack({ component: 'Steps', children: [{ component: 'Step', title: 'Tuck the tail' }] }),
  Compare: stack({ component: 'Compare', children: [{ component: 'Option', label: 'Snark bus', value: '40 min' }, { component: 'Option', label: 'Womble train', value: '25 min' }] }),
  Option: stack({ component: 'Compare', children: [{ component: 'Option', label: 'Bus', value: '40 min', caption: 'cheap', glyph: 'clock', tone: 'cool', status: 'best' }] }),
  Progress: stack({ component: 'Progress', value: 60, label: 'shelf tidied' }),
  Glyph: stack({ component: 'Glyph', name: 'home', size: 'lg', tone: 'mint' }),
  Image: stack({ component: 'Image', src: '/img/womble.png', alt: 'a womble' }),
  Divider: stack({ component: 'Text', text: 'above' }, { component: 'Divider' }),
  Spacer: stack({ component: 'Text', text: 'above' }, { component: 'Spacer', size: 'sm' }),
  ActionButton: stack({ component: 'ActionButton', action: { label: 'More', kind: 'primary', query: 'tell me more about wombles' } }),
  MediaTile: stack({ component: 'MediaTile', src: '/img/snark.png', title: 'Snark', subtitle: 'at rest' }),
};
const STEPS_TREE = stack({ component: 'Text', role: 'kicker', text: 'How do i fold a paper womble' },
  { component: 'Steps', children: [{ component: 'Step', title: 'Crease the sheet in half' }, { component: 'Step', title: 'Tuck the tail under' }] });
const REJECTED = {
  'unknown component': stack({ component: 'Text', text: 'fine' }, { component: 'Marquee', text: 'nope' }),
  'unknown prop': stack({ component: 'Text', text: 'x', html: '<b>x</b>' }),
  'enum outside the list': stack({ component: 'Text', text: 'x', role: 'banner' }),
  'leaf as root': { component: 'Text', text: 'x' },
  'leaf with children': stack({ component: 'Text', text: 'x', children: [{ component: 'Text', text: 'y' }] }),
  'container without children': stack({ component: 'Steps' }),
  'missing required prop': stack({ component: 'ListRow', detail: 'no title' }),
  'intent button': stack({ component: 'ActionButton', action: { label: 'Lights off', intent: 'lights_off' } }),
  'route button': stack({ component: 'ActionButton', action: { label: 'Go', query: 'go', route: '/touch/home.html' } }),
  'button with no phrase': stack({ component: 'ActionButton', action: { label: 'Go' } }),
  'cross-origin image': stack({ component: 'Image', src: '//elsewhere.example/x.png' }),
  'absolute image': stack({ component: 'Image', src: 'https://elsewhere.example/x.png' }),
  'script url image': stack({ component: 'MediaTile', src: 'javascript:womble()' }),
  'image path the browser turns cross-origin (tab)': stack({ component: 'Image', src: '/\t/elsewhere.example/x.png' }),
  'image path the browser turns cross-origin (newline)': stack({ component: 'MediaTile', src: '/\n/elsewhere.example/x.png' }),
  'too many rows': stack(...Array.from({ length: 9 }, (_, i) => ({ component: 'ListRow', title: 'snark ' + i }))),
  'too many buttons': stack(...Array.from({ length: 3 }, () => ({ component: 'ActionButton', action: { label: 'a', query: 'b' } }))),
  'too many options': stack({ component: 'Compare', children: Array.from({ length: 4 }, (_, i) => ({ component: 'Option', label: 'o' + i })) }),
  'too deep': stack(stack(stack(stack(stack({ component: 'Text', text: 'deep' }))))),
  'text too long': stack({ component: 'Text', text: 'w'.repeat(321) }),
  'field too long': stack({ component: 'ListRow', title: 'w'.repeat(161) }),
  'number out of range': stack({ component: 'Progress', value: 140 }),
  'not an object': 'Stack',
};

// ── Part B scaffolding: the REAL estate script under a fake clock ────────────
function makeClock() {
  let now = 1795900000000, seq = 0;
  const timers = new Map();
  const RealDate = Date;
  class FakeDate extends RealDate { constructor(...a) { if (a.length) super(...a); else super(now); } static now() { return now; } }
  return {
    Date: FakeDate,
    setTimeout(fn, ms) { const id = ++seq; timers.set(id, { at: now + (ms || 0), fn }); return id; },
    clearTimeout(id) { timers.delete(id); }, setInterval() { return ++seq; }, clearInterval() {},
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
function estateScript(html) {
  const anchor = html.indexOf('function askShell(');
  const start = html.lastIndexOf('(function(){', anchor);
  const end = html.indexOf('</script>', anchor);
  if (anchor < 0 || start < 0 || end < start) throw new Error('estate IIFE not found');
  return html.slice(start, end);
}
function bootEstate(html, modSrc) {
  const clock = makeClock();
  const document = makeDoc();
  const store = new Map();
  const fetched = [];
  const window = {
    addEventListener() {},
    location: { search: '?panel_id=demo-panel-0001&kiosk=1', pathname: '/touch/home.html' },
    localStorage: { getItem: (k) => (store.has(k) ? store.get(k) : null), setItem: (k, v) => store.set(k, String(v)), removeItem: (k) => store.delete(k) },
  };
  const sandbox = {
    document, window, console,
    fetch: (u, o) => { fetched.push([String(u), o && o.body]); return Promise.resolve({ ok: true, status: 200, json: () => Promise.resolve({}), body: null }); },
    addEventListener() {}, removeEventListener() {}, requestAnimationFrame: () => 0, cancelAnimationFrame() {},
    innerWidth: 1280, innerHeight: 720, devicePixelRatio: 1,
    setTimeout: clock.setTimeout, clearTimeout: clock.clearTimeout, setInterval: clock.setInterval, clearInterval: clock.clearInterval,
    Date: clock.Date, URLSearchParams, TextDecoder, Promise, Math, JSON, isNaN, parseInt, parseFloat, encodeURIComponent, AbortController,
    history: { replaceState() {} }, navigator: { mediaDevices: { getUserMedia: () => Promise.resolve({}) } },
    Audio: function () { return { play: () => Promise.resolve(), pause() {}, addEventListener() {} }; },
    localStorage: window.localStorage, location: window.location,
  };
  sandbox.window.document = document;
  sandbox.globalThis = sandbox;
  const ctx = vm.createContext(sandbox);
  vm.runInContext(modSrc, ctx, { timeout: 5000 });           // sets window.ZoePanelCard, as the script tag does
  vm.runInContext(estateScript(html), ctx, { timeout: 5000 });
  const V = sandbox.window.ZoeEstateVoice;
  const els = document.els;
  return {
    V, clock, fetched, document, window: sandbox.window,
    onAsk: () => els.full.innerHTML.indexOf('talkBtn') >= 0,
    out: () => els.askOut,
    card: () => (els.askOut ? els.askOut.querySelector('[data-panel-card]') : null),
    turn(heard, reply) { V.transcript(heard); V.thinking(); V.responding(reply); V.done(null); clock.advance(1300); },
  };
}

// ── the suite: returns the list of failed check names ───────────────────────
function runSuite(modSrc, html, execSrc) {
  const failed = [];
  let count = 0;
  function check(name, fn) {
    count++;
    try { if (fn() === false) failed.push(name); } catch (e) { failed.push(name + ' [' + (e && e.message) + ']'); }
  }
  let M;
  try { M = loadModule(modSrc); } catch (e) { return { failed: ['module loads [' + e.message + ']'], count: 1 }; }

  // Part A: the renderer
  check('A1 the catalogue is the nineteen primitives', () => M.components.slice().sort().join() === Object.keys(ONE_OF_EACH).sort().join());
  for (const name of Object.keys(ONE_OF_EACH)) {
    check('A2 draws ' + name, () => {
      const doc = makeDoc();
      const tree = ONE_OF_EACH[name];
      if (!M.check(tree).ok) return false;
      const el = M.build(tree, doc, {});
      if (!el || el._attrs['data-panel-card'] !== '1') return false;
      const want = JSON.stringify(tree).match(/"(?:text|title|value|label|detail|caption|unit|status|subtitle)":"([^"]+)"/g) || [];
      const got = texts(el);
      return want.every((kv) => got.indexOf(JSON.parse('{' + kv + '}')[Object.keys(JSON.parse('{' + kv + '}'))[0]]) >= 0);
    });
  }
  check('A3 hostile text stays text', () => {
    const doc = makeDoc();
    const el = M.build(stack({ component: 'Text', text: HOSTILE }, { component: 'ListRow', title: HOSTILE, detail: HOSTILE },
      { component: 'ActionButton', action: { label: 'x', query: HOSTILE } }), doc, {});
    const nodes = all(el);
    return texts(el).filter((t) => t === HOSTILE).length === 3
      && nodes.every((n) => !n._html && ['img', 'script'].indexOf(n.tagName) < 0)
      && nodes.every((n) => Object.values(n._attrs).every((v) => String(v).indexOf('onerror') < 0));
  });
  check('A4 the module never writes markup', () => !/innerHTML|outerHTML|insertAdjacentHTML|document\.write|\beval\(|new Function/.test(modSrc.replace(/\/\*[\s\S]*?\*\//g, '')));
  for (const why of Object.keys(REJECTED)) {
    check('A5 rejects the whole card: ' + why, () => {
      const doc = makeDoc();
      return M.check(REJECTED[why]).ok === false && M.build(REJECTED[why], doc, {}) === null && doc.made.length === 0;
    });
  }
  check('A6 the bounds are the panel bounds', () => JSON.stringify(M.bounds) === JSON.stringify({ nodes: 28, depth: 4, rows: 8, options: 3, stats: 4, actions: 2, field: 160, body: 320, total: 900, query: 80, label: 40 }));
  check('A6 eight rows fit, compact', () => {
    const el = M.build(stack(...Array.from({ length: 8 }, (_, i) => ({ component: 'ListRow', title: 'snark ' + i }))), makeDoc(), {});
    return !!el && el.classList.contains('pcd-compact');
  });
  check('A7 fixed height, no scroll trap', () => {
    const root = (M.CSS.match(/\.pcd\{[^}]*\}/) || [''])[0];
    return /max-height:\d+px/.test(root) && /overflow:hidden/.test(root) && !/overflow(-y)?:(auto|scroll)/.test(M.CSS);
  });
  check('A7 finger-sized buttons', () => Number((M.CSS.match(/\.pcd-action\{min-height:(\d+)px/) || [0, 0])[1]) >= 56);
  check('A8 no hex or rgb colour', () => !/#[0-9a-fA-F]{3,8}\b|rgba?\(|hsla?\(/.test(M.CSS) && /var\(--ink\)/.test(M.CSS) && /var\(--accent\)/.test(M.CSS));
  check('A9 a tap says its phrase once and nothing else', () => {
    const said = [];
    const el = M.build(ONE_OF_EACH.ActionButton, makeDoc(), { say: (q) => said.push(q) });
    const btn = all(el).find((n) => n.tagName === 'button');
    btn._on.click.forEach((fn) => fn({ stopPropagation() {} }));
    const quiet = M.build(ONE_OF_EACH.ActionButton, makeDoc(), {});
    all(quiet).find((n) => n.tagName === 'button')._on.click.forEach((fn) => fn({}));
    return said.length === 1 && said[0] === 'tell me more about wombles' && all(el).filter((n) => n._on.click).length === 1;
  });
  // Both themes: every colour the card paints resolves through the page's tokens (or currentColor/transparent), so a
  // light token set on the page re-colours the whole card; a named colour is only ever a hue mixed into a token.
  check('A10 every colour follows the page theme', () => {
    const decls = M.CSS.match(/(?:^|[;{])(?:color|background|background-color|border(?:-top)?|stroke|fill):[^;}]+/g) || [];
    return decls.length > 10 && decls.every((d) => /var\(--|currentColor|transparent|^[;{]?(?:fill:none|border:0)$/.test(d));
  });
  check('A10 a tone mixes page tokens only, never a fixed named colour', () => {
    const tones = M.CSS.match(/\.pcd-t-[a-z]+\{[^}]*\}/g) || [];
    return tones.length === 5 && !/,\s*(?!transparent\b|currentColor\b)[a-zA-Z]+\)/.test(M.CSS);   // nor anywhere else (a badge)
  });
  check('A11 answer text is never cut: no ellipsis, clamp or no-wrap; row titles wrap', () =>
    !/text-overflow|line-clamp|ellipsis|white-space:nowrap/.test(M.CSS) && /\.pcd-rowmain\{[^}]*overflow-wrap:anywhere/.test(M.CSS)
    && !/\.(?:slice|substring|substr)\(/.test(modSrc.replace(/\/\*[\s\S]*?\*\//g, '')));
  // The card's fit is measured once, right after it is mounted: an image must not change the layout when it loads.
  check('A12 every image box is reserved before it loads (fixed width and height)', () => {
    const box = (sel) => (M.CSS.split('}').filter((r) => r.split('{')[0].split(',').map((x) => x.trim()).indexOf(sel) >= 0)
      .map((r) => r.split('{')[1]).join(';'));
    return [box('.pcd-image'), box('.pcd-media img')].every((r) => /(?:^|;)width:(?:\d+px|100%)/.test(r) && /(?:^|;)height:\d+px/.test(r));
  });
  check('A9 rows are not tappable', () => all(M.build(ONE_OF_EACH.ListRow, makeDoc(), { say() {} })).every((n) => !n._on.click));

  // Part B: the estate
  const HEARD = 'how do i fold a paper womble', REPLY = 'First, crease the sheet in half. Then tuck the tail under.';
  check('B1 a card replaces the text of the same turn', () => {
    const e = bootEstate(html, modSrc);
    e.turn(HEARD, REPLY);
    if (!e.onAsk() || e.out().textContent !== REPLY) return false;
    const ok = e.V.card({ panel_id: 'demo-panel-0001', turn: 't1', tree: STEPS_TREE });
    return ok === true && !!e.card() && e.out().textContent === '' && texts(e.card()).indexOf('Tuck the tail under') >= 0 && e.out().classList.contains('card');
  });
  check('B2 a card for an old turn is dropped', () => {
    const e = bootEstate(html, modSrc);
    e.turn(HEARD, REPLY);
    e.V.transcript('and what about a snark');           // the next utterance has begun
    const ok = e.V.card({ tree: STEPS_TREE });
    e.V.thinking(); e.V.responding('A snark is harder.'); e.V.done(null); e.clock.advance(1300);
    return ok === false && !e.card() && e.out().textContent === 'A snark is harder.';
  });
  check('B2b the answer frames name no turn (they are main\'s): the card for the answer on screen still shows', () => {
    const e = bootEstate(html, modSrc);
    e.turn(HEARD, REPLY);                                // voice:responding exactly as main sends it: no turn key
    return e.V.card({ panel_id: 'demo-panel-0001', turn: '1765000000000000001', tree: STEPS_TREE }) === true && !!e.card();
  });
  check('B3 a card never wakes or navigates the panel', () => {
    const e = bootEstate(html, modSrc);
    const before = e.document.els.full ? e.document.els.full.innerHTML : '';
    const ok = e.V.card({ tree: STEPS_TREE });
    e.clock.advance(5000);
    return ok === false && !e.onAsk() && (e.document.els.full ? e.document.els.full.innerHTML : '') === before;
  });
  check('B4 a card that beats the answer to the screen waits for it', () => {
    const e = bootEstate(html, modSrc);
    e.V.transcript(HEARD); e.V.thinking(); e.V.responding(REPLY); e.V.done(null);
    const early = e.V.card({ tree: STEPS_TREE });       // inside the 1.2 s the estate defers a chat answer
    if (early !== true || e.onAsk()) return false;
    e.clock.advance(1300);
    return e.onAsk() && !!e.card();
  });
  check('B4 a waiting card dies with its turn', () => {
    const e = bootEstate(html, modSrc);
    e.V.transcript(HEARD); e.V.thinking(); e.V.responding(REPLY); e.V.done(null);
    e.V.card({ tree: STEPS_TREE });
    e.V.transcript('never mind'); e.V.thinking(); e.V.responding('No problem at all.'); e.V.done(null);
    e.clock.advance(1300);
    return !e.card() && e.out().textContent === 'No problem at all.';
  });
  check('B5 an undrawable card leaves the text exactly as it was', () => {
    const e = bootEstate(html, modSrc);
    e.turn(HEARD, REPLY);
    const ok = e.V.card({ tree: REJECTED['unknown component'] });
    const none = e.V.card({}); const nul = e.V.card(null);
    return ok === false && none === false && nul === false && !e.card() && e.out().textContent === REPLY && !e.out().classList.contains('card');
  });
  check('B5 a card that does not fit leaves the text exactly as it was', () => {
    const e = bootEstate(html, modSrc);
    e.turn(HEARD, REPLY);
    const PC = e.window.ZoePanelCard, build = PC.build;
    PC.build = (...a) => Object.assign(build(...a), { scrollHeight: 520, clientHeight: 430 });   // laid out taller than the card
    const ok = e.V.card({ tree: STEPS_TREE });
    const w = bootEstate(html, modSrc);
    w.turn(HEARD, REPLY);
    const PW = w.window.ZoePanelCard, bw = PW.build;
    PW.build = (...a) => Object.assign(bw(...a), { scrollHeight: 430, clientHeight: 430, scrollWidth: 1100, clientWidth: 920 });   // wider
    const wide = w.V.card({ tree: STEPS_TREE });
    if (wide !== false || w.card() || w.out().textContent !== REPLY) return false;
    const e2 = bootEstate(html, modSrc);
    e2.turn(HEARD, REPLY);
    const P2 = e2.window.ZoePanelCard, b2 = P2.build;
    P2.build = (...a) => Object.assign(b2(...a), { scrollHeight: 430, clientHeight: 430, scrollWidth: 920, clientWidth: 920 });   // control: it fits
    return ok === false && !e.card() && e.out().textContent === REPLY && !e.out().classList.contains('card')
      && e2.V.card({ tree: STEPS_TREE }) === true && !!e2.card();
  });
  check('B6 one card per answer', () => {
    const e = bootEstate(html, modSrc);
    e.turn(HEARD, REPLY);
    const first = e.V.card({ tree: STEPS_TREE });
    const second = e.V.card({ tree: ONE_OF_EACH.Stat });
    return first === true && second === false && e.out().children.length === 1;
  });
  check('B7 the next answer clears the card', () => {
    const e = bootEstate(html, modSrc);
    e.turn(HEARD, REPLY); e.V.card({ tree: STEPS_TREE });
    e.turn('thanks', 'Any time.');
    return !e.card() && e.out().textContent === 'Any time.' && !e.out().classList.contains('card');
  });
  check('B7 text that replaces a card without a thinking state drops the card layout too', () => {
    const e = bootEstate(html, modSrc);
    e.turn(HEARD, REPLY); e.V.card({ tree: STEPS_TREE });
    e.V.responding('One more thing.', { card: true });
    return !e.card() && e.out().textContent === 'One more thing.' && !e.out().classList.contains('card');
  });
  check('B8 a tap on a card button asks through the estate', () => {
    const e = bootEstate(html, modSrc);
    e.turn(HEARD, REPLY); e.V.card({ tree: ONE_OF_EACH.ActionButton });
    const btn = all(e.card()).find((n) => n.tagName === 'button');
    const n0 = e.fetched.length;
    btn._on.click.forEach((fn) => fn({ stopPropagation() {} }));
    const sent = e.fetched.slice(n0);
    return sent.length === 1 && sent[0][0].indexOf('/api/skybridge/resolve') >= 0 && String(sent[0][1]).indexOf('tell me more about wombles') >= 0;
  });

  check('B9 the idle screen stays dark: the card path never wakes, navigates or lights the panel', () => {
    const i = html.indexOf('card:function(d){');
    const body = html.slice(i, html.indexOf('\n    },', i));
    return i > 0 && !/show\(|panel_wake|wake\(|backlight|brightness|screen_on|cancelIdle|armIdleSleep/.test(body)
      && /_cur!=='ask'/.test(body);
  });

  // Part C: wiring
  check('C1 the page loads the module before the executor, cache-busted', () => {
    const a = html.search(/<script src="\/js\/touch-composed-card\.js\?v=[\w-]+"><\/script>/);
    const b = html.indexOf('<script src="/js/touch-ui-executor.js?v=');
    return a >= 0 && b > a;
  });
  check('C2 the page listens for the relayed frame', () => /addEventListener\('zoe:panel-card'/.test(html));
  check('C3 the executor relays only a frame that names this panel', () => {
    const i = execSrc.indexOf("msg.type === 'panel_card'");
    if (i < 0) return false;
    const block = execSrc.slice(i, i + 700);
    return /_pcPanel && panelMatches\(_pcPanel\)/.test(block) && block.indexOf("'zoe:panel-card'") >= 0;
  });
  check('C4 the page has no second renderer for cards', () => html.indexOf('zoe-compose.js') < 0);
  return { failed, count };
}

// ── run: the real files must pass; each broken copy must fail ───────────────
const real = runSuite(MOD_SRC, HOME, EXEC);
if (real.failed.length) {
  console.error('FAILED (' + real.failed.length + '/' + real.count + '):\n  ' + real.failed.join('\n  '));
  process.exit(1);
}

function swap(src, from, to) {
  if (src.indexOf(from) < 0) throw new Error('negative control is stale, anchor not found: ' + from);
  return src.replace(from, to);
}
const CONTROLS = [
  ['NC1 unknown components are skipped instead of rejecting the card', () => [swap(MOD_SRC, "!own(CATALOG, name)) return 'unknown component'", "!own(CATALOG, name)) return ''"), HOME, EXEC]],
  ['NC2 unknown props are let through', () => [swap(MOD_SRC, "if (!own(spec.p, key)) return 'unknown prop';", "if (!own(spec.p, key)) continue;"), HOME, EXEC]],
  ['NC3 a button may carry an intent', () => [swap(MOD_SRC, "k !== 'label' && k !== 'kind' && k !== 'query') return false;", "k === '__never__') return false;"), HOME, EXEC]],
  ['NC4 images may be cross-origin', () => [swap(MOD_SRC, "v.charAt(0) !== '/' || v.charAt(1) === '/') return false;", "false) return false;"), HOME, EXEC]],
  ['NC23 an image path may carry a tab or newline', () => [swap(MOD_SRC, "if (/[\\u0000-\\u001f\\u007f\\\\]/.test(v)) return false;", ""), HOME, EXEC]],
  ['NC24 a tone mixes in a fixed named colour', () => [swap(MOD_SRC, "var(--cat-work,var(--accent))", "cyan"), HOME, EXEC]],
  ['NC25 a card that does not fit replaces the text anyway', () => [MOD_SRC, swap(HOME, "if(el.scrollHeight>el.clientHeight+1||el.scrollWidth>el.clientWidth+1){o.textContent=was;o.className=cls;return false;}", ""), EXEC]],
  ['NC26 a card too wide for the panel replaces the text anyway', () => [MOD_SRC, swap(HOME, "||el.scrollWidth>el.clientWidth+1", ""), EXEC]],
  ['NC30 a warning badge mixes in a fixed named colour', () => [swap(MOD_SRC, "40%,var(--amber,var(--accent)))}", "40%,orange)}"), HOME, EXEC]],
  ['NC28 an image box takes its size from the image when it loads', () => [swap(MOD_SRC, '.pcd-image{display:block;width:100%;height:200px}', '.pcd-image{display:block;max-width:100%}'), HOME, EXEC]],
  ['NC29 a media tile image takes its size from the image', () => [swap(MOD_SRC, '.pcd-media img{width:160px;height:120px}', '.pcd-media img{max-height:200px}'), HOME, EXEC]],
  ['NC27 a row title is ellipsized', () => [swap(MOD_SRC, ".pcd-rowmain{flex:1;min-width:0;overflow-wrap:anywhere}", ".pcd-rowmain{flex:1;min-width:0;overflow:hidden;text-overflow:ellipsis;white-space:nowrap}"), HOME, EXEC]],
  ['NC5 the row bound is gone', () => [swap(MOD_SRC, 'n.rows > BOUNDS.rows || ', ''), HOME, EXEC]],
  ['NC6 text is written as markup', () => [swap(MOD_SRC, 'e.textContent = String(text);', 'e.innerHTML = String(text);'), HOME, EXEC]],
  ['NC7 the card scrolls inside', () => [swap(MOD_SRC, 'max-height:430px;overflow:hidden;', 'max-height:430px;overflow:auto;'), HOME, EXEC]],
  ['NC8 a hex colour sneaks in', () => [swap(MOD_SRC, 'color:var(--ink);font-size:22px', 'color:#f4f6fa;font-size:22px'), HOME, EXEC]],
  ['NC9 buttons shrink below a finger', () => [swap(MOD_SRC, '.pcd-action{min-height:56px', '.pcd-action{min-height:32px'), HOME, EXEC]],
  ['NC10 a tap does more than say its phrase', () => [swap(MOD_SRC, "if (o && typeof o.say === 'function') o.say(q);", "if (o && typeof o.say === 'function') { o.say(q); o.say(q); }"), HOME, EXEC]],
  ['NC11 the page shows a card for an old turn', () => [MOD_SRC, swap(HOME, "if(_cur!=='ask'||_ansTurn!==_turnSeq||_userTookOver)return false;", "if(_cur!=='ask'||_userTookOver)return false;"), EXEC]],
  ['NC22 the page drops a card unless an answer frame named its turn (the old wiring)', () => [MOD_SRC, swap(HOME, 'if(_askFallT){_pendCard=d;return true;}', "if(d.turn!==undefined&&String(d.turn)!==String(window.__ansKey||''))return false;if(_askFallT){_pendCard=d;return true;}"), EXEC]],
  ['NC12 the page navigates to show a card', () => [MOD_SRC, swap(HOME, "if(_cur!=='ask'||_ansTurn!==_turnSeq||_userTookOver)return false;", "if(_cur!=='ask')show('ask');"), EXEC]],
  ['NC13 a new utterance keeps the waiting card', () => [MOD_SRC, swap(HOME, '_turnSeq++;_pendCard=null;', '_turnSeq++;'), EXEC]],
  ['NC14 an early card is dropped instead of waiting', () => [MOD_SRC, swap(HOME, 'if(_askFallT){_pendCard=d;return true;}', 'if(_askFallT){return false;}'), EXEC]],
  ['NC15 an undrawable card blanks the answer', () => [MOD_SRC, swap(HOME, "if(!el)return false;                                     // not drawable", "if(!el){o.textContent='';return false;}                  // not drawable"), EXEC]],
  ['NC16 a second card stacks on the first', () => [MOD_SRC, swap(HOME, "if(!o||!o.textContent||o.querySelector('[data-panel-card]'))return false;", "if(!o)return false;"), EXEC]],
  ['NC19 the next answer keeps the card layout', () => [MOD_SRC, swap(HOME, "o.textContent=a||'';o.classList.remove('card');", "o.textContent=a||'';"), EXEC]],
  ['NC20 a background colour is fixed, not a token', () => [swap(MOD_SRC, "background:color-mix(in srgb,var(--pcd-a) 9%,transparent);", "background:black;"), HOME, EXEC]],
  ['NC21 the card path wakes the panel', () => [MOD_SRC, swap(HOME, "_voiceScreen=true;armAutoHome();\n        return true;", "_voiceScreen=true;armAutoHome();show('ask');\n        return true;"), EXEC]],
  ['NC17 the executor relays a frame that names no panel', () => [MOD_SRC, HOME, swap(EXEC, 'if (_pcPanel && panelMatches(_pcPanel)) {', 'if (true) {')]],
  ['NC18 the module is loaded after the executor', () => [MOD_SRC, swap(swap(HOME, /<script src="\/js\/touch-composed-card\.js\?v=[\w-]+"><\/script>\n/.exec(HOME)[0], ''), '</body>', '<script src="/js/touch-composed-card.js?v=pc-1"></script></body>'), EXEC]],
];
let bad = 0;
for (const [name, make] of CONTROLS) {
  let res;
  try { res = runSuite(...make()); } catch (e) { console.error('CONTROL ERROR ' + name + ': ' + e.message); bad++; continue; }
  if (!res.failed.length) { console.error('CONTROL DID NOT GO RED: ' + name); bad++; }
}
if (bad) process.exit(1);
console.log(real.count + ' checks passed; ' + CONTROLS.length + ' negative controls went red');
