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
 * Exposes window.ZoeVoiceGrant = {header(), member(), live()}. Inert on a page without frames.
 */
(function () {
    'use strict';
    if (window.ZoeVoiceGrant) return;
    var st = { grant: '', member: '', session: null };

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
        if ((d.state === 'open' || d.state === 'renewed') && typeof d.grant === 'string' && d.grant && d.member_id) {
            st.grant = d.grant; st.member = String(d.member_id);
        } else {
            st.grant = ''; st.member = '';
        }
        if (st.grant !== prevGrant) announce(prevGrant ? prevMember : '', d.state === 'closed' || !st.grant);
    }

    window.addEventListener('zoe:voice-session', function (e) { onSession(e && e.detail); });

    window.ZoeVoiceGrant = {
        header: function () { return st.grant; },
        member: function () { return st.grant ? st.member : ''; },
        live: function () { return !!st.grant; },
    };
})();
