"""The home-control area of the door: the kernel decides and records a member's command to the house (a light, a switch, the
heating, a cover, a lock, a scene, a media player). Nothing is stored for it: the command goes to Home Assistant, sent by
production. No device name, room name or scene name reaches this process: the verb, who asked, and the entity id.

THE VERB CARRIES THE CLASS OF THING AND WHAT IS DONE TO IT, both closed codes: ``<class>.<act>`` with class one of ``light``,
``switch``, ``climate``, ``cover``, ``lock``, ``scene``, ``media``, ``other`` and act one of ``on``, ``off``, ``set``, ``open``,
``close``. The kernel decides by class, never by device.

    who                                  what
    an adult                             everything
    a child                              only the classes their LEVEL allows (below); else refuse adults_only
    a guest on the roster                as the shared panel
    the shared panel (nobody identified) everything EXCEPT opening: a lock or a cover that is not being closed -> adults_only
    not on the roster                    refuse unknown_person (a member TAKEN OFF it too: never a guest; the door hands this
                                         table only THAT kernel's current roster, ``Door._acting``)

A CHILD'S LEVEL is a set of classes. It is stated per child, beside the roster (``home-levels.json``, read by ``file_levels``), as
a level's name or as a plain list of classes; a child with nothing stated has ``DEFAULT_LEVEL``. The reader belongs to ONE
kernel (``Home.levels``, ``Kernel.home``; the shadow daemon installs the file beside ITS roster): two kernels in one process
never read each other's, and nothing in this module is state.

    level      a child may control
    none       nothing
    lights     lights, and media players (music is open to everyone)            <- the default
    comfort    lights, media players, switches and plugs, scenes
    most       all of ``comfort``, and the heating / cooling
    (a list)   exactly the classes listed: the only way a child is given covers or locks

Locks and covers (a garage door is a cover) are in no named level: an adult has to list them for a child on purpose.

THE CLASS IS THE TARGET'S, NOT THE CALLER'S WORD FOR IT. For everyone but an adult the kernel reads the class off the entity
id's DOMAIN (``DOMAINS``, ``class_of``) and the verb must name that same class: ``light.on`` aimed at ``lock.<id>`` is refused
``adults_only``, whoever built the verb. An id whose domain is not in the table, or no id at all, cannot be classed and is
the STRICTEST case: an adult only (so the ``other`` class is in practice an adult's; a child is never given it by a list).

SETTING A LEVEL is a change like any other (``level.set``; the child is the ``owner`` of the ask): an adult only.

TWO SAFETY RULES LIVE IN PRODUCTION, and the verbs are shaped so it can keep them without knowing a device's name:
  * turning a light or a media player OFF (``light.off``, ``media.off``) is never held up: it is made first and told afterwards;
  * anything that could OPEN the house (class ``lock`` or ``cover`` with any act but ``close``) is ALWAYS asked first, and a
    kernel that cannot be reached means NO. It is the one place where "kernel down" refuses instead of proceeding.
"""
from __future__ import annotations

from typing import Callable

from .capability import ADULT, CHILD
from .door import ADULTS_ONLY, PANEL, PRIVATE, UNKNOWN_PERSON, Area
from .spine import Decision

CLASSES = ("light", "switch", "climate", "cover", "lock", "scene", "media", "other")
ACTS = ("on", "off", "set", "open", "close")
SET_LEVEL = "level.set"
VERBS = (*(f"{c}.{a}" for c in CLASSES for a in ACTS), SET_LEVEL)
SECURE_CLASSES = ("lock", "cover")
#: an entity id's domain -> its class. The same table production builds its verb from (``action_doors._CLASS_OF``, pinned
#: equal by ``services/zoe-data/tests/test_actions_kernel_door.py``). A domain not here has NO class: adults only.
DOMAINS = {"light": "light", "switch": "switch", "input_boolean": "switch", "fan": "switch", "climate": "climate",
           "water_heater": "climate", "humidifier": "climate", "cover": "cover", "valve": "cover", "lock": "lock",
           "alarm_control_panel": "lock", "scene": "scene", "script": "scene", "automation": "scene", "media_player": "media"}
LEVELS = {
    "none": frozenset(),
    "lights": frozenset({"light", "media"}),
    "comfort": frozenset({"light", "media", "switch", "scene"}),
    "most": frozenset({"light", "media", "switch", "scene", "climate"}),
}
DEFAULT_LEVEL = "lights"


LEVELS_FILE = "home-levels.json"      # beside people.json, 0600: {"levels": {"<child id>": "<level name>" | [classes]}}


def file_levels(path) -> Callable[[], dict]:
    """A reader of the levels file that follows the file with no restart, and reads on every use from the ONE file it has
    just opened: the file is opened first, then everything asked of it (its owner-only mode, that it is a plain file, its
    identity for the cache, its bytes) is asked of that open file, never of the path again. So a file swapped in between a
    check and a read cannot be accepted on the old file's permissions, and a file that can no longer be opened states nothing
    at once, cache or no cache.

    A file that is missing, cannot be opened or read, is not that shape, is not a plain file, or that anyone but its owner
    can read or write, states NOTHING: every child then has the default level, never more."""
    import json
    import os
    import stat

    seen: list = [None, {}]

    def nothing() -> dict:
        seen[:] = [None, {}]
        return seen[1]

    def read() -> dict:
        try:
            # O_NONBLOCK: a FIFO (or a device) put at the path must not hold the open until a writer appears; ``fstat`` below
            # then rejects it as not a plain file
            fd = os.open(path, os.O_RDONLY | os.O_NONBLOCK | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_CLOEXEC", 0))
        except OSError:
            return nothing()
        try:
            st = os.fstat(fd)                                  # THIS file: the one the bytes below come from
            if not stat.S_ISREG(st.st_mode) or st.st_mode & 0o077:
                return nothing()
            ident = (st.st_dev, st.st_ino, st.st_size, st.st_mtime_ns, st.st_ctime_ns, st.st_mode, st.st_uid)
            if ident != seen[0]:
                raw = json.loads(os.read(fd, 65536)).get("levels")
                seen[:] = [ident, {k: v for k, v in raw.items() if isinstance(k, str)} if isinstance(raw, dict) else {}]
            return seen[1]
        except (OSError, ValueError, AttributeError):
            return nothing()
        finally:
            os.close(fd)

    return read


def opens(verb: str) -> bool:
    """Could this open the house? A lock or a cover, and anything but closing it."""
    cls, _, act = verb.partition(".")
    return cls in SECURE_CLASSES and act != "close"


def class_of(target) -> str | None:
    """The class of the thing an entity id names, read off its domain; None when it cannot be classed (no id, or a domain
    the table does not hold): the strictest case, an adult only."""
    return DOMAINS.get(target.partition(".")[0]) if isinstance(target, str) else None


def allowed_classes(stated) -> frozenset:
    """A child's classes from what was stated for them: a level's name, a list of classes, or nothing (the default level).
    Anything else (an unknown name, a list holding an unknown class, another type) is the DEFAULT, never more."""
    if isinstance(stated, str) and stated in LEVELS:
        return LEVELS[stated]
    if isinstance(stated, (list, tuple)) and all(isinstance(c, str) and c in CLASSES for c in stated):
        return frozenset(stated)
    return LEVELS[DEFAULT_LEVEL]


def decide(people: dict, verb: str, actor: str, *, via: str | None = None, owner: str | None = None,
           visibility: str = PRIVATE, levels: Callable[[], dict] = dict, target: str | None = None) -> Decision:
    """The whole permission table (module docstring), one rule per line. ``people``: those on the CURRENT roster (the door
    hands only them, ``Door._acting``). ``levels``: ``() -> {child id: level name | list of classes}``, the deciding kernel's."""
    panel = via == PANEL
    who = None if panel else people.get(actor)
    if not panel and who is None:
        return Decision(False, UNKNOWN_PERSON)
    if who is not None and who.role == ADULT:                      # an adult: everything, a child's level included
        return Decision(True)
    if verb == SET_LEVEL:                                          # only an adult states what a child may control
        return Decision(False, ADULTS_ONLY)
    cls = verb.partition(".")[0]
    if class_of(target) != cls:                                    # the verb's class is not the target's (or it has none):
        return Decision(False, ADULTS_ONLY)                        # never decided on the caller's word for it
    if who is not None and who.role == CHILD:                      # a child: the classes their level allows
        return Decision(True) if cls in allowed_classes(levels().get(actor)) else Decision(False, ADULTS_ONLY)
    return Decision(False, ADULTS_ONLY) if opens(verb) else Decision(True)      # the panel, a guest: anything but opening


class Home:
    """ONE kernel's home-control area: the table above with that kernel's own levels reader (``levels``; nothing stated until
    the owner installs one, so every child has the default). Built by ``Kernel.__init__`` (``Kernel.home``), its ``area`` is
    the door's "home"."""

    def __init__(self, levels: Callable[[], dict] = dict) -> None:
        self.levels = levels
        self.area = Area("home", VERBS, self.decide, target="entity", sees_target=True)

    def decide(self, people: dict, verb: str, actor: str, **kw) -> Decision:
        return decide(people, verb, actor, levels=self.levels, **kw)
