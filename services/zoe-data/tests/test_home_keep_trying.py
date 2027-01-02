"""A command for a device that is not connected is kept and done when it comes back (``home_keep_trying``, ZOE_HOME_KEEP_TRYING).
The REAL resolver, sender (``home_control.send``), loop and tier; faked: the house (its states and its one POST), the account
read, the permission of the panel, and the two channels the ending goes to. Every name and id is invented.

Controls run (break the line, the named test goes red):
  * ``if now is not None and _took(...)`` -> ``if now is not None`` in ``_act``: test_never_said_done_before_the_device_shows_it
  * ``p.task.cancel()`` dropped from ``_drop``: test_stop_calls_it_off, test_a_newer_command_replaces_it
  * ``if not await _still_allowed(p)`` -> ``if False``: test_permission_is_judged_again_before_sending
  * ``flag("ZOE_HOME_KEEP_TRYING") and`` -> ``True and`` at any one of the resolver's four calls, or ``if flag(...)`` -> ``if True``
    at either in ``home_control.send``: test_flag_off_is_todays_answer / test_every_way_into_the_module_is_behind_the_flag
  * ``(key, member, panel)`` and the ``_drop(old)`` after it -> a repeat by anyone keeps the old entry:
    test_the_latest_requester_is_the_one_judged_and_told
  * ``home_control_verdict() is False`` put back in ``tier``: test_stopping_needs_no_permission
  * ``if time.monotonic() >= p.deadline`` moved from ``sending`` back to before the post call in ``_act``:
    test_back_too_late_sends_nothing
  * ``if _way_in(eid, name)`` -> ``if False`` in ``offer``: test_a_switch_named_like_a_way_in_is_never_kept; -> ``if await
    _secure(eid, name)``: test_the_reply_waits_for_no_read; ``_secure`` -> ``False`` in ``_run``:
    test_one_the_household_calls_a_lock_is_never_tried; ``now_called`` dropped in ``_act``:
    test_a_device_that_becomes_a_way_in_while_it_waits_is_not_sent
"""
from __future__ import annotations

import ast
import asyncio
import contextlib
from pathlib import Path
import sys
from types import SimpleNamespace

import pytest

import home_control
import home_devices
import home_keep_trying as hkt
import home_opening
import kernel_door
import panel_principal
import skybridge_service
import smart_home_service as home

pytestmark = pytest.mark.ci_safe

HEATER, LAMP, UNIT = "switch.test_heater", "light.test_lamp", "climate.test_unit"
MEMBER, PANEL = "member-quill", "panel-zed"
OTHER, PANEL_2 = "member-rook", "panel-yon"


class House:
    """States by entity id; a POST is recorded and, unless ``deaf``, changes the state."""

    def __init__(self):
        self.state = {HEATER: "unavailable", LAMP: "off", UNIT: "unavailable"}
        self.attrs = {UNIT: {"temperature": 22.0, "min_temp": 16, "max_temp": 30, "hvac_modes": ["off", "heat", "cool"]}}
        self.names = {HEATER: "Den Heater", LAMP: "Den Lamp", UNIT: "Den Unit"}
        self.sent, self.reads, self.deaf = [], [], False

    def row(self, eid):
        return {"entity_id": eid, "state": self.state[eid], "attributes": {"friendly_name": self.names[eid], **self.attrs.get(eid, {})}}

    async def get(self, path):
        self.reads.append(path)
        if path.startswith("/entities/"):
            return self.row(path.rsplit("/", 1)[1])
        return {"/lights": {"lights": [self.row(LAMP)]}, "/switches": {"switches": [self.row(HEATER)]},
                "/entities?domain=climate": {"entities": [self.row(UNIT)]}}.get(path, {})

    async def post(self, url, json):
        self.sent.append(json)
        eid, action = json["entity_id"], json["action"]
        if not self.deaf:
            if action == "set_temperature":
                self.attrs[eid] = {**self.attrs[eid], **json["data"]}
            else:
                self.state[eid] = "on" if action == "turn_on" else "off"
        return SimpleNamespace(status_code=200, json=lambda: {"message": "Successfully executed"})


@pytest.fixture
def house(monkeypatch):
    h = House()
    told = SimpleNamespace(panel=[], cards=[], quiet=False, role="user", judged=[], kinds={})
    h.told = told

    class Client:
        def __init__(self, **k):
            pass

        async def __aenter__(self):
            return SimpleNamespace(post=h.post)

        async def __aexit__(self, *a):
            return False

    class Db:
        async def execute(self, sql, args):
            assert "auth_users" in sql
            told.judged.append(args[0])

            async def fetchone():
                return (told.role,) if told.role else None
            return SimpleNamespace(fetchone=fetchone)

    @contextlib.asynccontextmanager
    async def db():
        yield Db()

    async def announce(_db, **k):
        told.panel.append(k)

    async def create(member, kind, title, text, **k):
        told.cards.append((member, text))
        return "n1"

    async def no_scenes():
        return []

    async def kinds(ids, db=None):
        return {i: told.kinds[i] for i in ids if i in told.kinds}

    import db_compat
    import notifications_store
    import voice_announce

    monkeypatch.setattr(db_compat, "get_compat_db", db)
    monkeypatch.setattr(voice_announce, "enqueue_announcement", announce)
    monkeypatch.setattr(notifications_store, "create", create)
    monkeypatch.setattr(skybridge_service, "_timer_quiet_now", lambda: told.quiet)
    monkeypatch.setattr(home, "_ha_get", h.get)
    monkeypatch.setattr(home_devices, "_read", kinds)
    monkeypatch.setattr(home, "list_scenes", no_scenes)
    monkeypatch.setattr(home, "OFFLINE_REREAD_S", 0.0)
    monkeypatch.setattr(home_control, "httpx", SimpleNamespace(AsyncClient=Client))
    monkeypatch.setattr(hkt, "POLL_S", 0.01)
    monkeypatch.setattr(hkt, "CONFIRM_EVERY_S", 0.0)
    monkeypatch.setenv("ZOE_HOME_KEEP_TRYING", "1")
    monkeypatch.delenv("ZOE_OS_HOME", raising=False)
    hkt._PENDING.clear()
    hkt._OWED.clear()
    yield h
    hkt._PENDING.clear()
    hkt._OWED.clear()


def caller(member, panel):
    kernel_door.note_actor(member or "guest")
    home_opening.note_turn({"user_id": member or "guest", "role": "user" if member else "guest", "panel_id": panel}, None)
    skybridge_service.bind_timer_panel(panel)
    panel_principal.record_home_control(True)


def turn(fn, *, member=MEMBER, panel=PANEL):
    """One event loop, one request scope (the middleware's), one turn's identity noted as the entry points note it."""
    async def go():
        caller(member, panel)
        return await fn()
    with kernel_door.request_scope():
        return asyncio.run(go())


async def say(action, eid="", query="", **more):
    i = SimpleNamespace(action=action, entity_id=eid, entity_ids=(), query=query, duration_seconds=0, **more)
    return (await home.resolve_smart_home(i, bounded=True))["spoken_summary"]


async def until(done, tries=300):
    for _ in range(tries):
        if done():
            return
        await asyncio.sleep(0.01)
    raise AssertionError("never happened")


def lines(h):
    return [k["message"] for k in h.told.panel]


def test_done_when_the_device_comes_back_and_told_at_the_panel(house):
    async def go():
        said = await say("turn_on", HEATER)
        assert "isn't connected right now" in said and "keep trying" in said and "turned" not in said.lower()
        await asyncio.sleep(0.05)
        assert house.sent == [] and lines(house) == []
        house.state[HEATER] = "off"
        await until(lambda: lines(house))
    turn(go)
    assert house.sent == [{"entity_id": HEATER, "action": "turn_on"}]
    assert lines(house) == ["Den Heater is connected again, and I've turned it on."]
    told = house.told.panel[0]
    assert (told["user_id"], told["panel_id"], told["trigger_type"]) == (MEMBER, PANEL, "device_retry")
    import voice_announce
    assert "device_retry" in voice_announce.PANEL_SCOPED_TRIGGERS and hkt._PENDING == {}


def test_never_said_done_before_the_device_shows_it(house):
    house.deaf = True

    async def go():
        await say("turn_on", HEATER)
        house.state[HEATER] = "off"
        await until(lambda: lines(house))
    turn(go)
    assert len(house.sent) == 1 and lines(house) == ["Den Heater came back and I tried to turn it on, but I can't tell whether it worked."]


def test_the_window_ends_and_they_are_told(house, monkeypatch):
    monkeypatch.setattr(hkt, "_window_s", lambda: 0.05)

    async def go():
        await say("turn_on", HEATER)
        await until(lambda: lines(house))
    turn(go)
    assert house.sent == [] and lines(house) == ["Den Heater still isn't connected, so I didn't turn it on. I've stopped trying."]


def test_the_same_request_again_does_not_stack(house):
    async def go():
        await say("turn_on", HEATER)
        ends = hkt._PENDING[HEATER].deadline
        assert "I'm still trying" in await say("turn_on", HEATER)
        assert list(hkt._PENDING) == [HEATER] and hkt._PENDING[HEATER].deadline == ends       # nor is its time extended
        house.state[HEATER] = "off"
        await until(lambda: lines(house))
        await asyncio.sleep(0.05)
    turn(go)
    assert len(house.sent) == 1 and len(lines(house)) == 1


@pytest.mark.parametrize("second", [OTHER, None])
def test_the_latest_requester_is_the_one_judged_and_told(house, monkeypatch, second):
    """The same words from somebody else: theirs is the one kept, so THEIR permission is judged and THEY hear how it ended."""
    judged = []

    async def may(request, user, db=None):
        judged.append(user["panel_id"])
        return True

    monkeypatch.setattr(panel_principal, "may_control_home", may)

    async def go():
        await say("turn_on", HEATER)
        caller(second, PANEL_2)
        assert "keep trying" in await say("turn_on", HEATER)
        house.state[HEATER] = "off"
        await until(lambda: lines(house))
        await asyncio.sleep(0.05)
    turn(go)
    assert (house.told.judged, judged) == (([OTHER], []) if second else ([], [PANEL_2]))
    (told,) = house.told.panel
    assert (told["user_id"], told["panel_id"]) == (second or "guest", PANEL_2) and len(house.sent) == 1


def scripted_door(monkeypatch, refuse_from=99):
    """The kernel's home door on, its two calls replaced: asks are allowed until the ``refuse_from``-th."""
    import os_shadow

    asks, reports = [], []

    async def ask_door(area, verb, person, **ids):
        asks.append((person, ids.get("target")))
        return ("refuse", "adults_only", None, None) if len(asks) >= refuse_from else ("allow", "-", len(asks), {})

    monkeypatch.setenv("ZOE_OS_HOME", "kernel")
    monkeypatch.setattr(os_shadow, "ask_door", ask_door)
    monkeypatch.setattr(os_shadow, "report_door", lambda area, ask, outcome, stamps=None: reports.append((ask, outcome)))
    return asks, reports


@pytest.mark.parametrize("slow", ["permission", "adults-only check", "home door"])
def test_back_too_late_sends_nothing(house, monkeypatch, slow):
    """The time runs out inside something awaited on the way to the post, the last of them included."""
    import action_doors

    reports = scripted_door(monkeypatch)[1] if slow == "home door" else None
    where, name = {"permission": (hkt, "_still_allowed"), "adults-only check": (home_opening, "refused"),
                   "home door": (action_doors, "before_home")}[slow]
    real = getattr(where, name)

    async def takes_the_rest(*a, **k):
        out = await real(*a, **k)
        for p in hkt._PENDING.values():
            p.deadline = 0.0
        return out

    monkeypatch.setattr(where, name, takes_the_rest)

    async def go():
        await say("turn_on", HEATER)
        house.state[HEATER] = "off"
        await until(lambda: lines(house))
    turn(go)
    assert house.sent == [] and lines(house) == ["Den Heater came back too late, so I didn't turn it on. I've stopped trying."]
    assert reports in (None, [(1, "failed"), (2, "failed")])               # the kernel's ask is closed, not left open


@pytest.mark.parametrize("action", ["turn_on", "turn_off"])
def test_a_switch_named_like_a_way_in_is_never_kept(house, action):
    house.names[HEATER] = "Garage Door"

    async def go():
        assert (await say(action, HEATER)).endswith("looks offline right now.") and hkt._PENDING == {}
        house.state[HEATER] = "off"
        await asyncio.sleep(0.05)
    turn(go)
    assert house.sent == [] and lines(house) == []


@pytest.mark.parametrize("how", ["lock", "cover", "unreadable"])
def test_one_the_household_calls_a_lock_is_never_tried(house, monkeypatch, how):
    """That is a stored row, so the background task reads it, before it looks at the device even once. She says so."""
    if how == "unreadable":
        async def broken(ids, db=None):
            raise OSError("no table")
        monkeypatch.setattr(home_devices, "_read", broken)
    else:
        house.told.kinds[HEATER] = (how, None)

    async def go():
        await say("turn_on", HEATER)
        house.state[HEATER] = "off"
        await until(lambda: lines(house))
    turn(go)
    assert house.sent == [] and hkt._PENDING == {} and f"/entities/{HEATER}" not in house.reads
    assert lines(house) == ["Den Heater isn't something I do later on my own, so I didn't turn it on. Ask me again when it's connected."]


def test_the_reply_waits_for_no_read(house, monkeypatch):
    """The stored kind is read by the background task: the reply is out while that read is stuck, and nothing is tried until it is in."""
    async def go():
        ready = asyncio.Event()

        async def stuck(ids, db=None):
            await ready.wait()
            return {}

        monkeypatch.setattr(home_devices, "_read", stuck)
        assert "keep trying" in await asyncio.wait_for(say("turn_on", HEATER), 1)
        house.state[HEATER] = "off"
        await asyncio.sleep(0.05)
        assert house.sent == [] and f"/entities/{HEATER}" not in house.reads
        ready.set()
        await until(lambda: lines(house))
    turn(go)
    assert len(house.sent) == 1


def test_every_secure_domain_counts_and_an_indoor_light_does_not(house):
    async def go():
        for eid in ("lock.a", "cover.a", "valve.a", "alarm_control_panel.a"):
            assert await hkt._secure(eid, "Thing"), eid
        for eid, name in (("switch.a", "Outdoor Fan"), ("switch.b", "Clock"), ("light.a", "Front Door Light"), (HEATER, "Den Heater")):
            assert not await hkt._secure(eid, name), name
    turn(go)


@pytest.mark.parametrize("how", ["renamed", "called a lock"])
def test_a_device_that_becomes_a_way_in_while_it_waits_is_not_sent(house, how):
    async def go():
        await say("turn_on", HEATER)
        await until(lambda: f"/entities/{HEATER}" in house.reads)           # the first check is past
        if how == "renamed":
            house.names[HEATER] = "Garage Door"
        else:
            house.told.kinds[HEATER] = ("lock", None)
        house.state[HEATER] = "off"
        await until(lambda: lines(house))
    turn(go)
    assert house.sent == [] and "isn't something I do later" in lines(house)[0]


@pytest.mark.parametrize("member", [None, "child-wren"])
def test_stopping_needs_no_permission(house, monkeypatch, member):
    """A caller who may not control the house (a guest, a child) still stops it, through the real tier list."""
    import fast_tiers
    import intent_router

    async def quiet_house(_user):
        return False

    monkeypatch.setattr(intent_router, "_something_running_now", quiet_house)

    async def go():
        await say("turn_on", HEATER)
        caller(member, PANEL)
        panel_principal.record_home_control(False)
        out = await fast_tiers.resolve("stop", member or "guest", "s1", channel="voice", phase="conversation",
                                       extra_ctx={"panel_id": PANEL})
        assert out.tier == "home_keep_trying" and hkt._PENDING == {}
        house.state[HEATER] = "off"
        await asyncio.sleep(0.05)
    turn(go)
    assert house.sent == []


def test_a_newer_command_replaces_it(house):
    """A contrary one while still away replaces it; one that really goes out (any sender, here a tap) drops it."""
    async def go():
        await say("turn_on", HEATER)
        await say("turn_off", HEATER)
        house.state[HEATER] = "on"
        await until(lambda: lines(house))
        assert [b["action"] for b in house.sent] == ["turn_off"]
        house.state[HEATER] = "unavailable"
        await say("turn_on", HEATER)
        await home_control.send("http://hub", home_control.DEVICE, {"entity_id": HEATER, "action": "turn_off"})
        assert hkt._PENDING == {}
        await asyncio.sleep(0.05)
    turn(go)
    assert [b["action"] for b in house.sent] == ["turn_off", "turn_off"] and len(lines(house)) == 1


@pytest.mark.parametrize("words", ["stop", "Cancel.", "never mind", "stop trying", "stop trying to turn on the heater", "cancel the heater"])
def test_stop_calls_it_off(house, monkeypatch, words):
    import intent_router

    async def quiet_house(_user):
        return False

    monkeypatch.setattr(intent_router, "_something_running_now", quiet_house)

    async def go():
        await say("turn_on", HEATER)
        out = await hkt.tier(words, MEMBER, panel_id=PANEL)
        assert out.reply == "Okay, I've stopped trying Den Heater."
        house.state[HEATER] = "off"
        await asyncio.sleep(0.08)
        assert await hkt.tier(words, MEMBER, panel_id=PANEL) is None        # nothing waiting: not this tier's turn
    turn(go)
    assert house.sent == [] and lines(house) == []


def test_a_bare_stop_also_reaches_what_is_playing_and_other_words_call_nothing_off(house, monkeypatch):
    import intent_router

    async def music(_user):
        return True

    monkeypatch.setattr(intent_router, "_something_running_now", music)

    async def go():
        await say("turn_on", HEATER)
        for words in ("stop the music", "cancel the lamp", "what time is it", "don't stop"):
            assert await hkt.tier(words, MEMBER, panel_id=PANEL) is None and HEATER in hkt._PENDING, words
        assert await hkt.tier("stop", "someone-else", panel_id="other-panel") is None and HEATER in hkt._PENDING
        assert await hkt.tier("stop", MEMBER, panel_id=PANEL) is None and hkt._PENDING == {}
    turn(go)


@pytest.mark.parametrize("role", ["guest", None])
def test_permission_is_judged_again_before_sending(house, role):
    async def go():
        await say("turn_on", HEATER)
        house.told.role = role                       # made a guest, or removed, while it waited
        house.state[HEATER] = "off"
        await until(lambda: lines(house))
    turn(go)
    assert house.sent == [] and "not allowed" in lines(house)[0]


def test_a_member_erased_while_it_waits_leaves_no_trace(house, monkeypatch):
    import user_erase_gate

    async def go():
        await say("turn_on", HEATER)
        task = hkt._PENDING[HEATER].task
        monkeypatch.setattr(user_erase_gate, "generation", lambda uid: 7)
        house.told.role = None
        house.state[HEATER] = "off"
        await task
    turn(go)
    assert house.sent == [] and lines(house) == [] and house.told.cards == [] and hkt._OWED == {}


@pytest.mark.parametrize("later", ["allow", "refuse"])
def test_with_the_kernel_door_on_it_is_asked_both_times_as_the_requester(house, monkeypatch, later):
    """The ask made when the command is given is closed ``failed`` (nothing was sent); the one before the send decides."""
    asks, reports = scripted_door(monkeypatch, refuse_from=2 if later == "refuse" else 99)

    async def go():
        assert "keep trying" in await say("turn_on", HEATER)
        house.state[HEATER] = "off"
        await until(lambda: lines(house))
    turn(go)
    assert asks == [(MEMBER, HEATER)] * 2
    if later == "allow":
        assert reports == [(1, "failed"), (2, "done")] and len(house.sent) == 1 and "I've turned it on" in lines(house)[0]
    else:
        assert reports == [(1, "failed")] and house.sent == [] and "turned" not in lines(house)[0]


def test_the_panel_with_nobody_identified_is_judged_again_too(house, monkeypatch):
    allowed = []

    async def may(request, user, db=None):
        allowed.append(user["panel_id"])
        return False

    monkeypatch.setattr(panel_principal, "may_control_home", may)

    async def go():
        await say("turn_on", HEATER)
        house.state[HEATER] = "off"
        await until(lambda: lines(house))
    turn(go, member=None)
    assert allowed == [PANEL] and house.sent == [] and "not allowed" in lines(house)[0]


def test_a_refusal_when_asked_keeps_nothing(house, monkeypatch):
    async def no(*a, **k):
        raise kernel_door.Refused("adults_only")

    monkeypatch.setattr(home_control, "ask_all", no)

    async def go():
        with pytest.raises(kernel_door.Refused):
            await say("turn_on", HEATER)
    turn(go)
    assert hkt._PENDING == {}


def test_reachable_devices_act_now_and_only_the_others_wait(house):
    async def go():
        i = SimpleNamespace(action="turn_on", entity_id="", entity_ids=(HEATER, LAMP), query="", duration_seconds=0)
        said = (await home.resolve_smart_home(i, bounded=True))["spoken_summary"]
        assert said.startswith("Turned Den Lamp on. Den Heater isn't connected") and list(hkt._PENDING) == [HEATER]
        assert [b["entity_id"] for b in house.sent] == [LAMP]
    turn(go)


def test_a_relative_temperature_is_from_what_the_unit_is_set_to_when_it_is_back(house):
    async def go():
        await say("set_temperature", UNIT, degrees=None, delta=-2.0)
        house.attrs[UNIT]["temperature"] = 25.0
        house.state[UNIT] = "cool"
        await until(lambda: lines(house))
    turn(go)
    assert house.sent == [{"entity_id": UNIT, "action": "set_temperature", "data": {"temperature": 23.0}}]
    assert lines(house) == ["Den Unit is connected again, and I've set it to 23 degrees."]


def test_quiet_hours_a_member_gets_a_notification_and_the_panel_guest_hears_it_next_time(house, monkeypatch):
    house.told.quiet = True
    monkeypatch.setattr(hkt, "_window_s", lambda: 0.03)

    async def member():
        await say("turn_on", HEATER)
        await until(lambda: house.told.cards)
    turn(member)
    assert lines(house) == [] and house.told.cards[0][0] == MEMBER

    async def guest():
        await say("turn_on", HEATER)
        await until(lambda: hkt._OWED)
        assert "still isn't connected" in hkt.owed() and hkt.owed() == ""
    turn(guest, member=None)
    assert lines(house) == [] and len(house.told.cards) == 1


def test_endings_no_channel_carried_are_said_wherever_the_member_is_next(house, monkeypatch):
    import notifications_store

    async def no_card(*a, **k):
        return None

    monkeypatch.setattr(notifications_store, "create", no_card)
    monkeypatch.setattr(hkt, "_window_s", lambda: 0.03)
    house.told.quiet = True

    async def go():
        await say("turn_on", HEATER)
        await say("turn_on", UNIT)
        await until(lambda: sum(map(len, hkt._OWED.values())) == 2)
        caller(OTHER, PANEL)
        assert hkt.owed() == ""
        caller(MEMBER, PANEL_2)
        said = hkt.owed()
        assert "Den Heater" in said and "Den Unit" in said and hkt.owed() == ""
    turn(go)


def test_nobody_to_tell_later_gets_todays_answer(house):
    assert turn(lambda: say("turn_on", HEATER), member=None, panel="") == "Den Heater looks offline right now."
    assert hkt._PENDING == {}


@pytest.mark.parametrize("eid, todays", [(HEATER, "Den Heater looks offline right now."),
                                         (UNIT, "Den Unit isn't connected right now, so I haven't changed anything.")])
def test_flag_off_is_todays_answer(house, monkeypatch, eid, todays):
    monkeypatch.delenv("ZOE_HOME_KEEP_TRYING")
    monkeypatch.setitem(sys.modules, "home_keep_trying", None)        # an import of it, anywhere, would raise

    calls = []

    async def called(*a, **k):
        calls.append(a)

    monkeypatch.setattr(home, "_keep_trying", called)                 # nothing is called or awaited: the flag is read at the call

    async def go():
        assert await say("turn_on", eid) == todays
        assert "keep trying" not in await say("set_temperature", UNIT, degrees=21.0, delta=None)
        i = SimpleNamespace(action="turn_on", entity_id="", entity_ids=(HEATER, LAMP), query="", duration_seconds=0)
        assert (await home.resolve_smart_home(i, bounded=True))["spoken_summary"] == "Turned Den Lamp on."
        import fast_tiers
        await fast_tiers.resolve("stop", MEMBER, "s1", channel="voice", phase="conversation", extra_ctx={"panel_id": PANEL})
    turn(go)
    assert [b["entity_id"] for b in house.sent] == [LAMP] and hkt._PENDING == {} and calls == []


def test_the_tier_is_wired_into_the_conversation_half(house, monkeypatch):
    import fast_tiers
    import intent_router

    async def quiet_house(_user):
        return False

    monkeypatch.setattr(intent_router, "_something_running_now", quiet_house)

    async def go():
        await say("turn_on", HEATER)
        out = await fast_tiers.resolve("stop trying", MEMBER, "s1", channel="voice", phase="conversation",
                                       extra_ctx={"panel_id": PANEL})
        assert out.tier == "home_keep_trying" and hkt._PENDING == {}
    turn(go)


def test_forgetting_a_member_leaves_nothing_waiting_or_untold(house):
    async def go():
        await say("turn_on", HEATER)
        hkt._OWED[("member", MEMBER)] = [("x", 0.0, 0)]
        hkt._OWED[("member", OTHER)] = [("y", 0.0, 0)]
        hkt.forget_user(MEMBER)
        assert hkt._PENDING == {} and list(hkt._OWED) == [("member", OTHER)]
        house.state[HEATER] = "off"
        await asyncio.sleep(0.05)
    turn(go)
    assert house.sent == [] and lines(house) == []


# ── STRUCTURE: every way into the module sits behind a flag read at that very place ───────────────────────────────────────────────

MODULE = "home_keep_trying"


def _is_flag(node):
    """``flag("ZOE_HOME_KEEP_TRYING")`` itself, or an ``and`` with it in."""
    if isinstance(node, ast.BoolOp) and isinstance(node.op, ast.And):
        return any(_is_flag(v) for v in node.values)
    return (isinstance(node, ast.Call) and (getattr(node.func, "id", None) or getattr(node.func, "attr", None)) in ("flag", "_flag")
            and [getattr(a, "value", None) for a in node.args] == ["ZOE_HOME_KEEP_TRYING"])


def _unguarded(tree):
    """``(loose, wrappers)``: lines that import the module, name it as a string, or use a function that imports it, without the flag
    read in front; and those functions. A function may import it unguarded: then every USE of the function must be guarded."""
    up = {c: p for p in ast.walk(tree) for c in ast.iter_child_nodes(p)}

    def guarded(node):
        while node in up:
            child, node = node, up[node]
            if isinstance(node, ast.If) and child in node.body and _is_flag(node.test):
                return True
            if isinstance(node, ast.BoolOp) and isinstance(node.op, ast.And) \
                    and any(_is_flag(v) for v in node.values[:node.values.index(child)]):
                return True
            if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.Lambda)):
                return False           # a guard around a definition says nothing about when it is called
        return False

    def home(node):
        while node in up and not isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
            node = up[node]
        return getattr(node, "name", None)

    loose, wrappers = [], set()
    for n in ast.walk(tree):
        if (isinstance(n, ast.Import) and any(a.name == MODULE for a in n.names)) or (isinstance(n, ast.ImportFrom) and n.module == MODULE) \
                or (isinstance(n, ast.Constant) and n.value == MODULE):
            if not guarded(n):
                wrappers.add(home(n)) if home(n) else loose.append(n.lineno)
    for n in ast.walk(tree):
        if (getattr(n, "id", None) in wrappers or getattr(n, "attr", None) in wrappers) and not guarded(n):
            loose.append(n.lineno)
    return loose, wrappers


def test_every_way_into_the_module_is_behind_the_flag():
    root = Path(hkt.__file__).parent
    uses, wrappers = {}, set()
    for f in root.rglob("*.py"):
        rel = f.relative_to(root)
        if rel.parts[0] in ("tests", ".venv", "venv") or rel.name == MODULE + ".py":
            continue
        text = f.read_text(encoding="utf-8", errors="ignore")
        if MODULE in text:
            loose, wraps = _unguarded(ast.parse(text))
            uses[rel.as_posix()] = loose
            wrappers |= {(rel.as_posix(), w) for w in wraps}
    assert {f: at for f, at in uses.items() if at} == {}
    assert {"smart_home_service.py", "home_control.py", "fast_tiers.py", "skybridge_service.py", "memory_service.py"} <= set(uses)
    assert wrappers == {("smart_home_service.py", "_keep_trying")}          # a new one is used in its own file only, or listed here


@pytest.mark.parametrize("bad, source", [
    (False, "def a():\n    if flag('ZOE_HOME_KEEP_TRYING'):\n        import home_keep_trying\n        home_keep_trying.sending(1)\n"),
    (False, "def w():\n    import home_keep_trying\ndef a():\n    return (flag('ZOE_HOME_KEEP_TRYING') and w()) or 1\n"),
    (True, "import home_keep_trying\n"),
    (True, "def w():\n    if flag('ZOE_HOME_KEEP_TRYING'):\n        pass\n    import home_keep_trying\ndef a():\n    w()\n"),
    (True, "def w():\n    import home_keep_trying\ndef a():\n    return w() and flag('ZOE_HOME_KEEP_TRYING')\n"),
    (True, "def w():\n    import home_keep_trying\ndef a():\n    if flag('ZOE_OTHER'):\n        w()\n"),
    (True, "def w():\n    import home_keep_trying\ndef a():\n    if flag('ZOE_HOME_KEEP_TRYING'):\n        pass\n    else:\n        w()\n"),
    (True, "def w():\n    importlib.import_module('home_keep_trying')\ndef a():\n    w()\n"),
])
def test_the_scan_sees_an_unguarded_way_in(bad, source):
    assert bool(_unguarded(ast.parse(source))[0]) is bad
