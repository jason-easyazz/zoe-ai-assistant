"""A verified voice unlocks the screens you tap (ZOE_VOICE_SESSION_SCREENS, flag-dark; docs/knowledge/voice-unlocks-screens.md).

Every test names its NEGATIVE CONTROL in its docstring: the line to revert (or the input to flip) that turns it red. Most also run
the control inline (the same request with the one condition changed must give the opposite answer).

Synthetic ids only; in-memory SQLite for the one real-route test; no network, no models (ci_safe).
"""
from __future__ import annotations

import asyncio
import json

import aiosqlite
import httpx
import pytest
from fastapi import Depends, FastAPI

import auth
import panel_principal
import relay_ingress
import voice_grant
import voice_session as vs

pytestmark = pytest.mark.ci_safe

PANEL_A, PANEL_B = "panel-a", "panel-b"
ADULTS = {"member-a", "member-b"}
CHILD, NAMED_GUEST = "kid-c", "friend-d"


@pytest.fixture(autouse=True)
def _env(monkeypatch):
    vs.reset()
    import log_throttle

    # the refusal line is throttled per reason for the whole process: each test starts with nothing logged yet, or a test that
    # reads the line only passes when no earlier test was refused for the same reason
    monkeypatch.setattr(log_throttle, "_state", {})
    for key in ("ZOE_VOICE_SESSION", "ZOE_VOICE_SESSION_SCREENS", "ZOE_VOICE_SESSION_TTL_S", "ZOE_UNAUTHENTICATED_ROLE"):
        monkeypatch.delenv(key, raising=False)
    monkeypatch.setenv("ZOE_VOICE_SESSION", "1")
    monkeypatch.setenv("ZOE_VOICE_SESSION_SCREENS", "1")
    now = [1000.0]
    monkeypatch.setattr(vs, "_clock", lambda: now[0])
    at = {"panel": PANEL_A}

    async def _this_panel(request, panel_id, db=None):
        return bool(at["panel"]) and at["panel"] == panel_id

    async def _adult(member_id, db=None, *, quiet=False):
        return member_id in ADULTS

    import manner_block

    monkeypatch.setattr(panel_principal, "request_is_this_panel", _this_panel)
    monkeypatch.setattr(panel_principal, "request_is_this_panel_strict", _this_panel)   # what voice_grant asks (the strict proof)
    monkeypatch.setattr(manner_block, "is_adult", _adult)
    monkeypatch.setattr(relay_ingress, "is_relay", lambda request: False)
    yield {"now": now, "at": at}
    vs.reset()


def _open(member, panel=PANEL_A, verdict=True, text="what's on my calendar"):
    return vs.observe_turn(panel_id=panel, caller_source="device", verdict=verdict, claimed=member, pin_user=None,
                           model_ok=True, model_reason="resnet34", text=text)


async def _frames(monkeypatch, events):
    sent = []

    async def _send(panel_id, event_type, data):
        sent.append((panel_id, event_type, dict(data)))
        return 1

    async def _name(member_id):
        return "Someone"

    monkeypatch.setattr(vs, "send_to_panel", _send)
    monkeypatch.setattr(vs, "display_name", _name)
    await vs.publish(events)
    return sent


async def _grant(monkeypatch, member, panel=PANEL_A):
    d = _open(member, panel)
    sent = await _frames(monkeypatch, d.events)
    grants = [f[2].get("grant") for f in sent if f[1] == "voice_session" and f[2].get("state") in ("open", "renewed")]
    return grants[-1] if grants else None


# -- a toy app on allowlisted / not-allowlisted templates, behind the REAL get_current_user --------------------------------

def _toy_app():
    app = FastAPI()

    @app.get("/api/reminders/")
    async def _read(user: dict = Depends(auth.get_current_user)):
        return {"user_id": user["user_id"], "role": user.get("role")}

    @app.post("/api/reminders/")
    async def _write(user: dict = Depends(auth.get_current_user)):
        return {"user_id": user["user_id"], "role": user.get("role")}

    @app.get("/api/memories/mine")
    async def _other(user: dict = Depends(auth.get_current_user)):
        return {"user_id": user["user_id"], "role": user.get("role")}

    return app


async def _call(app, method, path, headers=None):
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://t") as c:
        r = await c.request(method, path, headers=headers or {})
        return r.status_code, r.json()


def _hdr(grant):
    return {"X-Voice-Grant": grant} if grant else {}


# -- 1. minting ------------------------------------------------------------------------------------------------------------

async def test_an_adult_session_frame_carries_a_grant_and_a_renew_resends_the_same(monkeypatch):
    """Control: with ``_screens_grant`` returning "" (the publish hook removed) the open frame has no grant."""
    g1 = await _grant(monkeypatch, "member-a")
    assert g1 and len(g1) >= 32
    assert await _grant(monkeypatch, "member-a") == g1                          # renewed: same session, same grant
    monkeypatch.setattr(vs, "_screens_grant", lambda p, m: asyncio.sleep(0, result=""))
    assert await _grant(monkeypatch, "member-a") is None                        # the control


@pytest.mark.parametrize("who", [CHILD, NAMED_GUEST, "guest", "voice-guest", "family-admin"])
async def test_children_guests_named_guests_and_sentinels_never_get_a_grant(monkeypatch, who):
    """Control: an adult on the same panel does get one (``ADULTS``); reverting ``voice_grant.adult`` to True mints for anyone."""
    assert await _grant(monkeypatch, who) is None
    # Even a grant forced into the record is refused at request time (the adult test runs again).
    _open(who)
    forced = vs.grant_for(PANEL_A, who)
    if forced:
        assert (await _call(_toy_app(), "GET", "/api/reminders/", _hdr(forced)))[1]["user_id"] == "guest"
    assert await _grant(monkeypatch, "member-a")                                # control


async def test_flag_off_ignores_the_header_and_mints_nothing(monkeypatch):
    """Control: the same calls with ZOE_VOICE_SESSION_SCREENS=1 mint a grant and resolve the member."""
    g = await _grant(monkeypatch, "member-a")
    monkeypatch.setenv("ZOE_VOICE_SESSION_SCREENS", "0")
    assert (await _call(_toy_app(), "GET", "/api/reminders/", _hdr(g)))[1] == {"user_id": "guest", "role": "guest"}
    vs.reset()
    assert await _grant(monkeypatch, "member-a") is None
    assert all(not s.grant for s in vs._SESSIONS.values())
    monkeypatch.setenv("ZOE_VOICE_SESSION_SCREENS", "1")                        # control
    g2 = await _grant(monkeypatch, "member-a")
    assert (await _call(_toy_app(), "GET", "/api/reminders/", _hdr(g2)))[1]["user_id"] == "member-a"


# -- 2. what the grant opens, and what it never opens ---------------------------------------------------------------------

async def test_an_allowlisted_read_from_the_same_panel_is_the_member(monkeypatch):
    """Control: the same request without the header is the guest."""
    g = await _grant(monkeypatch, "member-a")
    app = _toy_app()
    status, body = await _call(app, "GET", "/api/reminders/", _hdr(g))
    assert status == 200 and body == {"user_id": "member-a", "role": "user"}       # member scope, never admin
    assert (await _call(app, "GET", "/api/reminders/"))[1]["user_id"] == "guest"


async def test_a_write_and_a_non_allowlisted_read_stay_guest(monkeypatch):
    """Control: the allowlisted GET with the same grant is the member. Reverting the method / ALLOWED_READS checks turns these red."""
    g = await _grant(monkeypatch, "member-a")
    app = _toy_app()
    assert (await _call(app, "POST", "/api/reminders/", _hdr(g)))[1]["user_id"] == "guest"
    assert (await _call(app, "GET", "/api/memories/mine", _hdr(g)))[1]["user_id"] == "guest"
    assert (await _call(app, "GET", "/api/reminders/", _hdr(g)))[1]["user_id"] == "member-a"


async def test_a_grant_for_panel_a_is_refused_from_panel_b_and_from_no_panel(monkeypatch, _env):
    """Control: the same request proven to be panel A is the member (``request_is_this_panel`` is the check reverted)."""
    g = await _grant(monkeypatch, "member-a", PANEL_A)
    app = _toy_app()
    _env["at"]["panel"] = PANEL_B
    assert (await _call(app, "GET", "/api/reminders/", _hdr(g)))[1]["user_id"] == "guest"
    _env["at"]["panel"] = ""
    assert (await _call(app, "GET", "/api/reminders/", _hdr(g)))[1]["user_id"] == "guest"
    _env["at"]["panel"] = PANEL_A
    assert (await _call(app, "GET", "/api/reminders/", _hdr(g)))[1]["user_id"] == "member-a"


async def test_a_device_token_for_another_panel_is_refused(monkeypatch):
    """Control: the panel principal of the SAME panel is upgraded (the ``other_panel_token`` check reverted lets B through)."""
    g = await _grant(monkeypatch, "member-a", PANEL_A)
    req = _Req(g)
    assert (await voice_grant.upgrade(req, {"user_id": "guest", "role": "guest", "panel_id": PANEL_B}))["user_id"] == "guest"
    assert (await voice_grant.upgrade(req, {"user_id": "guest", "role": "guest", "panel_id": PANEL_A}))["user_id"] == "member-a"


async def test_a_relayed_request_and_a_member_session_are_never_upgraded(monkeypatch):
    """Control: the same request, not relayed and as a guest, is the member."""
    g = await _grant(monkeypatch, "member-a")
    req = _Req(g)
    monkeypatch.setattr(relay_ingress, "is_relay", lambda request: True)
    assert (await voice_grant.upgrade(req, {"user_id": "guest", "role": "guest"}))["user_id"] == "guest"
    monkeypatch.setattr(relay_ingress, "is_relay", lambda request: False)
    member_b = {"user_id": "member-b", "role": "user"}
    assert await voice_grant.upgrade(req, member_b) is member_b                  # a PIN session is never replaced
    for odd in ({"user_id": "guest", "role": "guest", "auth_degraded": True},
                {"user_id": "family-admin", "role": "admin", "unauthenticated_override": True}):
        assert (await voice_grant.upgrade(req, odd))["user_id"] == odd["user_id"]
    assert (await voice_grant.upgrade(req, {"user_id": "guest", "role": "guest"}))["user_id"] == "member-a"   # control


async def test_the_user_is_the_servers_record_whatever_the_page_sends(monkeypatch):
    """Control: none needed beyond the id itself - reverting ``upgrade`` to read the member from the request turns this red."""
    g = await _grant(monkeypatch, "member-a")
    status, body = await _call(_toy_app(), "GET", "/api/reminders/?user_id=member-b",
                               {**_hdr(g), "X-Zoe-User-Id": "member-b", "X-Voice-Member": "member-b"})
    assert body["user_id"] == "member-a"
    assert (await _call(_toy_app(), "GET", "/api/reminders/", _hdr("made-up-grant")))[1]["user_id"] == "guest"


class _Req:
    def __init__(self, grant, method="GET", template="/api/reminders/"):
        self.headers = {"X-Voice-Grant": grant}
        self.method = method

        class _R:
            path = template

        self.scope = {"route": _R()}


# -- 3. every event that ends it -------------------------------------------------------------------------------------------

async def test_the_grant_dies_at_expiry_and_a_tap_never_renews(monkeypatch, _env):
    """Control: the read at 100 s is the member; reverting ``member_for_grant`` to bump ``last_verified_at`` keeps it alive past 120 s."""
    g = await _grant(monkeypatch, "member-a")
    req = _Req(g)
    _env["now"][0] += 100
    assert (await voice_grant.upgrade(req, {"user_id": "guest", "role": "guest"}))["user_id"] == "member-a"
    _env["now"][0] += 21                                                          # 121 s after the last VERIFIED turn
    assert (await voice_grant.upgrade(req, {"user_id": "guest", "role": "guest"}))["user_id"] == "guest"
    assert vs.active_member(PANEL_A) is None


@pytest.mark.parametrize("end", ["lock", "unverified", "other_member", "consent_revoked"])
async def test_the_grant_dies_with_the_session(monkeypatch, end):
    """Control: before the event the same grant is the member."""
    g = await _grant(monkeypatch, "member-a")
    req = _Req(g)
    guest = {"user_id": "guest", "role": "guest"}
    assert (await voice_grant.upgrade(req, dict(guest)))["user_id"] == "member-a"
    if end == "lock":
        assert _open("member-a", text="lock the screen").lock
    elif end == "unverified":
        _open(None, verdict=False)
    elif end == "other_member":
        g_b = await _grant(monkeypatch, "member-b")
        assert g_b and g_b != g
        assert (await voice_grant.upgrade(_Req(g_b), dict(guest)))["user_id"] == "member-b"
    else:
        async def _quiet(*a, **k):
            return 0
        monkeypatch.setattr(vs, "send_to_panel", _quiet)
        await vs.revoke_member("member-a", "consent_revoked")
    assert (await voice_grant.upgrade(req, dict(guest)))["user_id"] == "guest"


# -- 4. the real people route: another member's row is never returned ---------------------------------------------------

async def _people_db():
    db = await aiosqlite.connect(":memory:")
    db.row_factory = aiosqlite.Row
    await db.execute("CREATE TABLE people (id TEXT PRIMARY KEY, user_id TEXT NOT NULL, name TEXT NOT NULL, relationship TEXT, circle TEXT, "
                     "context TEXT, visibility TEXT, notes TEXT, email TEXT, phone TEXT, birthday TEXT, preferences TEXT, "
                     "deleted INTEGER NOT NULL DEFAULT 0, is_partial INTEGER NOT NULL DEFAULT 0, created_at TEXT, updated_at TEXT, "
                     "last_contacted_at TEXT)")
    await db.execute("CREATE TABLE people_field_values (person_id TEXT, field_key TEXT, value_json TEXT)")
    for pid, owner, vis in (("p-a", "member-a", "personal"), ("p-b", "member-b", "personal"), ("p-h", "member-b", "family")):
        await db.execute("INSERT INTO people (id, user_id, name, visibility) VALUES (?, ?, ?, ?)", (pid, owner, "Name " + pid, vis))
    await db.commit()
    return db


async def test_the_real_people_route_shows_the_members_own_and_household_rows_only(monkeypatch):
    """Control: the same grant for member-b sees p-b, not p-a; and without the header the guest is refused (403)."""
    from database import get_db
    from routers import people

    db = await _people_db()
    try:
        app = FastAPI()
        app.include_router(people.router)

        async def _db():
            yield db

        app.dependency_overrides[get_db] = _db
        g = await _grant(monkeypatch, "member-a")
        status, body = await _call(app, "GET", "/api/people/", _hdr(g))
        ids = sorted(p["id"] for p in (body.get("people") or []))
        assert status == 200 and ids == ["p-a", "p-h"], body
        assert (await _call(app, "GET", "/api/people/p-b", _hdr(g)))[0] == 404     # another member's private row
        assert (await _call(app, "GET", "/api/people/"))[0] == 403                  # control: no grant = guest
        g_b = await _grant(monkeypatch, "member-b")                                 # control: the other member
        ids_b = sorted(p["id"] for p in ((await _call(app, "GET", "/api/people/", _hdr(g_b)))[1].get("people") or []))
        assert ids_b == ["p-b", "p-h"]
    finally:
        await db.close()


def test_the_allowlist_is_reads_of_the_screens_only():
    """Control: adding any settings / admin / memories / home-control template here is a reviewed change that fails this pin."""
    assert voice_grant.ALLOWED_READS == frozenset({
        "/api/people/", "/api/people/{person_id}", "/api/people/{person_id}/relationships", "/api/calendar/events",
        "/api/reminders/", "/api/lists/{list_type}", "/api/lists/{list_type}/{list_id}/items"})
    from routers import calendar, lists, people, reminders

    gets = {r.path for mod in (calendar, lists, people, reminders) for r in mod.router.routes if "GET" in getattr(r, "methods", ())}
    assert voice_grant.ALLOWED_READS <= gets, voice_grant.ALLOWED_READS - gets       # every entry is a real GET route


# -- 5. "show me my contacts" opens the screen; "who is X" does not -------------------------------------------------------

@pytest.mark.parametrize("text,opens", [
    ("show me my contacts", True), ("Zoe, open my contacts.", True), ("go to the contacts page", True),
    ("who is Sam", False), ("list my contacts", False), ("how many contacts do I have", False), ("who is in my contacts", False),
])
async def test_show_my_contacts_switches_the_screen_and_a_lookup_does_not(monkeypatch, text, opens):
    """Control: with the flag off nothing is sent for the navigation phrase either."""
    import routers.voice_tts as v

    sent = []

    async def _send(panel_id, event_type, data):
        sent.append((panel_id, event_type, dict(data)))
        return 1

    monkeypatch.setattr(vs, "send_to_panel", _send)
    assert await v._open_contacts_screen(PANEL_A, text, deliver_to=None) is opens
    assert sent == ([(PANEL_A, "voice_screen", {"panel_id": PANEL_A, "screen": "person"})] if opens else [])
    monkeypatch.setenv("ZOE_VOICE_SESSION_SCREENS", "0")                        # control
    sent.clear()
    assert await v._open_contacts_screen(PANEL_A, text, deliver_to=None) is False and sent == []


def test_the_contacts_branch_opens_the_screen_after_speaking():
    """Control: deleting the ``_open_contacts_screen`` call from the people_search branch turns this red."""
    import inspect

    import routers.voice_tts as v

    src = inspect.getsource(v)
    i = src.index('_quick_intent.name == "people_search" and _scope_identity_user')
    branch = src[i:i + 3000]
    a, b = branch.index("await _answer_from_tier("), branch.index("await _open_contacts_screen(panel_id, text")
    assert a < b < branch.index("return _people_out")


# -- 6. review round 1 --------------------------------------------------------------------------------------------------

async def _settle():
    for _ in range(5):
        await asyncio.sleep(0)


def _closed(sent, panel):
    return [f for f in sent if f[0] == panel and f[1] == "voice_session" and f[2].get("state") == "closed"]


async def test_a_read_after_the_ttl_still_tells_the_panel_exactly_once(monkeypatch, _env):
    """A grant read that lands after the TTL (before the TTL+250 ms timer) must still send the panel its ``closed`` frame, so the
    page drops the grant and the private screen; the timer firing afterwards sends nothing more.
    Control: revert ``_expire`` to plain ``return _close(panel_id, "timeout")`` and no closed frame is sent (the read discarded it)."""
    sent = []

    async def _send(panel_id, event_type, data):
        sent.append((panel_id, event_type, dict(data)))
        return 1

    async def _name(member_id):
        return "Someone"

    monkeypatch.setattr(vs, "display_name", _name)
    d = _open("member-a")
    monkeypatch.setattr(vs, "send_to_panel", _send)
    await vs.publish(d.events)
    g = [f[2]["grant"] for f in sent if f[2].get("grant")][0]
    gen = vs._SESSIONS[PANEL_A].generation
    _env["now"][0] += 121
    assert (await voice_grant.upgrade(_Req(g), {"user_id": "guest", "role": "guest"}))["user_id"] == "guest"
    await _settle()
    assert len(_closed(sent, PANEL_A)) == 1 and _closed(sent, PANEL_A)[0][2]["reason"] == "timeout"
    assert "grant" not in _closed(sent, PANEL_A)[0][2]
    vs._on_timer(PANEL_A, gen)                                               # the late timer: nothing to close, nothing sent
    await vs.publish([vs._expire(PANEL_A, _env["now"][0])])
    await _settle()
    assert len(_closed(sent, PANEL_A)) == 1, "exactly one closed frame per session"


async def test_a_scan_that_expires_another_panels_session_tells_that_panel(monkeypatch, _env):
    """A grant check on panel B scans every session; when it expires panel A's, panel A gets its ``closed`` frame.
    Control: the same scan with panel A's session still inside its TTL sends panel A nothing."""
    sent = []

    async def _send(panel_id, event_type, data):
        sent.append((panel_id, event_type, dict(data)))
        return 1

    async def _name(member_id):
        return "Someone"

    monkeypatch.setattr(vs, "display_name", _name)
    monkeypatch.setattr(vs, "send_to_panel", _send)
    await vs.publish(_open("member-a", PANEL_A).events)
    _env["now"][0] += 60
    await vs.publish(_open("member-b", PANEL_B).events)
    g_b = [f[2]["grant"] for f in sent if f[0] == PANEL_B and f[2].get("grant")][0]
    _env["at"]["panel"] = PANEL_B
    assert vs.member_for_grant(g_b) == (PANEL_B, "member-b")                 # control: A still open, nothing sent to A
    await _settle()
    assert _closed(sent, PANEL_A) == []
    _env["now"][0] += 61                                                     # A is 121 s old, B 61 s
    assert (await voice_grant.upgrade(_Req(g_b), {"user_id": "guest", "role": "guest"}))["user_id"] == "member-b"
    await _settle()
    assert len(_closed(sent, PANEL_A)) == 1 and _closed(sent, PANEL_B) == []


async def test_a_refusal_logs_a_reason_code_only(monkeypatch, caplog, _env):
    """Control: the refusal IS logged (a reason code); reverting ``_refused`` to log member / panel puts them in the line."""
    import logging

    g = await _grant(monkeypatch, "member-a")
    _env["at"]["panel"] = PANEL_B
    with caplog.at_level(logging.INFO, logger="zoe.voice_session"):
        assert (await voice_grant.upgrade(_Req(g), {"user_id": "guest", "role": "guest"}))["user_id"] == "guest"
    lines = [r.getMessage() for r in caplog.records if "grant_refused" in r.getMessage()]
    assert lines and "reason=not_this_panel" in lines[0]
    for secret in ("member-a", PANEL_A, PANEL_B, g):
        assert secret not in lines[0]


def test_the_people_navigation_carries_the_flag_channel_only_when_on(monkeypatch):
    """Flag off: no ``screens=1``, so the page lands on Home for ?domain=people exactly as main. Control: flag on adds it."""
    import inspect

    import routers.voice_tts as v

    monkeypatch.setenv("ZOE_VOICE_SESSION_SCREENS", "0")
    assert v._screens_nav_param("people") == ""
    monkeypatch.setenv("ZOE_VOICE_SESSION_SCREENS", "1")                     # control
    assert v._screens_nav_param("people") == "screens=1"
    assert v._screens_nav_param("calendar") == ""                            # only the people navigation carries it
    assert "_screens_nav_param(domain)" in inspect.getsource(v._broadcast_skybridge_ui)


# -- 7. review round 2: frame order, session tags, flag-off = main ---------------------------------------------------------

def _recorder(monkeypatch):
    sent = []

    async def _send(panel_id, event_type, data):
        await asyncio.sleep(0)                      # a real socket yields: order must not depend on luck
        sent.append((panel_id, event_type, dict(data)))
        return 1

    async def _name(member_id):
        await asyncio.sleep(0)
        return "Someone"

    monkeypatch.setattr(vs, "send_to_panel", _send)
    monkeypatch.setattr(vs, "display_name", _name)
    return sent


async def test_a_turn_that_notices_the_expiry_sends_the_old_close_before_the_new_open(monkeypatch, _env):
    """The page must end up showing the NEW session: the expired session's close leaves before the new open, once, each frame
    tagged with its own session. Control: take the close out of the turn's events and send it from a separately scheduled
    ``publish`` task (the round-1 shape): with a yielding send the turn's open overtakes it and the LAST frame is a ``closed``."""
    sent = _recorder(monkeypatch)
    await vs.publish(_open("member-a").events)
    _env["now"][0] += 121
    d = _open("member-b")                                  # the verified turn notices A's expiry, then opens B
    await vs.publish(d.events)
    await _settle()
    frames = [(f[2]["state"], f[2]["member_id"], f[2].get("session")) for f in sent]
    assert [x[:2] for x in frames] == [("open", "member-a"), ("closed", "member-a"), ("open", "member-b")]
    assert frames[1][2] == frames[0][2] != frames[2][2]    # each frame names its own session


async def test_a_close_noticed_by_a_read_leaves_before_a_later_open(monkeypatch, _env):
    """A grant read expires A (its close is queued at once); a verified turn for B right after publishes its open.
    Control: revert ``_expire`` to ``asyncio.ensure_future(publish(...))`` and B's open overtakes A's close."""
    sent = _recorder(monkeypatch)
    await vs.publish(_open("member-a").events)
    g_a = [f[2]["grant"] for f in sent if f[2].get("grant")][0]
    _env["now"][0] += 121
    assert vs.member_for_grant(g_a) is None                # the read expires A and queues its close
    await vs.publish(_open("member-b").events)             # B's open, published at once
    await _settle()
    assert [(f[2]["state"], f[2]["member_id"]) for f in sent] == [
        ("open", "member-a"), ("closed", "member-a"), ("open", "member-b")]


async def test_flag_off_frames_and_timer_are_mains(monkeypatch, _env):
    """Flag off: the same sequence gives main's frames (no ``session`` tag, no grant), a read never publishes the expiry,
    and the timer publishes the close exactly as main. Control: flag on tags the frames (asserted at the end)."""
    monkeypatch.setenv("ZOE_VOICE_SESSION_SCREENS", "0")
    sent = _recorder(monkeypatch)
    d = _open("member-a")
    await vs.publish(d.events)
    assert sent == [(PANEL_A, "voice_session", {"panel_id": PANEL_A, "state": "open", "member_id": "member-a",
                                                 "ttl_s": vs.ttl_s(), "display_name": "Someone",
                                                 "badge": vs.text_for("badge_suffix", default="voice")})]
    gen = vs._SESSIONS[PANEL_A].generation
    _env["now"][0] += 121
    assert vs.active_member(PANEL_A) is None               # main: a read expires the session silently
    await _settle()
    assert len(sent) == 1
    vs._on_timer(PANEL_A, gen)                             # main: the record is gone, the timer sends nothing
    await _settle()
    assert len(sent) == 1
    await vs.publish(_open("member-a").events)
    gen = vs._SESSIONS[PANEL_A].generation
    _env["now"][0] += 121
    vs._on_timer(PANEL_A, gen)                             # main: the timer closes it and publishes the close
    await _settle()
    assert sent[-1] == (PANEL_A, "voice_session", {"panel_id": PANEL_A, "state": "closed", "member_id": "member-a",
                                                    "reason": "timeout"})
    assert vs._OUTBOX == {} and vs._PANEL_LOCKS == {}       # the ordering machinery never ran
    monkeypatch.setenv("ZOE_VOICE_SESSION_SCREENS", "1")   # control
    assert "session" in _open("member-b").events[-1]


async def test_an_empty_contacts_book_still_opens_the_screen_for_navigation():
    """Control: deleting the second ``_open_contacts_screen`` call (the declined / empty-book path) turns this red."""
    import inspect

    import routers.voice_tts as v

    src = inspect.getsource(v)
    i = src.index('_quick_intent.name == "people_search" and _scope_identity_user')
    branch = src[i:i + 3600]
    first = branch.index("await _open_contacts_screen(panel_id, text")
    after = branch.index("return _people_out")
    assert branch.index("await _open_contacts_screen(panel_id, text", after) > after > first


# -- 8. review round 3: the page's own deadline ------------------------------------------------------------------------

async def test_open_and_renewed_frames_carry_the_seconds_left_only_with_the_flag(monkeypatch, _env):
    """``expires_in_s`` = seconds the session has left (relative: no clock comparison). A renew moves it; a frame for a session
    that is no longer open says 0. Control: flag off, the same open frame has no ``expires_in_s`` (main's frame)."""
    sent = _recorder(monkeypatch)
    await vs.publish(_open("member-a").events)
    assert sent[-1][2]["expires_in_s"] == float(vs.ttl_s())
    _env["now"][0] += 30
    stale = {"panel_id": PANEL_A, "state": "renewed", "member_id": "member-a", "ttl_s": vs.ttl_s()}
    await vs.publish([dict(stale)])                         # a frame built 30 s ago, the session not renewed since
    assert sent[-1][2]["expires_in_s"] == float(vs.ttl_s() - 30)
    await vs.publish(_open("member-a").events)              # a verified turn renews: the deadline moves
    assert sent[-1][2]["expires_in_s"] == float(vs.ttl_s())
    vs._close(PANEL_A, "lock")
    await vs.publish([dict(stale)])
    assert sent[-1][2]["expires_in_s"] == 0.0               # not open any more: the page drops it at once
    monkeypatch.setenv("ZOE_VOICE_SESSION_SCREENS", "0")    # control
    vs.reset()
    await vs.publish(_open("member-a").events)
    assert "expires_in_s" not in sent[-1][2] and "session" not in sent[-1][2] and "grant" not in sent[-1][2]
