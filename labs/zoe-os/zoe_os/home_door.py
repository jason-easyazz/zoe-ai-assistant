"""The home-control area of the door: the kernel decides and records a member's command to the house (a light, a plug, the
heating, a cover, a lock, a scene, a media player). Nothing is stored for it: the command goes to Home Assistant, sent by
production. No device name, room name or scene name reaches this process: the verb, who asked, and the entity id.

THE VERB IS CLOSED CODES ONLY. For a device: ``<kind>.<act>.<who>``.
  * ``kind``  what the household says the device IS: ``light``, ``fan``, ``plug``, ``heating``, ``media``, ``cover``, ``lock``,
              ``other`` (production holds that table; a wall light on a smart switch is a ``light``);
  * ``act``   ``on``, ``off``, ``set``, ``open``, ``close`` (and ``quieter``, a media player turned down or muted);
  * ``who``   who the household's admin says the device is for: ``everyone``, ``household`` or ``adults`` (a SETTING per
              device, owner's standing rule 2026-12-01: "permissions for individual items will be determined by settings").
A ``cover`` or a ``lock`` is ALWAYS for adults: ``cover.*.everyone`` / ``.household`` and ``lock.*.everyone`` / ``.household``
are not verbs, so an ask that claims one is a protocol fault, rejected before anything is read or written (the integrity rule
no setting loosens: what opens the house needs a verified adult). Beside the devices: ``scene.<act>`` (a scene or
script), ``scene.lights.<who>`` (one production has READ and proved to touch lights only, with the strictest setting of
its lights), ``scene.open`` (one that opens something
or was not read), ``unseen.open`` (a command whose reach production could not tell: no target named, or not a known kind) and
``mixed.set`` (devices of more than one kind in one command).

WHO IS ASKING, and what the device's setting opens to them:

    who is asking                                     what
    an adult on the roster (FULL)                     everything
    a child on the roster (level ``household``)       ``restricted_may``: the device is for ``household`` or ``everyone``
    a guest member, the shared panel (``guest``)      ``restricted_may``: the device is for ``everyone``
    a child, a guest member, the shared panel         closing a lock or a cover (``CLOSE_FREE``), whoever it is for: securing
                                                      the house is open to everyone who may control it (as main, flag off)
    not on the roster                                 refuse unknown_person (a member TAKEN OFF it too: never a guest;
                                                      the door hands this table only THAT kernel's current roster)

``RESTRICTED_MAY`` IS THE ONE TABLE of ``<kind>.<act>`` someone who is not a full adult may ever do (every everyday act that
cannot open the house, closing a lock or a cover included), and ``restricted_may`` the one rule: the verb's ``<kind>.<act>`` is
in the table, the target can BE that kind (``fits``), AND the device is open to the actor (``open_to``: its setting, or a
speaker's quiet stops, ``QUIET_FREE``, and closing a lock or a cover, ``CLOSE_FREE``, which are open whoever it is for). A
per-person grant or denial plugs in at ``open_to`` and nowhere else. Production keeps the same lines (``services/zoe-data/action_doors.py``; a contract test fails if the two disagree on any verb) for one purpose: what
someone who is not a full adult may still do while this kernel cannot be reached (production then holds everyone to the
strictest level, ``guest``).

SAYING WHAT A DEVICE IS AND WHO IT IS FOR is a change like any other: ``device.set.<kind>.<who>`` (the new values, closed
codes; the device's id is the target), an ADULT only. ``device.set.<cover|lock>.<everyone|household>`` are not verbs either.

An adult's verified voice session on the panel is asked AS THAT ADULT (production says who; the kernel checks the roster).

THE KIND IS NEVER TAKEN ON THE CALLER'S WORD ALONE. For everyone but an adult the target must be able to BE the verb's kind
(``fits``): an entity id whose own domain says what it is (``DOMAIN_KIND``: a lock, a cover, a light, a media player ...)
must match the verb (``light.on.everyone`` aimed at ``lock.<id>`` is refused ``adults_only``, whoever built the verb); a
``switch.*`` / ``input_boolean.*`` may be any kind (the household says what it is; production holds that table). An id whose
domain neither table holds, or no id at all, is the STRICTEST case: an adult only. A scene's, script's or automation's
target is the closed code ``<domain>.any`` (its id is the name someone typed): its domain still says it is a scene.

TWO SAFETY RULES LIVE IN PRODUCTION, and the verbs are shaped so it can keep them without knowing a device's name:
  * turning OFF a light that is for everyone, or stopping a media player, is never held up: made first, told afterwards;
  * anything that could OPEN the house or reach something unseen (``opens``) is ALWAYS asked first, and a kernel that cannot
    be reached means NO. It is the one place where "kernel down" refuses a full adult instead of proceeding.
"""
from __future__ import annotations

from .capability import ADULT, CHILD
from .door import ADULTS_ONLY, PANEL, PRIVATE, UNKNOWN_PERSON, Area
from .spine import Decision

KINDS = ("light", "fan", "plug", "heating", "media", "cover", "lock", "other")
ACTS = ("on", "off", "set", "open", "close")
#: who the household says a device is for, widest first: ``everyone`` (a child, a guest and the bare panel too), ``household``
#: (the members: adults and children, not a guest or the bare panel), ``adults`` (a full adult only)
WHOS = ("everyone", "household", "adults")
SECURE_KINDS = ("lock", "cover")                 # ALWAYS adults: ``<secure kind>.*.<anything but adults>`` is not a verb
SET_DEVICE = "device.set"


def _settable(kind: str, who: str) -> bool:
    """Is ``who`` a setting a device of this kind can have? A secure kind is for adults and nothing else (the integrity rule an
    admin cannot loosen: what opens the house needs a verified adult)."""
    return who == "adults" or kind not in SECURE_KINDS


#: a device's verbs, the others' (scenes; reach unknown; more than one kind), and the setting of a device's kind and who
DEVICE_VERBS = tuple(f"{k}.{a}.{w}" for k in KINDS for a in (*ACTS, *(("quieter",) if k == "media" else ()))
                     for w in WHOS if _settable(k, w))
#: ``scene.lights.<who>``: a scene or script production READ and proved to touch lights only, carrying the STRICTEST setting
#: of the lights it touches (so a lights-only scene is never a way round an adults-only lamp)
OTHER_VERBS = (*(f"scene.{a}" for a in ACTS), *(f"scene.lights.{w}" for w in WHOS), "unseen.open", "mixed.set")
SET_VERBS = tuple(f"{SET_DEVICE}.{k}.{w}" for k in KINDS for w in WHOS if _settable(k, w))
VERBS = (*DEVICE_VERBS, *OTHER_VERBS, *SET_VERBS)
#: acts open to anyone who may control the house at all, whoever the device is for: stopping or turning down a speaker
#: (stop and silence always work). The same line as production's ``QUIET_FREE``.
QUIET_FREE = frozenset({"media.off", "media.quieter"})
#: SECURING the house, open to anyone who may control it at all, whoever the device is for (a lock or a cover is always
#: ``adults``, so its setting can never open it): locking, closing a cover or a valve, arming an alarm, stopping a cover. The
#: CLOSING direction only (production maps exactly ``home_opening.CLOSING`` to ``close``); unlocking, opening and disarming stay
#: an adult's, whatever is set. The same line as production's ``CLOSE_FREE``; flag off, main lets the same callers do it.
CLOSE_FREE = frozenset({"lock.close", "cover.close"})
#: THE ONE TABLE: the ``<kind>.<act>`` someone who is not a full adult may EVER do, when the device's setting lets them
#: (``open_to``). Every everyday act of every kind that cannot open the house: on, off and set (a light's brightness, the
#: heating's temperature or mode, a speaker's volume), a speaker turned down, a scene PROVED to touch lights only, and closing
#: a lock or a cover (``CLOSE_FREE``). Never any other act on a lock or a cover, never ``open``, never a scene that was not
#: proved, never a command whose reach is unknown. The same line as ``services/zoe-data/action_doors.py`` ``RESTRICTED_MAY``.
RESTRICTED_MAY = frozenset({*(f"{k}.{a}" for k in ("light", "fan", "plug", "heating", "media", "other")
                              for a in ("on", "off", "set")), "media.quieter", "scene.lights", *CLOSE_FREE})
#: an entity id's own domain -> the kind it IS whatever anyone says (the same table as production's
#: ``action_doors.DOMAIN_KIND``, pinned equal by ``services/zoe-data/tests/test_os_shadow_contract.py``)
DOMAIN_KIND = {"light": "light", "fan": "fan", "climate": "heating", "water_heater": "heating", "humidifier": "heating",
               "media_player": "media", "cover": "cover", "valve": "cover", "lock": "lock", "alarm_control_panel": "lock",
               "scene": "scene", "script": "scene", "automation": "scene"}
#: domains the household may call any kind (a wall light on a smart switch is a ``switch.*``)
ASSIGNABLE_DOMAINS = ("switch", "input_boolean")
#: the level of someone who is not a full adult: a member of the household (a child), or a guest / the bare panel
HOUSEHOLD, GUEST_LEVEL = "household", "guest"


def open_to(actor: str | None, level: str, kind: str, act: str, who: str) -> bool:
    """Is a device of this ``kind``, which the household says is for ``who``, open for ``act`` to this actor (someone who is
    not a full adult, at ``level``: ``household`` for a child on the roster, ``guest`` for a guest or the bare panel)? THE ONE
    PLACE that answers it. ``everyone`` opens it to both levels, ``household`` to a child only; a speaker's quiet stops and
    closing a lock or a cover are open whoever it is for (``QUIET_FREE``, ``CLOSE_FREE``). A per-person grant or denial
    belongs HERE, and nowhere else."""
    if f"{kind}.{act}" in QUIET_FREE or f"{kind}.{act}" in CLOSE_FREE or who == "everyone":
        return True
    return who == HOUSEHOLD and level == HOUSEHOLD


def restricted_may(verb: str, actor: str | None = None, target: str | None = None, level: str = GUEST_LEVEL) -> bool:
    """May someone who is not a full adult (at ``level``) do this, to this target? THE ONE RULE (module docstring): the table,
    ``fits``, and ``open_to``. ``level`` defaults to the strictest."""
    kind, _, rest = verb.partition(".")
    act, _, who = rest.partition(".")
    if f"{kind}.{act}" not in RESTRICTED_MAY or not fits(kind, target):
        return False
    return not who or open_to(actor, level, kind, act, who)


def opens(verb: str) -> bool:
    """Could this open the house, or reach something unseen? A lock or a cover and anything but closing it; any ``open``."""
    kind, _, rest = verb.partition(".")
    act = rest.partition(".")[0]
    return act == "open" or (kind in SECURE_KINDS and act != "close")


def fits(kind: str, target) -> bool:
    """Can the thing this id names BE of this kind? Its own domain says, or the household may call it any kind. No id, or a
    domain neither table holds: no (an adult only)."""
    if not isinstance(target, str) or "." not in target:
        return False
    domain = target.partition(".")[0].strip().lower()
    return domain in ASSIGNABLE_DOMAINS or DOMAIN_KIND.get(domain) == kind


def decide(people: dict, verb: str, actor: str, *, via: str | None = None, owner: str | None = None,
           visibility: str = PRIVATE, target: str | None = None) -> Decision:
    """The whole permission table (module docstring), one rule per line. ``people``: those on the CURRENT roster (the door
    hands only them, ``Door._acting``)."""
    panel = via == PANEL
    who = None if panel else people.get(actor)
    if not panel and who is None:
        return Decision(False, UNKNOWN_PERSON)
    if who is not None and who.role == ADULT:                      # FULL: an adult on the roster
        return Decision(True)
    level = HOUSEHOLD if who is not None and who.role == CHILD else GUEST_LEVEL      # a guest member and the panel: guest
    return Decision(True) if restricted_may(verb, None if panel else actor, target, level) else Decision(False, ADULTS_ONLY)


#: A STOP ALWAYS WORKS, even on a target the kernel is unsure of (``Area.unfenced``): the acts of production's never-held-up
#: quiet stops (``QUIET_FREE``: off, quieter; a media player's pause and stop are ``media.off``), on every kind, except one that
#: could open the house (``opens``: a lock or a cover); and a COVER's stop. The table has no stop act: production sends
#: ``stop_cover`` as ``cover.close`` (``home_opening.CLOSING``), so ``COVER_STOP`` is the one closing act exempted by name
#: (it is in ``CLOSE_FREE``, open to everyone). Locking stays fenced, and so does every other open, set, on or off of a cover.
STOP_ACTS = frozenset(v.partition(".")[2] for v in QUIET_FREE)
COVER_STOP = "cover.close"
UNFENCED = tuple(v for v in VERBS if (v.split(".")[1] in STOP_ACTS and not opens(v)) or v.rpartition(".")[0] == COVER_STOP)
AREA = Area("home", VERBS, decide, target="entity", sees_target=True, fenced=True, unfenced=UNFENCED, guarded=tuple(
    v for v in VERBS if v.partition(".")[0] in SECURE_KINDS or v.startswith(SET_DEVICE + ".")))   # nobody-started work: never these
