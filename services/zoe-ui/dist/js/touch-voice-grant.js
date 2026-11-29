/*
 * The screens grant (server flag ZOE_VOICE_SESSION_SCREENS, docs/knowledge/voice-unlocks-screens.md) — the touch estate only.
 *
 * While an adult member's verified voice session is open on THIS panel, the server puts an opaque `grant` in the
 * voice_session frame (relayed by js/touch-ui-executor.js as `zoe:voice-session`, only when the frame names this panel).
 * touch/home.html sends it back as X-Voice-Grant on its reads; the SERVER decides everything (route allowlist, this panel,
 * session still open, adult). This file only holds it:
 *   - in memory only: never localStorage, never sessionStorage, never a URL; a reload forgets it;
 *   - replaced on a session for another member, dropped on `closed` or a frame without a grant;
 *   - every change is announced as `zoe:voice-grant` {member_id, live, changed_member, closed} AFTER the state is updated,
 *     so the page's listener reads the new state.
 * It also ends on its own: at the server-given deadline (`expires_in_s` in the frame; only a frame moves it), when the push
 * socket drops (`zoe:push-closed`, or `zoe:push-dropped` when the executor replaces or stops it) and when it reconnects (`zoe:push-frame` type `connected`).
 * Exposes window.ZoeVoiceGrant = {header(), member(), live()}: read-only, nothing here can extend a grant. Inert without frames.
 */
(function () {
    'use strict';
    if (window.ZoeVoiceGrant) return;
    var st = { grant: '', member: '', session: null };
    var MAX_S = 900;              // the server's TTL ceiling (ZOE_VOICE_SESSION_TTL_S is clamped to 10..900)
    var deadlineT = null;         // the page's OWN clock: the grant ends at the server-given deadline, frame or no frame

    // Drop the grant now (a lost close frame, a dropped push socket): the same announcement a `closed` frame gives, so the page
    // clears private content and leaves a private screen for Home.
    function end() {
        if (deadlineT) { clearTimeout(deadlineT); deadlineT = null; }
        var prevGrant = st.grant, prevMember = st.member;
        st.grant = ''; st.member = ''; st.session = null;
        if (prevGrant) announce(prevMember, true);
    }

    function announce(prevMember, closed) {
        try {
            window.dispatchEvent(new CustomEvent('zoe:voice-grant', { detail: {
                member_id: st.member, live: !!st.grant,
                changed_member: !!prevMember && prevMember !== st.member, closed: !!closed } }));
        } catch (_e) { /* an old WebView without CustomEvent: the page's 2 s session watch still repaints */ }
    }

    function onSession(d) {
        d = d || {};
        // A `closed` tagged with ANOTHER session's id than the one this grant belongs to is a late frame: ignore it.
        if (d.state === 'closed' && d.session != null && st.session != null && String(d.session) !== st.session) return;
        st.session = (d.state === 'open' || d.state === 'renewed') && d.session != null ? String(d.session) : null;
        var prevGrant = st.grant, prevMember = st.member;
        // `expires_in_s`: seconds the session has left, from the server (no clock comparison). Only a frame moves it.
        var secs = Number(d.expires_in_s);
        if ((d.state === 'open' || d.state === 'renewed') && typeof d.grant === 'string' && d.grant && d.member_id && secs > 0) {
            st.grant = d.grant; st.member = String(d.member_id);
            if (deadlineT) clearTimeout(deadlineT);
            deadlineT = setTimeout(end, Math.min(secs, MAX_S) * 1000);
        } else {
            st.grant = ''; st.member = '';
            if (deadlineT) { clearTimeout(deadlineT); deadlineT = null; }
        }
        if (st.grant !== prevGrant) announce(prevGrant ? prevMember : '', d.state === 'closed' || !st.grant);
    }

    window.addEventListener('zoe:voice-session', function (e) { onSession(e && e.detail); });
    // A dropped push connection ends the unlock on this page at once (a `closed` sent while it was down would never arrive), and
    // so does a reconnect (its hello is `connected`): the next verified turn opens a new session and sends a fresh grant.
    window.addEventListener('zoe:push-closed', end);
    window.addEventListener('zoe:push-dropped', end);   // the executor replaced or stopped its socket
    window.addEventListener('zoe:push-frame', function (e) { if (e && e.detail && e.detail.type === 'connected') end(); });

    window.ZoeVoiceGrant = {
        header: function () { return st.grant; },
        member: function () { return st.grant ? st.member : ''; },
        live: function () { return !!st.grant; },
    };
})();
