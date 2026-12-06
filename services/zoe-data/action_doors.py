"""The Zoe OS doors for the two ACTION areas, music and home control (``ZOE_OS_MUSIC=kernel``, ``ZOE_OS_HOME=kernel``; default
off; docs/knowledge/zoe-os-music-home-door.md).

Nothing is stored for either area: an action is an outbound command, and each area has ONE sender (``music_service._ma_response``;
``home_control.send``). Each sender calls ``before`` right before its command and ``after`` once it knows how the send ended.

WHO IS ACTING is the turn's (``kernel_door.acting``): every authenticated entry point notes it (``kernel_door.note_actor``).
With nobody noted the command is AUTOMATIC (an alarm's music, the discovery jobs, a routine): not asked, not told.

MUSIC has two kinds of command, by the closed verb it maps to: QUIET (stopping or turning down, ``MUSIC_QUIET``: made first,
told afterwards, the kernel can neither delay nor refuse it) and the rest (asked first; a refusal is final; kernel down or
slow = the command proceeds, logged ``not_checked``).

HOME CONTROL: WHO IS ASKING, AND WHO THE DEVICE IS FOR (owner's standing rule 2026-12-01: "permissions for individual items
will be determined by settings"):

  * FULL        a signed-in adult member, or the panel while an adult's verified voice session is open on it
                (``home_opening.full_adult``; the kernel is asked as THAT adult): everything.
  * otherwise   a child (level ``household``), or a guest, the bare shared panel, a voice nobody recognised (level ``guest``):
                ONLY what ``restricted_may`` allows, and only on a device whose setting opens it to them. CLOSING a lock or a
                cover (lock, close, arm, stop: ``home_opening.CLOSING``) is open to them whatever is set, as it is on main
                with the door off; unlocking, opening and disarming never are.

WHAT A DEVICE IS AND WHO IT IS FOR is the household's to say, per device (``home_devices``; set by an adult on the panel or
the phone): ``kind`` (light | fan | plug | heating | media | cover | lock | other) and ``who`` (everyone | household | adults;
each kind has a default). Both cross to the kernel as CLOSED CODES inside the verb, ``<kind>.<act>.<who>``
(``heating.set.household``); nothing else about the device does. A lock or a cover is ALWAYS ``adults``, whatever is set.

``RESTRICTED_MAY`` IS THE ONE TABLE of ``<kind>.<act>`` someone who is not a full adult may ever do, and ``restricted_may`` the
one rule: the verb's ``<kind>.<act>`` is in the table, the target can be that kind, AND the device is open to the actor
(``open_to``: ``everyone`` opens it to both levels, ``household`` to a child; a speaker's quiet stops, ``QUIET_FREE``, and
closing a lock or a cover, ``CLOSE_FREE``, whoever it is for). The kernel decides with its own copy
(``labs/zoe-os/zoe_os/home_door.py``); the copy here is the same lines
(``tests/test_os_shadow_contract.py`` fails if they differ, verb by verb) and is used for one thing only: what someone who is
not a full adult may still do while the kernel cannot be reached, and then at the STRICTEST level (``guest``: only a device
for ``everyone``), because production does not keep the roster's roles.

A command becomes a verb by what it IS (``home_command``), never by a device's name, and only a command that is exactly a
restricted kind gets a restricted verb: every device it names has the same kind, it names them one by one (no area, no
"all"), and its (domain, service) pair is a listed one (``home_opening.OWN_STATE_SERVICES``). Several devices in one command
carry the STRICTEST ``who`` among them. A scene or a script gets ``scene.lights.<who>`` only when Zoe has READ it and
every step names a light (``home_runnables.lights_only``); ``<who>`` is the strictest setting of those lights, so a scene is
never a way round a lamp kept for adults.

WHAT HAPPENS, in order, for a command somebody is acting for:
  1. ``home_opening.refused`` (in ``home_control.send``, on whatever this flag says) has already let it through.
  2. QUIET (``home_quiet``: turning OFF a light that is for everyone; a media player's ``turn_off``, pause or stop): made
     first, told afterwards. Every quiet verb is one a restricted person may do, so nobody is let through by this whom the
     table would stop (an adults-only light's turn-off is asked first).
  3. Everything else is ASKED FIRST. The kernel's refusal is FINAL (``HomeRefused``).
  4. The kernel could not be reached (down or slow):
       * a SECURE verb (``home_secure``: a lock or a cover that is not being closed, a command that names no target or is not
         a listed pair, a scene that opens something or cannot be read): NO, for everyone (``unavailable``);
       * a restricted person: only what ``restricted_may`` allows proceeds, the rest is NO (``adults_only``);
       * a full adult, anything not secure: proceeds, logged ``not_checked``.

With nobody acting the command is automatic: the kernel is not asked (step 1 still ran, and refuses anything adult-only).

Only ids and closed codes cross: the verb, the acting member's id (or the panel), the speaker's or entity's id. Never a name.
A SCENE's id (and a script's, an automation's) IS its name as someone in the house typed it (``scene.<the name>``), so it never
crosses: the target of that class is the closed code ``<domain>.any`` (``NAMED_BY_A_PERSON``). The record says who ran a
scene, not which.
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
        # who may use a device is a setting (``home_devices``): say where it is changed
        "adults_only": "That one needs a grown-up, so I haven't done it. An adult can allow it in the device settings.",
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
#: a service -> its act. Pausing or stopping is ``off`` for a MEDIA PLAYER only (``_MEDIA_OFF``). Anything not listed is ``set``.
_ACT_OF = {"turn_on": "on", "media_play": "on", "turn_off": "off", "media_pause": "off",
           "media_stop": "off", "open_cover": "open", "open": "open", "unlock": "open",
           "open_valve": "open", "alarm_disarm": "open", "close_cover": "close", "close": "close", "lock": "close",
           "close_valve": "close", "alarm_arm_away": "close", "alarm_arm_home": "close", "alarm_arm_night": "close"}
_MEDIA_OFF = ("media_pause", "media_stop")                 # "off" for a media player only; for any other kind: ``set``
SECURE_KINDS = ("lock", "cover")
#: open whoever the device is for: stopping or turning down a speaker (the same line as the kernel's ``QUIET_FREE``)
QUIET_FREE = frozenset({"media.off", "media.quieter"})
#: open whoever the device is for: SECURING the house, closing a lock or a cover (a lock or a cover is always ``adults``, so no
#: setting can open it). A secure command is ``close`` exactly when its service is in ``home_opening.CLOSING`` (lock, close,
#: arm, stop a cover; ``_home_command``), so the door ON lets the same callers close as main does with it off (``home_opening``:
#: "Lock, close and arm stay open to everyone who may control the house"). The same line as the kernel's ``CLOSE_FREE``.
CLOSE_FREE = frozenset({"lock.close", "cover.close"})
#: THE ONE TABLE: the ``<kind>.<act>`` someone who is not a full adult (a child, a guest, the bare panel, an unrecognised voice)
#: may EVER do, when the device's setting opens it to them (``open_to``). The same line as ``labs/zoe-os/zoe_os/home_door.py``
#: ``RESTRICTED_MAY`` (the kernel's, which decides): every everyday act of a kind that cannot open the house (on, off, set: a
#: light's brightness, the heating's temperature or mode, a speaker's volume), a speaker turned down, a scene PROVED lights only,
#: and closing a lock or a cover (``CLOSE_FREE``). Never unlocking, opening or disarming.
RESTRICTED_MAY = frozenset({*(f"{k}.{a}" for k in ("light", "fan", "plug", "heating", "media", "other")
                              for a in ("on", "off", "set")), "media.quieter", "scene.lights", *CLOSE_FREE})
#: who a device may be for, widest first (``home_devices``), and the two levels of someone who is not a full adult
WHOS = ("everyone", "household", "adults")
HOUSEHOLD, GUEST_LEVEL = "household", "guest"
#: could not tell what it reaches, or it could open something: never sent while the kernel cannot be asked (``home_secure``)
UNSEEN, MIXED, SCENE_OPENS, SCENE_LIGHTS = "unseen.open", "mixed.set", "scene.open", "scene.lights"   # + ".<who>"


def open_to(actor: Optional[str], level: str, kind: str, act: str, who: str) -> bool:
    """Is a device of this ``kind``, which the household says is for ``who``, open for ``act`` to this actor (someone who is
    not a full adult, at ``level``: ``household`` for a child, ``guest`` for a guest or the bare panel)? THE ONE PLACE that
    answers it (the same as the kernel's ``home_door.open_to``). A per-person grant or denial belongs HERE and nowhere else."""
    if f"{kind}.{act}" in QUIET_FREE or f"{kind}.{act}" in CLOSE_FREE or who == "everyone":
        return True
    return who == HOUSEHOLD and level == HOUSEHOLD


#: an entity id's own domain -> the kind it IS whatever anyone says (the same table as the kernel's ``home_door.DOMAIN_KIND``).
#: A ``switch`` / ``input_boolean`` is absent on purpose: it is whatever the household says it is (``home_devices``).
DOMAIN_KIND = {"light": "light", "fan": "fan", "climate": "heating", "water_heater": "heating", "humidifier": "heating",
               "media_player": "media", "cover": "cover", "valve": "cover", "lock": "lock", "alarm_control_panel": "lock",
               "scene": "scene", "script": "scene", "automation": "scene"}
#: domains the household may call any kind (a wall light on a smart switch is a ``switch.*``)
ASSIGNABLE_DOMAINS = ("switch", "input_boolean")
#: the class whose ids are a person's words (a scene's id IS its name): never the kernel's target, ``<domain>.any`` instead
NAMED_BY_A_PERSON = "scene"


def fits(kind: str, target: Any) -> bool:
    """Can the thing this id names BE of this kind? Its own domain says (``DOMAIN_KIND``), or the household may call it any
    kind (``ASSIGNABLE_DOMAINS``). No id, or a domain neither table holds: no (the strictest case, adults only). The same as
    the kernel's ``home_door.fits``: the kind is never taken on the caller's word alone."""
    if not isinstance(target, str) or "." not in target:
        return False
    domain = target.partition(".")[0].strip().lower()
    return domain in ASSIGNABLE_DOMAINS or DOMAIN_KIND.get(domain) == kind


def _closed(entity_id: str) -> str:
    """The target sent for a scene, a script or an automation: its domain and a closed word, nothing of its id."""
    domain = str(entity_id or "").partition(".")[0].strip().lower()
    return f"{domain if DOMAIN_KIND.get(domain) == NAMED_BY_A_PERSON else 'scene'}.any"


def restricted_may(verb: str, actor: Optional[str] = None, target: Any = None, level: str = GUEST_LEVEL) -> bool:
    """May someone who is not a full adult (at ``level``; default the strictest) do this, to this target? THE ONE RULE (the
    same as the kernel's ``home_door.restricted_may``): the table, the target can be that kind (``fits``), and the device is
    open to the actor (``open_to``)."""
    kind, _, rest = verb.partition(".")
    act, _, who = rest.partition(".")
    if f"{kind}.{act}" not in RESTRICTED_MAY or not fits(kind, target):
        return False
    return not who or open_to(actor, level, kind, act, who)


def home_quiet(verb: str, target: Any = None) -> bool:
    """Made first, told afterwards: turning OFF a light or a media player that a restricted person may turn off."""
    kind, _, rest = verb.partition(".")
    return rest.partition(".")[0] == "off" and kind in ("light", "media") and restricted_may(verb, None, target)


def home_secure(verb: str) -> bool:
    """Could this open the house, or reach something unseen? A lock or a cover and any act but closing it; any ``open``."""
    kind, _, rest = verb.partition(".")
    act = rest.partition(".")[0]
    return act == "open" or (kind in SECURE_KINDS and act != "close")


def _quieter(action: str, data: Any) -> bool:
    """Turning a speaker DOWN: ``volume_down``, or a mute that says it mutes. A set level (direction unknown) and an unmute
    are not."""
    if action == "volume_down":
        return True
    return action == "volume_mute" and isinstance(data, dict) and data.get("is_volume_muted") is True


async def _home_command(path: str, body: dict, *, full: Any = None) -> tuple[str, str]:
    """``(verb, entity id)`` of a bridge command, by what it IS. Never raises. ``full``: ``async () -> bool``, is the caller a
    full adult (asked only for a scene or script; None: nobody is, every scene is read).

    Each device's kind and who are the household's (``home_devices.facts``; an entity whose domain is a lock, an alarm panel, a
    cover or a valve is always that). A lock or a cover ANYWHERE in the command (the path's entity or the service's own
    ``data.entity_id``, one id or several) makes it that lock's or cover's command, as ``home_opening.opens`` reads it: never
    the lamp in the path. Otherwise, in this order: a command that names no target one by one (an area, "all", a group;
    ``home_opening.reaches_unnamed``) or whose (domain, service) pair is not a listed one, or that carries a payload
    (``home_opening.unlisted``), is ``unseen.open``: what it reaches is not known. One that names devices of more than one kind
    is ``mixed.set``. A scene, script or automation is read (``home_runnables``): ``scene.open`` when it opens something, cannot
    be read, or is asked for anything but a plain run; ``scene.lights.<who>`` when it is turned on and proved lights-only (the
    STRICTEST setting of the lights it touches, ``home_runnables.light_members``; a member it cannot list: adults); else
    ``scene.<act>``. A FULL ADULT's scene is NOT read (the adults-only check reads none for an adult either; no extra call to
    the bridge): it is ``scene.open``, "may open, not read", so it is asked first and never run while the kernel cannot be
    asked. The rest is ``<kind>.<act>.<who>``, for ``everyone`` only when every device named is."""
    import home_control
    import home_devices
    import home_opening
    import home_runnables

    entity, action, data = home_control.command_of(path, body)
    entity, action = str(entity or ""), str(action or "").strip().lower()
    ids = home_opening._ids(entity, data)
    runnable = [i for i in ids if i.partition(".")[0] in home_opening.RUNNABLE_DOMAINS]
    known = await home_devices.facts([i for i in ids if i not in runnable]) if len(runnable) < len(ids) else {}
    kinds = {"scene" if i in runnable else known[i][0] for i in ids}
    secure = [i for i in ids if i in known and known[i][0] in SECURE_KINDS]
    if secure:
        target = entity if entity.strip().lower() in secure else secure[0]
        # ``close`` is exactly the adults-only check's closing direction (``home_opening.CLOSING``: lock, close, arm, stop)
        act = "close" if action in home_opening.CLOSING else (_ACT_OF.get(action, "set") if action not in _MEDIA_OFF else "set")
        return f"{known[target.strip().lower()][0]}.{act}.adults", target
    if home_opening.reaches_unnamed(entity, data) or home_opening.unlisted(entity, action, data):
        return UNSEEN, entity
    if len(kinds) != 1:
        return MIXED, entity
    kind = kinds.pop()
    if kind == "scene":
        if action not in home_runnables.RUN_SERVICES or (full is not None and await full()):
            return SCENE_OPENS, _closed(entity)
        lights = True
        for i in ids:
            if await home_runnables.verdict(i) != home_runnables.SAFE:
                return SCENE_OPENS, _closed(entity)
            lights = lights and await home_runnables.lights_only(i)
        if lights and action == "turn_on":
            # every light it touches, by its OWN setting: the scene carries the STRICTEST of them, so a lights-only scene
            # is never a way round an adults-only lamp (a member Zoe cannot list makes it adults)
            members: set = set()
            for i in ids:
                got = await home_runnables.light_members(i)
                if not got:
                    return f"{SCENE_LIGHTS}.adults", _closed(entity)
                members.update(got)
            settings = await home_devices.facts(sorted(members))
            who = max((settings[m][1] for m in settings), key=WHOS.index, default="adults")
            return f"{SCENE_LIGHTS}.{who}", _closed(entity)
        return f"scene.{_ACT_OF.get(action, 'set')}", _closed(entity)
    who = max((known[i][1] for i in ids), key=WHOS.index)      # the STRICTEST of the devices named
    if kind == "media" and _quieter(action, data):
        return f"media.quieter.{who}", entity
    act = _ACT_OF.get(action, "set")
    if action in _MEDIA_OFF and kind != "media":
        act = "set"
    return f"{kind}.{act}.{who}", entity


async def home_command(path: str, body: dict, *, full: Any = None) -> tuple[str, str]:
    """``(verb, target)`` of a bridge command (``_home_command``). Whatever the verb, a command on the SCENE path, or one
    whose target is a scene, a script or an automation, crosses with the closed code ``<domain>.any`` as its target: such an
    id is the name someone typed for it, and it never reaches the kernel (``_closed``). Never raises."""
    import home_control

    verb, target = await _home_command(path, body, full=full)
    if path == home_control.SCENE or DOMAIN_KIND.get(str(target or "").partition(".")[0].strip().lower()) == NAMED_BY_A_PERSON:
        target = _closed(target)
    return verb, target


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
           "household": True, "stamps_at": stamps_at if stamps_at is not None else kernel_door.held_or_now()}
    person = "" if panel else str(actor)
    if quiet:
        return (TOLD, area, verb, person, ids)
    decision, reason, ask, stamps = await os_shadow.ask_door(area, verb, person, **ids)
    if decision == "refuse":
        raise refused(reason)
    if secure and decision != "allow":
        raise refused("unavailable")
    return kernel_door.Decision(decision, reason, ask, stamps=stamps, area=area)


def may_have_landed(exc: BaseException) -> bool:
    """A sender's transport error that happened AFTER the request left: the command may have been carried out, so its ask is
    NOT reported ``failed`` (it stays open and the kernel closes it ``uncertain``). That is a timeout or a broken connection
    while writing the request or reading the reply, or a malformed reply. An error before anything was sent (could not
    connect, connect timeout, no pool slot) is a known non-delivery and is ``failed``."""
    import httpx

    return isinstance(exc, (httpx.ReadTimeout, httpx.WriteTimeout, httpx.ReadError, httpx.WriteError, httpx.RemoteProtocolError))


async def before_home(path: str, body: dict, *, user: Any = "turn", request: Any = None):
    """The home door, right before a command is sent (module docstring, "WHAT HAPPENS"). The caller has already passed
    ``home_opening.refused``. Returns what ``after`` takes; raises ``HomeRefused`` when nothing may be sent."""
    who = kernel_door.acting()
    if who is None:
        return None
    import home_opening

    actor, stamps_at = who
    # WHO the kernel is asked as, and whether the caller is FULL, is ONE rule: ``home_opening.decide`` (the same call the
    # adults-only check and the settings writes make), for this command's class (``secure``: it could open the house).
    level = await home_opening.decide(user, request, secure=False)

    async def full() -> Any:
        return level.full

    verb, target = await home_command(path, body, full=full)
    if home_secure(verb):
        level = await home_opening.decide(user, request, secure=True)
    if home_opening.voice_turn_noted(request):
        # a VOICE turn: the speaker the voice path verified (or the PIN it follows) is the home door's asker, read from the
        # home door's OWN per-turn note; the shared actor (what every other door reads) stays exactly main's
        actor = level.asker or "guest"
    elif kernel_door.is_panel(actor) and level.full:       # touch on the panel inside an adult's voice session (as on main)
        actor = level.full
    panel = kernel_door.is_panel(actor)
    ids = {"panel": panel, "target": target if isinstance(target, str) and _ID.match(target) else None, "owner": None,
           "household": True, "stamps_at": stamps_at if stamps_at is not None else kernel_door.held_or_now()}
    person = "" if panel else str(actor)
    if home_quiet(verb, target):
        return (TOLD, "home", verb, person, ids)
    decision, reason, ask, stamps = await os_shadow.ask_door("home", verb, person, **ids)
    if decision == "refuse":
        raise HomeRefused(reason)
    if decision != "allow":                 # the kernel could not be asked
        if home_secure(verb):
            raise HomeRefused("unavailable")
        if not restricted_may(verb, None if panel else str(actor), target) and not level.full:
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
