"""The Zoe OS doors for the two ACTION areas, music and home control (``ZOE_OS_MUSIC=kernel``, ``ZOE_OS_HOME=kernel``; default
off; docs/knowledge/zoe-os-music-home-door.md).

Nothing is stored for either area: an action is an outbound command, and each area has ONE sender (``music_service._ma_response``;
``home_control.send``). Each sender calls ``before`` right before its command and ``after`` once it knows how the send ended.

WHO IS ACTING is the turn's (``kernel_door.acting``): every authenticated entry point notes it (``kernel_door.note_actor``).
With nobody noted the command is AUTOMATIC (an alarm's music, the discovery jobs, a routine): not asked, not told.

MUSIC has two kinds of command, by the closed verb it maps to: QUIET (stopping or turning down, ``MUSIC_QUIET``: made first,
told afterwards, the kernel can neither delay nor refuse it) and the rest (asked first; a refusal is final; kernel down or
slow = the command proceeds, logged ``not_checked``).

HOME CONTROL HAS TWO LEVELS OF PERSON (owner's rule 2026-11-23: "treat kids and guests the same and fully logged in adults as
full control"):

  * FULL        a signed-in adult member, or the panel while an adult's verified voice session is open on it
                (``home_opening.full_adult``; the kernel is asked as THAT adult): everything.
  * RESTRICTED  everyone else who may control the house at all: a child, a guest, the bare shared panel, a voice nobody
                recognised. ONLY the verbs in ``RESTRICTED_MAY``.

``RESTRICTED_MAY`` IS THE ONE TABLE. The kernel decides with it (``labs/zoe-os/zoe_os/home_door.py`` ``RESTRICTED_MAY``); the
copy here is the same line (``tests/test_os_shadow_contract.py`` fails if they differ) and is used for one thing only: what a
restricted person may still do while the kernel cannot be reached. To change what children and guests may do, change that
one line in both files.

A SWITCH THAT IS A LIGHT. Home Assistant's ``switch`` domain is a wiring fact: a wall light on a smart switch is a ``switch.*``
entity, and so are a heater, a pump and a kettle plug. So a switch is restricted-level ONLY when the household has LISTED it
as a light: ``ZOE_HOME_LIGHT_SWITCHES``, a comma-separated list of ``switch.*`` / ``input_boolean.*`` entity ids in zoe-data's
environment (empty by default; ids of any other domain in it are ignored, so a lock can never be listed in). A listed one is
class ``lightswitch`` (on / off / toggle), in the table; an unlisted switch stays class ``switch``, a full adult's. It is an
explicit list on purpose: Zoe's own guess from a device's NAME (``smart_home_service._entity_domain``) decides what she CALLS
a thing, never who may switch it.

A command becomes a verb by what it IS (``home_command``), never by a device's name, and only a command that is exactly a
restricted kind gets a restricted verb: every entity it names is a light (or every one a listed light switch, or every one a media player), it names them one by
one (no area, no "all"), and its (domain, service) pair is a listed one (``home_opening.OWN_STATE_SERVICES``). A scene or a
script gets ``scene.lights`` only when Zoe has READ it and every step names a light (``home_runnables.lights_only``).

WHAT HAPPENS, in order, for a command somebody is acting for:
  1. ``home_opening.refused`` (in ``home_control.send``, on whatever this flag says) has already let it through.
  2. QUIET (``HOME_QUIET``: a light's or a listed light switch's ``turn_off``; a media player's ``turn_off``, pause or stop): made first, told afterwards.
     Turning something off is never held up or refused. Both are in the restricted table, so nobody is let through by this
     who the table would stop.
  3. Everything else is ASKED FIRST. The kernel's refusal is FINAL (``HomeRefused``).
  4. The kernel could not be reached (down or slow):
       * a SECURE verb (``home_secure``: a lock or a cover that is not being closed, a command that names no target or is not
         a listed pair, a scene that opens something or cannot be read): NO, for everyone (``unavailable``);
       * a restricted person: only ``RESTRICTED_MAY`` proceeds, the rest is NO (``adults_only``);
       * a full adult, anything not secure: proceeds, logged ``not_checked``.

With nobody acting the command is automatic: the kernel is not asked (step 1 still ran, and refuses anything adult-only).

Only ids and closed codes cross: the verb, the acting member's id (or the panel), the speaker's or entity's id. Never a name.
"""
from __future__ import annotations

import re
from typing import Any, Optional

import kernel_door
import os_shadow

_ID = re.compile(r"[A-Za-z0-9._:@_-]{1,80}\Z")         # what the kernel accepts as an id; anything else is not sent
TOLD = "told"                                           # ``before`` answered: made first, tell the kernel afterwards


class MusicRefused(kernel_door.Refused):
    """The kernel refused this music action. FINAL: the command was not sent."""

    area = "music"
    lines = {"unknown_person": "I don't know who is asking, so I can't change the music."}
    fallback = "I'm not allowed to change the music."


class HomeRefused(kernel_door.Refused):
    """The kernel refused this command to the house (or could not be asked about one that opens it). FINAL: nothing was sent."""

    area = "home"
    lines = {
        "adults_only": "That one needs a grown-up, so I haven't done it.",
        "unknown_person": "I don't know who is asking, so I can't control the house.",
        "unavailable": "I can't check who may open that right now, so I haven't done it.",
    }
    fallback = "I'm not allowed to do that in the house."


# ── music: Music Assistant command -> verb ──────────────────────────────────────────────────────────────────────────────────
_MUSIC_EXACT = {
    "player_queues/pause": "music.stop", "player_queues/stop": "music.stop",
    "players/cmd/volume_down": "music.quieter", "players/cmd/volume_set": "music.quieter",      # a set level: direction unknown
    "players/cmd/volume_up": "music.louder",
    "player_queues/play": "music.play", "player_queues/play_pause": "music.play", "player_queues/next": "music.play",
    "player_queues/previous": "music.play", "player_queues/play_media": "music.play", "player_queues/play_index": "music.play",
    "player_queues/seek": "music.play", "player_queues/transfer": "music.play", "player_queues/shuffle": "music.play",
    "player_queues/repeat": "music.play", "player_queues/dont_stop_the_music": "music.play",
    "players/cmd/set_members": "music.play", "players/cmd/group": "music.play", "players/cmd/ungroup": "music.play",
    "player_queues/move_item": "music.queue", "player_queues/delete_item": "music.queue", "player_queues/clear": "music.queue",
    "player_queues/save_as_playlist": "music.library", "music/favorites/add_item": "music.library",
    "music/favorites/remove_item": "music.library", "music/playlists/add_playlist_tracks": "music.library",
    "music/playlists/remove_playlist_tracks": "music.library", "music/playlists/create_playlist": "music.library",
}
MUSIC_QUIET = ("music.stop", "music.quieter")


def music_verb(command: str, args: dict) -> Optional[str]:
    """The verb of a Music Assistant command, or None when it is not an action (a read, a search, provider set-up). A command
    of the two action families that is not listed is still an action: ``music.play`` (asked first), never silently unasked."""
    if command == "players/cmd/volume_mute":
        return "music.stop" if args.get("muted") else "music.louder"
    if command == "players/cmd/power":                 # only switching a speaker OFF is a stop; on (or unsaid) is asked first
        return "music.stop" if args.get("powered") is False else "music.play"
    if command in _MUSIC_EXACT:
        return _MUSIC_EXACT[command]
    if command.startswith("players/cmd/") or (command.startswith("player_queues/") and command not in ("player_queues/all", "player_queues/items")):
        return "music.play"
    return None


# ── home: bridge command -> verb ───────────────────────────────────────────────────────────────────────────────────────────
_CLASS_OF = {"light": "light", "switch": "switch", "input_boolean": "switch", "fan": "switch", "climate": "climate",
             "water_heater": "climate", "humidifier": "climate", "cover": "cover", "valve": "cover", "lock": "lock",
             "alarm_control_panel": "lock", "scene": "scene", "script": "scene", "automation": "scene", "media_player": "media"}
#: a service -> its act. ``off`` is QUIET for a light and a media player (``HOME_QUIET``), so it is only what turns a thing OFF;
#: pausing or stopping is off for a MEDIA PLAYER only (``_MEDIA_OFF``). Anything not listed is ``set``.
_ACT_OF = {"turn_on": "on", "media_play": "on", "turn_off": "off", "media_pause": "off",
           "media_stop": "off", "open_cover": "open", "open": "open", "unlock": "open",
           "open_valve": "open", "alarm_disarm": "open", "close_cover": "close", "close": "close", "lock": "close",
           "close_valve": "close", "alarm_arm_away": "close", "alarm_arm_home": "close", "alarm_arm_night": "close"}
_MEDIA_OFF = ("media_pause", "media_stop")                 # "off" for a media player only; for any other class: ``set``
HOME_QUIET = ("light.off", "lightswitch.off", "media.off")
SECURE_CLASSES = ("lock", "cover")
#: THE ONE TABLE: what the household's RESTRICTED level (children, guests, the bare panel, an unrecognised voice) may do in the
#: house. The same line as ``labs/zoe-os/zoe_os/home_door.py`` ``RESTRICTED_MAY`` (the kernel's, which decides). Lights on / off /
#: brightness / colour; quiet stops of a media player (off, pause, stop; volume down, mute); a scene PROVED to be lights only.
RESTRICTED_MAY = frozenset({"light.on", "light.off", "light.set", "lightswitch.on", "lightswitch.off", "lightswitch.set",
                            "media.off", "media.quieter", "scene.lights"})
#: the only domains whose entities the household can list as lights (``ZOE_HOME_LIGHT_SWITCHES``)
LIGHT_SWITCH_DOMAINS = ("switch", "input_boolean")
_LISTED_ID = re.compile(r"(?:%s)\.[a-z0-9_]+\Z" % "|".join(LIGHT_SWITCH_DOMAINS))


def light_switches() -> frozenset:
    """The switches the household has listed as lights (read per call: a flag read; nothing cached). Anything in the list that
    is not one plain ``switch.*`` / ``input_boolean.*`` id is ignored."""
    from typed_env import env_list

    return frozenset(i for i in (str(x).strip().lower() for x in env_list("ZOE_HOME_LIGHT_SWITCHES")) if _LISTED_ID.match(i))


#: could not tell what it reaches, or it could open something: never sent while the kernel cannot be asked (``home_secure``)
UNSEEN, SCENE_OPENS, SCENE_LIGHTS, QUIETER = "other.open", "scene.open", "scene.lights", "media.quieter"


def _class_of(entity_id: str) -> str:
    return _CLASS_OF.get(entity_id.partition(".")[0].strip().lower(), "other")


def home_secure(verb: str) -> bool:
    """Could this open the house, or reach something unseen? A lock or a cover and any act but closing it; any ``open``."""
    cls, _, act = verb.partition(".")
    return act == "open" or (cls in SECURE_CLASSES and act != "close")


def _quieter(action: str, data: Any) -> bool:
    """Turning a speaker DOWN: ``volume_down``, or a mute that says it mutes. A set level (direction unknown) and an unmute
    are not."""
    if action == "volume_down":
        return True
    return action == "volume_mute" and isinstance(data, dict) and data.get("is_volume_muted") is True


async def home_command(path: str, body: dict, *, full: Any = None) -> tuple[str, str]:
    """``(verb, entity id)`` of a bridge command, by what it IS. Never raises. ``full``: ``async () -> bool``, is the caller a
    full adult (asked only for a scene or script; None: nobody is, every scene is read).

    A lock or a cover ANYWHERE in it (the path's entity or the service's own ``data.entity_id``, one id or several) makes it
    that lock's or cover's command, as ``home_opening.opens`` reads it: never the lamp in the path. Otherwise, in this order:
    a command that names no target one by one (an area, "all", a group; ``home_opening.reaches_unnamed``) or whose (domain,
    service) pair is not a listed one, or that carries a payload (``home_opening.unlisted``), is ``other.open``: what it reaches
    is not known. One that names entities of more than one class is ``other.set``. A scene, script or automation is read
    (``home_runnables``): ``scene.open`` when it opens something, cannot be read, or is asked for anything but a plain run;
    ``scene.lights`` when it is turned on and proved lights-only; else ``scene.<act>``. A FULL ADULT's scene is NOT read (the
    adults-only check reads none for an adult either; no extra call to the bridge): it is ``scene.open``, "may open, not
    read", so it is asked first and never run while the kernel cannot be asked. The rest is ``<class>.<act>``."""
    import home_control
    import home_opening
    import home_runnables

    entity, action, data = home_control.command_of(path, body)
    entity, action = str(entity or ""), str(action or "").strip().lower()
    ids = home_opening._ids(entity, data)
    listed = light_switches() if any(i.partition(".")[0] in LIGHT_SWITCH_DOMAINS for i in ids) else frozenset()
    classes = {"lightswitch" if i in listed else _class_of(i) for i in ids}
    secure = [i for i in ids if _class_of(i) in SECURE_CLASSES]
    if secure:
        target = entity if _class_of(entity) in SECURE_CLASSES else secure[0]
        return f"{_class_of(target)}.{_ACT_OF.get(action, 'set') if action not in _MEDIA_OFF else 'set'}", target
    if home_opening.reaches_unnamed(entity, data) or home_opening.unlisted(entity, action, data):
        return UNSEEN, entity
    if len(classes) != 1:
        return "other.set", entity
    cls = classes.pop()
    if cls == "scene":
        if action not in home_runnables.RUN_SERVICES or (full is not None and await full()):
            return SCENE_OPENS, entity
        lights = True
        for i in ids:
            if await home_runnables.verdict(i) != home_runnables.SAFE:
                return SCENE_OPENS, entity
            lights = lights and await home_runnables.lights_only(i)
        if lights and action == "turn_on":
            return SCENE_LIGHTS, entity
        return f"scene.{_ACT_OF.get(action, 'set')}", entity
    if cls == "media" and _quieter(action, data):
        return QUIETER, entity
    act = _ACT_OF.get(action, "set")
    if action in _MEDIA_OFF and cls != "media":
        act = "set"
    return f"{cls}.{act}", entity


# ── the gate both senders use ────────────────────────────────────────────────────────────────────────────────────────────────
async def before(area: str, verb: str, target: Any, *, quiet: bool, secure: bool = False, refused: type = MusicRefused):
    """Right before a command is sent. None: not asked (flag off, or nobody is acting). ``TOLD``-marked tuple: send it, then
    tell the kernel. A ``kernel_door.Decision``: asked (allowed or not checked). Raises ``refused`` when the kernel said no, or
    when a SECURE command could not be checked."""
    if not os_shadow.area_on(area):
        return None
    who = kernel_door.acting()
    if who is None:
        return None
    actor, stamps_at = who
    panel = kernel_door.is_panel(actor)
    ids = {"panel": panel, "target": target if isinstance(target, str) and _ID.match(target) else None, "owner": None,
           "household": True, "stamps_at": stamps_at if stamps_at is not None else os_shadow.stamp_snapshot()}
    person = "" if panel else str(actor)
    if quiet:
        return (TOLD, area, verb, person, ids)
    decision, reason, ask, stamps = await os_shadow.ask_door(area, verb, person, **ids)
    if decision == "refuse":
        raise refused(reason)
    if secure and decision != "allow":
        raise refused("unavailable")
    return kernel_door.Decision(decision, reason, ask, stamps=stamps, area=area)


async def before_home(path: str, body: dict, *, user: Any = "turn", request: Any = None):
    """The home door, right before a command is sent (module docstring, "WHAT HAPPENS"). The caller has already passed
    ``home_opening.refused``. Returns what ``after`` takes; raises ``HomeRefused`` when nothing may be sent."""
    who = kernel_door.acting()
    if who is None:
        return None
    import home_opening

    actor, stamps_at = who
    panel = kernel_door.is_panel(actor)
    known: list = []                        # the caller's level, worked out at most once and only when it decides something

    async def full() -> Any:
        if not known:
            known.append(await home_opening.full_adult(user, request))
        return known[0]

    if panel and await full():              # an adult's verified voice session on this panel: the kernel is asked as that adult
        actor, panel = await full(), False
    verb, target = await home_command(path, body, full=full)
    ids = {"panel": panel, "target": target if isinstance(target, str) and _ID.match(target) else None, "owner": None,
           "household": True, "stamps_at": stamps_at if stamps_at is not None else os_shadow.stamp_snapshot()}
    person = "" if panel else str(actor)
    if verb in HOME_QUIET:
        return (TOLD, "home", verb, person, ids)
    decision, reason, ask, stamps = await os_shadow.ask_door("home", verb, person, **ids)
    if decision == "refuse":
        raise HomeRefused(reason)
    if decision != "allow":                 # the kernel could not be asked
        if home_secure(verb):
            raise HomeRefused("unavailable")
        if verb not in RESTRICTED_MAY and not await full():
            raise HomeRefused("adults_only")
    return kernel_door.Decision(decision, reason, ask, stamps=stamps, area="home")


def after(asked: Any, ok: bool) -> None:
    """Once the sender knows how its command ended. Never raises, never waits."""
    if asked is None:
        return
    if isinstance(asked, tuple) and asked and asked[0] == TOLD:
        if ok:
            _, area, verb, person, ids = asked
            os_shadow.record_door(area, verb, person, **ids)
        return
    kernel_door.wrote(asked, "done" if ok else "failed")
