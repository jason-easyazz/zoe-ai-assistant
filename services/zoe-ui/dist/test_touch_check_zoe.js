/*
 * The estate's "Check Zoe" page (touch/home.html stage `zoecheck`, js/touch-check-zoe.js) - no browser, no network.
 *
 * Part A runs the REAL js/touch-check-zoe.js against a DOM shim whose innerHTML setter throws (every server string goes in through
 * textContent) and a fake server:
 *   page     -> sections in the server's order, one row per check with the server's sentence, a green/amber dot, and a
 *               "Needs an adult" tag ONLY on rows that need attention; the summary counts them; no <input>/<textarea>/<select>;
 *   again    -> "Check again" asks the server again and redraws;
 *   refused  -> a 403 shows the plain "ask an adult" line and no check sentence; a 404 says it is not switched on;
 *   late     -> unmount() drops a response that lands afterwards.
 * Part B pins home.html wiring: the script before the estate script, the stage, the unmount on navigation, the Settings > System
 * row hidden until the route answers 200, the request through zfetch (a 403 must not raise the PIN card) and no desktop link.
 *
 * Negative controls run while writing this (each broke the harness, then was restored): writing the sentence with innerHTML;
 * drawing the "Needs an adult" tag on ok rows; dropping the gen check in load() (the late answer repainted after unmount).
 */
const fs = require('fs');
const path = require('path');
const assert = require('assert');
const vm = require('vm');

const src = fs.readFileSync(path.join(__dirname, 'js/touch-check-zoe.js'), 'utf8');
const home = fs.readFileSync(path.join(__dirname, 'touch/home.html'), 'utf8');

let checks = 0;
const ok = (c, m) => { assert(c, m); checks++; };
const eq = (a, b, m) => { assert.strictEqual(a, b, m); checks++; };

function makeEl(tag) {
  const attrs = {};
  const el = {
    tagName: tag, className: '', children: [], parentNode: null, _text: '', listeners: {}, type: '',
    setAttribute(k, v) { attrs[k] = String(v); }, getAttribute(k) { return k in attrs ? attrs[k] : null; },
    appendChild(c) { if (c.parentNode) c.parentNode.removeChild(c); c.parentNode = el; el.children.push(c); return c; },
    removeChild(c) { el.children = el.children.filter((x) => x !== c); c.parentNode = null; return c; },
    get firstChild() { return el.children[0] || null; },
    addEventListener(t, fn) { (el.listeners[t] = el.listeners[t] || []).push(fn); },
    click() { (el.listeners.click || []).forEach((fn) => fn({ target: el })); },
    get textContent() { return el._text + el.children.map((c) => c.textContent).join(''); },
    set textContent(v) { el._text = String(v); el.children.forEach((c) => { c.parentNode = null; }); el.children = []; },
    set innerHTML(_v) { throw new Error('innerHTML used: strings must be set with textContent'); },
  };
  return el;
}
function walk(n, out = []) { out.push(n); n.children.forEach((c) => walk(c, out)); return out; }
const cls = (n, c) => (n.className || '').split(/\s+/).includes(c);
const all = (host, c) => walk(host).filter((n) => cls(n, c));
const tick = () => new Promise((r) => setImmediate(r));
const settle = async () => { for (let i = 0; i < 6; i++) await tick(); };

// Invented sentences: the component must show exactly what the server sends.
const PAGE = {
  sections: ['Talking to Zoe', 'Home and music', 'Keeping things safe'],
  attention: 2,
  checks: [
    { id: 'brain', section: 'Talking to Zoe', state: 'ok', sentence: 'Sentence brain ok.', fix: 'none' },
    { id: 'music', section: 'Home and music', state: 'attention', sentence: 'Sentence music down.', fix: 'adult' },
    { id: 'speech_output', section: 'Talking to Zoe', state: 'ok', sentence: 'Sentence speech ok.', fix: 'none' },
    { id: 'backup', section: 'Keeping things safe', state: 'attention', sentence: 'Sentence backup old.', fix: 'adult' },
  ],
};

function boot() {
  const window = { document: { createElement: makeEl } };
  const ctx = { window, String, Array, Object, Math, Error, Promise, console };
  vm.createContext(ctx);
  vm.runInContext(src, ctx);
  return window.ZoeCheckZoe;
}

(async () => {
  // ---- Part A: the component ----
  const Z = boot();
  eq(Z.PATH, '/api/check-zoe', 'one read-only route');
  eq(Z.summary(PAGE), '2 things need attention.', 'summary counts the rows that are not ok');
  eq(Z.summary({ checks: [PAGE.checks[0]] }), 'Everything looks fine.', 'all ok');
  eq(Z.summary({ checks: [PAGE.checks[1]] }), '1 thing needs attention.', 'singular');
  eq(Z.summary(null), 'Couldn’t check Zoe just now.', 'no answer');

  let answers = [{ status: 200, json: PAGE }];
  const asked = [];
  const request = (p) => { asked.push(p); return Promise.resolve(answers.shift()); };
  let host = makeEl('div');
  Z.mount(host, { request, setMeta() {} });
  await settle();
  eq(asked.length, 1, 'mount asks once');
  const secs = all(host, 'czsec').map((s) => all(s, 'czsec-t')[0].textContent);
  eq(JSON.stringify(secs), JSON.stringify(PAGE.sections), 'sections in the server order');
  const rows = all(host, 'czrow');
  eq(rows.length, 4, 'one row per check');
  const talking = all(host, 'czsec')[0];
  eq(all(talking, 'czrow').map((r) => r.getAttribute('data-check')).join(','), 'brain,speech_output', 'rows grouped under their section, in server order');
  PAGE.checks.forEach((c) => {
    const r = rows.find((x) => x.getAttribute('data-check') === c.id);
    ok(r, 'row for ' + c.id);
    eq(all(r, 'czs')[0].textContent, c.sentence, 'the server sentence for ' + c.id);
    eq(all(r, 'czdot').length === 1 && cls(all(r, 'czdot')[0], c.state === 'ok' ? 'ok' : 'warn'), true, 'dot colour for ' + c.id);
    eq(all(r, 'cztag').length, c.state === 'ok' ? 0 : 1, 'adult tag only when it needs attention: ' + c.id);
  });
  eq(all(host, 'cztag')[0].textContent, 'Needs an adult', 'tag wording');
  eq(all(host, 'czsum-t')[0].textContent, '2 things need attention.', 'summary line');
  ok(!walk(host).some((n) => /^(input|textarea|select)$/i.test(n.tagName)), 'no keyboard: no input, textarea or select');

  // Check again
  answers = [{ status: 200, json: { sections: PAGE.sections, checks: [PAGE.checks[0]] } }];
  const again = all(host, 'czagain')[0];
  ok(again && again.tagName === 'button', 'Check again is a button');
  again.click();
  await settle();
  eq(asked.length, 2, 'Check again asks the server again');
  eq(all(host, 'czrow').length, 1, 'redrawn from the new answer');
  eq(all(host, 'czsum-t')[0].textContent, 'Everything looks fine.', 'new summary');

  // refused / off
  answers = [{ status: 403, json: { detail: 'admin_or_panel' } }];
  Z.mount(host, { request });
  await settle();
  eq(all(host, 'czrow').length, 0, '403: no check rows');
  ok(/adult with Zoe admin/.test(host.textContent), '403: the plain ask-an-adult line');
  answers = [{ status: 404, json: null }];
  Z.mount(host, { request });
  await settle();
  ok(/isn’t switched on/.test(host.textContent), '404: not switched on');
  answers = [{ status: 500, json: { detail: 'Traceback SECRET-like' } }];
  Z.mount(host, { request });
  await settle();
  ok(!/SECRET/.test(host.textContent), 'a server error body is never shown');

  // late answer after unmount
  let resolveLate;
  Z.mount(host, { request: () => new Promise((r) => { resolveLate = r; }) });
  Z.unmount();
  resolveLate({ status: 200, json: PAGE });
  await settle();
  eq(host.children.length, 0, 'a late answer after unmount paints nothing');
  // ...and a late answer from an earlier mount never paints over a newer one
  Z.mount(host, { request: () => new Promise((r) => { resolveLate = r; }) });
  Z.mount(host, { request: () => Promise.resolve({ status: 200, json: { sections: PAGE.sections, checks: [PAGE.checks[0]] } }) });
  await settle();
  resolveLate({ status: 200, json: PAGE });
  await settle();
  eq(all(host, 'czrow').length, 1, 'a stale answer from the earlier mount is dropped');

  // ---- Part B: home.html wiring ----
  const iScript = home.indexOf('<script src="/js/touch-check-zoe.js');
  ok(iScript > 0 && iScript < home.indexOf('var FULL='), 'script loads before the estate script');
  ok(/zoecheck:\{home:true[^\n]*\n\s*html:'<div class="chttl">Check Zoe<\/div><div class="chmeta" id="czMeta"><\/div><div class="czf" id="czBody"><\/div>'\}/.test(home), 'the zoecheck stage');
  ok(home.includes("if(window.ZoeCheckZoe)window.ZoeCheckZoe.unmount();"), 'show() unmounts it on every navigation');
  ok(home.includes("if(id==='zoecheck')wireCheckZoe();"), 'show() wires the stage');
  ok(/var CZROW='<div class="srow2" data-act="checkzoe" id="setCheckZoe" style="display:none">/.test(home), 'Settings row hidden until the route answers');
  eq((home.match(/'\+CZROW\+'/g) || []).length, 2, 'the row is in the System section for a guest (the panel) and a member');
  ok(home.includes("if(a==='checkzoe')show('zoecheck');"), 'tapping the row opens the stage');
  const block = home.slice(home.indexOf('// CHECKZOE-BEGIN'), home.indexOf('// CHECKZOE-END'));
  ok(block.length > 100, 'CHECKZOE block present');
  ok(/zfetch\(path,[^\n]*quiet:true/.test(block) && !/[^a-z]fetch\(/.test(block) && !/apiGet\(/.test(block), 'requests go through zfetch with quiet:true (a failure must not flip the global "Can\'t reach Zoe" indicator) and never apiGet (a 403 must not raise the PIN card)');
  ok(/function zfetch\(url,opts,ms\)\{opts=opts\|\|\{\};var quiet=!!opts\.quiet;/.test(home) && /if\(!quiet\)zoeReach\(false\)/.test(home), 'zfetch honours quiet: it keeps the deadline and skips the offline line');
  ok(/res\.status!==200/.test(block), 'anything but 200 hides the row');
  ok(!/href=|location\.|window\.open/.test(block) && !/\.html/.test(block), 'no link to any page from the block (desktop is desktop, touch is touch)');

  // ---- Part C: behaviour of the Settings row's request, run from home.html's own CHECKZOE block ----
  ok(/_czOn=d\.check_zoe===true/.test(home), 'the flag comes from the panel config answer the page already loads');
  ok(!/_czOn=true/.test(home), 'nothing else turns it on');
  function runBlock(code) {
    const calls = { fetch: [], zfetch: [], reach: [] };
    const row = { style: { display: 'none' }, querySelector: () => ({ textContent: '' }) };
    const ctx = {
      _czOn: false, _cur: 'settings', calls,
      sid: () => 's', reqSig: () => null,
      zoeReach: (v) => calls.reach.push(v),
      fetch: (u) => { calls.fetch.push(u); return Promise.reject(new Error('network down')); },
      zfetch: (u, o) => { calls.zfetch.push(u); if (!(o && o.quiet)) ctx.zoeReach(false); return Promise.reject(new Error('network down')); },
      document: { getElementById: (id) => (id === 'setCheckZoe' ? row : null) },
      window: { ZoeCheckZoe: { PATH: '/api/check-zoe', summary: () => 'fine' } },
    };
    vm.runInNewContext(code, ctx);
    return { ctx, row, calls };
  }
  {
    const off = runBlock(block);
    off.ctx.wireSetCheckZoe();
    await settle();
    eq(off.calls.fetch.length + off.calls.zfetch.length, 0, 'flag off: NO request at all');
    const on = runBlock(block);
    on.ctx._czOn = true;
    on.ctx.wireSetCheckZoe();
    await settle();
    eq(on.calls.zfetch.length, 1, 'flag on: the request is made');
    eq(on.calls.zfetch[0], '/api/check-zoe', 'to the one route');
    eq(on.calls.reach.length, 0, 'a failure does not touch the global reachability indicator');
    eq(on.row.style.display, 'none', 'and the row stays hidden');
    // control: the same block with zfetch in czRequest DOES flip the indicator, so the assertion above can fail
    const bad = runBlock(block.replace(',quiet:true', ''));
    bad.ctx._czOn = true;
    bad.ctx.wireSetCheckZoe();
    await settle();
    ok(bad.calls.reach.length > 0, 'control: without quiet, zfetch would have flipped the indicator');
    // control: with the gate removed the flag-off page DOES request
    const ungated = runBlock(block.replace('if(!_czOn||!row||!CZ)return;', 'if(!row||!CZ)return;'));
    ungated.ctx.wireSetCheckZoe();
    await settle();
    ok(ungated.calls.zfetch.length === 1, 'control: without the gate the off page would request');
  }

  console.log(checks + ' checks passed');
})().catch((e) => { console.error(e); process.exit(1); });
