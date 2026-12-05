"""The music and home-control areas of the door (``zoe_os/music_door.py``, ``zoe_os/home_door.py``): the kernel decides and
records a member's ACTION by ids and closed codes. Nothing is stored for either; no track, device, room or scene name reaches it.

One test per row of each table; home control's one table and each device's setting (who may use it); the
record; the rules every area shares; and the same verbs over the daemon's wire. Each test names the control that was run against it (the code
broken, the test seen to fail, the code restored). Invented people and ids only.
"""
from __future__ import annotations

import json
import os
import sqlite3
import tempfile
from pathlib import Path

import pytest

from zoe_os import door, home_door, music_door
from zoe_os.capability import ADULT, CHILD, GUEST, Person
from zoe_os.kernel import Kernel
from zoe_os.spine import Decision, Refused

OWNER, ADULT2, KID, KID2, VISITOR, STRANGER = "member-ova", "member-adu", "member-kip", "member-kop", "member-gus", "member-zzz"
PEOPLE = {p.id: p for p in (Person(OWNER, ADULT), Person(ADULT2, ADULT), Person(KID, CHILD, guardians=(OWNER,)),
                            Person(KID2, CHILD, guardians=(OWNER,)), Person(VISITOR, GUEST))}
ALLOW = Decision(True)
OLD, AT, NEW = [7, 2], [7, 3], [7, 4]


def refused(reason):
    return (False, reason, None)


def music(verb, actor, **kw):
    return music_door.decide(PEOPLE, verb, actor, **kw)


#: an invented entity id per class: the id a command of that class is really aimed at (``other`` has no domain the kernel knows)
AIMED = {"light": "light.demo_lamp_0001", "fan": "fan.demo_0001", "plug": "switch.demo_plug_0001", "heating": "climate.demo_0001",
         "cover": "cover.demo_0001", "lock": "lock.demo_0001", "scene": "scene.any", "media": "media_player.demo_0001",
         "other": "switch.demo_pump_0001", "unseen": "vacuum.demo_0001", "mixed": "light.demo_lamp_0001", "device": "switch.demo_plug_0001"}


def aimed(verb):
    """The entity id a verb is really aimed at in production (its kind's own domain; a switch for plug / other)."""
    return AIMED.get(verb.partition(".")[0])


def home(verb, actor, **kw):
    """The table, asked as production asks it: the verb with the entity id it is aimed at (``target=`` overrides)."""
    kw.setdefault("target", aimed(verb))
    return home_door.decide(PEOPLE, verb, actor, **kw)


def test_neither_area_keeps_any_state_of_its_own():
    """The roster is each KERNEL's (``Door.roster``): neither area's module binds a name a ``build`` could assign and a second
    kernel would then read. Every lower-case name of either module is a function, a class of ``zoe_os`` or a module; ``roster``,
    ``on_roster`` and the per-child ``levels`` are gone (home control has two levels, the same in every kernel).
    Control run: ``levels = dict`` put back as a module attribute of ``home_door`` fails this."""
    import types

    for module in (music_door, home_door):
        for name, value in vars(module).items():
            if name.startswith("__") or not name[:1].islower() or name == "annotations":
                continue
            ours = isinstance(value, type) and value.__module__.startswith("zoe_os")
            assert isinstance(value, (types.FunctionType, types.ModuleType)) or ours, (module.__name__, name)
    assert not {"roster", "on_roster"} & set(vars(music_door))
    assert not {"levels", "LEVELS", "SET_LEVEL", "file_levels", "Home", "allowed_classes"} & set(vars(home_door))


# ---- music -----------------------------------------------------------------------------------------------------------------------
@pytest.mark.parametrize("verb", music_door.VERBS)
@pytest.mark.parametrize("who, via", [(OWNER, None), (KID, None), (VISITOR, None), ("kiosk", "panel")])
def test_anyone_in_the_house_and_the_panel_may_control_the_music(verb, who, via):
    """Control run: with the table requiring an adult, a child's ``music.play`` is refused."""
    assert music(verb, who, via=via) == ALLOW


@pytest.mark.parametrize("verb", music_door.VERBS)
def test_someone_not_on_the_roster_may_not_control_the_music(verb):
    """Control run: with the roster check dropped a stranger is allowed."""
    assert music(verb, STRANGER) == refused(door.UNKNOWN_PERSON)
    assert set(music_door.QUIET_VERBS) == {"music.stop", "music.quieter"} <= set(music_door.VERBS)


# ---- home control: one table, and each device's setting (who may use it) ---------------------------------------------------------
#: the table written out here a second time ON PURPOSE: a change to ``RESTRICTED_MAY`` must be made in the door and then agreed
#: to here. Every everyday act of a kind that cannot open the house, a speaker turned down, a scene proved lights-only, and
#: closing a lock or a cover (securing the house: open to everyone who may control it, as main with the door off).
_EVERYDAY = ("light", "fan", "plug", "heating", "media", "other")
_CLOSE = {"lock.close", "cover.close"}                        # locking / closing / arming / stopping: whoever it is for
_RESTRICTED_MAY = {*(f"{k}.{a}" for k in _EVERYDAY for a in ("on", "off", "set")), "media.quieter", "scene.lights", *_CLOSE}
_QUIET = {"media.off", "media.quieter"}                       # a speaker stopped or turned down: whoever it is for


def _expected(level):
    """The verbs the one rule allows someone at ``level`` (``household``: a child; ``guest``: a guest or the bare panel),
    written out from the owner's rule rather than read from the door: the device's setting opens it (``everyone`` to both,
    ``household`` to a child), a speaker's quiet stops whoever it is for, and a lights-only scene by the strictest of its lights."""
    out = {"scene.lights.everyone", *(("scene.lights.household",) if level == "household" else ()),
           "lock.close.adults", "cover.close.adults"}      # a lock or a cover is always ``adults``: closing it is anyone's
    for k in _EVERYDAY:
        for a in ("on", "off", "set", *(("quieter",) if k == "media" else ())):
            if f"{k}.{a}" not in _RESTRICTED_MAY:
                continue
            for w in ("everyone", "household", "adults"):
                if f"{k}.{a}" in _QUIET or w == "everyone" or (w == "household" and level == "household"):
                    out.add(f"{k}.{a}.{w}")
    return out


_CHILD_MAY, _GUEST_MAY = _expected("household"), _expected("guest")
RESTRICTED = [(KID, None, _CHILD_MAY), (KID2, None, _CHILD_MAY), (VISITOR, None, _GUEST_MAY), ("kiosk", "panel", _GUEST_MAY)]


def test_the_restricted_table_is_exactly_the_built_default_and_the_verbs_are_closed():
    """Controls run: ``restricted_table_widened`` (``lock.open`` added to ``RESTRICTED_MAY``) fails this;
    ``secure_household_is_a_verb`` (the secure kinds given ``household`` verbs) fails the last two lines."""
    assert home_door.RESTRICTED_MAY == _RESTRICTED_MAY and home_door.QUIET_FREE == _QUIET and home_door.CLOSE_FREE == _CLOSE
    assert {v for v in home_door.VERBS if home_door.restricted_may(v, target=aimed(v), level="household")} == _CHILD_MAY
    assert {v for v in home_door.VERBS if home_door.restricted_may(v, target=aimed(v))} == _GUEST_MAY      # default: strictest
    assert len(home_door.VERBS) == len(set(home_door.VERBS)) == 103 + 10 + 20      # the others: scene.lights is one verb per setting (3, was 1)
    for verb in home_door.VERBS:
        parts = verb.split(".")
        if verb.startswith("device.set."):
            assert parts[2] in home_door.KINDS and parts[3] in home_door.WHOS and len(parts) == 4, verb
        elif verb.startswith("scene.lights."):
            assert parts[2] in home_door.WHOS and len(parts) == 3, verb      # a lights-only scene by its strictest light
        elif len(parts) == 3:
            assert parts[0] in home_door.KINDS and parts[2] in home_door.WHOS, verb
        else:
            assert parts[0] in ("scene", "unseen", "mixed") and len(parts) == 2, verb
    assert not [v for v in home_door.VERBS if v.split(".")[-2] in home_door.SECURE_KINDS and not v.endswith(".adults")]
    assert not [v for v in home_door.VERBS if v.split(".")[0] in home_door.SECURE_KINDS and not v.endswith(".adults")]


@pytest.mark.parametrize("verb", home_door.VERBS)
@pytest.mark.parametrize("who", [OWNER, ADULT2])
def test_an_adult_has_full_control_and_says_what_a_device_is(verb, who):
    """FULL. Control run (``adult_rule_dropped``): with the adult rule dropped an adult's ``lock.open.adults`` falls to the
    restricted rule and is refused."""
    assert home(verb, who) == ALLOW


@pytest.mark.parametrize("verb", home_door.VERBS)
@pytest.mark.parametrize("who, via, may", RESTRICTED)
def test_a_child_a_guest_and_the_bare_panel_are_held_to_each_devices_setting(verb, who, via, may):
    """A child may do what a device's setting opens to the household or to everyone; a guest and the bare panel only what it
    opens to everyone; every other verb is ``adults_only``, saying what a device is or who may use it included.
    Controls run: ``setting_ignored`` (the who test dropped from ``open_to``: a child sets the heating kept for adults);
    ``guest_is_household`` (a guest member given the child's level: the visitor's ``heating.set.household`` is allowed);
    ``panel_is_household`` (the panel given the child's level); ``anyone_sets_a_device`` (``device.set.*`` allowed)."""
    want = ALLOW if verb in may else refused(door.ADULTS_ONLY)
    assert home(verb, who, via=via) == want, (verb, who)


def test_the_temperature_follows_the_devices_setting():
    """The owner's case (2026-12-01): "if someone wants to allow children and guests to adjust the temperature they can".
    The heating (``climate.*``, kind ``heating``) is for adults by default; set to the household a child may change it and a
    guest may not; set to everyone both may. Opening the house is never reachable this way."""
    t = "climate.demo_0001"
    for verb, child, guest in (("heating.set.adults", False, False), ("heating.set.household", True, False),
                               ("heating.set.everyone", True, True), ("heating.off.household", True, False)):
        assert (home(verb, KID, target=t) == ALLOW) is child, verb
        assert (home(verb, VISITOR, target=t) == ALLOW) is guest, verb
        assert (home(verb, "kiosk", via="panel", target=t) == ALLOW) is guest, verb
        assert home(verb, OWNER, target=t) == ALLOW
    assert home("heating.set.everyone", KID, target="lock.demo_0001") == refused(door.ADULTS_ONLY)      # the kind must fit
    assert home("heating.open.everyone", KID, target=t) == refused(door.ADULTS_ONLY)                    # never ``open``


def test_nothing_secure_and_nothing_that_opens_is_open_to_anyone_but_an_adult():
    """What no setting can open, walked over the REAL table (``home_door.RESTRICTED_MAY``) and every verb any level is
    allowed, and the test's own expectations must cover every entry of the real table. Control run:
    ``restricted_table_widened`` (``lock.open`` added to the table) fails the first loop."""
    for kind_act in home_door.RESTRICTED_MAY:
        kind, _, act = kind_act.partition(".")
        assert (kind not in home_door.SECURE_KINDS or act == "close") and act != "open", kind_act
        assert not home_door.opens(f"{kind_act}.adults"), kind_act
    allowed = {v for v in home_door.VERBS for lv in ("household", "guest") if home_door.restricted_may(v, target=aimed(v), level=lv)}
    for verb in allowed:
        assert (verb.split(".")[0] not in home_door.SECURE_KINDS or verb.split(".")[1] == "close") and not home_door.opens(verb), verb
    assert allowed == _CHILD_MAY | _GUEST_MAY
    assert {".".join(v.split(".")[:2]) for v in allowed} == set(home_door.RESTRICTED_MAY)      # every entry is exercised
    assert home_door.opens("cover.set.adults") and home_door.opens("lock.on.adults") and home_door.opens("unseen.open") and home_door.opens("scene.open")
    assert not home_door.opens("lock.close.adults") and not home_door.opens("light.on.everyone") and not home_door.opens("scene.lights.everyone")
    assert not any(home_door.restricted_may(v, target=aimed(v), level=lv) for v in home_door.SET_VERBS for lv in ("household", "guest"))
    assert not [v for v in home_door.VERBS if v.split(".")[0] in home_door.SECURE_KINDS and v.split(".")[-1] != "adults"]


def test_who_a_device_is_open_to_is_answered_in_one_place_that_is_told_the_actor_and_the_level(monkeypatch):
    """``open_to(actor, level, kind, act, who)`` is the ONE function that says whether a device is open to someone, and
    ``decide`` hands it the acting person (None for the shared panel) and their level. Planted: a denial for one child takes
    the everyone-lamp from that child only and leaves the other child, the panel and an adult as they were.
    Control run: ``setting_ignored`` (``restricted_may`` not calling ``open_to``) fails this."""
    seen: list = []

    def planted(actor, level, kind, act, who):
        seen.append((actor, level, kind, act, who))
        return actor != KID and who == "everyone"

    monkeypatch.setattr(home_door, "open_to", planted)
    assert home("light.on.everyone", KID) == refused(door.ADULTS_ONLY) and home("light.on.everyone", KID2) == ALLOW
    assert home("light.on.everyone", "kiosk", via="panel") == ALLOW and home("lock.open.adults", OWNER) == ALLOW
    assert home("light.on.everyone", VISITOR) == ALLOW
    assert seen == [(KID, "household", "light", "on", "everyone"), (KID2, "household", "light", "on", "everyone"),
                    (None, "guest", "light", "on", "everyone"), (VISITOR, "guest", "light", "on", "everyone")]


@pytest.mark.parametrize("verb", ["light.on.everyone", "light.off.everyone", "lock.open.adults", "scene.lights.everyone", "device.set.light.everyone",
                                  "lock.close.adults", "cover.close.adults"])
def test_someone_not_on_the_roster_controls_nothing(verb):
    """Control run: with the roster check dropped a stranger falls to the restricted rule and may turn a light on."""
    assert home(verb, STRANGER) == refused(door.UNKNOWN_PERSON)


@pytest.mark.parametrize("who, via", [(KID, None), (VISITOR, None), ("kiosk", "panel")])
def test_closing_a_lock_or_a_cover_is_anyones_and_opening_one_is_an_adults_whatever_is_set(who, via):
    """SECURITY (switch-on rehearsal, 6 December): with the door off, main lets anyone who may control the house lock, close,
    arm and stop (``home_opening``: "Lock, close and arm stay open to everyone"); the door must not take that SAFE direction
    away. A child, a guest member and the bare panel may close a lock, an alarm panel, a cover and a valve (``CLOSE_FREE``);
    none of them may open, unlock, disarm or otherwise act on one, and a secure kind for anyone but adults is still not a verb.
    Controls run: ``close_free_dropped`` (``CLOSE_FREE`` emptied) -> the first loop is refused ``adults_only``;
    ``close_free_widened`` (``lock.open`` / ``cover.open`` / ``lock.set`` added to it and to the table) -> the second loop."""
    for target in ("lock.demo_0001", "alarm_control_panel.demo_0001", "switch.demo_relay_0001"):
        assert home("lock.close.adults", who, via=via, target=target) == ALLOW, target
    for target in ("cover.demo_0001", "valve.demo_0001", "switch.demo_relay_0001"):
        assert home("cover.close.adults", who, via=via, target=target) == ALLOW, target
    for verb in ("lock.open.adults", "lock.on.adults", "lock.off.adults", "lock.set.adults",
                 "cover.open.adults", "cover.on.adults", "cover.off.adults", "cover.set.adults"):
        assert home(verb, who, via=via) == refused(door.ADULTS_ONLY), verb
    assert home("lock.close.adults", who, via=via, target="light.demo_lamp_0001") == refused(door.ADULTS_ONLY)   # the kind must fit
    assert home("lock.close.adults", who, via=via, target=None) == refused(door.ADULTS_ONLY)
    assert not [v for v in home_door.VERBS if v.split(".")[0] in home_door.SECURE_KINDS and not v.endswith(".adults")]


def test_a_lights_only_scene_is_asked_by_the_strictest_of_its_lights():
    """SECURITY (#2789 review, 1 December): a lights-only scene is never a way round a lamp kept for adults. Production sends
    ``scene.lights.<who>``, ``<who>`` the STRICTEST setting among the lights the scene touches, and the kernel answers it with
    the same ``open_to`` as one lamp: a scene with an adults-only lamp in it is an adult's only (not a child, a guest or the
    bare panel); one whose strictest lamp is the household's is a child's too, not a guest's; one of lamps for everyone is
    anyone's. Control run: ``scene_who_ignored`` (``restricted_may`` skipping ``open_to`` for a scene) fails the first loop."""
    for who, via in ((KID, None), (VISITOR, None), ("kiosk", "panel")):
        assert home("scene.lights.adults", who, via=via, target="scene.any") == refused(door.ADULTS_ONLY), who
        assert home("scene.lights.everyone", who, via=via, target="scene.any") == ALLOW, who
    assert home("scene.lights.household", KID, target="scene.any") == ALLOW
    assert home("scene.lights.household", VISITOR, target="scene.any") == refused(door.ADULTS_ONLY)
    assert home("scene.lights.household", "kiosk", via="panel", target="scene.any") == refused(door.ADULTS_ONLY)
    assert home("scene.lights.adults", OWNER, target="scene.any") == ALLOW
    assert "scene.lights" not in home_door.VERBS      # the bare verb is gone: every lights-only scene says whose its lights are


def _off_the_roster(tmp_path, roster=frozenset(PEOPLE) - {ADULT2, VISITOR}):
    """A kernel that still knows ADULT2 and VISITOR (a record names them, so they can be forgotten) but whose CURRENT roster
    (``Door.roster``, the kernel's own) no longer holds them. ``roster=None``: the control, a kernel with no roster installed."""
    k = kernel(tmp_path)
    k.door.roster = None if roster is None else (lambda: roster)
    return k


@pytest.mark.parametrize("who, via", [(KID, None), (VISITOR, None), ("kiosk", "panel")])
def test_the_kind_is_never_taken_on_the_callers_word_alone(who, via):
    """SECURITY (#2702 round 5, carried into the two levels): ``light.on.everyone`` aimed at a lock id must not open it to a
    child, a guest or the bare panel. The target must be able to BE the verb's kind: its own domain says so, or it is a
    ``switch.*`` / ``input_boolean.*`` (which the household may call a light). An id whose domain neither table holds, and no
    id at all, are an adult's only. Named control in the test: the same verb at a real light, and at a switch the household
    calls a light, is allowed. Control run: ``fits`` answering True always fails the first loop."""
    for target in ("lock.demo_0001", "cover.demo_0001", "alarm_control_panel.demo_0001", "valve.demo_0001",
                   "media_player.demo_0001", "climate.demo_0001", "vacuum.demo_0001", "demo_0001", None):
        for verb in ("light.on.everyone", "light.off.everyone", "light.set.everyone"):
            assert home(verb, who, via=via, target=target) == refused(door.ADULTS_ONLY), (verb, target)
    assert home("media.off.adults", who, via=via, target="light.demo_lamp_0001") == refused(door.ADULTS_ONLY)
    assert home("scene.lights.everyone", who, via=via, target="lock.demo_0001") == refused(door.ADULTS_ONLY)
    for target in ("light.demo_lamp_0001", "switch.demo_wall_0001", "input_boolean.demo_0001"):      # the controls
        assert home("light.on.everyone", who, via=via, target=target) == ALLOW, target
    assert home("scene.lights.everyone", who, via=via, target="script.any") == ALLOW
    for target in ("lock.demo_0001", "vacuum.demo_0001", None):
        assert home("light.on.everyone", OWNER, target=target) == ALLOW                          # an adult: everything


def test_the_door_hands_the_home_table_the_target_it_was_asked_about(tmp_path):
    """The same rule through ``Door.ask`` (``Area.sees_target``). Control run: with ``sees_target=True`` dropped from
    ``home_door.AREA`` the table sees no target and the child's MATCHING ``light.on.everyone`` is refused too (the last
    assertion fails)."""
    k = kernel(tmp_path)
    try:
        assert _answer(k, "home", "light.on.everyone", KID2, target="lock.demo_0001") == door.ADULTS_ONLY
        assert _answer(k, "home", "light.on.everyone", "kiosk-1", via="panel", target="lock.demo_0001") == door.ADULTS_ONLY
        assert _answer(k, "home", "light.on.everyone", OWNER, target="lock.demo_0001") == "ok"
        assert _answer(k, "home", "light.on.everyone", KID2, target="light.demo_lamp_0001") == "ok"
    finally:
        k.close()


def _answer(k, area, verb, person, **kw) -> str:
    try:
        k.door.ask("door", area, verb, person, visibility="household", **kw)
        return "ok"
    except Refused as exc:
        return exc.wire


@pytest.mark.parametrize("verb", ["music.play", "music.stop", "music.library"])
def test_a_member_taken_off_the_roster_may_not_control_the_music(tmp_path, verb):
    """The kernel keeps a member taken off the roster among its people (so their record can still be forgotten); ITS roster
    says who is on it now, and the door hands the music table only them (``Door._acting``). Named control, in the test: the same
    kernel with no roster installed allows the removed adult (so the refusal is the roster's, not the table's). Control run: with
    ``Door._acting`` returning ``people`` whatever the area says, the removed adult's ``music.play`` is allowed."""
    k = _off_the_roster(tmp_path)
    try:
        assert ADULT2 in k.grants.people and VISITOR in k.grants.people              # still people the kernel knows ...
        assert _answer(k, "music", verb, ADULT2, target="ply0001") == door.UNKNOWN_PERSON     # ... but off the roster: nothing
        assert _answer(k, "music", verb, VISITOR, target="ply0001") == door.UNKNOWN_PERSON
        assert _answer(k, "music", verb, OWNER, target="ply0001") == "ok"
        assert _answer(k, "music", verb, "kiosk", via="panel", target="ply0001") == "ok"
    finally:
        k.close()
    (tmp_path / "control").mkdir()
    k = _off_the_roster(tmp_path / "control", roster=None)
    try:
        assert _answer(k, "music", verb, ADULT2, target="ply0001") == "ok"           # the control: no roster, the people map
    finally:
        k.close()


@pytest.mark.parametrize("verb", ["light.on.everyone", "media.off.adults", "scene.lights.everyone", "media.quieter.adults"])
def test_a_member_taken_off_the_roster_controls_nothing_in_the_house_and_is_not_a_guest(tmp_path, verb):
    """A removed member is kept as a least-access person, which is the GUEST role: read as a guest they could still turn a light
    on. They are not on the roster, so they control nothing. Named control, in the test: with no roster installed the removed
    guest's command falls to the restricted rule (allowed: these verbs are in its table). Control run: with ``Door._acting``
    returning ``people`` whatever the area says, the removed adult's ``light.on`` is allowed."""
    owner = {}
    k = _off_the_roster(tmp_path)
    try:
        aimed = AIMED[verb.partition(".")[0]] or "light.hall_lamp"
        assert _answer(k, "home", verb, ADULT2, target=aimed, **owner) == door.UNKNOWN_PERSON
        assert _answer(k, "home", verb, VISITOR, target=aimed, **owner) == door.UNKNOWN_PERSON
        assert _answer(k, "home", verb, OWNER, target=aimed, **owner) == "ok"
    finally:
        k.close()
    (tmp_path / "control").mkdir()
    k = _off_the_roster(tmp_path / "control", roster=None)
    try:
        assert _answer(k, "home", verb, VISITOR, target=aimed, **owner) == "ok"    # the control: a guest again
    finally:
        k.close()


# ---- the record ----------------------------------------------------------------------------------------------------------------
def kernel(tmp_path):
    k = Kernel(str(tmp_path / "k.db"), list(PEOPLE.values()))
    k.grants.install({"skill": "door", "acts": [*music_door.VERBS, *home_door.VERBS]})
    return k


def naming(tmp_path, member) -> dict:
    con = sqlite3.connect(str(tmp_path / "k.db"))
    try:
        found = {}
        for (table,) in con.execute("SELECT name FROM sqlite_master WHERE type = 'table' AND name NOT LIKE 'sqlite_%'"):
            n = sum(1 for row in con.execute(f"SELECT * FROM {table}") if any(
                member in (c.decode("utf-8", "replace") if isinstance(c, bytes) else str(c)) for c in row))
            if n:
                found[table] = n
        return found
    finally:
        con.close()


def test_an_ask_records_ids_and_closed_codes_only_and_a_verb_belongs_to_its_own_area(tmp_path):
    """Control run: with the home area given ``target="player"`` the entity assertion fails."""
    k = kernel(tmp_path)
    m = k.door.ask("door", "music", "music.play", KID, target="ply0001", visibility="household")
    h = k.door.ask("door", "home", "light.on.everyone", KID, target="light.kitchen_lamp", visibility="household")
    assert k.spine._get(m["seq"]).payload["player"] == "ply0001" and k.spine._get(m["seq"]).payload["action"] == "music.play"
    kept = k.spine._get(h["seq"]).payload
    assert kept == {"action": "light.on.everyone", "skill": "door", "grant_id": None, "proof": None, "verified": False, "outcome": "allowed",
                    "reversible": False, "vis": "household", "entity": "light.kitchen_lamp"}
    assert k.door.report("door", h["ask"], "done")["outcome"] == "done"
    for area, verb in (("music", "light.on.everyone"), ("home", "music.play"), ("people", "light.on.everyone")):
        with pytest.raises(ValueError):
            k.door.ask("door", area, verb, OWNER, target="x1")
    with pytest.raises(Refused) as exc:
        k.door.ask("door", "home", "lock.open.adults", KID, target="lock.front_door", visibility="household")
    assert exc.value.wire == door.ADULTS_ONLY
    with pytest.raises(Refused) as exc:
        k.door.ask("door", "home", "light.on.everyone", STRANGER, target="light.kitchen_lamp", visibility="household")
    assert exc.value.wire == door.UNKNOWN_PERSON
    k.close()
    assert naming(tmp_path, STRANGER) == {}


@pytest.mark.parametrize("area, verb", [("music", "music.stop"), ("home", "light.off.everyone")])
def test_an_ask_made_before_a_forget_that_arrives_after_it_writes_nothing_that_names_anyone(tmp_path, area, verb):
    """Control run: with ``stale`` forced False in ``Door.ask`` both cases are recorded and this fails."""
    k = kernel(tmp_path)
    k.spine.forget(KID, actor=KID, stamp=AT)
    target = "light.x00000000001" if area == "home" else "x00000000001"
    for stamp in (OLD, AT):
        with pytest.raises(Refused) as exc:
            k.door.ask("door", area, verb, KID, target=target, visibility="household", stamps={KID: stamp})
        assert exc.value.wire == door.ERASED
    k.close()
    assert naming(tmp_path, KID) == {}
    k = kernel(tmp_path)
    assert k.door.ask("door", area, verb, KID, target=target, visibility="household", stamps={KID: NEW})["ask"]
    k.close()


# ---- the same verbs on the daemon's wire -----------------------------------------------------------------------------------------
def test_the_daemon_serves_music_and_home_control_by_the_two_levels(tmp_path, monkeypatch):
    """Control run: with the music and home verbs left out of the daemon's brain manifest every ask is ``not_in_manifest``;
    ``restricted_table_widened`` (``heating.set`` added to the table) allows the child's heating here too;
    ``secure_everyone_is_a_verb`` makes the lock fault an ordinary ask. A levels file left beside the roster by an older install
    states nothing any more: the child it names gets no plug."""
    from test_shadow_daemon import Shadow, settled
    from zoe_os import wire

    state = Path(tempfile.mkdtemp(prefix="zd"))
    state.chmod(0o700)
    settled(state)
    (state / "people.json").write_text(json.dumps({"people": [{"id": OWNER, "role": "adult"}, {"id": KID, "role": "child",
                                                                                                "guardians": [OWNER]}, VISITOR]}))
    levels = state / "home-levels.json"                       # the retired per-child file: read by nothing
    levels.write_text(json.dumps({"levels": {KID: "most"}}))
    os.chmod(levels, 0o600)
    d = Shadow(state)
    try:
        def call(area, verb, person, **kw):
            return d.brain.call("door_ask", area=area, verb=verb, person=person, visibility="household", **kw)

        out = call("music", "music.play", "kiosk-1", via="panel", target="ply0001")
        assert d.brain.call("door_report", ask=out["ask"], outcome="done")["outcome"] == "done"
        assert call("home", "light.set.everyone", KID, target="light.hall_lamp")["ask"]
        assert call("home", "media.quieter.adults", VISITOR, target="media_player.lounge")["ask"]
        assert call("home", "scene.lights.everyone", "kiosk-1", via="panel", target="scene.movie_time")["ask"]
        assert call("home", "lock.open.adults", OWNER, target="lock.front_door")["ask"]
        assert call("home", "heating.set.household", KID, target="climate.hall")["ask"]           # opened to the household
        assert call("home", "heating.set.everyone", VISITOR, target="climate.hall")["ask"]        # opened to everyone
        assert call("home", "unseen.open", OWNER)["ask"]
        assert call("home", "device.set.light.everyone", OWNER, target="switch.bedroom_wall")["ask"]      # an adult says what it is
        for area, verb, person, kw, reason in (
                ("home", "heating.set.adults", KID, {"target": "climate.hall"}, door.ADULTS_ONLY),
                ("home", "heating.set.household", VISITOR, {"target": "climate.hall"}, door.ADULTS_ONLY),
                ("home", "light.on.adults", KID, {"target": "light.study_lamp"}, door.ADULTS_ONLY),
                ("home", "plug.on.adults", KID, {"target": "switch.kettle_plug"}, door.ADULTS_ONLY),
                ("home", "scene.on", VISITOR, {"target": "scene.movie_time"}, door.ADULTS_ONLY),
                ("home", "media.on.adults", KID, {"target": "media_player.lounge"}, door.ADULTS_ONLY),
                ("home", "unseen.open", "kiosk-1", {"via": "panel"}, door.ADULTS_ONLY),
                ("home", "lock.open.adults", "kiosk-1", {"via": "panel", "target": "lock.front_door"}, door.ADULTS_ONLY),
                ("home", "device.set.light.everyone", KID, {"target": "switch.bedroom_wall"}, door.ADULTS_ONLY),
                ("home", "device.set.light.adults", "kiosk-1", {"via": "panel", "target": "light.hall_lamp"}, door.ADULTS_ONLY),
                ("music", "music.play", STRANGER, {"target": "ply0001"}, door.UNKNOWN_PERSON)):
            with pytest.raises(Refused) as exc:
                call(area, verb, person, **kw)
            assert str(exc.value) == reason
        # "everyone" on a lock or a cover is not a verb: a protocol fault, even from an adult, and nothing is recorded for it
        for fault in ("lock.open.everyone", "cover.on.everyone", "device.set.lock.everyone", "device.set.cover.everyone",
                      "lock.open.household", "cover.open.household", "device.set.lock.household"):
            with pytest.raises(wire.WireError):
                call("home", fault, OWNER, target="lock.front_door")
        with pytest.raises(wire.WireError):
            call("home", "level.set", OWNER, owner=KID)                                             # the retired verb: not one
        with pytest.raises(wire.WireError):
            call("home", "light.on.everyone", OWNER, target="light.kitchen_lamp", name="Kitchen lamp")      # no field for a device's name
    finally:
        d.stop()
    assert b"kiosk-1" not in (state / "kernel" / "zoe-os.db").read_bytes()


def test_the_daemon_refuses_a_member_it_still_knows_once_they_are_off_the_roster(tmp_path):
    """Over the wire, the daemon's own roster: an adult and a guest act (so the kernel holds a record for both), are taken off
    people.json, and stay people the kernel knows (``known-people.json``: still forgettable). From the next ask on they control
    no music and nothing in the house; the members still on the roster are unaffected.
    Control run: with ``build`` not installing ``k.door.roster`` (the kernel's own; music and home have no roster of their own
    now), the removed adult's ``music.play`` and the removed guest's ``light.on`` are both allowed."""
    from test_shadow_daemon import Shadow, settled

    state = Path(tempfile.mkdtemp(prefix="zd"))
    state.chmod(0o700)
    settled(state)
    roster = [{"id": OWNER, "role": "adult"}, {"id": ADULT2, "role": "adult"}, {"id": VISITOR, "role": "guest"}]
    (state / "people.json").write_text(json.dumps({"people": roster}))
    d = Shadow(state)
    try:
        def call(area, verb, person, **kw):
            return d.brain.call("door_ask", area=area, verb=verb, person=person, visibility="household", **kw)

        for who in (ADULT2, VISITOR):
            assert d.brain.call("door_report", ask=call("music", "music.play", who, target="ply0001")["ask"], outcome="done")
            assert call("home", "light.on.everyone", who, target="light.hall_lamp")["ask"]
        (state / "people.json").write_text(json.dumps({"people": roster[:1]}))
        assert call("music", "music.play", OWNER, target="ply0001")["ask"]                   # the re-read; the owner unaffected
        assert {ADULT2, VISITOR} <= set(json.loads((state / "known-people.json").read_text())["people"])   # still known
        for area, verb, who in (("music", "music.play", ADULT2), ("music", "music.library", VISITOR),
                                ("home", "light.on.everyone", ADULT2), ("home", "light.on.everyone", VISITOR), ("home", "scene.on", VISITOR)):
            with pytest.raises(Refused) as exc:
                call(area, verb, who, target="ply0001" if area == "music" else "light.hall_lamp")
            assert str(exc.value) == door.UNKNOWN_PERSON, (area, verb, who)
    finally:
        d.stop()


# ---- two households in one process: each kernel decides from its OWN roster ------------------------------------------------------
def _household(people: list) -> Path:
    from test_shadow_daemon import settled

    state = Path(tempfile.mkdtemp(prefix="zh"))
    state.chmod(0o700)
    settled(state)
    (state / "people.json").write_text(json.dumps({"people": people}))
    return state


def _over_the_wire(srv, area: str, verb: str, person: str, target: str) -> str:
    """The daemon's own op (the roster is re-read first, as on the wire): ``ok`` or the refusal code."""
    import types

    try:
        with srv.kernel.spine._lock:
            srv._op_door_ask(types.SimpleNamespace(name="brain"), {"area": area, "verb": verb, "person": person, "target": target,
                                                                   "visibility": "household"})
        return "ok"
    except Refused as exc:
        return exc.wire


def test_two_daemons_built_in_one_process_each_decide_from_their_own_roster():
    """Two households' daemons built in ONE process, the same second adult in both. House A takes the adult off its roster
    (kept: a record names them); house B, built AFTER A, keeps them. Each decides from its own: in A the removed adult plays no
    music and switches nothing, in B they do; and the same child is held to the same table in both (the table is the door's,
    not a household's). Named control, in the test: A's removed adult is refused exactly what B allows.
    Control run: with ``build`` not installing ``k.door.roster`` A's removed adult is allowed and this fails."""
    import shadow_daemon

    roster = [{"id": OWNER, "role": "adult"}, {"id": ADULT2, "role": "adult"}, {"id": KID, "role": "child", "guardians": [OWNER]}]
    a_state = _household(roster)
    k1, a, _ = shadow_daemon.build(a_state)
    k2 = None
    try:
        assert _over_the_wire(a, "music", "music.play", ADULT2, "ply0001") == "ok"           # A's record names the adult
        (a_state / "people.json.new").write_text(json.dumps({"people": [roster[0], roster[2]]}))  # then A takes them off
        os.replace(a_state / "people.json.new", a_state / "people.json")
        assert _over_the_wire(a, "home", "light.on.everyone", OWNER, "light.hall_lamp") == "ok"        # (the re-read)
        k2, b, _ = shadow_daemon.build(_household(roster))
        for area, verb, person, target, want_a, want_b in (
                ("home", "lock.open.adults", KID, "lock.front_door", door.ADULTS_ONLY, door.ADULTS_ONLY),
                ("home", "light.on.everyone", KID, "light.hall_lamp", "ok", "ok"),
                ("music", "music.play", ADULT2, "ply0001", door.UNKNOWN_PERSON, "ok"),
                ("home", "heating.set.adults", ADULT2, "climate.hall", door.UNKNOWN_PERSON, "ok")):
            assert _over_the_wire(a, area, verb, person, target) == want_a, ("A", area, verb, person)
            assert _over_the_wire(b, area, verb, person, target) == want_b, ("B", area, verb, person)
        assert k1.door.roster is not k2.door.roster
    finally:
        k1.close()
        if k2 is not None:
            k2.close()
