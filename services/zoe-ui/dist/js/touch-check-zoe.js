/*
 * The estate's "Check Zoe" page (touch/home.html stage `zoecheck`, opened from Settings > System; server flag ZOE_CHECK_PAGE).
 *
 * Renders what GET /api/check-zoe gives this panel and nothing else: ordered sections, one row per check with a status dot, the
 * server's FIXED sentence and, for a row that needs one, a "Needs an adult" tag. The server decides every word; this file adds only
 * its own labels. Strings go in through textContent (never innerHTML). No text input anywhere; "Check again" is the one button.
 * There are no fix buttons in this version: a `fix: "button"` row would be drawn like an adult row until one exists.
 *
 *   ZoeCheckZoe.mount(host, {request, setMeta})   request(path) -> Promise<{status, json}>
 *   ZoeCheckZoe.unmount()                          drops the page and any late answer
 *   ZoeCheckZoe.summary(json)                      the one-line summary the Settings row shows
 * Pinned by dist/test_touch_check_zoe.js (CI via services/zoe-data/tests/test_touch_check_zoe_harness.py).
 */
(function (root) {
  'use strict';
  var PATH = '/api/check-zoe';
  var doc = root.document;
  var gen = 0, hostEl = null, api = null;

  function el(tag, cls, text) {
    var e = doc.createElement(tag);
    if (cls) e.className = cls;
    if (text != null) e.textContent = String(text);
    return e;
  }
  function clear(n) { while (n && n.firstChild) n.removeChild(n.firstChild); }

  function summary(j) {
    var rows = (j && Array.isArray(j.checks)) ? j.checks : null;
    if (!rows || !rows.length) return 'Couldn’t check Zoe just now.';
    var n = rows.filter(function (r) { return r && r.state !== 'ok'; }).length;
    if (!n) return 'Everything looks fine.';
    return n === 1 ? '1 thing needs attention.' : n + ' things need attention.';
  }

  function state(msg) {
    clear(hostEl);
    var w = el('div', 'czstate');
    w.appendChild(el('div', 'czstate-t', msg));
    hostEl.appendChild(w);
  }

  function render(j) {
    clear(hostEl);
    var wrap = el('div', 'czwrap');
    var top = el('div', 'czsum');
    top.appendChild(el('div', 'czsum-t', summary(j)));
    var again = el('button', 'membtn primary czagain', 'Check again');
    again.type = 'button';
    again.setAttribute('data-act', 'again');
    again.addEventListener('click', function () { load(); });
    top.appendChild(again);
    wrap.appendChild(top);
    var rows = Array.isArray(j.checks) ? j.checks : [];
    var order = Array.isArray(j.sections) ? j.sections.slice() : [];
    rows.forEach(function (r) { if (r && order.indexOf(r.section) < 0) order.push(r.section); });
    order.forEach(function (name) {
      var mine = rows.filter(function (r) { return r && r.section === name; });
      if (!mine.length) return;
      var sec = el('div', 'czsec');
      sec.appendChild(el('div', 'czsec-t', name));
      mine.forEach(function (r) {
        var ok = r.state === 'ok';
        var row = el('div', 'czrow' + (ok ? ' ok' : ' warn'));
        row.setAttribute('data-check', String(r.id || ''));
        row.appendChild(el('span', 'czdot ' + (ok ? 'ok' : 'warn')));
        row.appendChild(el('span', 'czs', r.sentence || ''));
        if (!ok && r.fix && r.fix !== 'none') row.appendChild(el('span', 'cztag', 'Needs an adult'));
        sec.appendChild(row);
      });
      wrap.appendChild(sec);
    });
    hostEl.appendChild(wrap);
  }

  function load() {
    if (!hostEl || !api) return;
    var my = ++gen;
    if (api.setMeta) api.setMeta('Checking…');
    state('Checking Zoe…');
    var p;
    try { p = Promise.resolve(api.request(PATH)); } catch (e) { p = Promise.reject(e); }
    p.then(function (res) {
      if (my !== gen || !hostEl) return;
      if (api.setMeta) api.setMeta('');
      if (res && res.status === 200 && res.json && Array.isArray(res.json.checks)) { render(res.json); return; }
      if (res && (res.status === 401 || res.status === 403)) { state('Ask an adult with Zoe admin to open this.'); return; }
      if (res && res.status === 404) { state('Check Zoe isn’t switched on.'); return; }
      state('Couldn’t check Zoe just now. Try again in a minute.');
    }, function () {
      if (my !== gen || !hostEl) return;
      if (api.setMeta) api.setMeta('');
      state('Couldn’t reach Zoe to check her. Try again in a minute.');
    });
  }

  function mount(host, opts) {
    unmount();
    hostEl = host; api = opts || {};
    load();
  }
  function unmount() {
    gen++;
    if (hostEl) clear(hostEl);
    hostEl = null; api = null;
  }

  root.ZoeCheckZoe = { mount: mount, unmount: unmount, summary: summary, PATH: PATH };
})(typeof window !== 'undefined' ? window : this);
