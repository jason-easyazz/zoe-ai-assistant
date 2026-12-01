/*
 * The estate's Routines screen (js/touch-routines-space.js, stage `routines` in touch/home.html) — no browser, no network.
 *
 * Runs the REAL module against a DOM shim whose innerHTML setter throws (every server string is textContent) and fake estate
 * helpers. Pins: a refused read is the sign-in prompt with no rows; routines and their steps are drawn; up / down send the move;
 * a step and a routine are removed only after the confirm says yes; pause today / back on; a new routine is made from three
 * chip choices only (Create stays off until all three) and then cues the voice; "Say it" opens the listen path with the words
 * to say; no text input is ever created; unmount empties the host and drops a late answer; home.html loads the module, hides
 * the tile until the server answers, and unmounts the screen on every navigation and clearPrivate.
 * Negative controls: RTN_SRC=<mutated copy> (e.g. delete without the confirm, or create with fewer than three choices) -> red.
 */
const fs = require('fs');
const path = require('path');
const assert = require('assert');
const vm = require('vm');

const src = fs.readFileSync(process.env.RTN_SRC || path.join(__dirname, 'js/touch-routines-space.js'), 'utf8');
const homeHtml = fs.readFileSync(path.join(__dirname, 'touch/home.html'), 'utf8');

function makeDom() {
  const made = [];
  function makeEl(tag) {
    const el = {
      tagName: String(tag).toUpperCase(), id: '', className: '', children: [], parentNode: null, _text: '', listeners: {},
      disabled: false, onclick: null,
      appendChild(c) { c.parentNode = el; el.children.push(c); return c; },
      removeChild(c) { el.children = el.children.filter((x) => x !== c); c.parentNode = null; return c; },
      get firstChild() { return el.children[0] || null; },
      addEventListener(t, fn) { (el.listeners[t] = el.listeners[t] || []).push(fn); },
      click() { if (el.disabled) return; (el.listeners.click || []).forEach((fn) => fn({})); },
      get textContent() { return el._text + el.children.map((c) => c.textContent).join(''); },
      set textContent(v) { el._text = String(v); },
      set innerHTML(_v) { throw new Error('innerHTML used'); },
    };
    made.push(el);
    return el;
  }
  const head = makeEl('head');
  const document = { head, createElement: makeEl, getElementById: () => null };
  const all = (root) => [root, ...root.children.flatMap(all)];
  return { document, made, all };
}

const flush = () => new Promise((r) => setImmediate(r));
const ME = { id: 'member-a', name: 'A', role: 'adult', me: true };
const KID = { id: 'member-k', name: 'Kit', role: 'child', me: false };
const ROUTINE = { id: 'r-1', name: 'Morning', anchor: 'waking', days: 'school_days', for: 'member-k', household: false, given: true,
  paused: [], steps: [{ id: 's1', text: '<b>teeth</b>', kind: 'check', position: 1 }, { id: 's2', text: 'bag', kind: 'take_with', position: 2 }] };

function boot(getResult) {
  const { document, made, all } = makeDom();
  const timers = [];
  const ctx = { window: {}, setTimeout: (fn) => { timers.push(fn); return timers.length; }, clearTimeout() {}, String, Array, JSON,
    Date, Promise, Object, encodeURIComponent };
  ctx.window = ctx; ctx.document = document;
  vm.createContext(ctx);
  vm.runInContext(src, ctx);
  const calls = [], says = [], confirms = [];
  let signIns = 0;
  const host = document.createElement('div');
  host.className = 'rtnf';
  const opts = {
    apiGet: () => { calls.push(['GET']); return getResult(); },
    apiJson: (m, u, b) => { calls.push([m, u, b]); return Promise.resolve({ id: 'r-2', name: 'Bedtime', for: 'member-a', household: false }); },
    toast() {}, say: (c) => says.push(c), signIn: () => { signIns += 1; },
    confirm: (o, yes) => confirms.push({ o, yes }),
  };
  const btn = (label) => all(host).filter((e) => e.tagName === 'BUTTON' && e.textContent === label);
  return { ctx, host, opts, calls, says, confirms, btn, signIns: () => signIns, made, timers };
}
let passed = 0;
const ok = (c, m) => { assert.ok(c, m); passed += 1; };
const ok200 = () => Promise.resolve({ routines: [ROUTINE], people: [ME, KID] });

(async () => {
  // 1. a refused read is the sign-in prompt, no rows
  let t = boot(() => Promise.reject(new Error('auth')));
  t.ctx.ZoeRoutinesSpace.mount(t.host, t.opts);
  await flush();
  ok(/Sign in/.test(t.host.textContent) && !/Morning/.test(t.host.textContent), 'sign-in prompt, no rows');
  t.btn('Sign in')[0].click();
  ok(t.signIns() === 1, 'the who+PIN card is asked for');

  // 2. rows, textContent only, moves, confirm-first removal, pause
  t = boot(ok200);
  t.ctx.ZoeRoutinesSpace.mount(t.host, t.opts);
  await flush();
  ok(/Morning/.test(t.host.textContent) && /For Kit/.test(t.host.textContent) && /School days/.test(t.host.textContent), 'drawn');
  ok(/<b>teeth<\/b>/.test(t.host.textContent), 'a step is text, never markup');
  t.btn('↓')[0].click();
  ok(JSON.stringify(t.calls[1]) === JSON.stringify(['POST', '/api/routines/r-1/steps/s1/move', { to: 'down' }]), 'down sends the move');
  await flush(); await flush();                                       // the move's answer redraws the screen
  const n = t.calls.length;
  t.btn('✕')[0].click();
  ok(t.calls.length === n && t.confirms.length === 1, 'nothing is removed before the confirm');
  t.confirms[0].yes();
  ok(t.calls[n][0] === 'DELETE' && t.calls[n][1] === '/api/routines/r-1/steps/s1', 'removed after yes');
  await flush(); await flush();
  t.btn('Delete')[0].click();
  ok(t.confirms.length === 2 && !t.calls.some((c) => c[0] === 'DELETE' && c[1] === '/api/routines/r-1'), 'delete asks first');
  t.btn('Pause today')[0].click();
  ok(t.calls.some((c) => c[0] === 'POST' && c[1] === '/api/routines/r-1/pause'), 'pause today');
  await flush(); await flush();
  t.btn('Add a step')[0].click();
  ok(/add … to Kit’s morning routine every day/.test(t.says[0]), 'Say it opens the listen path with the words');

  // 2b. a double tap is ONE change, for every kind (review thread on f60f4958: a double tap on Create made two routines). The
  // answer is held back, so the first change is in flight when the second tap comes. Control run: RTN_SRC with act's in-flight
  // check dropped sends two of each.
  const held = () => {
    const tt = boot(ok200);
    tt.opts.apiJson = (m, u, b) => { tt.calls.push([m, u, b]); return new Promise(() => {}); };   // never answers: in flight
    return tt;
  };
  const sent = (tt, m, u) => tt.calls.filter((c) => c[0] === m && c[1] === u).length;
  for (const [label, m, u, confirm] of [['↓', 'POST', '/api/routines/r-1/steps/s1/move'], ['✕', 'DELETE', '/api/routines/r-1/steps/s1', true],
    ['Pause today', 'POST', '/api/routines/r-1/pause'], ['Delete', 'DELETE', '/api/routines/r-1', true]]) {
    const tt = held();
    tt.ctx.ZoeRoutinesSpace.mount(tt.host, tt.opts);
    await flush();
    const b = tt.btn(label)[0];
    b.click(); b.click();
    if (confirm) { tt.confirms.forEach((c) => c.yes()); }
    await flush();
    ok(sent(tt, m, u) === 1, `a double tap on ${label} is one change`);
    ok(tt.btn('↑').concat(tt.btn('↓'), tt.btn('Delete')).every((x) => x.disabled), `every button waits while ${label} is in flight`);
  }
  {
    const tt = held();
    tt.ctx.ZoeRoutinesSpace.mount(tt.host, tt.opts);
    await flush();
    tt.btn('Days')[0].click();
    const ed = tt.btn('Every day')[0];
    ed.click(); ed.click();
    await flush();
    ok(sent(tt, 'PATCH', '/api/routines/r-1') === 1, 'a double tap on a Days choice is one change');
  }
  {
    const tt = held();
    tt.ctx.ZoeRoutinesSpace.mount(tt.host, tt.opts);
    await flush();
    tt.btn('New routine')[0].click();
    tt.btn('Kit')[0].click(); tt.btn('Bedtime')[0].click(); tt.btn('Weekends')[0].click();
    const go = tt.btn('Create')[0];
    go.click(); go.click();
    await flush();
    ok(sent(tt, 'POST', '/api/routines') === 1, 'a double tap on Create makes ONE routine');
  }

  // 3. a new routine from three chips only
  t = boot(ok200);
  t.ctx.ZoeRoutinesSpace.mount(t.host, t.opts);
  await flush();
  t.btn('New routine')[0].click();
  const create = t.btn('Create')[0];
  t.btn('Kit')[0].click(); t.btn('Bedtime')[0].click();
  create.click();
  ok(!t.calls.some((c) => c[1] === '/api/routines'), 'Create is off with two choices');
  t.btn('Weekends')[0].click();
  create.click();
  await flush();
  const post = t.calls.find((c) => c[1] === '/api/routines');
  ok(post && post[2].for === 'member-k' && post[2].anchor === 'bed' && post[2].days === 'weekends' && post[2].steps.length === 0, 'POST');
  ok(t.says.length === 1 && /Now say/.test(t.says[0]), 'then the voice cue');
  ok(!t.made.some((e) => e.tagName === 'INPUT' || e.tagName === 'TEXTAREA'), 'no text input anywhere');

  // 3b. an existing routine's days: the three chips, the current one lit; a pick is a PATCH of the days only (landing review of
  // f15fc096). Control run: RTN_SRC with the Days button removed fails this.
  t = boot(ok200);
  t.ctx.ZoeRoutinesSpace.mount(t.host, t.opts);
  await flush();
  t.btn('Days')[0].click();
  ok(/\bon\b/.test(t.btn('School days')[0].className) && !/\bon\b/.test(t.btn('Weekends')[0].className), 'the current days are lit');
  const before = t.calls.length;
  t.btn('School days')[0].click();
  ok(t.calls.length === before + 1 && t.calls[before][0] === 'GET', 'the same days again changes nothing');
  await flush();
  t.btn('Days')[0].click();
  t.btn('Every day')[0].click();
  ok(JSON.stringify(t.calls[t.calls.length - 1]) === JSON.stringify(['PATCH', '/api/routines/r-1', { days: 'every_day' }]), 'PATCH days');
  ok(!t.made.some((e) => e.tagName === 'INPUT' || e.tagName === 'TEXTAREA'), 'still no text input');

  // 3c. a creation answered after the screen was left (or opened again) prompts nothing and throws nothing (review thread).
  // Control run: RTN_SRC with act's generation check dropped throws reading data.people.
  t = boot(ok200);
  let answer;
  t.opts.apiJson = (m, u, b) => { t.calls.push([m, u, b]); return new Promise((r) => { answer = r; }); };
  t.ctx.ZoeRoutinesSpace.mount(t.host, t.opts);
  await flush();
  t.btn('New routine')[0].click();
  t.btn('Kit')[0].click(); t.btn('Bedtime')[0].click(); t.btn('Weekends')[0].click();
  t.btn('Create')[0].click();
  t.ctx.ZoeRoutinesSpace.unmount();
  answer({ id: 'r-2', name: 'Bedtime', for: 'member-k', household: false });
  await flush(); await flush();
  ok(t.says.length === 0, 'no voice cue after the screen was left');
  t.ctx.ZoeRoutinesSpace.mount(t.host, t.opts);
  await flush();
  t.btn('New routine')[0].click();
  t.btn('Kit')[0].click(); t.btn('Bedtime')[0].click(); t.btn('Weekends')[0].click();
  t.btn('Create')[0].click();
  t.ctx.ZoeRoutinesSpace.mount(t.host, t.opts);                       // opened again before the answer came
  answer({ id: 'r-2', name: 'Bedtime', for: 'member-k', household: false });
  await flush(); await flush();
  ok(t.says.length === 0, 'and none on the screen opened again');

  // 4. unmount empties the host and drops a late answer
  let late;
  t = boot(() => new Promise((r) => { late = r; }));
  t.ctx.ZoeRoutinesSpace.mount(t.host, t.opts);
  t.ctx.ZoeRoutinesSpace.unmount();
  late({ routines: [ROUTINE], people: [ME] });
  await flush();
  ok(t.host.children.length === 0, 'unmounted host stays empty');
  t = boot(ok200);
  t.ctx.ZoeRoutinesSpace.mount(t.host, t.opts);
  await flush();
  t.timers.forEach((fn) => fn());
  ok(!/Morning/.test(t.host.textContent), 'the idle window forgets what was shown');

  // 5. home.html wiring
  ok(homeHtml.indexOf('/js/touch-routines-space.js?v=') > 0, 'loaded');
  ok(/if\(id==='routines'\)wireRoutines\(\);/.test(homeHtml), 'mounted on show');
  ok((homeHtml.match(/ZoeRoutinesSpace\.unmount\(\)/g) || []).length >= 2, 'unmounted on navigation and clearPrivate');
  // Flag off = main (review of a9c99b31, finding 5): nothing routines-shaped loads, draws or asks unless the panel's own config
  // says ``routines: true``. Control runs: a static <script> tag back for the module, or the tile back in DESTS, fails these.
  ok(!/<script src="\/js\/touch-routines-space\.js/.test(homeHtml), 'no static script tag: fetched only when routines are on');
  ok(!/\{id:'routines'/.test(homeHtml), 'no launcher tile until routines are on');
  ok(/if\(d\.routines===true\)routinesOn\(\);/.test(homeHtml), 'the one switch: the panel config the kiosk already loads');
  // The tile is added only once the screen's module has loaded (review thread: a tap while loading opened a blank screen).
  // Control run: the tile added straight from routinesOn() again fails this.
  ok(/if\(u\.indexOf\('touch-routines-space\.js'\)>=0\)sc\.onload=routinesTile;/.test(homeHtml) && !/routinesTile\(\);/.test(homeHtml)
    && !/function routinesOn\(\)\{[^}]*lgrid/.test(homeHtml), 'the tile after the module loads, and only then');
  // The screen's host is a bounded, scrollable area above the dock (review thread: controls fell off-screen). Control run: with
  // the .rtnf rule removed from home.html this fails.
  ok(/\.rtnf\{position:absolute;[^}]*bottom:116px;[^}]*overflow-y:auto/.test(homeHtml), 'a bounded scroll area above the dock');
  ok(!/\/api\/routines\//.test(homeHtml), 'the kiosk itself never calls a routines route');
  console.log(`routines space: ${passed} checks passed`);
})().catch((e) => { console.error(e); process.exit(1); });
