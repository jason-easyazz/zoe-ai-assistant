/*
 * The routine card (ZOE_ROUTINES + ZOE_VOICE_SESSION, flag-dark server side) — the touch estate only. Design:
 * docs/architecture/routines-usable-design.md (slice B); server: services/zoe-data/routines_card.py.
 *
 * Voice first: when Zoe names a routine step aloud at this panel ("start my morning routine", "what's next?", after "done"), a
 * private voice_card of kind "routine" arrives; js/touch-voice-session.js owns the card (member check, removed when the session
 * closes) and hands it to ZoeRoutineCard.render. Touch second: ONE current step in large type, a big "Done" and a "Not now".
 * A tap is exactly a spoken "done" / "later" on that step: the answer carries the next step, shown in place; at the end the card
 * says "All done" and fades. No scores, no streaks, no counts.
 *
 * The card token goes in the X-Panel-Card HEADER only; every request has a deadline; every server string is set with
 * textContent; nothing is stored in the browser (the session id is only read).
 */
(function () {
    'use strict';
    if (window.ZoeRoutineCard) return;

    var ENDPOINT = '/api/routines/card';
    var FAILED = 'That didn’t work. Say it instead.';
    var END_MS = 6000;

    function el(tag, cls, text) {
        var n = document.createElement(tag);
        if (cls) n.className = cls;
        if (text != null) n.textContent = String(text);
        return n;
    }
    function clear(n) { while (n && n.firstChild) n.removeChild(n.firstChild); }
    function sid() {
        try {
            var s = JSON.parse(window.localStorage.getItem('zoe_session') || '{}');
            if (s.expires_at && Date.parse(s.expires_at) < Date.now()) return '';
            return s.session_id || '';
        } catch (_) { return ''; }
    }
    function ensureStyle() {
        if (document.getElementById('zrt-style')) return;
        var s = document.createElement('style');
        s.id = 'zrt-style';
        s.textContent =
            '#zvs-card .zrt-step{font-size:44px;line-height:1.15;font-weight:600;margin:18px 0 26px;word-break:break-word}' +
            '#zvs-card .zrt-row{display:flex;gap:18px}' +
            '#zvs-card .zrt-b{flex:1;min-height:96px;border-radius:24px;border:0;font-size:30px;font-weight:600;cursor:pointer}' +
            '#zvs-card .zrt-done{background:var(--accent,#5fd0a0);color:#06281b}' +
            '#zvs-card .zrt-later{background:rgba(255,255,255,.12);color:inherit}' +
            '#zvs-card .zrt-b[disabled]{opacity:.5}' +
            '#zvs-card .zrt-end{font-size:44px;font-weight:600;margin:24px 0;text-align:center}' +
            '#zvs-card .zrt-msg{font-size:20px;margin-top:14px;opacity:.85}';
        document.head.appendChild(s);
    }

    function render(card, d) {
        ensureStyle();
        var state = { token: String(d.card_token || ''), busy: false, msg: null };
        var body = el('div', 'zrt', null);
        card.appendChild(body);

        function close() { if (card.parentNode) card.parentNode.removeChild(card); }
        function showEnd(text) {
            clear(body);
            body.appendChild(el('div', 'zrt-end', text));
            setTimeout(close, END_MS);
        }
        function showStep(text, msg) {
            clear(body);
            body.appendChild(el('div', 'zrt-step', text));
            var row = el('div', 'zrt-row', null);
            var done = el('button', 'zrt-b zrt-done', d.done_label || 'Done');
            var later = el('button', 'zrt-b zrt-later', d.later_label || 'Not now');
            done.addEventListener('click', function () { tap('done', [done, later]); });
            later.addEventListener('click', function () { tap('later', [done, later]); });
            row.appendChild(done);
            row.appendChild(later);
            body.appendChild(row);
            state.msg = msg ? body.appendChild(el('div', 'zrt-msg', msg)) : null;
        }
        function tap(action, buttons) {
            if (state.busy || !state.token) return;
            state.busy = true;
            buttons.forEach(function (b) { b.disabled = true; });
            var h = { 'X-Panel-Card': state.token, 'Content-Type': 'application/json' };
            var s = sid();
            if (s) h['X-Session-ID'] = s;
            var opts = { method: 'POST', headers: h, body: JSON.stringify({ action: action }) };
            if (window.AbortSignal && AbortSignal.timeout) opts.signal = AbortSignal.timeout(12000);
            fetch(ENDPOINT, opts).then(function (r) {
                return r.json().catch(function () { return {}; }).then(function (j) { return { ok: r.ok, j: j || {} }; });
            }).then(function (res) {
                state.busy = false;
                var j = res.j;
                if (!res.ok) { buttons.forEach(function (b) { b.disabled = false; }); showMsg(FAILED); return; }
                state.token = String(j.card_token || '');
                if (j.step && j.step.text) { showStep(j.step.text, j.ok ? '' : j.said); return; }
                if (j.ok === false) {
                    // Refused (e.g. ticked elsewhere first): the step stays, with Zoe's reason, never a silent close. With a
                    // fresh token the buttons work again; with none there is nothing left to tap, so it closes as an end does.
                    showMsg(j.said || FAILED);
                    if (state.token) buttons.forEach(function (b) { b.disabled = false; });
                    else setTimeout(close, END_MS);
                    return;
                }
                if (j.end) { showEnd(j.end); return; }
                close();                                   // "Not now" on the last step: nothing more to show
            }).catch(function () {
                state.busy = false;
                buttons.forEach(function (b) { b.disabled = false; });
                showMsg(FAILED);
            });
        }
        function showMsg(text) {
            if (state.msg && state.msg.parentNode) state.msg.parentNode.removeChild(state.msg);
            state.msg = body.appendChild(el('div', 'zrt-msg', text));
        }

        if (d.step && d.step.text) showStep(d.step.text, '');
        else showEnd(d.end || 'All done');
    }

    window.ZoeRoutineCard = { render: render };
})();
