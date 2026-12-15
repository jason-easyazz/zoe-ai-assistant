#!/usr/bin/env node
/**
 * Harness for the panel's JUST-ADDED EVENT CARD (server flag ZOE_PANEL_EVENT_CARD): the renderer in js/touch-event-detail.js
 * (renderAddedCard) and the REAL EVCARD-BEGIN..EVCARD-END block of touch/home.html, run in a vm against a small DOM and a
 * recording server. Proves: what the card shows (Added, rows, the guessed mark, Remove / Done, no text input), that pushes carry
 * no words and the page fetches by id (an "open", a "changed" repainted at once with the row flashed, "removed" shown before it
 * closes), that a lost close is caught by the re-check and by a socket reconnect, that a late fetch never paints a closed card,
 * that a voice card ends when listening ends and a typed one when its seconds run out, that touch changes go to the server,
 * the executor's hand-off, and the 48 px floor. Invented words only.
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
const ITEM = (over) => Object.assign({ title: 'Quiz night', date: '2026-12-10', time: '16:00', duration: '', category: 'general',
    location: '', card: { card_id: 'c1', kind: 'event', guessed: ['category'], listening: true, window_ms: null } }, over || {});
function panel(server) {
    const modal = new El('div', { id: 'estModal', class: 'estmodal' });
    const stage = new El('div', { id: 'stage' });
    stage.appendChild(modal);
    const timers = [];
    const box = {
        sent: [], now: 1000000, EVD, RM: true,
        document: { getElementById: (id) => (id === 'estModal' ? modal : id === 'stage' ? stage : null), createElement: (t) => new El(t) },
        Date: { now: () => box.now },
        setTimeout: (fn, ms) => { const t = { fn, at: box.now + (ms || 0), on: true }; timers.push(t); return t; },
        clearTimeout: (t) => { if (t) t.on = false; },
        Promise, String, Object, Math, Number,
        _dt: { date: '2026-12-10', time: '16:00' },
        _dtInit(d, t) { box._dt = { date: d, time: t }; },
        _dtHtml: () => '<div class="dtp"><div class="dtg"><button type="button" data-s="d,1">▲</button><span class="dtv" data-v="d"></span><button type="button" data-s="d,-1">▼</button></div></div>',
        _dtWire(m) { m.querySelectorAll('.dtp button[data-s]').forEach((b) => { b.onclick = () => { if (b.getAttribute('data-s') === 'd,1') box._dt.date = '2026-12-11'; }; }); },
        _dtGet: () => ({ date: box._dt.date, time: box._dt.time }),
        evdLive: () => false, evdClose() {},
        estClose() { modal.classList.remove('on'); modal.innerHTML = ''; },
        window: {},
    };
    box.item = ITEM();
    box.runTimers = (ms) => {
        for (let left = ms; left >= 0; left -= 50) {
            box.now += Math.min(50, Math.max(left, 0));
            timers.filter((t) => t.on && t.at <= box.now).forEach((t) => { t.on = false; t.fn(); });
            if (left === 0) break;
        }
    };
    const answer = server || ((method, url, body) => {
        if (method === 'GET') return box.item ? { status: 'ok', state: 'open', data: box.item } : { status: 'ok', state: 'gone' };
        if (body && body.op === 'remove') return { status: 'removed', line: 'Okay, I have taken it off.' };
        return { status: 'ok', line: '' };
    });
    box.apiGet = (url) => { box.sent.push(['GET', url]); return Promise.resolve().then(() => answer('GET', url)); };
    box.apiJson = (method, url, body) => { box.sent.push([method, url, body === undefined ? undefined : JSON.parse(JSON.stringify(body))]); return Promise.resolve().then(() => answer(method, url, body)); };
    vm.createContext(box);
    vm.runInContext(block[0], box);
    box.modal = modal; box.stage = stage;
    box.card = box.window.__zoeItemCard;
    return box;
}
const settle = async () => { for (let i = 0; i < 8; i++) await new Promise((r) => setImmediate(r)); };
const OPEN = { panel_id: 'panel-test', op: 'open', card_id: 'c1', kind: 'event' };
function tapOn(box, el) { box.modal.onclick({ target: el }); }
const btnX = (box, x) => box.modal.querySelector('[data-x="' + x + '"]');
const gets = (b) => b.sent.filter((x) => x[0] === 'GET').length;
const posts = (b, op) => b.sent.filter((x) => x[0] === 'POST' && x[2] && x[2].op === op);

async function check(name, fn) {
    try { await fn(); checks++; console.log('ok  ' + name); } catch (e) { failures.push('FAIL ' + name + ': ' + (e && e.stack || e)); }
}

(async () => {
    // ── the renderer ──
    await check('the card shows the saved event: Added, title, day, time with length, category, where; Remove and Done', () => {
        const h = EVD.renderAddedCard({ title: 'Quiz night', date: '2026-12-10', time: '16:00', duration: '90', category: 'family', location: 'Sample hall' },
            { guessed: ['date'], now: new Date(2026, 11, 8), locale: 'en-GB' });
        const root = new El('div'); root.innerHTML = h;
        assert(/Added/.test(root.querySelector('.evnew').textContent));
        assert.strictEqual(root.querySelector('.evt').textContent.trim(), 'Quiz night');
        assert(/1 h|90|hour/i.test(root.textContent) && /Sample hall/.test(root.textContent) && /Family/.test(root.textContent));
        assert(root.querySelector('.evcrow[data-row="date"] .evchk') && !root.querySelector('.evcrow[data-row="time"] .evchk'));
        assert(root.querySelector('[data-x="remove"]') && root.querySelector('[data-x="close"]'));
        assert(!/<input|<select|<textarea/.test(h) && !/Add to calendar|Confirm/.test(h));
    });
    await check('the removed state says so and disables every control', () => {
        const root = new El('div');
        root.innerHTML = EVD.renderAddedCard({ title: 'Quiz night', date: '2026-12-10' }, { status: 'removed' });
        assert(/Removed/.test(root.textContent) && root.querySelector('[data-x="remove"]').disabled);
    });
    await check('server words are escaped', () => {
        const h = EVD.renderAddedCard({ title: '<img src=x>', date: '2026-12-10' }, {});
        assert(!/<img/.test(h) && /&lt;img/.test(h));
    });

    // ── pushes carry no words: everything is fetched by id ──
    await check('open: the card is fetched by id and drawn; the push itself carries no words', async () => {
        const b = panel();
        assert.strictEqual(b.card.push(OPEN), true);
        await settle();
        assert(b.sent.some((x) => x[0] === 'GET' && /item-card\?panel_id=panel-test&card_id=c1/.test(x[1])));
        assert.strictEqual(b.modal.querySelector('.evt').textContent.trim(), 'Quiz night');
        assert(/Added/.test(b.modal.querySelector('.evcstat').textContent));
    });
    await check('a spoken edit ("changed") is repainted AT ONCE from the server and the row flashes', async () => {
        const b = panel();
        b.card.push(OPEN); await settle();
        b.item = ITEM({ time: '17:00' });
        const before = gets(b);
        assert.strictEqual(b.card.push({ panel_id: 'panel-test', op: 'changed', card_id: 'c1', kind: 'event', fields: ['time'] }), true);
        await settle();                                           // no timer ran: the refetch is immediate, not the re-check
        assert.strictEqual(gets(b), before + 1);
        assert(/5:00|17:00/.test(b.modal.querySelector('.evcrow[data-row="time"]').textContent));
        assert(b.modal.querySelector('.evcrow[data-row="time"]').classList.contains('chg'));
        assert.strictEqual(b.card.push({ panel_id: 'panel-test', op: 'changed', card_id: 'c-other', kind: 'event', fields: ['time'] }), false);
    });
    await check('"removed" shows the Removed state first, then the card closes', async () => {
        const b = panel();
        b.card.push(OPEN); await settle();
        b.card.push({ panel_id: 'panel-test', op: 'removed', card_id: 'c1', kind: 'event' });
        assert(/Removed/.test(b.modal.textContent) && b.modal.querySelector('.evcard'));
        b.runTimers(1300);
        assert(!b.modal.querySelector('.evcard'));
    });
    await check('a LOST close: the re-check by id clears the card within seconds (and a reconnect re-checks at once)', async () => {
        const b = panel();
        b.card.push(OPEN); await settle();
        b.item = null;                                            // the server closed it (a forget); its close push never came
        b.runTimers(2100); await settle();
        assert(!b.modal.querySelector('.evcard'), 'the closed card stayed on screen');
        const c = panel();
        c.card.push(OPEN); await settle();
        c.item = null;
        c.card.recheck(); await settle();                          // the socket reconnected
        assert(!c.modal.querySelector('.evcard'));
    });
    await check('a fetch that returns after the card closed never paints it', async () => {
        let release;
        const b = panel((m) => (m === 'GET' ? new Promise((r) => { release = () => r({ status: 'ok', state: 'open', data: ITEM({ title: 'Forgotten words' }) }); }) : { status: 'ok' }));
        b.card.push(OPEN); await settle();
        b.card.push({ panel_id: 'panel-test', op: 'close', card_id: 'c1', kind: 'event' });
        release(); await settle();
        assert(!/Forgotten words/.test(b.modal.textContent));
    });

    // ── when it closes ──
    await check('a voice card stays while Zoe listens and ends when a follow-up window closes unanswered', async () => {
        const b = panel();
        b.card.push(OPEN); await settle();
        b.card.voice('done'); b.card.voice('listening');
        b.runTimers(5000); await settle();
        assert(b.modal.querySelector('.evcard'), 'closed while she was still listening');
        b.card.voice('transcript');                               // the person spoke: the turn runs
        b.runTimers(9000); await settle();
        assert(b.modal.querySelector('.evcard'));
        b.card.voice('done'); b.card.voice('listening');           // the next follow-up window ...
        b.runTimers(7100); await settle();                         // ... closes unanswered
        assert(!b.modal.querySelector('.evcard') && posts(b, 'close').length === 1);
    });
    await check('no follow-up window after the answer: the card ends a few seconds after Zoe is done', async () => {
        const b = panel();
        b.card.push(OPEN); await settle();
        b.card.voice('done');
        b.runTimers(3100); await settle();
        assert(!b.modal.querySelector('.evcard') && posts(b, 'close').length === 1);
    });
    await check('a listening card that carries a server deadline still ends a few seconds after Zoe is done', async () => {
        const b = panel();
        b.item = ITEM({ card: { card_id: 'c1', kind: 'event', guessed: [], listening: true, window_ms: 31000 } });
        b.card.push(OPEN); await settle();
        b.card.voice('done');
        b.runTimers(3100); await settle();
        assert(!b.modal.querySelector('.evcard') && posts(b, 'close').length === 1);
    });
    await check('a typed card (no voice session) ends when its seconds run out, whatever the voice events say', async () => {
        const b = panel();
        b.item = ITEM({ card: { card_id: 'c1', kind: 'event', guessed: [], listening: false, window_ms: 5000 } });
        b.card.push(OPEN); await settle();
        assert(/5 s/.test(b.modal.querySelector('.evcstat').textContent));
        b.card.voice('listening');
        b.runTimers(5100); await settle();
        assert(!b.modal.querySelector('.evcard'));
    });

    // ── touch ──
    await check('a touch change goes to the server by card id; Remove asks the server and shows Removed', async () => {
        const b = panel();
        b.card.push(OPEN); await settle();
        tapOn(b, btnX(b, 'cat')); tapOn(b, b.modal.querySelector('.evchip[data-cat="work"]')); await settle();
        assert.deepStrictEqual(posts(b, 'revise')[0][2], { op: 'revise', field: 'category', value: 'work', panel_id: 'panel-test', card_id: 'c1' });
        tapOn(b, btnX(b, 'remove')); await settle();
        assert(posts(b, 'remove').length === 1 && /Removed/.test(b.modal.textContent));
    });
    await check('a refused touch change (not theirs) says so and changes nothing', async () => {
        const b = panel((m, url, body) => { if (m === 'GET') return { status: 'ok', state: 'open', data: ITEM() }; throw new Error('auth'); });
        b.card.push(OPEN); await settle();
        tapOn(b, btnX(b, 'remove')); await settle();
        assert(/Only the person who added it/.test(b.modal.querySelector('.evcstat').textContent) && !/Removed/.test(b.modal.textContent));
    });
    await check('Done closes it and tells the server; the event stays', async () => {
        const b = panel();
        b.card.push(OPEN); await settle();
        tapOn(b, btnX(b, 'close')); await settle();
        assert(!b.modal.querySelector('.evcard') && posts(b, 'close').length === 1 && !posts(b, 'remove').length);
    });

    await check('a failed close is retried once, and one still owed is sent again on the next contact', async () => {
        let fail = 2;
        const b = panel((m, url, body) => {
            if (m === 'GET') return { status: 'ok', state: 'open', data: ITEM() };
            if (body && body.op === 'close' && fail > 0) { fail--; throw new Error('http 503'); }
            return { status: 'ok' };
        });
        b.card.push(OPEN); await settle();
        tapOn(b, btnX(b, 'close')); await settle();
        assert(!b.modal.querySelector('.evcard'), 'the card hides at once');
        assert.strictEqual(posts(b, 'close').length, 1);
        b.runTimers(1600); await settle();
        assert.strictEqual(posts(b, 'close').length, 2, 'retried once');
        b.runTimers(5000); await settle();
        assert.strictEqual(posts(b, 'close').length, 2, 'never more than once on its own');
        b.card.recheck(); await settle();                          // the next contact (a reconnect)
        assert.strictEqual(posts(b, 'close').length, 3);
        b.card.recheck(); await settle();
        assert.strictEqual(posts(b, 'close').length, 3, 'delivered: no longer owed');
    });
    // ── review round 2026-12-13 ──
    await check('rapid length taps are sent one at a time and the LAST tap is the last write', async () => {
        const waiting = [];
        const b = panel((m, url, body) => {
            if (m === 'GET') return { status: 'ok', state: 'open', data: ITEM() };
            if (body && body.op === 'revise') return new Promise((r) => waiting.push(() => r({ status: 'ok', line: '' })));
            return { status: 'ok' };
        });
        b.card.push(OPEN); await settle();
        tapOn(b, btnX(b, 'when')); await settle();
        tapOn(b, b.modal.querySelector('.evlen[data-min="60"]'));
        tapOn(b, b.modal.querySelector('.evlen[data-min="90"]'));
        tapOn(b, b.modal.querySelector('.evlen[data-min="120"]'));
        await settle();
        assert.strictEqual(posts(b, 'revise').length, 1, 'a second write went out before the first was answered');
        waiting.shift()(); await settle();
        assert.deepStrictEqual(posts(b, 'revise').map((p) => p[2].value), ['60', '120'], 'the newest waiting value is sent, once');
        waiting.shift()(); await settle();
        assert.strictEqual(posts(b, 'revise').length, 2);
    });
    await check('a read begun while a touch change was on its way never repaints over the acknowledged value', async () => {
        let ack = null, late = null, stored = '16:00';
        const b = panel((m, url, body) => {
            if (m === 'GET') {
                if (ack && !late) return new Promise((r) => { late = () => r({ status: 'ok', state: 'open', data: ITEM({ duration: '' }) }); });
                return { status: 'ok', state: 'open', data: ITEM({ duration: stored === '16:00' ? '' : '90' }) };
            }
            if (body && body.op === 'revise') return new Promise((r) => { ack = () => { stored = 'x'; r({ status: 'ok', line: '' }); }; });
            return { status: 'ok' };
        });
        b.card.push(OPEN); await settle();
        tapOn(b, btnX(b, 'when')); await settle();
        tapOn(b, b.modal.querySelector('.evlen[data-min="90"]')); await settle();
        b.runTimers(2100); await settle();                          // the re-check starts a read while the change is unanswered
        assert(late, 'no read was begun during the change');
        ack(); await settle();                                      // the change is acknowledged ...
        late(); await settle();                                     // ... and the older read answers after it
        assert(b.modal.querySelector('.evlen[data-min="90"]').classList.contains('on'), 'the acknowledged length was painted over by an older read');
    });
    await check('a poll begun before a spoken change never repaints over that change\'s own refresh', async () => {
        let slow = null, n = 0;
        const b = panel((m) => {
            if (m !== 'GET') return { status: 'ok' };
            n++;
            if (n === 2) return new Promise((r) => { slow = () => r({ status: 'ok', state: 'open', data: ITEM() }); });      // the poll: 16:00
            return { status: 'ok', state: 'open', data: ITEM(n >= 3 ? { time: '18:00' } : {}) };
        });
        b.card.push(OPEN); await settle();
        b.runTimers(2100); await settle();                          // the re-check begins a read (held back)
        assert(slow, 'no poll was begun');
        b.card.push({ panel_id: 'panel-test', op: 'changed', card_id: 'c1', kind: 'event', fields: ['time'] }); await settle();
        assert(/6:00|18:00|6 PM/i.test(b.modal.textContent), 'the spoken change was not painted');
        const shown = b.modal.textContent;
        slow(); await settle();                                     // the older poll answers last
        assert.strictEqual(b.modal.textContent, shown, 'the older poll repainted over the spoken change');
    });
    await check('a re-read that FAILS takes the words off the screen until a read succeeds again', async () => {
        let mode = 'ok';
        const b = panel((m) => {
            if (m !== 'GET') return { status: 'ok' };
            if (mode === 'down') return Promise.reject(new Error('500'));
            return { status: 'ok', state: 'open', data: ITEM() };
        });
        b.card.push(OPEN); await settle();
        assert(/Quiz night/.test(b.modal.textContent));
        mode = 'down';
        b.runTimers(2100); await settle();
        assert(b.modal.querySelector('.evcard') && !/Quiz night/.test(b.modal.textContent), 'the last-drawn words stayed after a failed read');
        mode = 'ok';
        b.runTimers(2100); await settle();
        assert(/Quiz night/.test(b.modal.textContent), 'a successful read did not repaint');
    });
    await check('Done while changes are still on their way waits for them: the last value is written BEFORE the close', async () => {
        const waiting = [];
        const b = panel((m, url, body) => {
            if (m === 'GET') return { status: 'ok', state: 'open', data: ITEM() };
            if (body && body.op === 'revise') return new Promise((r) => waiting.push(() => r({ status: 'ok', line: '' })));
            return { status: 'ok' };
        });
        b.card.push(OPEN); await settle();
        tapOn(b, btnX(b, 'when')); await settle();
        tapOn(b, b.modal.querySelector('.evlen[data-min="60"]'));
        tapOn(b, b.modal.querySelector('.evlen[data-min="90"]'));
        tapOn(b, btnX(b, 'close')); await settle();
        assert(!posts(b, 'close').length && b.modal.querySelector('.evcard'), 'closed over a change still on its way');
        waiting.shift()(); await settle(); b.runTimers(200); await settle();
        assert(!posts(b, 'close').length, 'closed before the queued change was sent and answered');
        waiting.shift()(); await settle(); b.runTimers(200); await settle();
        const order = b.sent.filter((x) => x[0] === 'POST').map((x) => x[2].op + ':' + (x[2].value || ''));
        assert.deepStrictEqual(order, ['revise:60', 'revise:90', 'close:']);
        assert(!b.modal.querySelector('.evcard'));
    });
    await check('Done over a change that never lands says so before the card goes', async () => {
        const b = panel((m, url, body) => {
            if (m === 'GET') return { status: 'ok', state: 'open', data: ITEM() };
            if (body && body.op === 'revise') return new Promise(() => {});
            return { status: 'ok' };
        });
        b.card.push(OPEN); await settle();
        tapOn(b, btnX(b, 'when')); await settle();
        tapOn(b, b.modal.querySelector('.evlen[data-min="60"]'));
        tapOn(b, btnX(b, 'close')); await settle();
        b.runTimers(4300); await settle();
        assert(/didn.t reach Zoe/.test(b.modal.textContent) && !posts(b, 'close').length, 'the lost change was dropped silently');
        b.runTimers(3100); await settle();
        assert(!b.modal.querySelector('.evcard') && posts(b, 'close').length === 1);
    });
    await check('a read that FAILED (unavailable) keeps the card and the re-check asks again', async () => {
        let down = false;
        const b = panel((m) => (m === 'GET' ? (down ? { status: 'ok', state: 'unavailable' } : { status: 'ok', state: 'open', data: ITEM() }) : { status: 'ok' }));
        b.card.push(OPEN); await settle();
        down = true;                                              // the store cannot be read for a moment
        b.runTimers(2100); await settle();
        assert(b.modal.querySelector('.evcard'), 'a failed read hid the card');
        down = false;
        const before = gets(b);
        b.runTimers(2100); await settle();
        assert(b.modal.querySelector('.evcard') && gets(b) > before, 'the re-check stopped after a failed read');
    });
    await check('a snapshot read before a newer touch change never paints the older value', async () => {
        let release = null, n = 0;
        const b = panel((m, url, body) => {
            if (m === 'GET') {
                n++;
                if (n === 2) return new Promise((r) => { release = () => r({ status: 'ok', state: 'open', data: ITEM({ time: '17:00' }) }); });
                return { status: 'ok', state: 'open', data: ITEM() };
            }
            return { status: 'ok', line: '' };
        });
        b.card.push(OPEN); await settle();
        b.card.push({ panel_id: 'panel-test', op: 'changed', card_id: 'c1', kind: 'event', fields: ['time'] }); await settle();
        tapOn(b, btnX(b, 'when')); await settle();
        tapOn(b, b.modal.querySelector('.evlen[data-min="90"]')); await settle();
        release(); await settle();                                // the spoken change's read, taken before the tap, lands last
        assert(b.modal.querySelector('.evlen[data-min="90"]').classList.contains('on'), 'the older snapshot undid the tap');
    });
    await check('after a spoken time change the steppers follow it, and stepping the day sends only the day', async () => {
        const b = panel();
        b.card.push(OPEN); await settle();
        tapOn(b, btnX(b, 'when')); await settle();                // the editor opens at 16:00
        b.item = ITEM({ time: '17:00' });
        b.card.push({ panel_id: 'panel-test', op: 'changed', card_id: 'c1', kind: 'event', fields: ['time'] }); await settle();
        b.modal.querySelector('.dtp button[data-s="d,1"]').click(); await settle();
        const sent = posts(b, 'revise').map((p) => [p[2].field, p[2].value]);
        assert.deepStrictEqual(sent, [['date', '2026-12-11']], 'sent ' + JSON.stringify(sent));
    });
    await check('a session change drops the card: a late answer or push about it paints nothing', async () => {
        let release = null;
        const b = panel((m, url, body) => {
            if (m === 'GET') return { status: 'ok', state: 'open', data: ITEM() };
            if (body && body.op === 'remove') return new Promise((r) => { release = () => r({ status: 'removed', line: '' }); });
            return { status: 'ok' };
        });
        b.card.push(OPEN); await settle();
        tapOn(b, btnX(b, 'remove')); await settle();
        b.card.drop(); b.modal.innerHTML = ''; b.modal.classList.remove('on');      // clearPrivate: drop, then estClose
        release(); await settle();
        b.card.push({ panel_id: 'panel-test', op: 'changed', card_id: 'c1', kind: 'event', fields: ['time'] }); await settle();
        b.runTimers(5000); await settle();
        assert(!b.modal.querySelector('.evcard') && !/Quiz night/.test(b.modal.textContent));
        const cp = /function clearPrivate\(\)\{[\s\S]*?estClose\(\);/.exec(HOME);
        assert(cp && /__zoeItemCard\.drop\(\)/.test(cp[0]), 'clearPrivate does not drop the card');
    });
    await check('a newer card is never displaced by the older card\'s late read', async () => {
        const rel = {};
        const data = (cid) => ({ status: 'ok', state: 'open', data: ITEM({ title: cid === 'c1' ? 'Old one' : 'New one',
            card: { card_id: cid, kind: 'event', guessed: [], listening: true, window_ms: null } }) });
        const b = panel((m, url) => {
            if (m !== 'GET') return { status: 'ok' };
            const cid = /card_id=(\w+)/.exec(url)[1];
            if (rel[cid]) return data(cid);
            return new Promise((r) => { rel[cid] = () => r(data(cid)); });
        });
        b.card.push(OPEN);
        b.card.push(Object.assign({}, OPEN, { card_id: 'c2' }));
        await settle();
        rel.c1(); await settle();
        rel.c2(); await settle();
        assert.strictEqual(b.modal.querySelector('.evt').textContent.trim(), 'New one');
    });
    await check('every card control is at least 48 px tall in the stylesheet', () => {
        const css = HOME.split('\n').filter((l) => /^\s*\.evcard\b[^{]*(?:button|\.evbtn|\.evlen|\.evchip|\.evsm)\s*\{/.test(l));
        assert(css.length >= 3, 'card control rules not found');
        css.forEach((l) => {
            const h = /(?:min-height|height):(\d+)px/.exec(l);
            assert(h && +h[1] >= 48, 'under 48 px: ' + l.trim());
        });
    });
    await check('the executor hands panel_item_card to the estate and re-checks on reconnect', () => {
        assert(/'panel_item_card'/.test(EXEC) && /window\.__zoeItemCard\.push\(payload\)/.test(EXEC));
        assert(/window\.__zoeItemCard\.recheck\(\)/.test(EXEC));
        assert(/__zoeItemCard\.voice\('listening'\)/.test(HOME) && /__zoeItemCard\.voice\('done'\)/.test(HOME));
    });

    console.log(`\n${checks} checks passed, ${failures.length} failed`);
    if (failures.length) { failures.forEach((f) => console.error(f)); process.exit(1); }
})();
