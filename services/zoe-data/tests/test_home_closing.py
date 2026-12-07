"""Securing the house is everyone's, opening it is an identified adult's: the same with the Zoe OS home door ON as with it off.

The finding (switch-on rehearsal, 6 December, ``ZOE_OS_HOME=kernel``): with the door on, a child, a guest, the bare shared panel
and an adult nobody identified this turn could not LOCK the front door or CLOSE the garage: the kernel refused
``lock.close.adults`` as ``adults_only``. With the door off (main) anyone who may control the house locks, closes, arms and stops
(``home_opening``: "Lock, close and arm stay open to everyone who may control the house"); only OPENING needs an identified adult.

What must hold, through the ONE sender (``home_control.send``) and the REAL Zoe OS kernel (``labs/zoe-os/shadow_daemon.py``):
  * the CLOSING direction (``home_opening.CLOSING``: lock, close a cover / garage / valve, arm an alarm, stop a cover) is allowed,
    sent and recorded by the kernel for exactly the callers main allows it for with the door off: a child, a guest member, the
    bare panel, a voice nobody identified, a fresh adult PIN with an unidentified voice, and an adult;
  * the OPENING direction (unlock, open, disarm) is refused for every one of those callers but the identified adult, and nothing
    is sent: by the adults-only check in the sender AND, asked on its own, by the kernel's door (so neither alone holds the line);
  * a lock's "who may use it" setting can never be opened to anyone but adults;
  * kernel down: locking still goes through for everyone; unlocking is refused, an adult's included;
  * someone NOT on the kernel's roster (a stranger, a member taken off it) is refused ``unknown_person`` for a lock exactly as for
    a light with the door on (the roster rule is the door's for every act; closing is not made an exception to it).

Every entity id and person here is invented. Controls (each run against the code, seen failing, then restored):
  ``close_free_dropped`` (``CLOSE_FREE`` emptied in the kernel and in ``action_doors``) -> every "may close" test fails;
  ``close_free_widened`` (``lock.open``, ``lock.set``, ``cover.open`` added to ``CLOSE_FREE`` in both) -> every door-level
  refusal test fails.
"""
from __future__ import annotations

import asyncio
import sqlite3
import time
from contextlib import closing

import pytest

import action_doors
import home_control
import home_devices
import home_opening
import kernel_door
import os_shadow
from test_home_temperature import _Wire
from test_os_shadow_contract import DAEMON, _request, kernel_db, start, state, stop  # noqa: F401 - ``state`` is a fixture

pytestmark = pytest.mark.ci_safe

ADULT, KID, VISITOR, STRANGER = "member-hc-adult", "member-hc-kid", "member-hc-visit", "member-hc-nobody"
LOCK, ALARM, GARAGE, VALVE, LAMP = ("lock.demo_hc_door", "alarm_control_panel.demo_hc", "cover.demo_hc_garage",
                                    "valve.demo_hc_main", "light.demo_hc_lamp")
BRIDGE = "http://bridge.invalid"

#: who is calling, as each entry point notes it: ``(actor noted for the door, the turn's user record, the voice note or None)``.
#: ``voice`` = ``(fresh PIN member, speaker verified this turn, named guest)``, as ``routers/voice_tts`` notes it.
CALLERS = {
    "child": (KID, {"user_id": KID}, None),
    "guest": (VISITOR, {"user_id": VISITOR}, None),
    "bare_panel": ("guest", {"user_id": "guest"}, None),
    "unidentified_voice": ("guest", {"user_id": "guest"}, (None, None, False)),
    "pin_adult_unidentified_voice": ("guest", {"user_id": "guest"}, (ADULT, None, False)),
}
#: every closing service the brief names, one per secure domain kind (all in ``home_opening.CLOSING``)
CLOSES = [(LOCK, "lock"), (GARAGE, "close_cover"), (ALARM, "alarm_arm_away"), (GARAGE, "stop_cover"), (VALVE, "close_valve"),
          (ALARM, "alarm_arm_custom_bypass")]
#: the opening direction: unlock, open, disarm, and a generic toggle on a lock (counts as opening)
OPENS = [(LOCK, "unlock"), (LOCK, "open"), (GARAGE, "open_cover"), (ALARM, "alarm_disarm"), (VALVE, "open_valve"), (LOCK, "toggle")]


@pytest.fixture
def house(state, monkeypatch):
    """The real kernel with an adult, a child and a guest member on its roster; the home door on; the real sender and door; the
    bridge a recorder (no Home Assistant). Nothing is set for any device: each is its domain's kind (a lock or a cover, always
    ``adults``)."""
    if not DAEMON.is_file():
        pytest.skip("the lab kernel is not in this tree")
    assert {s for _, s in CLOSES} <= home_opening.CLOSING and not {s for _, s in OPENS} & home_opening.CLOSING
    proc = start(state, [{"id": ADULT, "role": "adult"}, {"id": KID, "role": "child", "guardians": [ADULT]}, VISITOR],
                 monkeypatch)
    monkeypatch.setenv("ZOE_OS_LIST_SHADOW", "off")
    monkeypatch.setenv("ZOE_OS_HOME", "kernel")
    monkeypatch.setattr(os_shadow, "ASK_DEADLINE_S", 2.0)
    events: list = []

    async def adult(user_id):                   # the account record says who is an adult (``manner_block.is_adult``)
        return user_id == ADULT

    async def rows(ids, db=None):
        return {}

    real_ask = os_shadow.ask_door

    async def ask(area, verb, person, **kw):
        events.append(("ask", verb, person or ("panel" if kw.get("panel") else "")))
        return await real_ask(area, verb, person, **kw)

    monkeypatch.setattr(home_opening, "_adult", adult)
    monkeypatch.setattr(home_devices, "_read", rows)
    monkeypatch.setattr(os_shadow, "ask_door", ask)
    wire = _Wire(monkeypatch, events)
    try:
        yield {"proc": proc, "events": events, "wire": wire, "state": state}
    finally:
        kernel_door._ACTOR.set(None)
        stop(proc)


def _note(caller):
    actor, user, voice = CALLERS[caller] if caller in CALLERS else (caller, {"user_id": caller}, None)
    kernel_door.note_actor(actor)
    home_opening.note_turn(user, None)
    if voice is not None:
        home_opening.note_voice_turn(*voice)


def _send(caller, entity, service):
    """One command through the one sender, as ``caller``: ``"sent"``, or the refusal (``"opening"``: the adults-only check;
    else the kernel door's closed reason)."""
    async def turn():
        _note(caller)
        try:
            await home_control.send(BRIDGE, home_control.DEVICE, {"entity_id": entity, "action": service})
            return "sent"
        except home_opening.Refused:
            return "opening"
        except kernel_door.Refused as exc:
            return exc.reason

    return asyncio.run(_request(turn()))


def _door_alone(caller, entity, service):
    """The kernel's door ON ITS OWN (``action_doors.before_home``, as if the adults-only check had let it through): ``"allow"``
    or the closed reason. Proves the door holds the opening line by itself too."""
    async def turn():
        _note(caller)
        try:
            asked = await action_doors.before_home(home_control.DEVICE, {"entity_id": entity, "action": service})
        except kernel_door.Refused as exc:
            return exc.reason
        action_doors.after(asked, False)       # never sent: closed ``failed``
        return asked.decision

    return asyncio.run(_request(turn()))


def _recorded(state, verbs: set, n: int) -> list:
    """The kernel's closed asks (``intents`` with a receipt) for these verbs: ``(verb, person)``, waiting for ``n``."""
    end, rows = time.monotonic() + 10, []
    while time.monotonic() < end:
        try:
            with closing(kernel_db(state)) as db:
                rows = [r for r in db.execute("SELECT action, person FROM intents WHERE receipt_seq IS NOT NULL").fetchall()
                        if r[0] in verbs]
        except sqlite3.OperationalError:
            rows = []
        if len(rows) >= n:
            break
        time.sleep(0.05)
    return rows


# ── 1. CLOSING: allowed, sent and recorded for every caller main lets close ───────────────────────────────────────────────────
@pytest.mark.parametrize("caller", list(CALLERS))
def test_a_child_a_guest_the_panel_and_an_unidentified_adult_may_secure_the_house(house, caller):
    """Each closing service (lock, close the garage, arm the alarm, stop a cover, close a valve) is asked of the kernel as a
    ``close`` verb, allowed, sent once, and recorded by the kernel as a closed ask. Control ``close_free_dropped`` -> the first
    command is refused ``adults_only`` for the child, the guest, the panel and the unidentified voice."""
    for entity, service in CLOSES:
        house["wire"].posts.clear()
        assert _send(caller, entity, service) == "sent", (caller, entity, service)
        assert house["wire"].posts == [{"entity_id": entity, "action": service}], (caller, service)
    verbs = {e[1] for e in house["events"] if isinstance(e, tuple)}
    assert verbs == {"lock.close.adults", "cover.close.adults"}, verbs
    assert len(_recorded(house["state"], verbs, len(CLOSES))) == len(CLOSES)


def test_the_child_locking_the_front_door_is_recorded_as_the_child_and_the_panel_as_the_panel(house):
    """The kernel's record says WHO secured the house: the child by their id, the bare panel as the panel."""
    assert _send("child", LOCK, "lock") == "sent"
    assert _send("bare_panel", GARAGE, "close_cover") == "sent"
    got = sorted(_recorded(house["state"], {"lock.close.adults", "cover.close.adults"}, 2))
    assert got == [("cover.close.adults", "panel"), ("lock.close.adults", KID)], got


# ── 2. OPENING: refused for every one of those callers, nothing sent; the door alone refuses it too ──────────────────────────
@pytest.mark.parametrize("caller", list(CALLERS))
def test_none_of_them_may_unlock_open_or_disarm_and_nothing_is_sent(house, caller):
    """The SECURITY PIN, as strong as the first half: through the sender every opening command is refused by the adults-only
    check and nothing is sent; asked of the kernel's door ON ITS OWN, every one is refused ``adults_only`` (a door that let an
    opening through would be caught here even with the sender's check in front of it). Control ``close_free_widened`` -> the
    door-level assertion fails (the kernel allows ``lock.open.adults``)."""
    for entity, service in OPENS:
        house["wire"].posts.clear()
        assert _send(caller, entity, service) == "opening", (caller, entity, service)
        assert house["wire"].posts == [], (caller, service)
        assert _door_alone(caller, entity, service) == "adults_only", (caller, entity, service)


def test_an_identified_adult_may_open_and_close(house):
    """The positive control for the refusals above: the identified adult opens (so the refusal is about WHO, not a broken
    path) and closes."""
    for entity, service in (*OPENS, *CLOSES):
        assert _send(ADULT, entity, service) == "sent", (entity, service)
    assert len(house["wire"].posts) == len(OPENS) + len(CLOSES)


def test_a_locks_setting_can_never_be_opened_to_anyone_but_adults():
    """Closing is open whoever the lock is for, and that is the ONLY widening: a lock, an alarm panel, a cover and a valve stay
    ``adults`` whatever is stored or asked, and a secure kind for anyone else is not a verb."""
    for entity, kind in ((LOCK, "lock"), (ALARM, "lock"), (GARAGE, "cover"), (VALVE, "cover")):
        assert home_devices.settle(entity, kind, "everyone") == (kind, "adults")
        assert home_devices.who_choices(kind, entity) == ("adults",)
        for who in ("everyone", "household"):
            with pytest.raises(home_devices.DeviceError) as exc:
                home_devices.wanted(entity, (kind, "adults"), who=who)
            assert exc.value.code == "always_adults"
    verbs = os_shadow.AREAS["home"].verbs
    assert not [v for v in verbs if v.split(".")[0] in ("lock", "cover") and not v.endswith(".adults")]
    assert not [v for v in verbs if v.startswith(("device.set.lock.", "device.set.cover.")) and not v.endswith(".adults")]


# ── 3. the kernel down ───────────────────────────────────────────────────────────────────────────────────────────────────────
def test_kernel_down_locking_still_goes_through_and_unlocking_is_refused(house):
    """The kernel unreachable: closing is not SECURE (it cannot open the house), so it is sent for everyone (``not_checked``);
    unlocking is refused for everyone, the identified adult included (``unavailable``: never opened unchecked). Control
    ``close_free_dropped`` -> the child's lock is refused ``adults_only``."""
    stop(house["proc"])
    for caller in (*CALLERS, ADULT):
        house["wire"].posts.clear()
        assert _send(caller, LOCK, "lock") == "sent", caller
        assert _send(caller, GARAGE, "close_cover") == "sent", caller
        assert len(house["wire"].posts) == 2, caller
    house["wire"].posts.clear()
    assert _send(ADULT, LOCK, "unlock") == "unavailable" and house["wire"].posts == []
    assert _send("child", LOCK, "unlock") == "opening" and house["wire"].posts == []
    for caller in CALLERS:
        assert _door_alone(caller, LOCK, "unlock") == "unavailable", caller


# ── 4. someone not on the roster, and the door off (main) ─────────────────────────────────────────────────────────────────────
def test_someone_not_on_the_roster_is_refused_a_lock_exactly_as_a_light(house):
    """The roster rule is the door's for every act: a stranger (or a member taken off the roster) is ``unknown_person`` for a
    lock as for a lamp; closing is not an exception to it."""
    assert _send(STRANGER, LAMP, "turn_on") == "unknown_person"
    assert _send(STRANGER, LOCK, "lock") == "unknown_person"
    assert _send(STRANGER, GARAGE, "close_cover") == "unknown_person"
    assert house["wire"].posts == []


@pytest.mark.parametrize("caller", list(CALLERS))
def test_the_door_on_closes_and_refuses_exactly_what_main_does_with_it_off(house, monkeypatch, caller):
    """The parity the fix is for: for every roster caller and the panel, closing is sent and opening refused with the door off
    (main: no kernel call) and with it on, the same answers."""
    on = [_send(caller, e, s) for e, s in (*CLOSES, *OPENS)]
    monkeypatch.delenv("ZOE_OS_HOME")
    house["events"].clear()
    off = [_send(caller, e, s) for e, s in (*CLOSES, *OPENS)]
    assert on == off == ["sent"] * len(CLOSES) + ["opening"] * len(OPENS), (on, off)
    assert not [e for e in house["events"] if isinstance(e, tuple)]          # door off: the kernel was not asked
