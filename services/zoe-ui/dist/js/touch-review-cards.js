/*
 * Panel review cards (ZOE_PANEL_REVIEW_CARDS, flag-dark server side) — the touch estate only. Record:
 * docs/knowledge/panel-review-cards.md.
 *
 * Voice first: "what's on my plate?" / "review my day" pushes a private voice_card with a card_token; js/touch-voice-session.js
 * owns the card (member check, removed when the voice session closes) and hands its rows to ZoeReviewCards.render. Touch
 * second: each row has big buttons — Done / Remind me / Drop (an open loop), Keep / Skip (something from the day), and for a new
 * voice Play / That's me / Someone I know / TV / radio / Not now. Naming someone NEW needs typing, so it shows a QR to the
 * phone's Pendant page instead (never a keyboard on the panel).
 *
 * The card token goes in the X-Panel-Card HEADER (never a URL); the server honours it only while the member's voice session is
 * open or the request carries their own session. Every server string is set with textContent; a clip and the QR are fetched
 * with the headers and shown from blob URLs. Nothing is stored in the browser (the session id is only read).
 *
 * The memories card ("what do you know about me?", ZOE_MEMORIES_VOICE) is drawn by the same renderer: its frame names its own
 * routes (`endpoint`, e.g. /api/panel/memories), a reply with `keep` leaves the row on screen (That's wrong -> "say it", Where's
 * this from -> the answer under the row), `phone_hint` words the phone QR, `soft` rows (what Zoe worked out herself) are dimmed,
 * and `more_label` says what only the phone shows. A person is forgotten only behind a fresh PIN (`pin_needed`).
 *
 * The notifications card (the orb press, ZOE_NOTIFICATIONS): a row with `open` is a button - a tap on its words fires
 * `zoe:card-open` {target} and the estate opens that screen (or the mic for "voice"); a row with `detail` opens out to its full
 * words; `clear_all` adds one button that clears every row the card may clear. With the touch flag on (the page's
 * `ZoeNotifyTouch`), every act the server accepted fires `zoe:card-acted`, so the orb's dot is re-read at once; off, no event.
 * A `touch` card was opened by a press, so a refusal says to press again.
 */
(function () {
    'use strict';
    if (window.ZoeReviewCards) return;

    var AGAIN = 'Say it again so I know it’s you.';
    var CLEAR_ALL_DEADLINE_MS = 10000;   // panel requests carry a deadline of 8-15 s (services/zoe-ui/AGENTS.md)
    var FAILED = 'That didn’t work. Try again.';
    var NOT_YOURS = 'Say it again so I know it\'s you.';
    // A row's full words are shown only while the card is still its member's to read: the wall list the page opened by a press
    // (rows the server judged safe), or a member's card while THAT member's voice session is open, or on that member's own
    // signed-in page (the estate's ``ZoeCardMine``). A card left up after its session, or under someone else's, opens nothing out.
    function mayExpand(d) {
        if (d.touch || !d.private) return true;
        var own = String(d.member_id || '').toLowerCase(), v = window.ZoeVoiceSession, s = (v && v.state) ? v.state() : null;
        if (own && s && s.open && String(s.member_id || '').toLowerCase() === own) return true;
        return !!(window.ZoeCardMine && window.ZoeCardMine());
    }
    var PIN_FIRST = 'Unlock with your PIN first, then tap it again.';
    var CURATED = 'A grown-up added that one, so only they can change it.';
    var PHONE_DEFAULT = 'Scan with your phone to name them on the Pendant page.';
    var PRESS_AGAIN = 'Press the orb to open the list again.';

    function emit(name, detail) {
        try {
            if (typeof window.dispatchEvent === 'function' && typeof window.CustomEvent === 'function') {
                window.dispatchEvent(new window.CustomEvent(name, { detail: detail }));
            }
        } catch (_) { /* a card never breaks on a missing listener */ }
    }
    // Does the page KNOW touch notifications are on (ZOE_NOTIFICATIONS_PANEL_TOUCH)? touch/home.html learns it from the inbox poll
    // it already makes (`_listOn`, the answer's `notify_touch`) and says so through `ZoeNotifyTouch`. `zoe:card-acted` and
    // `zoe:card-more` exist only for that feature, so with it off - or on a page that never says - no event object is made at all.
    function touchOn() {
        try { return !!(window.ZoeNotifyTouch && window.ZoeNotifyTouch()); } catch (_) { return false; }
    }

    function el(tag, cls, text) {
        var n = document.createElement(tag);
        if (cls) n.className = cls;
        if (text != null) n.textContent = String(text);
        return n;
    }
    function clear(n) { while (n && n.children && n.children.length) n.removeChild(n.children[0]); if (n) n.textContent = ''; }

    function sid() {
        try {
            var s = JSON.parse(window.localStorage.getItem('zoe_session') || '{}');
            if (s.expires_at && Date.parse(s.expires_at) < Date.now()) return '';
            return s.session_id || '';
        } catch (_) { return ''; }
    }
    function headers(token, json) {
        var h = { 'X-Panel-Card': token };
        var s = sid();
        if (s) h['X-Session-ID'] = s;
        if (json) h['Content-Type'] = 'application/json';
        return h;
    }

    function ensureStyle() {
        if (document.getElementById('zrc-style')) return;
        var s = document.createElement('style');
        s.id = 'zrc-style';
        s.textContent =
            '#zvs-card .zrc-g{margin:14px 0 4px;font-size:14px;letter-spacing:.06em;text-transform:uppercase;' +
            'color:var(--ink-faint,rgba(244,246,250,.48))}' +
            '#zvs-card .zrc-r{flex-direction:column;gap:8px}' +
            '#zvs-card .zrc-m{display:block;font-size:14px;color:var(--ink-soft,rgba(244,246,250,.74))}' +
            '#zvs-card .zrc-acts,#zvs-card .zrc-sub{display:flex;flex-wrap:wrap;gap:8px}' +
            '#zvs-card .zrc-b{font:inherit;font-size:17px;min-height:48px;min-width:72px;padding:0 16px;border-radius:14px;' +
            'border:1px solid rgba(255,255,255,.16);background:rgba(255,255,255,.06);color:var(--ink,#F4F6FA);cursor:pointer}' +
            '#zvs-card .zrc-b[data-act=done],#zvs-card .zrc-b[data-act=keep],#zvs-card .zrc-b[data-act=me]{' +
            'background:var(--accent,#7b96ff);border-color:transparent;color:#fff}' +
            '#zvs-card .zrc-r[data-busy] .zrc-b{opacity:.5;pointer-events:none}' +
            '#zvs-card .zrc-r.zrc-soft .zvs-rt{opacity:.72;font-style:italic}' +
            '#zvs-card .zrc-d{display:block;font-size:16px;color:var(--ink,#F4F6FA);margin-top:4px}' +
            '#zvs-card .zrc-qr{width:176px;height:176px;border-radius:12px;background:#fff;padding:6px}' +
            '#zvs-card .zrc-note{min-height:22px;margin-top:10px;font-size:16px;color:var(--ink-soft,rgba(244,246,250,.74))}';
        (document.head || document.documentElement).appendChild(s);
    }
    // The touch list's own rules, added only by a drawing that knows touch is on.
    function ensureTouchStyle() {
        if (document.getElementById('zrc-style-touch')) return;
        var s = document.createElement('style');
        s.id = 'zrc-style-touch';
        s.textContent =
            '#zvs-card .zrc-tap{cursor:pointer;min-height:48px}' +
            '#zvs-card .zrc-tap .zvs-rt::after{content:" \\203A";color:var(--ink-faint,rgba(244,246,250,.48))}' +
            '#zvs-card .zrc-all{margin-top:12px}' +
            '#zvs-card .zrc-m.zrc-full{font-size:17px;color:var(--ink,#F4F6FA)}';
        (document.head || document.documentElement).appendChild(s);
    }

    // FLAG OFF = MAIN'S LINES, chosen ONCE. js/touch-voice-session.js reads ZOE_NOTIFICATIONS_PANEL_TOUCH once per card and calls
    // `render(card, d)` (main's call: the main drawing) or `render(card, d, true)`; that picks the drawing's functions in ONE
    // place below, and the rows, the footer and a refusal then run with no further test. An accepted action reads the flag once at
    // the top of its handler, which picks `mainAccept` or `touchAccept`. Every main* function is main's own text.
    function render(card, d, on) {
        ensureStyle();
        var items = Array.isArray(d.items) ? d.items : [];
        var groups = d.groups || {};
        var base = (typeof d.endpoint === 'string' && /^\/api\/panel\/[a-z]+$/.test(d.endpoint)) ? d.endpoint : '/api/panel/cards';
        var note = el('div', 'zrc-note', '');
        note.setAttribute('role', 'status');
        var rows = [];
        var lastGroup = null;
        var moreEl, allBtn;                            // set only by touchFoot
        var rowFn = mainRow, footFn = mainFoot, refused = mainRefused;
        if (on) { rowFn = touchRow; footFn = touchFoot; refused = touchRefused; }   // the ONE selection for this drawing
        if (!items.length && d.empty) card.appendChild(el('div', 'zvs-b', d.empty));
        items.forEach(rowFn);
        footFn();
        card.appendChild(note);

        function mainRow(it) {
            if (!it || !it.id) return;
            if (it.group && it.group !== lastGroup) {
                lastGroup = it.group;
                if (groups[it.group]) card.appendChild(el('div', 'zrc-g', groups[it.group]));
            }
            var row = el('div', 'zvs-r zrc-r' + (it.soft ? ' zrc-soft' : ''), null);
            row.setAttribute('data-item', String(it.id));
            var main = el('div', '', null);
            main.appendChild(el('span', 'zvs-rt', it.text || ''));
            if (it.meta) main.appendChild(el('span', 'zrc-m', it.meta));
            row.appendChild(main);
            var bar = el('div', 'zrc-acts', null);
            var sub = el('div', 'zrc-sub', null);
            (Array.isArray(it.actions) ? it.actions : []).forEach(function (a) {
                if (!a || !a.key) return;
                var b = el('button', 'zrc-b', a.label || a.key);
                b.setAttribute('data-act', String(a.key));
                b.addEventListener('click', function () { act(it, a, row, sub); });
                bar.appendChild(b);
            });
            row.appendChild(bar);
            row.appendChild(sub);
            card.appendChild(row);
            rows.push(row);
        }
        function mainFoot() {
            if (d.more > 0 && d.more_label) card.appendChild(el('div', 'zvs-s', d.more_label));
        }

        function gone(row) {
            if (row.parentNode) row.parentNode.removeChild(row);
            rows = rows.filter(function (r) { return r !== row; });
            if (!rows.length) note.textContent = 'All done.';
        }
        function say(text) { note.textContent = text || ''; }

        function mainRefused(r) {
            return r.json().then(function (j) { return (j && j.detail) || ''; }, function () { return ''; }).then(function (detail) {
                if (r.status === 403 && detail === 'pin_needed') say(PIN_FIRST);
                else if (r.status === 409 && detail === 'curated') say(CURATED);
                else say(r.status === 403 || r.status === 404 ? AGAIN : FAILED);
            });
        }
        function send(it, action, choice, row, sub) {
            var body = { item: String(it.id), action: action };
            if (choice) body.choice = choice;
            row.setAttribute('data-busy', '1');
            return fetch(base + '/act', { method: 'POST', headers: headers(d.card_token, true), body: JSON.stringify(body) })
                .then(function (r) {
                    row.removeAttribute('data-busy');
                    if (!r.ok) return refused(r);
                    return r.json().then(function (j) { return (touchOn() ? touchAccept : mainAccept)(j, row, sub); });   // the one read
                })
                .catch(function () { row.removeAttribute('data-busy'); say(FAILED); });
        }
        function mainAccept(j, row, sub) {
            if (j && j.keep) {
                if (sub) { clear(sub); if (j.detail) sub.appendChild(el('span', 'zrc-d', j.detail)); }
            } else {
                gone(row);
            }
            if (j && j.note) say(j.note);
        }

        // -- touch only (ZOE_NOTIFICATIONS_PANEL_TOUCH on) -------------------------------------------------------------------
        // A row with `open` is a button (its screen, or the mic for "voice"); a row with `detail` opens out to its full words.
        function touchRow(it) {
            var n = rows.length;
            mainRow(it);
            if (rows.length === n || (!it.open && !it.detail)) return;
            ensureTouchStyle();
            var main = rows[n].children[0], metaEl = it.meta ? main.children[1] : null;
            main.className = 'zrc-tap';
            main.setAttribute('role', 'button');
            main.setAttribute('data-open', String(it.open || 'detail'));
            main.addEventListener('click', function () {
                if (it.open) { emit('zoe:card-open', { target: String(it.open), kind: String(d.kind || ''), voice: !d.touch }); return; }
                if (!mayExpand(d)) { note.textContent = NOT_YOURS; return; }
                if (!metaEl) { metaEl = el('span', 'zrc-m', ''); main.appendChild(metaEl); }
                metaEl.textContent = String(it.detail);
                metaEl.className = 'zrc-m zrc-full';
            });
        }
        // "And N more" (kept, so the card can ask for the next rows) and the one "Clear all" button.
        function touchFoot() {
            moreEl = (d.more > 0 && d.more_label) ? el('div', 'zvs-s', d.more_label) : null;
            if (moreEl) card.appendChild(moreEl);
            allBtn = null;
            if (d.clear_all && rows.length) {
                ensureTouchStyle();
                allBtn = el('button', 'zrc-b zrc-all', d.clear_all);
                allBtn.setAttribute('data-act', 'clear_all');
                allBtn.addEventListener('click', clearAll);
                card.appendChild(allBtn);
            }
        }
        // A refusal on a card the page opened by a press says to press again.
        function touchRefused(r) {
            return r.json().then(function (j) { return (j && j.detail) || ''; }, function () { return ''; }).then(function (detail) {
                if (r.status === 403 && detail === 'pin_needed') say(PIN_FIRST);
                else if (r.status === 409 && detail === 'curated') say(CURATED);
                else say(r.status === 403 || r.status === 404 ? (d.touch ? PRESS_AGAIN : AGAIN) : FAILED);
            });
        }
        function touchAccept(j, row, sub) {
            if (j && j.keep) {
                if (sub) { clear(sub); if (j.detail) sub.appendChild(el('span', 'zrc-d', j.detail)); }
            } else {
                gone(row);
                touchAfterGone(j);
            }
            if (j && j.note) say(j.note);
            emit('zoe:card-acted', { kind: String(d.kind || '') });
        }
        // After an accepted action took its row away: every other row of the same ask goes too (one shared notification, cleared
        // once: the server names them in `gone`); Clear all stays while rows beyond the drawn ones wait (`more`); and when the shown
        // batch is used up with more waiting, the page is asked for the next rows, so "And N more" is never a dead end. `touch` on
        // the event says who opened the card: only a card the PAGE opened is re-fetched by the page - a card a verified voice opened
        // is that member's, and the page's own (maybe guest) list must never replace it.
        function touchAfterGone(j) {
            if (j && Array.isArray(j.gone)) {
                rows.filter(function (r) { return j.gone.indexOf(r.getAttribute('data-item')) >= 0; }).forEach(gone);
            }
            if (allBtn && allBtn.parentNode && !rows.some(clearable) && !moreEl) { allBtn.parentNode.removeChild(allBtn); allBtn = null; }
            if (moreEl && !rows.some(clearable)) emit('zoe:card-more', { kind: String(d.kind || ''), touch: !!d.touch });
        }
        function clearable(row) {
            var bar = row.children[1];
            return Array.prototype.some.call(bar ? bar.children : [], function (b) { return b.getAttribute('data-act') === 'done'; });
        }
        // ONE tap for the lot: the server clears every row this card may clear (the ones that did not fit included) and only
        // then do the rows go; a refusal keeps them all.
        function clearAll() {
            if (!allBtn) return;
            allBtn.setAttribute('disabled', '1');
            // a deadline, like every panel request: a stalled connection reaches the failure line below, never a dead button
            var ctl = typeof AbortController === 'function' ? new AbortController() : null;
            var timer = ctl ? setTimeout(function () { ctl.abort(); }, CLEAR_ALL_DEADLINE_MS) : 0;
            fetch(base + '/act', { method: 'POST', headers: headers(d.card_token, true), signal: ctl ? ctl.signal : undefined,
                                   body: JSON.stringify({ item: '*', action: 'clear_all' }) })
                .then(function (r) {
                    clearTimeout(timer);
                    if (allBtn) allBtn.removeAttribute('disabled');
                    if (!r.ok) return refused(r);
                    rows.filter(clearable).forEach(function (row) { if (row.parentNode) row.parentNode.removeChild(row); });
                    rows = rows.filter(function (row) { return !clearable(row); });
                    // Rows beyond the shown ones that a tap may not clear (an ask only a voice answers) are still waiting: ask for them.
                    var hadMore = !!moreEl;
                    if (moreEl && moreEl.parentNode) { moreEl.parentNode.removeChild(moreEl); moreEl = null; }
                    if (allBtn && allBtn.parentNode) { allBtn.parentNode.removeChild(allBtn); allBtn = null; }
                    say(rows.length ? 'Cleared.' : 'All cleared.');
                    if (touchOn()) {
                        emit('zoe:card-acted', { kind: String(d.kind || '') });
                        if (hadMore) emit('zoe:card-more', { kind: String(d.kind || ''), touch: !!d.touch });
                    }
                })
                .catch(function () { clearTimeout(timer); if (allBtn) allBtn.removeAttribute('disabled'); say(FAILED); });
        }
        function blob(path) {
            return fetch(path, { headers: headers(d.card_token) }).then(function (r) {
                if (!r.ok) { say(r.status === 403 ? AGAIN : 'Nothing to show for that one.'); return null; }
                return r.blob();
            }).catch(function () { say(FAILED); return null; });
        }
        function act(it, a, row, sub) {
            if (a.local && a.key === 'later') { gone(row); return; }
            if (a.key === 'play') {
                blob(base + '/clip/' + encodeURIComponent(String(it.id))).then(function (b) {
                    if (!b) return;
                    var u = URL.createObjectURL(b);
                    var au = new Audio(u);
                    au.onended = function () { URL.revokeObjectURL(u); };
                    au.play();
                });
                return;
            }
            if (Array.isArray(a.choices) && a.choices.length) {
                clear(sub);
                a.choices.forEach(function (c) {
                    var b = el('button', 'zrc-b', c.label || c.key);
                    b.setAttribute('data-choice', String(c.key));
                    b.addEventListener('click', function () {
                        if (c.phone) { phone(sub); return; }
                        send(it, a.key, String(c.key), row, sub);
                    });
                    sub.appendChild(b);
                });
                return;
            }
            send(it, a.key, null, row, sub);
        }
        function phone(sub) {
            blob(base + '/phone-qr').then(function (b) {
                if (!b) return;
                clear(sub);
                var img = document.createElement('img');
                img.className = 'zrc-qr';
                img.alt = 'Scan with your phone';
                img.onload = function () { try { img.scrollIntoView({ block: 'nearest' }); } catch (_) { /* old engine */ } };
                img.src = URL.createObjectURL(b);
                sub.appendChild(img);
                sub.appendChild(el('span', 'zrc-m', d.phone_hint || PHONE_DEFAULT));
            });
        }
    }

    window.ZoeReviewCards = { render: render };
})();
