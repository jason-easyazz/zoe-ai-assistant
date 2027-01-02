/*
 * Zoe Touch UI Executor
 * Executes backend-issued UI actions with strict allowlist and sends acknowledgements.
 */
(function () {
    const ACTION_TYPES = new Set([
        'navigate',
        'panel_item_card',
        'open_panel',
        'focus',
        'fill',
        'submit',
        'create_record',
        'update_record',
        'delete_record',
        'highlight',
        'notify',
        'refresh',
        'click',
        'panel_navigate',
        'panel_navigate_fullscreen',
        'panel_clear',
        'panel_browser_frame',
        'panel_show_fullscreen',
        'panel_announce',
        'panel_request_auth',
        'panel_set_mode',
        'panel_show_smart_home',
        'panel_show_media',
        'panel_show_research_report',
        'panel_open_form',
        'panel_stream_text',
        'panel_dismiss_ambient',
        'show_card',           // Google Home-style intent response card
        'panel_show_action_form',   // full-screen interactive form (calendar_event, shopping_list)
        'panel_update_field',       // voice-fill a field in the active action form
        'panel_list_update',        // add/remove/set items in the active shopping list form
        'panel_close_action_form',  // programmatically close the action form
        'handoff_update',           // app-connection handoff status (B7.5) → the panel's authCard
    ]);

    const state = {
        panelId: null,
        sessionId: null,
        processing: false,
        pollTimer: null,
        syncTimer: null,
        panelServicesStopped: false,
        // Why/at-which-identity the services stopped (a genuine 403 only): the watchdog
        // resumes them when the identity changes, never while the same refused session lingers.
        stopReason: '',
        stoppedSessionId: null,
        // True only when stopPanelServices really closed the push socket (non-kiosk 403).
        // schedulePushReconnect refuses while this is set; a kiosk never sets it.
        pushStopped: false,
        recovering: false,
        lastRecoverAt: 0,
        guestReclaimUntil: 0,
        pushDownSince: 0,
        healedPush: false,
        lastHealAt: 0,
        watchdogTimer: null,
        seenActions: new Set(),
        seenAuthChallenges: new Set(),
        pushWs: null,
        pushPing: null,
        pushRetry: null,
        pushAttempts: 0,
        pushLastRxAt: 0,
        // The panel id the SERVER subscribed this push socket under (its "connected" frame). A frame on
        // channel `panel_<that id>` was addressed to this panel by the server (A11), whatever alias the
        // browser itself knows; anything else arrived on the shared "all" channel.
        pushPanelId: '',
        unloading: false,
        unloadGuard: null,
        autoHomeTimer: null,
        autoHomeArmed: false,
    };
    const AUTH_CHALLENGE_CACHE_KEY = 'zoe_seen_auth_challenges';
    const AUTH_CHALLENGE_TTL_MS = 10 * 60 * 1000;
    const GENERATED_ALIAS_CACHE_KEY = 'zoe_touch_panel_alias_generated';

    // Push socket keepalive. The server closes a /ws/push socket that sends
    // nothing for ZOE_WS_IDLE_TIMEOUT_SECONDS (120 s by default), and broadcasts
    // do NOT count as activity. One ping on open used to be all this socket
    // ever sent, with no reconnect, so 2 minutes after a page load (or on any
    // zoe-data restart) the kiosk went deaf to every voice:* event. Chat and
    // "let's talk" replies travel ONLY over this socket, so their text never
    // reached the panel. Same cadence as websocket-sync.js.
    const PUSH_PING_MS = 30000;
    const PUSH_RETRY_MAX_MS = 30000;
    // An OPEN socket can be dead (a server that rebooted behind a firewall that drops instead of
    // resetting never closes it), and readyState === 1 hides that from every check below. The
    // server answers each 'ping' with {"type":"pong"}, so ANY frame is proof of life: none for this
    // long (two missed pongs plus margin) and the socket is replaced.
    const PUSH_STALE_MS = 75000;
    // beforeunload is a REQUEST to leave, not a fact: the navigation can be cancelled, handed to a
    // download or an external handler, or the page can come back from the back/forward cache. If the
    // page is still alive this long after it, the unload did not happen and the panel resumes.
    const PAGE_UNLOAD_GRACE_MS = 5000;

    // A panel session dies on the server (a PIN member's passcode session lives
    // 60 min, a guest's 30) while the kiosk runs for days. A 401 from any panel
    // service means "this session is dead", never "stop serving the panel":
    // recoverPanelSession drops it, falls back to a guest session and keeps every
    // service running. These bound the recovery and the self-heal watchdog.
    const PANEL_RECOVER_MIN_MS = 5000;          // at most one recovery per 5 s
    const SESSION_DOWNGRADE_MARGIN_MS = 60000;  // member -> guest this long BEFORE expiry
    const PANEL_WATCHDOG_MS = 15000;            // watchdog cadence
    const PANEL_DEAF_AFTER_MS = 60000;          // push socket down this long = deaf: self-heal
    const PANEL_HEAL_MIN_MS = 30000;            // rate limit between heals
    const PANEL_RELOAD_MIN_MS = 10 * 60 * 1000; // last resort page reload, at most every 10 min
    const PANEL_RELOAD_KEY = 'zoe_panel_watchdog_reload_at';
    // After a member session is dropped for a guest, routers/ui_actions._authorize_panel
    // refuses the guest (403 "Panel is owned by another user") until the member's
    // ui_panel_sessions row is 300 s stale (_PANEL_RECLAIM_STALE_AFTER_S). That window is the
    // server's anti-hijack rule and stays; the client must simply keep retrying through it
    // instead of treating the expected 403 as "stop serving" (which is the deafness again).
    const PANEL_GUEST_RECLAIM_GRACE_MS = 330000;   // 300 s staleness + 30 s margin
    // The handover must outlive a page load: touch/home.html's boot guard REMOVES an expired member
    // session before this script runs (so recoverPanelSession never sees it), and a reload inside
    // the window wipes state. Whoever drops a member session stamps this key (ms epoch); init()
    // re-opens the grace window from it (PR #1999 review).
    const PANEL_HANDOVER_KEY = 'zoe_member_handover_at';
    const AUTO_HOME_TIMEOUT_S = Number(window.ZOE_AUTO_HOME_TIMEOUT_S || 20);
    const HOME_PATH = '/touch/home.html';

    function isHomePath(path) {
        try {
            const current = String(path || '').split('?')[0];
            const home = String(HOME_PATH || '').split('?')[0];
            return current === home;
        } catch (_) {
            return false;
        }
    }

    function clearAutoHomeTimer(reason) {
        if (state.autoHomeTimer) {
            clearTimeout(state.autoHomeTimer);
            state.autoHomeTimer = null;
        }
    }

    function armAutoHomeTimer(reason) {
        state.autoHomeArmed = true;
        resetAutoHomeTimer(reason || 'voice-nav');
    }

    function disarmAutoHomeTimer(reason) {
        state.autoHomeArmed = false;
        clearAutoHomeTimer(reason || 'disarm');
    }

    function actionIsVoiceTriggered(action, payload) {
        const raw = (
            action?.requested_by
            || action?.source
            || payload?.requested_by
            || payload?.source
            || payload?.origin
            || ''
        );
        const normalized = String(raw).toLowerCase();
        return normalized === 'voice' || normalized.startsWith('voice:') || normalized.startsWith('voice_');
    }

    function isExpiredSession(session) {
        if (!session || !session.expires_at) return false;
        const expiresAt = new Date(session.expires_at);
        if (Number.isNaN(expiresAt.getTime())) return false;
        return new Date() >= expiresAt;
    }

    function isGuestSession(session) {
        if (!session) return false;
        const role = String(session.role || session.user_info?.role || '').toLowerCase();
        const userId = String(session.user_id || session.user_info?.user_id || '').toLowerCase();
        return role === 'guest' || userId === 'guest';
    }

    function getSession() {
        try {
            if (window.zoeAuth && typeof window.zoeAuth.getCurrentSession === 'function') {
                return window.zoeAuth.getCurrentSession();
            }
            const raw = localStorage.getItem('zoe_session');
            return raw ? JSON.parse(raw) : null;
        } catch (e) {
            return null;
        }
    }

    function getDataApiSession() {
        const session = getSession();
        if (!session || !session.session_id) return null;
        if (isExpiredSession(session)) {
            try { localStorage.removeItem('zoe_session'); } catch (_) {}
            return null;
        }
        // Zoe Data already maps missing X-Session-ID to guest. Sending an
        // auth-service guest session makes Data reject kiosk bind/poll calls.
        if (isGuestSession(session)) return null;
        return session;
    }

    // A browser is a PANEL only when it says so: `?kiosk=1` (persisted by the
    // estate as zoe_kiosk) or a registered panel id (?panel_id= / zoe_panel_id —
    // never the locally generated touch alias). Anything else — a member on a
    // laptop opening /touch/home.html — is a VIEWER: it must not register as a
    // panel, poll the action queue, sync panel state or open the panel push
    // socket (every one of those is refused with 403 for a non-panel and it
    // used to retry forever). Pure, pinned by dist/test_touch_resilience.js.
    function isViewerContext(search, ls, ss) {
        let params;
        try { params = new URLSearchParams(search || ''); } catch (_) { params = new URLSearchParams(); }
        const get = (store, k) => { try { return store ? store.getItem(k) : null; } catch (_) { return null; } };
        // The kiosk flag lives in THREE places: the URL, localStorage (the estate
        // persists it at boot) and sessionStorage (js/auth.js on the legacy touch
        // pages moves it there and clears the localStorage copy).
        const kiosk = params.get('kiosk') === '1' || get(ls, 'zoe_kiosk') === '1' || get(ss, 'zoe_kiosk') === '1';
        if (kiosk) return false;
        // A registered id is one the server knows. THIS browser's locally generated
        // alias (persisted under zoe_touch_panel_alias_generated, see getPanelId) is
        // fallback-only — carried in a URL through login or auto-home it must not
        // turn a laptop into a panel. Identify it by the persisted MARKER, never by
        // shape: an administrator may register a real id that looks like one
        // (test_touch_panel_id_precedence.js pins that case).
        const generated = (get(ls, 'zoe_touch_panel_alias_generated') || '').trim();
        const isAlias = (id) => !!generated && id === generated;
        const forced = (params.get('panel_id') || '').trim();
        if (forced && !isAlias(forced)) return false;
        const registered = (get(ls, 'zoe_panel_id') || '').trim();
        return !(registered && !isAlias(registered));
    }

    function getPanelId() {
        // Prefer the registered panel id for push routing. The generated touch
        // alias is only a fallback for fresh browsers that have not been paired.
        const params = new URLSearchParams(window.location.search);
        const forced = params.get('panel_id');
        if (forced && forced.trim()) {
            const panelId = forced.trim();
            if (!isLocalGeneratedPanelAlias(panelId)) {
                localStorage.setItem('zoe_panel_id', panelId);
            }
            localStorage.setItem('zoe_touch_panel_id', panelId);
            return panelId;
        }
        let panelId = localStorage.getItem('zoe_panel_id') || localStorage.getItem('zoe_touch_panel_id');
        if (!panelId) {
            panelId = generatePanelAlias();
            localStorage.setItem('zoe_touch_panel_id', panelId);
            localStorage.setItem(GENERATED_ALIAS_CACHE_KEY, panelId);
        }
        return panelId;
    }

    function generatePanelAlias() {
        const suffix = Math.random().toString(36).slice(2).padEnd(8, '0').slice(0, 8);
        return 'panel_' + suffix;
    }

    function isGeneratedPanelAlias(panelId) {
        return /^panel_[a-z0-9]{8}$/i.test(String(panelId || '').trim());
    }

    function isLocalGeneratedPanelAlias(panelId) {
        const value = String(panelId || '').trim();
        if (!isGeneratedPanelAlias(value)) return false;
        try {
            return localStorage.getItem(GENERATED_ALIAS_CACHE_KEY) === value;
        } catch (_) {
            return false;
        }
    }

    // Does a server-addressed action belong to THIS panel? A panel can answer to
    // more than one id over its life — a generated `panel_xxxx` captured into
    // state.panelId at first load, plus the registered id (e.g. "zoe-touch-pi")
    // that later lands in localStorage / the URL. Matching only state.panelId made
    // the panel reject actions (notably panel_request_auth) addressed to its OTHER
    // id, so auth was spoken but never shown. Match the full alias set; an
    // empty/absent target means "any panel".
    function panelMatches(targetPanelId) {
        const wanted = String(targetPanelId || '').trim();
        if (!wanted) return true;
        const identity = collectPanelIdentity();
        // A frame addressed to a named panel is never acted on by a browser that cannot say which panel it
        // is (A11, 2026-10-18): with a second panel, "act rather than swallow" showed one panel's turn on both.
        if (!identity.known.size) return false;
        return identity.known.has(wanted);
    }

    // Per-panel frames (voice:*, panel_state): a turn on ONE panel. Unlike ui_action, an absent or unknown
    // panel id is NOT "any panel" - the frame is refused unless it names this panel (A11, 2026-10-18).
    // Household-wide frames (panel:announce, notifications) are other types and are not filtered here.
    function panelMatchesStrict(targetPanelId) {
        const wanted = String(targetPanelId || '').trim();
        if (!wanted) return false;
        return panelMatches(wanted);
    }

    // The server routes every per-turn UI frame to the originating panel's own channel (`panel_<id>`, see
    // zoe-data push.panel_channel). A frame on THIS socket's panel channel is therefore addressed to this
    // panel by the server, which is the authority on which panel a voice turn came from.
    function addressedToThisPanel(msg) {
        const channel = String((msg && msg.channel) || '');
        return !!state.pushPanelId && channel === 'panel_' + state.pushPanelId;
    }

    function panelMatchesAuthTarget(targetPanelId) {
        const wanted = String(targetPanelId || '').trim();
        if (!wanted) return true;
        const identity = collectPanelIdentity();
        if (!identity.known.size) return true; // unknown identity -> act rather than swallow
        // Alias-only browsers may receive canonical registered-id auth payloads
        // after the server resolves their socket subscription. Without a
        // registered id locally, the client cannot prove that canonical target is
        // foreign, but this tolerance is limited to PIN/auth prompts.
        if (!identity.hasAuthoritativePanelId) return true;
        return identity.known.has(wanted);
    }

    function collectPanelIdentity() {
        const known = new Set();
        let hasAuthoritativePanelId = false;
        function rememberPanelId(panelId, isAuthoritative) {
            const value = String(panelId || '').trim();
            if (!value) return;
            known.add(value);
            if (isAuthoritative) {
                hasAuthoritativePanelId = true;
            }
        }
        try {
            const urlId = new URLSearchParams(window.location.search).get('panel_id');
            const touchId = localStorage.getItem('zoe_touch_panel_id');
            const registeredId = localStorage.getItem('zoe_panel_id');
            rememberPanelId(state.panelId, String(state.panelId || '').trim() === String(registeredId || '').trim());
            rememberPanelId(urlId, !!urlId && !isLocalGeneratedPanelAlias(urlId));
            rememberPanelId(touchId, !!touchId && String(touchId).trim() === String(registeredId || '').trim());
            rememberPanelId(registeredId, !!registeredId);
        } catch (_) {}
        return { known, hasAuthoritativePanelId };
    }

    function hydrateSeenAuthChallenges() {
        const now = Date.now();
        const next = {};
        try {
            const raw = sessionStorage.getItem(AUTH_CHALLENGE_CACHE_KEY);
            const parsed = raw ? JSON.parse(raw) : {};
            if (parsed && typeof parsed === 'object') {
                for (const [challengeId, ts] of Object.entries(parsed)) {
                    const seenAt = Number(ts || 0);
                    if (!challengeId || !Number.isFinite(seenAt)) continue;
                    if ((now - seenAt) <= AUTH_CHALLENGE_TTL_MS) {
                        state.seenAuthChallenges.add(String(challengeId));
                        next[String(challengeId)] = seenAt;
                    }
                }
            }
        } catch (_) {
            // Non-fatal.
        }
        try {
            sessionStorage.setItem(AUTH_CHALLENGE_CACHE_KEY, JSON.stringify(next));
        } catch (_) {
            // Non-fatal.
        }
    }

    function rememberAuthChallenge(challengeId) {
        const id = String(challengeId || '').trim();
        if (!id) return;
        state.seenAuthChallenges.add(id);
        try {
            const raw = sessionStorage.getItem(AUTH_CHALLENGE_CACHE_KEY);
            const parsed = raw ? JSON.parse(raw) : {};
            const next = (parsed && typeof parsed === 'object') ? parsed : {};
            next[id] = Date.now();
            sessionStorage.setItem(AUTH_CHALLENGE_CACHE_KEY, JSON.stringify(next));
        } catch (_) {
            // Non-fatal.
        }
    }

    // One hung request must never wedge the executor: pollActions holds state.processing until its
    // finally, so a fetch that never settled stopped every server UI action for good (2026-11-02).
    function requestTimeout(ms) {
        return (typeof AbortSignal !== 'undefined' && typeof AbortSignal.timeout === 'function') ? AbortSignal.timeout(ms) : undefined;
    }
    // Server strings rendered into innerHTML (the research overlay, HA entity names) are untrusted.
    function escHtml(v) {
        return String(v == null ? '' : v).replace(/&/g, '&amp;').replace(/</g, '&lt;').replace(/>/g, '&gt;').replace(/"/g, '&quot;').replace(/'/g, '&#39;');
    }

    async function api(path, options) {
        const session = getDataApiSession();
        const headers = Object.assign({ 'Content-Type': 'application/json' }, options && options.headers ? options.headers : {});
        if (session && session.session_id) {
            headers['X-Session-ID'] = session.session_id;
        }
        const init = Object.assign({}, options || {}, { headers });
        // self-contained on purpose: the touch harnesses extract api() by name into a sandbox without the helpers above
        if (!init.signal && typeof AbortSignal !== 'undefined' && typeof AbortSignal.timeout === 'function') init.signal = AbortSignal.timeout(15000);
        const res = await fetch(path, init);
        // Remember WHICH session this request carried: a late 401 must only retire that session,
        // never a newer one that a fresh sign-in stored while the request was in flight.
        try { res.zoeSentSessionId = (session && session.session_id) || null; } catch (_) { /* immutable response */ }
        return res;
    }

    function buildContext() {
        return {
            page: location.pathname,
            title: document.title,
            hasModal: !!document.querySelector('[role="dialog"], .modal, .overlay'),
            activeElement: document.activeElement ? document.activeElement.id || document.activeElement.name || document.activeElement.tagName : null,
            timestamp: new Date().toISOString(),
        };
    }

    function resetAutoHomeTimer(reason) {
        if (!state.autoHomeArmed) return;
        if (!AUTO_HOME_TIMEOUT_S || AUTO_HOME_TIMEOUT_S <= 0) return;
        clearAutoHomeTimer(reason || 'reset');
        state.autoHomeTimer = setTimeout(() => {
            try {
                const path = window.location.pathname || '';
                if (path === '/touch/index.html' || path === '/index.html') return;
                if (document.querySelector('[role="dialog"], .modal, #zoePanelPinPad')) return;
                if (isHomePath(path)) {
                    disarmAutoHomeTimer('already-home');
                    return;
                }
                const panelSuffix = state.panelId ? `?panel_id=${encodeURIComponent(state.panelId)}` : '';
                state.autoHomeArmed = false;
                window.location.assign(`${HOME_PATH}${panelSuffix}`);
            } catch (_) {
                // Non-fatal.
            }
        }, AUTO_HOME_TIMEOUT_S * 1000);
    }

    // A panel is a KIOSK when the estate said so (window.__kiosk) or any of the three
    // persisted signals does. A kiosk's push socket is never closed for an auth failure.
    function isKioskContext() {
        try {
            if (window.__kiosk === true) return true;
            return new URLSearchParams(window.location.search).get('kiosk') === '1'
                || window.localStorage.getItem('zoe_kiosk') === '1'
                || window.sessionStorage.getItem('zoe_kiosk') === '1';
        } catch (_) { return false; }
    }

    // The session id the DATA API is shown (a guest session is never sent — see
    // getDataApiSession), or null. This is also what the service worker is handed.
    function dataApiSessionId() {
        const s = getDataApiSession();
        return s && s.session_id ? s.session_id : null;
    }

    // Pure: is this member session inside the margin before its expiry (or past it)?
    // A guest never "expires into" anything, and a member session with no expires_at
    // (stored before PIN login recorded one) is left to the 401 path.
    function sessionNeedsDowngrade(session, nowMs, marginMs) {
        if (!session || isGuestSession(session) || !session.expires_at) return false;
        const exp = Date.parse(session.expires_at);
        if (Number.isNaN(exp)) return false;
        return nowMs >= exp - marginMs;
    }

    function noteMemberHandover(nowMs) {
        try { localStorage.setItem(PANEL_HANDOVER_KEY, String(nowMs)); } catch (_) { /* storage blocked */ }
    }

    // Re-open the guest-reclaim grace window from a persisted handover stamp (see
    // PANEL_HANDOVER_KEY). Bounded: a stamp older than the grace, or garbage, opens nothing.
    function adoptMemberHandover() {
        try {
            const at = Number(localStorage.getItem(PANEL_HANDOVER_KEY));
            if (!Number.isFinite(at) || at <= 0) return false;
            const now = Date.now();
            const until = Math.min(at, now) + PANEL_GUEST_RECLAIM_GRACE_MS;
            if (until <= now) return false;
            if (until > state.guestReclaimUntil) state.guestReclaimUntil = until;
            return true;
        } catch (_) { return false; }
    }

    function dropStoredSession() {
        try { localStorage.removeItem('zoe_session'); } catch (_) { /* storage blocked */ }
    }

    function storeSession(session) {
        try { localStorage.setItem('zoe_session', JSON.stringify(session)); } catch (_) { /* storage blocked */ }
    }

    // The same guest mint the estate uses (home.html convEnsureSession); resolves to the
    // session object or null — never throws.
    async function mintGuestSession() {
        try {
            const res = await fetch('/api/auth/guest', {
                method: 'POST',
                headers: { 'Content-Type': 'application/json' },
                credentials: 'include',
                body: JSON.stringify({ device_info: { source: 'estate-executor' } }),
            });
            if (!res.ok) return null;
            const d = await res.json();
            return d && d.session_id ? d : null;
        } catch (_) { return null; }
    }

    // Has the fallback push socket heard nothing (no frame, no pong) for PUSH_STALE_MS?
    function pushSocketStale() {
        return !!state.pushLastRxAt && Date.now() - state.pushLastRxAt > PUSH_STALE_MS;
    }

    // Is the push channel actually open right now (either path)? An OPEN-but-silent socket is not up.
    function pushIsUp() {
        try {
            if (state.pushWs && state.pushWs.readyState === 1 && !pushSocketStale()) return true;
            const shared = window.zoePushWs;
            if (shared && shared.ws && shared.ws.readyState === 1
                && !(shared.staleAfterMs && Date.now() - (shared.lastRxAt || 0) > shared.staleAfterMs)) return true;
        } catch (_) { /* treat as down */ }
        return false;
    }

    // Drop the fallback socket (detached first: its late close must not schedule a second
    // reconnect) and open a fresh one now with the backoff reset. Used by the watchdog, the
    // heartbeat and the resume paths.
    function restartFallbackPushSocket() {
        if (state.pushRetry) { clearTimeout(state.pushRetry); state.pushRetry = null; }
        if (state.pushPing) { clearInterval(state.pushPing); state.pushPing = null; }
        if (state.pushWs) {
            const old = state.pushWs;
            state.pushWs = null;
            try { old.onopen = null; old.onmessage = null; old.onclose = null; old.close(); } catch (_) { /* already closed */ }
            // A replaced socket is a drop for the voice grant (js/touch-voice-grant.js). Its own event: touch-alarms.js keeps
            // reacting only to a real close, exactly as before.
            try { window.dispatchEvent(new CustomEvent('zoe:push-dropped')); } catch (_) { /* ignore */ }
        }
        state.pushAttempts = 0;
        connectPushWebSocket();
    }

    // Make sure SOME push socket is open or being opened: reset the backoff and connect now.
    // Idempotent and safe to call on a healthy panel (returns at once when it is up).
    function ensurePushSocket() {
        if (state.unloading || state.viewer || pushIsUp()) return;
        state.pushStopped = false;
        const shared = window.zoePushWs;
        if (shared && typeof shared.connect === 'function') {
            try { shared.stopped = false; shared.reconnectAttempts = 0; shared.connect(); } catch (_) { /* non-fatal */ }
            return;
        }
        restartFallbackPushSocket();
    }

    // (Re)start the service worker's own panel poll under the CURRENT session.
    function startServiceWorkerPanelPoll() {
        try {
            if (!('serviceWorker' in navigator)) return;
            navigator.serviceWorker.ready.then((reg) => {
                const sw = (reg && reg.active) || navigator.serviceWorker.controller;
                if (!sw) return;
                sw.postMessage({ type: 'START_PANEL_POLL', panelId: state.panelId, sessionId: dataApiSessionId() });
            }).catch(() => {});
        } catch (_) { /* never let this break the panel */ }
    }

    // (Re)start every panel service. Idempotent: timers are only created when absent.
    function startPanelServices(reason) {
        state.panelServicesStopped = false;
        state.stopReason = '';
        state.stoppedSessionId = null;
        if (!state.pollTimer) state.pollTimer = setInterval(pollActions, 2000);
        if (!state.syncTimer) state.syncTimer = setInterval(syncState, 5000);
        ensurePushSocket();
        startServiceWorkerPanelPoll();
        console.info(`[executor] panel services running: ${reason || 'start'}`);
    }

    // A 401 from a panel service means THIS SESSION is dead (a PIN member's passcode
    // session lives 60 min, a guest's 30; the kiosk runs for days) — it never means
    // "stop serving the panel". Drop the dead session, fall back to a guest session
    // (the estate's own 60 s keepalive may have minted one already — use it), refresh
    // the session every service reads, and make sure every service is running on it.
    // Single-flight and rate-limited so a persistent 401 cannot spawn a mint loop.
    async function recoverPanelSession(reason, opts) {
        if (state.unloading || state.viewer || state.recovering) return false;
        const now = Date.now();
        if (!(opts && opts.force) && now - state.lastRecoverAt < PANEL_RECOVER_MIN_MS) return false;
        state.lastRecoverAt = now;
        state.recovering = true;
        try {
            const stored = getSession();
            const refused = opts && opts.refusedSessionId;
            if (refused !== undefined && stored && stored.session_id && !isExpiredSession(stored)
                && stored.session_id !== refused && !(refused === null && isGuestSession(stored))) {
                // The refused request carried an OLDER session (or none): a newer one was stored
                // since. Keep it, point every service at it, and do not open a handover.
                state.sessionId = stored.session_id;
                console.info(`[executor] late 401 (${reason}) for a replaced session; keeping the newer one`);
                startPanelServices(`late 401 for a replaced session (${reason})`);
                return true;
            }
            // Anything but a live guest session is what the server just refused (or is about to).
            if (stored && (!isGuestSession(stored) || isExpiredSession(stored))) dropStoredSession();
            // A member -> guest handover: the panel row is still the member's until it goes stale.
            if (stored && !isGuestSession(stored)) {
                state.guestReclaimUntil = Date.now() + PANEL_GUEST_RECLAIM_GRACE_MS;
                noteMemberHandover(Date.now());
            }
            let session = getSession();
            if (!session || !session.session_id || isExpiredSession(session)) {
                const minted = await mintGuestSession();
                const meanwhile = getSession();   // someone else may have minted while we waited
                if (meanwhile && meanwhile.session_id && !isExpiredSession(meanwhile)) session = meanwhile;
                else { session = minted; if (minted) storeSession(minted); }
            }
            state.sessionId = session && session.session_id ? session.session_id : null;
            console.warn(`[executor] panel session recovered (${reason}); guest=${!!(session && isGuestSession(session))}`);
            startPanelServices(`recovered after ${reason}`);
            bindPanel().catch(() => {});
            return true;
        } finally {
            state.recovering = false;
        }
    }

    // A 403 means this session is not allowed to act on this panel (a member who is not
    // bound to it — routers/ui_actions._authorize_panel). Stop poll + sync + the SW poll
    // at once (pollActions used to stop itself while syncState kept posting a refused
    // sync every 5 s forever, 2026-10-09). A KIOSK keeps its push socket: it is not
    // session-authenticated (the server admits a session-less panel socket through the
    // allow_guest panel check), and closing it is what left the wall panel deaf. Off a
    // kiosk the socket is closed too — an unbound member otherwise kept generating
    // refused handshakes forever.
    function stopPanelServices(reason) {
        if (state.panelServicesStopped) return;
        state.panelServicesStopped = true;
        state.stopReason = reason;
        state.stoppedSessionId = dataApiSessionId();
        if (state.pollTimer) { clearInterval(state.pollTimer); state.pollTimer = null; }
        if (state.syncTimer) { clearInterval(state.syncTimer); state.syncTimer = null; }
        stopServiceWorkerPanelPoll();
        if (isKioskContext()) {
            console.warn(`[executor] panel poll+sync stopped (push socket kept): ${reason}`);
            return;
        }
        state.pushStopped = true;
        if (state.pushRetry) { clearTimeout(state.pushRetry); state.pushRetry = null; }
        if (state.pushPing) { clearInterval(state.pushPing); state.pushPing = null; }
        if (state.pushWs) { try { state.pushWs.onclose = null; state.pushWs.close(); } catch (_) { /* already closed */ } state.pushWs = null; }
        try { window.dispatchEvent(new CustomEvent('zoe:push-dropped')); } catch (_) { /* ignore */ }   // stopped = no push: end the voice grant
        try { if (window.zoePushWs && typeof window.zoePushWs.disconnect === 'function') window.zoePushWs.disconnect(); } catch (_) { /* non-fatal */ }
        console.warn(`[executor] panel services stopped: ${reason}`);
    }

    function panelAuthFailed(res) {
        return !!res && (res.status === 401 || res.status === 403);
    }

    // The ONE route from a refused panel call to its consequence: 401 = recover the
    // session and keep serving, 403 = stop poll + sync.
    function handlePanelAuthFailure(res, what) {
        if (!panelAuthFailed(res)) return false;
        const reason = `${what} refused: HTTP ${res.status}`;
        if (res.status === 401) recoverPanelSession(reason, { refusedSessionId: res.zoeSentSessionId }).catch(() => {});
        else if (Date.now() < state.guestReclaimUntil && dataApiSessionId() === null) {
            // Our own member -> guest downgrade: the 403 is the server's expected "panel still
            // owned by the member" until their row is stale. Keep every service running; the
            // poll/sync timers ARE the backoff, and the first accepted call ends the window.
            console.info(`[executor] ${reason}: waiting out the panel reclaim window (guest after member)`);
        } else stopPanelServices(reason);
        return true;
    }

    // Last resort, rate-limited across reloads (the stamp lives in localStorage). Never while
    // a live conversation holds the mic, and never when the limiter itself cannot be read.
    function reloadPageRateLimited(nowMs) {
        try {
            if (window.__zoeConv && typeof window.__zoeConv.live === 'function' && window.__zoeConv.live()) return false;
            const last = Number(window.localStorage.getItem(PANEL_RELOAD_KEY) || 0);
            if (nowMs - last < PANEL_RELOAD_MIN_MS) return false;
            window.localStorage.setItem(PANEL_RELOAD_KEY, String(nowMs));
        } catch (_) { return false; }
        console.warn('[executor] watchdog: push channel stayed down after a restart; reloading the page');
        try { window.location.reload(); } catch (_) { /* non-fatal */ }
        return true;
    }

    // Kiosk watchdog (every PANEL_WATCHDOG_MS). A wall panel nobody is standing at must
    // heal itself: (1) a member session near its expiry is downgraded to guest BEFORE
    // the server refuses it; (2) stopped services come back when the refused identity
    // changed; (3) a push socket that has been down for PANEL_DEAF_AFTER_MS is restarted,
    // and if that does not bring it back within another PANEL_DEAF_AFTER_MS the page
    // reloads (at most once per PANEL_RELOAD_MIN_MS).
    function panelWatchdogTick() {
        if (state.unloading || state.viewer || !isKioskContext()) return;
        const now = Date.now();
        if (sessionNeedsDowngrade(getSession(), now, SESSION_DOWNGRADE_MARGIN_MS)) {
            // recoverPanelSession drops the member session itself (and opens the guest-reclaim
            // grace window because it sees the member session; dropping it here first would hide that).
            recoverPanelSession('member session about to expire', { force: true }).catch(() => {});
        }
        const refusedSameIdentity = state.panelServicesStopped
            && /HTTP 403/.test(state.stopReason)
            && dataApiSessionId() === state.stoppedSessionId;
        if (state.panelServicesStopped && !refusedSameIdentity && now - state.lastHealAt >= PANEL_HEAL_MIN_MS) {
            state.lastHealAt = now;
            startPanelServices('watchdog: services were stopped');
        }
        if (pushIsUp()) { state.pushDownSince = 0; state.healedPush = false; return; }
        if (!state.pushDownSince) { state.pushDownSince = now; return; }
        if (now - state.pushDownSince < PANEL_DEAF_AFTER_MS) return;
        state.pushDownSince = now;   // space the next rung a full window away
        if (!state.healedPush) {
            state.healedPush = true;
            state.lastHealAt = now;
            if (refusedSameIdentity) ensurePushSocket(); else startPanelServices('watchdog: push channel down');
            return;
        }
        reloadPageRateLimited(now);
    }

    async function bindPanel() {
        const res = await api('/api/ui/panel/bind', {
            method: 'POST',
            body: JSON.stringify({
                panel_id: state.panelId,
                session_id: state.sessionId || null,
                page: location.pathname,
                is_foreground: true,
                ui_context: buildContext(),
            }),
        });
        handlePanelAuthFailure(res, 'bind');
    }

    async function syncState() {
        if (state.panelServicesStopped) return;
        try {
            const res = await api('/api/ui/state/sync', {
                method: 'POST',
                body: JSON.stringify({
                    panel_id: state.panelId,
                    session_id: state.sessionId || null,
                    page: location.pathname,
                    is_foreground: true,
                    ui_context: buildContext(),
                }),
            });
            handlePanelAuthFailure(res, 'sync');
        } catch (e) {
            // Non-fatal; periodic sync retries.
        }
    }

    function showToast(message) {
        let toast = document.getElementById('zoeTouchActionToast');
        if (!toast) {
            toast = document.createElement('div');
            toast.id = 'zoeTouchActionToast';
            toast.style.position = 'fixed';
            toast.style.bottom = '18px';
            toast.style.right = '18px';
            toast.style.zIndex = '9999';
            toast.style.background = 'rgba(20,20,20,0.86)';
            toast.style.color = '#fff';
            toast.style.padding = '10px 12px';
            toast.style.borderRadius = '10px';
            toast.style.fontSize = '13px';
            toast.style.maxWidth = '320px';
            document.body.appendChild(toast);
        }
        toast.textContent = message;
        toast.style.display = 'block';
        clearTimeout(showToast._timer);
        showToast._timer = setTimeout(() => {
            toast.style.display = 'none';
        }, 2500);
    }

    function ensurePanelOverlay() {
        let root = document.getElementById('zoePanelOverlay');
        if (!root) {
            root = document.createElement('div');
            root.id = 'zoePanelOverlay';
            root.style.cssText = [
                'display:none', 'position:fixed', 'inset:0', 'z-index:2147483000',
                'background:rgba(0,0,0,0.92)', 'flex-direction:column', 'align-items:center',
                'justify-content:center', 'padding:16px', 'box-sizing:border-box',
            ].join(';');
            document.body.appendChild(root);
        }
        return root;
    }

    function hidePanelOverlay() {
        const root = document.getElementById('zoePanelOverlay');
        if (root) {
            root.style.display = 'none';
            root.innerHTML = '';
        }
    }

    function showPanelFullscreenImage(imageBase64, caption) {
        const root = ensurePanelOverlay();
        root.innerHTML = '';
        const wrap = document.createElement('div');
        wrap.style.cssText = 'max-width:100%;max-height:100%;text-align:center;';
        const img = document.createElement('img');
        img.alt = '';
        img.style.cssText = 'max-width:100%;max-height:85vh;object-fit:contain;border-radius:8px;';
        img.src = 'data:image/png;base64,' + imageBase64.replace(/^data:image\/\w+;base64,/, '');
        wrap.appendChild(img);
        if (caption) {
            const cap = document.createElement('div');
            cap.textContent = caption;
            cap.style.cssText = 'color:#fff;margin-top:12px;font-size:16px;';
            wrap.appendChild(cap);
        }
        const close = document.createElement('button');
        close.type = 'button';
        close.textContent = 'Close';
        close.style.cssText = 'margin-top:16px;padding:12px 24px;font-size:16px;border-radius:10px;border:none;background:#7B61FF;color:#fff;';
        close.onclick = () => hidePanelOverlay();
        wrap.appendChild(close);
        root.appendChild(wrap);
        root.style.display = 'flex';
    }

    // ── Voice Conversation Overlay ─────────────────────────────────────
    // Shows a floating chat bubble near the orb when voice is active.
    const VoiceOverlay = (() => {
        let _el = null;
        let _dismissTimer = null;
        let _isVoiceSession = false;

        function _injectStyles() {
            if (document.getElementById('zvo-styles')) return;
            const s = document.createElement('style');
            s.id = 'zvo-styles';
            s.textContent = `
#zoe-voice-overlay {
    position: fixed;
    bottom: 80px;
    left: 50%;
    width: min(600px, 90vw);
    max-height: 320px;
    background: rgba(12,12,28,0.92);
    border: 1px solid rgba(123,97,255,0.35);
    border-radius: 20px;
    backdrop-filter: blur(24px) saturate(180%);
    -webkit-backdrop-filter: blur(24px) saturate(180%);
    box-shadow: 0 8px 40px rgba(0,0,0,0.50), 0 0 0 1px rgba(123,97,255,0.15);
    display: none;
    flex-direction: column;
    overflow: hidden;
    z-index: 5000;
    transform: translate(-50%, 12px);
    opacity: 0;
    transition: transform .28s cubic-bezier(.34,1.56,.64,1), opacity .22s ease, left 0s;
    font-family: -apple-system, BlinkMacSystemFont, 'SF Pro Display', sans-serif;
}
#zoe-voice-overlay.zvo-visible {
    display: flex;
    transform: translate(-50%, 0);
    opacity: 1;
}
#zvo-header {
    display: flex; align-items: center; gap: 10px;
    padding: 12px 16px 8px;
    border-bottom: 1px solid rgba(255,255,255,0.07);
    flex-shrink: 0;
}
#zvo-orb-dot {
    width: 10px; height: 10px; border-radius: 50%;
    background: #7B61FF;
    box-shadow: 0 0 8px rgba(123,97,255,0.8);
    flex-shrink: 0;
    animation: zvo-pulse 1.4s ease-in-out infinite;
}
#zvo-orb-dot.listening { background: #ff6b6b; box-shadow: 0 0 8px rgba(255,107,107,0.8); }
#zvo-orb-dot.thinking  { background: #ffd166; box-shadow: 0 0 8px rgba(255,209,102,0.8); animation: none; }
#zvo-orb-dot.responding{ background: #06d6a0; box-shadow: 0 0 8px rgba(6,214,160,0.8); }
@keyframes zvo-pulse {
    0%,100%{transform:scale(1);opacity:1}
    50%{transform:scale(1.4);opacity:.7}
}
#zvo-status {
    font-size: 12px; font-weight: 600;
    color: rgba(255,255,255,0.55);
    text-transform: uppercase; letter-spacing: .06em;
    flex: 1;
}
#zvo-close {
    width: 48px; height: 48px; border-radius: 50%;   /* 48 px finger floor (services/zoe-ui/AGENTS.md) */
    border: none; background: rgba(255,255,255,0.08);
    color: rgba(255,255,255,0.45); font-size: 18px;
    cursor: pointer; display: flex; align-items: center; justify-content: center;
    transition: background .15s;
    flex-shrink: 0; padding: 0;
}
#zvo-close:hover { background: rgba(255,255,255,0.14); color: rgba(255,255,255,0.8); }
#zvo-messages {
    flex: 1;
    overflow-y: auto;
    padding: 10px 14px 14px;
    display: flex; flex-direction: column; gap: 8px;
    scrollbar-width: none;
}
#zvo-messages::-webkit-scrollbar { display: none; }
.zvo-msg {
    max-width: 88%;
    padding: 8px 12px;
    border-radius: 14px;
    font-size: 14px; line-height: 1.45;
    animation: zvo-msg-in .22s ease;
}
@keyframes zvo-msg-in {
    from { opacity:0; transform: scale(.96) translateY(4px); }
    to   { opacity:1; transform: scale(1) translateY(0); }
}
.zvo-msg.user {
    align-self: flex-end;
    background: rgba(123,97,255,0.25);
    border: 1px solid rgba(123,97,255,0.35);
    color: rgba(255,255,255,0.90);
    border-bottom-right-radius: 4px;
}
.zvo-msg.assistant {
    align-self: flex-start;
    background: rgba(255,255,255,0.07);
    border: 1px solid rgba(255,255,255,0.10);
    color: rgba(255,255,255,0.88);
    border-bottom-left-radius: 4px;
}
.zvo-msg.status {
    align-self: center;
    background: transparent;
    border: none;
    color: rgba(255,255,255,0.38);
    font-size: 12px;
    padding: 2px 4px;
}
.zvo-dots span {
    display: inline-block;
    width: 5px; height: 5px; border-radius: 50%;
    background: currentColor; margin: 0 1.5px;
    animation: zvo-dot .9s ease-in-out infinite;
}
.zvo-dots span:nth-child(2) { animation-delay: .15s; }
.zvo-dots span:nth-child(3) { animation-delay: .30s; }
@keyframes zvo-dot {
    0%,100%{transform:translateY(0);opacity:.4}
    50%{transform:translateY(-4px);opacity:1}
}
/* Light mode */
body.light-mode #zoe-voice-overlay {
    background: rgba(238,241,250,0.94);
    border-color: rgba(123,97,255,0.25);
    box-shadow: 0 8px 40px rgba(0,0,0,0.18), 0 0 0 1px rgba(123,97,255,0.12);
}
body.light-mode #zvo-status { color: rgba(26,26,46,0.52); }
body.light-mode .zvo-msg.user { background: rgba(123,97,255,0.14); border-color: rgba(123,97,255,0.25); color: #1a1a2e; }
body.light-mode .zvo-msg.assistant { background: rgba(255,255,255,0.85); border-color: rgba(0,0,0,0.08); color: #1a1a2e; }
body.light-mode .zvo-msg.status { color: rgba(26,26,46,0.40); }
body.light-mode #zvo-close { background: rgba(0,0,0,0.06); color: rgba(26,26,46,0.45); }
body.light-mode #zvo-header { border-bottom-color: rgba(0,0,0,0.07); }
`;
            document.head.appendChild(s);
        }

        function _build() {
            if (document.getElementById('zoe-voice-overlay')) {
                _el = document.getElementById('zoe-voice-overlay');
                return;
            }
            _injectStyles();
            _el = document.createElement('div');
            _el.id = 'zoe-voice-overlay';
            _el.innerHTML = `
                <div id="zvo-header">
                    <div id="zvo-orb-dot"></div>
                    <span id="zvo-status">Listening…</span>
                    <button id="zvo-close" aria-label="Close" title="Close">✕</button>
                </div>
                <div id="zvo-messages"></div>`;
            document.body.appendChild(_el);
            document.getElementById('zvo-close').addEventListener('click', () => dismiss(true));
            // Trigger visible transition on next frame
        }

        function _setStatus(text, dotClass) {
            const dot = document.getElementById('zvo-orb-dot');
            const statusEl = document.getElementById('zvo-status');
            if (dot) { dot.className = dotClass || ''; }
            if (statusEl) statusEl.textContent = text;
        }

        function _estate() { return window.ZoeEstateVoice || null; }

        function show() {
            if (_estate()) return; // estate renders voice state in its dock/surfaces
            if (!_el) _build();
            clearTimeout(_dismissTimer);
            _isVoiceSession = true;
            _el.style.display = 'flex';
            // Force reflow then animate in
            requestAnimationFrame(() => requestAnimationFrame(() => _el.classList.add('zvo-visible')));
        }

        function dismiss(manual) {
            if (_estate()) return;
            if (!_el) return;
            _isVoiceSession = false;
            clearTimeout(_dismissTimer);
            _el.classList.remove('zvo-visible');
            setTimeout(() => { if (_el) _el.style.display = 'none'; }, 300);
        }

        function addMessage(role, text) {
            if (_estate()) return null;
            if (!_el) _build();
            const msgs = document.getElementById('zvo-messages');
            if (!msgs) return null;
            const div = document.createElement('div');
            div.className = `zvo-msg ${role}`;
            div.textContent = text;
            msgs.appendChild(div);
            msgs.scrollTop = msgs.scrollHeight;
            return div;
        }

        function addThinkingDots() {
            if (_estate()) return null;
            if (!_el) _build();
            const msgs = document.getElementById('zvo-messages');
            if (!msgs) return null;
            const div = document.createElement('div');
            div.className = 'zvo-msg assistant zvo-dots';
            div.id = 'zvo-thinking';
            div.innerHTML = '<span></span><span></span><span></span>';
            msgs.appendChild(div);
            msgs.scrollTop = msgs.scrollHeight;
            return div;
        }

        function removeThinkingDots() {
            const el = document.getElementById('zvo-thinking');
            if (el) el.remove();
        }

        function clearMessages() {
            const msgs = document.getElementById('zvo-messages');
            if (msgs) msgs.innerHTML = '';
        }

        // State machine — also dispatches document events so the card overlay (dashboard.html) can react.
        function onListeningStarted() {
            const E = _estate();
            if (E) { E.listening(); document.dispatchEvent(new CustomEvent('zoe:voice:wake')); return; }
            if (!_el) _build();
            // Do NOT clear messages — preserve conversation history across wake words
            _setStatus('Listening…', 'listening');
            addMessage('status', '🎤 Listening…');
            show();
            document.dispatchEvent(new CustomEvent('zoe:voice:wake'));
        }

        function onTranscript(text) {
            const E = _estate();
            if (E) { E.transcript(text); return; }
            const msgs = document.getElementById('zvo-messages');
            if (msgs) {
                const statusMsgs = msgs.querySelectorAll('.zvo-msg.status');
                statusMsgs.forEach(m => m.remove());
            }
            if (text) addMessage('user', text);
        }

        function onThinking() {
            const E = _estate();
            if (E) { E.thinking(); document.dispatchEvent(new CustomEvent('zoe:voice:thinking')); return; }
            _setStatus('Thinking…', 'thinking');
            removeThinkingDots();
            addThinkingDots();
            document.dispatchEvent(new CustomEvent('zoe:voice:thinking'));
        }

        function onResponding(text, data) {
            const E = _estate();
            if (E) { E.responding(text, data || null); document.dispatchEvent(new CustomEvent('zoe:voice:responding', { detail: { text } })); return; }
            _setStatus('Responding…', 'responding');
            removeThinkingDots();
            if (text) {
                const existing = document.getElementById('zvo-responding');
                if (existing) {
                    existing.textContent = text;
                } else {
                    const div = addMessage('assistant', text);
                    if (div) div.id = 'zvo-responding';
                }
                const msgs = document.getElementById('zvo-messages');
                if (msgs) msgs.scrollTop = msgs.scrollHeight;
            }
            document.dispatchEvent(new CustomEvent('zoe:voice:responding', { detail: { text } }));
        }

        // `data` is the voice:done payload. It carries the "let's talk" flags
        // (conversation_mode / conversation_end) so the estate can hold the
        // answer on screen while a conversation is open.
        function onDone(data) {
            const E = _estate();
            if (E) { E.done(data || null); document.dispatchEvent(new CustomEvent('zoe:voice:done')); return; }
            _setStatus('Done', '');
            removeThinkingDots();
            clearTimeout(_dismissTimer);
            // No auto-dismiss — user taps ✕ to close, or overlay stays as conversation record
            document.dispatchEvent(new CustomEvent('zoe:voice:done'));
        }

        return { show, dismiss, onListeningStarted, onTranscript, onThinking, onResponding, onDone };
    })();

    // Expose VoiceOverlay globally so dashboard.html inline scripts can access it.
    window.VoiceOverlay = VoiceOverlay;

    // Provide ZoeVoiceCard so show_card UI actions display proper content instead
    // of falling back to the generic "Zoe" toast. Uses the existing VoiceOverlay.
    window.ZoeVoiceCard = {
        renderCard: function (cardType, cardData) {
            // Return the most descriptive available text field as plain string. NEVER
            // truncated: the Ask surface scrolls, and a card's text REPLACES the running
            // answer, so a slice here cut every long reply short (it was 300 chars).
            return String(cardData.text || cardData.summary || cardData.title || '');
        },
        showCard: function (text, _actions) {
            if (!text) return;
            // A card's text REPLACES the running answer rather than appending to it.
            VoiceOverlay.onResponding(text, { card: true });
            VoiceOverlay.onDone();
        },
        showBar: function (_text) { /* no-op */ },
    };

    function setOrbMode(mode) {
        // Drive the floating orb (orb-loader.js) if present
        const orb = document.getElementById('zoeOrb') || document.querySelector('.zoe-orb');
        if (orb) {
            orb.dataset.zoePanelMode = mode;
            orb.classList.remove('listening', 'thinking', 'responding', 'ambient');
            if (mode !== 'ambient') orb.classList.add(mode);
        }
        // Also drive the nav bar orb dot — visible on every touch page
        const navDot = document.getElementById('ztm-orb-dot');
        if (navDot) {
            navDot.classList.remove('orb-listening', 'orb-thinking', 'orb-responding');
            if (mode !== 'ambient') navDot.classList.add('orb-' + mode);
        }
    }

    function hidePinPad() {
        const el = document.getElementById('zoePanelPinPad');
        if (el) el.remove();
    }

    function redirectToTouchLogin(challenge) {
        const panelId = state.panelId || getPanelId();
        try {
            if (challenge && challenge.challenge_id) {
                sessionStorage.setItem('zoe_panel_auth_challenge', JSON.stringify({
                    challenge_id: challenge.challenge_id,
                    panel_id: panelId,
                    action_context: challenge.action_context || challenge.reason || 'Enter PIN',
                }));
            }
            sessionStorage.setItem('zoe_redirect_after_login', window.location.pathname + window.location.search);
        } catch (_) {
            // Non-fatal.
        }
        // The estate (touch/home.html) carries its own who+PIN unlock card, and
        // that card REPLACED the standalone login page — see "estate-native who
        // + PIN unlock (replaces the old login page)" in home.html. Navigating
        // away from the estate therefore dumps the user on the retired screen
        // mid-conversation, which is exactly what a voice-forced login did.
        // Prefer the in-place card wherever the host page offers one: it reads
        // the same `zoe_panel_auth_challenge` stashed above and answers the same
        // endpoint, so the held voice turn still replays. Pages without the card
        // (desktop) keep the navigation fallback.
        if (typeof window.__showAuthCard === 'function') {
            try {
                window.__showAuthCard();
                return;
            } catch (_) {
                // Card failed to open — fall through to the standalone page.
            }
        }
        const suffix = panelId ? `?panel_id=${encodeURIComponent(panelId)}` : '';
        window.location.assign(`/touch/index.html${suffix}`);
    }

    function connectPushWebSocket() {
        try {
            const protocol = window.location.protocol === 'https:' ? 'wss:' : 'ws:';
            const panelId = state.panelId;
            const panelParam = panelId ? `?panel_id=${encodeURIComponent(panelId)}` : '';
            const url = `${protocol}//${window.location.host}/ws/push${panelParam}`;
            const ws = new WebSocket(url);
            state.pushWs = ws;
            ws.onmessage = (event) => {
                state.pushLastRxAt = Date.now();   // any frame (a pong included) proves the socket is alive
                try {
                    const msg = JSON.parse(event.data);
                    if (msg.type === 'connected') {
                        state.pushPanelId = String(msg.panel_id || '').trim();
                    }
                    // js/touch-alarms.js: the hello (capability + seq baseline) and the alarm ring push/beat. They carry no
                    // alarm detail; the page re-reads /api/alarms/ringing itself. Its poll is the safety net.
                    if (msg.type === 'connected' || msg.type === 'alarms_ringing_changed' || msg.type === 'alarms_ringing_beat') {
                        try { window.dispatchEvent(new CustomEvent('zoe:push-frame', { detail: msg })); } catch (_) { /* ignore */ }
                    }
                    if (msg.type === 'panel_pin_request' && msg.data) {
                        const d = (msg.data && msg.data.data) ? msg.data.data : msg.data;
                        const actionId = String((d && d.challenge_id) || '').trim() || ('push_pin_' + Date.now());
                        if (panelMatchesAuthTarget(d.panel_id)) {
                            executeAction({
                                id: `push_pin_${actionId}`,
                                action_type: 'panel_request_auth',
                                payload: {
                                    challenge_id: d.challenge_id,
                                    panel_id: d.panel_id,
                                    action_context: d.action_context || d.reason || 'Enter PIN',
                                },
                            }).then((result) => {
                                if (result && result.status && !String(result.status).startsWith('failed')) return;
                                redirectToTouchLogin(d);
                            }).catch(() => {
                                redirectToTouchLogin(d);
                            });
                        }
                    }
                    if (msg.type === 'panel_pin_result' && msg.data) {
                        const d = msg.data;
                        // Auth RESULT must be explicitly addressed to this panel — never
                        // act on an unaddressed result (it would flash/dismiss the PIN pad
                        // on every kiosk). Require a present id that matches an alias.
                        if (d.panel_id && panelMatchesAuthTarget(d.panel_id)) {
                            hidePinPad();
                            // The estate's own card (see redirectToTouchLogin) must drop too
                            // once the challenge is settled, or an answered PIN leaves it up.
                            if (d.status === 'approved' && typeof window.__hideAuthCard === 'function') {
                                try { window.__hideAuthCard(); } catch (_) { /* non-fatal */ }
                            }
                            showToast(d.status === 'approved' ? 'Authorised' : 'Not authorised');
                        }
                    }
                    // Back-compat bridge: panel_state events from either legacy daemon or HA ingress.
                    if (msg.type === 'panel_state' && msg.data) {
                        const d = msg.data;
                        if (addressedToThisPanel(msg) || panelMatchesStrict(d.panel_id)) {
                            if (d.state === 'listening') {
                                setOrbMode('listening');
                                VoiceOverlay.onListeningStarted();
                            }
                        }
                    }
                    // Panel voice session (ZOE_VOICE_SESSION): the "<name> · voice" badge and the private result
                    // cards. These carry ONE member's data, so unlike voice:* an absent panel_id is NOT "any panel":
                    // the frame must name this panel. Relayed as window events for js/touch-voice-session.js; a page
                    // without that script ignores them, exactly as before (unknown types always fell through).
                    // voice_screen ("show me my contacts", ZOE_VOICE_SESSION_SCREENS) switches THIS page's screen in place; same rule.
                    if (msg.type === 'voice_session' || msg.type === 'voice_card' || msg.type === 'voice_screen') {
                        const _vsd = msg.data || {};
                        const _vsPanel = String(_vsd.panel_id || '').trim();
                        // ZOE_VOICE_SESSION_SCREENS tags each voice_session frame with its session's id (`session`): a `closed` for a
                        // session this page is not showing (an older one, arriving late) is dropped, so it can never take down the newer
                        // session. Untagged frames (flag off) pass exactly as before.
                        let _vsStale = false;
                        if (msg.type === 'voice_session' && _vsd.session != null && _vsPanel && panelMatches(_vsPanel)) {
                            const _sess = String(_vsd.session);
                            if (_vsd.state === 'closed') {
                                if (state.voiceSessionId != null && state.voiceSessionId !== _sess) _vsStale = true;
                                else state.voiceSessionId = null;
                            } else if (_vsd.state === 'open' || _vsd.state === 'renewed') {
                                state.voiceSessionId = _sess;
                            }
                        }
                        if (!_vsStale && _vsPanel && panelMatches(_vsPanel)) {
                            try {
                                window.dispatchEvent(new CustomEvent(
                                    msg.type === 'voice_session' ? 'zoe:voice-session'
                                        : (msg.type === 'voice_card' ? 'zoe:voice-card' : 'zoe:voice-screen'),
                                    { detail: _vsd }
                                ));
                            } catch (_vsErr) { /* ignore */ }
                        }
                    }
                    // A composed card for a spoken answer that has no built screen (server flag ZOE_PANEL_COMPOSE,
                    // zoe-data panel_compose.py). It belongs to ONE turn on ONE panel: a frame that does not NAME this
                    // panel is dropped. Relayed for touch/home.html (ZoeEstateVoice.card), which decides whether the
                    // turn it belongs to is still the one on screen; a page without that handler ignores it.
                    if (msg.type === 'panel_card') {
                        const _pcData = msg.data || {};
                        const _pcPanel = String(_pcData.panel_id || '').trim();
                        if (_pcPanel && panelMatches(_pcPanel)) {
                            try {
                                window.dispatchEvent(new CustomEvent('zoe:panel-card', { detail: _pcData }));
                            } catch (_pcErr) { /* ignore */ }
                        }
                    }
                    // Voice enrolment on the talk screen ("Zoe, learn my voice"): the phrase to say, the step counter and a tick,
                    // pushed only to the panel whose daemon is running the enrolment. Like voice_session, a frame that does not NAME
                    // this panel is dropped (absent is not "any panel"). Relayed for js/touch-voice-enroll.js; a page without that
                    // script ignores it. Transient: nothing here is stored.
                    if (msg.type === 'voice_enroll') {
                        const _veData = msg.data || {};
                        const _vePanel = String(_veData.panel_id || '').trim();
                        if (_vePanel && panelMatches(_vePanel)) {
                            try {
                                window.dispatchEvent(new CustomEvent('zoe:voice-enroll', { detail: _veData }));
                            } catch (_veErr) { /* ignore */ }
                        }
                    }
                    // Voice state machine — drive orb + conversation overlay from backend events.
                    // Panel-ID filter (A11): a voice:* frame is a turn on ONE panel. Act only when the server sent it
                    // on this panel's own channel, or it names this panel. A missing or unknown panel id is refused,
                    // never "any panel" - with a second panel that showed panel B's transcripts on panel A.
                    if (msg.type && msg.type.startsWith('voice:')) {
                        const _vPanel = msg.data && msg.data.panel_id;
                        if (!(addressedToThisPanel(msg) || panelMatchesStrict(_vPanel))) {
                            // Event belongs to a different (or an unnamed) panel — ignore entirely.
                        } else {
                            if (msg.type === 'voice:listening_started') {
                                setOrbMode('listening');
                                if (typeof zoeAmbient !== 'undefined' && zoeAmbient.exit) zoeAmbient.exit();
                                document.dispatchEvent(new CustomEvent('zoe:voice:wake'));
                                VoiceOverlay.onListeningStarted();
                            }
                            if (msg.type === 'voice:transcript') {
                                const _tText = (msg.data && msg.data.text) ? msg.data.text : '';
                                VoiceOverlay.onTranscript(_tText);
                                if (_tText) document.dispatchEvent(new CustomEvent('zoe:voice:transcript', { detail: { text: _tText } }));
                            }
                            if (msg.type === 'voice:thinking') {
                                setOrbMode('thinking');
                                VoiceOverlay.onThinking();
                            }
                            if (msg.type === 'voice:responding') {
                                setOrbMode('responding');
                                const text = (msg.data && msg.data.text) ? msg.data.text : '';
                                VoiceOverlay.onResponding(text, msg.data || null);
                                if (text && typeof showAmbientStatus === 'function') {
                                    showAmbientStatus(text);
                                }
                            }
                            if (msg.type === 'voice:done') {
                                setOrbMode('ambient');
                                VoiceOverlay.onDone(msg.data || null);
                            }
                        }
                    }
                    // Instant UI action delivery.
                    if (msg.type === 'ui_action' && msg.data) {
                        const action = msg.data.action || msg.data;
                        // Panel-ID filter: ignore events targeting a different panel.
                        // Events with no panel_id are global and always processed.
                        const _uiActionPanel = (action && action.panel_id) || (msg.data && msg.data.panel_id);
                        if (!(addressedToThisPanel(msg) || panelMatches(_uiActionPanel))) {
                            // Event belongs to a different panel — ignore entirely.
                        } else if (action && action.action_type) {
                            // A pushed navigate carries the server's row id as `action_id` only. Without this it got a
                            // local push_ id and was never acked, so the server could not tell a page that ran its voice
                            // navigates from one that had stopped (2026-11-26). Navigates only: every other pushed
                            // action keeps its push_ id (a row still queued is run and acked by the poll, as before).
                            if (!action.id && action.action_id && (action.action_type === 'panel_navigate' || action.action_type === 'panel_navigate_fullscreen')) action.id = String(action.action_id);
                            if (!action.id) action.id = 'push_' + Date.now();
                            executeAction(action).then(r => { if (action.id && !action.id.startsWith('push_')) ackAction(action.id, r); }).catch(() => {});
                        }
                    }
                } catch (e) {
                    /* ignore */
                }
            };
            ws.onopen = () => {
                state.pushAttempts = 0;
                state.pushLastRxAt = Date.now();
                try { ws.send('ping'); } catch (e) { /* ignore */ }
                startPushPing(ws);
                // a push may have been missed while the socket was down: a drawn just-added card re-checks itself by id
                if (window.__zoeItemCard) { try { window.__zoeItemCard.recheck(); } catch (e) { /* ignore */ } }
            };
            ws.onclose = () => {
                if (state.pushWs !== ws) return;   // a newer socket already replaced this one
                if (state.pushPing) { clearInterval(state.pushPing); state.pushPing = null; }
                state.pushWs = null;
                try { window.dispatchEvent(new CustomEvent('zoe:push-closed')); } catch (_) { /* ignore */ }
                schedulePushReconnect();
            };
        } catch (e) {
            console.warn('Zoe touch: WebSocket push unavailable', e);
            schedulePushReconnect();
        }
    }

    // Keepalive + heartbeat watchdog for the fallback socket: a ping every PUSH_PING_MS, and if no
    // frame at all has arrived for PUSH_STALE_MS the socket is dead whatever readyState says.
    function startPushPing(ws) {
        if (state.pushPing) clearInterval(state.pushPing);
        state.pushPing = setInterval(() => {
            try {
                if (ws.readyState !== 1) return;
                if (state.pushWs === ws && pushSocketStale()) {
                    console.warn('[executor] push socket silent; replacing it');
                    restartFallbackPushSocket();
                    return;
                }
                ws.send('ping');
            } catch (e) { /* ignore */ }
        }, PUSH_PING_MS);
    }

    // Exponential backoff, capped (never a retry limit): a dead server must not be hammered, and a
    // panel must never stay deaf for longer than the cap once it is back.
    function schedulePushReconnect() {
        if (state.unloading || state.pushRetry || state.pushStopped) return;
        state.pushAttempts += 1;
        const delay = Math.min(1000 * Math.pow(2, state.pushAttempts), PUSH_RETRY_MAX_MS);
        state.pushRetry = setTimeout(() => {
            state.pushRetry = null;
            if (!state.unloading) connectPushWebSocket();
        }, delay);
    }

    function resolveSelector(selector) {
        if (!selector || typeof selector !== 'string') return null;
        try {
            return document.querySelector(selector);
        } catch (e) {
            return null;
        }
    }

    async function executeAction(action) {
        const actionType = action.action_type;
        const payload = action.payload || {};
        resetAutoHomeTimer(`action:${actionType}`);

        if (!ACTION_TYPES.has(actionType)) {
            return { status: 'blocked', error_code: 'unsupported_action', error_message: `Unsupported action: ${actionType}` };
        }

        try {
            if (actionType === 'navigate') {
                const page = payload.page || payload.path || payload.url;
                if (!page) return { status: 'failed', error_code: 'missing_page', error_message: 'Missing page/path for navigate' };
                if (actionIsVoiceTriggered(action, payload)) armAutoHomeTimer('voice:navigate');
                else disarmAutoHomeTimer('non-voice:navigate');
                showToast(`Navigating to ${page}`);
                // 800 ms delay — long enough for the ack fetch (keepalive) to fire before the
                // page unloads, preventing the action from staying stuck in 'queued' status.
                setTimeout(() => { window.location.href = page; }, 800);
                return { status: 'success' };
            }

            if (actionType === 'handoff_update') {
                // Relay to the estate's authCard (touch/home.html), which paints
                // only the handoff it is showing. Its push_ id keeps it out of
                // the ui-action ledger.
                window.dispatchEvent(new CustomEvent('zoe:handoff', { detail: payload }));
                return { status: 'success' };
            }

            if (actionType === 'notify') {
                showToast(payload.message || payload.title || 'Action completed');
                return { status: 'success' };
            }

            if (actionType === 'refresh') {
                showToast('Refreshing data');
                setTimeout(() => window.location.reload(), 120);
                return { status: 'success' };
            }

            if (actionType === 'focus') {
                const el = resolveSelector(payload.selector);
                if (!el) return { status: 'failed', error_code: 'selector_not_found', error_message: 'Focus selector not found' };
                el.focus();
                return { status: 'success' };
            }

            if (actionType === 'fill') {
                const el = resolveSelector(payload.selector);
                if (!el) return { status: 'failed', error_code: 'selector_not_found', error_message: 'Fill selector not found' };
                el.value = payload.value != null ? String(payload.value) : '';
                el.dispatchEvent(new Event('input', { bubbles: true }));
                el.dispatchEvent(new Event('change', { bubbles: true }));
                return { status: 'success' };
            }

            if (actionType === 'click' || actionType === 'submit') {
                const el = resolveSelector(payload.selector);
                if (!el) return { status: 'failed', error_code: 'selector_not_found', error_message: 'Click selector not found' };
                el.click();
                return { status: 'success' };
            }

            if (actionType === 'panel_navigate' || actionType === 'panel_navigate_fullscreen') {
                if (!panelMatches(payload.panel_id)) {
                    return { status: 'skipped', error_code: 'wrong_panel' };
                }
                let url = payload.url || payload.page || payload.path;
                if (!url) return { status: 'failed', error_code: 'missing_url', error_message: 'Missing url for panel_navigate' };
                // Preserve kiosk and panel_id query params across navigation.
                const cur = new URLSearchParams(window.location.search);
                const dest = new URL(url, window.location.origin);
                if (cur.has('kiosk') && !dest.searchParams.has('kiosk')) dest.searchParams.set('kiosk', cur.get('kiosk'));
                if (cur.has('panel_id') && !dest.searchParams.has('panel_id')) dest.searchParams.set('panel_id', cur.get('panel_id'));
                url = dest.pathname + dest.search;
                const current = new URL(window.location.href);
                const samePath = current.pathname === dest.pathname;
                const sameQuery = current.searchParams.toString() === dest.searchParams.toString();
                // No-op when already on the target page to avoid unnecessary reload flicker.
                if (samePath && sameQuery) {
                    return { status: 'skipped', error_code: 'already_on_page' };
                }
                if (actionIsVoiceTriggered(action, payload)) armAutoHomeTimer(`voice:${actionType}`);
                else disarmAutoHomeTimer(`non-voice:${actionType}`);
                const label = payload.label || url;
                showToast(String(label).slice(0, 120));
                // 800 ms delay — lets the ack (keepalive) complete before page unloads.
                setTimeout(() => { window.location.assign(url); }, 800);
                return { status: 'success' };
            }

            if (actionType === 'panel_clear') {
                hidePanelOverlay();
                setOrbMode('ambient');
                if (payload.return_url) {
                    setTimeout(() => { window.location.assign(payload.return_url); }, 150);
                } else {
                    showToast('Panel cleared');
                }
                return { status: 'success' };
            }

            if (actionType === 'panel_show_fullscreen') {
                const b64 = payload.image_base64;
                if (!b64) return { status: 'failed', error_code: 'missing_image', error_message: 'Missing image_base64' };
                showPanelFullscreenImage(String(b64), payload.caption || '');
                return { status: 'success' };
            }

            if (actionType === 'panel_browser_frame') {
                const url = payload.url;
                if (!url) return { status: 'failed', error_code: 'missing_url', error_message: 'Missing url for browser frame' };
                const root = ensurePanelOverlay();
                root.innerHTML = '';
                const frame = document.createElement('iframe');
                frame.title = 'Zoe browser';
                frame.style.cssText = 'width:96vw;height:88vh;border:none;border-radius:8px;background:#fff;';
                frame.src = url;
                const bar = document.createElement('div');
                bar.style.cssText = 'display:flex;justify-content:flex-end;padding:8px;width:100%;';
                const close = document.createElement('button');
                close.type = 'button';
                close.textContent = 'Close';
                close.style.cssText = 'padding:10px 18px;border-radius:10px;border:none;background:#7B61FF;color:#fff;';
                close.onclick = () => hidePanelOverlay();
                bar.appendChild(close);
                root.appendChild(bar);
                root.appendChild(frame);
                root.style.display = 'flex';
                root.style.flexDirection = 'column';
                return { status: 'success' };
            }

            if (actionType === 'panel_announce') {
                const text = payload.message || payload.text;
                if (!text) return { status: 'failed', error_code: 'missing_message', error_message: 'Missing message for announce' };
                // Visual contract unchanged: toast shown = status success. Browser
                // TTS stays a best-effort bonus (the real speaker is the Pi voice
                // daemon's announcement queue, P-W2.3) — but the ack's event_data
                // now carries the TRUE audio outcome so the ledger can't report
                // "success" for a silent announce again (the W2 false-success bug:
                // the kiosk guest's /api/voice/speak 401 was swallowed here).
                showToast(String(text).slice(0, 160));
                if (payload.mode) setOrbMode(payload.mode === 'listening' ? 'listening' : 'ambient');
                let tts = 'no_audio';
                try {
                    const r = await api('/api/voice/speak', {
                        method: 'POST',
                        body: JSON.stringify({ text: String(text).slice(0, 1200) }),
                    });
                    if (!r.ok) {
                        tts = `http_${r.status}`;
                    } else {
                        const j = await r.json();
                        const b64 = j.audio_base64;
                        if (b64) {
                            const ct = j.content_type || 'audio/wav';
                            const bin = atob(b64);
                            const bytes = new Uint8Array(bin.length);
                            for (let i = 0; i < bin.length; i++) bytes[i] = bin.charCodeAt(i);
                            const blob = new Blob([bytes], { type: ct });
                            const audio = new Audio(URL.createObjectURL(blob));
                            try {
                                await audio.play();
                                tts = 'played';
                            } catch (_) {
                                tts = 'autoplay_blocked';
                            }
                        }
                    }
                } catch (_) {
                    tts = 'error';
                }
                return { status: 'success', event_data: { tts } };
            }

            if (actionType === 'panel_set_mode') {
                const mode = (payload.mode || 'ambient').toLowerCase();
                const validModes = ['listening', 'thinking', 'responding', 'ambient'];
                const safeMode = validModes.includes(mode) ? mode : 'ambient';
                setOrbMode(safeMode);
                const toastMap = { listening: 'Listening…', thinking: 'Thinking…', responding: 'Responding…', ambient: 'Ready' };
                showToast(toastMap[safeMode] || 'Ready');
                return { status: 'success' };
            }

            if (actionType === 'panel_request_auth') {
                if (payload.challenge_id) {
                    disarmAutoHomeTimer('auth-required');
                    if (!panelMatchesAuthTarget(payload.panel_id)) {
                        return { status: 'skipped', error_code: 'wrong_panel' };
                    }
                    const challengeId = String(payload.challenge_id);
                    if (state.seenAuthChallenges.has(challengeId)) {
                        return { status: 'skipped', error_code: 'duplicate_challenge' };
                    }
                    rememberAuthChallenge(challengeId);
                    redirectToTouchLogin({
                        challenge_id: challengeId,
                        action_context: payload.action_context || payload.reason || 'Enter PIN'
                    });
                    return { status: 'success' };
                }
                return { status: 'blocked', error_code: 'no_challenge', error_message: 'panel_request_auth needs challenge_id from server' };
            }

            // ── Smart home overlay ─────────────────────────────────────────
            if (actionType === 'panel_show_smart_home') {
                showSmartHomeOverlay(payload);
                return { status: 'success' };
            }

            // ── Media now-playing overlay ──────────────────────────────────
            if (actionType === 'panel_show_media') {
                showMediaOverlay(payload);
                return { status: 'success' };
            }

            if (actionType === 'panel_show_research_report') {
                showResearchReportOverlay(payload.package || {});
                return { status: 'success' };
            }

            // The just-added item card (server flag per item type): content-free open / changed / removed / close for the
            // estate's card, which fetches the item by id. A host without the card ignores it.
            if (actionType === 'panel_item_card') {
                if (!panelMatches(payload.panel_id)) {
                    return { status: 'skipped', error_code: 'wrong_panel' };
                }
                return window.__zoeItemCard && window.__zoeItemCard.push(payload)
                    ? { status: 'success' } : { status: 'skipped', error_code: 'no_card' };
            }

            // ── Full-screen interactive action form ────────────────────────
            if (actionType === 'panel_show_action_form') {
                if (!panelMatches(payload.panel_id)) {
                    return { status: 'skipped', error_code: 'wrong_panel' };
                }
                showActionFormOverlay(payload);
                return { status: 'success' };
            }

            if (actionType === 'panel_update_field') {
                if (!panelMatches(payload.panel_id)) {
                    return { status: 'skipped', error_code: 'wrong_panel' };
                }
                const ok = updateActionFormField(payload.field, payload.value != null ? String(payload.value) : '');
                return ok
                    ? { status: 'success' }
                    : { status: 'failed', error_code: 'no_active_form', error_message: 'No active action form or unknown field' };
            }

            if (actionType === 'panel_list_update') {
                if (!panelMatches(payload.panel_id)) {
                    return { status: 'skipped', error_code: 'wrong_panel' };
                }
                const ok = updateActionFormList(payload.op, payload.item, payload.items);
                return ok
                    ? { status: 'success' }
                    : { status: 'failed', error_code: 'no_active_list_form', error_message: 'No active shopping list form' };
            }

            if (actionType === 'panel_close_action_form') {
                if (!panelMatches(payload.panel_id)) {
                    return { status: 'skipped', error_code: 'wrong_panel' };
                }
                _closeActionForm();
                return { status: 'success' };
            }

            // ── Dismiss ambient/screensaver ────────────────────────────────
            if (actionType === 'panel_dismiss_ambient') {
                if (typeof zoeAmbient !== 'undefined' && zoeAmbient.exit) zoeAmbient.exit();
                document.getElementById('zoe-ambient-overlay')?.classList.remove('active');
                return { status: 'success' };
            }

            // ── Google Home-style response card ────────────────────────────
            if (actionType === 'show_card') {
                // Ignore cards targeting a different panel.
                if (!panelMatches(payload.panel_id)) {
                    return { status: 'skipped', error_code: 'wrong_panel' };
                }
                const cardType = payload.type || 'answer';
                const cardData = payload.data || {};
                const cardActions = payload.actions || [];
                if (window.ZoeVoiceCard && typeof window.ZoeVoiceCard.showCard === 'function') {
                    const html = window.ZoeVoiceCard.renderCard(cardType, cardData);
                    window.ZoeVoiceCard.showCard(html, cardActions);
                    window.ZoeVoiceCard.showBar('');
                } else {
                    showToast((cardData.text || cardData.summary || cardData.title || 'Zoe').slice(0, 80));
                }
                return { status: 'success' };
            }

            // ── Open a creation form on the current page ───────────────────
            if (actionType === 'panel_open_form') {
                // Ignore form actions targeting a different panel.
                if (!panelMatches(payload.panel_id)) {
                    return { status: 'skipped', error_code: 'wrong_panel' };
                }
                const form = payload.form || '';
                const prefill = payload.prefill || {};
                // Dismiss screensaver if active.
                if (typeof zoeAmbient !== 'undefined' && zoeAmbient.exit) zoeAmbient.exit();
                // Delegate to the page's form hook if registered.
                if (window.ZOE_OPEN_FORM && typeof window.ZOE_OPEN_FORM === 'function') {
                    window.ZOE_OPEN_FORM(form, prefill);
                    return { status: 'success' };
                }
                return { status: 'blocked', error_code: 'no_form_hook', error_message: 'Page does not expose ZOE_OPEN_FORM' };
            }

            // ── Stream text into a form element (typewriter effect) ────────
            if (actionType === 'panel_stream_text') {
                const selector = payload.selector;
                const text = String(payload.text || '');
                const append = payload.append !== false;
                const delay = Number(payload.char_delay_ms || 18);
                const el = resolveSelector(selector);
                if (!el) return { status: 'failed', error_code: 'selector_not_found', error_message: `panel_stream_text: ${selector} not found` };
                el.focus();
                let base = append ? (el.value || el.textContent || '') : '';
                let i = 0;
                function typeNext() {
                    if (i >= text.length) {
                        el.dispatchEvent(new Event('input', { bubbles: true }));
                        el.dispatchEvent(new Event('change', { bubbles: true }));
                        return;
                    }
                    if ('value' in el) {
                        el.value = base + text.slice(0, i + 1);
                    } else {
                        el.textContent = base + text.slice(0, i + 1);
                    }
                    el.scrollTop = el.scrollHeight;
                    i++;
                    setTimeout(typeNext, delay);
                }
                typeNext();
                return { status: 'success' };
            }

            if (actionType === 'highlight' || actionType === 'open_panel' || actionType === 'create_record' || actionType === 'update_record' || actionType === 'delete_record') {
                // Deterministic/no-risk local behavior only. Unknown commands are blocked.
                if (actionType === 'highlight' && payload.selector) {
                    const el = resolveSelector(payload.selector);
                    if (el) {
                        const prev = el.style.outline;
                        el.style.outline = '2px solid #7B61FF';
                        setTimeout(() => { el.style.outline = prev; }, 1800);
                        return { status: 'success' };
                    }
                }
                return {
                    status: 'blocked',
                    error_code: 'manual_required',
                    error_message: `${actionType} requires module-specific executor mapping`,
                };
            }

            return { status: 'blocked', error_code: 'not_implemented', error_message: `${actionType} not implemented` };
        } catch (e) {
            return { status: 'failed', error_code: 'execution_error', error_message: String(e) };
        }
    }

    async function ackAction(actionId, result) {
        // keepalive: true ensures this fetch completes even if the page navigates away,
        // which is critical for navigate/panel_navigate actions that change the page
        // before the ack response can arrive.
        const body = JSON.stringify({
            status: result.status,
            error_code: result.error_code || null,
            error_message: result.error_message || null,
            // Handler-reported real outcome (e.g. panel_announce's TTS truth,
            // P-W2.3) — lands in the ledger's event_data as `result`.
            event_data: result.event_data || undefined,
            ui_context: buildContext(),
            panel_id: state.panelId,
        });
        const session = getDataApiSession();
        const headers = { 'Content-Type': 'application/json' };
        if (session && session.session_id) headers['X-Session-ID'] = session.session_id;
        try {
            await fetch(`/api/ui/actions/${actionId}/ack`, {
                method: 'POST',
                headers,
                body,
                keepalive: true,
                signal: requestTimeout(8000),
            });
        } catch (_) {
            // Non-fatal — action may stay queued but panel will auto-expire it server-side.
        }
    }

    async function pollActions() {
        if (state.processing) return;
        state.processing = true;
        try {
            const res = await api(`/api/ui/actions/pending?panel_id=${encodeURIComponent(state.panelId)}&limit=10`);
            if (!res.ok) {
                handlePanelAuthFailure(res, 'poll');
                return;
            }
            const data = await res.json();
            const actions = Array.isArray(data.actions) ? data.actions : [];
            for (const action of actions) {
                if (!action || !action.id) continue;
                const attemptKey = `${action.id}:${Number(action.retry_count || 0)}`;
                if (state.seenActions.has(attemptKey)) continue;
                state.seenActions.add(attemptKey);
                const result = await executeAction(action);
                await ackAction(action.id, result);
            }
        } catch (e) {
            // polling retries on next interval
        } finally {
            state.processing = false;
        }
    }

    // Register with the Service Worker so it can drive panel navigation even
    // after this page navigates away (SW persists across all page transitions).
    function stopServiceWorkerPanelPoll() {
        try {
            if (!('serviceWorker' in navigator)) return;
            navigator.serviceWorker.ready.then((reg) => {
                const targets = [navigator.serviceWorker.controller, reg && reg.active]
                    .filter((sw, i, arr) => sw && arr.indexOf(sw) === i);
                targets.forEach((sw) => sw.postMessage({ type: 'STOP_PANEL_POLL' }));
            }).catch(() => {});
        } catch (_) { /* never let cleanup break page boot */ }
    }

    function registerWithServiceWorker() {
        if (!('serviceWorker' in navigator)) return;
        startServiceWorkerPanelPoll();

        // Listen for SW-forwarded actions (non-navigation actions that the SW can't handle)
        navigator.serviceWorker.addEventListener('message', (event) => {
            const msg = event.data;
            if (msg && msg.type === 'SW_PANEL_ACTION' && msg.action) {
                const action = msg.action;
                const actionId = action.id || action.action_id;
                if (actionId) {
                    const key = `${actionId}:${Number(action.retry_count || 0)}`;
                    if (state.seenActions.has(key)) {
                        return;
                    }
                    state.seenActions.add(key);
                }
                executeAction(action).then((result) => {
                    if (actionId) ackAction(actionId, result);
                }).catch(() => {});
            }
            // The SW's own poll got a 401: the session it was handed is dead. It keeps
            // polling as a guest; the page owns the session, so it re-mints and re-sends
            // START_PANEL_POLL (a 401 never stops a panel service).
            if (msg && msg.type === 'SW_PANEL_AUTH_EXPIRED') {
                recoverPanelSession('service worker poll refused: HTTP 401', { refusedSessionId: msg.sessionId }).catch(() => {});
            }
            // SW requests a hard reload
            if (msg && msg.type === 'SW_RELOAD') {
                window.location.reload();
            }
        });
    }

    // ── Smart Home Overlay ────────────────────────────────────────────────────
    function showSmartHomeOverlay(payload) {
        document.getElementById('zoe-sh-overlay')?.remove();
        const entities = payload.entities || [];
        const dismissMs = (payload.dismiss_after || 30) * 1000;

        const overlay = document.createElement('div');
        overlay.id = 'zoe-sh-overlay';
        overlay.style.cssText = `
            position:fixed;inset:0;z-index:8000;background:rgba(10,10,26,0.95);
            display:flex;flex-direction:column;align-items:center;justify-content:center;
            padding:32px;gap:16px;font-family:inherit;
        `;

        const title = document.createElement('h2');
        title.textContent = payload.title || 'Smart Home';
        title.style.cssText = 'color:#fff;font-weight:300;font-size:28px;margin:0 0 8px;';
        overlay.appendChild(title);

        const grid = document.createElement('div');
        grid.style.cssText = 'display:grid;grid-template-columns:repeat(auto-fill,minmax(140px,1fr));gap:12px;max-width:680px;width:100%;';

        (entities.length ? entities : []).forEach(ent => {
            const btn = document.createElement('button');
            const isOn = (ent.state || '').toLowerCase() === 'on';
            btn.style.cssText = `
                background:${isOn ? 'rgba(103,126,234,0.3)' : 'rgba(255,255,255,0.07)'};
                border:1px solid ${isOn ? 'rgba(103,126,234,0.6)' : 'rgba(255,255,255,0.15)'};
                color:#fff;border-radius:12px;padding:16px 12px;cursor:pointer;
                font-size:14px;text-align:center;transition:all 0.2s;
            `;
            btn.innerHTML = `<div style="font-size:24px;margin-bottom:6px">${escHtml(ent.icon || (isOn ? '💡' : '⚫'))}</div><div>${escHtml(ent.name || ent.entity_id)}</div>`;
            btn.onclick = async () => {
                try {
                    await fetch('/api/ha/control', {
                        method: 'POST',
                        headers: { 'Content-Type': 'application/json' },
                        body: JSON.stringify({ entity_id: ent.entity_id, action: 'toggle' }),
                        signal: requestTimeout(8000),
                    });
                    btn.style.background = isOn ? 'rgba(255,255,255,0.07)' : 'rgba(103,126,234,0.3)';
                } catch (_) { showToast('Control failed'); }
            };
            grid.appendChild(btn);
        });

        if (!entities.length) {
            const msg = document.createElement('p');
            msg.textContent = 'No entities available';
            msg.style.color = 'rgba(255,255,255,0.5)';
            grid.appendChild(msg);
        }
        overlay.appendChild(grid);

        const close = document.createElement('button');
        close.textContent = 'Close';
        close.style.cssText = 'margin-top:16px;padding:10px 32px;border:1px solid rgba(255,255,255,0.3);background:transparent;color:#fff;border-radius:8px;cursor:pointer;font-size:15px;';
        close.onclick = () => overlay.remove();
        overlay.appendChild(close);

        document.body.appendChild(overlay);
        if (dismissMs > 0) setTimeout(() => overlay.remove(), dismissMs);
    }

    // ── Media Now-Playing Overlay ─────────────────────────────────────────────
    function showMediaOverlay(payload) {
        document.getElementById('zoe-media-overlay')?.remove();
        const dismissMs = (payload.dismiss_after || 20) * 1000;

        const overlay = document.createElement('div');
        overlay.id = 'zoe-media-overlay';
        overlay.style.cssText = `
            position:fixed;inset:0;z-index:8000;
            background:rgba(10,10,26,0.95);
            display:flex;flex-direction:column;align-items:center;justify-content:center;
            padding:40px;gap:20px;font-family:inherit;
        `;

        if (payload.album_art) {
            const img = document.createElement('img');
            img.src = payload.album_art;
            img.style.cssText = 'width:180px;height:180px;border-radius:12px;object-fit:cover;box-shadow:0 8px 32px rgba(0,0,0,0.5);';
            overlay.appendChild(img);
        }

        const title = document.createElement('div');
        title.textContent = payload.title || 'Now Playing';
        title.style.cssText = 'color:#fff;font-size:24px;font-weight:300;text-align:center;';
        overlay.appendChild(title);

        if (payload.artist) {
            const artist = document.createElement('div');
            artist.textContent = payload.artist;
            artist.style.cssText = 'color:rgba(255,255,255,0.6);font-size:16px;';
            overlay.appendChild(artist);
        }

        if (payload.entity_id) {
            const controls = document.createElement('div');
            controls.style.cssText = 'display:flex;gap:16px;margin-top:8px;';
            [['⏮', 'previous'], ['⏯', 'toggle'], ['⏭', 'next']].forEach(([icon, action]) => {
                const btn = document.createElement('button');
                btn.textContent = icon;
                btn.style.cssText = 'font-size:28px;background:transparent;border:none;color:#fff;cursor:pointer;padding:8px;';
                btn.onclick = () => fetch('/api/ha/control', {
                    method: 'POST',
                    headers: { 'Content-Type': 'application/json' },
                    body: JSON.stringify({ entity_id: payload.entity_id, action }),
                    signal: requestTimeout(8000),
                }).catch(() => {});
                controls.appendChild(btn);
            });
            overlay.appendChild(controls);
        }

        const close = document.createElement('button');
        close.textContent = 'Close';
        close.style.cssText = 'margin-top:8px;padding:8px 28px;border:1px solid rgba(255,255,255,0.3);background:transparent;color:#fff;border-radius:8px;cursor:pointer;font-size:14px;';
        close.onclick = () => overlay.remove();
        overlay.appendChild(close);

        document.body.appendChild(overlay);
        if (dismissMs > 0) setTimeout(() => overlay.remove(), dismissMs);
    }

    // ── Research Evidence Overlay ─────────────────────────────────────────────
    function showResearchReportOverlay(pkg) {
        document.getElementById('zoe-research-overlay')?.remove();
        const overlay = document.createElement('div');
        overlay.id = 'zoe-research-overlay';
        overlay.style.cssText = `
            position:fixed;inset:0;z-index:8100;background:rgba(10,10,26,0.96);
            color:#fff;overflow:auto;padding:24px;font-family:inherit;
        `;
        const rows = Array.isArray(pkg.results) ? pkg.results : [];
        const shots = Array.isArray(pkg.screenshots) ? pkg.screenshots : [];
        const sources = Array.isArray(pkg.sources) ? pkg.sources : [];
        const top = rows[0] || {};
        const shotHtml = shots.map((s) => {
            if (s.image_base64) {
                return `<img style="max-width:100%;border-radius:10px;margin:10px 0;" src="data:image/png;base64,${String(s.image_base64).replace(/^data:image\/\w+;base64,/, '')}" alt="">`;
            }
            return '';
        }).join('');
        const rowHtml = rows.map((r) => `
            <tr>
                <td style="padding:8px;">${escHtml(r.rank ?? '')}</td>
                <td style="padding:8px;">${escHtml(r.name)}</td>
                <td style="padding:8px;">${escHtml(r.value)}</td>
                <td style="padding:8px;">${escHtml(r.location)}</td>
            </tr>
        `).join('');
        const sourceHtml = sources.slice(0, 6).map((u) => `<li style="margin:6px 0;word-break:break-all;">${escHtml(u)}</li>`).join('');
        overlay.innerHTML = `
            <div style="max-width:920px;margin:0 auto;">
                <h2 style="font-size:30px;font-weight:400;margin:0 0 10px;">Research Results</h2>
                <div style="font-size:17px;opacity:.9;margin-bottom:14px;">${escHtml(pkg.query || '')}</div>
                <div style="background:rgba(255,255,255,0.08);border:1px solid rgba(255,255,255,0.15);border-radius:12px;padding:14px;margin-bottom:14px;">
                    <div style="font-size:18px;">Top Pick: <strong>${escHtml(top.name || 'N/A')}</strong> ${escHtml(top.value || '')}</div>
                </div>
                <table style="width:100%;border-collapse:collapse;background:rgba(255,255,255,0.05);border-radius:12px;overflow:hidden;">
                    <thead><tr><th style="text-align:left;padding:8px;">#</th><th style="text-align:left;padding:8px;">Option</th><th style="text-align:left;padding:8px;">Value</th><th style="text-align:left;padding:8px;">Location</th></tr></thead>
                    <tbody>${rowHtml || '<tr><td colspan="4" style="padding:8px;">No structured options available.</td></tr>'}</tbody>
                </table>
                <div style="margin-top:14px;">${shotHtml}</div>
                <h3 style="font-size:22px;font-weight:400;margin:16px 0 8px;">Sources</h3>
                <ul style="padding-left:20px;">${sourceHtml || '<li>No sources captured.</li>'}</ul>
                <div style="display:flex;gap:10px;flex-wrap:wrap;margin-top:16px;">
                    <button id="zoe-research-close" style="padding:12px 20px;border:none;border-radius:10px;background:#7B61FF;color:#fff;">Close</button>
                    <button id="zoe-research-save" style="padding:12px 20px;border:none;border-radius:10px;background:#2d8f6f;color:#fff;">Save</button>
                </div>
            </div>
        `;
        document.body.appendChild(overlay);
        overlay.querySelector('#zoe-research-close')?.addEventListener('click', () => overlay.remove());
        overlay.querySelector('#zoe-research-save')?.addEventListener('click', () => showToast('Saved to Zoe'));
    }

    // ── Full-screen Action Form Overlay ──────────────────────────────────────
    // Active overlay reference so voice field-fill events can find the form elements.
    let _activeActionForm = null;

    function _closeActionForm() {
        if (_activeActionForm) {
            const _closingPanelId = (_activeActionForm.payload && _activeActionForm.payload.panel_id) || state.panelId;
            _activeActionForm.overlay.remove();
            _activeActionForm = null;
            // Notify backend so voice returns to the main chat pipeline.
            (async () => {
                try {
                    await api('/api/ui/panel/form/close', {
                        method: 'POST',
                        body: JSON.stringify({ panel_id: _closingPanelId }),
                    });
                } catch (_) { /* non-fatal */ }
            })();
        }
    }

    function _fmtDate(val) {
        if (!val) return '';
        try {
            const d = new Date(val + (val.includes('T') ? '' : 'T00:00:00'));
            if (isNaN(d.getTime())) return val;
            return d.toLocaleDateString(undefined, { weekday: 'short', month: 'short', day: 'numeric', year: 'numeric' });
        } catch (_) { return val; }
    }

    function _buildActionFormStyles() {
        if (document.getElementById('zoe-action-form-styles')) return;
        const s = document.createElement('style');
        s.id = 'zoe-action-form-styles';
        s.textContent = `
#zoe-action-form-overlay {
    position: fixed; inset: 0; z-index: 9000;
    background: rgba(8, 8, 22, 0.97);
    display: flex; flex-direction: column; align-items: center; justify-content: center;
    padding: 0; font-family: -apple-system, BlinkMacSystemFont, 'SF Pro Display', sans-serif;
    animation: zaf-in .25s cubic-bezier(.34,1.2,.64,1);
}
@keyframes zaf-in {
    from { opacity: 0; transform: scale(.97) translateY(12px); }
    to   { opacity: 1; transform: scale(1)   translateY(0); }
}
.zaf-card {
    width: min(560px, 94vw); max-height: 90vh;
    background: rgba(255,255,255,0.05);
    border: 1px solid rgba(123,97,255,0.30);
    border-radius: 20px;
    overflow: hidden; display: flex; flex-direction: column;
    box-shadow: 0 16px 64px rgba(0,0,0,0.6), 0 0 0 1px rgba(123,97,255,0.12);
}
.zaf-header {
    display: flex; align-items: center; gap: 12px;
    padding: 18px 20px 14px;
    border-bottom: 1px solid rgba(255,255,255,0.08);
    flex-shrink: 0;
}
.zaf-icon { font-size: 22px; flex-shrink: 0; }
.zaf-title {
    flex: 1; font-size: 19px; font-weight: 400;
    color: rgba(255,255,255,0.92); letter-spacing: -.01em;
}
.zaf-close {
    width: 48px; height: 48px; border-radius: 50%;   /* 48 px finger floor (services/zoe-ui/AGENTS.md) */
    border: none; background: rgba(255,255,255,0.08);
    color: rgba(255,255,255,0.50); font-size: 15px;
    cursor: pointer; display: flex; align-items: center; justify-content: center;
    transition: background .15s;
}
.zaf-close:hover { background: rgba(255,255,255,0.14); color: rgba(255,255,255,0.85); }
.zaf-body {
    flex: 1; overflow-y: auto; padding: 16px 20px;
    display: flex; flex-direction: column; gap: 12px;
    scrollbar-width: thin; scrollbar-color: rgba(123,97,255,0.3) transparent;
}
.zaf-field { display: flex; flex-direction: column; gap: 5px; }
.zaf-label {
    font-size: 11px; font-weight: 600; letter-spacing: .07em;
    color: rgba(255,255,255,0.40); text-transform: uppercase;
}
.zaf-input, .zaf-textarea {
    background: rgba(255,255,255,0.07);
    border: 1px solid rgba(255,255,255,0.14);
    border-radius: 10px; padding: 10px 12px;
    color: rgba(255,255,255,0.90); font-size: 15px; font-family: inherit;
    outline: none; width: 100%; box-sizing: border-box;
    transition: border-color .15s, background .15s;
}
.zaf-input:focus, .zaf-textarea:focus {
    border-color: rgba(123,97,255,0.60);
    background: rgba(123,97,255,0.10);
}
.zaf-input[data-voice-active="true"] {
    border-color: rgba(255,209,102,0.70);
    background: rgba(255,209,102,0.08);
}
.zaf-textarea { resize: vertical; min-height: 72px; }
.zaf-row { display: flex; gap: 10px; }
.zaf-row .zaf-field { flex: 1; }
/* Shopping list */
.zaf-list-items { display: flex; flex-direction: column; gap: 6px; }
.zaf-list-item {
    display: flex; align-items: center; gap: 10px;
    background: rgba(255,255,255,0.06);
    border: 1px solid rgba(255,255,255,0.10);
    border-radius: 10px; padding: 10px 12px;
    animation: zaf-item-in .18s ease;
}
@keyframes zaf-item-in {
    from { opacity: 0; transform: translateX(-8px); }
    to   { opacity: 1; transform: translateX(0); }
}
.zaf-item-check {
    width: 20px; height: 20px; border-radius: 50%;
    border: 2px solid rgba(255,255,255,0.25);
    background: transparent; cursor: pointer; flex-shrink: 0;
    transition: background .15s, border-color .15s;
}
.zaf-item-check.checked {
    background: rgba(123,97,255,0.6); border-color: rgba(123,97,255,0.8);
}
.zaf-item-text {
    flex: 1; font-size: 15px; color: rgba(255,255,255,0.88);
    cursor: pointer;
}
.zaf-item-text.checked { text-decoration: line-through; color: rgba(255,255,255,0.38); }
.zaf-item-remove {
    background: transparent; border: none; color: rgba(255,255,255,0.30);
    font-size: 16px; cursor: pointer; padding: 4px; border-radius: 50%;
    transition: color .15s, background .15s;
}
.zaf-item-remove:hover { color: rgba(255,100,100,0.80); background: rgba(255,100,100,0.10); }
.zaf-add-row {
    display: flex; gap: 8px; margin-top: 4px;
}
.zaf-add-input {
    flex: 1;
    background: rgba(255,255,255,0.07);
    border: 1px solid rgba(255,255,255,0.14);
    border-radius: 10px; padding: 10px 12px;
    color: rgba(255,255,255,0.90); font-size: 15px; font-family: inherit;
    outline: none; box-sizing: border-box;
    transition: border-color .15s;
}
.zaf-add-input:focus { border-color: rgba(123,97,255,0.60); }
.zaf-add-btn {
    padding: 10px 16px; border-radius: 10px; border: none;
    background: rgba(123,97,255,0.25); color: rgba(255,255,255,0.90);
    font-size: 14px; cursor: pointer; transition: background .15s;
}
.zaf-add-btn:hover { background: rgba(123,97,255,0.45); }
/* Footer buttons */
.zaf-footer {
    display: flex; gap: 10px; padding: 14px 20px;
    border-top: 1px solid rgba(255,255,255,0.08);
    flex-shrink: 0;
}
.zaf-btn {
    flex: 1; padding: 13px 16px; border-radius: 12px; border: none;
    font-size: 15px; font-weight: 500; cursor: pointer;
    transition: background .15s, transform .1s;
}
.zaf-btn:active { transform: scale(.97); }
.zaf-btn-cancel {
    background: rgba(255,255,255,0.09); color: rgba(255,255,255,0.65);
}
.zaf-btn-cancel:hover { background: rgba(255,255,255,0.14); }
.zaf-btn-confirm {
    background: rgba(123,97,255,0.80); color: #fff;
}
.zaf-btn-confirm:hover { background: rgba(123,97,255,1); }
.zaf-btn-confirm:disabled {
    background: rgba(123,97,255,0.30); cursor: default;
}
/* Voice listening indicator badge */
.zaf-voice-badge {
    display: inline-flex; align-items: center; gap: 5px;
    background: rgba(255,107,107,0.18); border: 1px solid rgba(255,107,107,0.35);
    border-radius: 999px; padding: 3px 10px 3px 7px;
    font-size: 11px; color: rgba(255,180,180,0.90);
    margin-left: 8px; animation: zaf-badge-pulse 1.5s ease-in-out infinite;
}
@keyframes zaf-badge-pulse {
    0%,100%{ opacity:1 } 50%{ opacity:.55 }
}
.zaf-voice-dot {
    width: 6px; height: 6px; border-radius: 50%;
    background: rgba(255,107,107,0.9);
}
/* Light mode */
body.light-mode #zoe-action-form-overlay {
    background: rgba(230,232,245,0.97);
}
body.light-mode .zaf-card {
    background: rgba(255,255,255,0.80);
    border-color: rgba(123,97,255,0.25);
}
body.light-mode .zaf-title { color: rgba(26,26,46,0.92); }
body.light-mode .zaf-label { color: rgba(26,26,46,0.40); }
body.light-mode .zaf-input, body.light-mode .zaf-textarea, body.light-mode .zaf-add-input {
    background: rgba(0,0,0,0.05); border-color: rgba(0,0,0,0.12);
    color: rgba(26,26,46,0.90);
}
body.light-mode .zaf-list-item { background: rgba(0,0,0,0.04); border-color: rgba(0,0,0,0.08); }
body.light-mode .zaf-item-text { color: rgba(26,26,46,0.88); }
body.light-mode .zaf-btn-cancel { background: rgba(0,0,0,0.07); color: rgba(26,26,46,0.65); }
`;
        document.head.appendChild(s);
    }

    function _makeField(label, opts) {
        // opts: { id, type, value, placeholder, half, fieldName }
        const wrap = document.createElement('div');
        wrap.className = 'zaf-field';
        const lbl = document.createElement('label');
        lbl.className = 'zaf-label';
        lbl.textContent = label;
        if (opts.id) lbl.setAttribute('for', opts.id);
        wrap.appendChild(lbl);
        let input;
        if (opts.type === 'textarea') {
            input = document.createElement('textarea');
            input.className = 'zaf-textarea';
            input.rows = 3;
        } else {
            input = document.createElement('input');
            input.className = 'zaf-input';
            input.type = opts.type || 'text';
        }
        if (opts.id) input.id = opts.id;
        if (opts.fieldName) input.dataset.fieldName = opts.fieldName;
        if (opts.value != null) input.value = opts.value;
        if (opts.placeholder) input.placeholder = opts.placeholder;
        wrap.appendChild(input);
        return { wrap, input };
    }

    function _buildCalendarForm(data) {
        const frag = document.createDocumentFragment();

        const row1 = document.createElement('div');
        row1.className = 'zaf-field';
        const { wrap: titleWrap, input: titleInput } = _makeField('Event Title', {
            id: 'zaf-title', fieldName: 'title',
            value: data.title || '', placeholder: 'e.g. Birthday Party',
        });
        frag.appendChild(titleWrap);

        const row2 = document.createElement('div');
        row2.className = 'zaf-row';
        const { wrap: dateWrap, input: dateInput } = _makeField('Date', {
            id: 'zaf-date', fieldName: 'date', type: 'date',
            value: data.date || '',
        });
        const { wrap: timeWrap, input: timeInput } = _makeField('Time', {
            id: 'zaf-time', fieldName: 'time', type: 'time',
            value: data.time || '',
        });
        row2.appendChild(dateWrap);
        row2.appendChild(timeWrap);
        frag.appendChild(row2);

        const row3 = document.createElement('div');
        row3.className = 'zaf-row';
        const { wrap: durWrap, input: durInput } = _makeField('Duration', {
            id: 'zaf-duration', fieldName: 'duration',
            value: data.duration || '', placeholder: '1 hour',
        });
        const { wrap: catWrap, input: catInput } = _makeField('Category', {
            id: 'zaf-category', fieldName: 'category',
            value: data.category || 'general', placeholder: 'general',
        });
        row3.appendChild(durWrap);
        row3.appendChild(catWrap);
        frag.appendChild(row3);

        const { wrap: locWrap, input: locInput } = _makeField('Location', {
            id: 'zaf-location', fieldName: 'location',
            value: data.location || '', placeholder: 'Optional',
        });
        frag.appendChild(locWrap);

        const { wrap: notesWrap, input: notesInput } = _makeField('Notes', {
            id: 'zaf-notes', fieldName: 'notes', type: 'textarea',
            value: data.notes || '', placeholder: 'Optional',
        });
        frag.appendChild(notesWrap);

        return { frag, fields: { title: titleInput, date: dateInput, time: timeInput, duration: durInput, category: catInput, location: locInput, notes: notesInput } };
    }

    function _buildShoppingListForm(data) {
        const frag = document.createDocumentFragment();
        const items = Array.isArray(data.items) ? data.items.slice() : (data.item ? [data.item] : []);
        const checked = new Set();

        const listWrap = document.createElement('div');
        listWrap.className = 'zaf-list-items';
        listWrap.id = 'zaf-list-items';

        function renderItem(text) {
            const row = document.createElement('div');
            row.className = 'zaf-list-item';
            row.dataset.item = text;

            const chk = document.createElement('button');
            chk.type = 'button';
            chk.className = 'zaf-item-check' + (checked.has(text) ? ' checked' : '');
            chk.title = 'Mark done';
            chk.onclick = () => {
                if (checked.has(text)) { checked.delete(text); chk.classList.remove('checked'); lbl.classList.remove('checked'); }
                else { checked.add(text); chk.classList.add('checked'); lbl.classList.add('checked'); }
            };

            const lbl = document.createElement('span');
            lbl.className = 'zaf-item-text' + (checked.has(text) ? ' checked' : '');
            lbl.textContent = text;
            lbl.onclick = () => chk.click();

            const rm = document.createElement('button');
            rm.type = 'button';
            rm.className = 'zaf-item-remove';
            rm.title = 'Remove';
            rm.textContent = '✕';
            rm.onclick = () => {
                const idx = items.indexOf(text);
                if (idx !== -1) items.splice(idx, 1);
                checked.delete(text);
                row.remove();
            };

            row.appendChild(chk);
            row.appendChild(lbl);
            row.appendChild(rm);
            return row;
        }

        items.forEach(it => listWrap.appendChild(renderItem(String(it || '').trim())));
        frag.appendChild(listWrap);

        const addRow = document.createElement('div');
        addRow.className = 'zaf-add-row';
        const addInput = document.createElement('input');
        addInput.type = 'text';
        addInput.className = 'zaf-add-input';
        addInput.id = 'zaf-list-new-item';
        addInput.placeholder = 'Add an item…';
        addInput.dataset.fieldName = '_new_item';

        function doAdd() {
            const val = addInput.value.trim();
            if (!val) return;
            if (!items.includes(val)) {
                items.push(val);
                listWrap.appendChild(renderItem(val));
            }
            addInput.value = '';
        }

        addInput.addEventListener('keydown', (e) => { if (e.key === 'Enter') { e.preventDefault(); doAdd(); } });
        const addBtn = document.createElement('button');
        addBtn.type = 'button';
        addBtn.className = 'zaf-add-btn';
        addBtn.textContent = 'Add';
        addBtn.onclick = doAdd;
        addRow.appendChild(addInput);
        addRow.appendChild(addBtn);
        frag.appendChild(addRow);

        // Expose current items for confirm handler
        const getItems = () => items.filter(i => !checked.has(i));
        const getAllItems = () => items.slice();

        return {
            frag,
            fields: { _new_item: addInput },
            getItems,
            getAllItems,
            addItem(text) {
                const val = String(text || '').trim();
                if (!val || items.includes(val)) return;
                items.push(val);
                listWrap.appendChild(renderItem(val));
            },
            removeItem(text) {
                const val = String(text || '').trim();
                const idx = items.indexOf(val);
                if (idx !== -1) {
                    items.splice(idx, 1);
                    const row = listWrap.querySelector(`[data-item="${CSS.escape(val)}"]`);
                    if (row) row.remove();
                }
            },
        };
    }

    function showActionFormOverlay(payload) {
        _buildActionFormStyles();

        // Remove any existing form overlay.
        _closeActionForm();
        if (typeof zoeAmbient !== 'undefined' && zoeAmbient.exit) zoeAmbient.exit();

        const panelType = String(payload.panel_type || 'calendar_event');
        const data = payload.data || {};
        const sessionId = payload.session_id || (state.sessionId) || null;
        const actionId = payload.action_id || null;

        const overlay = document.createElement('div');
        overlay.id = 'zoe-action-form-overlay';

        const card = document.createElement('div');
        card.className = 'zaf-card';

        // Header
        const header = document.createElement('div');
        header.className = 'zaf-header';
        const iconEl = document.createElement('span');
        iconEl.className = 'zaf-icon';
        const titleEl = document.createElement('span');
        titleEl.className = 'zaf-title';

        if (panelType === 'calendar_event') {
            iconEl.textContent = '📅';
            titleEl.textContent = payload.title || 'New Calendar Event';
        } else if (panelType === 'shopping_list') {
            iconEl.textContent = '🛒';
            titleEl.textContent = payload.title || 'Shopping List';
        } else {
            iconEl.textContent = '✏️';
            titleEl.textContent = payload.title || 'Action';
        }

        const voiceBadge = document.createElement('span');
        voiceBadge.className = 'zaf-voice-badge';
        voiceBadge.id = 'zaf-voice-badge';
        voiceBadge.style.display = 'none';
        voiceBadge.innerHTML = '<span class="zaf-voice-dot"></span>Voice active';

        const closeBtn = document.createElement('button');
        closeBtn.type = 'button';
        closeBtn.className = 'zaf-close';
        closeBtn.title = 'Close';
        closeBtn.textContent = '✕';
        closeBtn.onclick = () => _closeActionForm();

        header.appendChild(iconEl);
        header.appendChild(titleEl);
        header.appendChild(voiceBadge);
        header.appendChild(closeBtn);
        card.appendChild(header);

        // Body
        const body = document.createElement('div');
        body.className = 'zaf-body';

        let formFields = {};
        let listController = null;

        if (panelType === 'calendar_event') {
            const { frag, fields } = _buildCalendarForm(data);
            body.appendChild(frag);
            formFields = fields;
        } else if (panelType === 'shopping_list') {
            const result = _buildShoppingListForm(data);
            body.appendChild(result.frag);
            formFields = result.fields;
            listController = result;
        } else {
            // Generic: render any fields array from payload
            const fieldDefs = Array.isArray(payload.fields) ? payload.fields : [];
            fieldDefs.forEach(f => {
                const { wrap, input } = _makeField(f.label || f.name, {
                    id: 'zaf-' + (f.name || ''),
                    fieldName: f.name,
                    type: f.type || 'text',
                    value: data[f.name] || f.default || '',
                    placeholder: f.placeholder || '',
                });
                body.appendChild(wrap);
                formFields[f.name] = input;
            });
        }

        card.appendChild(body);

        // Footer
        const footer = document.createElement('div');
        footer.className = 'zaf-footer';

        const cancelBtn = document.createElement('button');
        cancelBtn.type = 'button';
        cancelBtn.className = 'zaf-btn zaf-btn-cancel';
        cancelBtn.textContent = 'Cancel';
        cancelBtn.onclick = () => _closeActionForm();

        const confirmBtn = document.createElement('button');
        confirmBtn.type = 'button';
        confirmBtn.className = 'zaf-btn zaf-btn-confirm';
        confirmBtn.textContent = panelType === 'shopping_list' ? 'Done' : 'Confirm';

        confirmBtn.onclick = async () => {
            confirmBtn.disabled = true;
            confirmBtn.textContent = 'Saving…';
            try {
                let confirmPayload = {};
                if (panelType === 'calendar_event') {
                    confirmPayload = {
                        title: formFields.title ? formFields.title.value : '',
                        date: formFields.date ? formFields.date.value : '',
                        time: formFields.time ? formFields.time.value : '',
                        duration: formFields.duration ? formFields.duration.value : '',
                        category: formFields.category ? formFields.category.value : '',
                        location: formFields.location ? formFields.location.value : '',
                        notes: formFields.notes ? formFields.notes.value : '',
                    };
                } else if (panelType === 'shopping_list' && listController) {
                    confirmPayload = { items: listController.getAllItems() };
                } else {
                    Object.keys(formFields).forEach(k => {
                        if (formFields[k]) confirmPayload[k] = formFields[k].value;
                    });
                }
                const confirmRes = await api('/api/ui/panel/form/confirm', {
                    method: 'POST',
                    body: JSON.stringify({
                        panel_type: panelType,
                        action_id: actionId,
                        session_id: sessionId,
                        panel_id: payload.panel_id || state.panelId,
                        data: confirmPayload,
                    }),
                });
                // api() is a bare fetch: a refusal (403 = not this person's form to save, or a guest Done after the
                // PIN session expired; 401 = dead session; 500 = the write failed) must NOT toast "saved" and close the form.
                const confirmSaid = confirmRes ? await confirmRes.json().catch(() => ({})) : {};
                if (!confirmRes || !confirmRes.ok) {
                    if (confirmRes && confirmRes.status === 401) recoverPanelSession('form confirm refused: HTTP 401', { refusedSessionId: confirmRes.zoeSentSessionId }).catch(() => {});
                    const refused = new Error('form confirm refused: HTTP ' + (confirmRes ? confirmRes.status : 'none'));
                    if (confirmRes && confirmRes.status !== 401 && confirmSaid && typeof confirmSaid.detail === 'string') refused.said = confirmSaid.detail;
                    throw refused;
                }
                // The server's own words: a 200 can also carry "I need to know who you are", which is not "saved".
                showToast((confirmSaid && confirmSaid.result) || 'Sent to Zoe');
                _closeActionForm();
            } catch (err) {
                confirmBtn.disabled = false;
                confirmBtn.textContent = panelType === 'shopping_list' ? 'Done' : 'Confirm';
                showToast((err && err.said) || 'Could not save — please try again');
            }
        };

        footer.appendChild(cancelBtn);
        footer.appendChild(confirmBtn);
        card.appendChild(footer);

        overlay.appendChild(card);
        document.body.appendChild(overlay);

        // Store reference for voice field-fill events.
        _activeActionForm = { overlay, formFields, listController, panelType, payload };

        // Notify the backend that this panel has an active form open.
        // This enables voice field-routing: subsequent voice commands are
        // directed to field-fill rather than the main chat pipeline.
        (async () => {
            try {
                await api('/api/ui/panel/form/open', {
                    method: 'POST',
                    body: JSON.stringify({
                        panel_id: payload.panel_id || state.panelId,
                        panel_type: panelType,
                        data: data,
                    }),
                });
            } catch (_) { /* non-fatal */ }
        })();

        // Focus the first meaningful field on open.
        setTimeout(() => {
            const first = body.querySelector('input:not([type="date"]):not([type="time"]), textarea');
            if (first) first.focus();
        }, 120);
    }

    function updateActionFormField(field, value) {
        if (!_activeActionForm) return false;
        const { formFields, listController, panelType } = _activeActionForm;
        const badge = document.getElementById('zaf-voice-badge');

        // Highlight voice-active state briefly.
        if (badge) {
            badge.style.display = 'inline-flex';
            clearTimeout(updateActionFormField._hideTimer);
            updateActionFormField._hideTimer = setTimeout(() => {
                if (badge) badge.style.display = 'none';
            }, 3500);
        }

        // Shopping list operations: add / remove
        if (panelType === 'shopping_list' && listController) {
            if (field === 'add' || field === '_new_item') {
                listController.addItem(value);
                return true;
            }
            if (field === 'remove') {
                listController.removeItem(value);
                return true;
            }
        }

        const input = formFields[field];
        if (!input) return false;
        input.value = value;
        input.dataset.voiceActive = 'true';
        input.dispatchEvent(new Event('input', { bubbles: true }));
        input.dispatchEvent(new Event('change', { bubbles: true }));
        setTimeout(() => { input.dataset.voiceActive = 'false'; }, 2500);
        return true;
    }

    function updateActionFormList(op, item, items) {
        if (!_activeActionForm || !_activeActionForm.listController) return false;
        const lc = _activeActionForm.listController;
        if (op === 'add' && item) { lc.addItem(item); return true; }
        if (op === 'remove' && item) { lc.removeItem(item); return true; }
        if (op === 'set' && Array.isArray(items)) {
            // Replace all items — rebuild (re-render via remove+add for animation)
            const current = lc.getAllItems();
            current.forEach(i => lc.removeItem(i));
            items.forEach(i => lc.addItem(i));
            return true;
        }
        return false;
    }

    // The page is about to unload: stop the timers and the socket keepalive. This is a request, not a
    // fact (see PAGE_UNLOAD_GRACE_MS) — it used to set a flag that was never cleared, so ONE cancelled
    // navigation silently killed the poll, the sync, the watchdog and every push reconnect until a
    // manual reload (2026-10-14: the wall panel sat deaf for hours with no timer left to retry).
    function onPageUnloading() {
        state.unloading = true;   // the socket closes with the page — never reconnect it
        if (state.pushPing) { clearInterval(state.pushPing); state.pushPing = null; }
        if (state.pushRetry) { clearTimeout(state.pushRetry); state.pushRetry = null; }
        if (state.pollTimer) { clearInterval(state.pollTimer); state.pollTimer = null; }
        if (state.syncTimer) { clearInterval(state.syncTimer); state.syncTimer = null; }
        if (state.watchdogTimer) { clearInterval(state.watchdogTimer); state.watchdogTimer = null; }
        clearAutoHomeTimer('beforeunload');
        if (state.unloadGuard) clearTimeout(state.unloadGuard);
        state.unloadGuard = setTimeout(() => {
            state.unloadGuard = null;
            resumeAfterCancelledUnload('navigation did not happen');
        }, PAGE_UNLOAD_GRACE_MS);
    }

    // The page is still here after an unload request: put every panel service back. Returns true
    // when it resumed, false when there was nothing to resume.
    function resumeAfterCancelledUnload(reason) {
        if (state.unloadGuard) { clearTimeout(state.unloadGuard); state.unloadGuard = null; }
        if (!state.unloading) return false;
        state.unloading = false;
        if (state.viewer) return true;
        console.warn(`[executor] unload did not happen (${reason}); resuming panel services`);
        // A genuine 403 stop stays stopped (the watchdog decides when the identity changed).
        if (!state.panelServicesStopped) startPanelServices(`resumed: ${reason}`);
        if (isKioskContext() && !state.watchdogTimer) state.watchdogTimer = setInterval(panelWatchdogTick, PANEL_WATCHDOG_MS);
        // The still-open fallback socket lost its keepalive in onPageUnloading: replace it.
        if (!window.zoePushWs && state.pushWs && state.pushWs.readyState === 1 && !state.pushPing) restartFallbackPushSocket();
        return true;
    }

    // The network came back / the page became visible / was restored: if the push channel is not
    // up, reconnect now instead of waiting out a backoff. Never overrides a deliberate stop.
    function nudgePushSocket(reason) {
        if (state.unloading || state.viewer || state.panelServicesStopped || state.pushStopped) return;
        if (pushIsUp()) return;
        console.info(`[executor] push channel down (${reason}); reconnecting now`);
        ensurePushSocket();
    }

    async function init() {
        if (window.zoeAuthReady && typeof window.zoeAuthReady.then === 'function') {
            try {
                await window.zoeAuthReady;
            } catch (_) {
                // Auth bootstrap is best-effort; continue so the panel can retry.
            }
        }
        state.viewer = isViewerContext(window.location.search, window.localStorage, window.sessionStorage);
        state.panelId = getPanelId();
        const session = getSession();
        state.sessionId = session && session.session_id ? session.session_id : null;
        hydrateSeenAuthChallenges();

        // Export key functions globally so websocket-sync.js can call them
        // for instant action delivery and voice state transitions.
        window._zoeExecuteAction = (action) => {
            if (!action) return;
            const actionId = action.id || action.action_id;
            if (!actionId) return;
            const normalized = action.id ? action : { ...action, id: actionId };
            const key = `${normalized.id}:${Number(normalized.retry_count || 0)}`;
            if (state.seenActions.has(key)) return;
            state.seenActions.add(key);
            executeAction(normalized).then((result) => ackAction(normalized.id, result)).catch(() => {});
        };
        // websocket-sync.js asks before its own online/visible reconnect nudge (never while unloading / stopped).
        window._zoePushNudgeAllowed = () => !(state.unloading || state.viewer || state.panelServicesStopped || state.pushStopped);
        window._zoeSetOrbMode = setOrbMode;
        window._zoeResetAutoHomeTimer = resetAutoHomeTimer;

        if (state.viewer) {
            // Not a panel: the estate still renders and its own polls run, but none
            // of the panel machinery below (bind / sync / action poll / push / SW).
            console.info('[executor] viewer mode — this browser is not a panel');
            // A service worker from an earlier PANEL session on this origin may still
            // be draining the old panel queue (sw.js _panelPollTimer) and could even
            // navigate this viewer on a panel_navigate action — tell it to stop, the
            // same way js/common.js does for desktop pages.
            stopServiceWorkerPanelPoll();
        } else {
            // A member session dropped before this script ran (home.html boot guard) or by a
            // page that has since reloaded: the server still holds the panel for the member.
            adoptMemberHandover();
            bindPanel().catch(() => {});
            syncState().catch(() => {});
            // Prefer the shared push channel from websocket-sync.js to avoid duplicate
            // websocket connections and duplicate action handling.
            if (window.ZoeWebSockets && typeof window.ZoeWebSockets.initPush === 'function') {
                window.ZoeWebSockets.initPush(state.panelId, state.sessionId);
            } else {
                connectPushWebSocket();
            }
            registerWithServiceWorker();

            state.pollTimer = setInterval(pollActions, 2000);
            state.syncTimer = setInterval(syncState, 5000);
            // A wall panel must heal itself: member-session downgrade, stopped services,
            // a push socket that stays down (see panelWatchdogTick).
            if (isKioskContext()) state.watchdogTimer = setInterval(panelWatchdogTick, PANEL_WATCHDOG_MS);
        }
        ['pointerdown', 'touchstart', 'keydown'].forEach((evt) => {
            window.addEventListener(evt, () => resetAutoHomeTimer(`user:${evt}`), { passive: true });
        });
        window.addEventListener('beforeunload', onPageUnloading);
        window.addEventListener('pageshow', (ev) => {
            if (ev && ev.persisted && !resumeAfterCancelledUnload('restored from the back/forward cache')) nudgePushSocket('page restored');
        });
        window.addEventListener('online', () => nudgePushSocket('network back'));
        document.addEventListener('visibilitychange', () => { if (!document.hidden) nudgePushSocket('page visible'); });
    }

    if (document.readyState === 'loading') {
        document.addEventListener('DOMContentLoaded', init);
    } else {
        init();
    }
})();
