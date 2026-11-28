"""Every answer every area's ``decide`` gives, enumerated: the truth table the permission record must not move.

``table()`` asks each area's own ``decide`` (no policy handed in, as a caller of today hands none) for every verb it has, as
every kind of actor, about every kind of owner, at both visibilities (and, for an area that sees its target, with a target of
the verb's own class and with none). One short string per verb: one letter per case, in the fixed order of ``cases``.

    A allowed    o not_owner    a adults_only    u unknown_person    ? anything else (a refusal a setting made)

``door_truth_table.json`` beside this file is that table as it was BEFORE the permission record existed (captured from the
stack's top, commit 6a5b38351, by ``python3 tests/door_truth.py <out>`` run from ``labs/zoe-os``). It is a record of the
household's rules as shipped: it is regenerated only for an owner decision that changes a rule, never to make a test pass.
Invented people and ids only.
"""
from __future__ import annotations

import json
import sys
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path[:0] = [str(HERE.parent)]

from zoe_os import (alarm_door, calendar_door, home_door, lists, lookups_door, memory_door, messages_door, music_door,  # noqa: E402
                    notes_door, people_door, remind_door, routines_door)
from zoe_os.capability import ADULT, CHILD, GUEST, Person  # noqa: E402

FIXTURE = HERE / "door_truth_table.json"
OVA, ADU, KIP, KOP, GUS, ZED, KIOSK = "member-ova", "member-adu", "member-kip", "member-kop", "member-gus", "member-zed", "kiosk-1"
PEOPLE = {p.id: p for p in (Person(OVA, ADULT), Person(ADU, ADULT), Person(KIP, CHILD, guardians=(OVA,)),
                            Person(KOP, CHILD, guardians=(OVA,)), Person(GUS, GUEST))}
#: (label, the acting id, via): an adult, a child, a named guest, the bare panel, someone not on the roster
ACTORS = (("adult", OVA, None), ("child", KIP, None), ("guest", GUS, None), ("panel", KIOSK, "panel"), ("stranger", ZED, None))
OWNERS = ("none", "self", "adult", "child")          # nobody told; the actor; ANOTHER adult; ANOTHER child
VISIBILITIES = ("household", "private")
CODES = {"not_owner": "o", "adults_only": "a", "unknown_person": "u"}
#: an entity id of each home class (``home_door.DOMAINS``); nothing has the class ``other``, so its id cannot be classed
ENTITY = {"light": "light.demo_1", "switch": "switch.demo_1", "climate": "climate.demo_1", "cover": "cover.demo_1",
          "lock": "lock.demo_1", "scene": "scene.demo_1", "media": "media_player.demo_1", "other": "vacuum.demo_1",
          "level": "light.demo_1"}


def areas() -> tuple:
    """The areas a kernel is built with (``Kernel.__init__``), each with nothing stated beside it."""
    return (lists.AREA, remind_door.AREA, alarm_door.ALARMS, alarm_door.TIMERS, calendar_door.AREA, notes_door.NOTES,
            notes_door.JOURNAL, people_door.AREA, music_door.AREA, home_door.Home().area, memory_door.AREA, lookups_door.AREA,
            messages_door.AREA, routines_door.AREA)


def owner_id(kind: str, actor: str) -> str | None:
    return {"none": None, "self": actor, "adult": ADU, "child": KOP}[kind]


def cases(area, verb: str):
    """Every case asked for one verb, in the fixed order the letters are written in."""
    targets = (ENTITY[verb.partition(".")[0]], None) if area.sees_target else (...,)
    for _label, actor, via in ACTORS:
        for owner in OWNERS:
            for visibility in VISIBILITIES:
                for target in targets:
                    kw = {"via": via, "owner": owner_id(owner, actor), "visibility": visibility}
                    yield actor, kw if target is ... else {**kw, "target": target}


def letter(decision) -> str:
    return "A" if decision.allowed else CODES.get(decision.reason, "?")


def table(decide_with=lambda area: area.decide) -> dict:
    """``{area: {verb: letters}}``. ``decide_with(area)`` gives the callable asked (the area's own by default)."""
    return {area.name: {verb: "".join(letter(decide_with(area)(PEOPLE, verb, actor, **kw)) for actor, kw in cases(area, verb))
                        for verb in area.verbs} for area in areas()}


def shipped() -> dict:
    return json.loads(FIXTURE.read_text("utf-8"))


if __name__ == "__main__":
    Path(sys.argv[1]).write_text(json.dumps(table(), indent=0, sort_keys=True) + "\n", "utf-8")
