/*
 * touch-composed-card — draws ONE composed card in the estate's Ask area (global ZoePanelCard).
 *
 * Server side: services/zoe-data/panel_compose.py (flag ZOE_PANEL_COMPOSE, default off) sends a `panel_card`
 * frame for a spoken answer that has no built screen; js/touch-ui-executor.js relays it as `zoe:panel-card`
 * only when the frame names THIS panel; touch/home.html (ZoeEstateVoice.card) decides whether it may be shown.
 *
 * Contract (record: docs/knowledge/panel-composed-cards.md):
 *  - The tree is checked HERE as well as on the server: catalogue components and props only, the panel's size
 *    bounds, same-origin images, buttons that carry a phrase to say and nothing else. One bad node rejects the
 *    WHOLE card (check() -> {ok:false}); the caller then leaves the text answer exactly as it was and says nothing.
 *  - No HTML from the server ever reaches the page: every string is set with textContent, every class comes from
 *    a fixed list, the only attributes written are built here. Glyphs are static path data in this file.
 *  - Read-only. A button only hands its phrase to opts.say (the estate's own "send this as if it was asked").
 *  - Ink, surfaces and borders come from the estate's tokens (--ink, --ink-soft, --ink-faint, --accent) and
 *    currentColor, so the card follows whichever token set the page has. A tone is only a hue mixed INTO --accent;
 *    no hex or rgb value appears here.
 *  - Bounded for 1280x720: fixed max height, no inner scrolling, buttons at least 56px tall.
 *
 * The catalogue below mirrors services/zoe-data/ui_catalog.py CATALOG and the bounds mirror panel_compose.py;
 * services/zoe-data/tests/test_panel_compose_page.py pins both.
 */
(function (root) {
  'use strict';

  var GAP = ['sm', 'md', 'lg'];
  var TONES = ['neutral', 'cool', 'warm', 'mint', 'violet', 'sunny'];
  var BADGE_TONES = ['neutral', 'accent', 'warn', 'success'];
  // One path per glyph, 24x24, stroke only.
  var GLYPHS = {
    calendar: 'M5 5h14a2 2 0 0 1 2 2v12a2 2 0 0 1-2 2H5a2 2 0 0 1-2-2V7a2 2 0 0 1 2-2zM3 9h18M8 3v4M16 3v4',
    list: 'M8 6h12M8 12h12M8 18h12M4 6h.01M4 12h.01M4 18h.01',
    weather: 'M12 6a4 4 0 1 0 0 8a4 4 0 0 0 0-8zM12 2v2M12 16v2M4 10h2M18 10h2M6 4l1.5 1.5M16.5 14.5L18 16M18 4l-1.5 1.5M7.5 14.5L6 16',
    person: 'M12 4a4 4 0 1 0 0 8a4 4 0 0 0 0-8zM4 21c1.5-4 5-6 8-6s6.5 2 8 6',
    clock: 'M12 3a9 9 0 1 0 0 18a9 9 0 0 0 0-18zM12 7v5l3 3',
    home: 'M3 11l9-8 9 8M5 10v10h14V10',
    music: 'M9 18V5l11-2v13M6 15a3 3 0 1 0 0 6a3 3 0 0 0 0-6zM17 13a3 3 0 1 0 0 6a3 3 0 0 0 0-6z',
    camera: 'M4 7h11a2 2 0 0 1 2 2v8a2 2 0 0 1-2 2H4a2 2 0 0 1-2-2V9a2 2 0 0 1 2-2zM17 11l5-3v8l-5-3',
    timer: 'M12 5a8 8 0 1 0 0 16a8 8 0 0 0 0-16zM12 9v4l2.5 2.5M9 2h6',
    note: 'M6 3h12a2 2 0 0 1 2 2v14a2 2 0 0 1-2 2H6a2 2 0 0 1-2-2V5a2 2 0 0 1 2-2zM8 8h8M8 12h8M8 16h5',
    droplet: 'M12 3s6 6.5 6 11a6 6 0 0 1-12 0c0-4.5 6-11 6-11z',
    heart: 'M12 20s-7-4.5-9-9a4.5 4.5 0 0 1 9-2 4.5 4.5 0 0 1 9 2c-2 4.5-9 9-9 9z',
    check: 'M12 3a9 9 0 1 0 0 18a9 9 0 0 0 0-18zM8 12l3 3 5-6',
    star: 'M12 3l2.6 5.6 6 .8-4.4 4.2 1.1 6L12 17.8 6.7 19.6l1.1-6L3.4 9.4l6-.8z',
    dollar: 'M12 3a9 9 0 1 0 0 18a9 9 0 0 0 0-18zM15 9a3 3 0 0 0-3-2c-1.7 0-3 1-3 2.3 0 3 6 1.7 6 4.7 0 1.4-1.3 2.3-3 2.3a3 3 0 0 1-3-2M12 5.5v13',
    chart: 'M4 20V4M4 20h16M8 16v-4M13 16V8M18 16v-7',
    flame: 'M12 3c1 3 4 4.5 4 8a4 4 0 0 1-8 0c0-1.5.5-2.5 1.2-3.3C9.6 8.5 11 7 12 3z',
    leaf: 'M5 19c0-8 6-13 14-13 0 8-5 14-13 14-.5 0-1 0-1-1zM5 19c3-4 6-6 9-7'
  };
  var GLYPH_NAMES = Object.keys(GLYPHS);
  var S = { t: 'string' }, B = { t: 'boolean' };

  // component -> { c: container, p: {prop: spec}, r: [required] }
  var CATALOG = {
    Stack: { c: true, p: { gap: GAP, tone: TONES } },
    Row: { c: true, p: { gap: GAP, align: ['start', 'center', 'end', 'between'], tone: TONES } },
    Grid: { c: true, p: { columns: { t: 'integer', min: 1, max: 4 }, tone: TONES } },
    Text: { p: { text: S, role: ['title', 'body', 'caption', 'kicker'] }, r: ['text'] },
    Hero: { p: { value: S, unit: S, caption: S, glyph: GLYPH_NAMES, tone: TONES }, r: ['value'] },
    Stat: { p: { value: S, label: S }, r: ['value'] },
    Badge: { p: { text: S, tone: BADGE_TONES }, r: ['text'] },
    ListRow: { p: { title: S, detail: S, checked: B, variant: ['plain', 'check'], icon: GLYPH_NAMES }, r: ['title'] },
    Steps: { c: true, p: {} },
    Step: { p: { title: S, detail: S }, r: ['title'] },
    Compare: { c: true, p: {} },
    Option: { p: { label: S, value: S, caption: S, glyph: GLYPH_NAMES, tone: TONES, status: S }, r: ['label'] },
    Progress: { p: { value: { t: 'number', min: 0, max: 100 }, label: S }, r: ['value'] },
    Glyph: { p: { name: GLYPH_NAMES, size: ['sm', 'md', 'lg', 'xl'], tone: TONES }, r: ['name'] },
    Image: { p: { src: { t: 'src' }, alt: S }, r: ['src'] },
    Divider: { p: {} },
    Spacer: { p: { size: GAP } },
    ActionButton: { p: { action: { t: 'action' } }, r: ['action'] },
    MediaTile: { p: { src: { t: 'src' }, title: S, subtitle: S }, r: ['src'] }
  };
  var ROOTS = ['Stack', 'Row', 'Grid'];
  var BOUNDS = { nodes: 28, depth: 4, rows: 8, options: 3, stats: 4, actions: 2, field: 160, body: 320, total: 900, query: 80, label: 40 };

  function own(o, k) { return Object.prototype.hasOwnProperty.call(o, k); }

  // Same-origin path only. A browser strips tab/newline from a URL before it resolves it ('/\t/host/x' becomes '//host/x'),
  // so a control character is refused outright, and where the page can resolve it the result must be this origin.
  function srcOk(v) {
    if (typeof v !== 'string' || v.length > 300 || v.charAt(0) !== '/' || v.charAt(1) === '/') return false;
    if (/[\u0000-\u001f\u007f\\]/.test(v)) return false;
    try {
      if (typeof URL === 'function' && typeof location !== 'undefined' && location && location.href) {
        return new URL(v, location.href).origin === new URL(location.href).origin;
      }
    } catch (e) { return false; }
    return true;
  }

  function propOk(spec, v, name) {
    if (Array.isArray(spec)) return typeof v === 'string' && spec.indexOf(v) >= 0;
    if (spec.t === 'string') return typeof v === 'string' && v.length <= (name === 'Text' ? BOUNDS.body : BOUNDS.field);
    if (spec.t === 'boolean') return typeof v === 'boolean';
    if (spec.t === 'integer' || spec.t === 'number') {
      if (typeof v !== 'number' || !isFinite(v)) return false;
      if (spec.t === 'integer' && Math.floor(v) !== v) return false;
      return v >= spec.min && v <= spec.max;
    }
    if (spec.t === 'src') return srcOk(v);
    if (spec.t === 'action') {
      if (!v || typeof v !== 'object' || Array.isArray(v)) return false;
      for (var k in v) if (own(v, k) && k !== 'label' && k !== 'kind' && k !== 'query') return false;   // no intent, no route
      if (typeof v.label !== 'string' || !v.label.trim() || v.label.length > BOUNDS.label) return false;
      if (typeof v.query !== 'string' || !v.query.trim() || v.query.length > BOUNDS.query) return false;
      return v.kind === undefined || ['primary', 'normal', 'warn'].indexOf(v.kind) >= 0;
    }
    return false;
  }

  // The whole tree or nothing: { ok: true } or { ok: false, reason }.
  function check(tree) {
    var n = { nodes: 0, rows: 0, options: 0, stats: 0, actions: 0, chars: 0 };
    function walk(node, depth) {
      if (!node || typeof node !== 'object' || Array.isArray(node)) return 'node is not an object';
      if (depth > BOUNDS.depth) return 'too deep';
      if (++n.nodes > BOUNDS.nodes) return 'too many nodes';
      var name = node.component;
      if (typeof name !== 'string' || !own(CATALOG, name)) return 'unknown component';
      var spec = CATALOG[name];
      if (name === 'ListRow' || name === 'Step') n.rows++;
      else if (name === 'Option') n.options++;
      else if (name === 'Stat' || name === 'Hero') n.stats++;
      else if (name === 'ActionButton') n.actions++;
      for (var key in node) {
        if (!own(node, key) || key === 'component' || key === 'children') continue;
        if (!own(spec.p, key)) return 'unknown prop';
        if (!propOk(spec.p[key], node[key], name)) return 'bad prop';
        if (typeof node[key] === 'string') n.chars += node[key].length;
      }
      var req = spec.r || [];
      for (var i = 0; i < req.length; i++) if (!own(node, req[i])) return 'missing prop';
      if (own(node, 'children')) {
        if (!spec.c || !Array.isArray(node.children) || !node.children.length) return 'bad children';
        for (var j = 0; j < node.children.length; j++) {
          var bad = walk(node.children[j], depth + 1);
          if (bad) return bad;
        }
      } else if (spec.c) return 'container without children';
      return '';
    }
    if (!tree || typeof tree !== 'object' || ROOTS.indexOf(tree.component) < 0) return { ok: false, reason: 'bad root' };
    var why = walk(tree, 1);
    if (!why && (n.rows > BOUNDS.rows || n.options > BOUNDS.options || n.stats > BOUNDS.stats ||
        n.actions > BOUNDS.actions || n.chars > BOUNDS.total)) why = 'too big for the panel';
    return why ? { ok: false, reason: why } : { ok: true, rows: n.rows };
  }

  var SVG_NS = 'http://www.w3.org/2000/svg';

  function el(doc, tag, cls, text) {
    var e = doc.createElement(tag);
    if (cls) e.className = cls;
    if (text !== undefined && text !== null) e.textContent = String(text);
    return e;
  }
  function tone(t) { return t && TONES.indexOf(t) > 0 ? ' pcd-t-' + t : ''; }
  function pick(v, allowed, fallback) { return allowed.indexOf(v) >= 0 ? v : fallback; }
  function glyph(doc, name, px) {
    var svg = doc.createElementNS(SVG_NS, 'svg');
    svg.setAttribute('class', 'pcd-glyph');
    svg.setAttribute('viewBox', '0 0 24 24');
    svg.setAttribute('width', String(px));
    svg.setAttribute('height', String(px));
    svg.setAttribute('aria-hidden', 'true');
    var p = doc.createElementNS(SVG_NS, 'path');
    p.setAttribute('d', GLYPHS[name] || GLYPHS.note);
    svg.appendChild(p);
    return svg;
  }
  function img(doc, cls, src, alt) {
    var i = doc.createElement('img');
    i.className = cls;
    i.setAttribute('src', src);
    i.setAttribute('alt', alt || '');
    return i;
  }
  function add(parent, child) { if (child) parent.appendChild(child); return parent; }

  var BUILD = {
    Stack: function (d, n, o) { return kids(d, n, o, el(d, 'div', 'pcd-stack pcd-gap-' + pick(n.gap, GAP, 'md') + tone(n.tone))); },
    Row: function (d, n, o) {
      return kids(d, n, o, el(d, 'div', 'pcd-row pcd-gap-' + pick(n.gap, GAP, 'md') + ' pcd-al-' +
        pick(n.align, ['start', 'center', 'end', 'between'], 'center') + tone(n.tone)));
    },
    Grid: function (d, n, o) { return kids(d, n, o, el(d, 'div', 'pcd-grid pcd-cols-' + (n.columns || 2) + tone(n.tone))); },
    Text: function (d, n) { return el(d, 'p', 'pcd-text pcd-text-' + pick(n.role, ['title', 'body', 'caption', 'kicker'], 'body'), n.text); },
    Hero: function (d, n) {
      var h = el(d, 'div', 'pcd-hero' + tone(n.tone));
      if (n.glyph) add(h, glyph(d, n.glyph, 52));
      var fig = add(h, el(d, 'div', 'pcd-hero-fig')).lastChild;
      add(fig, el(d, 'span', 'pcd-hero-val', n.value));
      if (n.unit) add(fig, el(d, 'span', 'pcd-hero-unit', n.unit));
      if (n.caption) add(h, el(d, 'span', 'pcd-hero-cap', n.caption));
      return h;
    },
    Stat: function (d, n) {
      var s = add(el(d, 'div', 'pcd-stat'), el(d, 'strong', '', n.value));
      if (n.label) add(s, el(d, 'span', '', n.label));
      return s;
    },
    Badge: function (d, n) { return el(d, 'span', 'pcd-badge pcd-b-' + pick(n.tone, BADGE_TONES, 'neutral'), n.text); },
    ListRow: function (d, n) {
      var r = el(d, 'div', 'pcd-rowitem' + (n.checked ? ' pcd-checked' : ''));
      if (n.variant === 'check') add(r, el(d, 'span', 'pcd-check', n.checked ? '✓' : ''));
      else if (n.icon) add(r, glyph(d, n.icon, 24));
      var m = add(r, el(d, 'span', 'pcd-rowmain')).lastChild;
      add(m, el(d, 'strong', '', n.title));
      if (n.detail) add(r, el(d, 'em', 'pcd-rowdetail', n.detail));
      return r;
    },
    Steps: function (d, n, o) { return kids(d, n, o, el(d, 'ol', 'pcd-steps')); },
    Step: function (d, n) {
      var li = add(el(d, 'li', 'pcd-step'), el(d, 'strong', '', n.title));
      if (n.detail) add(li, el(d, 'em', '', n.detail));
      return li;
    },
    Compare: function (d, n, o) { return kids(d, n, o, el(d, 'div', 'pcd-compare')); },
    Option: function (d, n) {
      var c = el(d, 'div', 'pcd-option' + tone(n.tone));
      if (n.glyph) add(c, glyph(d, n.glyph, 28));
      add(c, el(d, 'span', 'pcd-opt-label', n.label));
      if (n.value) add(c, el(d, 'span', 'pcd-opt-val', n.value));
      if (n.caption) add(c, el(d, 'span', 'pcd-opt-cap', n.caption));
      if (n.status) add(c, el(d, 'span', 'pcd-badge pcd-b-accent', n.status));
      return c;
    },
    Progress: function (d, n) {
      var w = el(d, 'div', 'pcd-progress');
      if (n.label) add(w, el(d, 'span', 'pcd-progress-label', n.label));
      var bar = add(add(w, el(d, 'span', 'pcd-progress-track')).lastChild, el(d, 'i', '')).lastChild;
      bar.style.width = Math.max(0, Math.min(100, n.value)) + '%';
      return w;
    },
    Glyph: function (d, n) {
      return add(el(d, 'span', 'pcd-glyphbox' + tone(n.tone)), glyph(d, n.name, { sm: 18, md: 24, lg: 40, xl: 64 }[n.size] || 24));
    },
    Image: function (d, n) { return img(d, 'pcd-image', n.src, n.alt); },
    Divider: function (d) { return el(d, 'hr', 'pcd-divider'); },
    Spacer: function (d, n) { return el(d, 'span', 'pcd-spacer pcd-gap-' + pick(n.size, GAP, 'md')); },
    ActionButton: function (d, n, o) {
      var b = el(d, 'button', 'pcd-action' + (n.action.kind === 'primary' ? ' pcd-primary' : ''), n.action.label);
      b.setAttribute('type', 'button');
      var q = n.action.query;
      b.addEventListener('click', function (e) {
        if (e && e.stopPropagation) e.stopPropagation();
        if (o && typeof o.say === 'function') o.say(q);     // a phrase to say; the card itself changes nothing
      });
      return b;
    },
    MediaTile: function (d, n) {
      var f = add(el(d, 'figure', 'pcd-media'), img(d, '', n.src, n.title));
      if (n.title) {
        var c = add(f, el(d, 'figcaption', '')).lastChild;
        add(c, el(d, 'strong', '', n.title));
        if (n.subtitle) add(c, el(d, 'span', '', n.subtitle));
      }
      return f;
    }
  };

  function kids(doc, node, opts, parent) {
    for (var i = 0; i < node.children.length; i++) add(parent, BUILD[node.children[i].component](doc, node.children[i], opts));
    return parent;
  }

  // The card element for a tree that passes check(), or null (the caller leaves the text answer alone).
  function build(tree, doc, opts) {
    var verdict = check(tree);
    if (!verdict.ok) return null;
    try {
      var box = el(doc, 'div', 'pcd' + tone(tree.tone) + (verdict.rows > 6 ? ' pcd-compact' : ''));
      box.setAttribute('data-panel-card', '1');
      return add(box, BUILD[tree.component](doc, tree, opts || {}));
    } catch (e) {
      return null;
    }
  }

  // Tokens only: --ink / --ink-soft / --ink-faint / --accent are the estate's; --pcd-a is the card's accent.
  var CSS = [
    '.pcd{--pcd-a:var(--accent);width:100%;max-width:920px;max-height:430px;overflow:hidden;box-sizing:border-box;text-align:left;',
    'padding:22px 28px;border-radius:26px;color:var(--ink);font-size:22px;line-height:1.3;',
    'background:color-mix(in srgb,var(--pcd-a) 9%,transparent);border:1px solid color-mix(in srgb,var(--pcd-a) 26%,transparent)}',
    '.pcd-t-cool{--pcd-a:color-mix(in srgb,var(--accent) 55%,var(--cat-work,var(--accent)))}.pcd-t-warm{--pcd-a:color-mix(in srgb,var(--accent) 30%,var(--amber,var(--accent)))}',
    '.pcd-t-mint{--pcd-a:color-mix(in srgb,var(--accent) 30%,var(--cat-personal,var(--accent)))}.pcd-t-sunny{--pcd-a:color-mix(in srgb,var(--accent) 25%,var(--cat-family,var(--accent)))}',
    '.pcd-t-violet{--pcd-a:color-mix(in srgb,var(--accent) 60%,var(--cat-health,var(--accent)))}',
    '.pcd-stack{display:flex;flex-direction:column;min-width:0}.pcd-row{display:flex;flex-wrap:wrap;min-width:0}',
    '.pcd-grid{display:grid;gap:16px;min-width:0}.pcd-cols-1{grid-template-columns:minmax(0,1fr)}.pcd-cols-2{grid-template-columns:repeat(2,minmax(0,1fr))}',
    '.pcd-cols-3{grid-template-columns:repeat(3,minmax(0,1fr))}.pcd-cols-4{grid-template-columns:repeat(4,minmax(0,1fr))}',
    '.pcd-gap-sm{gap:6px}.pcd-gap-md{gap:10px}.pcd-gap-lg{gap:18px}',
    '.pcd-al-start{align-items:flex-start}.pcd-al-center{align-items:center}.pcd-al-end{align-items:flex-end}.pcd-al-between{align-items:center;justify-content:space-between}',
    '.pcd-text{margin:0;overflow-wrap:anywhere}.pcd-text-title{font-size:27px;font-weight:600}.pcd-text-body{color:var(--ink-soft)}',
    '.pcd-text-caption{font-size:19px;color:var(--ink-faint)}.pcd-text-kicker{font-size:17px;letter-spacing:.08em;text-transform:uppercase;color:var(--ink-faint)}',
    '.pcd-glyph{fill:none;stroke:currentColor;stroke-width:1.7;stroke-linecap:round;stroke-linejoin:round;flex:none;color:var(--pcd-a)}',
    '.pcd-hero{display:flex;align-items:center;gap:18px}.pcd-hero-val{font-size:64px;font-weight:300;line-height:1}.pcd-hero-unit{font-size:26px;color:var(--ink-soft);margin-left:6px}',
    '.pcd-hero-cap{color:var(--ink-soft)}',
    '.pcd-stat{display:flex;flex-direction:column;gap:4px;min-width:0}.pcd-stat strong{font-size:36px;font-weight:500;line-height:1.05;color:var(--pcd-a)}',
    '.pcd-stat span{font-size:19px;color:var(--ink-soft);overflow-wrap:anywhere}',
    '.pcd-badge{display:inline-flex;align-self:flex-start;padding:4px 14px;border-radius:999px;font-size:18px;border:1px solid color-mix(in srgb,currentColor 30%,transparent)}',
    '.pcd-b-accent,.pcd-b-success{color:var(--pcd-a)}.pcd-b-warn{color:color-mix(in srgb,var(--ink) 40%,var(--amber,var(--accent)))}',
    '.pcd-rowitem{display:flex;align-items:center;gap:14px;min-height:38px;border-top:1px solid color-mix(in srgb,var(--ink) 9%,transparent)}',
    '.pcd-rowmain{flex:1;min-width:0;overflow-wrap:anywhere}.pcd-rowmain strong{font-weight:500}',
    '.pcd-rowdetail{font-style:normal;color:var(--pcd-a);max-width:45%;text-align:right;overflow-wrap:anywhere}.pcd-checked .pcd-rowmain{color:var(--ink-faint);text-decoration:line-through}',
    '.pcd-check{width:24px;height:24px;border-radius:7px;border:1.5px solid var(--ink-faint);display:inline-flex;align-items:center;justify-content:center;font-size:17px;flex:none}',
    '.pcd-steps{margin:0;padding:0;list-style:none;counter-reset:pcd;display:flex;flex-direction:column;gap:6px}',
    '.pcd-step{counter-increment:pcd;display:flex;align-items:baseline;gap:14px;min-height:38px}',
    '.pcd-step::before{content:counter(pcd);flex:none;width:32px;height:32px;border-radius:50%;display:inline-flex;align-items:center;justify-content:center;',
    'font-size:18px;color:var(--pcd-a);border:1.5px solid color-mix(in srgb,var(--pcd-a) 55%,transparent)}',
    '.pcd-step strong{font-weight:500}.pcd-step em{font-style:normal;color:var(--ink-soft);margin-left:8px}',
    '.pcd-compare{display:grid;grid-auto-flow:column;grid-auto-columns:minmax(0,1fr);gap:16px}',
    '.pcd-option{--pcd-o:var(--pcd-a);display:flex;flex-direction:column;gap:6px;padding:16px 18px;border-radius:20px;min-width:0;',
    'background:color-mix(in srgb,var(--pcd-a) 10%,transparent);border:1px solid color-mix(in srgb,var(--pcd-a) 30%,transparent)}',
    '.pcd-opt-label{font-size:20px;color:var(--ink-soft)}.pcd-opt-val{font-size:38px;font-weight:400;line-height:1.05;color:var(--pcd-a)}.pcd-opt-cap{font-size:19px;color:var(--ink-soft);overflow-wrap:anywhere}',
    '.pcd-progress{display:flex;flex-direction:column;gap:6px}.pcd-progress-label{font-size:19px;color:var(--ink-soft)}',
    '.pcd-progress-track{display:block;height:10px;border-radius:999px;background:color-mix(in srgb,var(--ink) 12%,transparent);overflow:hidden}',
    '.pcd-progress-track i{display:block;height:100%;border-radius:999px;background:var(--pcd-a)}',
    '.pcd-image,.pcd-media img{border-radius:16px;object-fit:cover;flex:none}.pcd-image{display:block;width:100%;height:200px}.pcd-media img{width:160px;height:120px}',
    '.pcd-media{margin:0;display:flex;gap:14px;align-items:center}',
    '.pcd-media figcaption{display:flex;flex-direction:column}.pcd-media figcaption span{color:var(--ink-soft);font-size:19px}',
    '.pcd-divider{border:0;border-top:1px solid color-mix(in srgb,var(--ink) 12%,transparent);margin:2px 0;width:100%}.pcd-spacer{display:block;height:8px}',
    '.pcd-action{min-height:56px;min-width:120px;padding:0 26px;border-radius:999px;font:inherit;color:var(--ink);cursor:pointer;',
    'background:color-mix(in srgb,var(--pcd-a) 14%,transparent);border:1px solid color-mix(in srgb,var(--pcd-a) 40%,transparent)}',
    '.pcd-primary{background:color-mix(in srgb,var(--pcd-a) 34%,transparent)}',
    '.pcd-compact{font-size:20px;padding:16px 26px}.pcd-compact .pcd-rowitem,.pcd-compact .pcd-step{min-height:32px}.pcd-compact .pcd-text-title{font-size:23px}',
    '.pcd-compact .pcd-step::before{width:28px;height:28px;font-size:16px}'
  ].join('');

  function injectStyle(doc) {
    if (!doc || !doc.head || (doc.getElementById && doc.getElementById('pcd-style'))) return;
    var s = doc.createElement('style');
    s.id = 'pcd-style';
    s.textContent = CSS;
    doc.head.appendChild(s);
  }

  var api = { check: check, build: build, injectStyle: injectStyle, CSS: CSS, catalog: CATALOG, components: Object.keys(CATALOG), glyphs: GLYPH_NAMES, bounds: BOUNDS };
  if (typeof module !== 'undefined' && module.exports) module.exports = api;
  if (root) root.ZoePanelCard = api;
})(typeof window !== 'undefined' ? window : null);
