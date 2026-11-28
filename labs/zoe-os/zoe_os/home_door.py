"""The home-control area of the door: the kernel decides and records a member's command to the house (a light, a plug, the
heating, a cover, a lock, a scene, a media player). Nothing is stored for it: the command goes to Home Assistant, sent by
production. No device name, room name or scene name reaches this process: the verb, who asked, and the entity id.

THE VERB IS CLOSED CODES ONLY. For a device: ``<kind>.<act>.<who>``.
  * ``kind``  what the household says the device IS: ``light``, ``fan``, ``plug``, ``heating``, ``media``, ``cover``, ``lock``,
              ``other`` (production holds that table; a wall light on a smart switch is a ``light``);
  * ``act``   ``on``, ``off``, ``set``, ``open``, ``close`` (and ``quieter``, a media player turned down or muted);
  * ``who``   who the household says the device is for: ``everyone`` or ``adults``.
A ``cover`` or a ``lock`` is ALWAYS for adults: ``cover.*.everyone`` and ``lock.*.everyone`` are not verbs, so an ask that
claims one is a protocol fault, rejected before anything is read or written. Beside the devices: ``scene.<act>`` (a scene or
script), ``scene.lights`` (one production has READ and proved to touch lights only), ``scene.open`` (one that opens something
or was not read), ``unseen.open`` (a command whose reach production could not tell: no target named, or not a known kind) and
``mixed.set`` (devices of more than one kind in one command).

THE HOUSEHOLD HAS TWO LEVELS (owner's rule 2026-11-23: "treat kids and guests the same and fully logged in adults as full
control"):

    who is asking                                            what
    an adult on the roster (FULL)                            everything
    a child, a guest, the shared panel (RESTRICTED)          only what ``restricted_may`` allows; else refuse adults_only
    not on the roster                                        refuse unknown_person (a member TAKEN OFF it too: never a guest;
                                                             the door hands this table only THAT kernel's current roster)

``RESTRICTED_MAY`` IS THE ONE TABLE of ``<kind>.<act>``, one line, easy to change, and ``restricted_may`` the one rule: the
verb's ``<kind>.<act>`` is in the table AND the device is open to the actor (``open_to(actor, kind, who)``: today, the device
is for ``everyone``; a media player's quiet stops do not depend on who it is for, ``WHO_FREE``). ``who`` is the device's
DEFAULT, not the last word: a later grant or denial for one person or profile plugs in at ``open_to`` and nowhere else. Built default: a light on / off / toggled / brightness / colour, quiet stops of a media player (off,
pause, stop, volume down, mute), and a scene proved lights-only. Nothing secure, no heating, no plug, no other scene or
script, nothing that names no target. Production keeps the same lines (``services/zoe-data/action_doors.py``; a contract test
fails if the two disagree on any verb) for one purpose: what a restricted person may still do while this kernel cannot be
reached.

SAYING WHAT A DEVICE IS AND WHO IT IS FOR is a change like any other: ``device.set.<kind>.<who>`` (the new values, closed
codes; the device's id is the target), an ADULT only. ``device.set.cover.everyone`` and ``device.set.lock.everyone`` are not
verbs either.

An adult's verified voice session on the panel is asked AS THAT ADULT (production says who; the kernel checks the roster).

THE KIND IS NEVER TAKEN ON THE CALLER'S WORD ALONE. For everyone but an adult the target must be able to BE the verb's kind
(``fits``): an entity id whose own domain says what it is (``DOMAIN_KIND``: a lock, a cover, a light, a media player ...)
must match the verb (``light.on.everyone`` aimed at ``lock.<id>`` is refused ``adults_only``, whoever built the verb); a
``switch.*`` / ``input_boolean.*`` may be any kind (the household says what it is; production holds that table). An id whose
domain neither table holds, or no id at all, is the STRICTEST case: an adult only. A scene's, script's or automation's
target is the closed code ``<domain>.any`` (its id is the name someone typed): its domain still says it is a scene.

TWO SAFETY RULES LIVE IN PRODUCTION, and the verbs are shaped so it can keep them without knowing a device's name:
  * turning OFF a light that is for everyone, or a media player, is never held up: it is made first and told afterwards;
  * anything that could OPEN the house or reach something unseen (``opens``) is ALWAYS asked first, and a kernel that cannot
    be reached means NO. It is the one place where "kernel down" refuses a full adult instead of proceeding.
"""
from __future__ import annotations

from .capability import ADULT
from .door import ADULTS_ONLY, PANEL, PRIVATE, UNKNOWN_PERSON, Area
from .spine import Decision

KINDS = ("light", "fan", "plug", "heating", "media", "cover", "lock", "other")
ACTS = ("on", "off", "set", "open", "close")
WHOS = ("everyone", "adults")
SECURE_KINDS = ("lock", "cover")                 # ALWAYS adults: ``<secure kind>.*.everyone`` is not a verb
SET_DEVICE = "device.set"
#: a device's verbs, the others' (scenes; reach unknown; more than one kind), and the setting of a device's kind and who
DEVICE_VERBS = tuple(f"{k}.{a}.{w}" for k in KINDS for a in (*ACTS, *(("quieter",) if k == "media" else ()))
                     for w in WHOS if not (k in SECURE_KINDS and w == "everyone"))
OTHER_VERBS = (*(f"scene.{a}" for a in ACTS), "scene.lights", "unseen.open", "mixed.set")
SET_VERBS = tuple(f"{SET_DEVICE}.{k}.{w}" for k in KINDS for w in WHOS if not (k in SECURE_KINDS and w == "everyone"))
VERBS = (*DEVICE_VERBS, *OTHER_VERBS, *SET_VERBS)
#: THE ONE TABLE: the ``<kind>.<act>`` the RESTRICTED level (a child, a guest, the shared panel with nobody identified) may do.
#: The same line as ``services/zoe-data/action_doors.py`` ``RESTRICTED_MAY``. Change both to change what children and guests may do.
RESTRICTED_MAY = frozenset({"light.on", "light.off", "light.set", "media.off", "media.quieter", "scene.lights"})
#: kinds whose restricted verbs do not depend on who the device is for (the same line as production's ``WHO_FREE``)
WHO_FREE = ("media",)
#: an entity id's own domain -> the kind it IS whatever anyone says (the same table as production's
#: ``action_doors.DOMAIN_KIND``, pinned equal by ``services/zoe-data/tests/test_os_shadow_contract.py``)
DOMAIN_KIND = {"light": "light", "fan": "fan", "climate": "heating", "water_heater": "heating", "humidifier": "heating",
               "media_player": "media", "cover": "cover", "valve": "cover", "lock": "lock", "alarm_control_panel": "lock",
               "scene": "scene", "script": "scene", "automation": "scene"}
#: domains the household may call any kind (a wall light on a smart switch is a ``switch.*``)
ASSIGNABLE_DOMAINS = ("switch", "input_boolean")


def open_to(actor: str | None, kind: str, who: str) -> bool:
    """Is a device of this ``kind``, which the household says is for ``who``, open to this actor (someone who is not a full
    adult)? THE ONE PLACE that answers it. ``who`` is the device's DEFAULT: today it is the whole answer (``everyone``; a media
    player whoever it is for) and ``actor`` is not consulted. A per-person or per-profile grant or denial belongs HERE, in
    front of the default, and nowhere else."""
    return who == "everyone" or kind in WHO_FREE


def restricted_may(verb: str, actor: str | None = None, target: str | None = None) -> bool:
    """May someone who is not a full adult do this, to this target? THE ONE RULE (module docstring): the table, ``fits``,
    and ``open_to``."""
    kind, _, rest = verb.partition(".")
    act, _, who = rest.partition(".")
    if f"{kind}.{act}" not in RESTRICTED_MAY or not fits(kind, target):
        return False
    return not who or open_to(actor, kind, who)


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
    return Decision(True) if restricted_may(verb, None if panel else actor, target) else Decision(False, ADULTS_ONLY)      # everyone else


AREA = Area("home", VERBS, decide, target="entity", sees_target=True)
