"""The permission record's STORE (``zoe_os/policy_store.py``), in a kernel and over the daemon's wire: no row is today's
behaviour; a change is seen by the very next ask and survives a restart; a damaged row is the strictest policy and can be
restored; only an admin changes it (never a child, a guest, the bare panel, an adult who is not an admin, a skill or the
brain); the last admin is kept; a forget deletes the member's cells from every version; a preview writes nothing.

Each test names the control that was run against it (the code broken, the test seen to fail, the code restored).
Invented people and ids only. The wire tests build the daemon in this process on a temp state directory.
"""
from __future__ import annotations

import json
import os
import shutil
import sqlite3
import tempfile
import threading
from pathlib import Path

import pytest

import door_truth as T
from zoe_os import door, policy as P, policy_store as S
from zoe_os import remind_door, routines_door
from zoe_os.client import Client
from zoe_os.events import Kind
from zoe_os.kernel import Kernel
from zoe_os.spine import Refused

OVA, ADU, KIP, KOP, GUS, ZED = T.OVA, T.ADU, T.KIP, T.KOP, T.GUS, T.ZED
A, R = P.ALLOW, P.REFUSE
RID, ROUTINE = "rem_bar_0001", "0f0e0d0c-0b0a-4908-8706-050403020100"
KIDS_MAY = [{"in": "templates", "of": "child", "cell": "reminders.change", "value": A}]


def kernel(tmp_path, admins=(OVA,)) -> Kernel:
    k = Kernel(str(tmp_path / "k.db"), list(T.PEOPLE.values()))
    k.grants.install({"skill": "door", "acts": [*remind_door.VERBS, *routines_door.VERBS]})
    k.grants.install({"skill": "settings", "acts": [S.SET, S.GET]})
    k.policy.set_admins(admins)
    return k


def change(k, changes, person=OVA, surface="panel", **kw) -> dict:
    return k.policy.set("settings", person, surface, changes, **kw)


def edit(k, actor, verb="reminder.edit", owner=ADU, **kw):
    """A household reminder that is another adult's: the case the ``reminders.change`` cell speaks for."""
    return k.door.ask("door", "reminders", verb, actor, target=RID, owner=owner, visibility="household", **kw)


def reason(call, *args, **kw) -> str:
    with pytest.raises(Refused) as exc:
        call(*args, **kw)
    return exc.value.wire


def rows(tmp_path) -> list:
    con = sqlite3.connect(str(tmp_path / "k.db"))
    try:
        return con.execute("SELECT version, made_by, surface, body FROM policy ORDER BY version").fetchall()
    finally:
        con.close()


def everything(tmp_path) -> str:
    con = sqlite3.connect(str(tmp_path / "k.db"))
    try:
        return repr(con.execute("SELECT * FROM policy ORDER BY version").fetchall())
    finally:
        con.close()


def damage(tmp_path, text="{ this is not a policy") -> None:
    con = sqlite3.connect(str(tmp_path / "k.db"))
    con.execute("UPDATE policy SET body = ? WHERE version = (SELECT MAX(version) FROM policy)", (text,))
    con.commit()
    con.close()


# ---- no row, a change, a restart ---------------------------------------------------------------------------------------------
def test_a_kernel_with_no_policy_row_decides_every_ask_as_before(tmp_path):
    """Through the DOOR (not ``decide`` alone), for both wired areas, every verb, actor, owner and visibility: allowed or
    the same reason code as the table captured before the record existed. Control run: with ``Door.ask`` handing the area
    ``policy.STRICTEST`` instead of the store's, an adult's household ``reminder.edit`` is refused."""
    k = kernel(tmp_path)
    shipped, asked = T.shipped(), 0
    assert (k.policy.version, k.policy.status, k.policy.current()) == (0, S.NONE, P.DEFAULT) and rows(tmp_path) == []
    for area, target in ((remind_door.AREA, RID), (routines_door.AREA, ROUTINE)):
        for verb in area.verbs:
            for (actor, kw), was in zip(T.cases(area, verb), shipped[area.name][verb]):
                if kw["via"] == "panel" and kw["owner"] == actor:
                    continue          # an OWNER who is not on the roster is the door's own refusal, before any table
                try:
                    k.door.ask("door", area.name, verb, actor, target=target, **kw)
                    got = "A"
                except Refused as no:
                    got = T.CODES[no.wire]
                assert got == was, (area.name, verb, actor, kw)
                asked += 1
    assert asked == (5 + 9) * 38
    k.close()


def test_a_change_is_seen_by_the_next_ask_with_no_restart_and_survives_one(tmp_path):
    """Control run: with ``Store._change`` not swapping ``self._policy`` the child's ask right after the change is still
    refused; with ``Store.__init__`` not marking the policy unread (the table never read at start) the version is 0 after
    the restart."""
    k = kernel(tmp_path)
    assert reason(edit, k, KIP) == door.ADULTS_ONLY
    out = change(k, KIDS_MAY)
    assert out["committed"] and out["version"] == 1 and not out["risky"]
    assert {(m["entry"], m["cell"], m["value"]) for m in out["impact"]} == {(KIP, "reminders.change", A), (KOP, "reminders.change", A)}
    assert edit(k, KIP)["ask"] and reason(edit, k, GUS) == door.ADULTS_ONLY           # the very next ask; a guest is as built
    change(k, [{"in": "profiles", "of": ADU, "cell": "reminders.change", "value": R}], surface="voice")
    assert reason(edit, k, ADU, owner=OVA) == P.OFF_PROFILE and edit(k, ADU)["ask"]     # a setting says so; their own stays theirs
    assert edit(k, KIP, "reminder.done")["ask"] and edit(k, "kiosk-1", "reminder.snooze", via="panel")["ask"]
    k.close()
    k = kernel(tmp_path)                                                              # the same database, a new process
    assert (k.policy.version, k.policy.status) == (2, S.OK)
    assert edit(k, KIP)["ask"] and reason(edit, k, ADU, owner=OVA) == P.OFF_PROFILE
    assert [(v, by, surface) for v, by, surface, _ in rows(tmp_path)] == [(1, OVA, "panel"), (2, OVA, "voice")]
    k.close()


def test_both_routine_cells_are_read_from_the_record(tmp_path):
    """The two cells that replaced the routines module's switches, set through the store and asked through the door.
    Control run: with ``routines_door.AREA`` declaring no ``settings`` the door hands no policy and both halves fail."""
    k = kernel(tmp_path)

    def ask(verb, actor, owner, visibility="private"):
        return k.door.ask("door", "routines", verb, actor, target=ROUTINE, owner=owner, visibility=visibility)

    assert reason(ask, routines_door.EDIT_GIVEN, KIP, KIP) == door.ADULTS_ONLY and ask(routines_door.EDIT, KOP, ADU, "household")
    change(k, [{"in": "profiles", "of": KIP, "cell": "routines.change_given", "value": A},
               {"in": "templates", "of": "child", "cell": "routines.change", "value": R}])
    assert ask(routines_door.EDIT_GIVEN, KIP, KIP)["ask"] and reason(ask, routines_door.EDIT_GIVEN, KOP, KOP) == door.ADULTS_ONLY
    assert reason(ask, routines_door.EDIT, KOP, ADU, "household") == P.OFF_ROLE
    assert ask(routines_door.CREATE, KOP, ADU, "household")["ask"] and ask(routines_door.TOLD_VERBS[0], KOP, ADU, "household")["ask"]
    k.close()


def test_only_areas_that_declare_settings_are_handed_the_policy(tmp_path):
    """Every other area keeps its signature (none of them takes ``policy``). Control run: with the ``spec.settings`` test
    dropped from ``Door.ask`` the lists ask raises ``TypeError``."""
    from zoe_os import lists
    k = kernel(tmp_path)
    k.grants.install({"skill": "lists", "acts": list(lists.VERBS)})
    assert k.door.ask("lists", "lists", "item.add", KIP, target="list-qov", owner=ADU, visibility="household")["ask"]
    seen = {}
    spied = remind_door.AREA.decide
    k.door.areas["reminders"] = door.Area("reminders", remind_door.VERBS, lambda *a, **kw: seen.update(kw) or spied(*a, **kw),
                                          target="reminder", settings=remind_door.AREA.settings)
    edit(k, OVA)
    assert seen["policy"] is k.policy.current()
    k.close()


# ---- damage ------------------------------------------------------------------------------------------------------------------
def test_a_damaged_row_is_the_strictest_policy_and_an_admin_restores_the_last_good_one(tmp_path):
    """Control run: with ``Store.current`` answering ``DEFAULT`` for a row it cannot read, the damaged kernel lets an adult
    change another adult's household reminder (a damaged record would LOOSEN to the built defaults)."""
    k = kernel(tmp_path)
    change(k, KIDS_MAY)
    change(k, [{"in": "panel", "cell": "music.play", "value": R}])
    k.close()
    damage(tmp_path)
    k = kernel(tmp_path)
    assert (k.policy.version, k.policy.status, k.policy.current()) == (2, S.DAMAGED, P.STRICTEST)
    assert reason(edit, k, KIP) == P.DAMAGED and reason(edit, k, OVA, owner=ADU) == P.DAMAGED      # everyone, an adult too
    assert edit(k, OVA, owner=OVA)["ask"] and edit(k, KIP, "reminder.done")["ask"]    # their own, and answering: not settings
    assert k.policy.get("settings", person=KIP)["status"] == S.DAMAGED
    assert reason(change, k, KIDS_MAY) == S.DAMAGED                                   # nothing to change: restore first
    assert reason(k.policy.restore, "settings", KIP, "panel") == S.ADMINS_ONLY        # still an admin's alone
    seen = k.policy.restore("settings", OVA, "phone", mode="preview")
    assert not seen["committed"] and k.policy.status == S.DAMAGED
    out = k.policy.restore("settings", OVA, "phone")
    assert out["committed"] and out["version"] == 3 and (k.policy.status, k.policy.version) == (S.OK, 3)
    assert edit(k, KIP)["ask"] and k.policy.current().value("music.play", None) == A   # version 1 is the newest that reads
    assert [h["good"] for h in k.policy.history("settings", OVA)["versions"]] == [True, False, True]
    k.close()


def test_a_row_edited_by_hand_gains_nothing_when_the_kernel_reads_it(tmp_path):
    """Each invariant a row can break, written into the database behind the kernel's back. Control run: with ``parse`` and
    ``decided`` both keeping the panel's grant, the panel's projection shows ``home.locks`` allowed."""
    k = kernel(tmp_path)
    change(k, KIDS_MAY)
    k.close()
    damage(tmp_path, json.dumps({"v": 1, "panel": {"home.locks": A, "messages.outside": A, "memory.forget": A},
                                 "templates": {"child": {"alarms.silence": R, "home.locks": A, "reminders.change": "ask_adult"}},
                                 "profiles": {ZED: {"reminders.change": A}}}))
    k = kernel(tmp_path)
    assert k.policy.status == S.OK
    panel, kid = k.policy.get("settings", via="panel")["cells"], k.policy.get("settings", person=KIP)["cells"]
    assert panel["home.locks"][0] == R and panel["messages.outside"][0] == R and panel["memory.forget"] == [R, P.INVARIANT]
    assert kid["alarms.silence"] == [A, P.INVARIANT] and kid["home.locks"] == [R, P.INVARIANT] and kid["reminders.change"][0] == R
    assert reason(edit, k, ZED) == door.UNKNOWN_PERSON and reason(k.policy.get, "settings", person=ZED) == door.UNKNOWN_PERSON
    k.close()


# ---- who may change it ---------------------------------------------------------------------------------------------------------
@pytest.mark.parametrize("who, code", [(ADU, S.ADMINS_ONLY), (KIP, S.ADMINS_ONLY), (GUS, S.ADMINS_ONLY),
                                       ("kiosk-1", door.UNKNOWN_PERSON), (ZED, door.UNKNOWN_PERSON)])
def test_anyone_but_an_admin_is_refused_and_nothing_is_written(tmp_path, who, code):
    """An adult who is not an admin, a child, a guest, the bare panel's principal, a stranger: refused for a change, a
    preview, a restore and the history alike. Control run: with the ``is_admin`` test dropped from ``Store._admin`` the
    child's change is stored."""
    k = kernel(tmp_path)
    before = k.spine.refusals
    for surface in S.SURFACES:
        assert reason(change, k, KIDS_MAY, person=who, surface=surface) == code
    assert reason(change, k, KIDS_MAY, person=who, mode="preview") == code
    assert reason(k.policy.restore, "settings", who, "panel") == code and reason(k.policy.history, "settings", who) == code
    assert k.spine.refusals == before + 6 and rows(tmp_path) == [] and reason(edit, k, KIP) == door.ADULTS_ONLY
    k.close()
    con = sqlite3.connect(str(tmp_path / "k.db"))
    assert not any("kiosk-1" in str(row) or ZED in str(row) for row in con.execute("SELECT * FROM events"))   # never written
    con.close()


def test_a_skill_whose_manifest_does_not_name_the_verb_cannot_change_or_read_it_and_a_cell_lifts_no_kernel_refusal(tmp_path):
    """Invariant 6. The brain's manifest names neither verb, so a change a model proposes is ``not_in_manifest`` even in
    an admin's name; and no cell makes a verb outside a skill's manifest allowed. Control run: with the manifest test
    dropped from ``Store._admin`` the door skill changes the record."""
    k = kernel(tmp_path)
    assert reason(k.policy.set, "door", OVA, "voice", KIDS_MAY) == door.NOT_IN_MANIFEST
    assert reason(k.policy.set, "nobody", OVA, "voice", KIDS_MAY) == door.NOT_IN_MANIFEST
    assert reason(k.policy.get, "door", person=OVA) == door.NOT_IN_MANIFEST and rows(tmp_path) == []
    change(k, KIDS_MAY)
    k.grants.install({"skill": "narrow", "acts": ["reminder.done"]})
    assert reason(k.door.ask, "narrow", "reminders", "reminder.edit", KIP, target=RID, owner=ADU, visibility="household") \
        == door.NOT_IN_MANIFEST
    for bad in ({"surface": "telepathy"}, {"mode": "maybe"}, {"expect": "1"}):
        with pytest.raises(ValueError):
            change(k, KIDS_MAY, **bad)
    k.close()


def test_the_last_admin_is_kept_and_an_admin_must_be_an_adult_on_the_roster(tmp_path):
    """Control run: with ``set_admins`` storing the stated list as it is, the empty list removes the last admin and the
    child named becomes one."""
    k = kernel(tmp_path, admins=[OVA, KIP, ZED])
    assert k.policy.admins == {OVA} and not k.policy.kept_admin
    assert k.policy.set_admins([]) == {OVA} and k.policy.kept_admin                    # the file names nobody: the last one stays
    assert k.policy.set_admins([KIP]) == {OVA} and k.policy.set_admins("member-adu") == {OVA}
    assert k.policy.set_admins([ADU]) == {ADU} and not k.policy.kept_admin             # replaced
    assert reason(change, k, KIDS_MAY) == S.ADMINS_ONLY and change(k, KIDS_MAY, person=ADU)["committed"]
    assert k.policy.set_admins([OVA], by=ADU) == {ADU} and k.policy.kept_admin         # not by their own change, either
    k.close()
    k = Kernel(str(tmp_path / "k.db"), list(T.PEOPLE.values()))                        # a restart, and a file that names no admin:
    assert k.policy.set_admins([]) == {ADU} and k.policy.kept_admin                    # whoever the record says changed it last
    k.close()
    fresh = Kernel(str(tmp_path / "other.db"), list(T.PEOPLE.values()))
    assert fresh.policy.set_admins([]) == frozenset()                                  # nobody is made an admin who never was
    fresh.close()


# ---- preview, version, history ------------------------------------------------------------------------------------------------
def test_a_preview_writes_nothing_and_answers_the_impact_and_a_moved_record_refuses_a_stale_confirm(tmp_path):
    """The dry run an interface shows, or a spoken change reads back, before anything is stored. Control run: with the
    ``mode == PREVIEW`` return dropped from ``_change`` the preview stores version 1; with ``_expect`` dropped the confirm
    against a moved record is stored."""
    k = kernel(tmp_path)
    events = k.spine.last_seq
    grant = [{"in": "profiles", "of": KIP, "cell": "home.locks", "value": A}]
    seen = change(k, grant, surface="voice", mode="preview", expect=0)
    assert seen == {"version": 0, "committed": False, "risky": True, "narrowed": [], "impact": [
        {"entry": KIP, "kind": "child", "cell": "home.locks", "value": A, "line": "This lets {who} unlock doors.",
         "risky": True, "proof": True}]}
    assert rows(tmp_path) == [] and k.spine.last_seq == events and k.policy.current() is P.DEFAULT
    assert reason(change, k, [{"in": "panel", "cell": "home.locks", "value": A}], mode="preview") == "panel_never"
    assert k.spine.last_seq == events                                                 # a refused PREVIEW is not an attempt
    change(k, KIDS_MAY)                                                               # someone else's change lands first
    assert reason(change, k, grant, surface="voice", expect=0) == S.STALE and len(rows(tmp_path)) == 1
    assert change(k, grant, surface="voice", expect=1)["version"] == 2
    again = change(k, grant)                                                          # nothing to store: no new version
    assert not again["committed"] and again["version"] == 2 and again["impact"] == [] and len(rows(tmp_path)) == 2
    k.close()


@pytest.mark.parametrize("changes, code", [
    ([{"in": "panel", "cell": "messages.outside", "value": A}], "panel_never"),
    ([{"in": "templates", "of": "child", "cell": "memory.forget", "value": R}], "forget_fixed"),
    ([{"in": "profiles", "of": KIP, "cell": "music.quiet", "value": R}], "stop_fixed"),
    ([{"in": "profiles", "of": ADU, "cell": "journal.write", "value": A}], "private_fixed"),
    ([{"in": "profiles", "of": ZED, "cell": "lists.manage", "value": A}], "unknown_person"),
    ([{"in": "profiles", "of": KIP, "cell": "lists.manage", "value": "ask_adult"}], P.NOT_YET),
    ([{"in": "rules", "cell": "lists.manage", "value": A}], P.MALFORMED),
])
def test_a_change_that_breaks_an_invariant_is_refused_by_the_store_with_its_code_and_recorded(tmp_path, changes, code):
    """Control run: with ``_change`` storing the applied body without ``validate`` each of these but the last (which
    ``apply`` itself rejects) is written."""
    k = kernel(tmp_path)
    before = k.spine.refusals
    assert reason(change, k, changes) == code
    assert rows(tmp_path) == [] and k.spine.refusals == before + 1 and k.policy.current() is P.DEFAULT
    k.close()


def test_a_change_leaves_one_receipt_about_the_admin_with_codes_only_and_history_allows_an_undo(tmp_path):
    """Control run: with the surface left out of the receipt the payload assertion fails; with the history read oldest
    first its order assertion fails."""
    k = kernel(tmp_path)
    change(k, KIDS_MAY, surface="phone")
    change(k, [{"in": "profiles", "of": KIP, "cell": "reminders.change", "value": R}], surface="voice")
    receipt = k.spine._get(k.spine.last_seq)
    assert receipt.kind is Kind.ACTION_RECEIPT and receipt.subject == OVA
    assert receipt.payload == {"action": S.SET, "skill": "settings", "grant_id": None, "proof": None, "verified": False,
                               "outcome": "done", "reversible": False, "via": "voice", "policy": 2, "moved": 1}
    assert KIP not in json.dumps(receipt.payload)                                     # the record names nobody but the admin
    assert reason(edit, k, KIP) == P.OFF_PROFILE
    undone = k.policy.restore("settings", OVA, "panel", version=1)                    # undo: version 1 again, as version 3
    assert undone["version"] == 3 and edit(k, KIP)["ask"]
    assert [(h["version"], h["by"], h["surface"]) for h in k.policy.history("settings", OVA)["versions"]] == \
        [(3, OVA, "panel"), (2, OVA, "voice"), (1, OVA, "phone")]
    assert reason(k.policy.restore, "settings", OVA, "panel", version=99) == S.NOTHING_TO_RESTORE
    k.close()


def test_only_a_bounded_number_of_versions_is_kept(tmp_path):
    """A forget reads every version kept, so the number is bounded. Control run: with the prune dropped from ``_insert``
    the table holds every version."""
    k = kernel(tmp_path)
    for n in range(S.KEEP + 6):
        change(k, [{"in": "panel", "cell": "music.play", "value": (R, None)[n % 2]}])
    kept = [v for v, *_ in rows(tmp_path)]
    assert len(kept) == S.KEEP and kept[-1] == k.policy.version == S.KEEP + 6
    assert k.policy.history("settings", OVA, limit=3)["complete"] is False            # older versions are gone: it says so
    k.close()


def test_a_change_answers_which_cells_narrowed_and_the_history_keeps_what_moved_for_whom(tmp_path):
    """``narrowed`` is what the caller withdraws pending work by (a cell TAKEN from an entry; a widened one is not in it).
    The history holds cells and ids, never free text, and says when it may be incomplete. Control run: with ``narrowed``
    built from nothing the first assertion fails; with ``_insert`` storing no moves the history's ``moved`` is empty; with
    ``complete`` always True the forgotten member's gap is not told."""
    k = kernel(tmp_path)
    mixed = [*KIDS_MAY, {"in": "profiles", "of": ADU, "cell": "lists.manage", "value": R},
             {"in": "panel", "cell": "music.play", "value": R}]
    narrowed = [{"entry": ADU, "area": "lists", "cell": "lists.manage"}, {"entry": "panel", "area": "music", "cell": "music.play"}]
    assert change(k, mixed, mode="preview")["narrowed"] == narrowed
    assert change(k, mixed)["narrowed"] == narrowed
    assert change(k, [{"in": "profiles", "of": KOP, "cell": "lists.share", "value": A}])["narrowed"] == []      # only widened
    seen = k.policy.history("settings", OVA)
    assert seen["complete"] is True and seen["versions"][1]["moved"] == [
        [ADU, "lists.manage", R], [KIP, "reminders.change", A], [KOP, "reminders.change", A], ["panel", "music.play", R]]
    assert seen["versions"][0]["moved"] == [[KOP, "lists.share", A]]
    k.spine.forget(KOP, actor=OVA)
    after = k.policy.history("settings", OVA)
    assert after["complete"] is False and KOP not in json.dumps(after)
    k.close()


def test_with_no_admin_named_nobody_changes_the_record_and_a_guests_grant_runs_out_by_the_kernels_clock(tmp_path):
    """An empty admins list is nobody (never everybody). And the life of a guest's grant is counted by the kernel's own
    clock. Control run: with ``Store._parse`` leaving the policy on the wall clock, the guest's fresh grant has already
    lapsed (the test's clock starts in 1970) and the first ask is refused."""
    clock = [1_000_000.0]
    k = Kernel(str(tmp_path / "k.db"), list(T.PEOPLE.values()), clock=lambda: clock[0])
    k.grants.install({"skill": "door", "acts": list(remind_door.VERBS)})
    k.grants.install({"skill": "settings", "acts": [S.SET, S.GET]})
    assert k.policy.set_admins([]) == frozenset()
    for who in (OVA, ADU, KIP, GUS):
        assert reason(change, k, KIDS_MAY, person=who) == S.ADMINS_ONLY
    k.policy.set_admins([OVA])
    change(k, [{"in": "profiles", "of": GUS, "cell": "reminders.change", "value": A}])
    assert edit(k, GUS)["ask"] and k.policy.get("settings", person=GUS)["expired"] is False
    clock[0] += P.GUEST_LIFE + 1
    assert reason(edit, k, GUS) == P.GUEST_EXPIRED and k.policy.get("settings", person=GUS)["expired"] is True
    change(k, [{"in": "expires", "of": GUS, "value": P.NEVER}])                       # forever, said on purpose
    assert edit(k, GUS)["ask"]
    k.close()


# ---- forget --------------------------------------------------------------------------------------------------------------------
def test_forgetting_a_member_deletes_their_cells_from_every_version_and_the_record_stops_naming_them(tmp_path):
    """Invariant 2. The forget itself is never held up; afterwards no version names the member, as a profile or as who
    made a change, and they follow their template again. Control run: with ``Store.purge`` a no-op the read-back refuses
    the forget (``purged`` still finds them); with BOTH no-ops the member's id is still in the policy table."""
    k = kernel(tmp_path, admins=[OVA, ADU])
    change(k, [{"in": "profiles", "of": KIP, "cell": "reminders.change", "value": A}])
    change(k, [{"in": "profiles", "of": ADU, "cell": "reminders.change", "value": R}], person=ADU)
    change(k, [{"in": "profiles", "of": KOP, "cell": "lists.manage", "value": A}])
    assert edit(k, KIP)["ask"]
    k.spine.forget(KIP, actor=OVA)                                                    # a guardian's whole-person forget
    assert reason(edit, k, KIP) == door.ADULTS_ONLY                                   # back on the child template, at once
    assert k.policy.version == 4 and KIP not in k.policy.current().profiles and KOP in k.policy.current().profiles
    k.spine.forget(ADU, actor=ADU)                                                    # an admin who made a change
    assert edit(k, ADU, owner=OVA)["ask"]                                             # their own restriction went with them
    k.close()
    stored = rows(tmp_path)
    assert not any(KIP in str(row) or ADU in str(row) for row in stored)
    assert KIP not in everything(tmp_path) and ADU not in everything(tmp_path) and KOP in everything(tmp_path)   # what moved, too
    assert [(v, by, surface) for v, by, surface, _ in stored] == [(1, OVA, "panel"), (2, None, "panel"), (3, OVA, "panel"),
                                                                 (4, None, S.FORGET_SURFACE), (5, None, S.FORGET_SURFACE)]
    assert json.loads(stored[-1][3])["profiles"] == {KOP: {"lists.manage": A}}
    k = kernel(tmp_path)
    assert (k.policy.version, k.policy.status) == (5, S.OK) and reason(edit, k, KIP) == door.ADULTS_ONLY
    k.close()


def test_a_scoped_forget_leaves_the_cells_and_a_forget_reaches_a_damaged_row_too(tmp_path):
    """A cell is not an event: forgetting one thing a member said does not reset what they may do. Control run: with
    ``purge`` ignoring ``events`` a scoped forget deletes the member's cells."""
    k = kernel(tmp_path)
    change(k, [{"in": "profiles", "of": KIP, "cell": "reminders.change", "value": A}])
    seq = edit(k, KIP)["seq"]
    k.spine.forget(KIP, actor=OVA, seqs=[seq])
    assert edit(k, KIP)["ask"] and k.policy.version == 1
    k.close()
    damage(tmp_path, '{"v": 1, "profiles": {"member-kip": ')                           # cut short: it cannot be read
    k = kernel(tmp_path)
    assert k.policy.status == S.DAMAGED
    k.spine.forget(KIP, actor=OVA)
    k.close()
    assert KIP not in everything(tmp_path)


# ---- the daemon's wire -----------------------------------------------------------------------------------------------------------
class Daemon:
    """The shadow daemon built in THIS process on a temp state directory, served on a thread (no child process)."""

    def __init__(self, people: list, admins=None) -> None:
        import shadow_daemon
        from test_shadow_daemon import settled
        self.state = Path(tempfile.mkdtemp(prefix="zp"))                # short: a socket path is <= 107 bytes
        self.state.chmod(0o700)
        settled(self.state)
        self.write(people, admins)
        self.k, self.srv, creds = shadow_daemon.build(self.state)
        self.creds = creds
        threading.Thread(target=self.srv.serve_forever, daemon=True).start()
        self.clients = {name: Client(self.srv.path, name, cred, timeout=5) for name, cred in creds.items()}

    def write(self, people: list, admins=None) -> None:
        tmp = self.state / "people.json.new"
        tmp.write_text(json.dumps({"people": people} if admins is None else {"people": people, "admins": admins}))
        os.replace(tmp, self.state / "people.json")

    def close(self) -> None:
        for client in self.clients.values():
            client.close()
        self.srv.shutdown()
        self.k.close()
        shutil.rmtree(self.state, ignore_errors=True)


HOUSE = [{"id": OVA, "role": "adult"}, {"id": ADU, "role": "adult"}, {"id": KIP, "role": "child", "guardians": [OVA]}, GUS]


@pytest.fixture
def daemon():
    made: list = []

    def make(people=HOUSE, admins=(OVA,)) -> Daemon:
        made.append(Daemon(people, None if admins is None else list(admins)))
        return made[-1]

    yield make
    for d in made:
        d.close()


def test_the_daemon_serves_the_record_to_the_settings_surface_only(daemon):
    """Over the socket, with the credentials the daemon issues. The brain is refused twice over (not a surface, and its
    manifest does not name the verb); an automatic origin (the voice adapter's credential) is refused; the panel adapter is a surface but its manifest does not name it; a door ask sees the
    change at once. Control run: with ``_person_op`` dropped from ``_op_policy_set`` AND ``policy.set`` added to the brain
    manifest, the brain's change is stored (either one alone still refuses it)."""
    d = daemon()
    settings, brain, panel = d.clients["settings"], d.clients["brain"], d.clients["panel"]

    def edit_as(person):
        return brain.call("door_ask", area="reminders", verb="reminder.edit", person=person, target=RID, owner=ADU,
                          visibility="household")

    assert settings.policy_get(person=KIP)["cells"]["reminders.change"] == [R, P.BUILT]
    assert settings.policy_get(via="panel") == {"version": 0, "status": S.NONE, "entry": "panel", "kind": "panel", "admin": False,
                                               "expired": False,
                                               "cells": P.DEFAULT.projection(None)}
    assert settings.policy_get(person=OVA)["admin"] and not settings.policy_get(person=ADU)["admin"]
    with pytest.raises(Refused, match=door.ADULTS_ONLY):
        edit_as(KIP)
    with pytest.raises(Refused, match="only a person, through a trusted surface"):
        brain.call("policy_set", person=OVA, surface="voice", changes=KIDS_MAY)
    with pytest.raises(Refused, match="only a person, through a trusted surface"):       # an automatic origin (the voice adapter)
        d.clients["voice"].call("policy_restore", person=OVA, surface="voice")
    with pytest.raises(Refused, match=door.NOT_IN_MANIFEST):
        panel.call("policy_set", person=OVA, surface="panel", changes=KIDS_MAY)
    with pytest.raises(Refused, match=door.NOT_IN_MANIFEST):
        brain.call("policy_get", person=OVA)
    with pytest.raises(Refused, match=S.ADMINS_ONLY):
        settings.policy_set(ADU, "phone", KIDS_MAY)
    seen = settings.policy_set(OVA, "voice", KIDS_MAY, mode="preview")
    assert not seen["committed"] and [m["line"] for m in seen["impact"]] == \
        ["This lets {who} set, change or delete a reminder for the whole house."]
    assert settings.policy_set(OVA, "voice", KIDS_MAY, expect=0)["version"] == 1
    assert edit_as(KIP)["ask"] and settings.policy_get(person=KIP)["cells"]["reminders.change"] == [A, P.TEMPLATE]
    assert settings.policy_history(OVA)["versions"][0]["surface"] == "voice"
    assert settings.policy_restore(OVA, "panel", mode="preview")["committed"] is False
    assert set(d.creds) == {"voice", "brain", "panel", "settings"}


def test_the_admins_follow_the_roster_file_with_no_restart_and_an_older_file_names_none(daemon):
    """``admins`` sits beside ``people``; a file without it (what zoe-data writes today) names no admin, so nobody can
    change the record and every door answers as built. Control run: with ``set_admins`` dropped from ``sync_roster`` the
    newly named admin is still refused after the file changes."""
    d = daemon(admins=None)
    settings = d.clients["settings"]
    with pytest.raises(Refused, match=S.ADMINS_ONLY):
        settings.policy_set(OVA, "panel", KIDS_MAY)
    d.write(HOUSE, [ADU, KIP])                                                        # a child named an admin is not one
    assert settings.policy_set(ADU, "panel", KIDS_MAY)["committed"]
    with pytest.raises(Refused, match=S.ADMINS_ONLY):
        settings.policy_set(KIP, "panel", KIDS_MAY)
    d.write(HOUSE)                                                                    # the key gone again: the last admin stays
    assert settings.policy_get(person=ADU)["admin"] and d.k.policy.kept_admin
    d.write([HOUSE[0], HOUSE[2]], [ADU])
    with pytest.raises(Refused, match=door.UNKNOWN_PERSON):                           # taken off the roster: nobody, admin or not
        settings.policy_set(ADU, "panel", [{"in": "panel", "cell": "music.play", "value": R}])
