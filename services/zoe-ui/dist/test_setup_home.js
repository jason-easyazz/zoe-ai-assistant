#!/usr/bin/env node
/**
 * Behavioural harness for the phone's Rooms & devices page (setup-home.html + js/setup-home.js). Runs the REAL module (or
 * $SETUP_HOME_SRC, for negative controls) against a DOM shim that refuses innerHTML and a fake server; changes and taps run
 * the real handlers, so each check proves the request the page sends and that it redraws from the server's answer.
 * Invented rooms and devices only. Run: node services/zoe-ui/dist/test_setup_home.js
 */
'use strict';

const assert = require('assert');
const fs = require('fs');
const path = require('path');
const vm = require('vm');

const DIST = __dirname;
const SRC = process.env.SETUP_HOME_SRC || path.join(DIST, 'js', 'setup-home.js');
let checks = 0;
const failures = [];

class Node {
    constructor(tag) { this.tagName = String(tag).toUpperCase(); this.children = []; this.parentNode = null; this.attrs = {};
        this.listeners = {}; this._text = ''; this.className = ''; this.disabled = false; this.value = undefined; this.selected = false; }
    get firstChild() { return this.children[0] || null; }
    appendChild(c) { c.parentNode = this; this.children.push(c); return c; }
    removeChild(c) { this.children.splice(this.children.indexOf(c), 1); c.parentNode = null; return c; }
    setAttribute(k, v) { this.attrs[k] = String(v); }
    getAttribute(k) { return this.attrs[k]; }
    addEventListener(t, fn) { (this.listeners[t] = this.listeners[t] || []).push(fn); }
    set textContent(v) { this.children = []; this._text = String(v); }
    get textContent() { return this._text + this.children.map(c => c.textContent).join(''); }
    set innerHTML(v) { throw new Error('innerHTML assigned: ' + String(v).slice(0, 60)); }
    get innerHTML() { throw new Error('innerHTML read'); }
    async fire(type) { for (const fn of this.listeners[type] || []) await fn({ target: this }); }
    async click() { if (!this.disabled) await this.fire('click'); }
    async pick(v) { if (this.disabled) return; this.value = v; await this.fire('change'); }
    all(pred, out = []) { if (pred(this)) out.push(this); this.children.forEach(c => c.all(pred, out)); return out; }
}

const HOSTILE = '<img src=x onerror="window.__pwned=1">';
function world(over) {
    return Object.assign({
        rooms: [{ id: 'r-bed', name: 'Bedroom' }, { id: 'r-kit', name: 'Kitchen' }],
        kinds: ['light', 'fan', 'plug', 'heating', 'media', 'cover', 'lock', 'other'],
        ha_available: true, can_edit: true, viewer_full: true, enforced: true,
        devices: [
            { entity_id: 'light.bed_lamp', name: 'Bed lamp', available: true, room_id: 'r-bed', room_name: 'Bedroom', kind: 'light', who: 'everyone', kind_fixed: true, kind_choices: ['light'], who_choices: ['everyone', 'household', 'adults'], who_default: 'everyone' },
            { entity_id: 'switch.bed_wall', name: HOSTILE, available: true, room_id: 'r-bed', room_name: 'Bedroom', kind: 'other', who: 'adults', kind_fixed: false, kind_choices: ['light', 'fan', 'plug', 'heating', 'media', 'cover', 'lock', 'other'], who_choices: ['everyone', 'household', 'adults'], who_default: 'adults' },
            { entity_id: 'lock.front_door', name: 'Front door', available: true, room_id: null, room_name: null, kind: 'lock', who: 'adults', kind_fixed: true, kind_choices: ['lock'], who_choices: ['adults'], who_default: 'adults' },
            { entity_id: 'media_player.lounge', name: 'Lounge speaker', available: false, room_id: null, room_name: null, kind: 'media', who: 'adults', kind_fixed: true, kind_choices: ['media'], who_choices: ['everyone', 'household', 'adults'], who_default: 'adults' },
        ],
    }, over || {});
}

function setup(over, answer) {
    const ids = {};
    for (const id of ['homeDevices', 'homeNote', 'homeToast']) ids[id] = new Node('div');
    const doc = { ids, createElement: (t) => new Node(t), getElementById: (id) => ids[id] || null };
    const sent = [];
    let state = world(over);
    const win = {
        setTimeout: () => 0,
        fetch: async (url, opts) => {
            sent.push({ url, method: opts.method, body: opts.body ? JSON.parse(opts.body) : undefined });
            if (opts.method === 'GET') return { ok: true, status: 200, json: async () => state };
            const out = answer ? answer(state, url, JSON.parse(opts.body)) : { status: 200, body: state };
            if (out.status === 200) state = out.body;
            return { ok: out.status === 200, status: out.status, json: async () => out.body };
        },
    };
    vm.runInNewContext(fs.readFileSync(SRC, 'utf8'), { window: win, globalThis: win, JSON, Object, Number, String, encodeURIComponent });
    return { doc, win, sent };
}

async function check(name, fn) {
    try { await fn(); checks++; } catch (e) { failures.push(name + ': ' + e.message); }
}

const card = (doc, id) => doc.ids.homeDevices.all(x => x.getAttribute('data-entity') === id)[0];
const selects = (n) => n.all(x => x.tagName === 'SELECT');
const whoButtons = (n) => n.all(x => x.tagName === 'BUTTON' && x.getAttribute('data-who'));

(async () => {
    await check('lists every device under its room with name, room, kind and who; server text is text, never markup', async () => {
        const { doc, win, sent } = setup();
        await win.ZoeSetupHome.init(doc);
        assert.deepStrictEqual(sent, [{ url: '/api/rooms/devices', method: 'GET', body: undefined }]);
        const text = doc.ids.homeDevices.textContent;
        assert(text.includes('Bedroom') && text.includes('No room yet') && text.includes('Bed lamp') && text.includes(HOSTILE));
        assert(!win.__pwned);
        assert.strictEqual(doc.ids.homeDevices.all(x => x.getAttribute('data-entity')).length, 4);
        const [room, kind] = selects(card(doc, 'light.bed_lamp'));
        assert.strictEqual(room.value, 'r-bed');
        assert.strictEqual(kind.value, 'light');
        assert.deepStrictEqual(kind.children.map(o => o.value), ['light'], 'a lamp is a light: no other kind is offered');
        assert(kind.disabled, 'and its kind cannot be changed');
        assert.deepStrictEqual(selects(card(doc, 'switch.bed_wall'))[1].children.map(o => o.value), world().kinds, 'a switch may be any kind');
        const [everyone, household, adults] = whoButtons(card(doc, 'light.bed_lamp'));
        assert(everyone.className.includes('on') && !adults.className.includes('on') && !everyone.disabled && !household.disabled && !adults.disabled);
        assert.strictEqual(everyone.textContent, 'Everyone, guests too (default)');
        assert.strictEqual(household.textContent, 'The family (children too)');
        assert.strictEqual(adults.textContent, 'Adults only');
        assert.strictEqual(whoButtons(card(doc, 'lock.front_door'))[2].textContent, 'Adults only (default)');
        assert(!/two levels|restricted/i.test(doc.ids.homeDevices.textContent + fs.readFileSync(path.join(DIST, 'setup-home.html'), 'utf8')));
        assert(card(doc, 'media_player.lounge').textContent.includes('not reachable right now'));
    });
    await check('picking who sends ONLY that field for that device, and the page redraws from the answer', async () => {
        const { doc, win, sent } = setup(null, (state, url, body) => {
            const next = world(); next.devices[0].who = body.who; return { status: 200, body: next };
        });
        await win.ZoeSetupHome.init(doc);
        await whoButtons(card(doc, 'light.bed_lamp'))[2].click();
        const put = sent.find(s => s.method === 'PUT');
        assert.strictEqual(put.url, '/api/rooms/devices/light.bed_lamp');
        assert.deepStrictEqual(put.body, { who: 'adults' });
        const [everyone, household, adults] = whoButtons(card(doc, 'light.bed_lamp'));
        assert(adults.className.includes('on') && !everyone.className.includes('on'));
        assert.strictEqual(doc.ids.homeToast.textContent, 'Saved');
    });
    await check('picking a kind and a room each send only that field; "No room yet" sends null', async () => {
        const { doc, win, sent } = setup();
        await win.ZoeSetupHome.init(doc);
        await selects(card(doc, 'switch.bed_wall'))[1].pick('light');
        await selects(card(doc, 'switch.bed_wall'))[0].pick('r-kit');
        await selects(card(doc, 'switch.bed_wall'))[0].pick('');
        const puts = sent.filter(s => s.method === 'PUT');
        assert.deepStrictEqual(puts.map(p => p.body), [{ kind: 'light' }, { room_id: 'r-kit' }, { room_id: null }]);
        assert(puts.every(p => p.url === '/api/rooms/devices/switch.bed_wall'));
    });
    await check('a lock is always adults: its kind and its Everyone and Family buttons cannot be used, and it says why', async () => {
        const { doc, win, sent } = setup();
        await win.ZoeSetupHome.init(doc);
        const lock = card(doc, 'lock.front_door');
        const [everyone, household, adults] = whoButtons(lock);
        assert(everyone.disabled && household.disabled && adults.className.includes('on'));
        assert(selects(lock)[1].disabled, 'kind is fixed');
        await everyone.click();
        await selects(lock)[1].pick('light');
        assert.strictEqual(sent.filter(s => s.method === 'PUT').length, 0);
        assert(lock.textContent.includes('always for adults only'));
        assert(!whoButtons(card(doc, 'switch.bed_wall'))[0].disabled && !whoButtons(card(doc, 'switch.bed_wall'))[1].disabled);
        assert(card(doc, 'media_player.lounge').textContent.includes('Anyone can always pause it or turn it down'));
    });
    await check('someone who is not a signed-in adult can look but change nothing', async () => {
        const { doc, win, sent } = setup({ can_edit: false });
        await win.ZoeSetupHome.init(doc);
        assert(doc.ids.homeNote.textContent.includes('Only a signed-in adult can change these'));
        const controls = doc.ids.homeDevices.all(x => x.tagName === 'SELECT' || x.tagName === 'BUTTON');
        assert(controls.length >= 16 && controls.every(c => c.disabled));
        await whoButtons(card(doc, 'light.bed_lamp'))[2].click();
        await selects(card(doc, 'light.bed_lamp'))[1].pick('fan');
        await whoButtons(card(doc, 'light.bed_lamp'))[2].fire('click');      // even an event a disabled control should never get
        assert.strictEqual(sent.filter(s => s.method === 'PUT').length, 0);
    });
    await check('a refused change says the server\'s sentence, never "Saved", and shows what the server last said', async () => {
        const { doc, win } = setup(null, () => ({ status: 403, body: { detail: 'Only a signed-in adult can change who may use a device' } }));
        await win.ZoeSetupHome.init(doc);
        await whoButtons(card(doc, 'light.bed_lamp'))[2].click();
        assert.strictEqual(doc.ids.homeToast.textContent, 'Only a signed-in adult can change who may use a device');
        const [everyone, household, adults] = whoButtons(card(doc, 'light.bed_lamp'));
        assert(everyone.className.includes('on') && !adults.className.includes('on'));
    });
    await check('an adult renames a room on the phone: ONE PUT with just the name, then the page re-reads the server', async () => {
        const { doc, win, sent } = setup();
        await win.ZoeSetupHome.init(doc);
        const row = doc.ids.homeDevices.all(x => x.getAttribute('data-room') === 'r-bed')[0];
        const box = row.all(x => x.tagName === 'INPUT')[0], btn = row.all(x => x.tagName === 'BUTTON')[0];
        assert.strictEqual(box.value, 'Bedroom');
        box.value = '  Spare room ';
        await btn.click();
        const puts = sent.filter(s => s.method === 'PUT');
        assert.deepStrictEqual(puts, [{ url: '/api/rooms/r-bed', method: 'PUT', body: { name: 'Spare room' } }]);
        assert.strictEqual(sent[sent.length - 1].url, '/api/rooms/devices', 'redrawn from a fresh read');
        const ro = setup({ can_edit: false });
        await ro.win.ZoeSetupHome.init(ro.doc);
        const r2 = ro.doc.ids.homeDevices.all(x => x.getAttribute('data-room') === 'r-bed')[0];
        assert(r2.all(x => x.tagName === 'INPUT' || x.tagName === 'BUTTON').every(c => c.disabled));
        r2.all(x => x.tagName === 'INPUT')[0].value = 'Spare room';
        await r2.all(x => x.tagName === 'BUTTON')[0].fire('click');      // even an event a disabled control should never get
        assert.strictEqual(ro.sent.filter(s => s.method === 'PUT').length, 0, 'a viewer renames nothing');
    });
    await check('it says so plainly when the two levels are not switched on yet', async () => {
        const off = setup({ enforced: false });
        await off.win.ZoeSetupHome.init(off.doc);
        assert(off.doc.ids.homeNote.textContent.includes('Not switched on yet'));
        const on = setup();
        await on.win.ZoeSetupHome.init(on.doc);
        assert(!on.doc.ids.homeNote.textContent.includes('Not switched on yet'));
    });
    await check('the page is a phone page behind sign-in, with no touch link and no inline handler', async () => {
        const html = fs.readFileSync(path.join(DIST, 'setup-home.html'), 'utf8');
        assert(html.includes('<script src="/js/auth.js"></script>') && html.includes('/js/setup-home.js?v='));
        assert(html.includes('name="viewport"') && !/touch\//.test(html) && !/\son[a-z]+=/i.test(html));
        assert(!/\.innerHTML\s*=|\son[a-z]+=|touch\//.test(fs.readFileSync(SRC, 'utf8')));
        const auth = fs.readFileSync(path.join(DIST, 'js', 'auth.js'), 'utf8');
        const pub = auth.slice(auth.indexOf('DESKTOP_PUBLIC_PATHS'), auth.indexOf('function desktopAuthGate'));
        assert(!pub.includes('setup-home'), 'the page must stay behind the sign-in gate');
    });
    await check('the panel has the same set-up in its own tree: picks only, one field per write, the server decides who may', async () => {
        const panel = fs.readFileSync(path.join(DIST, 'touch', 'home.html'), 'utf8');
        const block = panel.slice(panel.indexOf('// ── Devices: which room, what it is, who may use it'), panel.indexOf('function _rmSave('));
        assert(block.length > 2500, 'the panel devices block');
        assert(!/<input|<textarea|contenteditable/i.test(block), 'no keyboard on the panel: every control is a pick');
        assert(!/setup-home\.js|ZoeSetupHome/.test(panel), 'touch is touch: the phone page\'s script is not loaded into the estate');
        assert(panel.includes("m.querySelector('[data-x=\"setup\"]').onclick=_dvList;") && panel.includes('>Set up devices</button>'));
        assert(block.includes("apiGet('/api/rooms/devices')"));
        assert(block.includes("apiJson('PUT','/api/rooms/devices/'+encodeURIComponent(eid),change)"), 'the same API as the phone page');
        assert(block.includes("change[f]=(f==='room_id'&&v==='')?null:v;") && block.includes('var f=h.getAttribute(\'data-f\'),v=b.getAttribute(\'data-v\'),change={};'),
            'one field per write');
        assert(block.includes('_dvBusy=false;_devs=out;_rooms=null;if(still())_dvOne(eid);'), 'redrawn from the server\'s answer (only while that screen still shows)');
        // who may change it is the SERVER's word, drawn, never decided here: read-only controls and the server's one line
        assert(block.includes('var ok=!!_devs.can_edit;') && block.includes("((ok&&o[2]!==false)?'':' disabled')"));
        assert(block.includes("esc(_devs.needs_adult||'Sign in to change these.')"));
        assert(block.includes("if(!b||b.disabled||b.classList.contains('on')||_dvBusy)return;"), 'a disabled pick sends nothing');
        assert(block.includes("[k,DV_KINDS[k]||k,!d.kind_fixed]") && block.includes("(d.who_choices||[]).indexOf(w)>=0]"), 'a lock cannot be renamed or opened');
        assert(block.includes("var kinds=(d.kind_choices||[d.kind]).map("), 'only the kinds the door can read this device as');
        assert(block.includes("_dvLoad(function(){") && block.includes('var locked=!_devs||!_devs.can_edit;'), 'a refused write reloads what the server says now');
        assert(!/voice_session|full_adult|is_adult|role\s*===/.test(block), 'the panel never works out who is looking');
        // the phone stays the second way in; the small mark is only for a restricted viewer while the levels are on
        assert(block.includes("phoneQrHtml('/setup-home.html'") && block.includes('Use my phone'));
        assert(panel.includes('class="padults"') && /_devWho\.enforced&&!_devWho\.full&&_devWho\.who\[eid\]==='adults'/.test(panel));
        const labels = (src) => (src.match(/light:\s*'Light'[\s\S]*?other:\s*'Something else'/) || [''])[0].replace(/\s+/g, '');
        assert(labels(block) && labels(block) === labels(fs.readFileSync(SRC, 'utf8')), 'the two interfaces call the kinds the same');
    });

    await check('a server that never answers: the page stops waiting after its deadline and says so; nothing hangs', async () => {
        // Review 1 December (F4). Control run: ``no_deadline`` (``deadline`` returning the fetch as it is) -> the load never
        // settles, the race below takes "hung", and this check fails.
        const timers = [], aborted = [];
        const doc = { ids: {}, createElement: (t) => new Node(t), getElementById: (id) => doc.ids[id] || null };
        for (const id of ['homeDevices', 'homeNote', 'homeToast']) doc.ids[id] = new Node('div');
        let hang = true, sent = 0;
        const win = {
            setTimeout: (fn, ms) => { timers.push({ fn, ms }); return timers.length; }, clearTimeout: () => {},
            AbortController: class { constructor() { this.signal = {}; } abort() { aborted.push(true); } },
            fetch: (url, opts) => { sent++; return hang ? new Promise(() => {}) : Promise.resolve({ ok: true, status: 200, json: async () => world() }); },
        };
        vm.runInNewContext(fs.readFileSync(SRC, 'utf8'), { window: win, globalThis: win, JSON, Object, Number, String, encodeURIComponent, Promise });
        assert.strictEqual(win.ZoeSetupHome.DEADLINE_MS, 10000);
        const loading = win.ZoeSetupHome.init(doc);
        await new Promise(r => setImmediate(r));
        const deadline = timers.find(t => t.ms === 10000);
        assert(deadline, 'the load has a 10 s deadline');
        deadline.fn();
        const out = await Promise.race([loading.then(() => 'settled'), new Promise(r => setTimeout(() => r('hung'), 200))]);
        assert.strictEqual(out, 'settled');
        assert(doc.ids.homeDevices.textContent.includes('Zoe took too long to answer'), doc.ids.homeDevices.textContent);
        assert.strictEqual(aborted.length, 1, 'the request itself is aborted');
        hang = false;                                    // the server is back: a fresh load draws the devices
        await win.ZoeSetupHome.init(doc);
        assert(doc.ids.homeDevices.textContent.includes('Bed lamp'));
        hang = true;                                     // a save that never comes back: busy is released, the toast says so
        timers.length = 0;
        const saving = whoButtons(card(doc, 'light.bed_lamp'))[2].click();
        await new Promise(r => setImmediate(r));
        timers.find(t => t.ms === 10000).fn();
        await saving;
        assert(doc.ids.homeToast.textContent.includes('Zoe took too long to answer'));
        hang = false;
        const before = sent;
        await whoButtons(card(doc, 'light.bed_lamp'))[2].click();
        assert.strictEqual(sent, before + 1, 'the next save is sent: nothing was left busy');
        // a save that SUCCEEDS but whose reply cannot be read: the controls stay (the last good screen) and it says to reload
        win.fetch = () => Promise.resolve({ ok: true, status: 200, json: async () => { throw new Error('cut'); } });
        await whoButtons(card(doc, 'light.bed_lamp'))[1].click();
        assert(doc.ids.homeDevices.textContent.includes('Bed lamp'), 'the devices are still drawn');
        assert(doc.ids.homeToast.textContent.includes('Reload'), doc.ids.homeToast.textContent);
    });

    if (failures.length) {
        console.error(failures.join('\n'));
        console.error(failures.length + ' failed, ' + checks + ' checks passed');
        process.exit(1);
    }
    console.log(checks + ' checks passed');
})();
