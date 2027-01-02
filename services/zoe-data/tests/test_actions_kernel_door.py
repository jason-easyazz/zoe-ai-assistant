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
    _nothing_set(monkeypatch)                    # (a test that sets a device's kind or who replaces this; so does a World)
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
    "music_house_pause": ("media.off.adults", "media_player.all"),
    "music_house_volume_set": ("media.set.adults", "media_player.all"),
    "home_screen_turn_on": ("light.on.everyone", "light.kitchen_lamp"),
    "home_screen_off": ("light.off.everyone", "light.hall_lamp"),
    "home_screen_toggle_a_switch": ("other.set.adults", "switch.kettle_plug"),
    "home_screen_scene": ("scene.open", "scene.any"),          # an adult's scene Zoe cannot read: asked as one that may open
    "home_screen_open_a_cover": ("cover.open.adults", "cover.garage_door"),
    "home_screen_unlock": ("lock.open.adults", "lock.front_door"),
    "home_screen_unlock_panel_adult_voice_session": ("lock.open.adults", "lock.front_door"),
    "home_screen_lock_bare_panel": ("lock.close.adults", "lock.front_door"),
    "home_screen_close_a_cover_guest": ("cover.close.adults", "cover.garage_door"),
    "home_screen_media_pause": ("media.off.adults", "media_player.lounge"),
    "home_screen_bridge_refuses": ("light.on.everyone", "light.kitchen_lamp"),
    "home_screen_bridge_offline": ("light.on.everyone", "light.kitchen_lamp"),
    "home_spoken_turn_on": ("light.on.everyone", "light.kitchen_lamp"),
    "home_spoken_turn_off": ("light.off.everyone", "light.hall_lamp"),
    "home_spoken_brightness": ("light.on.everyone", "light.hall_lamp"),
    "home_said_turn_on": ("light.on.everyone", "light.kitchen_lamp"),
    # devices NAMED with a climate word that are not climate devices: their own kind, never "heating"
    "home_said_named_heating_pad_on": ("other.on.adults", "switch.heating_pad"),
    "home_said_named_cooling_rack_off": ("other.off.adults", "switch.cooling_rack"),
    "home_said_named_fan_light_on": ("light.on.everyone", "light.fan_light"),
    # a device whose friendly name IS a climate word: main resolves it, never the climate units
    "home_said_exactly_heating_on": ("other.on.adults", "switch.heating"),
    "home_said_exactly_heating_off": ("other.off.adults", "switch.heating"),
    "home_said_exactly_heating_switch_on": ("other.on.adults", "switch.heating"),
    "home_said_exactly_cooling_on": ("other.on.adults", "switch.cooling"),
    "home_said_exactly_air_con_on": ("other.on.adults", "switch.air_con"),
    "home_said_exactly_fan_on": ("other.on.adults", "switch.kettle_plug"),      # main's own pick for "the fan" (a switch word)
    "home_said_open_a_cover": ("cover.on.adults", "cover.garage_door"),
    "home_tool_turn_on": ("light.on.everyone", "light.kitchen_lamp"),
    "home_tool_unlock": ("lock.open.adults", "lock.front_door"),
    "home_tool_lock_guest": ("lock.close.adults", "lock.front_door"),
    "home_spoken_open_a_cover": ("cover.on.adults", "cover.garage_door"),
    "home_helper_open_a_cover": ("cover.on.adults", "cover.garage_door"),
    "home_helper_lamp_guest": ("light.on.everyone", "light.kitchen_lamp"),
    "home_tool_bridge_offline": ("light.on.everyone", "light.kitchen_lamp"),
    # scenes and scripts: read, and asked by what they DO
    "home_screen_scene_guest_lights_only": ("scene.lights.everyone", "scene.any"),
    "home_screen_scene_child_warms_the_house": ("scene.on", "scene.any"),
    "home_screen_scene_adult_opens": ("scene.open", "scene.any"),
    "home_spoken_scene_adult": ("scene.open", "scene.any"),
    "home_spoken_scene_guest_lights_only": ("scene.lights.everyone", "scene.any"),
    "home_helper_scene_adult": ("scene.open", "scene.any"),
    "home_helper_scene_child_lights_only": ("scene.lights.everyone", "scene.any"),
    "home_tool_script_adult": ("scene.open", "script.any"),
    # no target named one by one, or not a listed pair: reach unknown
    "home_screen_area_adult": ("unseen.open", "light.kitchen_lamp"),
    "home_screen_remote_send_adult": ("unseen.open", "remote.lounge"),
    "home_tool_button_adult": ("unseen.open", "button.gate"),
    "music_house_sender_play_address_adult": ("unseen.open", "media_player.lounge"),
    "home_screen_heating_child": ("heating.set.adults", "climate.hall"),
    "home_screen_plug_bare_panel": ("other.on.adults", "switch.kettle_plug"),
    "home_screen_volume_down_guest": ("media.quieter.adults", "media_player.lounge"),
    "home_screen_brightness_child": ("light.set.everyone", "light.hall_lamp"),
    "home_tool_play_child": ("media.on.adults", "media_player.lounge"),
    "music_house_sender_play_library_guest": ("media.set.adults", "media_player.lounge"),
    "music_house_sender_pause_no_turn": ("media.off.adults", "media_player.lounge"),
}


def test_with_the_doors_on_and_allowing_every_entry_point_sends_exactly_what_main_sent(door):
    """The doors add no outbound call and change no result when the kernel allows; and EACH scenario makes exactly the ask
    listed in ``ASKS`` (its verb and target, as the acting member, once) and closes it with one report, and every other
    scenario asks nothing. (A union of the verbs over the whole run was checked before, which a command mapped to the wrong
    verb passed whenever another scenario asked that verb.) Controls run: with the gate sending the command twice when allowed,
    every command scenario gains a call; ``media_pause`` read as ``set`` fails it at ``home_screen_media_pause`` and
    ``music_house_pause``; ``lights_only_never`` (``home_runnables.lights_only`` answering False for everything) fails it at
    ``home_screen_scene_guest_lights_only``; ``adult_scene_read_at_the_door`` (an adult's scene read to classify it) adds a
    ``GET /definitions`` main never sent, at ``home_screen_scene``. (The kernel here allows whatever it is asked: WHO may do each verb is the real
    kernel's, ``test_os_shadow_contract.py`` and ``labs/zoe-os/tests/test_music_home_door.py``.)"""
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
    for name in ("home_command", "home_secure", "before_home", "music_verb", "before", "after"):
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


async def _main_send(base_url, path, body, *, timeout=None, client=None, **who):
    """Main's ``home_control.send`` (and actions-2's), verbatim: the outbound call a flag-off command must make. (``who``: the
    caller and lane each sender now hands the one adults-only check in ``send``; main's sender made that check itself.)"""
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
    exactly main's call. Control run (``home_door_work_before_the_flag``): ``action_doors.before_home`` (and with it the
    classification) moved ahead of the flag check in ``home_control.send`` fails this with ``before_home`` counted."""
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
                                              ("home_screen_off", "house", "light.off.everyone"),
                                              ("home_screen_media_pause", "house", "media.off.adults")])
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
KID_AT_NONE = "member-kip"                        # a child the (scripted) kernel refuses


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
async def test_turning_a_speaker_down_is_asked_first_and_a_refusal_reaches_no_sender(door, sender, entity):
    """``volume_down`` was once mapped to ``off``, so it was ``media.off``: QUIET, sent before the kernel was asked, and someone
    the kernel refuses could turn a house speaker down. It is ``media.quieter``: in the restricted table, but asked first,
    as the child, and the refusal is final: nothing reaches the bridge and the caller says the kernel's sentence.
    Named control, in the test: the same child pausing the same speaker (``media_pause``: a media player OFF, quiet by the
    contract) is still sent first and only told. Control run (the old mapping): ``"volume_down": "off"`` put back in ``action_doors._ACT_OF`` ->
    the command is sent for every entry point, before the kernel is even told (``media.off``, afterwards)."""
    door.door = "refuse:adults_only"
    log: list = []
    told = await _turn_down_through(sender, log)
    assert _sent(log, "house") == [] and told == action_doors.HomeRefused("adults_only").line(), (sender, told)
    asks = _wait(door, "door_ask", 1)
    assert [(a["area"], a["verb"], a["person"], a["target"]) for a in asks] == [("home", "media.quieter.adults", KID_AT_NONE, entity)]
    door.calls.clear()
    log = []
    scenarios.World(log)
    kernel_door.note_actor(KID_AT_NONE)
    from routers import ha_control

    out = await ha_control.ha_control(ha_control.HAControlPayload(entity_id="media_player.lounge", action="pause"),
                                      caller={"user_id": KID_AT_NONE, "role": "user"})
    assert out["ok"] and [e[3]["action"] for e in _sent(log, "house")] == ["media_pause"]      # the control: off is sent first
    told_after = _wait(door, "door_ask", 1)
    assert [(a["verb"], a["person"]) for a in told_after] == [("media.off.adults", KID_AT_NONE)]


#: every Home Assistant domain the door has a word for (a device's kind is the household's, by default its domain's)
_DOMAINS = ("light", "switch", "input_boolean", "fan", "climate", "water_heater", "humidifier", "cover", "valve", "lock",
            "alarm_control_panel", "scene", "script", "automation", "media_player")


def _nothing_set(monkeypatch) -> None:
    """The household has said nothing about any device: every one has the kind and who of its own domain."""
    import home_devices

    async def rows(ids, db=None):
        return {}

    monkeypatch.setattr(home_devices, "_read", rows)


#: the entity id a verb is really aimed at (its kind's own domain; a switch for plug / other), for asking the rule by verb alone
_AIMED = {"light": "light.demo_lamp", "fan": "fan.demo", "plug": "switch.demo_plug", "heating": "climate.demo",
          "media": "media_player.demo", "cover": "cover.demo", "lock": "lock.demo", "other": "switch.demo_pump", "scene": "scene.any",
          "unseen": "vacuum.demo", "mixed": "light.demo_lamp", "device": "switch.demo_plug"}


def _may(verb, actor=None, level="guest"):
    return action_doors.restricted_may(verb, actor, _AIMED.get(verb.partition(".")[0]), level)


def _quiet(verb):
    return action_doors.home_quiet(verb, _AIMED.get(verb.partition(".")[0]))


def _verb(body, path="/devices/control") -> tuple:
    mp = pytest.MonkeyPatch()
    _nothing_set(mp)
    try:
        return asyncio.run(action_doors.home_command(path, body))
    finally:
        mp.undo()


#: every (domain, service) the house treats as QUIET (sent first, told afterwards): turning a light or a media player OFF
_HOME_QUIET_PAIRS = {("light", "turn_off"), ("media_player", "turn_off"),      # (a light that is for everyone: nothing is set here)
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
    for domain in (*_DOMAINS, "vacuum"):
        for action in {*action_doors._ACT_OF, *bridge}:
            verb, aimed = _verb({"entity_id": f"{domain}.thing", "action": action})
            if action_doors.home_quiet(verb, aimed):
                quiet.add((domain, action.strip().lower()))
    assert quiet == _HOME_QUIET_PAIRS
    assert _verb({"entity_id": "media_player.x", "action": "volume_down"})[0] == "media.quieter.adults"
    assert not action_doors.home_quiet(*_verb({"scene_id": "scene.movie_time"}, "/scenes/activate"))
    assert _quiet("light.off.everyone") and not _quiet("light.off.adults")      # an adults-only light is asked first
    assert _quiet("media.off.adults") and not _quiet("other.off.everyone")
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
    assert f"area=home verb=light.on.everyone decision=not_checked reason={reason}" in _lines(caplog)[0]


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
async def test_an_unlock_right_after_a_late_reply_is_asked_and_allowed_but_a_late_or_gone_kernel_still_means_no(door):
    """One slow answer used to open the 5 s circuit, so every unlock behind it was refused unasked. Fail closed is unchanged:
    the unlock whose answer came late is refused and a kernel that is gone means NO. But the very next unlock is asked on a new
    connection and, allowed, is sent. Control run: with main's ``except (KernelUnavailable, OSError)`` block in
    ``_Kernel.call`` the second unlock is refused ``unavailable`` (the circuit) and nothing is sent."""
    door.stall = {("door_ask", 1): 0.5}                  # the door's first connection answers its ask after the budget
    log: list = []
    with pytest.raises(action_doors.HomeRefused) as exc:
        await _run("home_screen_unlock", log)
    assert exc.value.reason == "unavailable" and _sent(log, "house") == []
    log = []
    assert (await _run("home_screen_unlock", log))["ok"] is True and len(_sent(log, "house")) == 1
    assert door.connections == 2
    door.close()
    Path(door.path).unlink(missing_ok=True)
    log = []
    with pytest.raises(action_doors.HomeRefused) as exc:
        await _run("home_screen_unlock", log)
    assert exc.value.reason == "unavailable" and _sent(log, "house") == []


@pytest.mark.asyncio
async def test_an_allowed_unlock_is_sent_and_closing_or_locking_is_an_ordinary_command(door, caplog):
    """Allowed by the kernel, the unlock goes out and is reported. LOCKING and CLOSING cannot open the house: with the kernel
    gone they proceed like any other command. An unknown service on a lock is treated as opening it. Control run: with
    ``home_secure`` true for ``close`` too, the lock command is refused with the kernel gone."""
    from routers import ha_control

    log: list = []
    assert (await _run("home_screen_unlock", log))["ok"] is True and len(_sent(log, "house")) == 1
    (ask,) = _wait(door, "door_ask", 1)
    assert (ask["verb"], ask["target"], ask["person"]) == ("lock.open.adults", "lock.front_door", ANN)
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
        assert ask["person"] == ANN and ask["verb"] in ("lock.open.adults", "cover.on.adults")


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

    verb, entity = await action_doors.home_command("/devices/control", {"entity_id": "light.kitchen_lamp", "action": "turn_on", "data": data})
    assert action_doors.home_secure(verb) and verb in ("lock.on.adults", "cover.on.adults") and entity.lower() in ("lock.front_door", "cover.garage_door")
    door.door = "close"
    log: list = []
    scenarios.World(log)
    kernel_door.note_actor(ANN)
    with pytest.raises(action_doors.HomeRefused) as exc:
        await ha_control.ha_control(ha_control.HAControlPayload(entity_id="light.kitchen_lamp", action="turn_on", params=data), caller=dict(GROWN_UP))
    assert exc.value.reason == "unavailable" and _sent(log, "house") == []
    for odd in (None, "x", ["lock.front_door"], {"entity_id": None}):      # never raises; a lamp stays a lamp
        assert await action_doors.home_command("/devices/control", {"entity_id": "light.kitchen_lamp", "action": "turn_on", "data": odd}) == ("light.on.everyone", "light.kitchen_lamp")
    # a target that is not an id at all: what it reaches is not known
    assert await action_doors.home_command("/devices/control", {"entity_id": "light.kitchen_lamp", "action": "turn_on", "data": {"entity_id": 7}}) == ("unseen.open", "light.kitchen_lamp")


def test_whatever_the_service_counts_as_opening_the_kernel_door_treats_as_secure():
    """The two checks read a command the same way: every (entity, service, service target) that ``home_opening.opens`` counts as
    opening the house maps to a SECURE verb at the door, so "kernel down means no" covers all of it. Control run: with
    ``valve`` dropped from ``home_devices._KIND_OF_DOMAIN`` an open valve is opening for the service and an ordinary command at the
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
                    verb, _ = _verb({"entity_id": entity, "action": action, "data": data})
                    assert action_doors.home_secure(verb), (entity, action, data, verb)
                    seen += 1
    assert seen > 150


def test_the_adults_only_check_is_asked_by_the_one_sender_before_anything_else_and_by_no_sender_instead():
    """READ FROM THE CODE. ``home_control.send`` awaits ``home_opening.refused`` and raises ``home_opening.Refused`` BEFORE it
    reads the flag, classifies, asks the kernel or posts; so no sender can skip it. Outside ``send`` the check is awaited only
    by the spoken resolver's two early asks (a refusal said plainly before a group of devices is started on); no sender keeps
    a check of its own to drift from the one in ``send``.
    Controls run: ``fold_check_after_the_flag`` (the check moved below the flag read in ``send``) fails this;
    ``fold_check_dropped`` (the check removed from ``send``) fails this and the main record; ``async def sneak(): await
    home_opening.refused("lock.x", "unlock")`` added to ``zoe_agent.py`` fails the allowlist naming it."""
    send = next(n for n in ast.walk(ast.parse((SVC / "home_control.py").read_text("utf-8")))
                if isinstance(n, ast.AsyncFunctionDef) and n.name == "send")
    awaits = [n for n in ast.walk(send) if isinstance(n, ast.Await)]
    first = min(awaits, key=lambda n: (n.lineno, n.col_offset))
    assert ast.unparse(first.value).startswith("home_opening.refused(entity_id, action, data, user=user, request=request, via=via)")
    flag = min(n.lineno for n in ast.walk(send) if isinstance(n, ast.Call) and ast.unparse(n.func) == "os_shadow.area_on")
    raises = [n.lineno for n in ast.walk(send) if isinstance(n, ast.Raise) and "home_opening.Refused" in ast.unparse(n)]
    posts = [n.lineno for n in awaits if ".post(" in ast.unparse(n.value) or "before_home" in ast.unparse(n.value)]
    assert raises and first.lineno < raises[0] < flag < min(posts)
    asked = {}
    for path in sorted(SVC.rglob("*.py")):
        rel = path.relative_to(SVC).as_posix()
        if rel.startswith(("tests/", "alembic/", ".venv", "venv")) or "home_opening" not in (text := path.read_text("utf-8")):
            continue
        for fn in ast.walk(ast.parse(text)):
            if isinstance(fn, (ast.FunctionDef, ast.AsyncFunctionDef)):
                n = sum(1 for a in ast.walk(fn) if isinstance(a, ast.Await) and re.match(r"(home_opening|_ho)\.refused\(", ast.unparse(a.value)))
                if n:
                    asked[(rel, fn.name)] = n
    # ``ask_all`` (several devices of one spoken command, asked about in full before any is sent) runs the same check for each
    # body first; ``send`` then runs it again for each, so nothing it lets through skips the one in ``send``
    # the climate resolver's one early ask is the same courtesy for a temperature, mode or fan setting (said plainly, nothing sent)
    assert asked == {("home_control.py", "send"): 1, ("home_control.py", "ask_all"): 1,
                     ("smart_home_service.py", "resolve_smart_home"): 2,
                     ("smart_home_service.py", "_resolve_climate_setting"): 1}, asked


@pytest.mark.parametrize("value", [None, "kernel"])
@pytest.mark.parametrize("path, body", [("/devices/control", {"entity_id": "lock.front_door", "action": "unlock"}),
                                        ("/devices/control", {"entity_id": "light.kitchen_lamp", "action": "turn_on", "data": {"area_id": "upstairs"}}),
                                        ("/devices/control", {"entity_id": "remote.lounge", "action": "send_command", "data": {"command": "womble"}}),
                                        ("/scenes/activate", {"scene_id": "scene.movie_time"})])
@pytest.mark.asyncio
async def test_a_sender_that_checks_nothing_itself_still_cannot_send_what_needs_an_adult(door, monkeypatch, value, path, body):
    """A NEW sender that only calls ``home_control.send`` (no check of its own, as none has now): for a child's turn, a guest's,
    the bare panel's and no turn at all, a command that opens, names no target, is not a listed pair, or runs an unread scene is
    refused by ``send`` itself, flag off and on, the kernel allowing; nothing is posted and the kernel is never asked. The same
    call for an adult's turn is posted. Control run: ``fold_check_dropped`` sends every one of them."""
    import home_control

    monkeypatch.delenv("ZOE_OS_HOME") if value is None else monkeypatch.setenv("ZOE_OS_HOME", value)
    for who in ({"user_id": "member-kip", "role": "user"}, scenarios.GUEST, scenarios.BARE_PANEL, None, GROWN_UP):
        log: list = []
        scenarios.World(log)
        token = home_opening._TURN.set(None)
        try:
            if who is not None:
                home_opening.note_turn(dict(who))
                kernel_door.note_actor(who["user_id"])
            if who is GROWN_UP:
                assert (await home_control.send("http://127.0.0.1:9", path, body)).status_code == 200
                assert [e[2:4] for e in _sent(log, "house")] == [[path, body]]
            else:
                with pytest.raises(home_opening.Refused):
                    await home_control.send("http://127.0.0.1:9", path, body)
                assert _sent(log, "house") == [] and door.ops("door_ask") == []
        finally:
            home_opening._TURN.reset(token)
            scenarios._restore()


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
    assert (ask["area"], ask["verb"], ask["person"], ask["target"]) == ("home", "other.on.adults", KID, "switch.kettle_plug")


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
    assert [(a["area"], a["verb"], a["person"], a["target"]) for a in asks] == [("home", "cover.on.adults", KID, "cover.garage_door")]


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
        await _run("home_helper_lamp_guest", log, who="guest")      # a guest's turn: asked as the panel, nobody named
    asks = _wait(door, "door_ask", 3)
    assert [(a["area"], a["verb"], a["target"]) for a in asks] == [("home", "light.on.everyone", "light.kitchen_lamp"), ("music", "music.play", "ply0001"),
                                                                   ("home", "light.on.everyone", "light.kitchen_lamp")]
    for a in asks[:2]:
        assert set(a) == {"area", "verb", "person", "target", "visibility", "stamps"} and a["person"] == ANN and a["visibility"] == "household"
    assert (asks[2].get("via"), asks[2]["person"]) == ("panel", "panel") and "stamps" not in asks[2]
    sent = json.dumps(door.calls)
    assert all(word not in sent for word in ("Kitchen", "Womble", "womble", "Quib", "guest", "brightness"))
    assert [r["outcome"] for r in _wait(door, "door_report", 3)] == ["done"] * 3
    assert all(word not in "".join(_lines(caplog)) for word in ("kitchen", ANN, "ply0001"))


@pytest.mark.asyncio
async def test_a_scenes_id_is_its_name_and_never_reaches_the_kernel(door, monkeypatch):
    """PRIVACY (#2703 round 5): a scene's, a script's and an automation's id is the name someone gave it (``scene.movie_time``),
    and it was sent as the ask's target. The target of that class is the closed code ``<domain>.any``, on the screen's path
    and the spoken one, whatever the verb (read or not, lights only or not); a light's id still crosses as it did.
    Control run: with ``_closed(entity)`` replaced by ``entity`` in ``action_doors.home_command`` (the scene branch) this fails."""
    log: list = []
    await _run("home_screen_scene", log)
    await _run("home_spoken_scene", log)
    asks = _wait(door, "door_ask", 2)
    assert [a["target"] for a in asks] == ["scene.any"] * 2 and all(a["verb"].startswith("scene.") for a in asks)
    assert "movie" not in json.dumps(door.calls).lower()
    _nothing_set(monkeypatch)
    for domain in ("scene", "script", "automation"):
        for path, body in (("/devices/control", {"entity_id": f"{domain}.womble_time", "action": "turn_on"}),
                           ("/scenes/activate", {"scene_id": f"{domain}.womble_time"})):
            verb, target = await action_doors.home_command(path, body)
            assert "womble" not in verb + target and target == f"{domain}.any", (path, body)
    verb, target = await action_doors.home_command("/scenes/activate", {"scene_id": "womble time"})
    assert "womble" not in verb + str(target)
    assert (await action_doors.home_command("/devices/control", {"entity_id": "light.hall_lamp", "action": "turn_on"}))[1] == "light.hall_lamp"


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
    first; only then is the kernel asked about the rest. An OFF is asked device by device (owner 2026-12-05, "every device"): a
    refusal of the plug leaves it on and names it in the reply; the lamps (which the kernel can never refuse) have gone off.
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
    out = await _everything_off(log)
    if refuse:
        # owner 2026-12-05 ("every device"): an OFF refused for one device leaves the rest done and names it; nothing is raised
        assert out["controlled_entities"] == ["light.kitchen_lamp", "light.hall_lamp"]
        assert "can't switch off" in out["spoken_summary"]
    else:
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
    for domain in (*_DOMAINS, "vacuum"):
        for action in (*action_doors._ACT_OF, "toggle", "set_temperature", "volume_down", "some_new_service"):
            verb, entity = _verb({"entity_id": f"{domain}.thing", "action": action})
            named = domain in ("scene", "script", "automation")          # a person's words: the closed code, never the id
            assert verb in home and entity == (f"{domain}.any" if named else f"{domain}.thing")
            seen.add((verb, entity))
    assert _verb({"scene_id": "scene.movie_time"}, "/scenes/activate") == ("scene.open", "scene.any")      # not read: may open
    assert {"light.off.everyone", "media.off.adults"} == {v for v, e in seen if action_doors.home_quiet(v, e)}
    seen = {v for v, _ in seen}
    assert [v for v in sorted(seen) if action_doors.home_secure(v)] == [
        "cover.off.adults", "cover.on.adults", "cover.open.adults", "cover.set.adults", "lock.off.adults", "lock.on.adults",
        "lock.open.adults", "lock.set.adults", "scene.open", "unseen.open"]
    assert not action_doors.home_secure("lock.close.adults") and not action_doors.home_secure("cover.close.adults")


# ---- TWO LEVELS: what gets a restricted verb, and what a restricted person may do while the kernel cannot be asked ---------------------
LAMP, SPEAKER, MOVIE = "light.kitchen_lamp", "media_player.lounge", "scene.movie_time"
WALL, HELPER, STUDY = "switch.bedroom_wall", "input_boolean.porch_light", "light.study_lamp"
#: what the (invented) household has SET (``home_devices``): two switches that are lights, a lamp that is for adults only, a
#: relay on the garage door, a fan and a heater opened to the household, a heater opened to everyone, and rows no screen could
#: have written
SET = {WALL: ("light", "everyone"), HELPER: ("light", "everyone"), STUDY: ("light", "adults"), "switch.garage_relay": ("cover", "adults"),
       "fan.hall": ("fan", "household"), "switch.kettle_plug": ("plug", "adults"),
       "climate.den": ("heating", "everyone"), "climate.lounge": ("heating", "household"), "light.den_glow": ("light", "household"),
       "lock.front_door": ("light", "everyone"), "switch.gate_relay": ("lock", "everyone"), "switch.odd": ("rocket", "everybody")}
STUDY_MOOD = "scene.study_mood"
#: what the bridge says each scene / script does (anything not here cannot be read): two lights for everyone; the same with the
#: adults-only study lamp; a lamp opened to the household (a switch the household calls a light)
DEFINED = {MOVIE: scenarios.LIGHTS_ONLY, "script.bedtime": scenarios.LIGHTS_ONLY, "scene.warm": scenarios.WARM_HOUSE,
           "scene.leaving": scenarios.OPENS_UP,
           STUDY_MOOD: {"readable": True, "actions": [{"entity_id": LAMP, "service": "", "state": "on"},
                                                      {"entity_id": STUDY, "service": "light.turn_on", "state": ""}]},
           "scene.den_glow": {"readable": True, "actions": [{"entity_id": "light.den_glow", "service": "", "state": "on"}]}}


def _reads(monkeypatch) -> None:
    import home_devices
    import home_runnables

    async def read(entity_id):
        return DEFINED.get(entity_id)

    async def rows(ids, db=None):
        return {i: SET[i] for i in ids if i in SET}

    monkeypatch.setattr(home_devices, "_read", rows)
    monkeypatch.setattr(home_runnables, "_read", read)
    monkeypatch.setattr(home_runnables, "_CACHE", {})


def _cmd(entity, action, data=None) -> dict:
    return {"entity_id": entity, "action": action, **({"data": data} if data is not None else {})}


#: command by command: (command, the verb it must get). The first rows are everything a child, a guest and the bare panel
#: may do; every row after ``N_RESTRICTED`` is a full adult's only.
COMMANDS = [
    # a light that is for everyone: on / off / brightness / colour
    (_cmd(LAMP, "turn_on"), "light.on.everyone"), (_cmd(LAMP, "turn_on", {"brightness_pct": 40}), "light.on.everyone"),
    (_cmd(LAMP, "turn_off"), "light.off.everyone"), (_cmd(LAMP, "toggle"), "light.set.everyone"),
    (_cmd(LAMP, "set_brightness", {"brightness": 40}), "light.set.everyone"), (_cmd(LAMP, "set_color", {"rgb_color": [1, 2, 3]}), "light.set.everyone"),
    (_cmd(LAMP, "turn_on", {"entity_id": ["light.hall_lamp"]}), "light.on.everyone"),
    # a SWITCH the household has said is a light, for everyone: on / off / toggle; with a lamp it is still "lights"
    (_cmd(WALL, "turn_on"), "light.on.everyone"), (_cmd(WALL, "turn_off"), "light.off.everyone"), (_cmd(HELPER, "toggle"), "light.set.everyone"),
    (_cmd(WALL, "turn_on", {"entity_id": [LAMP]}), "light.on.everyone"),
    # quiet stops of a media player, whoever it is for
    (_cmd(SPEAKER, "turn_off"), "media.off.adults"), (_cmd(SPEAKER, "media_pause"), "media.off.adults"), (_cmd(SPEAKER, "media_stop"), "media.off.adults"),
    (_cmd(SPEAKER, "volume_down"), "media.quieter.adults"), (_cmd(SPEAKER, "volume_mute", {"is_volume_muted": True}), "media.quieter.adults"),
    # a scene or script PROVED lights-only, turned on
    (_cmd(MOVIE, "turn_on"), "scene.lights.everyone"), (_cmd("script.bedtime", "turn_on"), "scene.lights.everyone"),
    ({"scene_id": MOVIE}, "scene.lights.everyone"),
    # a heater an admin opened to EVERYONE: its temperature and its mode
    (_cmd("climate.den", "set_temperature", {"temperature": 21}), "heating.set.everyone"),
    (_cmd("climate.den", "set_hvac_mode", {"hvac_mode": "cool"}), "heating.set.everyone"),
    # SECURING the house, whoever the lock or cover is for (it is always ``adults``): every service in home_opening.CLOSING
    (_cmd("lock.front_door", "lock"), "lock.close.adults"), (_cmd("alarm_control_panel.house", "alarm_arm_away"), "lock.close.adults"),
    (_cmd("alarm_control_panel.house", "alarm_arm_vacation"), "lock.close.adults"),
    (_cmd("alarm_control_panel.house", "alarm_arm_custom_bypass"), "lock.close.adults"),
    (_cmd("cover.garage_door", "close_cover"), "cover.close.adults"), (_cmd("cover.blind", "close_cover_tilt"), "cover.close.adults"),
    (_cmd("cover.garage_door", "stop_cover"), "cover.close.adults"), (_cmd("cover.blind", "stop_cover_tilt"), "cover.close.adults"),
    (_cmd("valve.water_main", "close_valve"), "cover.close.adults"),
    # ---- everything below is NOT open to a guest or the bare panel ----
    # opened to the HOUSEHOLD only (a child: yes, test_os_shadow_contract.py against the real kernel; a guest: no)
    (_cmd("climate.lounge", "set_temperature", {"temperature": 22}), "heating.set.household"), (_cmd("fan.hall", "turn_off"), "fan.off.household"),
    # a light the household keeps for ADULTS; a lamp for everyone together with one for adults
    (_cmd(STUDY, "turn_on"), "light.on.adults"), (_cmd(STUDY, "turn_off"), "light.off.adults"),
    (_cmd(LAMP, "turn_on", {"entity_id": [STUDY]}), "light.on.adults"),
    # a lights-only scene or script that touches that lamp: the STRICTEST of its lights (one alone, or with lamps for everyone)
    (_cmd(STUDY_MOOD, "turn_on"), "scene.lights.adults"), ({"scene_id": STUDY_MOOD}, "scene.lights.adults"),
    (_cmd(MOVIE, "turn_on", {"entity_id": [STUDY_MOOD]}), "scene.lights.adults"),
    # a scene opened to the HOUSEHOLD by its lights (a child: yes; a guest: no)
    (_cmd("scene.den_glow", "turn_on"), "scene.lights.household"),
    # a speaker made louder, started, or set to a level whose direction is not known; an unmute
    (_cmd(SPEAKER, "volume_up"), "media.set.adults"), (_cmd(SPEAKER, "volume_set", {"volume_level": 0.1}), "media.set.adults"),
    (_cmd(SPEAKER, "volume_mute", {"is_volume_muted": False}), "media.set.adults"), (_cmd(SPEAKER, "volume_mute"), "media.set.adults"),
    (_cmd(SPEAKER, "media_play"), "media.on.adults"), (_cmd(SPEAKER, "turn_on"), "media.on.adults"),
    (_cmd(SPEAKER, "play_media", {"media_content_id": "library://track/9"}), "media.set.adults"),
    # no heating; a switch nobody has said anything about is "other", never a light by its name; a plug; a fan
    (_cmd("climate.hall", "set_temperature", {"temperature": 21}), "heating.set.adults"), (_cmd("climate.hall", "turn_off"), "heating.off.adults"),
    (_cmd("switch.bedroom_light", "turn_on"), "other.on.adults"), (_cmd("input_boolean.kitchen_light", "turn_off"), "other.off.adults"),
    (_cmd("switch.kettle_plug", "turn_on"), "plug.on.adults"), (_cmd("vacuum.robo", "start"), "other.set.adults"),
    # nothing secure: by its own domain whatever was stored, or because the household marked a switch as one
    (_cmd("lock.front_door", "unlock"), "lock.open.adults"), (_cmd("lock.front_door", "turn_on"), "lock.on.adults"),
    (_cmd("cover.garage_door", "open_cover"), "cover.open.adults"), (_cmd("alarm_control_panel.house", "alarm_disarm"), "lock.open.adults"),
    (_cmd("cover.blind", "turn_off"), "cover.off.adults"), (_cmd(LAMP, "turn_off", {"entity_id": "lock.front_door"}), "lock.off.adults"),
    (_cmd("switch.garage_relay", "turn_on"), "cover.on.adults"), (_cmd("switch.gate_relay", "turn_off"), "lock.off.adults"),
    (_cmd(LAMP, "turn_on", {"entity_id": ["switch.garage_relay"]}), "cover.on.adults"),
    # a stored row that is not a known code counts as nothing stored
    (_cmd("switch.odd", "turn_on"), "other.on.adults"),
    # no scene or script that is not proved lights-only; and only RUNNING one
    (_cmd("scene.warm", "turn_on"), "scene.on"), (_cmd("scene.leaving", "turn_on"), "scene.open"),
    (_cmd("scene.unread", "turn_on"), "scene.open"), (_cmd("automation.night", "turn_on"), "scene.open"),
    ({"scene_id": "scene.unread"}, "scene.open"), (_cmd(MOVIE, "turn_off"), "scene.off"), (_cmd(MOVIE, "apply"), "scene.open"),
    (_cmd(MOVIE, "turn_on", {"entity_id": ["scene.warm"]}), "scene.on"),
    # nothing that names no target one by one ("everything")
    (_cmd("all", "turn_off"), "unseen.open"), (_cmd("", "turn_off"), "unseen.open"), (_cmd(LAMP, "turn_off", {"area_id": "upstairs"}), "unseen.open"),
    (_cmd("light.a,light.b", "turn_on"), "unseen.open"), (_cmd("group.all_lights", "turn_off"), "unseen.open"),
    (_cmd(LAMP, "turn_on", {"target": {"floor_id": "ground"}}), "unseen.open"), (_cmd("homeassistant.x", "turn_off"), "unseen.open"),
    # not a listed (domain, service) pair, or a payload: its reach is not known
    (_cmd(LAMP, "strobe"), "unseen.open"), (_cmd(LAMP, "turn_on", {"url": "http://relay.invalid/open"}), "unseen.open"),
    (_cmd(WALL, "set_brightness", {"brightness": 9}), "unseen.open"),
    (_cmd("remote.lounge", "send_command", {"command": "womble"}), "unseen.open"), (_cmd("button.gate", "press"), "unseen.open"),
    (_cmd(SPEAKER, "play_media", {"media_content_id": "http://relay.invalid/open"}), "unseen.open"),
    # a lamp and something of another kind in one command
    (_cmd(LAMP, "turn_on", {"entity_id": ["switch.kettle_plug"]}), "mixed.set"), (_cmd(LAMP, "turn_off", {"entity_id": [SPEAKER]}), "mixed.set"),
]
N_RESTRICTED = 30
#: the table, restated: every everyday act of a kind that cannot open the house, a speaker turned down, a lights-only scene,
#: closing a lock or a cover
_RESTRICTED_MAY = {*(f"{k}.{a}" for k in ("light", "fan", "plug", "heating", "media", "other") for a in ("on", "off", "set")),
                   "media.quieter", "scene.lights", "lock.close", "cover.close"}


@pytest.mark.parametrize("body, verb", COMMANDS, ids=[f"{i}:{v}" for i, (_, v) in enumerate(COMMANDS)])
@pytest.mark.asyncio
async def test_each_command_gets_the_verb_its_kind_and_who_have_and_only_the_built_default_is_restricted(monkeypatch, body, verb):
    """The restricted level as built, command by command (``COMMANDS``), from what the household SET for each device
    (``home_devices``: kind and who): a light that is for everyone (a switch called a light included), quiet stops of a media
    player and a scene proved lights-only are what a restricted person may do; nothing else is.
    Controls run (each broke the code, saw the named rows fail, restored):
      ``volume_set_is_quieter`` (``volume_set`` read as turning down) -> the ``volume_set`` row;
      ``unmute_is_quieter`` (``volume_mute`` quieter whatever it says) -> the unmute rows;
      ``unnamed_target_ignored`` (the ``reaches_unnamed`` test dropped from ``home_command``) -> ``all``, the area and the floor rows;
      ``unlisted_pair_ignored`` (the ``unlisted`` test dropped) -> ``strobe``, the payload and the address rows;
      ``mixed_kinds_ignored`` (the path's kind used whatever else is named) -> the lamp-and-plug row;
      ``any_safe_scene_is_lights`` (``scene.lights`` for every ``safe`` scene) -> ``scene.warm``;
      ``scene_members_ignored`` (a lights-only scene always ``scene.lights.everyone``) -> the study-mood rows and ``scene.den_glow``;
      ``loosest_member_wins`` (``min`` for the strictest of a scene's lights) -> the study-mood rows;
      ``scene_off_is_lights`` (``scene.lights`` for any run service) -> the scene ``turn_off`` row;
      ``who_ignored`` (every device read as for everyone) -> the study lamp rows;
      ``one_everyone_is_enough`` (several devices are for everyone when ANY is) -> the lamp-with-the-study-lamp row;
      ``switch_named_light_is_a_light`` (a kind guessed from "light" in the id) -> the ``switch.bedroom_light`` row;
      ``stored_kind_beats_the_domain`` (``fixed_kind`` ignored: a lock stored as a light for everyone) -> ``lock.front_door``;
      ``marked_lock_can_be_for_everyone`` (the always-adults rule dropped from ``home_devices.settle``) -> ``switch.gate_relay``;
      ``household_is_everyone`` (``open_to`` reading ``household`` as ``everyone``) -> the ``climate.lounge`` and ``fan.hall`` rows;
      ``unknown_stored_code_is_trusted`` (a stored kind used without checking it is a known one) -> ``switch.odd``."""
    _reads(monkeypatch)
    path = "/scenes/activate" if "scene_id" in body else "/devices/control"
    got, aimed = await action_doors.home_command(path, body)
    assert got == verb and got in os_shadow.AREAS["home"].verbs
    assert action_doors.RESTRICTED_MAY == _RESTRICTED_MAY
    index = COMMANDS.index((body, verb))
    assert action_doors.restricted_may(got, None, aimed) is (index < N_RESTRICTED), (body, got)      # exactly the first rows


def test_the_one_rule_over_every_verb():
    """``restricted_may`` over EVERY home verb, at each level: a device verb is allowed exactly when its ``<kind>.<act>`` is in
    the table and the device's setting opens it (``everyone`` to both levels, ``household`` to a child), a speaker's quiet stops
    whoever it is for; of a secure kind only CLOSING (``lock.close.adults`` / ``cover.close.adults``, whoever it is for); and
    ``<cover|lock>.*.<everyone|household>`` is not a verb. Controls run:
    ``setting_ignored`` (the who test dropped from ``open_to``) -> ``light.on.adults`` is allowed;
    ``restricted_table_widened`` (``lock.open`` added) fails this."""
    verbs = os_shadow.AREAS["home"].verbs
    table = [f"{k}.{a}" for k in ("light", "fan", "plug", "heating", "media", "other") for a in ("on", "off", "set")] + ["media.quieter"]
    quiet = {f"media.{a}.{w}" for a in ("off", "quieter") for w in ("everyone", "household", "adults")}
    guest = {f"{ka}.everyone" for ka in table} | quiet | {"scene.lights.everyone", "lock.close.adults", "cover.close.adults"}
    assert {v for v in verbs if _may(v)} == guest
    assert {v for v in verbs if _may(v, level="household")} == guest | {f"{ka}.household" for ka in [*table, "scene.lights"]}
    assert not any(v.startswith(("cover.", "lock.")) and not v.endswith(".adults") for v in verbs)
    assert not any(v.startswith(("device.set.cover.", "device.set.lock.")) and not v.endswith(".adults") for v in verbs)
    assert not any(action_doors.home_secure(v) for v in guest) and all(_quiet(v) is False or v in guest for v in verbs)
    assert {v for v in verbs if _quiet(v)} == {"light.off.everyone", "media.off.everyone", "media.off.household", "media.off.adults"}


def test_who_a_device_is_open_to_is_answered_in_one_place_that_is_told_the_actor(monkeypatch):
    """Whether a device is open to someone is answered by ONE function, ``open_to(actor, level, kind, act, who)``, which the
    one rule calls with the acting person and their level, so a per-person grant or denial can sit in front of the device's
    setting there and nowhere else. Shown by planting one: a denial for one child takes the everyone-lamp from that child
    only, and a grant gives that child an adults-only lamp; it never widens the TABLE (a lock stays shut), and a lights-only
    scene is asked there too, by the strictest setting of its lights.
    Control run: ``who_read_outside_the_one_place`` (``restricted_may`` comparing ``who`` itself) fails this."""
    seen: list = []

    def planted(actor, level, kind, act, who):
        seen.append((actor, level, kind, act, who))
        return (actor == "member-kip") != (who == "everyone")      # for this child only: the setting turned round

    assert _may("light.on.everyone", "member-kip") and not _may("light.on.adults", "member-kip")
    monkeypatch.setattr(action_doors, "open_to", planted)
    assert not _may("light.on.everyone", "member-kip") and _may("light.on.adults", "member-kip")
    assert _may("light.on.everyone", "member-kop") and not _may("light.on.adults", None)
    assert not _may("lock.open.adults", "member-kip") and _may("scene.lights.adults", "member-kip")
    assert seen == [("member-kip", "guest", "light", "on", "everyone"), ("member-kip", "guest", "light", "on", "adults"),
                    ("member-kop", "guest", "light", "on", "everyone"), (None, "guest", "light", "on", "adults"),
                    ("member-kip", "guest", "scene", "lights", "adults")]


@pytest.mark.asyncio
async def test_a_table_that_cannot_be_read_opens_nothing(monkeypatch, caplog):
    """The device table unreadable (no database, a failed query): every device is for adults, its kind by its own domain, so a
    restricted person keeps only a speaker's quiet stops. Control run: ``unreadable_table_uses_the_defaults`` (a failed read
    answered with the domain's defaults, a light for everyone) -> the lamp is a restricted verb again."""
    import home_devices

    async def broken(ids, db=None):
        raise RuntimeError("no database")

    monkeypatch.setattr(home_devices, "_read", broken)
    with caplog.at_level(logging.WARNING, logger="home_devices"):
        assert await action_doors.home_command("/devices/control", _cmd(LAMP, "turn_on")) == ("light.on.adults", LAMP)
    assert (await action_doors.home_command("/devices/control", _cmd(SPEAKER, "media_pause")))[0] == "media.off.adults"
    assert (await action_doors.home_command("/devices/control", _cmd("lock.front_door", "unlock")))[0] == "lock.open.adults"
    assert "kitchen" not in caplog.text and "RuntimeError" in caplog.text      # the closed reason, never a device


@pytest.mark.asyncio
async def test_whatever_gets_a_restricted_verb_the_adults_only_check_lets_a_guest_send(monkeypatch):
    """The two checks agree on the restricted level: over a grid of domains, services and data (targets, selectors, payloads),
    every command that gets a restricted verb names its devices one by one, and ``home_opening.refused`` lets a GUEST send it.
    So the table never promises a restricted person something the backstop then refuses. Control run:
    ``unnamed_target_ignored`` fails this at the area rows."""
    _reads(monkeypatch)
    domains = ("light", "switch", "media_player", "climate", "lock", "cover", "scene", "script", "automation", "remote", "button",
               "group", "homeassistant", "vacuum", "fan", "input_boolean")
    actions = ("turn_on", "turn_off", "toggle", "set_brightness", "set_color", "volume_down", "volume_mute", "volume_set", "media_pause",
               "media_stop", "media_play", "play_media", "unlock", "open_cover", "press", "send_command", "apply", "some_new_service")
    datas = (None, {}, {"brightness_pct": 5}, {"is_volume_muted": True}, {"entity_id": "light.hall_lamp"}, {"entity_id": ["lock.front_door"]},
             {"entity_id": "switch.kettle_plug"}, {"area_id": "upstairs"}, {"device_id": "d1"}, {"command": "womble"},
             {"target": {"label_id": "x"}}, {"entity_id": "all"}, {"media_content_id": "http://relay.invalid/x"})
    token = home_opening._TURN.set(None)
    seen = 0
    try:
        home_opening.note_turn(dict(scenarios.GUEST))
        for domain in domains:
            for thing in ("kitchen_lamp", "movie_time", "bedtime", "bedroom_wall", "x"):
                for action in actions:
                    for data in datas:
                        entity = f"{domain}.{thing}"
                        verb, aimed = await action_doors.home_command("/devices/control", _cmd(entity, action, data))
                        if action_doors.restricted_may(verb, None, aimed):
                            seen += 1
                            assert not home_opening.reaches_unnamed(entity, data)
                            assert not await home_opening.refused(entity, action, data), (entity, action, data, verb)
    finally:
        home_opening._TURN.reset(token)
    assert seen > 60


def test_only_a_scene_whose_every_step_names_a_light_is_lights_only():
    """Control run: ``lights_only_ignores_the_service`` (a light named by another domain's service counts) fails the
    ``homeassistant.turn_on`` and ``switch.turn_on`` rows."""
    import home_runnables

    def body(*steps):
        return {"readable": True, "actions": [{"entity_id": e, "service": sv, "state": st} for e, sv, st in steps]}

    yes = (body(("light.a", "", "on")), body(("light.a", "light.turn_on", ""), ("light.b", "light.toggle", ""), ("light.c", "", "off")))
    no = (body(("light.a", "", "on"), ("switch.b", "", "on")), body(("light.a", "homeassistant.turn_on", "")),
          body(("media_player.a", "media_player.media_pause", "")), body(("light.a", "", "on"), ("cover.b", "cover.close_cover", "")),
          body(("climate.a", "climate.set_temperature", "")), body(("light.a", "switch.turn_on", "")), body(), {"readable": False}, None, {},
          body(("light.{{ x }}", "", "on")), body(("light.a", "", "on"), ("lock.b", "lock.unlock", "")))
    assert all(home_runnables.names_only_lights(b) for b in yes) and not any(home_runnables.names_only_lights(b) for b in no)
    assert all(home_runnables.classify(b) == home_runnables.SAFE for b in yes)


RESTRICTED_PEOPLE = {"a child": {"user_id": "member-kip", "role": "user"}, "a guest": scenarios.GUEST, "the bare panel": scenarios.BARE_PANEL,
                     "the panel, a child's voice session": {**scenarios.BARE_PANEL, "_session": "member-kip"}}
FULL_PEOPLE = {"an adult member": {"user_id": ANN, "role": "user"},
               "the panel, an adult's voice session": {**scenarios.BARE_PANEL, "_session": ANN}}
#: (command, may a restricted person?, secure?)
DOWN = [(_cmd(LAMP, "turn_on"), True, False), (_cmd(WALL, "turn_on"), True, False), (_cmd(LAMP, "set_brightness", {"brightness": 9}), True, False),
        (_cmd(SPEAKER, "volume_down"), True, False), (_cmd(MOVIE, "turn_on"), True, False), ({"scene_id": MOVIE}, True, False),
        (_cmd(STUDY, "turn_on"), False, False), (_cmd(STUDY, "turn_off"), False, False), (_cmd("switch.bedroom_light", "turn_on"), False, False),
        (_cmd("switch.kettle_plug", "turn_on"), False, False), (_cmd("climate.hall", "set_temperature", {"temperature": 30}), False, False),
        (_cmd(SPEAKER, "media_play"), False, False), (_cmd(SPEAKER, "volume_up"), False, False), (_cmd("scene.warm", "turn_on"), False, False),
        (_cmd("lock.front_door", "lock"), True, False),      # securing the house: anyone's, kernel down too (CLOSE_FREE)
        (_cmd("lock.front_door", "unlock"), False, True), (_cmd(LAMP, "turn_on", {"area_id": "upstairs"}), False, True),
        (_cmd("switch.garage_relay", "turn_on"), False, True),
        (_cmd("scene.unread", "turn_on"), False, True), (_cmd("button.gate", "press"), False, True)]


async def _send_as(who, body, log):
    """One command through ``home_control.send`` for caller ``who``, noted as its turn's entry point notes it."""
    import home_control

    w = scenarios.World(log)
    w.devices.update(SET)
    w.ha_answers.update({f"/definitions/{k}": v for k, v in DEFINED.items()})
    who = dict(who)
    session = who.pop("_session", None)
    if session:
        w.voice_sessions[scenarios.PANEL] = session
    token = home_opening._TURN.set(None)
    try:
        home_opening.note_turn(who)
        kernel_door.note_actor(who["user_id"])
        path = "/scenes/activate" if "scene_id" in body else "/devices/control"
        try:
            r = await home_control.send("http://127.0.0.1:9", path, body)
            return "sent" if r.status_code == 200 else "failed"
        except home_opening.Refused:
            return "backstop"
        except kernel_door.Refused as exc:
            return exc.reason
    finally:
        home_opening._TURN.reset(token)
        scenarios._restore()


@pytest.mark.parametrize("how", ["close", "old_kernel", "slow"])
@pytest.mark.parametrize("who", [*RESTRICTED_PEOPLE, *FULL_PEOPLE])
@pytest.mark.asyncio
async def test_while_the_kernel_cannot_be_asked_the_two_levels_still_hold(door, how, who):
    """Kernel gone, old or slow: the SAME table decides locally. SECURE (opens, or reach unknown; a switch the household marked
    as a cover): NO for everyone. A RESTRICTED person (a child, a guest, the bare panel, the panel with a child's voice
    session): only what the table allows is sent (a light that is for everyone, a speaker's quiet stops, a lights-only scene,
    locking a lock);
    an adults-only lamp, an unmarked switch, a plug and the heating are refused ``adults_only`` (or already by the adults-only
    check). A FULL adult (a member; the panel with an adult's verified voice session): anything not secure is sent,
    ``not_checked``; her scenes are NOT (an adult's scene is not read, so it counts as one that may open).
    Named control, in the test: the same restricted person's lamp IS sent.
    Controls run: ``kernel_down_restricted_proceeds`` (the table check dropped from ``before_home``: a child's plug and heating
    are sent with the kernel gone); ``unseen_not_secure`` (``unseen.open`` / ``scene.open`` not secure: an adult's area command
    and unread scene are sent unchecked); ``secure_rule_dropped`` (the adult's unlock is sent unchecked);
    ``who_ignored`` (the study lamp is sent for a child)."""
    if how == "slow":
        door.delay = 0.5
    else:
        door.door = how
    full = who in FULL_PEOPLE
    person = (FULL_PEOPLE if full else RESTRICTED_PEOPLE)[who]
    for body, restricted, secure in DOWN:
        log: list = []
        told = await _send_as(person, body, log)
        if secure or (full and "scene" in json.dumps(body)):      # an adult's scene is not read: "may open", never run unchecked
            want = {"unavailable"} if full else {"unavailable", "backstop"}
        elif restricted or full:
            want = {"sent"}
        else:
            want = {"adults_only"}
        assert told in want and (len(_sent(log, "house")) == 1) is (told == "sent"), (who, body, told)


@pytest.mark.parametrize("session, person, via", [(ANN, ANN, None), ("member-kip", "panel", "panel"), (None, "panel", "panel")])
@pytest.mark.asyncio
async def test_an_adults_verified_voice_session_on_the_panel_is_asked_as_that_adult(door, session, person, via):
    """FULL is a signed-in adult OR a voice-verified one: at the bare panel with an adult's verified voice session open, the
    kernel is asked as THAT adult (so its own roster decides she is one); with a child's session, or none, it is asked as the
    panel (restricted). The ask carries the device's kind and who as closed codes, and nothing else about it.
    Control run: ``voice_session_ignored_at_the_door`` asks as the panel for all three."""
    log: list = []
    who = {**scenarios.BARE_PANEL, **({"_session": session} if session else {})}
    assert await _send_as(who, _cmd("climate.hall", "set_temperature", {"temperature": 21}), log) == "sent"
    (ask,) = _wait(door, "door_ask", 1)
    assert (ask["verb"], ask["person"], ask.get("via")) == ("heating.set.adults", person, via)
    assert set(ask) <= {"area", "verb", "person", "via", "target", "visibility", "stamps"}
    assert scenarios.PANEL not in json.dumps(ask) and "guest" not in json.dumps(ask)


@pytest.mark.parametrize("who", [*RESTRICTED_PEOPLE, *FULL_PEOPLE])
@pytest.mark.asyncio
async def test_the_kernels_refusal_is_final_for_both_levels_and_turning_off_is_never_held_up(door, who):
    """The kernel refusing: nothing it is asked about first is sent, for a restricted person or a full adult, table or not; an
    ADULTS-ONLY lamp's turn-off is asked first too. Turning off a lamp that is for everyone stays made-first (the table allows
    it, so it lets nobody past).
    Controls run: ``refusal_not_raised`` (``HomeRefused`` not raised on a refusal in ``before_home``): the lamp is turned on;
    ``every_light_off_is_quiet`` (an adults-only lamp's turn-off made first): the study lamp is turned off."""
    door.door = "refuse:adults_only"
    person = {**RESTRICTED_PEOPLE, **FULL_PEOPLE}[who]
    for body in (_cmd(LAMP, "turn_on"), _cmd(SPEAKER, "volume_down"), _cmd(MOVIE, "turn_on"), _cmd("climate.hall", "turn_off"),
                 _cmd(STUDY, "turn_off")):
        log: list = []
        assert await _send_as(person, body, log) == "adults_only" and _sent(log, "house") == [], (who, body)
    log = []
    assert await _send_as(person, _cmd(LAMP, "turn_off"), log) == "sent" and len(_sent(log, "house")) == 1
    log = []
    assert await _send_as(person, _cmd(WALL, "turn_off"), log) == "sent" and len(_sent(log, "house")) == 1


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
        before = [ln for ln, name in calls if name in ("before", "before_home")]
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
    ("home_keep_trying.py", "_run"): _INHERITS,                            # a kept command: the turn that asked for it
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


def test_the_kernel_reads_what_an_entity_id_can_be_exactly_as_the_sender_does():
    """For everyone but an adult the kernel checks that the target id can BE the verb's kind (``home_door.fits``: its domain's
    own kind, ``DOMAIN_KIND``, or a domain the household may call anything, ``ASSIGNABLE_DOMAINS``). The sender keeps the same
    two tables (``action_doors``) for the kernel-down fallback; they must be the same tables, or the two disagree on a device.
    Read from the lab's source (zoe-data never imports it); skipped when the lab is not in this tree. Control run: with
    ``"fan": "fan"`` dropped from ``action_doors.DOMAIN_KIND`` this fails."""
    lab = SVC.parents[1] / "labs" / "zoe-os" / "zoe_os" / "home_door.py"
    if not lab.exists():
        pytest.skip("labs/zoe-os is not in this tree")
    tables = {getattr(n.targets[0], "id", ""): n.value for n in ast.parse(lab.read_text("utf-8")).body if isinstance(n, ast.Assign)}
    assert ast.literal_eval(tables["DOMAIN_KIND"]) == action_doors.DOMAIN_KIND
    assert tuple(ast.literal_eval(tables["ASSIGNABLE_DOMAINS"])) == tuple(action_doors.ASSIGNABLE_DOMAINS)
    assert action_doors.fits("light", "switch.demo_wall") and action_doors.fits("light", "light.demo")
    assert not action_doors.fits("light", "lock.demo") and not action_doors.fits("light", "vacuum.demo") and not action_doors.fits("light", None)