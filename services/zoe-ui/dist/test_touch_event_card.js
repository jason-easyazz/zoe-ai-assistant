#!/usr/bin/env node
/**
 * Harness for the panel's NEW-EVENT CARD (server flag ZOE_PANEL_EVENT_CARD): the renderer in js/touch-event-detail.js
 * (renderNewCard / renderAddedStrip) and the REAL EVCARD-BEGIN..EVCARD-END block of touch/home.html, run in a vm against a
 * small DOM (the block's own markup is parsed into nodes, so taps reach the real handlers) and a recording apiJson.
 * Proves: what the card shows (rows, "New", the guessed-field mark, no text input / native picker / emoji header), that
 * every touch edit goes to the server at once, that pickers pause the server's wait, that Add sends what is on screen,
 * that the server's saved close shows the "Added ... Undo" strip and Undo asks the server, that the backdrop and Cancel
 * close and tell the server, and that every card control is >= 48 px in the stylesheet. Invented words only.
 * Run: node services/zoe-ui/dist/test_touch_event_card.js   (SRC=<copy of home.html>, EVD_SRC=<copy of the module>)
 */
'use strict';

const assert = require('assert');
const fs = require('fs');
const path = require('path');
const vm = require('vm');

const HOME = fs.readFileSync(process.env.SRC || path.join(__dirname, 'touch', 'home.html'), 'utf8');
const EXEC = fs.readFileSync(path.join(__dirname, 'js', 'touch-ui-executor.js'), 'utf8');
const EVD_PATH = process.env.EVD_SRC || path.join(__dirname, 'js', 'touch-event-detail.js');
const EVD = require(path.resolve(EVD_PATH));
const block = /\/\/ EVCARD-BEGIN[\s\S]*?\/\/ EVCARD-END/.exec(HOME);
assert(block, 'EVCARD block missing from touch/home.html');
let checks = 0;
const failures = [];

// ── a small DOM ──
const VOID = new Set(['img', 'br', 'hr', 'input', 'meta', 'link', 'canvas']);
class El {
    constructor(tag, attrs) { this.tag = tag; this.attrs = attrs || {}; this.children = []; this.parent = null; this.text = ''; this.onclick = null; this.style = {}; this.listeners = []; }
    get disabled() { return 'disabled' in this.attrs; }
    set disabled(v) { if (v) this.attrs.disabled = ''; else delete this.attrs.disabled; }
    get parentNode() { return this.parent; }
    get firstChild() { return this.children.find((c) => c.tag !== '#text') || null; }
    getAttribute(k) { return k in this.attrs ? this.attrs[k] : null; }
    setAttribute(k, v) { this.attrs[k] = String(v); }
    set className(v) { this.attrs.class = v; }
    get className() { return this.attrs.class || ''; }
    get classList() {
        const self = this, list = () => (self.attrs.class || '').split(/\s+/).filter(Boolean);
        return {
            contains: (x) => list().includes(x),
            add(x) { const l = list(); if (!l.includes(x)) l.push(x); self.attrs.class = l.join(' '); },
            remove(x) { self.attrs.class = list().filter((c) => c !== x).join(' '); },
        };
    }
    get textContent() { return this.text + this.children.map((c) => c.textContent).join(''); }
    set textContent(v) { this.children = []; this.text = String(v); }
    set innerHTML(html) { this.children = []; this.text = ''; parse(html, this); }
    appendChild(c) { c.parent = this; this.children.push(c); return c; }
    removeChild(c) { this.children = this.children.filter((x) => x !== c); c.parent = null; return c; }
    addEventListener(t, fn) { this.listeners.push([t, fn]); }
    click() { if (this.onclick) this.onclick({ target: this }); this.listeners.filter((l) => l[0] === 'click').forEach((l) => l[1]({ target: this })); }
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
        if (parts.length > 1) {
            for (const n of this.all(parts[0])) for (const x of n.all(parts.slice(1).join(' '))) if (!out.includes(x)) out.push(x);
            return out;
        }
        for (const c of this.children) { if (c.tag !== '#text' && c.matches(sel)) out.push(c); c.all(sel, out); }
        return out;
    }
    querySelector(sel) { return this.all(sel)[0] || null; }
    querySelectorAll(sel) { return this.all(sel); }
    closest(sel) { for (let n = this; n; n = n.parent) if (n.matches && n.tag !== '#text' && n.matches(sel)) return n; return null; }
}
const unesc = (s) => s.replace(/&lt;/g, '<').replace(/&gt;/g, '>').replace(/&quot;/g, '"').replace(/&#39;/g, "'").replace(/&amp;/g, '&');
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

// ── the block in a sandbox ──
function panel(server) {
    const modal = new El('div', { id: 'estModal', class: 'estmodal' });
    const stage = new El('div', { id: 'stage' });
    stage.appendChild(modal);
    const timers = [];
    const box = {
        sent: [], voice: [], qr: [], now: 1000000,
        EVD, RM: false, location: { origin: 'https://zoe.test' },
        document: { getElementById: (id) => (id === 'estModal' ? modal : id === 'stage' ? stage : null), createElement: (t) => new El(t) },
        Date: { now: () => box.now },
        setTimeout: (fn, ms) => { const t = { fn, at: box.now + (ms || 0), on: true }; timers.push(t); return t; },
        clearTimeout: (t) => { if (t) t.on = false; },
        setInterval: () => ({}), clearInterval: () => {},
        Promise, String, Object, Math, Number,
        _dt: { date: '2026-12-10', time: '16:00' },
        _dtInit(d, t) { box._dt = { date: d, time: t }; },
        _dtHtml: () => '<div class="dtp"><div class="dtg"><button type="button" data-s="d,1">▲</button><span class="dtv" data-v="d"></span><button type="button" data-s="d,-1">▼</button></div></div>',
        _dtWire(m) { m.querySelectorAll('.dtp button[data-s]').forEach((b) => { b.onclick = () => { if (b.getAttribute('data-s') === 'd,1') box._dt.date = '2026-12-11'; }; }); },
        _dtGet: () => ({ date: box._dt.date, time: box._dt.time }),
        panelVoice(msg) { box.voice.push(msg); },
        evdLive: () => false, evdClose() {},
        evdQr(kind, url) { box.qr.push([kind, url]); },
        estClose() { modal.classList.remove('on'); modal.innerHTML = ''; },
        window: {},
    };
    box.runTimers = (ms) => {
        for (let left = ms; left >= 0; left -= 50) {
            box.now += Math.min(50, Math.max(left, 0));
            timers.filter((t) => t.on && t.at <= box.now).forEach((t) => { t.on = false; t.fn(); });
            if (left === 0) break;
        }
    };
    const answer = server || ((method, url) => {
        if (url.endsWith('/form/card')) return { status: 'ok', auto_ok: true, paused: false, save_in_ms: 5000 };
        if (url.endsWith('/form/confirm')) return { status: 'ok', saved: true, already: false, result: 'Added', undo_ms: 8000 };
        return { status: 'ok' };
    });
    box.apiGet = (url) => { box.sent.push(['GET', url]); return Promise.resolve().then(() => answer('GET', url)); };
    box.apiJson = (method, url, body) => { box.sent.push([method, url, body === undefined ? undefined : JSON.parse(JSON.stringify(body))]); return Promise.resolve().then(() => answer(method, url, body)); };
    vm.createContext(box);
    vm.runInContext(block[0], box);
    box.modal = modal; box.stage = stage;
    box.card = box.window.__zoeEventCard;
    return box;
}
const settle = async () => { for (let i = 0; i < 6; i++) await new Promise((r) => setImmediate(r)); };
const PAYLOAD = (over) => ({
    panel_id: 'panel-test', panel_type: 'calendar_event_card',
    data: Object.assign({ title: 'Quiz night', date: '2026-12-10', time: '16:00', duration: '', category: 'general', location: '', notes: '', recurring: '',
        card: { form_id: 'f1', defaulted: ['category'], auto_ok: true, wait_ms: 5000, undo_ms: 8000, speak_ms: 2000 } }, over || {}),
});
function tapOn(box, el) { box.modal.onclick({ target: el }); }
const btnX = (box, x) => box.modal.querySelector('[data-x="' + x + '"]');

async function check(name, fn) {
    try { await fn(); checks++; console.log('ok  ' + name); } catch (e) { failures.push('FAIL ' + name + ': ' + (e && e.stack || e)); }
}

(async () => {
    // ── the renderer ──
    await check('the card shows the event sheet filled in: chip, New, title, day, time with length, where; Not saved yet', () => {
        const h = EVD.renderNewCard({ title: 'Quiz night', date: '2026-12-10', time: '16:00', duration: '90', category: 'family', location: 'Sample hall' },
            { now: new Date(2026, 11, 8), locale: 'en-GB' });
        const root = new El('div'); root.innerHTML = h;
        assert(root.querySelector('.evcard.evd'), 'not the event sheet');
        assert(/Family/.test(root.querySelector('.evcat').textContent));
        assert.strictEqual(root.querySelector('.evnew').textContent, 'New');
        assert.strictEqual(root.querySelector('.evt').textContent, 'Quiz night');
        assert(/Thursday/.test(root.querySelector('.evcrow[data-row="date"]').textContent));
        assert(/4:00 pm – 5:30 pm/.test(root.querySelector('.evcrow[data-row="time"]').textContent));
        assert(/1 h 30 min/.test(root.querySelector('.evcrow[data-row="time"]').textContent));
        assert(/Sample hall/.test(root.querySelector('.evcrow[data-row="location"]').textContent));
        assert.strictEqual(root.querySelector('.evcstat').textContent, 'Not saved yet');
        assert.strictEqual(btnX({ modal: root }, 'add').textContent, 'Add to calendar');
        assert(!root.querySelector('.evcrow[data-row="repeat"]') && !root.querySelector('.evcrow[data-row="notes"]'), 'empty rows drawn');
    });
    await check('no text input, no native date/time/select, no emoji header', () => {
        const h = EVD.renderNewCard({ title: 'Quiz night', date: '2026-12-10', time: '16:00' }, { editor: 'when', dtHtml: '<div class="dtp"></div>' }) +
            EVD.renderNewCard({ title: 'Quiz night', date: '2026-12-10' }, { editor: 'cat' });
        assert(!/<input|<select|<textarea|type="date"|type="time"/i.test(h));
        assert(!/[\u{1F300}-\u{1FAFF}]/u.test(h), 'emoji in the card');
    });
    await check('a guessed field carries the warn "Check this" mark, a said one does not', () => {
        const root = new El('div');
        root.innerHTML = EVD.renderNewCard({ title: 'Quiz night', date: '2026-12-08', time: '' }, { defaulted: ['date', 'time'] });
        assert(root.querySelector('.evcrow[data-row="date"] .evbadge.warn'));
        assert(root.querySelector('.evcrow[data-row="time"] .evbadge.warn'));
        assert(!root.querySelector('.evcrow[data-row="category"] .evbadge.warn'));
        assert(/No time yet/.test(root.querySelector('.evcrow[data-row="time"]').textContent));
    });
    await check('the editors: steppers + length chips, category chips; notes and repeat only when set', () => {
        const root = new El('div');
        root.innerHTML = EVD.renderNewCard({ title: 'T', date: '2026-12-10', time: '16:00', duration: '60', notes: 'Bring a pen', recurring: 'weekly' },
            { editor: 'when', dtHtml: '<div class="dtp"></div>' });
        assert(root.querySelector('.evced .dtp') && root.querySelectorAll('.evlen').length === EVD.LENGTHS.length);
        assert(root.querySelector('.evlen.on[data-min="60"]'));
        assert(/Bring a pen/.test(root.querySelector('.evcrow[data-row="notes"]').textContent));
        assert(/every week/.test(root.querySelector('.evcrow[data-row="repeat"]').textContent));
        root.innerHTML = EVD.renderNewCard({ title: 'T', date: '2026-12-10', category: 'work' }, { editor: 'cat' });
        assert(root.querySelector('.evced .evchip.on[data-cat="work"]'));
    });
    await check('saving / saved / error are said IN the card', () => {
        assert(/Saving…/.test(EVD.renderNewCard({ title: 'T' }, { status: 'saving' })));
        assert(/>Saved</.test(EVD.renderNewCard({ title: 'T' }, { status: 'saved' })));
        assert(/st-error.*Nothing was added/.test(EVD.renderNewCard({ title: 'T' }, { status: 'error' })));
        assert(/What should I call it\?/.test(EVD.renderNewCard({ title: 'T' }, { status: 'error', statusLine: 'What should I call it?' })));
    });
    await check('server words are escaped', () => {
        const h = EVD.renderNewCard({ title: '<img src=x onerror=1>', location: '"><b>x</b>' }, {});
        assert(!/<img src=x|<b>x/.test(h));
    });

    // ── the block ──
    await check('open: the card draws and waits for a person: no countdown, nothing adds it by itself', async () => {
        const b = panel();
        assert.strictEqual(b.card.open(PAYLOAD()), true);
        assert(b.modal.classList.contains('on') && b.modal.querySelector('.evcard.in'));
        b.runTimers(60000); await settle();
        assert.strictEqual(b.modal.querySelector('.evcstat').textContent, 'Not saved yet · tap Add or say yes');
        assert(!b.modal.querySelector('.evcbar') && !b.sent.some((s) => s[1] === '/api/ui/panel/form/confirm'), 'nothing saved by itself');
    });
    await check('a guessed row carries its mark on the open card', async () => {
        const b = panel();
        b.card.open(PAYLOAD({ card: { form_id: 'f2', defaulted: ['time'] } }));
        assert(b.modal.querySelector('.evcrow[data-row="time"] .evchk'));
    });
    await check('Change opens the steppers inline, a step sends the new day at once', async () => {
        const b = panel();
        b.card.open(PAYLOAD());
        tapOn(b, btnX(b, 'when')); await settle();
        assert(b.modal.querySelector('.evced .dtp'), 'no steppers');
        assert(!b.sent.some((s) => s[1] === '/api/ui/panel/form/card'), 'opening a picker sends nothing');
        b.modal.querySelector('.dtp button[data-s="d,1"]').click(); await settle();
        const day = b.sent.find((s) => s[2] && s[2].field === 'date');
        assert(day && day[2].value === '2026-12-11' && day[2].form_id === 'f1');
        assert(/Friday/.test(b.modal.querySelector('.evcrow[data-row="date"]').textContent));
        tapOn(b, b.modal.querySelector('.evlen[data-min="90"]')); await settle();
        assert(b.sent.find((s) => s[2] && s[2].field === 'duration' && s[2].value === '90'));
        tapOn(b, btnX(b, 'done')); await settle();
        assert(!b.modal.querySelector('.evced'));
    });
    await check('category chips: the chip sends the field and the guessed mark goes', async () => {
        const b = panel();
        b.card.open(PAYLOAD());
        assert(b.modal.querySelector('.evcrow[data-row="category"] .evchk'));
        tapOn(b, btnX(b, 'cat')); await settle();
        tapOn(b, b.modal.querySelector('.evchip[data-cat="work"]')); await settle();
        assert(b.sent.find((s) => s[2] && s[2].field === 'category' && s[2].value === 'work'));
        assert(!b.modal.querySelector('.evcrow[data-row="category"] .evchk'));
    });
    await check('Say it opens the listen path; the phone shows the QR', async () => {
        const b = panel();
        b.card.open(PAYLOAD());
        tapOn(b, b.modal.querySelector('[data-x="say"][data-f="title"]')); await settle();
        assert(/call it/.test(b.voice[0]));
        tapOn(b, btnX(b, 'phone')); await settle();
        assert.strictEqual(b.qr[0][0], 'new');
    });
    await check('a spoken change arrives as "changed" (no words): the page fetches THIS card by id and repaints that row', async () => {
        const b = panel((m, url) => (m === 'GET' ? { status: 'ok', state: 'open', data: Object.assign({}, PAYLOAD().data, { title: 'Kwiz night' }) }
            : { status: 'ok' }));
        b.card.open(PAYLOAD());
        assert.strictEqual(b.card.update({ field: '_changed', fields: ['title'], form_id: 'f1' }), true);
        await settle();
        assert(b.sent.some((x) => x[0] === 'GET' && /form_id=f1/.test(x[1])));
        assert.strictEqual(b.modal.querySelector('.evt').textContent, 'Kwiz night');
        assert.strictEqual(b.card.update({ field: 'title', value: 'Pushed words', form_id: 'f1' }), false);      // a value never paints
        assert.strictEqual(b.modal.querySelector('.evt').textContent, 'Kwiz night');
        assert.strictEqual(b.card.update({ field: '_changed', fields: ['title'] }), false);      // no card id: ignored
    });
    await check('Add sends what is on screen; the saved close shows "Added to your calendar" with Undo, which asks the server', async () => {
        const b = panel();
        b.card.open(PAYLOAD());
        tapOn(b, btnX(b, 'add')); await settle();
        const c = b.sent.find((s) => s[1] === '/api/ui/panel/form/confirm');
        assert(c && c[2].panel_type === 'calendar_event_card' && c[2].form_id === 'f1' && c[2].data.title === 'Quiz night');
        assert(/Saved/.test(b.modal.querySelector('.evcstat').textContent));
        b.runTimers(2000);
        const strip = b.stage.querySelector('.evcstrip');
        assert(strip && /Added to your calendar/.test(strip.textContent));
        strip.querySelector('[data-x="undo"]').onclick(); await settle();
        const u = b.sent.find((s) => s[1] === '/api/ui/panel/form/undo');
        assert(u && u[2].panel_id === 'panel-test' && u[2].form_id === 'f1', 'Undo names the card its strip was shown for');
        assert(/Taken off your calendar/.test(b.stage.querySelector('.evcstrip').textContent));
    });
    await check('the server saved it (a spoken yes): the strip appears; a refused undo says it stays', async () => {
        const b = panel((m, url) => { if (url.endsWith('/undo')) throw new Error('http 409'); return { status: 'ok' }; });
        b.card.open(PAYLOAD());
        assert.strictEqual(b.card.close({ saved: true, form_id: 'f1', undo_ms: 8000 }), true);
        b.runTimers(2000);
        b.stage.querySelector('.evcstrip [data-x="undo"]').onclick(); await settle();
        assert(/on your calendar/.test(b.stage.querySelector('.evcstrip').textContent));
        b.runTimers(9000);
        assert(!b.stage.querySelector('.evcstrip'), 'strip outlived its window');
    });
    await check('a save that did not happen is shown in the card, with the line from the Confirm answer', async () => {
        const b = panel((m, url) => (url.endsWith('/confirm') ? { status: 'ok', saved: false, result: 'What should I call it?' } : { status: 'ok' }));
        b.card.open(PAYLOAD());
        tapOn(b, btnX(b, 'add')); await settle();
        const st = b.modal.querySelector('.evcstat');
        assert(/st-error/.test(st.className) && st.textContent === 'What should I call it?');
        assert(!b.stage.querySelector('.evcstrip'));
    });
    await check('backdrop and Cancel close the card and tell the server; a close for another card is ignored', async () => {
        const b = panel();
        b.card.open(PAYLOAD());
        assert.strictEqual(b.card.close({ form_id: 'other' }), false);
        tapOn(b, b.modal); await settle(); b.runTimers(500);
        assert(b.sent.find((s) => s[1] === '/api/ui/panel/form/close' && s[2].panel_id === 'panel-test'));
        assert(!b.modal.classList.contains('on'));
        const c = panel();
        c.card.open(PAYLOAD());
        tapOn(c, btnX(c, 'cancel')); await settle(); c.runTimers(500);
        assert(c.sent.find((s) => s[1] === '/api/ui/panel/form/close'));
    });

    await check('Cancel is retried until the server hears it (it marks the card cancelled there)', async () => {
        let fails = 2;
        const b = panel((m, url) => { if (url.endsWith('/form/close') && fails-- > 0) throw new Error('http 502'); return { status: 'ok' }; });
        b.card.open(PAYLOAD());
        tapOn(b, btnX(b, 'cancel')); await settle();
        for (let i = 0; i < 6; i++) { b.runTimers(4000); await settle(); }
        const closes = b.sent.filter((s) => s[1] === '/api/ui/panel/form/close');
        assert.strictEqual(closes.length, 3, 'close sends: ' + closes.length);
        b.runTimers(60000); await settle();
        assert.strictEqual(b.sent.filter((s) => s[1] === '/api/ui/panel/form/close').length, 3, 'kept sending after it was heard');
    });

    await check('Cancel names the card; a 409 (no longer the open card) is final, never retried', async () => {
        const b = panel((m, url) => { if (url.endsWith('/form/close')) throw new Error('http 409'); return { status: 'ok' }; });
        b.card.open(PAYLOAD());
        tapOn(b, btnX(b, 'cancel')); await settle();
        for (let i = 0; i < 6; i++) { b.runTimers(4000); await settle(); }
        const closes = b.sent.filter((s) => s[1] === '/api/ui/panel/form/close');
        assert.strictEqual(closes.length, 1);
        assert.strictEqual(closes[0][2].form_id, 'f1');
    });

    await check('Cancel sends one close naming THIS card, and nothing else; a push about another card is ignored', async () => {
        const b = panel();
        b.card.open(PAYLOAD());
        assert.strictEqual(b.card.update({ field: 'title', value: 'Older card', form_id: 'f-older' }), false);
        assert.strictEqual(b.modal.querySelector('.evt').textContent, 'Quiz night');
        tapOn(b, btnX(b, 'cancel')); await settle();
        assert.deepStrictEqual(b.sent.map((s) => s[1]), ['/api/ui/panel/form/close']);
        assert.strictEqual(b.sent[0][2].form_id, 'f1');
    });

    await check('a failed edit says so, marks the row, keeps Add; a card that closed is never reported as saved', async () => {
        const b = panel((m, url, body) => {
            if (url.endsWith('/form/card') && body && body.field) throw new Error('http 502');
            if (url.endsWith('/form/confirm')) return { status: 'ok', saved: false, already: false, gone: true };
            return { status: 'ok' };
        });
        b.card.open(PAYLOAD({ card: { form_id: 'f1', defaulted: [], undo_ms: 8000 } }));
        tapOn(b, btnX(b, 'cat')); await settle();
        tapOn(b, b.modal.querySelector('.evchip[data-cat="work"]')); await settle(); await settle();
        const st = b.modal.querySelector('.evcstat');
        assert(/didn.t reach Zoe/.test(st.textContent) && /st-error/.test(st.className), st.textContent);
        assert(!btnX(b, 'add').disabled, 'Add must stay usable');
        tapOn(b, btnX(b, 'add')); await settle();           // the server says the card is gone: never "Saved"
        assert(/Nothing was added/.test(b.modal.querySelector('.evcstat').textContent));
    });
    await check('once Add is pressed the card cannot be cancelled from the page; a late close the server refused shows its line', async () => {
        let release;
        const b = panel((m, url) => {
            if (url.endsWith('/form/confirm')) return new Promise((r) => { release = () => r({ status: 'ok', saved: true, undo_ms: 8000 }); });
            if (url.endsWith('/form/close')) return { status: 'not_cancelled', card: 'saving', line: "I'm already adding that one. Say undo to take it off." };
            return { status: 'ok' };
        });
        b.toasts = []; vm.runInContext('toast=function(t){__toasts.push(t)}', Object.assign(b, { __toasts: b.toasts }));
        b.card.open(PAYLOAD());
        tapOn(b, btnX(b, 'add')); await settle();
        tapOn(b, b.modal); await settle();                       // the backdrop while saving: ignored
        assert(!b.sent.some((s) => s[1] === '/api/ui/panel/form/close'), 'a close was sent while saving');
        release(); await settle();
        vm.runInContext('evcCloseSend("panel-test","f1",0)', b); await settle();
        assert(b.toasts.some((t) => /already adding/.test(t)), JSON.stringify(b.toasts));
    });

    await check('a Confirm with no server answer says the outcome is unknown, then asks the server about THIS card', async () => {
        for (const [state, expect] of [['saved', /Saved/], ['gone', /^Nothing was added\.$/], ['open', /wasn.t added yet/]]) {
            const b = panel((m, url) => {
                if (url.endsWith('/form/confirm')) throw new Error('Failed to fetch');
                if (m === 'GET') return { status: 'ok', state };
                return { status: 'ok' };
            });
            b.card.open(PAYLOAD());
            tapOn(b, btnX(b, 'add')); await settle();
            const get = b.sent.find((x) => x[0] === 'GET');
            assert(get && /form_id=f1/.test(get[1]) && /panel_id=panel-test/.test(get[1]), JSON.stringify(b.sent));
            assert(expect.test(b.modal.querySelector('.evcstat').textContent), state + ': ' + b.modal.querySelector('.evcstat').textContent);
        }
        const c = panel((m, url) => { if (url.endsWith('/form/confirm')) throw new Error('Failed to fetch'); return { status: 'ok', state: 'saving' }; });
        c.card.open(PAYLOAD());
        tapOn(c, btnX(c, 'add')); await settle();
        assert(/checking/.test(c.modal.querySelector('.evcstat').textContent), 'must not claim an outcome while unknown');
    });
    await check('a card that arrives by id only (the persisted fallback) is fetched by id and drawn', async () => {
        const b = panel((m, url) => (m === 'GET' ? { status: 'ok', state: 'open', data: Object.assign({}, PAYLOAD().data) } : { status: 'ok' }));
        assert.strictEqual(b.card.open({ panel_id: 'panel-test', panel_type: 'calendar_event_card', data: { card: { form_id: 'f1' } } }), true);
        await settle();
        assert(b.sent.some((x) => x[0] === 'GET' && /form_id=f1/.test(x[1])));
        assert.strictEqual(b.modal.querySelector('.evt').textContent, 'Quiz night');
    });
    await check('a late content fetch never repaints a card that was closed (e.g. by a forget) while it was in flight', async () => {
        let release;
        const b = panel((m, url) => (m === 'GET' ? new Promise((r) => { release = () => r({ status: 'ok', state: 'open',
            data: Object.assign({}, PAYLOAD().data) }); }) : { status: 'ok' }));
        b.card.open({ panel_id: 'panel-test', panel_type: 'calendar_event_card', data: { card: { form_id: 'f1' } } });
        await settle();
        b.card.close({ form_id: 'f1' });                          // the forget's close push lands first
        release(); await settle();
        assert(!b.modal.querySelector('.evcard'), 'the forgotten card was drawn');
    });
    await check('a spoken edit whose fetch returns after the card closed (a forget) never paints anything', async () => {
        let release;
        const b = panel((m, url) => (m === 'GET' ? new Promise((r) => { release = () => r({ status: 'ok', state: 'open',
            data: Object.assign({}, PAYLOAD().data, { title: 'Forgotten words' }) }); }) : { status: 'ok' }));
        b.card.open(PAYLOAD());
        b.card.update({ field: '_changed', fields: ['title'], form_id: 'f1' });
        await settle();
        b.card.close({ form_id: 'f1' });                          // the forget's close lands while the fetch is out
        b.runTimers(500);
        release(); await settle();
        assert(!/Forgotten words/.test(b.modal.textContent));
        assert.strictEqual(b.card.update({ field: '_changed', fields: ['title'], form_id: 'f1' }), false);      // after the close
    });
    await check('every card control is at least 48 px tall in the stylesheet', () => {
        const css = HOME.split('\n').filter((l) => /^\s*\.(?:evcard|evcstrip)\b[^{]*(?:button|\.evbtn|\.evlen|\.evchip|\.evsm)\s*\{/.test(l));
        assert(css.length >= 4, 'card control rules not found');
        css.forEach((l) => {
            const h = /(?:min-height|height):(\d+)px/.exec(l);
            assert(h && +h[1] >= 48, 'under 48 px: ' + l.trim());
        });
    });
    await check('the executor hands the card to the estate and keeps the old form for every other build', () => {
        assert(/payload\.panel_type === 'calendar_event_card' && window\.__zoeEventCard && window\.__zoeEventCard\.open\(payload\)/.test(EXEC));
        assert(/showActionFormOverlay\(payload\);/.test(EXEC));
    });

    console.log(`\n${checks} checks passed, ${failures.length} failed`);
    if (failures.length) { failures.forEach((f) => console.error(f)); process.exit(1); }
})();
