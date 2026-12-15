/**
 * Rooms & devices, on the phone (setup-home.html; reached by the QR on the panel's Rooms screen).
 * Global `ZoeSetupHome` ({ init, KIND_LABELS }). Loaded AFTER js/auth.js, so `fetch` carries the member's session.
 *
 * Each room's name (rename it: the one typed thing, so it is here and not on the panel). For every device: its name, the room it is in (pick), what it IS (pick) and WHO may use it (Everyone, guests too / The family / Adults only; the
 * kind's own default is marked "(default)": this is the device's default, and a later setting per person can sit in front of it).
 * GET /api/rooms/devices draws it; each change is ONE `PUT /api/rooms/devices/<entity id>` with just that field, and the page
 * redraws from what the server answered (never from what was tapped). Only a signed-in adult may change anything
 * (`can_edit`); the server decides which choices a device has (`who_choices`, `kind_fixed`). Text is set with textContent only.
 */
(function (root) {
    'use strict';

    var KIND_LABELS = {
        light: 'Light', fan: 'Fan', plug: 'Plug or appliance', heating: 'Heating or cooling', media: 'Speaker or TV',
        cover: 'Door, garage or blind', lock: 'Lock or alarm', other: 'Something else'
    };
    var NO_ROOM = '';

    function el(doc, tag, cls, text) {
        var n = doc.createElement(tag);
        if (cls) n.className = cls;
        if (text !== undefined && text !== null) n.textContent = String(text);
        return n;
    }
    function clear(n) { while (n.firstChild) n.removeChild(n.firstChild); }

    //: every request has a deadline: a server that accepts the connection and never answers must not leave the page saying
    //: "Loading" or a save hanging (the busy flag) for ever. The fetch is aborted AND the wait is raced, so a browser with no
    //: AbortController still stops waiting.
    var DEADLINE_MS = 10000;

    function deadline(promise, ctl) {
        var timer;
        var late = new Promise(function (_ok, fail) {
            timer = root.setTimeout(function () {
                if (ctl) { try { ctl.abort(); } catch (_e) { /* already settled */ } }
                // the server may have saved it before the answer was lost: say so, never "nothing was changed"
                var slow = new Error('Zoe took too long to answer. Reload to check whether it changed.');
                slow.status = 0;
                fail(slow);
            }, DEADLINE_MS);
        });
        return Promise.race([promise, late]).finally(function () { if (root.clearTimeout) root.clearTimeout(timer); });
    }

    async function api(method, path, body) {
        var opts = { method: method, headers: {} };
        if (body !== undefined) { opts.headers['Content-Type'] = 'application/json'; opts.body = JSON.stringify(body); }
        var ctl = typeof root.AbortController === 'function' ? new root.AbortController() : null;
        if (ctl) opts.signal = ctl.signal;
        var res;
        try { res = await deadline(root.fetch(path, opts), ctl); } catch (e) {
            if (e && e.status === 0 && /too long/.test(e.message)) throw e;
            var off = new Error('Could not reach Zoe.'); off.status = 0; throw off;
        }
        var data = null, unread = false;
        try { data = await deadline(res.json(), ctl); } catch (_e) { data = null; unread = true; }
        if (res.ok && (unread || data === null || typeof data !== 'object')) {
            // a success whose answer could not be read: never hand null back as the new screen (it would wipe the page);
            // the caller keeps the last good screen and says to reload
            var lost = new Error('Zoe answered but the reply was lost. Reload to see the current settings.');
            lost.status = 0;
            throw lost;
        }
        if (!res.ok) {
            var err = new Error((data && (data.line || data.detail || data.error)) || ('Something went wrong (' + res.status + ').'));
            err.status = res.status;
            throw err;
        }
        return data;
    }

    function whyNot(d) {
        if (d.kind === 'cover' || d.kind === 'lock') return 'A lock, a door or a cover is always for adults only.';
        if (d.kind === 'media') return 'Anyone can always pause it or turn it down.';
        return '';
    }

    function init(doc) {
        var host = doc.getElementById('homeDevices'), note = doc.getElementById('homeNote'), toastEl = doc.getElementById('homeToast');
        var state = null, busy = false;

        function toast(msg) { if (toastEl) { toastEl.textContent = msg; toastEl.className = 'toast on'; root.setTimeout(function () { toastEl.className = 'toast'; }, 2400); } }

        async function save(d, change) {
            if (busy || !state || !state.can_edit) return;
            busy = true;
            try {
                var out = await api('PUT', '/api/rooms/devices/' + encodeURIComponent(d.entity_id), change);
                state = out;
                draw();
                toast('Saved');
            } catch (e) {
                draw();                                         // back to what the server last said, never what was tapped
                toast(e.message || 'Not saved');
            } finally { busy = false; }
        }

        function picker(labelText, options, value, enabled, onPick) {
            var row = el(doc, 'label', 'row');
            row.appendChild(el(doc, 'span', 'lab', labelText));
            var sel = el(doc, 'select', 'pick');
            options.forEach(function (o) {
                var opt = el(doc, 'option', '', o[1]);
                opt.value = o[0];
                if (o[0] === value) opt.selected = true;
                sel.appendChild(opt);
            });
            sel.value = value;
            sel.disabled = !enabled;
            sel.addEventListener('change', function () { return onPick(sel.value); });
            row.appendChild(sel);
            return row;
        }

        function card(d) {
            var c = el(doc, 'section', 'dev');
            c.setAttribute('data-entity', d.entity_id);
            c.appendChild(el(doc, 'h3', '', d.name || d.entity_id));
            c.appendChild(el(doc, 'div', 'meta', d.entity_id + (d.available === false ? ' · not reachable right now' : '')));
            var edit = !!state.can_edit;
            var rooms = [[NO_ROOM, 'No room yet']].concat((state.rooms || []).map(function (r) { return [r.id, r.name]; }));
            c.appendChild(picker('Room', rooms, d.room_id || NO_ROOM, edit, function (v) { return save(d, { room_id: v === NO_ROOM ? null : v }); }));
            // only the kinds the home door can read THIS device as (the server's ``kind_choices``): a lamp is a light, a switch
            // may be anything
            var kinds = (d.kind_choices || [d.kind]).map(function (k) { return [k, KIND_LABELS[k] || k]; });
            c.appendChild(picker('What it is', kinds, d.kind, edit && !d.kind_fixed, function (v) { return save(d, { kind: v }); }));
            var who = el(doc, 'div', 'row');
            who.appendChild(el(doc, 'span', 'lab', 'Who may use it'));
            var seg = el(doc, 'div', 'seg');
            [['everyone', 'Everyone, guests too'], ['household', 'The family (children too)'], ['adults', 'Adults only']].forEach(function (w) {
                var b = el(doc, 'button', 'who' + (d.who === w[0] ? ' on' : ''), w[1] + (d.who_default === w[0] ? ' (default)' : ''));
                b.setAttribute('type', 'button');
                b.setAttribute('data-who', w[0]);
                b.setAttribute('aria-pressed', d.who === w[0] ? 'true' : 'false');
                b.disabled = !edit || (d.who_choices || []).indexOf(w[0]) < 0;
                b.addEventListener('click', function () { if (d.who !== w[0]) return save(d, { who: w[0] }); });
                seg.appendChild(b);
            });
            who.appendChild(seg);
            c.appendChild(who);
            var why = whyNot(d);
            if (why) c.appendChild(el(doc, 'div', 'hint', why));
            return c;
        }

        // Renaming a room is the one typed thing in the set-up, so it is done here on the phone (the panel picks a room's name
        // from chips when it is made). ONE `PUT /api/rooms/<room id>` with just the name; then the page re-reads the server.
        async function rename(room, name) {
            if (busy || !state || !state.can_edit) return;
            name = String(name || '').trim();
            if (!name || name === room.name) return;
            busy = true;
            try {
                await api('PUT', '/api/rooms/' + encodeURIComponent(room.id), { name: name });
                state = await api('GET', '/api/rooms/devices');
                draw();
                toast('Saved');
            } catch (e) {
                draw();
                toast(e.message || 'Not renamed');
            } finally { busy = false; }
        }

        function roomsCard() {
            var c = el(doc, 'section', 'dev rooms');
            c.appendChild(el(doc, 'h3', '', 'Rooms'));
            (state.rooms || []).forEach(function (r) {
                var row = el(doc, 'div', 'row');
                row.setAttribute('data-room', r.id);
                var box = el(doc, 'input', 'pick');
                box.setAttribute('type', 'text');
                box.setAttribute('aria-label', 'Name of the room');
                box.value = r.name;
                box.disabled = !state.can_edit;
                var b = el(doc, 'button', 'who', 'Rename');
                b.setAttribute('type', 'button');
                b.disabled = !state.can_edit;
                b.addEventListener('click', function () { return rename(r, box.value); });
                row.appendChild(box);
                row.appendChild(b);
                c.appendChild(row);
            });
            return c;
        }

        function draw() {
            clear(host);
            clear(note);
            if ((state.rooms || []).length) host.appendChild(roomsCard());
            if (!state.can_edit) note.appendChild(el(doc, 'p', 'warn', 'Only a signed-in adult can change these. You can look, but not change.'));
            if (!state.enforced) note.appendChild(el(doc, 'p', 'hint', 'Not switched on yet: today everyone the house allows can still use every device. What you set here is kept for when it is.'));
            if (!state.ha_available) note.appendChild(el(doc, 'p', 'warn', 'Zoe cannot reach the home hub right now, so names may be missing.'));
            var devices = state.devices || [];
            if (!devices.length) { host.appendChild(el(doc, 'p', 'empty', 'No devices yet. Add one to your home hub and it will show here.')); return; }
            var current = null;
            devices.forEach(function (d) {
                var name = d.room_name || 'No room yet';
                if (name !== current) { current = name; host.appendChild(el(doc, 'h2', '', name)); }
                host.appendChild(card(d));
            });
        }

        return api('GET', '/api/rooms/devices').then(function (data) { state = data; draw(); }).catch(function (e) {
            clear(host);
            host.appendChild(el(doc, 'p', 'warn', e.status === 401 || e.status === 403 ? 'Sign in on this phone to see your rooms and devices.' : (e.message || 'Could not load.')));
        });
    }

    root.ZoeSetupHome = { init: init, KIND_LABELS: KIND_LABELS, DEADLINE_MS: DEADLINE_MS };
})(typeof window !== 'undefined' ? window : globalThis);
