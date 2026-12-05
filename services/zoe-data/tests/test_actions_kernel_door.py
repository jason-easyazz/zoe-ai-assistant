"""Music and home control go to the Zoe OS kernel, a flag each (``ZOE_OS_MUSIC=kernel``, ``ZOE_OS_HOME=kernel``;
docs/knowledge/zoe-os-music-home-door.md). Nothing is stored for either: the door sits at the one sender of each.

* any other flag value: NO kernel call and exactly main's outbound calls for every scenario; the same with the doors on and
  the kernel allowing; and a command nobody is acting for (automatic) is never asked or told;
* QUIET commands (stop / turn down the music; a light or a media player off) are SENT FIRST and told afterwards: a kernel that
  is slow, gone or says no neither delays nor stops them;
* SECURE commands (a lock or a cover, anything but closing it) are ALWAYS asked first and a kernel that cannot answer means NO;
* the service's own adults-only check for unlocking and opening (``home_opening``, main #2715) stays on whatever the flag
  says and runs first: BOTH must agree before anything is sent. A command it refuses is not sent and the kernel is never
  asked about it (nor told); a command it allows is still not sent when the kernel refuses or cannot answer;
* everything else asks first: refused = nothing is sent and each caller says so; kernel down or slow = sent, ``not_checked``;
* only ids and closed codes cross: never a track, a device name or a room;
* a child's level is set only through the ask (an adult only), and never while the kernel cannot be asked.

A fake kernel on a real Unix socket (``test_kernel_door.AreaKernel``); a fake Music Assistant and a fake Home Assistant bridge
(``actions_scenarios``). Each test names the control that was run against it. Invented ids and words only.
"""
from __future__ import annotations

import ast
import asyncio
import contextlib
import json
import logging
import os
import re
import shutil
import tempfile
import time
from pathlib import Path

import pytest

import action_doors
import actions_scenarios as scenarios
import home_level
import home_opening
import kernel_door
import os_shadow
import user_erase_gate
from actions_scenarios import ANN
from test_kernel_door import AreaKernel
from test_os_shadow import SVC

pytestmark = pytest.mark.ci_safe

ON_MAIN = json.loads((Path(__file__).parent / "fixtures" / "actions_as_on_main.json").read_text("utf-8"))
FLAGS = ("ZOE_OS_MUSIC", "ZOE_OS_HOME")
OTHER_FLAGS = ("ZOE_OS_LISTS", "ZOE_OS_REMINDERS", "ZOE_OS_ALARMS", "ZOE_OS_CALENDAR", "ZOE_OS_NOTES", "ZOE_OS_JOURNAL", "ZOE_OS_PEOPLE")


@pytest.fixture
def door(monkeypatch):
    k = AreaKernel()
    state = Path(tempfile.mkdtemp(prefix="osd"))
    (state / "creds.json").write_text(json.dumps({"socket": k.path, "creds": {s: c.hex() for s, c in k.creds.items()}}))
    (state / "people.json").write_text(json.dumps({"people": [ANN]}))
    monkeypatch.setenv("ZOE_OS_SHADOW_DIR", str(state))
    for flag in FLAGS:
        monkeypatch.setenv(flag, "kernel")
    for other in OTHER_FLAGS:
        monkeypatch.delenv(other, raising=False)
    monkeypatch.setattr(os_shadow, "OP_TIMEOUT_S", 0.3)
    os_shadow._reset_for_tests()
    os_shadow.start_doors()                 # as main's lifespan does at start-up: a told change never starts the worker
    user_erase_gate.reset()
    token = kernel_door._ACTOR.set(None)
    k.state = state
    scope = kernel_door.request_scope()          # the test plays the request: ONE snapshot, as the middleware takes it (strict scope)
    scope.__enter__()
    yield k
    scope.__exit__(None, None, None)
    kernel_door._ACTOR.reset(token)
    scenarios._restore()
    os_shadow._reset_for_tests()
    user_erase_gate.reset()
    k.close()
    shutil.rmtree(state, ignore_errors=True)


def _wait(door, op, n, timeout=3.0):
    end = time.monotonic() + timeout
    while time.monotonic() < end and len(door.ops(op)) < n:
        time.sleep(0.01)
    return door.ops(op)


def _lines(caplog):
    return [r.getMessage() for r in caplog.records if "ZOE_OS_ACT" in r.getMessage()]


async def _settled(caplog, n, timeout=3.0):
    end = time.monotonic() + timeout
    while time.monotonic() < end and len(_lines(caplog)) < n:
        await asyncio.sleep(0.02)


def _sent(log, what) -> list:
    """The command calls in a scenario's log: Home Assistant command paths, or Music Assistant commands named ``what``."""
    if what == "house":
        return [e for e in log if e[0] == "http" and e[1] == "POST" and e[2] != "/api"]
    return [e for e in log if e[0] == "http" and e[2] == "/api" and (e[3] or {}).get("command") == what]


async def _run(name, log, *, who=ANN, setup=None):
    w = scenarios.World(log)
    if setup:
        setup(w)
    kernel_door.note_actor(who)
    return await scenarios.scenarios()[name](w)


# ---- flag off, and nobody acting ------------------------------------------------------------------------------------------------------
@pytest.mark.parametrize("value", [None, "off", "on", "KERNELS"])
def test_any_other_flag_value_sends_exactly_what_main_sent(door, monkeypatch, value):
    """Control run: with the flag check dropped from ``action_doors.before`` the ``never`` stub raises and the record differs."""
    def never(*a, **k):
        raise AssertionError("the kernel was reached with the flag off")

    for flag in FLAGS:
        monkeypatch.delenv(flag) if value is None else monkeypatch.setenv(flag, value)
    os_shadow._reset_for_tests()      # the fixture started the worker with the doors on (start-up); this run is a flag-off process
    for name in ("ask_door", "record_door", "report_door", "door_unchecked", "stamp_snapshot"):
        monkeypatch.setattr(os_shadow, name, never)
    kernel_door.note_actor(ANN)                                 # a member IS acting: still nothing reaches the kernel
    assert scenarios.run_all() == ON_MAIN
    assert door.calls == [] and door.connections == 0 and os_shadow._door_worker is None


#: scenario -> the ONE ask (verb, target) the kernel gets for it, as the acting member, with the doors on and allowing; every
#: scenario not listed asks nothing (a read, a refusal the service made first, nothing matched, an unknown action)
ASKS = {
    "music_screen_pause": ("music.stop", "ply0001"),
    "music_screen_next": ("music.play", "ply0001"),
    "music_screen_volume_set": ("music.quieter", "ply0001"),
    "music_screen_volume_up": ("music.louder", "ply0001"),
    "music_screen_seek": ("music.play", "ply0001"),
    "music_screen_transfer": ("music.play", None),
    "music_screen_play": ("music.play", "ply0001"),
    "music_screen_play_media": ("music.play", "ply0002"),
    "music_screen_queue_clear": ("music.queue", "ply0001"),
    "music_screen_queue_remove": ("music.queue", "ply0001"),
    "music_screen_queue_play_index": ("music.play", "ply0001"),
    "music_screen_favorite": ("music.library", None),
    "music_screen_unfavorite": ("music.library", None),
    "music_screen_group": ("music.play", "ply0001"),
    "music_screen_queue_move": ("music.queue", "ply0001"),
    "music_screen_queue_save": ("music.library", "ply0001"),
    "music_screen_playlist_add": ("music.library", None),
    "music_screen_dont_stop": ("music.play", "ply0001"),
    "music_screen_ungroup": ("music.play", "ply0002"),
    "music_spoken_play": ("music.play", "ply0001"),
    "music_spoken_play_guest": ("music.play", "ply0001"),
    "music_spoken_pause": ("music.stop", "ply0001"),
    "music_spoken_transfer": ("music.play", None),
    "music_spoken_discovery": ("music.play", "ply0001"),
    "music_intent_favorite": ("music.library", None),
    "music_intent_pause": ("music.stop", "ply0001"),
    "music_intent_volume_down": ("music.quieter", "ply0001"),
    "music_intent_volume_set": ("music.quieter", "ply0001"),
    "music_intent_play": ("music.play", "ply0001"),
    "music_house_pause": ("media.off", "media_player.all"),
    "music_house_volume_set": ("media.set", "media_player.all"),
    "home_screen_turn_on": ("light.on", "light.kitchen_lamp"),
    "home_screen_off": ("light.off", "light.hall_lamp"),
    "home_screen_toggle_a_switch": ("switch.set", "switch.kettle_plug"),
    "home_screen_scene": ("scene.on", "scene.any"),
    "home_screen_open_a_cover": ("cover.open", "cover.garage_door"),
    "home_screen_unlock": ("lock.open", "lock.front_door"),
    "home_screen_unlock_panel_adult_voice_session": ("lock.open", "lock.front_door"),
    "home_screen_lock_bare_panel": ("lock.close", "lock.front_door"),
    "home_screen_close_a_cover_guest": ("cover.close", "cover.garage_door"),
    "home_screen_media_pause": ("media.off", "media_player.lounge"),
    "home_screen_bridge_refuses": ("light.on", "light.kitchen_lamp"),
    "home_screen_bridge_offline": ("light.on", "light.kitchen_lamp"),
    "home_spoken_turn_on": ("light.on", "light.kitchen_lamp"),
    "home_spoken_turn_off": ("light.off", "light.hall_lamp"),
    "home_spoken_brightness": ("light.on", "light.hall_lamp"),
    "home_spoken_scene": ("scene.on", "scene.any"),
    "home_said_turn_on": ("light.on", "light.kitchen_lamp"),
    "home_said_open_a_cover": ("cover.on", "cover.garage_door"),
    "home_tool_turn_on": ("light.on", "light.kitchen_lamp"),
    "home_tool_unlock": ("lock.open", "lock.front_door"),
    "home_tool_lock_guest": ("lock.close", "lock.front_door"),
    "home_spoken_open_a_cover": ("cover.on", "cover.garage_door"),
    "home_helper_open_a_cover": ("cover.on", "cover.garage_door"),
    "home_helper_lamp_guest": ("light.on", "light.kitchen_lamp"),
    "home_tool_bridge_offline": ("light.on", "light.kitchen_lamp"),
}


def test_with_the_doors_on_and_allowing_every_entry_point_sends_exactly_what_main_sent(door):
    """The doors add no outbound call and change no result when the kernel allows; and EACH scenario makes exactly the ask
    listed in ``ASKS`` (its verb and target, as the acting member, once) and closes it with one report, and every other
    scenario asks nothing. (A union of the verbs over the whole run was checked before, which a command mapped to the wrong
    verb passed whenever another scenario asked that verb.) Controls run: with the gate sending the command twice when allowed,
    every command scenario gains a call; ``"volume_down": "off"`` back in ``_ACT_OF`` leaves this table unchanged (no scenario
    turns a house speaker down: that is ``test_a_child_at_level_none_turning_a_speaker_down_reaches_no_sender``), and
    ``media_pause`` read as ``set`` fails it at ``home_screen_media_pause`` and ``music_house_pause``."""
    def quiet_for(span=0.15, limit=3.0):            # the door's own thread has nothing more to deliver
        end, last, since = time.monotonic() + limit, -1, time.monotonic()
        while time.monotonic() < end:
            if len(door.calls) != last:
                last, since = len(door.calls), time.monotonic()
            elif time.monotonic() - since >= span:
                return
            time.sleep(0.01)

    kernel_door.note_actor(ANN)
    assert scenarios.run_all() == ON_MAIN
    assert set(ASKS) <= set(scenarios.scenarios())
    quiet_for()
    for name in scenarios.scenarios():
        want = [ASKS[name]] if name in ASKS else []
        door.calls.clear()
        kernel_door.note_actor(ANN)
        assert scenarios.run_one(name) == ON_MAIN[name], name
        _wait(door, "door_report", len(want), timeout=3.0)          # a told-afterwards verb arrives on the door's own thread
        quiet_for()
        asks, reports = door.ops("door_ask"), door.ops("door_report")
        assert [(a["verb"], a.get("target")) for a in asks] == want, name
        assert all(a["person"] == ANN and a["area"] == ("music" if a["verb"].startswith("music.") else "home") for a in asks), name
        assert len(door.ops("door_report")) == len(want), (name, reports)


def test_a_command_nobody_is_acting_for_is_never_asked_or_told(door):
    """An alarm's music, the discovery jobs, a routine: no turn, no caller, so no actor is noted. Control run: with
    ``before`` asking as the panel when nobody is noted, asks are seen."""
    assert kernel_door.acting() is None
    assert scenarios.run_all() == ON_MAIN
    time.sleep(0.3)
    assert door.calls == []


def _count_door_work(monkeypatch) -> list:
    """Every classifier and gate of ``action_doors`` wrapped to count its calls (each still does what it did)."""
    seen: list = []
    for name in ("home_verb", "home_secure", "music_verb", "before", "after"):
        real = getattr(action_doors, name)
        if asyncio.iscoroutinefunction(real):
            async def wrap(*a, _real=real, _name=name, **k):
                seen.append(_name)
                return await _real(*a, **k)
        else:
            def wrap(*a, _real=real, _name=name, **k):
                seen.append(_name)
                return _real(*a, **k)
        monkeypatch.setattr(action_doors, name, wrap)
    return seen


def _doors_off(monkeypatch, value) -> None:
    def never(*a, **k):
        raise AssertionError("the kernel was reached with the flag off")

    for flag in FLAGS:
        monkeypatch.delenv(flag, raising=False) if value is None else monkeypatch.setenv(flag, value)
    for name in ("ask_door", "record_door", "report_door", "door_unchecked", "stamp_snapshot"):
        monkeypatch.setattr(os_shadow, name, never)


async def _main_send(base_url, path, body, *, timeout=None, client=None):
    """Main's ``home_control.send`` (and actions-2's), verbatim: the outbound call a flag-off command must make."""
    import httpx
    import home_control

    if path not in home_control.PATHS:
        raise ValueError("not a Home Assistant command path")
    if client is not None:
        return await client.post(f"{base_url}{path}", json=body)
    async with httpx.AsyncClient(timeout=timeout) as c:
        return await c.post(f"{base_url}{path}", json=body)


@pytest.mark.parametrize("value", [None, "off"])
def test_with_the_home_door_off_a_command_is_never_classified_or_gated_and_is_sent_as_on_main(door, monkeypatch, value):
    """``ZOE_OS_HOME`` off: ``home_control.send`` reads the flag and nothing else of the door: no verb, no target list, no
    ``before`` / ``after``, for every home scenario (each entry point: the panel's route, Skybridge, the spoken resolver, the
    brain's tool, the device helper, music through the house) and for a command whose own target is a LIST; and each sends
    exactly main's call. Control run (``home_door_work_before_the_flag``): the classification and ``before`` moved back ahead of
    the flag check (the order of 7534c3473) fails this with ``home_verb`` counted; the test also fails on 7534c3473 itself."""
    import home_control

    _doors_off(monkeypatch, value)
    seen = _count_door_work(monkeypatch)
    kernel_door.note_actor(ANN)                                 # a member IS acting: the flag alone decides
    for name in scenarios.scenarios():
        if name.startswith(("home_", "music_house_")):
            assert scenarios.run_one(name) == ON_MAIN[name], name
    targets = {"entity_id": ["light.hall_lamp", "switch.kettle_plug"]}

    async def a_target_list(w):
        import zoe_agent

        return await zoe_agent._ha_control("light.kitchen_lamp", "turn_on", targets)

    got = scenarios.run_one("a_target_list", a_target_list)
    assert seen == []
    monkeypatch.setattr(home_control, "send", _main_send)
    assert got == scenarios.run_one("a_target_list", a_target_list)
    assert [e[3] for e in _sent(got, "house")] == [{"entity_id": "light.kitchen_lamp", "action": "turn_on", "data": targets}]
    assert door.calls == [] and door.connections == 0


@pytest.mark.parametrize("value", [None, "off"])
def test_with_the_music_door_off_a_command_is_never_classified_or_gated_and_is_sent_as_on_main(door, monkeypatch, value):
    """``ZOE_OS_MUSIC`` off: ``music_service._ma_response`` reads the flag and nothing else of the door: the command is not
    mapped, its arguments are not read, no ``before`` / ``after``, for every music scenario (the screen, Skybridge, the intent
    executor) and for a command with arguments sent straight through ``_ma_ok``; and each sends exactly main's call. Control run
    (``music_door_work_before_the_flag``): ``music_verb`` and ``before`` moved back ahead of the flag check (the order of
    7534c3473) fails this; the test also fails on 7534c3473 itself."""
    _doors_off(monkeypatch, value)
    seen = _count_door_work(monkeypatch)
    kernel_door.note_actor(ANN)
    for name in scenarios.scenarios():
        if name.startswith("music_") and not name.startswith("music_house_"):
            assert scenarios.run_one(name) == ON_MAIN[name], name

    async def with_arguments(w):
        import music_service

        return await music_service._ma_ok("players/cmd/volume_set", player_id="ply0001", volume_level=30)

    got = scenarios.run_one("with_arguments", with_arguments)
    assert seen == []
    assert got[-1] == ["returned", True]
    assert [e[3] for e in _sent(got, "players/cmd/volume_set")] == [
        {"command": "players/cmd/volume_set", "args": {"player_id": "ply0001", "volume_level": 30}}]
    assert door.calls == [] and door.connections == 0


# ---- QUIET: sent first, told afterwards -------------------------------------------------------------------------------------------------
@pytest.mark.parametrize("kernel", ["allow", "refuse:unknown_person", "slow", "gone"])
@pytest.mark.parametrize("name, what, verb", [("music_screen_pause", "player_queues/pause", "music.stop"),
                                              ("music_intent_volume_down", "players/cmd/volume_down", "music.quieter"),
                                              ("music_screen_volume_set", "players/cmd/volume_set", "music.quieter"),
                                              ("home_screen_off", "house", "light.off"),
                                              ("home_screen_media_pause", "house", "media.off")])
@pytest.mark.asyncio
async def test_stopping_and_turning_off_are_sent_at_once_whatever_the_kernel_does(door, caplog, monkeypatch, kernel, name, what, verb):
    """The safety rule: the command is SENT FIRST and the kernel is told afterwards. Slow (0.8 s here), gone or refusing, the
    command has left when the call returns and the call did not wait. Control run: with these verbs asked first (``quiet``
    forced False) the refusing kernel stops the command and the slow one makes the call wait out the ask budget."""
    monkeypatch.setattr(os_shadow, "ASK_DEADLINE_S", 1.0)
    if kernel == "slow":
        door.delay = 0.8
    elif kernel == "gone":
        door.close()
    else:
        door.door = kernel
    log: list = []
    started = time.monotonic()
    with caplog.at_level(logging.INFO, logger="os_shadow"):
        out = await _run(name, log)
        took = time.monotonic() - started
        assert len(_sent(log, what)) == 1 and took < 0.4, took
        assert out == ON_MAIN[name][-1][1]
        await asyncio.sleep(0)      # the door's worker is started on the loop's NEXT turn (never in the step that sent the stop)
        if kernel in ("allow", "refuse:unknown_person"):
            (ask,) = _wait(door, "door_ask", 1)
            assert (ask["verb"], ask["person"], ask["visibility"]) == (verb, ANN, "household")
            await _settled(caplog, 1)
            assert ("decision=recorded" in _lines(caplog)[-1]) is (kernel == "allow")
            assert ("decision=objected" in _lines(caplog)[-1]) is (kernel != "allow")
        else:
            await _settled(caplog, 1)


# ---- turning a house speaker DOWN is not "off": asked first, a refusal is final (review #2703) -----------------------------------------
KID_AT_NONE = "member-kip"                        # a child whose level is ``none``: the kernel refuses them every home command


async def _turn_down_through(sender: str, log: list):
    """``volume_down`` on a house media player, by a child, through each entry point that can send it."""
    import panel_principal
    import zoe_agent
    from routers import ha_control

    child = {"user_id": KID_AT_NONE, "role": "user"}
    w = scenarios.World(log)
    kernel_door.note_actor(KID_AT_NONE)
    if sender == "screen":
        try:
            return await ha_control.ha_control(ha_control.HAControlPayload(entity_id="media_player.lounge", action="volume_down"),
                                               caller=dict(child))
        except kernel_door.Refused as exc:
            return exc.line()
    if sender == "tool":
        assert await panel_principal.record_turn_home_control(None, dict(child)) is True
        return (await zoe_agent._ha_control("media_player.lounge", "volume_down")).get("error")
    import intent_router                                          # "turn it down" while the music plays through the house

    w.ma_silent = True
    return await intent_router._execute_music_intent(intent_router.Intent("music_control", {"command": "volume_down"}), KID_AT_NONE)


@pytest.mark.parametrize("sender, entity", [("screen", "media_player.lounge"), ("tool", "media_player.lounge"), ("house_music", "media_player.all")])
@pytest.mark.asyncio
async def test_a_child_at_level_none_turning_a_speaker_down_reaches_no_sender(door, sender, entity):
    """``volume_down`` was mapped to ``off``, so it was ``media.off``: QUIET, sent before the kernel was asked, and a child the
    kernel refuses every home command (level ``none``) could turn a house speaker down. Now it is ``media.set``: asked first,
    as the child, and the refusal is final: nothing reaches the bridge and the caller says the kernel's sentence.
    Named control, in the test: the same child pausing the same speaker (``media_pause``: a media player OFF, quiet by the
    contract) is still sent first and only told. Control run (the old mapping): ``"volume_down": "off"`` put back in ``action_doors._ACT_OF`` ->
    the command is sent for every entry point, before the kernel is even told (``media.off``, afterwards)."""
    door.door = "refuse:adults_only"
    log: list = []
    told = await _turn_down_through(sender, log)
    assert _sent(log, "house") == [] and told == action_doors.HomeRefused("adults_only").line(), (sender, told)
    asks = _wait(door, "door_ask", 1)
    assert [(a["area"], a["verb"], a["person"], a["target"]) for a in asks] == [("home", "media.set", KID_AT_NONE, entity)]
    door.calls.clear()
    log = []
    scenarios.World(log)
    kernel_door.note_actor(KID_AT_NONE)
    from routers import ha_control

    out = await ha_control.ha_control(ha_control.HAControlPayload(entity_id="media_player.lounge", action="pause"),
                                      caller={"user_id": KID_AT_NONE, "role": "user"})
    assert out["ok"] and [e[3]["action"] for e in _sent(log, "house")] == ["media_pause"]      # the control: off is sent first
    told_after = _wait(door, "door_ask", 1)
    assert [(a["verb"], a["person"]) for a in told_after] == [("media.off", KID_AT_NONE)]


#: every (domain, service) the house treats as QUIET (sent first, told afterwards): turning a light or a media player OFF
_HOME_QUIET_PAIRS = {("light", "turn_off"), ("light", "off"), ("media_player", "turn_off"), ("media_player", "off"),
                     ("media_player", "media_pause"), ("media_player", "media_stop")}
#: every Music Assistant command (with its arguments) the music door treats as QUIET: stopping or turning down, as documented
_MUSIC_QUIET_COMMANDS = {("player_queues/pause", "{}"), ("player_queues/stop", "{}"), ("players/cmd/volume_down", "{}"),
                         ("players/cmd/volume_set", "{}"), ("players/cmd/volume_mute", '{"muted": true}'),
                         ("players/cmd/power", '{"powered": false}')}


def test_only_turning_off_is_quiet_in_the_house_and_only_stopping_or_turning_down_for_the_music():
    """EVERY mapping-table entry and every quiet rule, by what it lets through BEFORE the ask: over every domain the door
    knows (and one it does not) and every service it maps or the bridge accepts, the quiet ones are exactly
    ``_HOME_QUIET_PAIRS``; over every Music Assistant command it maps (and the argument-dependent ones both ways) exactly
    ``_MUSIC_QUIET_COMMANDS``. A new alias mapped to ``off`` (as ``volume_down`` and ``volume_mute`` were), or ``media_pause``
    read as ``off`` for a light, fails here. Control run: ``"volume_mute": "off"`` put back in ``_ACT_OF`` fails this."""
    bridge = ("turn_on", "turn_off", "toggle", "set_brightness", "set_color", "set_temperature", "media_play", "media_pause",
              "media_next_track", "media_previous_track", "volume_up", "volume_down", "volume_set", "play_media", "volume_mute",
              "media_stop", " Turn_Off ")
    quiet = set()
    for domain in (*action_doors._CLASS_OF, "vacuum"):
        for action in {*action_doors._ACT_OF, *bridge}:
            verb, _ = action_doors.home_verb("/devices/control", {"entity_id": f"{domain}.thing", "action": action})
            if verb in action_doors.HOME_QUIET:
                quiet.add((domain, action.strip().lower()))
    assert quiet == _HOME_QUIET_PAIRS
    assert action_doors.home_verb("/devices/control", {"entity_id": "media_player.x", "action": "volume_down"})[0] == "media.set"
    assert action_doors.home_verb("/scenes/activate", {"scene_id": "scene.movie_time"})[0] not in action_doors.HOME_QUIET
    commands = {(c, "{}") for c in action_doors._MUSIC_EXACT} | {("players/cmd/volume_mute", '{"muted": true}'),
                ("players/cmd/volume_mute", '{"muted": false}'), ("players/cmd/power", '{"powered": false}'),
                ("players/cmd/power", '{"powered": true}'), ("players/cmd/some_new_thing", "{}")}
    assert {(c, a) for c, a in commands if action_doors.music_verb(c, json.loads(a)) in action_doors.MUSIC_QUIET} == _MUSIC_QUIET_COMMANDS


# ---- asked first: refused = nothing is sent ---------------------------------------------------------------------------------------------
@pytest.mark.asyncio
async def test_a_refused_music_action_is_not_sent_and_each_caller_says_so(door):
    """Control run: with the refusal not raised in ``before`` the play command is sent."""
    from fastapi import FastAPI
    from fastapi.testclient import TestClient

    from routers import music as rest

    door.door = "refuse:unknown_person"
    line = action_doors.MusicRefused("unknown_person").line()
    for name, what in (("music_screen_play", "player_queues/play_media"), ("music_screen_next", "player_queues/next"),
                       ("music_screen_volume_up", "players/cmd/volume_up"), ("music_screen_queue_clear", "player_queues/clear"),
                       ("music_screen_favorite", "music/favorites/add_item")):
        log: list = []
        with pytest.raises(action_doors.MusicRefused):
            await _run(name, log)
        assert _sent(log, what) == [], name
    import skybridge_service as sky

    log = []
    scenarios.World(log)
    kernel_door.note_actor(ANN)
    out = await sky.resolve_skybridge_request("play womble", ANN)
    assert out["spoken_summary"] == line and out["intent"]["status"] == "refused" and _sent(log, "player_queues/play_media") == []
    log = []
    assert await _run("music_intent_play", log) == line and _sent(log, "player_queues/play_media") == []
    assert door.ops("door_report") == []
    app = FastAPI()
    app.include_router(rest.router)
    app.add_exception_handler(kernel_door.Refused, kernel_door.refused_response)

    async def member():
        kernel_door.note_actor(ANN)
        return {"user_id": ANN, "role": "user"}

    import music_jukebox
    import panel_principal

    app.dependency_overrides[panel_principal.require_member_or_panel] = member
    app.dependency_overrides[music_jukebox.require_member_panel_or_jukebox] = member
    scenarios.World([])
    with TestClient(app) as client:
        out = client.post("/api/music/control", json={"action": "next"})
        assert (out.status_code, out.json()) == (403, {"detail": line})


@pytest.mark.parametrize("reason", ["adults_only", "unknown_person"])
@pytest.mark.asyncio
async def test_a_refused_command_to_the_house_is_not_sent_and_each_caller_says_so(door, reason):
    """The panel route raises (403 through the one app handler), the spoken path says the sentence, the brain's tool returns an
    error result, music through a house speaker says it. Control run: with the refusal swallowed as "the bridge is down" in
    ``smart_home_service._ha_post`` the spoken turn says it could not reach the house instead of the sentence."""
    import skybridge_service as sky

    door.door = f"refuse:{reason}"
    line = action_doors.HomeRefused(reason).line()
    for name in ("home_screen_turn_on", "home_screen_toggle_a_switch", "home_screen_scene"):
        log: list = []
        with pytest.raises(action_doors.HomeRefused) as exc:
            await _run(name, log)
        assert exc.value.reason == reason and _sent(log, "house") == [], name
    log = []
    assert await _run("home_tool_turn_on", log) == {"error": line, "status": "refused"} and _sent(log, "house") == []
    log = []
    assert await _run("music_house_volume_set", log) == line and _sent(log, "house") == []
    log = []
    w = scenarios.World(log)
    kernel_door.note_actor(ANN)
    out = await sky.resolve_skybridge_request("turn on the kitchen lamp", ANN)
    assert out["spoken_summary"] == line and out["intent"]["status"] == "refused" and _sent(log, "house") == []
    assert door.ops("door_report") == [] and w is not None


@pytest.mark.parametrize("how,reason", [("close", "unavailable"), ("old_kernel", "protocol"), ("slow", "timeout")])
@pytest.mark.asyncio
async def test_an_ordinary_command_proceeds_not_checked_when_the_kernel_cannot_answer(door, caplog, how, reason):
    """Control run: with ``not_checked`` treated as a refusal for every command, the light and the music are not changed."""
    if how == "slow":
        door.delay = 0.5
    else:
        door.door = how
    log: list = []
    with caplog.at_level(logging.INFO, logger="os_shadow"):
        assert await _run("home_screen_turn_on", log) == ON_MAIN["home_screen_turn_on"][-1][1]
        assert await _run("music_screen_next", log) == ON_MAIN["music_screen_next"][-1][1]
    assert len(_sent(log, "house")) == 1 and len(_sent(log, "player_queues/next")) == 1
    assert f"area=home verb=light.on decision=not_checked reason={reason}" in _lines(caplog)[0]


# ---- SECURE: opening the house is asked first, and kernel down means NO --------------------------------------------------------------------
@pytest.mark.parametrize("how", ["close", "old_kernel", "slow", "refuse:adults_only"])
@pytest.mark.parametrize("name", ["home_screen_unlock", "home_screen_open_a_cover", "home_tool_unlock"])
@pytest.mark.asyncio
async def test_opening_the_house_is_never_done_unchecked(door, how, name):
    """A lock or a cover, and any act but closing it: ALWAYS asked first, and a kernel that is down, old or slow means NO.
    Control run: with ``secure`` forced False (kernel down = proceed, as for a light) the unlock is sent with the kernel gone."""
    if how == "slow":
        door.delay = 0.5
    else:
        door.door = how
    log: list = []
    if name == "home_tool_unlock":
        out = await _run(name, log)
        assert out["status"] == "refused" and out["error"] == action_doors.HomeRefused("adults_only" if "refuse" in how else "unavailable").line()
    else:
        with pytest.raises(action_doors.HomeRefused) as exc:
            await _run(name, log)
        assert exc.value.reason == ("adults_only" if "refuse" in how else "unavailable")
    assert _sent(log, "house") == []


@pytest.mark.asyncio
async def test_an_allowed_unlock_is_sent_and_closing_or_locking_is_an_ordinary_command(door, caplog):
    """Allowed by the kernel, the unlock goes out and is reported. LOCKING and CLOSING cannot open the house: with the kernel
    gone they proceed like any other command. An unknown service on a lock is treated as opening it. Control run: with
    ``home_secure`` true for ``close`` too, the lock command is refused with the kernel gone."""
    from routers import ha_control

    log: list = []
    assert (await _run("home_screen_unlock", log))["ok"] is True and len(_sent(log, "house")) == 1
    (ask,) = _wait(door, "door_ask", 1)
    assert (ask["verb"], ask["target"], ask["person"]) == ("lock.open", "lock.front_door", ANN)
    assert [r["outcome"] for r in _wait(door, "door_report", 1)] == ["done"]
    door.door = "close"
    log = []
    w = scenarios.World(log)
    kernel_door.note_actor(ANN)
    caller = {"user_id": ANN, "role": "user"}
    for entity, action in (("lock.front_door", "lock"), ("cover.garage_door", "close")):
        assert (await ha_control.ha_control(ha_control.HAControlPayload(entity_id=entity, action=action), caller=caller))["ok"] is True
    assert len(_sent(log, "house")) == 2 and w is not None
    with pytest.raises(action_doors.HomeRefused):
        await ha_control.ha_control(ha_control.HAControlPayload(entity_id="lock.front_door", action="some_new_service"), caller=caller)
    assert len(_sent(log, "house")) == 2


# ---- BOTH must agree: the service's adults-only check first, then the kernel (main #2715 under the home door) ----------------
GROWN_UP, CHILD = {"user_id": ANN, "role": "user"}, {"user_id": "member-kip", "role": "user"}


async def _open_through(sender, who):
    """One command that opens the house, through one sender, for caller ``who``, entered the way that sender is entered.
    Returns ``(what the caller is told, the scenario log)``; the telling is the refusal sentence when there is one."""
    import panel_principal
    import skybridge_service as sky
    import smart_home_service
    import zoe_agent
    from fastapi import HTTPException
    from routers import ha_control

    log: list = []
    w = scenarios.World(log)
    if sender == "screen":                      # the panel's route: its dependency notes the caller for the kernel
        panel_principal._note_actor(who)
        try:
            out = await ha_control.ha_control(ha_control.HAControlPayload(entity_id="lock.front_door", action="unlock"), caller=dict(who))
            return ("sent" if out["ok"] else out), log
        except HTTPException as exc:
            return exc.detail, log
        except kernel_door.Refused as exc:
            return exc.line(), log
    assert await panel_principal.record_turn_home_control(None, dict(who)) is True      # a chat / voice turn of a member
    if sender == "tool":
        out = await zoe_agent._ha_control("lock.front_door", "unlock")
        return out.get("error", "sent"), log
    if sender == "helper":
        try:
            return ("sent" if await smart_home_service.set_device("cover.garage_door", True) else "not sent"), log
        except kernel_door.Refused as exc:
            return exc.line(), log
    _cover_listed_as_a_switch(w)
    out = await sky.resolve_skybridge_request("turn on the garage door", who["user_id"])
    return ("sent" if out.get("controlled_entities") else out["spoken_summary"]), log


SENDERS_THAT_OPEN = ("screen", "tool", "spoken", "helper")


@pytest.mark.parametrize("how", ["allow", "refuse:adults_only", "close", "slow"])
@pytest.mark.parametrize("sender", SENDERS_THAT_OPEN)
@pytest.mark.asyncio
async def test_what_the_service_refuses_is_never_sent_and_the_kernel_is_never_asked_about_it(door, sender, how):
    """A child (a member, so the house is theirs to control, but not an adult) asks to unlock or open. The service's own
    check refuses, on whatever the flag says: nothing is sent, the service's sentence is what the caller gets, and the kernel
    is neither asked nor told (the command never reaches the door in ``home_control.send``). The kernel ALLOWING does not
    send it. Control run: with ``home_opening.refused`` answering False for every caller, the allowing kernel's case sends the
    command for each of the four senders."""
    if how == "slow":
        door.delay = 0.5
    else:
        door.door = how
    told, log = await _open_through(sender, CHILD)
    assert _sent(log, "house") == []
    assert told == ("not sent" if sender == "helper" else home_opening.REFUSAL)
    await asyncio.sleep(0.2)
    assert door.ops("door_ask") == [] and door.ops("door_report") == []


@pytest.mark.parametrize("how,reason", [("refuse:adults_only", "adults_only"), ("close", "unavailable"), ("old_kernel", "unavailable"),
                                        ("slow", "unavailable")])
@pytest.mark.parametrize("sender", SENDERS_THAT_OPEN)
@pytest.mark.asyncio
async def test_what_the_service_allows_is_still_not_sent_when_the_kernel_refuses_or_cannot_answer(door, sender, how, reason):
    """An adult member asks: the service's check passes, so the kernel is asked, as her. The kernel refusing, or gone, old or
    slow, means nothing is sent and the kernel's sentence is said. Controls run: with the secure rule dropped from
    ``action_doors.before`` (kernel gone = proceed, as for a light) the kernel-gone case sends; with the refusal not raised
    there either, the refused case sends."""
    if how == "slow":
        door.delay = 0.5
    else:
        door.door = how
    told, log = await _open_through(sender, GROWN_UP)
    assert _sent(log, "house") == []
    assert told == action_doors.HomeRefused(reason).line()
    if how == "refuse:adults_only":
        (ask,) = _wait(door, "door_ask", 1)
        assert ask["person"] == ANN and ask["verb"] in ("lock.open", "cover.on")


@pytest.mark.parametrize("sender", SENDERS_THAT_OPEN)
@pytest.mark.asyncio
async def test_when_the_service_and_the_kernel_both_allow_the_command_is_sent_once_and_reported(door, sender):
    """Control run: with ``home_opening.refused`` answering True for every caller the adult's command is not sent."""
    told, log = await _open_through(sender, GROWN_UP)
    assert told == "sent" and len(_sent(log, "house")) == 1
    (ask,) = _wait(door, "door_ask", 1)
    assert (ask["person"], ask["target"]) == (ANN, "lock.front_door" if sender in ("screen", "tool") else "cover.garage_door")
    assert [r["outcome"] for r in _wait(door, "door_report", 1)] == ["done"]


@pytest.mark.parametrize("data", [{"entity_id": "lock.front_door"}, {"entity_id": ["light.hall_lamp", "cover.garage_door"]},
                                  {"entity_id": "LOCK.Front_Door"}])
@pytest.mark.asyncio
async def test_a_lock_or_cover_named_as_the_services_own_target_is_asked_about_as_that_and_never_sent_unchecked(door, data):
    """A service's own target (``data.entity_id``) overrides the entity in the path. The verb was read from the path alone: a
    turn-on of a lamp whose data named a lock was asked about as ``light.on``, so with the kernel gone it was sent
    ``not_checked`` for anyone the service's check let through. It is asked about as the lock or cover now: secure, and a
    kernel that cannot answer means no. Control run: with ``home_verb`` reading the path's entity only, the adult's command
    is sent with the kernel gone."""
    from routers import ha_control

    verb, entity = action_doors.home_verb("/devices/control", {"entity_id": "light.kitchen_lamp", "action": "turn_on", "data": data})
    assert action_doors.home_secure(verb) and verb in ("lock.on", "cover.on") and entity.lower() in ("lock.front_door", "cover.garage_door")
    door.door = "close"
    log: list = []
    scenarios.World(log)
    kernel_door.note_actor(ANN)
    with pytest.raises(action_doors.HomeRefused) as exc:
        await ha_control.ha_control(ha_control.HAControlPayload(entity_id="light.kitchen_lamp", action="turn_on", params=data), caller=dict(GROWN_UP))
    assert exc.value.reason == "unavailable" and _sent(log, "house") == []
    for odd in (None, "x", ["lock.front_door"], {"entity_id": None}, {"entity_id": 7}):      # never raises; a lamp stays a lamp
        assert action_doors.home_verb("/devices/control", {"entity_id": "light.kitchen_lamp", "action": "turn_on", "data": odd}) == ("light.on", "light.kitchen_lamp")


def test_whatever_the_service_counts_as_opening_the_kernel_door_treats_as_secure():
    """The two checks read a command the same way: every (entity, service, service target) that ``home_opening.opens`` counts as
    opening the house maps to a SECURE verb at the door, so "kernel down means no" covers all of it. Control run: with
    ``valve`` dropped from ``action_doors._CLASS_OF`` an open valve is opening for the service and an ordinary command at the
    door, and this fails."""
    domains = (*sorted(home_opening.SECURE_DOMAINS), "light", "switch", "scene", "media_player", "vacuum")
    actions = (*sorted(home_opening.CLOSING), "unlock", "open", "open_cover", "open_valve", "alarm_disarm", "toggle", "turn_on",
               "turn_off", "set_cover_position", "some_new_service", " Unlock ", "")
    seen = 0
    for domain in domains:
        for action in actions:
            for data in (None, {}, {"entity_id": "lock.front_door"}, {"entity_id": ["light.a", "valve.water_main"]}):
                entity = f"{domain}.thing"
                if home_opening.opens(entity, action, data):
                    verb, _ = action_doors.home_verb("/devices/control", {"entity_id": entity, "action": action, "data": data})
                    assert action_doors.home_secure(verb), (entity, action, data, verb)
                    seen += 1
    assert seen > 150


#: every function of the service that sends a DEVICE command (it names ``home_control.DEVICE``) -> how the service's
#: adults-only check stands before that send
_CHECKED = "home_opening.refused is awaited in this function before the send"
DEVICE_SENDERS = {
    ("smart_home_service.py", "set_device"): _CHECKED,
    ("zoe_agent.py", "_ha_control"): _CHECKED,
    ("routers/ha_control.py", "ha_control"): _CHECKED,
    ("intent_router.py", "_post_music_ha_control"): "music through a house speaker: its target is the configured or listed MEDIA PLAYER, never an id a caller supplies",
}


def test_the_services_adults_only_check_stands_before_every_send_that_could_open_the_house():
    """READ FROM THE CODE: every function of the service that names the device command path is one of the four known senders;
    three await ``home_opening.refused`` BEFORE the call that sends, the fourth can only reach a media player. A new sender,
    or a check moved after its send, fails here. (Scenes go by their own path and are not under the check yet: #2716.)
    Controls run: with the check moved below the send in ``smart_home_service.set_device`` this fails naming it; with
    ``async def sneak(): await _bridge_post(home_control.DEVICE, {})`` added to ``routers/ha_control.py`` it fails naming that."""
    found = {}
    for path in sorted(SVC.rglob("*.py")):
        rel = path.relative_to(SVC).as_posix()
        if rel.startswith(("tests/", "alembic/", ".venv", "venv")) or "home_control.DEVICE" not in (text := path.read_text("utf-8")):
            continue
        for fn in ast.walk(ast.parse(text)):
            if not isinstance(fn, (ast.FunctionDef, ast.AsyncFunctionDef)):
                continue
            sends = [n.lineno for n in ast.walk(fn) if isinstance(n, ast.Call) and "home_control.DEVICE" in ast.unparse(n)
                     and not any(isinstance(inner, ast.Call) and inner is not n and "home_control.DEVICE" in ast.unparse(inner) for inner in ast.walk(n))]
            if sends:
                checks = [n.lineno for n in ast.walk(fn) if isinstance(n, ast.Await) and ast.unparse(n.value).startswith("home_opening.refused(")]
                found[(rel, fn.name)] = bool(checks) and min(checks) < min(sends)
    assert set(found) == set(DEVICE_SENDERS), {"sends a device command, not listed": sorted(set(found) - set(DEVICE_SENDERS)),
                                              "listed, sends none now": sorted(set(DEVICE_SENDERS) - set(found))}
    for key, why in DEVICE_SENDERS.items():
        assert found[key] is (why == _CHECKED), key


# ---- a TYPED Skybridge command: the route notes who is acting (review #2703) -----------------------------------------------------------
KID = "member-kip"


async def _typed(message, who, *, setup=None):
    """The typed Skybridge route itself (``POST /api/skybridge/resolve``), as a signed-in member ``who`` calls it, against the fake
    house and music engine. Nothing is noted beforehand: the route must note its caller."""
    from routers import skybridge

    log: list = []
    w = scenarios.World(log)
    if setup:
        setup(w)
    out = await skybridge.resolve_skybridge_command({"message": message}, user={"user_id": who, "role": "user"}, db=None,
                                                    request=None)
    return out, log


def _cover_listed_as_a_switch(w):
    """The worst case for a typed command: a bridge that lists a garage door among the switches. A turn-on of it is a cover
    ``on``: SECURE (asked first; a kernel that cannot answer means no)."""
    w.ha_answers["/switches"] = {"switches": [*scenarios.HA_ANSWERS["/switches"]["switches"], scenarios.GARAGE]}


@pytest.mark.asyncio
async def test_a_childs_typed_home_command_is_asked_as_the_child_and_a_refusal_sends_nothing(door):
    """Before the fix the typed route noted nobody: the command was AUTOMATIC, never asked, and the kettle plug was switched on
    for a child whose level does not allow switches. Control run: with ``panel_principal._note_actor(user)`` removed from
    ``routers/skybridge.resolve_skybridge_command`` no ask is made and the switch is sent."""
    door.door = "refuse:adults_only"
    out, log = await _typed("turn on the kettle plug", KID)
    assert out["spoken_summary"] == action_doors.HomeRefused("adults_only").line() and out["intent"]["status"] == "refused"
    assert _sent(log, "house") == []
    (ask,) = _wait(door, "door_ask", 1)
    assert (ask["area"], ask["verb"], ask["person"], ask["target"]) == ("home", "switch.on", KID, "switch.kettle_plug")


@pytest.mark.parametrize("who", [KID, ANN])
@pytest.mark.parametrize("how", ["allow", "refuse:adults_only", "close", "slow"])
@pytest.mark.asyncio
async def test_a_typed_command_that_could_open_the_house_is_refused_by_the_services_own_check_whatever_the_kernel_says(door, how, who):
    """The typed route notes who is acting for the kernel, but it is not a chat or voice turn for the service's adults-only
    check (``home_opening``): that check refuses an opening command there for everyone, exactly as with the flag off. The
    kernel allowing changes nothing, and the kernel is never asked about a command the service refused.
    Control run: with ``home_opening.refused`` answering False for every caller, the garage door's command is sent when the
    kernel allows and the kernel's own sentence (not the service's) is said in the other cases."""
    if how == "slow":
        door.delay = 0.5
    else:
        door.door = how
    out, log = await _typed("turn on the garage door", who, setup=_cover_listed_as_a_switch)
    assert out["spoken_summary"] == home_opening.REFUSAL and out["cards"] == []
    assert _sent(log, "house") == []
    await asyncio.sleep(0.2)
    assert door.ops("door_ask") == [] and door.ops("door_report") == []


@pytest.mark.parametrize("how,reason", [("refuse:adults_only", "adults_only"), ("close", "unavailable"), ("slow", "unavailable")])
@pytest.mark.asyncio
async def test_a_childs_typed_command_that_could_open_the_house_is_refused_and_never_sent_unchecked(door, monkeypatch, how, reason):
    """The KERNEL's layer of the typed route, on its own: with the service's check out of the way (stubbed to allow, as if
    the caller were someone it lets through), SECURE through the typed route is refused by the kernel, or not checkable
    (kernel gone or slow), and nothing is sent. Before the fix it went out unasked, kernel or no kernel. The ask itself is
    required, as the child, about the garage door (it was a subset check, which passed with no ask at all). Controls run: the
    same removal of the route's actor note sends the garage door's command in every case; with ``before`` refusing
    ``unavailable`` for a secure verb WITHOUT asking, nothing is sent and only the ask assertion fails."""
    async def allows(*a, **k):
        return True

    monkeypatch.setattr(home_opening, "may_open", allows)
    if how == "slow":
        door.delay = 0.5
    else:
        door.door = how
    out, log = await _typed("turn on the garage door", KID, setup=_cover_listed_as_a_switch)
    assert out["spoken_summary"] == action_doors.HomeRefused(reason).line()
    assert _sent(log, "house") == []
    asks = _wait(door, "door_ask", 1)       # the ask is REQUIRED: the kernel's refusal (or silence) is what stopped it
    assert [(a["area"], a["verb"], a["person"], a["target"]) for a in asks] == [("home", "cover.on", KID, "cover.garage_door")]


@pytest.mark.asyncio
async def test_a_typed_music_command_is_asked_and_a_refusal_plays_nothing(door):
    """Control run: with the route's actor note removed the music plays unasked."""
    door.door = "refuse:unknown_person"
    out, log = await _typed("play womble", KID)
    assert out["spoken_summary"] == action_doors.MusicRefused("unknown_person").line()
    assert _sent(log, "player_queues/play_media") == []
    assert [(a["area"], a["verb"], a["person"]) for a in _wait(door, "door_ask", 1)] == [("music", "music.play", KID)]


@pytest.mark.parametrize("value", [None, "off"])
@pytest.mark.asyncio
async def test_with_the_doors_off_a_typed_command_is_sent_as_before_and_the_kernel_is_never_called(door, monkeypatch, value):
    """Flag off: noting the actor changes nothing; the same typed commands are sent exactly as with no note at all, and the
    kernel is not called. The typed command that could open the house is NOT sent either way: the service's own check
    refuses it (main #2715). Control run: with ``before`` ignoring the area flag this sees a ``door_ask``."""
    for flag in FLAGS:
        if value is None:
            monkeypatch.delenv(flag, raising=False)
        else:
            monkeypatch.setenv(flag, value)
    sent = {}
    for message, what, setup in (("turn on the kettle plug", "house", None), ("turn on the garage door", "house", _cover_listed_as_a_switch),
                                 ("play womble", "player_queues/play_media", None)):
        out, log = await _typed(message, KID, setup=setup)
        sent[message] = [e[2:4] for e in _sent(log, what)]
        kernel_door._ACTOR.set(None)
        bare, bare_log = await _typed_without_note(message, KID, setup=setup)
        opening = "garage" in message
        assert [e[2:4] for e in _sent(bare_log, what)] == sent[message] and len(sent[message]) == (0 if opening else 1), message
        assert (out["spoken_summary"] == home_opening.REFUSAL) is opening
        assert {k: v for k, v in out.items() if k != "skybridge_context"} == {k: v for k, v in bare.items() if k != "skybridge_context"}
    assert door.ops("door_ask") == [] and door.ops("door_report") == []


async def _typed_without_note(message, who, *, setup=None):
    """The same command through the resolver the route calls, with no actor noted: what the route did before the fix."""
    import skybridge_service as sky

    log: list = []
    w = scenarios.World(log)
    if setup:
        setup(w)
    return await sky.resolve_skybridge_request(message, who, context=None, db=None), log


def test_power_on_is_asked_first_and_only_power_off_is_a_stop():
    """``players/cmd/power`` was always the quiet ``music.stop``: a power-ON sent first and told afterwards, a refusal ignored.
    Control run: with the old mapping (every power command a stop) the power-on assertion fails."""
    assert action_doors.music_verb("players/cmd/power", {"player_id": "ply0001", "powered": False}) == "music.stop"
    for args in ({"player_id": "ply0001", "powered": True}, {"player_id": "ply0001"}, {"powered": "false"}):
        assert action_doors.music_verb("players/cmd/power", args) == "music.play", args


# ---- what crosses, and how a send that failed is reported -----------------------------------------------------------------------------------
@pytest.mark.asyncio
async def test_an_ask_carries_ids_and_closed_codes_only_and_the_panel_is_never_named(door, caplog):
    """Control run: with the friendly name sent as the target, the name assertion fails."""
    log: list = []
    with caplog.at_level(logging.INFO, logger="os_shadow"):
        await _run("home_spoken_turn_on", log)
        await _run("music_screen_play", log)
        await _run("home_screen_turn_on", log, who="guest")
    asks = _wait(door, "door_ask", 3)
    assert [(a["area"], a["verb"], a["target"]) for a in asks] == [("home", "light.on", "light.kitchen_lamp"), ("music", "music.play", "ply0001"),
                                                                   ("home", "light.on", "light.kitchen_lamp")]
    for a in asks[:2]:
        assert set(a) == {"area", "verb", "person", "target", "visibility", "stamps"} and a["person"] == ANN and a["visibility"] == "household"
    assert (asks[2].get("via"), asks[2]["person"]) == ("panel", "panel") and "stamps" not in asks[2]
    sent = json.dumps(door.calls)
    assert all(word not in sent for word in ("Kitchen", "Womble", "womble", "Quib", "guest", "brightness"))
    assert [r["outcome"] for r in _wait(door, "door_report", 3)] == ["done"] * 3
    assert all(word not in "".join(_lines(caplog)) for word in ("kitchen", ANN, "ply0001"))


@pytest.mark.asyncio
async def test_a_scenes_id_is_its_name_and_never_reaches_the_kernel(door):
    """PRIVACY (#2703 round 5): a scene's, a script's and an automation's id is the name someone gave it (``scene.movie_time``),
    and it was sent as the ask's target. The target of that class is the closed code ``<domain>.any``, on the screen's path
    and the spoken one; a light's id still crosses as it did.
    Control run: with ``_closed(entity)`` replaced by ``entity`` in ``action_doors.home_verb`` (both places) this fails."""
    log: list = []
    await _run("home_screen_scene", log)
    await _run("home_spoken_scene", log)
    asks = _wait(door, "door_ask", 2)
    assert [(a["verb"], a["target"]) for a in asks] == [("scene.on", "scene.any")] * 2
    assert "movie" not in json.dumps(door.calls).lower()
    for domain in ("scene", "script", "automation"):
        for path, body in (("/devices/control", {"entity_id": f"{domain}.womble_time", "action": "turn_on"}),
                           ("/scenes/activate", {"scene_id": f"{domain}.womble_time"}),
                           ("/devices/control", {"entity_id": "light.hall_lamp", "action": "turn_on",
                                                 "data": {"entity_id": f"{domain}.womble_time"}})):
            verb, target = action_doors.home_verb(path, body)
            assert "womble" not in verb + target, (path, body)
    assert action_doors.home_verb("/scenes/activate", {"scene_id": "womble time"}) == ("scene.on", "scene.any")
    assert action_doors.home_verb("/devices/control", {"entity_id": "script.womble_time", "action": "turn_on"}) == ("scene.on", "script.any")
    assert action_doors.home_verb("/devices/control", {"entity_id": "light.hall_lamp", "action": "turn_on"})[1] == "light.hall_lamp"


def _scripted_kernel(monkeypatch, refuse=()):
    """``os_shadow.ask_door`` and ``report_door`` replaced: each ask is allowed (ask id = its position, from 1) unless its
    target is in ``refuse`` (``adults_only``). Returns ``(asks, reports)``: targets asked in order, ``(ask id, outcome)`` told."""
    asks, reports = [], []

    async def ask_door(area, verb, person, **ids):
        asks.append(ids.get("target"))
        return ("refuse", "adults_only", None, None) if ids.get("target") in refuse else ("allow", "-", len(asks), {})

    monkeypatch.setattr(os_shadow, "ask_door", ask_door)
    monkeypatch.setattr(os_shadow, "report_door", lambda area, ask, outcome, stamps=None: reports.append((ask, outcome)))
    return asks, reports


async def _all_the_lights(log):
    import skybridge_service as sky
    import smart_home_service

    scenarios.World(log)
    kernel_door.note_actor(ANN)
    return await smart_home_service.resolve_smart_home(sky.SkybridgeIntent("smart_home", "turn_on", query="all the lights"))


@pytest.mark.asyncio
async def test_a_spoken_home_command_the_kernel_refuses_is_said_as_that_not_as_a_dead_bridge(door, monkeypatch):
    """Round 5 (#2703): the intent executor caught the kernel's refusal in its ``except Exception`` and said "I couldn't reach
    the smart home bridge". It says the kernel's own sentence; nothing is sent.
    Control run: with the ``except kernel_door.Refused`` clause removed from ``_execute_smart_home_intent`` this fails."""
    import intent_router

    _scripted_kernel(monkeypatch, refuse=("light.kitchen_lamp",))
    log: list = []
    scenarios.World(log)
    kernel_door.note_actor(ANN)
    told = await intent_router._execute_smart_home_intent(intent_router.Intent("smart_home", {"action": "turn_on", "query": "kitchen lamp"}), ANN)
    assert told == action_doors.HomeRefused("adults_only").line() and "bridge" not in told and _sent(log, "house") == []


@pytest.mark.asyncio
async def test_a_command_for_several_devices_is_asked_about_all_of_them_before_the_first_is_sent(door, monkeypatch):
    """Round 5 (#2703): "turn on all the lights" switched the first lamp, was refused the second, and said "I haven't done
    it". Every device is asked about before any is sent: one refusal sends nothing, and the ask already allowed is closed
    ``failed``. Allowed for all: each is sent once, asked once, closed ``done``.
    Control run: with ``len(targets) > 1 and`` made ``False and`` in ``resolve_smart_home`` the first lamp is sent before the
    refusal and the ``== []`` assertion fails."""
    asks, reports = _scripted_kernel(monkeypatch, refuse=("light.hall_lamp",))
    log: list = []
    with pytest.raises(action_doors.HomeRefused):
        await _all_the_lights(log)
    assert _sent(log, "house") == [] and asks == ["light.kitchen_lamp", "light.hall_lamp"] and reports == [(1, "failed")]
    asks, reports = _scripted_kernel(monkeypatch)
    log = []
    await _all_the_lights(log)
    assert [e[3]["entity_id"] for e in _sent(log, "house")] == ["light.kitchen_lamp", "light.hall_lamp"]
    assert asks == ["light.kitchen_lamp", "light.hall_lamp"] and reports == [(1, "done"), (2, "done")]


async def _everything_off(log):
    import skybridge_service as sky
    import smart_home_service

    scenarios.World(log)
    kernel_door.note_actor(ANN)
    return await smart_home_service.resolve_smart_home(sky.SkybridgeIntent("smart_home", "turn_off", query="everything"))


@pytest.mark.asyncio
@pytest.mark.parametrize("refuse", [(), ("switch.kettle_plug",)])
async def test_a_quiet_command_for_several_devices_is_sent_before_any_other_device_is_asked(door, monkeypatch, refuse):
    """Round 7 (#2703): "turn everything off" asked the kernel about the kettle plug (an ordinary command) before the lamps'
    off (QUIET) was sent, so a slow kernel delayed turning the lights off by the whole ask deadline. Every QUIET command is sent
    first; only then is the kernel asked about the rest, all of them before the first of THEM is sent. A refusal of the plug
    still sends nothing of the rest and raises; the lamps (which the kernel can never refuse) have already gone off.
    Control run: with ``first = []`` in ``resolve_smart_home`` (every command asked ahead, the order of 5b237c28e) the lamps'
    sends at the moment of the plug's ask are 0, not 2, and this fails."""
    asks, reports = _scripted_kernel(monkeypatch, refuse=refuse)
    log: list = []
    sent_when_asked: list = []
    ask_door = os_shadow.ask_door

    async def slow_ask(area, verb, person, **ids):
        sent_when_asked.append(sorted(e[3]["entity_id"] for e in _sent(log, "house")))
        return await ask_door(area, verb, person, **ids)

    monkeypatch.setattr(os_shadow, "ask_door", slow_ask)
    if refuse:
        with pytest.raises(action_doors.HomeRefused):
            await _everything_off(log)
    else:
        out = await _everything_off(log)
        assert out["controlled_entities"] == ["light.kitchen_lamp", "light.hall_lamp", "switch.kettle_plug"]
    assert asks == ["switch.kettle_plug"] and sent_when_asked == [["light.hall_lamp", "light.kitchen_lamp"]]
    sent = [e[3]["entity_id"] for e in _sent(log, "house")]
    assert sent == (["light.kitchen_lamp", "light.hall_lamp"] + ([] if refuse else ["switch.kettle_plug"]))
    assert reports == ([] if refuse else [(1, "done")])


@pytest.mark.asyncio
async def test_a_command_for_several_devices_with_the_home_door_off_never_touches_the_door_module(door, monkeypatch):
    """Round 7 (#2703): with ``ZOE_OS_HOME`` off, every spoken command for several devices still called
    ``home_control.unsent([])`` in its ``finally``, and that imported ``action_doors`` (and so did a send the service's own
    checks stopped: ``unsent({}.values())``). With nothing to close, ``unsent`` returns before the import: the door module is
    neither imported nor called, and the sends are main's.
    Control run: with the ``if not pending: return`` removed from ``home_control.unsent`` the poisoned module is reached and
    this fails (``action_doors`` reached with the home door off)."""
    import sys

    import home_control

    class Untouchable:
        def __getattr__(self, name):
            raise AssertionError(f"action_doors reached with the home door off ({name})")

    _doors_off(monkeypatch, None)
    log: list = []
    monkeypatch.setitem(sys.modules, "action_doors", Untouchable())
    home_control.unsent([])
    home_control.unsent([None, None])
    home_control.unsent({}.values())
    await _all_the_lights(log)
    await _everything_off(log)
    monkeypatch.setitem(sys.modules, "action_doors", action_doors)
    assert [e[3]["entity_id"] for e in _sent(log, "house")] == ["light.kitchen_lamp", "light.hall_lamp",
                                                                "light.kitchen_lamp", "light.hall_lamp", "switch.kettle_plug"]
    assert door.calls == [] and door.connections == 0


@pytest.mark.asyncio
async def test_a_command_for_several_devices_with_the_home_door_off_takes_mains_plain_loop(door, monkeypatch):
    """Round 8 (#2703): with ``ZOE_OS_HOME`` off the several-devices path still built a body list, classed each command
    (``home_control.quiet``) and ran a nested coroutine. It now branches on the door once: off = main's loop, each device
    handed to ``set_device`` in turn with no ``asked=`` and nothing classified or asked ahead.
    Control run: with ``if not os_shadow.area_on("home"):`` in ``resolve_smart_home`` changed to ``if False:`` the door-on
    machinery runs with the door off and this fails (``quiet`` / ``ask_all`` reached)."""
    import home_control
    import smart_home_service

    def untouchable(*a, **k):
        raise AssertionError("door-on machinery reached with the home door off")

    _doors_off(monkeypatch, None)
    monkeypatch.setattr(home_control, "quiet", untouchable)
    monkeypatch.setattr(home_control, "ask_all", untouchable)
    calls: list = []
    real = smart_home_service.set_device

    async def spy(entity_id, on, **kw):
        calls.append((entity_id, on, sorted(kw)))
        return await real(entity_id, on, **kw)

    monkeypatch.setattr(smart_home_service, "set_device", spy)
    log: list = []
    out = await _all_the_lights(log)
    assert calls == [("light.kitchen_lamp", True, ["brightness_pct"]), ("light.hall_lamp", True, ["brightness_pct"])]
    assert out["controlled_entities"] == ["light.kitchen_lamp", "light.hall_lamp"]


@pytest.mark.asyncio
@pytest.mark.parametrize("fault, told", [("ReadTimeout", []), ("CancelledError", []), ("ReadError", []),
                                         ("RemoteProtocolError", []), ("ConnectError", [(1, "failed")]),
                                         ("ConnectTimeout", [(1, "failed")])])
async def test_a_send_that_may_have_landed_is_never_reported_failed(door, monkeypatch, fault, told):
    """Round 5 (#2703): a send that timed out after the request left (or was cancelled mid-flight) may have switched the
    device, and was recorded ``failed``. It is left unreported: the kernel closes an ask it was never told about ``uncertain``.
    A send that never connected is still ``failed``.
    Control run: with the ``isinstance`` test in ``home_control.send`` made ``True`` this fails for the first two cases."""
    import httpx

    import home_control

    _, reports = _scripted_kernel(monkeypatch)
    exc = asyncio.CancelledError() if fault == "CancelledError" else getattr(httpx, fault)("x")

    class Client:
        async def post(self, url, **k):
            raise exc

    kernel_door.note_actor(ANN)
    with pytest.raises(type(exc)):
        await home_control.send("http://bridge.invalid", home_control.DEVICE, {"entity_id": "light.kitchen_lamp", "action": "turn_on"},
                                client=Client())
    assert reports == told


@pytest.mark.asyncio
@pytest.mark.parametrize("fault, told", [("ReadTimeout", []), ("WriteTimeout", []), ("ReadError", []), ("WriteError", []),
                                         ("RemoteProtocolError", []), ("ConnectError", [(1, "failed")]),
                                         ("ConnectTimeout", [(1, "failed")]), ("PoolTimeout", [(1, "failed")])])
async def test_a_music_command_that_may_have_been_taken_is_never_reported_failed(door, monkeypatch, fault, told):
    """A command to the music engine that timed out after it left may already be playing: it is left unreported (the kernel
    closes an ask it was never told about ``uncertain``), as a house command is. One that never connected is ``failed``.
    BY PHASE, not by kind: any error after the request left (a timeout OR a dropped connection while writing it or reading
    the reply, or a malformed reply) is left unreported; only an error before anything was sent is ``failed``. (Review of
    #2703.) Control run: with ``action_doors.may_have_landed`` answering False the five after-send cases report ``failed``."""
    import httpx

    import music_service

    _, reports = _scripted_kernel(monkeypatch)

    class Client:
        def __init__(self, *a, **k):
            pass

        async def __aenter__(self):
            return self

        async def __aexit__(self, *a):
            return False

        async def post(self, url, **k):
            raise getattr(httpx, fault)("x")

    monkeypatch.setattr(music_service.httpx, "AsyncClient", Client)
    kernel_door.note_actor(ANN)
    assert await music_service._ma_response("player_queues/play_media", queue_id="queue-1", media="track-1") is None
    assert reports == told


def test_two_level_changes_made_together_both_land(tmp_path, monkeypatch):
    """Two changes for different children started together: each reads, edits and replaces the whole file, so without one
    lock across those steps the later one drops the other's level. Control run: with ``_guard`` not taken in
    ``home_level._change`` one of the two levels is missing."""
    import threading

    where = tmp_path / home_level.FILE
    monkeypatch.delenv("ZOE_OS_HOME", raising=False)           # the door off: this is about the file alone
    real_read, gate = home_level._read_strict, threading.Barrier(2, timeout=5)
    reached = []

    def read(path):                                             # the WRITER's read (``_change`` calls ``_read_strict``)
        out = real_read(path)
        reached.append(1)
        with contextlib.suppress(threading.BrokenBarrierError):
            gate.wait(timeout=0.5)                              # unlocked, both writers would be here with the same file
        return out

    monkeypatch.setattr(home_level, "_read_strict", read)
    done = []

    def change(child, level):
        done.append(asyncio.run(home_level.set_level(ANN, child, level, where=where)))

    threads = [threading.Thread(target=change, args=a) for a in (("member-kip", "comfort"), ("member-kop", "none"))]
    for t in threads:
        t.start()
    for t in threads:
        t.join(timeout=10)
    monkeypatch.setattr(home_level, "_read_strict", real_read)
    assert len(reached) == 2, "the test's hold point was never reached: it would prove nothing"
    assert len(done) == 2 and set(home_level.read(where)) == {"member-kip", "member-kop"}


def test_the_levels_file_is_never_the_live_one_in_a_test(tmp_path):
    """``home_level.path()`` is ``os_shadow.state_dir()`` and nothing else, so the suite's own guard covers it: conftest gives
    every test an empty state dir of its own and fails a test that leaves the client on a real one. ``delete_user`` (called by
    many tests) reaches ``home_level.forget_user``, so this pins that the path can never be the live install's. (The guard's
    own negative controls are in ``test_os_shadow_test_isolation.py``.) Control run: with ``home_level.path`` building its own
    path from the home directory this fails."""
    assert home_level.path() == tmp_path / "os-shadow" / home_level.FILE
    assert home_level.path().parent == os_shadow.state_dir()
    src = (SVC / "home_level.py").read_text("utf-8")
    assert "Path.home()" not in src and "expanduser" not in src and src.count("os_shadow.state_dir()") == 1


@pytest.mark.asyncio
async def test_a_forgotten_members_level_is_removed_and_the_file_work_is_off_the_loop(tmp_path, monkeypatch):
    """The levels file holds a child's member id and level: forgetting (or deleting) the member removes their entry, under
    the same lock a change takes, and leaves everyone else's. ``delete_user`` calls it and fails closed on it. The lock, the
    reads and the fsync run in a thread, and NO filesystem call at all is made on the event loop (the existence check
    included). Control runs: with ``home_level.forget_user`` returning 0 without changing the file the forgotten entry is still
    there; with ``set_level`` calling ``_change`` directly the recorded thread is the loop's own; with ``forget_user`` checking
    ``where.exists()`` before it hands over, ``exists`` is recorded on the loop."""
    import threading

    where = tmp_path / home_level.FILE
    monkeypatch.delenv("ZOE_OS_HOME", raising=False)
    ran_in = []
    real = home_level._change

    def change(*a):
        ran_in.append(threading.current_thread() is threading.main_thread())
        return real(*a)

    monkeypatch.setattr(home_level, "_change", change)
    on_loop, watching = [], []                                  # ``watching``: only while a home_level call is awaited
    loop_thread = threading.current_thread()

    async def watched(pending):
        watching.append(1)
        try:
            return await pending
        finally:
            del watching[:]

    for name in ("exists", "read_text", "open", "stat"):          # ANY filesystem call on the loop's own thread is recorded
        real_fs = getattr(home_level.Path, name)

        def spy(self, *a, _real=real_fs, _name=name, **k):
            if watching and threading.current_thread() is loop_thread and str(self).startswith(str(tmp_path)):
                on_loop.append(_name)
            return _real(self, *a, **k)

        monkeypatch.setattr(home_level.Path, name, spy)
    await watched(home_level.set_level(ANN, "member-kip", "comfort", where=where))
    await watched(home_level.set_level(ANN, "member-kop", "lights", where=where))
    assert await watched(home_level.forget_user("member-kip", where=where)) == 1
    assert home_level.read(where) == {"member-kop": "lights"} and "member-kip" not in where.read_text("utf-8")
    assert await watched(home_level.forget_user("member-kip", where=where)) == 0                 # already gone: nothing to do
    assert await watched(home_level.forget_user("member-kip", where=tmp_path / "none.json")) == 0  # no file: nothing made
    assert not (tmp_path / "none.json").exists() and not (tmp_path / "none.json.lock").exists()
    assert ran_in and not any(ran_in), "the lock and the file work ran on the event loop"
    assert on_loop == [], on_loop
    src = (SVC / "memory_service.py").read_text("utf-8")
    step = src[src.index("import home_level"):][:400]
    assert "await home_level.forget_user(user_id)" in step and "raise MemoryServiceError" in step      # fail closed


@pytest.mark.asyncio
async def test_a_forget_that_lands_while_a_level_is_being_set_is_never_undone(tmp_path, monkeypatch):
    """A level change asks the kernel and waits. A forget of that child which lands during the wait removes their entry; when
    the change resumes it must NOT put the entry back. Refused (``home_level.Forgotten``), nothing recreated, and the kernel is
    told the change ``failed``. Control run: with the count re-check dropped from ``_change`` the forgotten child's id and
    level are back in the file."""
    where = tmp_path / home_level.FILE
    monkeypatch.delenv("ZOE_OS_HOME", raising=False)
    await home_level.set_level(ANN, "member-kip", "lights", where=where)
    await home_level.set_level(ANN, "member-kop", "lights", where=where)
    monkeypatch.setenv("ZOE_OS_HOME", "kernel")
    reports = []

    async def ask_door(area, verb, person, **ids):                # the kernel answers "allow" only after the forget has landed
        assert await home_level.forget_user("member-kip", where=where) == 1
        return ("allow", "-", 1, {})

    monkeypatch.setattr(os_shadow, "ask_door", ask_door)
    monkeypatch.setattr(os_shadow, "report_door", lambda area, ask, outcome, stamps=None: reports.append((ask, outcome)))
    with pytest.raises(home_level.Forgotten):
        await home_level.set_level(ANN, "member-kip", "most", where=where)
    assert home_level.read(where) == {"member-kop": "lights"} and "member-kip" not in where.read_text("utf-8")
    assert reports == [(1, "failed")]


@pytest.mark.parametrize("file_first", [True, False])
@pytest.mark.asyncio
async def test_a_cancelled_level_change_cannot_write_after_a_forget(tmp_path, monkeypatch, file_first):
    """A level change is CANCELLED while its file work is still in its thread (not yet at the lock). The thread cannot be
    stopped and nothing waits for it: the forget runs at once, and when the late worker reaches the lock it finds the child's
    forget count moved and writes nothing, with or without a levels file beforehand. The order is made where the write
    happens, so it does not depend on any task surviving. Control run: with the count re-check dropped from ``_change`` the
    late worker writes the forgotten child's entry."""
    import threading

    where = tmp_path / home_level.FILE
    monkeypatch.delenv("ZOE_OS_HOME", raising=False)
    if file_first:
        await home_level.set_level(ANN, "member-kop", "lights", where=where)
    real, entered, go, ended, calls = home_level._change, threading.Event(), threading.Event(), threading.Event(), []

    def change(*a):
        calls.append(a[2])
        if len(calls) > 1:
            return real(*a)
        entered.set()                                             # the level change's worker: held before it reaches the lock
        go.wait(timeout=5)
        try:
            return real(*a)
        finally:
            ended.set()

    monkeypatch.setattr(home_level, "_change", change)
    setting = asyncio.create_task(home_level.set_level(ANN, "member-kip", "most", where=where))
    assert await asyncio.to_thread(entered.wait, 5)
    setting.cancel()
    with pytest.raises(asyncio.CancelledError):
        await setting                                             # the caller is gone at once; its thread is still held
    assert await asyncio.wait_for(home_level.forget_user("member-kip", where=where), 2) == 0     # the forget does not wait
    go.set()
    assert await asyncio.to_thread(ended.wait, 5)                 # the late worker has now been to the lock
    assert "member-kip" not in home_level.read(where) and (not where.exists() or "member-kip" not in where.read_text("utf-8"))
    assert home_level.read(where) == ({"member-kop": "lights"} if file_first else {})
    assert await home_level.set_level(ANN, "member-kip", "comfort", where=where) == "comfort"      # a change begun AFTER it is ordinary
    assert home_level.read(where)["member-kip"] == "comfort"


def test_a_pipe_at_the_levels_path_is_refused_at_once_by_every_reader_and_writer(tmp_path):
    """A pipe put where the file should be would hold a plain read for ever, and ``delete_user`` always reaches the forget
    (with home control off too). Every open here is non-blocking and checks the open file is a plain one: the forget RAISES
    (the member delete fails closed), a change is refused, and showing states nothing, each at once. Control run: with
    ``O_NONBLOCK`` dropped from ``home_level._text`` none of these return (the test's own timer fails it)."""
    import threading

    where = tmp_path / home_level.FILE
    os.mkfifo(where, 0o600)
    out = {}

    def all_three():
        for name, call in (("forget", lambda: asyncio.run(home_level.forget_user("member-kip", where=where))),
                           ("set", lambda: asyncio.run(home_level.set_level(ANN, "member-kip", "most", where=where))),
                           ("show", lambda: home_level.read(where))):
            try:
                out[name] = call()
            except Exception as exc:  # noqa: BLE001
                out[name] = type(exc).__name__

    t = threading.Thread(target=all_three, daemon=True)
    t.start()
    t.join(timeout=5)
    if t.is_alive():                                              # held in an open: let it go, then fail
        fd = os.open(where, os.O_WRONLY | os.O_NONBLOCK)
        os.close(fd)
        t.join(timeout=5)
        raise AssertionError("a pipe at the levels path held a reader or a writer")
    assert out == {"forget": "ValueError", "set": "ValueError", "show": {}}
    assert stat_is_fifo(where)                                    # nothing replaced it


def stat_is_fifo(where) -> bool:
    import stat as _stat

    return _stat.S_ISFIFO(os.stat(where).st_mode)


def test_a_change_is_refused_at_the_lock_when_the_member_was_forgotten_since_it_began(tmp_path):
    """The re-check itself, with no task involved: the count a change saw when it began is compared under the lock; a forget
    in between (file or no file) moves it. Control run: with ``!= seen`` made ``is None`` in ``_change`` the stale change
    writes."""
    where = tmp_path / home_level.FILE
    seen = home_level._erased.get("member-zed", 0)
    assert home_level._change(where, "member-zed", home_level._GONE) is False          # no file: nothing made, the count moves
    assert not where.exists() and home_level._erased["member-zed"] == seen + 1
    with pytest.raises(home_level.Forgotten):
        home_level._change(where, "member-zed", "most", seen)
    assert not where.exists()
    assert home_level._change(where, "member-zed", "lights", seen + 1) is True and home_level.read(where) == {"member-zed": "lights"}


def test_nothing_else_in_the_repo_writes_the_levels_file():
    """REPO-WIDE (the pin above reads ``home_level.py`` alone): across the service, the lab kernel, the scripts and the tools,
    the levels file is named only by its one writer (``home_level.py``), the kernel's reader and the daemon that hands it the
    path, the forget table and the flag's note; ``home_level`` is used outside itself only for ``forget_user`` by
    ``memory_service``; the reader never opens anything for writing, and the daemon only hands the path to the reader. Control
    (planted below): a script that writes the file, and a module that calls ``set_level``, are both seen."""
    root = SVC.parents[1]
    named = {"services/zoe-data/home_level.py", "labs/zoe-os/zoe_os/home_door.py", "labs/zoe-os/shadow_daemon.py",
             "services/zoe-data/forget_reach.py", "services/zoe-data/flag_registry.py", "services/zoe-data/memory_service.py"}
    skip = {"tests", "node_modules", "__pycache__", "dist", ".git"}

    def offends(rel: str, text: str) -> list:
        out = []
        mentions = "home-levels.json" in text or "LEVELS_FILE" in text or re.search(r"\bhome_level\b", text)
        if mentions and rel not in named:
            out.append("names the levels file")
        if rel != "services/zoe-data/home_level.py":
            if re.search(r"home_level\.(?!forget_user\b|FILE\b)[A-Za-z_]+\s*\(", text):
                out.append("calls into home_level beyond forget_user")
            if rel == "labs/zoe-os/zoe_os/home_door.py" and re.search(
                    r"O_WRONLY|O_RDWR|O_CREAT|os\.replace|os\.rename|os\.unlink|write_text|write_bytes|open\([^)]*['\"][wa+]", text):
                out.append("the reader's side can write")
            if rel == "labs/zoe-os/shadow_daemon.py" and any(
                    "LEVELS_FILE" in line and "file_levels(" not in line for line in text.splitlines()):
                out.append("the daemon uses the path for more than the reader")
        return out

    seen = 0
    for top in ("services", "labs", "scripts", "tools"):
        for path in sorted((root / top).rglob("*")):
            if path.suffix not in (".py", ".sh") or skip.intersection(path.relative_to(root).parts):
                continue
            rel = path.relative_to(root).as_posix()
            assert offends(rel, path.read_text("utf-8", errors="replace")) == [], rel
            seen += rel in named
    assert seen == len(named)                                       # every file the rule names was read
    assert offends("scripts/x.py", "open('home-levels.json', 'w')") == ["names the levels file"]
    assert offends("services/zoe-data/y.py", "import home_level\nawait home_level.set_level(a, c, 'most')\n") == \
        ["names the levels file", "calls into home_level beyond forget_user"]
    assert offends("labs/zoe-os/zoe_os/home_door.py", "LEVELS_FILE = 'x'\nos.replace(a, b)\n") == ["the reader's side can write"]


@pytest.mark.parametrize("file_first", [True, False])
@pytest.mark.asyncio
async def test_a_forget_also_removes_an_orphaned_temp_copy_of_the_levels(tmp_path, monkeypatch, file_first):
    """The file is replaced through a temp file beside it. A process that died between writing that temp file and renaming it
    leaves a copy holding children's ids and levels that nothing reads again. A forget removes every such leftover, with or
    without a levels file, so the forgotten child's id is in NO file in the directory; a later change sweeps them too.
    Control run: with ``_sweep`` not called from the forget in ``_change`` the orphan still names the child."""
    where = tmp_path / home_level.FILE
    monkeypatch.delenv("ZOE_OS_HOME", raising=False)
    if file_first:
        await home_level.set_level(ANN, "member-kip", "comfort", where=where)
        await home_level.set_level(ANN, "member-kop", "lights", where=where)
    orphan = tmp_path / (home_level._TMP + "died00")
    orphan.write_text(json.dumps({"levels": {"member-kip": "most", "member-kop": "lights"}}), encoding="utf-8")
    assert await home_level.forget_user("member-kip", where=where) == (1 if file_first else 0)
    left = {p.name: p.read_text("utf-8") for p in tmp_path.iterdir() if p.is_file()}
    assert not orphan.exists() and not any("member-kip" in text for text in left.values()), sorted(left)
    assert home_level.read(where) == ({"member-kop": "lights"} if file_first else {})
    orphan.write_text("{}", encoding="utf-8")                     # and a change leaves no stale temp behind either
    await home_level.set_level(ANN, "member-kop", "comfort", where=where)
    assert [p.name for p in tmp_path.iterdir() if p.name.startswith(home_level._TMP)] == []


def test_the_levels_file_has_one_writer_and_the_command_line_is_not_it(tmp_path, capsys):
    """zoe-data is the file's only writer, through ``set_level`` and ``forget_user``, each under the member's erase gate: that
    order (one lock and a forget count) lives in one process, so a second process writing the file could put a forgotten
    child's entry back. The command line
    shows; it refuses to set. No trace of a forgotten member is kept in the file. Structure: ``_write`` is called only by
    ``_change``; ``_change`` is named only in those two functions and does everything under the one lock; ``main`` reaches
    neither. Control (planted below): a third caller of ``_change`` is seen."""
    where = tmp_path / "os-shadow" / home_level.FILE
    where.parent.mkdir(parents=True)
    where.write_text(json.dumps({"levels": {"member-kop": "lights"}}), encoding="utf-8")
    before = where.read_bytes()
    assert home_level.main(["--by", ANN, "member-kip=most"]) == 2 and "only shows" in capsys.readouterr().err
    assert where.read_bytes() == before and not where.with_name(where.name + ".lock").exists()
    assert home_level.main(["--show"]) == 0 and "member-kop" in capsys.readouterr().out
    src = (SVC / "home_level.py").read_text("utf-8")
    assert "forgotten" not in json.dumps(sorted(json.loads(before))) and "hashlib" not in src and "time.time()" not in src

    def users(text: str, name: str) -> list:
        tree = ast.parse(text)
        return sorted({fn.name for fn in ast.walk(tree) if isinstance(fn, (ast.FunctionDef, ast.AsyncFunctionDef))
                       for n in ast.walk(fn) if isinstance(n, ast.Name) and n.id == name and isinstance(n.ctx, ast.Load)})

    assert users(src, "_write") == ["_change"] and users(src, "_change") == ["forget_user", "set_level"]
    change = next(n for n in ast.walk(ast.parse(src)) if isinstance(n, ast.FunctionDef) and n.name == "_change")
    body = [n for n in change.body if not (isinstance(n, ast.Expr) and isinstance(getattr(n, "value", None), ast.Constant))]
    assert len(body) == 1 and isinstance(body[0], ast.With) and getattr(body[0].items[0].context_expr, "id", "") == "_guard", \
        "everything _change does is under the one lock"
    assert "fcntl" not in src and "shield" not in src            # no file lock between processes, no wait on a task
    assert users(src + "\ndef other(w):\n    return _change(w, 'm', 'most')\n", "_change") == ["forget_user", "other", "set_level"]


@pytest.mark.parametrize("damage", ["corrupt", "wrong_shape", "unreadable"])
@pytest.mark.asyncio
async def test_a_levels_file_that_cannot_be_read_is_never_taken_for_an_empty_one(tmp_path, monkeypatch, damage):
    """A writer that read "could not read" as "nothing stated" would (a forget) report the member's entry gone while it is
    still on disk, or (a change) replace everyone's levels with a fresh file. Both now RAISE and leave the file as it was:
    ``delete_user`` fails closed on the forget, and a change is refused. A missing file is still simply empty. Control run:
    with ``_change`` reading through the lenient ``read`` the forget returns 0 and the change overwrites the file."""
    where = tmp_path / home_level.FILE
    monkeypatch.delenv("ZOE_OS_HOME", raising=False)
    await home_level.set_level(ANN, "member-kip", "comfort", where=where)
    await home_level.set_level(ANN, "member-kop", "lights", where=where)
    good = where.read_bytes()
    if damage == "unreadable":
        real = os.open

        def cannot(p, flags, *a, **k):                             # the levels file itself cannot be opened for reading
            if str(p) == str(where) and not flags & (os.O_WRONLY | os.O_RDWR):
                raise PermissionError("not now")
            return real(p, flags, *a, **k)

        monkeypatch.setattr(home_level.os, "open", cannot)
    else:
        where.write_text("{not json" if damage == "corrupt" else json.dumps({"levels": ["member-kip"]}), encoding="utf-8")
    before = where.read_bytes()
    with pytest.raises((OSError, ValueError, AttributeError)):
        await home_level.forget_user("member-kip", where=where)
    with pytest.raises((OSError, ValueError, AttributeError)):
        await home_level.set_level(ANN, "member-new", "lights", where=where)
    assert where.read_bytes() == before and (damage != "unreadable" or before == good)
    assert await home_level.forget_user("member-kip", where=tmp_path / "absent.json") == 0      # no file: nothing to remove


@pytest.mark.parametrize("speaker, person, panel", [("member-kip", "member-kip", False), (ANN, ANN, False), (None, "", True)])
@pytest.mark.asyncio
async def test_a_voice_turn_asks_as_the_speaker_the_server_identified_not_as_the_shared_panel(door, monkeypatch, speaker, person, panel):
    """A panel's voice turn enters as the shared panel (nobody identified). Once the server has said who is speaking the home
    door must ask as THAT member, with the turn's original erase stamps: the kernel then applies a child's level to a child
    (``labs/zoe-os`` decides: a child above their level is refused ``adults_only``, an adult is allowed). Asked as the panel,
    a recognised child had the panel's reach. A turn nobody was identified in is still the panel's. Control run: with
    ``rebind_actor`` dropped from ``voice_command`` the source pin below fails; with ``rebind_actor`` keeping the old actor
    the ask is the panel's for a child."""
    import home_control

    asks = []

    async def ask_door(area, verb, who, **ids):
        asks.append((who, ids.get("panel"), ids.get("stamps_at")))
        return ("allow", "-", len(asks), {})

    monkeypatch.setattr(os_shadow, "ask_door", ask_door)
    monkeypatch.setattr(os_shadow, "report_door", lambda *a, **k: None)
    kernel_door.note_actor("guest")                               # how a device-token voice turn enters
    began = kernel_door.acting()[1]
    if speaker:
        kernel_door.rebind_actor(speaker)                         # the server identified the speaker
    assert kernel_door.acting() == (speaker or "guest", began) and kernel_door.acting()[1] is began

    class Client:
        async def post(self, url, **k):
            return type("R", (), {"status_code": 200})()

    await home_control.send("http://bridge.invalid", home_control.DEVICE, {"entity_id": "switch.heater", "action": "turn_on"},
                            client=Client())
    assert asks == [(person, panel, began)]
    src = (SVC / "routers" / "voice_tts.py").read_text("utf-8")
    at = src.index("_kernel_door.rebind_actor(_scope_identity_user)")
    assert src.rindex("_scope_identity_user, _has_scope_identity, effective_user = None, False", 0, at) < at     # after the last word on who it is
    assert at < src.index("_note_voice_speaker(panel_id, _scope_identity_user", at)                                # and before the turn is acted on


@pytest.mark.asyncio
async def test_a_command_the_house_or_the_music_engine_did_not_take_is_reported_failed(door):
    """Control run: with ``after`` always reporting ``done`` both of these say ``done``."""
    def refuses(w):
        w.ha_post = (500, {"message": "no"})

    import music_service

    log: list = []
    with pytest.raises(Exception):
        await _run("home_screen_turn_on", log, setup=refuses)
    w = scenarios.World(log)
    w.ma_status = 500
    kernel_door.note_actor(ANN)
    assert await music_service._ma_ok("player_queues/next", queue_id="ply0001") is False
    assert [r["outcome"] for r in _wait(door, "door_report", 2)] == ["failed", "failed"]


# ---- the verbs --------------------------------------------------------------------------------------------------------------------------
def test_every_command_maps_to_a_closed_verb_and_reads_map_to_none():
    """Control run: with ``players/cmd/volume_set`` mapped to ``music.louder`` (asked first) the quiet assertion fails."""
    music = os_shadow.AREAS["music"].verbs
    for command, verb in action_doors._MUSIC_EXACT.items():
        assert verb in music and action_doors.music_verb(command, {}) == verb
    assert action_doors.music_verb("players/cmd/volume_mute", {"muted": True}) == "music.stop"
    assert action_doors.music_verb("players/cmd/volume_mute", {"muted": False}) == "music.louder"
    assert action_doors.music_verb("players/cmd/some_new_thing", {}) == "music.play"            # an unknown command is still asked
    for read in ("players/all", "player_queues/all", "player_queues/items", "music/search", "music/item_by_uri", "config/providers",
                 "music/recently_played_items", "providers"):
        assert action_doors.music_verb(read, {}) is None, read
    assert {action_doors.music_verb(c, {}) for c in ("player_queues/pause", "player_queues/stop", "players/cmd/volume_down",
                                                     "players/cmd/volume_set")} == set(action_doors.MUSIC_QUIET)
    home = os_shadow.AREAS["home"].verbs
    seen = set()
    for domain in (*action_doors._CLASS_OF, "vacuum"):
        for action in (*action_doors._ACT_OF, "toggle", "set_temperature"):
            verb, entity = action_doors.home_verb("/devices/control", {"entity_id": f"{domain}.thing", "action": action})
            named = action_doors._CLASS_OF.get(domain) == "scene"          # a person's words: the closed code, never the id
            assert verb in home and entity == (f"{domain}.any" if named else f"{domain}.thing")
            seen.add(verb)
    assert action_doors.home_verb("/scenes/activate", {"scene_id": "scene.movie_time"}) == ("scene.on", "scene.any")
    assert {"light.off", "media.off"} == set(action_doors.HOME_QUIET) <= seen
    assert [v for v in sorted(seen) if action_doors.home_secure(v)] == ["cover.off", "cover.on", "cover.open", "cover.set", "lock.off",
                                                                         "lock.on", "lock.open", "lock.set"]
    assert not action_doors.home_secure("lock.close") and not action_doors.home_secure("cover.close")


# ---- a child's level ------------------------------------------------------------------------------------------------------------------
@pytest.mark.asyncio
async def test_a_level_is_set_only_through_the_ask_and_never_while_the_kernel_cannot_be_asked(door, tmp_path, monkeypatch):
    """Control run: with ``not_checked`` treated as allowed in ``home_level.set_level`` the level is written with the kernel gone."""
    where = tmp_path / home_level.FILE
    assert await home_level.set_level(ANN, "member-kip", "comfort", where=where) == "comfort"
    assert await home_level.set_level(ANN, "member-kop", "light,switch,light", where=where) == ["light", "switch"]
    assert home_level.read(where) == {"member-kip": "comfort", "member-kop": ["light", "switch"]} and os.stat(where).st_mode & 0o777 == 0o600
    (ask, _) = _wait(door, "door_ask", 2)
    assert (ask["area"], ask["verb"], ask["person"], ask["owner"]) == ("home", "level.set", ANN, "member-kip") and "target" not in ask
    assert [r["outcome"] for r in _wait(door, "door_report", 2)] == ["done", "done"]
    for bad in ("everything", "light,rocket", ""):
        with pytest.raises(home_level.LevelError):
            await home_level.set_level(ANN, "member-kip", bad, where=where)
    for kernel, reason in (("refuse:adults_only", "adults_only"), ("close", "unavailable")):
        door.door = kernel
        with pytest.raises(action_doors.HomeRefused) as exc:
            await home_level.set_level("member-kip", "member-kip", "most", where=where)
        assert exc.value.reason == reason
    assert home_level.read(where)["member-kip"] == "comfort"
    monkeypatch.setenv("ZOE_OS_HOME", "off")                    # door off: written as the roster tool writes its own
    assert await home_level.set_level(ANN, "member-kip", "none", where=where) == "none" and home_level.read(where)["member-kip"] == "none"


# ---- structure --------------------------------------------------------------------------------------------------------------------
def test_each_sender_asks_before_it_sends():
    """In the two senders the door's ``before`` comes before the POST and ``after`` follows it (a POST inside the door-off
    branch, ``if not os_shadow.area_on(...)``, is main's send and is not the door's). Control run: with ``before`` moved after
    the POST in ``home_control.send`` this fails; control ``sender_ast_off_branch_exclusion_is_narrow`` (the door-off branch
    written ``if os_shadow.area_on("home") is False:``) fails it too: only a ``not area_on`` branch is set aside."""
    for module, fn_name in (("home_control.py", "send"), ("music_service.py", "_ma_response")):
        tree = ast.parse((SVC / module).read_text("utf-8"))
        fn = next(n for n in ast.walk(tree) if isinstance(n, ast.AsyncFunctionDef) and n.name == fn_name)
        calls = [(n.lineno, getattr(n.func, "attr", "")) for n in ast.walk(fn) if isinstance(n, ast.Call)]
        off = {n.lineno for i in ast.walk(fn) if isinstance(i, ast.If) and isinstance(i.test, ast.UnaryOp)
               and isinstance(i.test.op, ast.Not) and "os_shadow.area_on(" in ast.unparse(i.test)
               for b in i.body for n in ast.walk(b) if isinstance(n, ast.Call)}
        before = [ln for ln, name in calls if name == "before"]
        posts = [ln for ln, name in calls if name == "post" and ln not in off]
        after = [ln for ln, name in calls if name == "after"]
        assert len(before) == 1 and posts and before[0] < min(posts) and after and max(after) > min(posts), module


SENDERS = {("home_control.py", "send"), ("music_service.py", "_ma_response")}
NOTERS = {"note_actor", "_note_actor"}
_SETUP = "music provider sign-in / set-up: it reaches Music Assistant only with config and provider commands (no action verb)"
_READ = "a read: it asks Music Assistant which speakers there are and sends no command"
_AUTO = "automatic: nobody is acting (started by the service itself, not by a request)"
_INHERITS = "run as a task of a turn that has already noted its actor: a task copies its spawner's context, the actor with it"
_ROOM = "the LiveKit room agent: each room turn notes its own speaker (``_run_pipeline``, ``_run_text_pipeline``)"
#: entry points (routes, websocket handlers, spawned tasks) from which a sender is reachable but that note NO actor: each with why
NOTES_NOBODY = {
    ("routers/handoff.py", "handoff_start"): _SETUP,
    **{("routers/music_setup.py", fn): _SETUP for fn in ("browser_start", "oauth_start", "setup_form", "setup_save")},
    ("music_oauth.py", "_run_and_report"): _SETUP,
    ("ytmusic_signin.py", "_run_watcher"): _SETUP,
    ("ytmusic_signin.py", "refresh_now"): _AUTO,
    ("music_history.py", "observe_once"): _AUTO,
    ("routers/panel_config.py", "put_panel_config"): _READ,
    ("brain_dispatch.py", "brain_oneshot"): _INHERITS,                     # the chat stream's own brain call
    ("pi_intent_lab.py", "_execute_safe_fulfillment_intent"): _INHERITS,     # the lab route's (its dependency notes the operator)
    ("routers/voice_tts.py", "get_livekit_token"): _ROOM,
    **{("routers/voice_livekit.py", fn): _ROOM for fn in ("_agent_loop", "_collect_audio_stream", "_smart_turn_check",
                                                          "ensure_livekit_started")},
}


@pytest.fixture(scope="module")
def code():
    import actor_reach

    return actor_reach.Code(SVC)


def _unnoted(code) -> dict:
    """Every entry point from which a sender is reachable and that notes nobody: ``{entry point: 'route' | 'task'}``. An entry
    point NOTES when its own body (or a function it calls whose own body does) calls ``note_actor`` / ``_note_actor``, or one of
    its ``Depends(...)`` (any depth) does."""
    reach = code.reaching(SENDERS)
    direct = {k for k in code.edges if code.calls(k, NOTERS)}

    def notes(key) -> bool:
        return key in direct or bool(code.edges.get(key, set()) & direct)

    routes, tasks = code.routes(), code.spawned()
    out = {}
    for key in sorted((set(routes) | set(tasks)) & reach):
        deps = set(routes.get(key, ()))
        deps |= {d2 for d in list(deps) for d2 in code.dependencies(d)}
        if not (notes(key) or any(notes(d) for d in deps)):
            out[key] = "route" if key in routes else "task"
    return out


def test_every_entry_point_that_can_reach_a_sender_notes_who_is_acting(code):
    """The ENTRY POINTS ARE DERIVED FROM THE CODE (``tests/actor_reach.py``): the call graph, by import resolution, walked back
    from the two senders to every route, websocket handler and spawned task it reaches. Each must note who is acting (itself, a
    function it calls, or a dependency of it), or be listed in ``NOTES_NOBODY`` with why it acts for nobody. A command sent with
    nobody noted is AUTOMATIC: not asked, not told, so a child's level and the opening rule would not apply to it.
    Controls run: with the actor note removed from the typed Skybridge route (``routers/skybridge.py``) this fails naming
    ``resolve_skybridge_command`` (it is how review #2703 found the hole the old fixed list of snippets missed); with it removed
    from the LiveKit room turn (``_run_pipeline``) it fails naming that; with ``_note_actor`` dropped from
    ``panel_principal.record_turn_home_control`` it fails naming the chat and voice routes."""
    found = set(_unnoted(code))
    assert found == set(NOTES_NOBODY), {
        "reaches a sender, notes nobody, not listed": sorted(found - set(NOTES_NOBODY)),
        "listed, but notes an actor now or no longer reaches a sender": sorted(set(NOTES_NOBODY) - found)}
    for key, why in NOTES_NOBODY.items():
        assert isinstance(why, str) and len(why) > 30, key


def test_the_graph_reaches_the_entry_points_it_must(code):
    """The derivation has something to bite on: the routes every review has named are among the entry points it finds, and
    they note an actor. Control run: with the module-attribute edges (``m.fn``) dropped from ``actor_reach.Code._named`` the
    panel's control route is no longer found."""
    reach = code.reaching(SENDERS)
    routes = code.routes()
    for key in (("routers/skybridge.py", "resolve_skybridge_command"), ("routers/ha_control.py", "ha_control"),
                ("routers/chat.py", "chat"), ("routers/voice_tts.py", "voice_command"), ("routers/music.py", "music_play"),
                ("routers/system.py", "intent_dispatch"), ("routers/system.py", "a2a_task_stream"),
                ("routers/ui_actions.py", "confirm_action_form"), ("routers/proactive.py", "accept_pending_suggestion")):
        assert key in routes and key in reach, key
    assert len(routes) > 300 and len(reach) > 100


def test_the_kernel_classes_an_entity_id_exactly_as_the_sender_does():
    """The kernel reads the class off the target id's domain itself (``home_door.DOMAINS``) and refuses a verb that names
    another class; the sender builds its verb from ``action_doors._CLASS_OF``. The two tables must be the same table, or a
    command the sender classes one way is refused for everyone but an adult. Read from the lab's source (zoe-data never
    imports it); skipped when the lab is not in this tree. Control run: with ``"fan": "switch"`` dropped from
    ``action_doors._CLASS_OF`` this fails."""
    lab = SVC.parents[1] / "labs" / "zoe-os" / "zoe_os" / "home_door.py"
    if not lab.exists():
        pytest.skip("labs/zoe-os is not in this tree")
    (table,) = [n.value for n in ast.parse(lab.read_text("utf-8")).body
                if isinstance(n, ast.Assign) and getattr(n.targets[0], "id", "") == "DOMAINS"]
    assert ast.literal_eval(table) == action_doors._CLASS_OF
