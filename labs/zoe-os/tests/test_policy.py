"""The permission record's MODEL (``zoe_os/policy.py``): the catalogue of cells, the built defaults, the lookup, the
invariants (refused when set, clamped when read), a change and its impact line, and who is an admin.

The first three tests are the ones the rest stand on: every door verb falls under exactly one cell; each cell's built
default is what that area's own ``decide`` answers today; and with nothing set every area answers EXACTLY what it answered
before the record existed (``door_truth_table.json``, captured from the code before this change).

Each test names the control that was run against it (the code broken, the test seen to fail, the code restored).
Invented people and ids only.
"""
from __future__ import annotations

import json
import random

import pytest

import door_truth as T
from zoe_os import door, policy as P
from zoe_os import remind_door, routines_door
from zoe_os.capability import ADULT, CHILD, GUEST, Person

OVA, ADU, KIP, KOP, GUS, ZED = T.OVA, T.ADU, T.KIP, T.KOP, T.GUS, T.ZED
PEOPLE = T.PEOPLE
#: one entry of each kind: an adult, a child, a named guest, and the panel (nobody identified)
ENTRIES = {ADULT: PEOPLE[OVA], CHILD: PEOPLE[KIP], GUEST: PEOPLE[GUS], P.PANEL: None}
SETTABLE = [c.name for c in P.CATALOGUE if not c.fixed]
FIXED = [c.name for c in P.CATALOGUE if c.fixed]
A, R = P.ALLOW, P.REFUSE


def body(**sections) -> dict:
    return {"v": 1, **sections}


# ---- the catalogue against the doors ---------------------------------------------------------------------------------------------
def test_every_door_verb_falls_under_exactly_one_cell_of_its_own_area():
    """The catalogue is DERIVED from the doors' verbs: no verb without a row, no row for a verb no door has, none in two.
    Control run: with ``reminder.snooze`` left out of ``reminders.answer`` the first assertion fails for that verb; with
    ``list.share`` also added to ``lists.manage`` the count assertion fails."""
    seen = {}
    for area in T.areas():
        for verb in area.verbs:
            cell = P.cell_of(area.name, verb)
            assert cell in P.CELLS and P.CELLS[cell].area == area.name, (area.name, verb, cell)
            seen[verb] = cell
    literal = [verb for cell in P.CATALOGUE for verb in cell.verbs]
    assert len(literal) == len(set(literal)) and set(literal) <= set(seen)
    assert {seen[v] for v in seen} == set(P.CELLS)                      # and no cell that nothing falls under
    assert len(P.CATALOGUE) == len(P.CELLS) == 43


def _probe(area, verb: str, kind: str):
    """The door's own answer for the case a cell speaks for: the household's thing, another adult's (or, for a cell about a
    person's OWN thing, theirs), asked by one entry of ``kind``."""
    spec = P.CELLS[P.cell_of(area.name, verb)]
    actor, via = (T.KIOSK, "panel") if kind == P.PANEL else (ENTRIES[kind].id, None)
    owner = (actor if via is None else OVA) if spec.own else ADU
    kw = {"via": via, "owner": owner, "visibility": "private" if spec.own else "household"}
    if area.sees_target:
        kw["target"] = T.ENTITY[verb.partition(".")[0]]
    return area.decide(PEOPLE, verb, actor, **kw)


def test_each_cells_built_default_is_what_its_door_answers_today():
    """Every verb of every area, as an adult, a child, a guest and the panel: the catalogue's built default IS the door's
    answer (so the templates reproduce today's rules, home included, where nothing reads the record yet). Control run:
    with ``lists.manage`` built ``AARR`` (a child allowed) this fails for ``list.rename`` as a child; with ``home.switches``
    built ``ARRR`` it fails for a guest."""
    wrong = [(area.name, verb, kind) for area in T.areas() for verb in area.verbs for kind in P.KINDS
             if _probe(area, verb, kind).allowed != (P.CELLS[P.cell_of(area.name, verb)].built[P.KINDS.index(kind)] == A)]
    assert wrong == []


def test_with_nothing_set_every_area_answers_exactly_what_it_answered_before_the_record_existed():
    """THE TRUTH TABLE: every area x verb x actor (adult, child, guest, panel, stranger) x owner (none, self, another
    adult, another child) x visibility (and target, for home), against the table captured from the code BEFORE this change.
    Asked three ways: no policy handed in, ``DEFAULT`` handed in, and an empty stored row parsed and handed in.
    Control run: with ``routines.change_given`` built ``AAAR`` the routines rows differ; with the ``ANSWER_VERBS`` rule in
    ``remind_door.decide`` moved below the cell lookup, ``reminder.done`` differs for a child."""
    shipped = T.shipped()
    assert T.table() == shipped
    for given in (P.DEFAULT, P.parse(json.dumps(body()))):
        assert T.table(lambda area: (lambda *a, **kw: area.decide(*a, policy=given, **kw)) if area.settings else area.decide) == shipped
    assert sum(len(letters) for verbs in shipped.values() for letters in verbs.values()) > 5000      # it is the whole table


#: every cell x entry kind, as built (adult, child, guest, panel). A second copy on purpose: a built default is the
#: household's rule as shipped, and changing one is an owner decision that must be made here too.
SNAPSHOT = """
lists.create AAAA        lists.items AAAA          lists.manage ARRR         lists.share ARRR
reminders.change ARRR    reminders.answer AAAA     alarms.set AAAA           alarms.silence AAAA
timers.set AAAA          timers.silence AAAA       calendar.add AAAA         calendar.change ARRR
notes.write AAAR         notes.tidy ARRR           journal.write AAAR        people.add AAAA
people.change AAAR       music.play AAAA           music.library AAAA        music.quiet AAAA
memory.remember AAAR     memory.correct AAAR       memory.forget AAAR        lookups.weather AAAA
lookups.web AAAA         messages.panel AAAA       messages.members ARRR     messages.outside ARRR
routines.create AAAR     routines.change AAAR      routines.change_given ARAR routines.tick AAAA
home.lights AAAA         home.media AAAA           home.off AAAA             home.switches ARAA
home.climate ARAA        home.scenes ARAA          home.other ARRR           home.close ARAA
home.covers ARRR         home.locks ARRR           home.setup ARRR
"""


def test_every_cell_for_every_kind_of_entry_as_built_is_the_snapshot():
    """The exhaustive enumeration, read through the lookup itself (``DEFAULT.value``), not off the catalogue. Control run:
    with ``people.change`` built ``AAAA`` (the panel allowed) this fails for that cell."""
    words = SNAPSHOT.split()
    expected = dict(zip(words[::2], words[1::2]))
    got = {cell: "".join("A" if P.DEFAULT.value(cell, ENTRIES[kind]) == A else "R" for kind in P.KINDS) for cell in P.CELLS}
    assert got == expected
    assert all(step == P.BUILT or cell in FIXED for cell in P.CELLS for _v, step in [P.DEFAULT.decided(cell, ENTRIES[ADULT])])


# ---- the lookup ----------------------------------------------------------------------------------------------------------------
def test_a_value_is_the_profiles_then_the_templates_then_the_built_default():
    """Three lookups, and the step that decided is told. Control run: with the template looked up before the profile the
    second assertion fails."""
    pol = P.parse(body(templates={"child": {"lists.manage": A}}, profiles={KOP: {"lists.manage": R}}, panel={"music.play": R}))
    assert pol.decided("lists.manage", PEOPLE[KIP]) == (A, P.TEMPLATE)
    assert pol.decided("lists.manage", PEOPLE[KOP]) == (R, P.PROFILE)
    assert pol.decided("lists.manage", PEOPLE[GUS]) == (R, P.BUILT) and pol.decided("lists.manage", PEOPLE[OVA]) == (A, P.BUILT)
    assert pol.decided("music.play", None) == (R, P.PROFILE) and pol.decided("music.play", PEOPLE[GUS]) == (A, P.BUILT)
    assert pol.decided("lists.nothing", PEOPLE[OVA]) == (R, P.INVARIANT)            # not a cell: nothing to allow
    assert pol.refusal("lists.manage", PEOPLE[KOP]) == P.OFF_PROFILE and pol.refusal("lists.manage", PEOPLE[GUS]) == door.ADULTS_ONLY
    assert pol.refusal("lists.manage", PEOPLE[KIP]) is None


@pytest.mark.parametrize("cell", SETTABLE)
@pytest.mark.parametrize("role, who", [(ADULT, OVA), (CHILD, KIP), (GUEST, GUS)])
def test_a_refuse_in_an_entry_beats_an_allow_in_its_template(cell, role, who):
    """For every settable cell and every role. Control run: with ``Policy.decided`` reading the template first, every case
    fails."""
    pol = P.parse(body(templates={role: {cell: A}}, profiles={who: {cell: R}}, expires={GUS: P.NEVER}))
    assert pol.value(cell, PEOPLE[who], strong=True) == R
    assert P.parse(body(templates={role: {cell: R}}, profiles={who: {cell: A}}, expires={GUS: P.NEVER})).value(
        cell, PEOPLE[who], strong=True) == A


def test_the_strictest_policy_refuses_every_settable_cell_and_leaves_the_fixed_ones():
    """What a damaged record gives. Stopping, silencing, forgetting and a person's own writing are not settings, so they
    stand. Control run: with ``STRICTEST`` built as ``Policy()`` an adult's ``lists.manage`` is allowed."""
    for kind, who in ENTRIES.items():
        for cell in SETTABLE:
            assert P.STRICTEST.decided(cell, who, strong=True) == (R, P.STRICT), (cell, kind)
        for cell in FIXED:
            assert P.STRICTEST.value(cell, who) == P.DEFAULT.value(cell, who), (cell, kind)
    assert P.STRICTEST.value("alarms.silence", None) == A and P.STRICTEST.value("memory.forget", PEOPLE[KIP]) == A


# ---- the invariants: refused when set -----------------------------------------------------------------------------------------
PANEL_NEVER = [c.name for c in P.CATALOGUE if c.panel_never]
REFUSED_AT_SET = [
    *[(body(panel={cell: A}), "panel_never") for cell in PANEL_NEVER],                       # 1
    (body(templates={"child": {"memory.forget": R}}), "forget_fixed"),                      # 2
    (body(profiles={KIP: {"memory.forget": A}}), "forget_fixed"),
    *[(body(templates={"guest": {cell: R}}), "stop_fixed") for cell in FIXED if P.CELLS[cell].fixed == "stop_fixed"],   # 3
    (body(profiles={ADU: {"journal.write": A}}), "private_fixed"),                          # 5
    (body(templates={"adult": {"notes.write": R}}), "private_fixed"),
    (body(manifests={"brain": ["policy.set"]}), "not_a_setting"),                           # 6
    (body(admins=[KIP]), "not_a_setting"),                                                  # 4: who may change it is not a row
    (body(profiles={ZED: {"lists.manage": A}}), "unknown_person"),                          # 7
    (body(profiles={ZED: {}}), "unknown_person"),
    (body(profiles={KIP: {"lists.manage": P.ASK_ADULT}}), P.NOT_YET),
    (body(devices={"light.demo_1": {KIP: A}}), P.NOT_YET),
    (body(templates={"adult": {"settings.skills": A}}), P.NOT_YET),
    (body(profiles={KIP: {"lists.nothing": A}}), P.UNKNOWN_CELL),
    (body(profiles={KIP: {"music.stop": R}}), P.UNKNOWN_CELL),                              # a verb is not a cell
    (body(profiles={KIP: {"lists.manage": "yes"}}), P.UNKNOWN_VALUE),
    (body(profiles={KIP: {"lists.manage": {"is": A, "except": "bedtime"}}}), P.UNKNOWN_VALUE),
    (body(templates={"teenager": {"lists.manage": A}}), P.MALFORMED),
    ({"v": 2}, P.MALFORMED), ({"v": True}, P.MALFORMED), ({}, P.MALFORMED), ([], P.MALFORMED),
    (body(panel=[]), P.MALFORMED), (body(profiles={KIP: "allow"}), P.MALFORMED),
]


@pytest.mark.parametrize("raw, code", REFUSED_AT_SET)
def test_a_body_that_breaks_an_invariant_or_the_shape_is_refused_with_its_code(raw, code):
    """Nothing here is ever written. Control run (one per kind): ``_check`` without the ``panel_never`` test accepts the
    panel's lock; without the ``fixed`` test accepts ``memory.forget`` and the stop cells and the journal; ``_sections``
    accepting any key accepts ``manifests`` and ``admins``; ``validate`` without the roster test accepts the stranger's
    profile; without the ``ASK_ADULT`` test the reserved word is ``unknown_value``."""
    assert len(P.INVARIANTS) == 7
    with pytest.raises(P.Invalid) as exc:
        P.validate(raw, PEOPLE)
    assert exc.value.code == code


def test_a_body_an_admin_may_store_comes_back_canonical_and_a_huge_one_is_refused():
    """Control run: with the size test dropped the second half fails."""
    raw = body(templates={"child": {"home.climate": A}, "guest": {}}, profiles={KIP: {"home.locks": A}, OVA: {"lists.manage": R}},
               panel={"music.play": R, "memory.remember": A}, devices={}, rooms={})
    assert P.validate(raw, PEOPLE) == {"v": 1, "templates": {"child": {"home.climate": A}},
                                       "profiles": {KIP: {"home.locks": A}, OVA: {"lists.manage": R}},
                                       "panel": {"music.play": R, "memory.remember": A}}
    crowd = {f"member-{i:04d}": Person(f"member-{i:04d}", CHILD) for i in range(120)}
    with pytest.raises(P.Invalid) as exc:
        P.validate(body(profiles={m: {c: R for c in SETTABLE} for m in crowd}), crowd)
    assert exc.value.code == P.TOO_LARGE


# ---- the invariants: clamped when read ------------------------------------------------------------------------------------------
def test_a_row_edited_by_hand_gains_nothing_when_it_is_read():
    """Every invariant a body can break, written straight into a stored row and read back through ``parse``.
    Control run: ``parse`` keeping the panel's ``allow`` AND ``decided`` without its clamp -> the panel opens a lock;
    ``parse`` keeping fixed cells AND ``decided`` without the ``fixed`` test -> a child's ``music.quiet`` is refused;
    ``decided`` without the ``proof`` test -> a child's lock grant counts with no proof of who they are."""
    hand = P.parse(json.dumps(body(
        panel={**{cell: A for cell in PANEL_NEVER}, "memory.forget": A, "people.change": A},
        templates={"child": {"memory.forget": R, "music.quiet": R, "alarms.silence": R, "home.off": R, "journal.write": R,
                             "home.locks": A, "home.covers": A},
                   "guest": {"home.locks": A, "journal.write": A}},
        profiles={ZED: {"lists.manage": A}, KIP: {"lists.manage": "yes", "calendar.change": P.ASK_ADULT, "lists.nothing": A,
                                                  "reminders.answer": R}})))
    for cell in PANEL_NEVER:                                                        # 1: nobody identified, never
        assert hand.value(cell, None) == R, cell
    assert hand.value("people.change", None) == A                                   # (a cell the panel MAY be given)
    assert hand.value("memory.forget", None) == R and hand.value("memory.forget", PEOPLE[KIP]) == A      # 2: as built, both ways
    for cell in ("music.quiet", "alarms.silence", "home.off", "reminders.answer"):  # 3
        assert hand.decided(cell, PEOPLE[KIP]) == (A, P.INVARIANT)
    assert hand.value("journal.write", PEOPLE[KIP]) == A and hand.value("journal.write", None) == R      # 5
    for who in (KIP, GUS):                                                          # 1, the second half: only with proof
        assert hand.decided("home.locks", PEOPLE[who]) == (R, P.INVARIANT)
        assert hand.decided("home.locks", PEOPLE[who], strong=True) == (A, P.TEMPLATE)
    assert hand.value("home.locks", PEOPLE[OVA]) == A                                # an adult's is not a grant: it is built
    assert hand.value("lists.manage", PEOPLE[KIP]) == R and hand.value("calendar.change", PEOPLE[KIP]) == R   # not "allow" = refuse
    assert "lists.nothing" not in hand.profiles[KIP] and "reminders.answer" not in hand.profiles[KIP]
    assert ZED in hand.profiles and ZED not in PEOPLE          # 7: in the row, but only a Person ON the roster is ever looked up
    direct = P.Policy(panel={"home.locks": A})                                       # even a Policy built past ``parse``
    assert direct.decided("home.locks", None) == (R, P.INVARIANT)


@pytest.mark.parametrize("raw", ["", "not json", "[1]", '{"v": 9}', '{"v": 1, "rules": []}', '{"v": 1, "panel": 3}',
                                 '{"v": 1, "profiles": {"member-kip": 1}}', '{"v": 1, "templates": {"owner": {}}}', b"\xff\x00"])
def test_a_row_whose_shape_cannot_be_read_is_not_a_policy(raw):
    """The store answers these with STRICTEST. Control run: with ``parse`` returning ``DEFAULT`` on a JSON error the rows
    that are not JSON do not raise (a damaged record would then loosen to the built defaults)."""
    with pytest.raises(P.Invalid):
        P.parse(raw)


# ---- properties ----------------------------------------------------------------------------------------------------------------
def _random_body(rng: random.Random) -> dict:
    def cells(panel=False):
        return {cell: rng.choice(P.VALUES) for cell in rng.sample(SETTABLE, rng.randint(0, 6))
                if not (panel and P.CELLS[cell].panel_never and rng.random() < 0.9)}
    return body(templates={role: cells() for role in rng.sample(P.KINDS[:3], rng.randint(0, 3))},
                profiles={who: cells() for who in rng.sample(sorted(PEOPLE), rng.randint(0, 4))}, panel=cells(panel=True),
                expires={GUS: P.NEVER})


def _allowed(pol: P.Policy) -> set:
    return {(kind if who is None else who.id, cell) for kind, who in [*((p.role, p) for p in PEOPLE.values()), (P.PANEL, None)]
            for cell in P.CELLS if pol.value(cell, who, strong=True) == A}


def test_removing_a_grant_never_widens_anything():
    """400 random records; each ``allow`` in each is removed in turn: nothing is allowed afterwards that was not before.
    Control run: with a member whose profile holds nothing treated as allowed everything (``decided`` reading
    ``self.profiles.get(id) or {cell: ALLOW}``), removing the only grant in a profile widens it and this fails."""
    rng, checked = random.Random(20261128), 0
    for _ in range(400):
        raw = _random_body(rng)
        before = _allowed(P.parse(raw))
        for section, entries in (("templates", raw["templates"]), ("profiles", raw["profiles"]), ("panel", {None: raw["panel"]})):
            for key, cells in entries.items():
                for cell in [c for c, v in cells.items() if v == A]:
                    less = json.loads(json.dumps(raw))
                    del (less["panel"] if section == "panel" else less[section][key])[cell]
                    assert _allowed(P.parse(less)) <= before, (section, key, cell)
                    checked += 1
    assert checked > 800


def test_the_panel_never_exceeds_the_guest_template_unless_an_admin_set_that_cell_and_the_invariant_allows_it():
    """Built, nobody identified has at most what a guest has. In any record, a cell the panel has and a guest lacks is one
    the panel section itself allows, and never one of the ``panel_never`` cells, whatever the row says. Control run: with
    ``lists.manage`` built allow for the panel the built half fails; with the guest-template step dropped from the panel's
    lookup the ``tight`` assertions fail; with the panel clamp dropped from both ``parse`` and
    ``decided`` the second half fails on a row that grants the panel a lock."""
    plain = Person("member-gst", GUEST)                                  # a guest with no profile: the guest template itself
    for cell in P.CELLS:
        assert not (P.DEFAULT.value(cell, None) == A and P.DEFAULT.value(cell, plain) == R), cell
    tight = P.parse(body(templates={"guest": {"home.climate": R, "lists.manage": A}}))
    assert tight.decided("home.climate", None) == (R, P.TEMPLATE)       # tightening guests tightens nobody identified
    assert tight.value("lists.manage", None) == R                       # loosening them does not loosen it
    rng = random.Random(7)
    for _ in range(400):
        raw = _random_body(rng)
        raw["panel"].update({cell: A for cell in rng.sample(sorted(P.CELLS), 3)})   # hand-written too
        pol = P.parse(raw)
        for cell in P.CELLS:
            if pol.value(cell, None) == A and pol.value(cell, plain, strong=True) == R:
                assert raw["panel"].get(cell) == A and not P.CELLS[cell].panel_never and not P.CELLS[cell].fixed, cell
            if P.CELLS[cell].panel_never:
                assert pol.value(cell, None) == R


# ---- a change, and what it does ----------------------------------------------------------------------------------------------
def test_a_change_sets_clears_and_resets_and_drops_a_profile_of_someone_off_the_roster():
    """Control run: with ``apply`` keeping every profile the last assertion fails (the record would go on naming a member
    who left)."""
    start = body(templates={"child": {"lists.manage": A}}, profiles={KIP: {"lists.share": A, "music.play": R}, ZED: {"music.play": R}},
                 panel={"music.play": R})
    out = P.apply(start, [{"in": "profiles", "of": KIP, "cell": "lists.share", "value": None},
                          {"in": "profiles", "of": KOP, "cell": "home.climate", "value": A},
                          {"in": "templates", "of": "guest", "cell": "people.change", "value": R},
                          {"in": "panel", "cell": "*", "value": None}], PEOPLE)
    assert P.validate(out, PEOPLE) == body(templates={"child": {"lists.manage": A}, "guest": {"people.change": R}},
                                           profiles={KIP: {"music.play": R}, KOP: {"home.climate": A}}, panel={})
    assert start["profiles"][KIP] == {"lists.share": A, "music.play": R}            # the body handed in is not changed
    assert P.validate(P.apply(start, [{"in": "profiles", "of": KIP, "cell": "*", "value": None}], PEOPLE), PEOPLE)["profiles"] == {}
    assert ZED not in out["profiles"]


@pytest.mark.parametrize("change", [
    "lists.manage", {"in": "everyone", "cell": "lists.manage", "value": "allow"},
    {"in": "panel", "of": "member-kip", "cell": "music.play", "value": "refuse"},       # the panel takes no "of"
    {"in": "profiles", "cell": "music.play", "value": "refuse"},                         # a profile needs one
    {"in": "templates", "of": "teenager", "cell": "music.play", "value": "refuse"},
    {"in": "profiles", "of": "member-kip", "cell": "*", "value": "allow"},               # "every cell" only clears
    {"in": "profiles", "of": "member-kip", "cell": "music.play", "value": "refuse", "until": "21:00"},
    {"in": "profiles", "of": "member-kip", "value": "refuse"},
])
def test_a_change_of_the_wrong_shape_is_malformed(change):
    """Control run: with the unknown-key test dropped the ``until`` change is accepted (a time window by the back door)."""
    with pytest.raises(P.Invalid) as exc:
        P.apply(body(), [change], PEOPLE)
    assert exc.value.code == P.MALFORMED
    with pytest.raises(P.Invalid):
        P.apply(body(), [{"in": "panel", "cell": "music.play", "value": R}] * (P.MAX_CHANGES + 1), PEOPLE)


def test_the_impact_of_a_change_is_one_plain_line_per_entry_it_moves_and_risky_grants_are_flagged():
    """Built in code from the catalogue; no name (the caller fills ``{who}`` in from the id). Control run: with ``risky``
    computed as ``False`` the lock grant and the adult's refusal are not flagged; with ``impact`` comparing without
    ``strong`` the child's lock grant shows no line at all."""
    new = P.parse(body(templates={"child": {"home.climate": A}}, profiles={KIP: {"home.locks": A}, ADU: {"lists.manage": R}},
                       panel={"music.play": R}))
    moved = {(m["entry"], m["cell"]): m for m in P.impact(P.DEFAULT, new, PEOPLE)}
    assert set(moved) == {(KIP, "home.climate"), (KOP, "home.climate"), (KIP, "home.locks"), (ADU, "lists.manage"),
                          (P.PANEL, "music.play")}
    assert moved[(KOP, "home.climate")] == {"entry": KOP, "kind": CHILD, "cell": "home.climate", "value": A, "risky": False,
                                            "proof": False, "line": "This lets {who} use the heating and cooling."}
    lock = moved[(KIP, "home.locks")]
    assert lock["line"] == "This lets {who} unlock doors." and lock["risky"] and lock["proof"]
    adult = moved[(ADU, "lists.manage")]
    assert adult["line"] == "This means {who} can no longer rename or delete a household list." and adult["risky"]
    assert moved[(P.PANEL, "music.play")]["line"] == "This means anyone at the panel can no longer play music, queue it and turn it up."
    assert not moved[(P.PANEL, "music.play")]["risky"]
    assert P.impact(new, new, PEOPLE) == [] and P.impact(P.DEFAULT, P.parse(body(profiles={OVA: {"lists.manage": A}})), PEOPLE) == []
    risky = {c.name for c in P.CATALOGUE if c.risky}
    assert risky == {"home.covers", "home.locks", "home.setup", "messages.outside"}       # the closed list


# ---- who is an admin -----------------------------------------------------------------------------------------------------------
def test_an_admin_is_an_adult_on_the_roster_and_the_last_one_cannot_be_removed():
    """Control run: without the ``& adults`` a child named in the file is an admin; with ``admins_after`` returning the
    empty set when nothing is stated the last admin is removed."""
    assert P.admins_after([OVA, KIP, GUS, ZED, 7], PEOPLE) == (frozenset({OVA}), False)        # a child, a guest, a stranger: ignored
    assert P.admins_after([ADU], PEOPLE, previous={OVA}) == (frozenset({ADU}), False)          # replaced, not removed
    assert P.admins_after([], PEOPLE, previous={OVA}) == (frozenset({OVA}), True)              # the last one stays
    assert P.admins_after([KIP], PEOPLE, previous={OVA, ADU}) == (frozenset({OVA, ADU}), True)
    assert P.admins_after([], PEOPLE, recorded=[ZED, ADU, OVA]) == (frozenset({ADU}), True)    # who the record says changed it last
    assert P.admins_after([], PEOPLE) == (frozenset(), False)                                  # nobody is made one who never was
    demoted = {**PEOPLE, OVA: Person(OVA, CHILD)}
    assert P.admins_after([OVA], demoted, previous={OVA}) == (frozenset(), False)              # an admin is an adult, or is not one


def test_the_home_cells_are_read_through_one_accessor():
    """``home_cell`` is the only spelling of which cell a home verb falls under (the home area adopts it). Control run:
    with every cover and lock verb mapped to ``home.close`` the opening verbs lose their ``panel_never`` cell and this fails."""
    assert P.home_cell("lock.open") == "home.locks" and P.home_cell("cover.set") == "home.covers"
    assert P.home_cell("lock.close") == P.home_cell("cover.close") == "home.close"
    assert P.home_cell("light.off") == P.home_cell("media.off") == "home.off" and P.home_cell("switch.off") == "home.switches"
    assert P.home_cell("level.set") == "home.setup" and P.home_cell("other.on") == "home.other"
    from zoe_os import home_door
    for verb in home_door.VERBS:
        assert P.CELLS[P.home_cell(verb)].panel_never == (home_door.opens(verb) or verb == home_door.SET_LEVEL), verb
    assert remind_door.AREA.settings == ("reminders.change",) and set(routines_door.AREA.settings) == {"routines.change", "routines.change_given"}
    assert [a.name for a in T.areas() if a.settings] == ["reminders", "routines"]              # this slice wires exactly two


# ---- a guest's grant has a life; an empty list is nobody -----------------------------------------------------------------------
def test_a_named_guests_grant_has_a_life_and_forever_is_only_said_on_purpose():
    """A grant to a named guest made with no life stated gets 14 days; once it has passed the guest is "anyone at the
    panel" (the closed code says so); ``never`` is explicit; a row that states no life for a guest's cells is already
    lapsed. Control run: with ``lapsed`` never comparing the clock the guest still has the grant after 14 days; with the
    default life not stamped by ``apply`` the grant is refused as malformed (a guest's grant with no end cannot be stored)."""
    now, gus = 1_000_000.0, PEOPLE[GUS]
    grant = [{"in": "profiles", "of": GUS, "cell": "lists.manage", "value": A}]
    made = P.apply(body(), grant, PEOPLE, now)
    assert made["expires"] == {GUS: now + P.GUEST_LIFE} and P.GUEST_LIFE == 14 * 86400
    stored, clock = P.validate(made, PEOPLE), [now]
    pol = P.parse(stored)
    pol.clock = lambda: clock[0]
    assert pol.decided("lists.manage", gus) == (A, P.PROFILE) and not pol.lapsed(gus)
    clock[0] = now + P.GUEST_LIFE
    assert pol.lapsed(gus) and pol.decided("lists.manage", gus) == (R, P.EXPIRED) and pol.refusal("lists.manage", gus) == P.GUEST_EXPIRED
    assert pol.value("people.change", gus) == R and pol.value("music.play", gus) == A      # exactly the panel's cells now
    assert not pol.lapsed(PEOPLE[KIP]) and not pol.lapsed(None)
    forever = P.parse(P.validate(P.apply(stored, [{"in": "expires", "of": GUS, "value": P.NEVER}], PEOPLE, now), PEOPLE))
    forever.clock = lambda: now * 1000
    assert forever.value("lists.manage", gus) == A
    until = P.apply(stored, [{"in": "expires", "of": GUS, "value": now + 60}], PEOPLE, now)
    assert until["expires"] == {GUS: now + 60}                                             # a stated time is kept
    assert P.apply(stored, [{"in": "expires", "of": GUS, "value": None}], PEOPLE, now + 5)["expires"] == {GUS: now + 5 + P.GUEST_LIFE}
    assert "expires" not in P.validate(P.apply(body(), [{"in": "profiles", "of": KIP, "cell": "lists.manage", "value": A}], PEOPLE, now), PEOPLE)
    assert P.parse(body(profiles={GUS: {"lists.manage": A}})).value("lists.manage", gus) == R           # written by hand: lapsed
    for bad, code in ((body(profiles={GUS: {"lists.manage": A}}), P.MALFORMED), (body(expires={KIP: P.NEVER}), P.MALFORMED),
                      (body(expires={GUS: "soon"}), P.MALFORMED), (body(expires={GUS: -1}), P.MALFORMED),
                      (body(expires={GUS: True}), P.MALFORMED), (body(expires={ZED: P.NEVER}), "unknown_person"),
                      (body(expires=[GUS]), P.MALFORMED)):
        with pytest.raises(P.Invalid) as exc:
            P.validate(bad, PEOPLE)
        assert exc.value.code == code, bad


def test_an_empty_list_is_nobody_and_nothing_never_everybody_or_everything():
    """No admins stated is no admin; no changes is no change; an entry that holds nothing follows its template. And a
    change of admins that would leave THE PERSON MAKING IT without admin is not applied. Control run: with the ``by`` test
    dropped from ``admins_after`` the admin removes themself."""
    assert P.admins_after([], PEOPLE) == (frozenset(), False) and P.admins_after((), {}) == (frozenset(), False)
    start = P.validate(body(templates={"child": {"lists.manage": A}}, panel={"music.play": R}), PEOPLE)
    assert P.validate(P.apply(start, [], PEOPLE), PEOPLE) == start
    empty = P.parse(body(templates={"child": {}, "guest": {}}, profiles={KIP: {}, OVA: {}}, panel={}))
    for who in ENTRIES.values():
        assert empty.projection(who) == P.DEFAULT.projection(who)
    assert P.admins_after([OVA], PEOPLE, previous={OVA, ADU}, by=ADU) == (frozenset({OVA, ADU}), True)
    assert P.admins_after([], PEOPLE, previous={OVA, ADU}, by=ADU) == (frozenset({OVA, ADU}), True)
    assert P.admins_after([ADU], PEOPLE, previous={OVA, ADU}, by=ADU) == (frozenset({ADU}), False)       # removing someone else
    assert P.admins_after([OVA], PEOPLE, previous={ADU}, by=OVA) == (frozenset({OVA}), False)            # (not an admin: no guard)
    assert set(P.REFUSALS) == {P.PROFILE, P.TEMPLATE, P.BUILT, P.INVARIANT, P.STRICT, P.EXPIRED}         # a code for every step
