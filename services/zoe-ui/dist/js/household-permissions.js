/*
 * Permissions: who is whose carer, parent or guardian, and what each may do (server: services/zoe-data/routers/routines.py,
 * /api/routines/carers; an admin's own session only, flag-dark behind ZOE_ROUTINES).
 *
 * Owner decisions 2026-12-01: "a permissions section with the ability to set a carer, parent or guardian"; what each may do is
 * "based off permissions in settings", on the desktop and on the panel. A grant is (person, role, cared-for, permissions): each
 * role starts from its own template (a parent or guardian: everything; a carer: everything but ticking medicine) and the admin
 * adjusts each pair. ONE component, mounted with the page's own fetch helper: today the panel's Settings (touch/home.html); the
 * desktop entry is to come (a switch-on prerequisite, docs/knowledge/open-problems.md) and will mount the same component. It
 * links nowhere. Today it covers routines; the permissions work (#2739) can
 * add other areas to the same section.
 *
 * No typing anywhere: both people are PICKED from the household's members and the named guests Zoe knows by voice; the role is
 * picked; the four permissions are switches. Every server string is textContent, never markup. An answer that lands
 * after unmount (or a newer mount) is dropped.
 */
(function (root) {
  'use strict';

  var PERMS = [
    ['see_routines', 'Sees their routines'],
    ['see_medicine', 'Sees their medication'],
    ['tick_ordinary', 'Ticks their steps'],
    ['tick_medicine', 'Ticks their medicine']
  ];
  var ROLES = [['carer', 'Carer'], ['parent', 'Parent'], ['guardian', 'Guardian']];
  var URL = '/api/routines/carers';
  var gen = 0, shown = null, opts = {}, data = null;

  function el(tag, cls, text) {
    var e = document.createElement(tag);
    if (cls) e.className = cls;
    if (text != null) e.textContent = String(text);
    return e;
  }
  function clear(h) { while (h && h.firstChild) h.removeChild(h.firstChild); }
  function btn(cls, text, fn) { var b = el('button', 'zcr-b ' + (cls || ''), text); b.type = 'button'; b.addEventListener('click', fn); return b; }

  function ensureStyle() {
    if (document.getElementById('zcr-style')) return;
    var s = el('style', null, null);
    s.id = 'zcr-style';
    s.textContent = '.zcr{display:flex;flex-direction:column;gap:12px}.zcr-g{border:1px solid rgba(127,127,127,.3);border-radius:12px;'
      + 'padding:12px;display:flex;flex-direction:column;gap:8px}.zcr-t{font-weight:600}.zcr-m{opacity:.75}.zcr-row{display:flex;'
      + 'flex-wrap:wrap;gap:8px;align-items:center}.zcr-b{min-height:44px;padding:8px 14px;border-radius:10px;border:1px solid '
      + 'rgba(127,127,127,.45);background:transparent;color:inherit;font:inherit;cursor:pointer}.zcr-b.on{background:#2fa07a;'
      + 'border-color:#2fa07a;color:#fff}.zcr-b.del{border-color:#c0504d;color:#c0504d}.zcr-b:disabled{opacity:.45;cursor:default}'
      + '.zcr-h{font-weight:600;margin-top:4px}';
    document.head.appendChild(s);
  }

  function nameOf(ref) {
    var d = data || {};
    var m = (d.members || []).filter(function (x) { return x.id === ref; })[0];
    if (m) return m.name;
    if (String(ref).indexOf('person:') === 0) {
      var g = (d.guests || []).filter(function (x) { return 'person:' + x.id === ref; })[0];
      if (g) return g.name + ' (guest)';
    }
    return 'Someone no longer here';
  }

  function say(text) {
    if (!shown) return;
    clear(shown);
    shown.appendChild(el('div', 'zcr-m', text));
  }

  function failed(e) {
    var st = e && e.status, msg = String(e && e.message || '');
    if (st === 404 || /404/.test(msg)) return 'Routines aren’t switched on yet.';
    if (st === 403 || /403|admin/i.test(msg)) return 'Only an admin can set permissions.';
    return 'I can’t load permissions right now.';
  }

  // A change: ONE in flight at a time, with every button disabled until its answer (a double tap is one change: the class from
  // the review of f60f4958); its answer is dropped when the screen was left or opened again before it came (null), and a
  // failure says so and gives the buttons back.
  var busy = null;
  function buttons(node, out) {
    Array.prototype.forEach.call((node && node.children) || [], function (c) { if (c.tagName === 'BUTTON') out.push(c); buttons(c, out); });
    return out;
  }
  function lock(on) { buttons(shown, []).forEach(function (b) { b.disabled = on; }); }
  function call(method, url, body) {
    var g = gen;
    if (busy === g) return Promise.resolve(null);
    busy = g;
    lock(true);
    return opts.fetchJson(method, url, body).then(function (j) {
      if (busy === g) busy = null;
      return g === gen ? j : null;
    }, function (e) {
      if (busy === g) busy = null;
      if (g === gen) {
        lock(false);
        if (opts.toast) opts.toast('That didn’t save. Try again.');
      }
      throw e;
    });
  }

  function load() {
    var g = gen;
    return opts.fetchJson('GET', URL).then(function (j) {
      if (g !== gen || !shown) return;
      data = j || {};
      render();
    }, function (e) {
      if (g !== gen || !shown) return;
      say(failed(e));
    });
  }

  function roleName(r) { var x = ROLES.filter(function (p) { return p[0] === r; })[0]; return x ? x[1].toLowerCase() : 'carer'; }
  function pairText(gr) { return nameOf(gr.carer_ref) + ' is ' + nameOf(gr.cared_for) + '’s ' + roleName(gr.role); }

  function grantCard(gr) {
    var card = el('div', 'zcr-g', null);
    card.appendChild(el('div', 'zcr-t', pairText(gr)));
    card.appendChild(el('div', 'zcr-h', 'Routines'));
    var row = el('div', 'zcr-row', null);
    var perms = gr.permissions || {};
    PERMS.forEach(function (p) {
      var on = !!perms[p[0]];
      var b = btn(on ? 'on' : '', p[1], function () {
        b.disabled = true;
        var patch = {};
        patch[p[0]] = !on;
        call('PATCH', URL + '/' + encodeURIComponent(gr.id), { permissions: patch }).then(function (j) {
          if (!j) return;
          gr.permissions = j.permissions || gr.permissions;
          render();
        }, function () { b.disabled = false; });
      });
      b.setAttribute('role', 'switch');
      b.setAttribute('aria-checked', on ? 'true' : 'false');
      b.setAttribute('data-perm', p[0]);
      row.appendChild(b);
    });
    card.appendChild(row);
    var tools = el('div', 'zcr-row', null);
    tools.appendChild(btn('del', 'Remove', function () {
      var go = function () { call('DELETE', URL + '/' + encodeURIComponent(gr.id)).then(function (j) { if (j) load(); }, function () {}); };
      if (opts.confirm) opts.confirm({ title: 'Remove this permission?', body: pairText(gr), no: 'Keep', yes: 'Remove' }, go);
      else go();
    }));
    card.appendChild(tools);
    return card;
  }

  function chips(label, items, pick) {
    var wrap = el('div', null, null);
    wrap.appendChild(el('div', 'zcr-h', label));
    var row = el('div', 'zcr-row', null);
    items.forEach(function (it) {
      var b = btn('', it.name, function () {
        Array.prototype.forEach.call(row.children, function (c) { c.className = 'zcr-b '; });
        b.className = 'zcr-b on';
        pick(it);
      });
      row.appendChild(b);
    });
    if (!items.length) row.appendChild(el('div', 'zcr-m', 'Nobody to choose yet.'));
    wrap.appendChild(row);
    return wrap;
  }

  function addSheet() {
    if (!shown) return;
    clear(shown);
    var box = el('div', 'zcr', null);
    var choice = { carer: null, role: null, person: null };
    box.appendChild(el('div', 'zcr-t', 'Set a carer, parent or guardian'));
    var members = (data && data.members) || [], guests = (data && data.guests) || [];
    var whomHost = el('div', null, null);
    var add = btn('on', 'Add', function () {
      if (!choice.person || !choice.carer || !choice.role) return;
      var body = { cared_for: choice.person.id, role: choice.role.id };
      if (choice.carer.guest) body.carer_guest = choice.carer.id; else body.carer = choice.carer.id;
      add.disabled = true;
      call('POST', URL, body).then(function (j) { if (j) load(); }, function () { add.disabled = false; });
    });
    add.disabled = true;
    function ready() { add.disabled = !(choice.person && choice.carer && choice.role); }
    var who = members.concat(guests.map(function (g) { return { id: g.id, name: g.name + ' (guest)', guest: true }; }));
    box.appendChild(chips('Who?', who, function (c) {
      choice.carer = c; choice.person = null; ready();
      clear(whomHost);
      whomHost.appendChild(chips('For whom?', members.filter(function (m) { return c.guest || m.id !== c.id; }),
        function (p) { choice.person = p; ready(); }));
    }));
    box.appendChild(chips('Is their…', ROLES.map(function (r) { return { id: r[0], name: r[1] }; }),
      function (r) { choice.role = r; ready(); }));
    box.appendChild(whomHost);
    box.appendChild(el('div', 'zcr-m', 'A parent or guardian starts with everything; a carer sees the routines and medication and ticks steps but not medicine. You can change any of it after.'));
    var row = el('div', 'zcr-row', null);
    row.appendChild(btn('', 'Cancel', function () { render(); }));
    row.appendChild(add);
    box.appendChild(row);
    shown.appendChild(box);
  }

  function render() {
    if (!shown) return;
    clear(shown);
    var box = el('div', 'zcr', null);
    box.appendChild(el('div', 'zcr-m', 'Who is someone’s carer, parent or guardian, and what they may do for them.'));
    var grants = (data && data.grants) || [];
    grants.forEach(function (gr) { box.appendChild(grantCard(gr)); });
    if (!grants.length) box.appendChild(el('div', 'zcr-m', 'None set yet.'));
    var row = el('div', 'zcr-row', null);
    row.appendChild(btn('', 'Add', addSheet));
    box.appendChild(row);
    shown.appendChild(box);
  }

  function mount(host, o) {
    unmount();
    ensureStyle();
    gen += 1;
    shown = host;
    opts = o || {};
    say('Loading…');
    load();
    return { unmount: unmount };
  }

  function unmount() {
    gen += 1;
    if (shown) clear(shown);
    shown = null;
    data = null;
  }

  root.ZoePermissions = { mount: mount, unmount: unmount, PERMS: PERMS, ROLES: ROLES };
})(window);
