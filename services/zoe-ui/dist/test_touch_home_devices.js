#!/usr/bin/env node
/**
 * Behavioural harness for the PANEL's device set-up (touch/home.html, the HOMEDEV-BEGIN..HOMEDEV-END block: Settings > Manage
 * rooms > "Set up devices"). Runs the REAL block in a vm sandbox against a small DOM (the block's own HTML strings are parsed
 * into nodes, so taps reach the real handlers) and a fake server, and proves what a restricted viewer sees, what an adult's
 * tap sends, and what happens when the server refuses a write the screen still offered.
 * Invented rooms and devices only. Run: node services/zoe-ui/dist/test_touch_home_devices.js   (SRC=<copy of home.html>)
 */
'use strict';

const assert = require('assert');
const fs = require('fs');
const path = require('path');
const vm = require('vm');

const HOME = fs.readFileSync(process.env.SRC || path.join(__dirname, 'touch', 'home.html'), 'utf8');
const block = /\/\/ HOMEDEV-BEGIN[\s\S]*?\/\/ HOMEDEV-END/.exec(HOME);
assert(block, 'HOMEDEV block missing from touch/home.html');
let checks = 0;
const failures = [];

// ── a small DOM: enough of it for the block's own markup ──
const VOID = new Set(['img', 'br', 'hr', 'input', 'meta', 'link', 'canvas']);
class El {
    constructor(tag, attrs) { this.tag = tag; this.attrs = attrs || {}; this.children = []; this.parent = null; this.text = ''; this.onclick = null; }
    get disabled() { return 'disabled' in this.attrs; }
    getAttribute(k) { return k in this.attrs ? this.attrs[k] : null; }
    get classList() { const c = (this.attrs.class || '').split(/\s+/); return { contains: (x) => c.includes(x), add() {}, remove() {} }; }
    get textContent() { return this.text + this.children.map((c) => c.textContent).join(''); }
    set innerHTML(html) { this.children = []; this.text = ''; parse(html, this); }
    matches(sel) {
        const m = /^([a-z0-9]*)((?:\.[\w-]+)*)((?:\[[^\]]+\])*)$/.exec(sel);
        if (!m) throw new Error('selector not supported: ' + sel);
        if (m[1] && m[1] !== this.tag) return false;
        const cls = (this.attrs.class || '').split(/\s+/);
        for (const c of m[2].split('.').filter(Boolean)) if (!cls.includes(c)) return false;
        for (const a of m[3].match(/\[[^\]]+\]/g) || []) {
            const [, k, v] = /^\[([\w-]+)(?:="([^"]*)")?\]$/.exec(a);
            if (!(k in this.attrs) || (v !== undefined && this.attrs[k] !== v)) return false;
        }
        return true;
    }
    all(sel, out = []) {
        const parts = sel.trim().split(/\s+/);
        if (parts.length > 1) {                        // a descendant selector: each match of the first part, then the rest inside it
            for (const n of this.all(parts[0])) for (const x of n.all(parts.slice(1).join(' '))) if (!out.includes(x)) out.push(x);
            return out;
        }
        for (const c of this.children) { if (c.tag !== '#text' && c.matches(sel)) out.push(c); c.all(sel, out); }
        return out;
    }
    querySelector(sel) { return this.all(sel)[0] || null; }
    querySelectorAll(sel) { return this.all(sel); }
    closest(sel) { for (let n = this; n; n = n.parent) if (n.matches && n.matches(sel)) return n; return null; }
}
const unesc = (s) => s.replace(/&lt;/g, '<').replace(/&gt;/g, '>').replace(/&quot;/g, '"').replace(/&amp;/g, '&');
function parse(html, root) {
    let cur = root;
    const re = /<\/([a-z0-9]+)\s*>|<([a-z0-9]+)((?:\s+[\w-]+(?:="[^"]*")?)*)\s*\/?>|([^<]+)/gi;
    let m;
    while ((m = re.exec(html))) {
        if (m[1]) { while (cur !== root && cur.tag !== m[1]) cur = cur.parent; if (cur !== root) cur = cur.parent; continue; }
        if (m[4]) { const t = new El('#text'); t.text = unesc(m[4]); t.parent = cur; cur.children.push(t); continue; }
        const attrs = {};
        (m[3].match(/[\w-]+(?:="[^"]*")?/g) || []).forEach((a) => { const i = a.indexOf('='); attrs[i < 0 ? a : a.slice(0, i)] = i < 0 ? '' : unesc(a.slice(i + 2, -1)); });
        const el = new El(m[2].toLowerCase(), attrs);
        el.parent = cur; cur.children.push(el);
        if (!VOID.has(el.tag) && !/\/>$/.test(m[0])) cur = el;
    }
}

const HOSTILE = '<img src=x onerror="window.__pwned=1">';
function world(over) {
    return Object.assign({
        rooms: [{ id: 'r-bed', name: 'Bedroom' }, { id: 'r-kit', name: 'Kitchen' }],
        kinds: ['light', 'fan', 'plug', 'heating', 'media', 'cover', 'lock', 'other'],
        ha_available: true, can_edit: true, viewer_full: true, enforced: true, needs_adult: 'Say “Zoe, it’s me” or sign in to change these.',
        devices: [
            { entity_id: 'light.bed_lamp', name: 'Bed lamp', room_id: 'r-bed', room_name: 'Bedroom', kind: 'light', who: 'everyone', kind_fixed: true, kind_choices: ['light'], who_choices: ['everyone', 'household', 'adults'], who_default: 'everyone' },
            { entity_id: 'switch.bed_wall', name: HOSTILE, room_id: 'r-bed', room_name: 'Bedroom', kind: 'other', who: 'adults', kind_fixed: false, kind_choices: ['light', 'fan', 'plug', 'heating', 'media', 'cover', 'lock', 'other'], who_choices: ['everyone', 'household', 'adults'], who_default: 'adults' },
            { entity_id: 'lock.front_door', name: 'Front door', room_id: null, room_name: null, kind: 'lock', who: 'adults', kind_fixed: true, kind_choices: ['lock'], who_choices: ['adults'], who_default: 'adults' },
        ],
    }, over || {});
}

/** The block in a sandbox. ``server(method, url, body)`` answers each request (a value, or throws like apiJson does). */
function panel(over, server) {
    const modal = new El('div', { id: 'estModal' });
    const box = {
        sent: [], toasts: [], state: world(over), qr: [],
        document: { getElementById: (id) => (id === 'estModal' ? modal : null) },
        encodeURIComponent,
        esc: (s) => String(s == null ? '' : s).replace(/[&<>"]/g, (c) => ({ '&': '&amp;', '<': '&lt;', '>': '&gt;', '"': '&quot;' }[c])),
        mdi: () => '<svg></svg>',
        estOpen(html) { modal.innerHTML = '<div class="estmc">' + html + '</div>'; },
        toast(t) { box.toasts.push(t); },
        phoneQrHtml(p, cap) { box.qr.push(p); return '<div class="phqr"><canvas data-qr="' + p + '"></canvas><div class="phcap">' + cap + '</div></div>'; },
        phoneQrDraw() {},
        _rmList() { box.back = 'rooms'; },
        _rooms: null,
    };
    const answer = server || ((method, url, body) => {
        if (method === 'GET') return box.state;
        const eid = decodeURIComponent(url.split('/').pop());
        box.state = JSON.parse(JSON.stringify(box.state));
        const d = box.state.devices.find((x) => x.entity_id === eid);
        Object.assign(d, body);
        return box.state;
    });
    box.apiGet = (url) => { box.sent.push(['GET', url]); return Promise.resolve().then(() => answer('GET', url)); };
    box.apiJson = (method, url, body) => { box.sent.push([method, url, body === undefined ? undefined : JSON.parse(JSON.stringify(body))]); return Promise.resolve().then(() => answer(method, url, body)); };
    vm.createContext(box);
    vm.runInContext(block[0], box);
    box.modal = modal;
    return box;
}
const settle = () => new Promise((r) => setTimeout(r, 0));
const chips = (box, field) => box.modal.querySelector('.dvchips[data-f="' + field + '"]');
const chip = (box, field, v) => chips(box, field).querySelector('button[data-v="' + v + '"]');
async function tap(box, field, v) { const b = chip(box, field, v); chips(box, field).onclick({ target: b }); await settle(); await settle(); }
async function openOne(box, eid) { vm.runInContext('_dvList()', box); await settle(); box.modal.querySelector('.eopt[data-eid="' + eid + '"]').onclick(); }

async function check(name, fn) {
    try { await fn(); checks++; console.log('ok  ' + name); } catch (e) { failures.push('FAIL ' + name + ': ' + (e && e.stack || e)); }
}

(async () => {
    await check('the list draws every device with its room, what it is and who may use it, escaped', async () => {
        const b = panel();
        vm.runInContext('_dvList()', b); await settle();
        const rows = b.modal.querySelectorAll('.eopt');
        assert.deepStrictEqual(rows.map((r) => r.getAttribute('data-eid')), ['light.bed_lamp', 'switch.bed_wall', 'lock.front_door']);
        assert(rows[0].textContent.includes('Bedroom · Light · Everyone, guests too') && rows[2].textContent.includes('No room yet · Lock or alarm · Adults only'));
        assert(rows[1].textContent.includes(HOSTILE) && !rows[1].querySelector('img'), 'a device name is text, never markup');
        assert(!b.modal.querySelector('.dvneed'), 'an adult sees no read-only line');
    });
    await check('a restricted viewer sees the same screen read-only, with the server\'s one line, and a tap sends nothing', async () => {
        const b = panel({ can_edit: false, viewer_full: false });
        vm.runInContext('_dvList()', b); await settle();
        assert.strictEqual(b.modal.querySelector('.dvneed').textContent, 'Say “Zoe, it’s me” or sign in to change these.');
        await openOne(b, 'switch.bed_wall');      // a switch: every kind offered, so every kind of pick is on the screen
        assert.strictEqual(b.modal.querySelector('.dvneed').textContent, 'Say “Zoe, it’s me” or sign in to change these.');
        const all = b.modal.querySelectorAll('.dvchips button');
        assert(all.length > 8 && all.every((x) => x.disabled), 'every pick is disabled for a viewer who may not change it');
        const before = b.sent.length;
        await tap(b, 'who', 'adults'); await tap(b, 'kind', 'fan'); await tap(b, 'room_id', 'r-kit');
        assert.strictEqual(b.sent.length, before, 'nothing is sent');
    });
    await check('an adult\'s tap sends ONE field and the screen is redrawn from the server\'s answer', async () => {
        const b = panel();
        await openOne(b, 'switch.bed_wall');
        assert(!chip(b, 'kind', 'light').disabled);
        await tap(b, 'kind', 'light');
        assert.deepStrictEqual(b.sent.filter((s) => s[0] === 'PUT'), [['PUT', '/api/rooms/devices/switch.bed_wall', { kind: 'light' }]]);
        assert(chip(b, 'kind', 'light').classList.contains('on'), 'redrawn with what the server stored');
        await tap(b, 'room_id', '');
        assert.deepStrictEqual(b.sent.filter((s) => s[0] === 'PUT')[1], ['PUT', '/api/rooms/devices/switch.bed_wall', { room_id: null }], '"No room yet" is null');
    });
    await check('only the kinds the home door can read a device as are offered: a lamp is a light, a switch is anything', async () => {
        // Review 1 December (F2). Control run: ``every_kind_offered`` (the picks from the global ``kinds``) -> the lamp offers
        // eight kinds: fails.
        const b = panel();
        await openOne(b, 'light.bed_lamp');
        assert.deepStrictEqual(chips(b, 'kind').querySelectorAll('button').map((x) => x.getAttribute('data-v')), ['light']);
        assert(chips(b, 'kind').querySelectorAll('button').every((x) => x.disabled), 'and it cannot be changed');
        await openOne(b, 'switch.bed_wall');
        assert.deepStrictEqual(chips(b, 'kind').querySelectorAll('button').map((x) => x.getAttribute('data-v')), world().kinds);
        await openOne(b, 'lock.front_door');
        assert.deepStrictEqual(chips(b, 'kind').querySelectorAll('button').map((x) => x.getAttribute('data-v')), ['lock']);
    });
    await check('the screen shows what the SERVER stored, not what was tapped', async () => {
        const b = panel(undefined, (m) => (m === 'GET' ? world() : world()));      // the server stores nothing
        await openOne(b, 'light.bed_lamp');
        await tap(b, 'who', 'adults');
        assert(chip(b, 'who', 'everyone').classList.contains('on') && !chip(b, 'who', 'adults').classList.contains('on'));
    });
    await check('a lock cannot be renamed or opened to everyone; the default is marked; the reason is said', async () => {
        const b = panel();
        await openOne(b, 'lock.front_door');
        assert(chips(b, 'kind').querySelectorAll('button').every((x) => x.disabled));
        assert(chip(b, 'who', 'everyone').disabled && chip(b, 'who', 'household').disabled && !chip(b, 'who', 'adults').disabled);
        assert.strictEqual(chip(b, 'who', 'adults').textContent, 'Adults only (default)');
        assert(b.modal.textContent.includes('A lock, a door or a cover is always for adults only.'));
        await tap(b, 'who', 'everyone');
        assert(!b.sent.some((s) => s[0] === 'PUT'));
        await openOne(b, 'light.bed_lamp');
        assert.strictEqual(chip(b, 'who', 'everyone').textContent, 'Everyone, guests too (default)');
    });
    await check('a write refused because the session closed redraws read-only with the server\'s line', async () => {
        const b = panel();
        b.apiJson = (m, u, body) => { b.sent.push([m, u, body]); b.state = world({ can_edit: false, viewer_full: false }); return Promise.reject(new Error('auth')); };
        await openOne(b, 'light.bed_lamp');
        await tap(b, 'who', 'adults'); await settle();
        assert.strictEqual(b.toasts.pop(), 'Say “Zoe, it’s me” or sign in to change these.');
        assert(b.modal.querySelectorAll('.dvchips button').every((x) => x.disabled) && b.modal.querySelector('.dvneed'));
    });
    await check('a write refused while the viewer still may (Zoe could not check it) says nothing was changed', async () => {
        const b = panel();
        b.apiJson = (m, u, body) => { b.sent.push([m, u, body]); return Promise.reject(new Error('auth')); };
        await openOne(b, 'light.bed_lamp');
        await tap(b, 'who', 'adults'); await settle();
        assert.strictEqual(b.toasts.pop(), 'Couldn’t save that — nothing was changed.');
        assert(chip(b, 'who', 'everyone').classList.contains('on'));
    });
    await check('it says so plainly when the levels are not switched on, and the phone is the second way in', async () => {
        const b = panel({ enforced: false });
        vm.runInContext('_dvList()', b); await settle();
        assert(b.modal.textContent.includes('Not switched on yet'));
        b.modal.querySelector('[data-x="phone"]').onclick();
        assert.deepStrictEqual(b.qr, ['/setup-home.html']);
    });
    await check('the small "adults" mark on a room\'s rows is drawn only for a restricted viewer while the levels are on', async () => {
        for (const [over, want] of [[{ can_edit: false, viewer_full: false }, true], [{}, false], [{ can_edit: false, viewer_full: false, enforced: false }, false]]) {
            const b = panel(over);
            b.apiGet = (url) => Promise.resolve(url === '/api/rooms' ? { rooms: [] } : b.state);
            let redrawn = 0;
            b.__redraw = () => { redrawn += 1; };
            vm.runInContext('_rmLoad()', b); await settle();
            vm.runInContext('_rmWhoLater(__redraw)', b); await settle(); await settle();
            assert.strictEqual(vm.runInContext("_rmAdultsMark('switch.bed_wall')", b).includes('padults'), want, JSON.stringify(over));
            assert(!vm.runInContext("_rmAdultsMark('light.bed_lamp')", b).includes('padults'));
            assert.strictEqual(redrawn, want ? 1 : 0, 'the room is drawn again only when a mark appears');
        }
    });
    await check('the Rooms screen loads from main\'s request alone: the device settings are never awaited, and may never answer', async () => {
        const b = panel({ can_edit: false, viewer_full: false });
        const asked = [];
        b.apiGet = (url) => { asked.push(url); return url === '/api/rooms' ? Promise.resolve({ rooms: [{ id: 'r1', name: 'Den' }] }) : new Promise(() => {}); };
        let painted = 0;
        b.__paint = () => { painted += 1; };
        vm.runInContext('_rmLoad(__paint)', b); await settle();
        assert.strictEqual(painted, 1, 'the rooms drew without waiting on anything else');
        assert.deepStrictEqual(asked, ['/api/rooms'], 'loading the rooms asks exactly what main asked');
        let redrawn = 0;
        b.__redraw = () => { redrawn += 1; };
        vm.runInContext('_rmWhoLater(__redraw)', b); vm.runInContext('_rmWhoLater(__redraw)', b); await settle();
        assert.deepStrictEqual(asked, ['/api/rooms', '/api/rooms/devices'], 'asked once, after the rows were drawn');
        assert.strictEqual(redrawn, 0);
        assert.strictEqual(vm.runInContext("_rmAdultsMark('switch.bed_wall')", b), '', 'no answer: no mark, no error');
    });

    if (failures.length) {
        console.error(failures.join('\n'));
        console.error(failures.length + ' failed, ' + checks + ' checks passed');
        process.exit(1);
    }
    console.log(checks + ' checks passed');
})();
