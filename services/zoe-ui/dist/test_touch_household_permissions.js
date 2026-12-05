/*
 * The Permissions section (js/household-permissions.js) in the panel's Settings - no browser, no network. Owner decisions
 * 2026-12-01: "a permissions section with the ability to set a carer, parent or guardian", "based off permissions in settings",
 * "Desktop and panel" (the desktop entry is a switch-on prerequisite, not in this change: open-problems.md).
 *
 * Runs the REAL module against a DOM shim whose innerHTML setter throws (every server string is textContent) and a fake fetch.
 * Pins: a refused read says so; each pair reads "<who> is <whom>'s <role>" with its four switches lit as the grant says; a switch
 * sends ONE PATCH of that permission only; Remove asks first; adding is three picks (who, the role, for whom), never typed, with
 * Add off until all three; no text input anywhere; a late answer after unmount paints nothing; settings.html and home.html mount
 * it (panel: an admin only, loaded with routines), the desktop page loads nothing of it, and it links nowhere.
 * Negative controls: PERM_SRC=<mutated copy> (e.g. a switch that PATCHes every permission, or Add on with two picks) -> red.
 */
const fs = require('fs');
const path = require('path');
const assert = require('assert');
const vm = require('vm');

const src = fs.readFileSync(process.env.PERM_SRC || path.join(__dirname, 'js/household-permissions.js'), 'utf8');
const homeHtml = fs.readFileSync(path.join(__dirname, 'touch/home.html'), 'utf8');
const desk = fs.readFileSync(path.join(__dirname, 'settings.html'), 'utf8');

function makeDom() {
  const made = [];
  function makeEl(tag) {
    const el = {
      tagName: String(tag).toUpperCase(), id: '', className: '', children: [], parentNode: null, _text: '', listeners: {}, attrs: {},
      disabled: false, type: '',
      appendChild(c) { c.parentNode = el; el.children.push(c); return c; },
      removeChild(c) { el.children = el.children.filter((x) => x !== c); c.parentNode = null; return c; },
      get firstChild() { return el.children[0] || null; },
      addEventListener(t, fn) { (el.listeners[t] = el.listeners[t] || []).push(fn); },
      setAttribute(k, v) { el.attrs[k] = String(v); },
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
const DATA = () => ({
  grants: [{ id: 'g-1', cared_for: 'm-dad', carer_ref: 'm-a', role: 'carer',
    permissions: { see_routines: true, see_medicine: true, tick_ordinary: true, tick_medicine: false } }],
  members: [{ id: 'm-a', name: 'A' }, { id: 'm-dad', name: '<b>Dad</b>' }, { id: 'm-k', name: 'Kit' }],
  guests: [{ id: 'p-9', name: 'Quinn' }],
});

function boot(getResult) {
  const { document, made, all } = makeDom();
  const ctx = { window: {}, document, String, Array, JSON, Promise, Object, encodeURIComponent };
  ctx.window = ctx;
  vm.createContext(ctx);
  vm.runInContext(src, ctx);
  const calls = [], confirms = [];
  const host = document.createElement('div');
  const opts = {
    fetchJson: (m, u, b) => { calls.push([m, u, b]); return m === 'GET' ? getResult() : Promise.resolve(m === 'PATCH'
      ? { id: 'g-1', permissions: Object.assign({}, DATA().grants[0].permissions, b.permissions) } : { id: 'g-2' }); },
    toast() {}, confirm: (o, yes) => confirms.push({ o, yes }),
  };
  const btn = (label) => all(host).filter((e) => e.tagName === 'BUTTON' && e.textContent === label);
  return { ctx, host, opts, calls, confirms, btn, made };
}
let passed = 0;
const ok = (c, m) => { assert.ok(c, m); passed += 1; };

(async () => {
  // 1. a refused read says so (an admin only; flag off = 404)
  let t = boot(() => Promise.reject(Object.assign(new Error('http 403'), { status: 403 })));
  t.ctx.ZoePermissions.mount(t.host, t.opts);
  await flush();
  ok(/Only an admin/.test(t.host.textContent), 'a non-admin is told, nothing listed');

  // 2. the pair, its switches, one PATCH per switch, remove after the confirm
  t = boot(() => Promise.resolve(DATA()));
  t.ctx.ZoePermissions.mount(t.host, t.opts);
  await flush();
  ok(/A is <b>Dad<\/b>’s carer/.test(t.host.textContent), 'the pair reads as words, a name is text never markup');
  const lit = (label) => /\bon\b/.test(t.btn(label)[0].className);
  ok(lit('Sees their routines') && lit('Sees their medication') && lit('Ticks their steps') && !lit('Ticks their medicine'),
    'the switches show the grant');
  t.btn('Ticks their medicine')[0].click();
  await flush();
  const patch = t.calls.find((c) => c[0] === 'PATCH');
  ok(patch && patch[1] === '/api/routines/carers/g-1' && JSON.stringify(patch[2]) === JSON.stringify({ permissions: { tick_medicine: true } }),
    'one PATCH of that permission only');
  ok(lit('Ticks their medicine'), 'and it shows the answer');
  t.btn('Remove')[0].click();
  ok(t.confirms.length === 1 && !t.calls.some((c) => c[0] === 'DELETE'), 'remove asks first');
  t.confirms[0].yes();
  await flush();
  ok(t.calls.some((c) => c[0] === 'DELETE' && c[1] === '/api/routines/carers/g-1'), 'removed after yes');

  // 2b. a double tap is ONE change (the class from the review of f60f4958). The answer is held back. Control run: PERM_SRC with
  // call()'s in-flight check dropped sends two removals.
  {
    const tt = boot(() => Promise.resolve(DATA()));
    tt.opts.fetchJson = (m, u, b) => { tt.calls.push([m, u, b]); return m === 'GET' ? Promise.resolve(DATA()) : new Promise(() => {}); };
    tt.ctx.ZoePermissions.mount(tt.host, tt.opts);
    await flush();
    tt.btn('Remove')[0].click(); tt.btn('Remove')[0].click();
    tt.confirms.forEach((c) => c.yes());
    await flush();
    ok(tt.calls.filter((c) => c[0] === 'DELETE').length === 1, 'a double tap on Remove is one removal');
    ok(tt.btn('Ticks their medicine')[0].disabled, 'every button waits while it is in flight');
  }

  // 3. adding: three picks, never typed
  t = boot(() => Promise.resolve(DATA()));
  t.ctx.ZoePermissions.mount(t.host, t.opts);
  await flush();
  t.btn('Add')[0].click();
  const add = t.btn('Add')[0];
  t.btn('Quinn (guest)')[0].click();
  t.btn('Guardian')[0].click();
  add.click();
  ok(!t.calls.some((c) => c[0] === 'POST'), 'Add is off with two picks');
  t.btn('Kit').slice(-1)[0].click();                      // the "For whom?" row (drawn after "Who?")
  add.click();
  await flush();
  const post = t.calls.find((c) => c[0] === 'POST');
  ok(post && JSON.stringify(post[2]) === JSON.stringify({ cared_for: 'm-k', role: 'guardian', carer_guest: 'p-9' }), 'the POST');
  ok(!t.made.some((e) => e.tagName === 'INPUT' || e.tagName === 'TEXTAREA' || e.tagName === 'SELECT'), 'nothing typed anywhere');

  // 4. a late answer after unmount paints nothing
  let late;
  t = boot(() => new Promise((r) => { late = r; }));
  t.ctx.ZoePermissions.mount(t.host, t.opts);
  t.ctx.ZoePermissions.unmount();
  late(DATA());
  await flush();
  ok(t.host.children.length === 0, 'unmounted host stays empty');

  // 5. the pages. The desktop Settings page loads NOTHING of it and asks nothing (flag off = main: it has no routines signal of its
  // own yet; its entry comes with #2739's settings page, a prerequisite before ZOE_ROUTINES is switched on). The panel loads it
  // only with routines on, and only for an admin. Control run: the desktop's script tag or carers probe back fails this.
  ok(!/household-permissions|ZoePermissions|\/api\/routines/.test(desk), 'the desktop page loads and asks nothing of it');
  // Settings drawn before the module arrived is drawn again once it has (landing review of #2785). Control run: with the
  // module's onload dropped from home.html this fails.
  ok(/if\(u\.indexOf\('household-permissions\.js'\)>=0\)sc\.onload=function\(\)\{if\(_cur==='settings'\)wireSettings\(\);\};/.test(homeHtml),
    'the panel re-draws an open Settings once the module has loaded');
  ok(/'\/js\/household-permissions\.js\?v=\d+'\]\.forEach/.test(homeHtml) && !/<script src="\/js\/household-permissions/.test(homeHtml),
    'the panel loads it only with routines on');
  ok(/if\(sessionAdmin\(\)&&typeof ZoePermissions!=='undefined'\)secs\.push\(\{t:'Permissions'/.test(homeHtml)
    && /function sessionAdmin\(\)\{var u=sessionMember\(\);return !!u&&String\(u\.role\|\|''\)\.toLowerCase\(\)==='admin';\}/.test(homeHtml),
    'the panel shows it only to a signed-in admin');
  ok((homeHtml.match(/window\.ZoePermissions\)window\.ZoePermissions\.unmount\(\)/g) || []).length >= 2
    && /if\(!h\)\{P\.unmount\(\);return;\}/.test(homeHtml), 'unmounted on navigation, clearPrivate and a non-admin Settings');
  const code = src.replace(/\/\*[\s\S]*?\*\//g, '');
  ok(!/touch\/|settings\.html|href|location/.test(code), 'no link anywhere in the component');
  console.log(`household permissions: ${passed} checks passed`);
})().catch((e) => { console.error(e); process.exit(1); });
