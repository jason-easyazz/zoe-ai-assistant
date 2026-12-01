/*
 * The estate's Routines screen (touch/home.html, stage `routines`; server: services/zoe-data/routers/routines.py, flag-dark
 * ZOE_ROUTINES; design: docs/architecture/routines-usable-design.md, slice A on the panel).
 *
 * Renders ONLY what GET /api/routines/manage hands over for the signed-in session; WHO is asking is never decided here (a guest,
 * the bare panel or an expired session gets 401/403 and this shows the sign-in prompt, no rows). Voice first, touch second, no
 * keyboard: who / which part of the day / which days are CHIPS; a step's words, a new name are SAID ("Say it" opens the panel's
 * listen path with the exact words to say, and Zoe's voice dialogue confirms before saving). Taps move a step up or down, remove
 * it, pause a routine for today or put it back on, and delete it; remove and delete ask first.
 *
 * Every server string goes in through textContent. A wall display forgets what it showed: VIEW_TTL_MS without a touch empties
 * the screen; unmount() (the estate calls it on every navigation) empties the host and drops late answers.
 */
(function (root) {
  'use strict';

  var VIEW_TTL_MS = 120000;
  var MANAGE = '/api/routines/manage';
  var MOMENT = { waking: 'Morning', breakfast: 'Breakfast', leaving: 'Leaving', lunch: 'Lunch', dinner: 'Dinner', bed: 'Bedtime' };
  var DAYS = { every_day: 'Every day', school_days: 'School days', weekends: 'Weekends', custom: 'Some days' };
  var CHOOSE_DAYS = ['every_day', 'school_days', 'weekends'];
  var KIND = { check: 'Tick', take_with: 'Take', medicine: 'Medicine' };
  var gen = 0, shown = null, timer = null, opts = null, data = null;

  function el(tag, cls, text) {
    var e = root.document.createElement(tag);
    if (cls) e.className = cls;
    if (text != null) e.textContent = String(text);
    return e;
  }
  function clear(host) { while (host && host.firstChild) host.removeChild(host.firstChild); }
  function btn(cls, text, fn) { var b = el('button', 'rtn-b ' + (cls || ''), text); b.addEventListener('click', fn); return b; }
  function today() { var d = new Date(); return d.getFullYear() + '-' + ('0' + (d.getMonth() + 1)).slice(-2) + '-' + ('0' + d.getDate()).slice(-2); }

  function ensureStyle() {
    if (root.document.getElementById('rtn-style')) return;
    var s = el('style', '', null);
    s.id = 'rtn-style';
    s.textContent =
      '.rtnf .rtn-r{margin:0 0 22px;padding:18px 20px;border-radius:22px;background:rgba(255,255,255,.06)}' +
      '.rtnf .rtn-t{font-size:30px;font-weight:600}.rtnf .rtn-m{font-size:18px;opacity:.7;margin:4px 0 12px}' +
      '.rtnf .rtn-s{display:flex;align-items:center;gap:10px;min-height:60px;font-size:24px}' +
      '.rtnf .rtn-s span{flex:1}.rtnf .rtn-k{font-size:15px;opacity:.65;flex:0 0 auto !important}' +
      '.rtnf .rtn-b{min-height:56px;min-width:56px;border-radius:16px;border:0;font-size:20px;padding:0 18px;' +
      'background:rgba(255,255,255,.12);color:inherit;cursor:pointer}' +
      '.rtnf .rtn-b.on{background:var(--accent,#5fd0a0);color:#06281b}.rtnf .rtn-b.del{background:rgba(255,90,90,.25)}' +
      '.rtnf .rtn-row{display:flex;flex-wrap:wrap;gap:10px;margin:10px 0}.rtnf .rtn-h{font-size:18px;opacity:.7;margin:16px 0 4px}' +
      '.rtnf .rtn-p{display:inline-block;margin-left:10px;font-size:16px;padding:4px 10px;border-radius:10px;background:rgba(255,200,90,.25)}';
    root.document.head.appendChild(s);
  }

  function arm() {
    if (timer) clearTimeout(timer);
    var g = gen;
    timer = setTimeout(function () { if (g === gen && shown) { clear(shown); shown.appendChild(el('div', 'rtn-m', 'Tap to see routines again.')); shown.onclick = function () { shown.onclick = null; load(); }; } }, VIEW_TTL_MS);
  }

  function whose(r) {
    if (r.household) return 'the house’s';
    var p = (data.people || []).filter(function (x) { return x.id === r['for']; })[0];
    if (p && p.me) return 'my';
    return p ? p.name + '’s' : 'their';
  }
  function forWho(r) {
    if (r.household) return 'For the house';
    var p = (data.people || []).filter(function (x) { return x.id === r['for']; })[0];
    return p && p.me ? 'For you' : 'For ' + (p ? p.name : 'someone');
  }

  // EVERY change on this screen goes through act() (create, delete, remove, move, pause / back on): ONE in flight at a time.
  // While one is in flight every button on the screen is disabled and a second tap does nothing, so a double tap never makes
  // two routines or two moves (review thread on f60f4958); the answer redraws the screen, a failure gives the buttons back.
  var busy = null;
  function buttons(node, out) {
    Array.prototype.forEach.call((node && node.children) || [], function (c) { if (c.tagName === 'BUTTON') out.push(c); buttons(c, out); });
    return out;
  }
  function lock(on) { buttons(shown, []).forEach(function (b) { b.disabled = on; }); }
  function act(method, url, body) {
    var g = gen;
    if (busy === g) return Promise.resolve(null);
    busy = g;
    lock(true);
    // An answer that comes back after the screen was left or opened again resolves to nothing: no continuation acts on a screen
    // that is gone or on a newer one (review thread: the creation's voice cue read ``data`` after unmount).
    return opts.apiJson(method, url, body).then(function (j) {
      if (busy === g) busy = null;
      if (g !== gen) return null;
      load();
      return j;
    }, function (e) {
      if (busy === g) busy = null;
      if (g !== gen) return;
      lock(false);
      if (e && e.message === 'auth') { signInPrompt(); return; }
      opts.toast && opts.toast('That didn’t work. Try saying it instead.');
    });
  }

  function signInPrompt() {
    clear(shown);
    shown.appendChild(el('div', 'rtn-m', 'Sign in to see and change routines.'));
    shown.appendChild(btn('on', 'Sign in', function () { opts.signIn && opts.signIn(); }));
  }

  function routineCard(r) {
    var card = el('div', 'rtn-r', null);
    var t = el('div', 'rtn-t', r.name);
    var paused = (r.paused || []).indexOf(today()) >= 0;
    if (paused) t.appendChild(el('span', 'rtn-p', 'Paused today'));
    card.appendChild(t);
    card.appendChild(el('div', 'rtn-m', forWho(r) + ' · ' + (MOMENT[r.anchor] || r.anchor) + ' · ' + (DAYS[r.days] || '')));
    var base = '/api/routines/' + encodeURIComponent(r.id);
    (r.steps || []).forEach(function (s, i) {
      var row = el('div', 'rtn-s', null);
      row.appendChild(el('span', '', s.text));
      row.appendChild(el('span', 'rtn-k', KIND[s.kind] || ''));
      var sb = base + '/steps/' + encodeURIComponent(s.id);
      if (i > 0) row.appendChild(btn('', '↑', function () { act('POST', sb + '/move', { to: 'up' }); }));
      if (i < r.steps.length - 1) row.appendChild(btn('', '↓', function () { act('POST', sb + '/move', { to: 'down' }); }));
      row.appendChild(btn('del', '✕', function () {
        opts.confirm({ title: 'Take this step off?', body: s.text, no: 'Keep it', yes: 'Take it off' }, function () { act('DELETE', sb); });
      }));
      card.appendChild(row);
    });
    if (!(r.steps || []).length) card.appendChild(el('div', 'rtn-m', 'No steps yet.'));
    var w = whose(r), n = r.name.toLowerCase();
    var tools = el('div', 'rtn-row', null);
    tools.appendChild(btn('', 'Add a step', function () { opts.say('Say “add … to ' + w + ' ' + n + ' routine every day”'); }));
    tools.appendChild(btn('', 'Rename', function () { opts.say('Say “rename ' + w + ' ' + n + ' routine to …”'); }));
    tools.appendChild(btn('', 'Days', function () { editDays(r); }));
    tools.appendChild(paused ? btn('on', 'Back on', function () { act('DELETE', base + '/pause'); })
      : btn('', 'Pause today', function () { act('POST', base + '/pause', {}); }));
    tools.appendChild(btn('del', 'Delete', function () {
      opts.confirm({ title: 'Delete this routine?', body: r.name, no: 'Keep it', yes: 'Delete it' }, function () { act('DELETE', base); });
    }));
    card.appendChild(tools);
    return card;
  }

  // Which days an existing routine runs: the same three chips as creation, the current one lit; a pick is the change (PATCH).
  // Days already set up stay as they are; the next new day follows the choice.
  function editDays(r) {
    clear(shown);
    var sheet = el('div', 'rtn-r', null);
    sheet.appendChild(el('div', 'rtn-t', r.name));
    var row = chips('Which days?', CHOOSE_DAYS.map(function (k) { return [k, DAYS[k]]; }), function (v) {
      if (v !== r.days) act('PATCH', '/api/routines/' + encodeURIComponent(r.id), { days: v }); else load();
    });
    CHOOSE_DAYS.forEach(function (k, i) { if (k === r.days) row.children[1].children[i].className = 'rtn-b on'; });
    sheet.appendChild(row);
    var tools = el('div', 'rtn-row', null);
    tools.appendChild(btn('', 'Cancel', function () { load(); }));
    sheet.appendChild(tools);
    shown.appendChild(sheet);
    arm();
  }

  function chips(label, items, pick) {
    var wrap = el('div', '', null);
    wrap.appendChild(el('div', 'rtn-h', label));
    var row = el('div', 'rtn-row', null);
    items.forEach(function (it) {
      var b = btn('', it[1], function () {
        Array.prototype.forEach.call(row.children, function (c) { c.className = 'rtn-b'; });
        b.className = 'rtn-b on';
        pick(it[0]);
      });
      row.appendChild(b);
    });
    wrap.appendChild(row);
    return wrap;
  }

  function newRoutine() {
    var choice = { who: null, anchor: null, days: null };
    clear(shown);
    var sheet = el('div', 'rtn-r', null);
    sheet.appendChild(el('div', 'rtn-t', 'New routine'));
    var who = (data.people || []).map(function (p) { return [p.me ? 'me' : p.id, p.me ? 'Me' : p.name]; }).concat([['house', 'The house']]);
    var go = btn('on', 'Create', function () {
      if (!choice.who || !choice.anchor || !choice.days) return;
      act('POST', '/api/routines', { 'for': choice.who, name: MOMENT[choice.anchor], anchor: choice.anchor, days: choice.days, steps: [] })
        .then(function (j) { if (j && j.id) opts.say('Now say “add … to ' + whose(j) + ' ' + String(j.name).toLowerCase() + ' routine every day”'); });
    });
    go.disabled = true;
    function ready() { go.disabled = !(choice.who && choice.anchor && choice.days); }
    sheet.appendChild(chips('Who is it for?', who, function (v) { choice.who = v; ready(); }));
    sheet.appendChild(chips('Which part of the day?', Object.keys(MOMENT).map(function (k) { return [k, MOMENT[k]]; }),
      function (v) { choice.anchor = v; ready(); }));
    sheet.appendChild(chips('Which days?', CHOOSE_DAYS.map(function (k) { return [k, DAYS[k]]; }),
      function (v) { choice.days = v; ready(); }));
    var row = el('div', 'rtn-row', null);
    row.appendChild(btn('', 'Cancel', function () { load(); }));
    row.appendChild(go);
    sheet.appendChild(row);
    sheet.appendChild(el('div', 'rtn-m', 'Or just say “set up a new routine” and I’ll ask you.'));
    shown.appendChild(sheet);
    arm();
  }

  function render() {
    clear(shown);
    var top = el('div', 'rtn-row', null);
    if ((data.people || []).length) top.appendChild(btn('on', 'New routine', newRoutine));
    shown.appendChild(top);
    if (!(data.routines || []).length) shown.appendChild(el('div', 'rtn-m', 'No routines yet.'));
    (data.routines || []).forEach(function (r) { shown.appendChild(routineCard(r)); });
    arm();
  }

  function load() {
    var g = gen;
    return opts.apiGet(MANAGE).then(function (j) {
      if (g !== gen || !shown) return;
      data = j || {};
      render();
    }, function (e) {
      if (g !== gen || !shown) return;
      if (e && e.message === 'auth') { signInPrompt(); return; }
      clear(shown);
      shown.appendChild(el('div', 'rtn-m', /404/.test(String(e && e.message)) ? 'Routines aren’t switched on yet.' : 'I can’t load routines right now.'));
    });
  }

  function mount(host, o) {
    unmount();
    ensureStyle();
    gen += 1;
    shown = host;
    opts = o || {};
    if (!/(^| )rtnf( |$)/.test(host.className || '')) host.className = ((host.className || '') + ' rtnf').trim();
    if (!host._rtnArm) { host._rtnArm = true; host.addEventListener('click', function () { if (shown === host) arm(); }); }
    return load();
  }

  function unmount() {
    gen += 1;
    if (timer) { clearTimeout(timer); timer = null; }
    if (shown) { clear(shown); shown.onclick = null; }
    shown = null;
    data = null;
  }

  root.ZoeRoutinesSpace = { mount: mount, unmount: unmount, VIEW_TTL_MS: VIEW_TTL_MS };
})(window);
