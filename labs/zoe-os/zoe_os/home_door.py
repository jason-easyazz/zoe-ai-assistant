"""The home-control area of the door: the kernel decides and records a member's command to the house (a light, a switch, the
heating, a cover, a lock, a scene, a media player). Nothing is stored for it: the command goes to Home Assistant, sent by
production. No device name, room name or scene name reaches this process: the verb, who asked, and the entity id.

THE VERB CARRIES THE CLASS OF THING AND WHAT IS DONE TO IT, both closed codes: ``<class>.<act>`` with class one of ``light``,
``lightswitch`` (a switch the household has LISTED as a light; production says which, from its own explicit list), ``switch``,
``climate``, ``cover``, ``lock``, ``scene``, ``media``, ``other`` and act one of ``on``, ``off``, ``set``, ``open``,
``close``; and two more, ``media.quieter`` (a speaker turned down or muted) and ``scene.lights`` (a scene or script production
has READ and proved to touch lights only). ``other.open`` is a command whose reach production could not tell (it names no
target, or is not a known kind); ``scene.open`` a scene that opens something or could not be read. The kernel decides by verb,
never by device.

THE HOUSEHOLD HAS TWO LEVELS (owner's rule 2026-11-23: "treat kids and guests the same and fully logged in adults as full
control"):

    who                                                      what
    an adult on the roster (FULL)                            everything
    a child, a guest, the shared panel (RESTRICTED)          only the verbs in ``RESTRICTED_MAY``; else refuse adults_only
    not on the roster                                        refuse unknown_person (a member TAKEN OFF it too: never a guest;
                                                             the door hands this table only THAT kernel's current roster)

``RESTRICTED_MAY`` IS THE ONE TABLE, one line, easy to change: lights on / off / brightness / colour (a listed light switch: on / off / toggle), quiet stops of a media
player (off, pause, stop, volume down, mute), and a scene proved lights-only. Nothing secure (locks, covers, alarm panels),
no heating or cooling, no plug or switch that is not listed as a light, no other scene or script, nothing that names no target. There is no per-child setting: every
child, every guest and the bare panel have the same reach. Production keeps the same line (``services/zoe-data/action_doors.py``
``RESTRICTED_MAY``; a contract test fails if the two differ) for one purpose: what a restricted person may still do while this
kernel cannot be reached.

An adult's verified voice session on the panel is asked AS THAT ADULT (production says who; the kernel checks the roster).

TWO SAFETY RULES LIVE IN PRODUCTION, and the verbs are shaped so it can keep them without knowing a device's name:
  * turning a light or a media player OFF (``light.off``, ``lightswitch.off``, ``media.off``) is never held up: it is made first and told afterwards;
  * anything that could OPEN the house or reach something unseen (``opens``) is ALWAYS asked first, and a kernel that cannot
    be reached means NO. It is the one place where "kernel down" refuses a full adult instead of proceeding.
"""
from __future__ import annotations

from .capability import ADULT
from .door import ADULTS_ONLY, PANEL, PRIVATE, UNKNOWN_PERSON, Area
from .spine import Decision

CLASSES = ("light", "lightswitch", "switch", "climate", "cover", "lock", "scene", "media", "other")
ACTS = ("on", "off", "set", "open", "close")
VERBS = (*(f"{c}.{a}" for c in CLASSES for a in ACTS), "media.quieter", "scene.lights")
SECURE_CLASSES = ("lock", "cover")
#: THE ONE TABLE: what the RESTRICTED level (a child, a guest, the shared panel with nobody identified) may do in the house.
#: The same line as ``services/zoe-data/action_doors.py`` ``RESTRICTED_MAY``. Change both to change what children and guests may do.
RESTRICTED_MAY = frozenset({"light.on", "light.off", "light.set", "lightswitch.on", "lightswitch.off", "lightswitch.set",
                            "media.off", "media.quieter", "scene.lights"})


def opens(verb: str) -> bool:
    """Could this open the house, or reach something unseen? A lock or a cover and anything but closing it; any ``open``."""
    cls, _, act = verb.partition(".")
    return act == "open" or (cls in SECURE_CLASSES and act != "close")


def decide(people: dict, verb: str, actor: str, *, via: str | None = None, owner: str | None = None,
           visibility: str = PRIVATE) -> Decision:
    """The whole permission table (module docstring), one rule per line. ``people``: those on the CURRENT roster (the door
    hands only them, ``Door._acting``)."""
    panel = via == PANEL
    who = None if panel else people.get(actor)
    if not panel and who is None:
        return Decision(False, UNKNOWN_PERSON)
    if who is not None and who.role == ADULT:                      # FULL: an adult on the roster
        return Decision(True)
    return Decision(True) if verb in RESTRICTED_MAY else Decision(False, ADULTS_ONLY)      # RESTRICTED: everyone else


AREA = Area("home", VERBS, decide, target="entity")
