"""Where the permission record is kept, and who may change it. The model (cells, values, invariants) is ``policy.py``.

THE KERNEL'S OWN STORE. One table in the kernel's database, ``policy(version, ts, made_by, surface, body)``: a change APPENDS a
version; nothing is edited in place except by a forget (below). The newest row is the policy in force:

    no row at all            ``policy.DEFAULT``: every door answers what it answers today
    the newest row unreadable ``policy.STRICTEST`` (every settable cell is refuse, for everyone), ``status = "malformed"``,
                             and the admin's ``restore`` puts back the newest version that still reads
    a readable row           that policy, every invariant applied again as it is read (``policy.parse``)

A change is made under the spine's lock, the lock every door ask is decided under, and the policy in force is read through
``Store.current`` at each ask: the next ask sees a change, with no restart. The row and its receipt land in ONE transaction
and are synced to disk before the answer (permissions are a write the kernel promises across a power cut).

WHO MAY CHANGE IT (invariant 4). ``set`` and ``restore`` are a PERSON's decisions: on the wire only a credential issued as a
surface relays one (``server.KernelServer._person_op``: never a skill, never an automatic job), its manifest must name
``policy.set`` (the brain's does not: a change a model proposes is ``not_in_manifest``), and the person must be an ADMIN:
an adult on the current roster whom the roster file names one (``Store.set_admins``). The bare panel, a guest, a child and
an adult who is not an admin are refused; what makes an admin's session at the panel, a phone or a spoken command VERIFIED
is production's to establish before it sends the admin's id, and the surface it came by (``panel`` | ``phone`` | ``voice``)
is recorded. The last admin cannot be removed (``policy.admins_after``).

WHAT IS RECORDED. A change leaves one receipt event about the admin who made it (the verb, the surface, the version, how
many effective values moved: codes and counts, no other member's id) and one row. A refusal leaves a refusal event with a
fixed code. A preview (``mode="preview"``) writes nothing. Reading (``get``, ``history``) is not recorded: the kernel does
not decide reads.

FORGET (invariant 2). A whole-person forget deletes that person's cells from EVERY version kept and blanks their id where
it says who made a change, inside the forget's own transaction (``Store.purge``, a kernel store purge with a read-back), so
the record never names someone the kernel was asked to forget; if the policy in force named them, the cleaned body is also
appended as a new version, so a caller's cached copy is stale by its version. At most ``KEEP`` versions are kept: a forget
reads a bounded number of rows however long the house has been changing its settings.
"""
from __future__ import annotations

import json

from . import policy as P
from .capability import ADULT
from .door import NOT_IN_MANIFEST, PANEL, UNKNOWN_PERSON
from .events import Event, Kind, Visibility
from .spine import KERNEL, Refused

SET, GET = "policy.set", "policy.get"
ADMINS_ONLY = "admins_only"
SURFACES = ("panel", "phone", "voice")       # how the admin's change reached production; recorded, never trusted for more
FORGET_SURFACE = "forget"                    # a version the kernel itself appended while forgetting someone
COMMIT, PREVIEW = "commit", "preview"
OK, NONE, DAMAGED = "ok", "default", "malformed"
NARROWED = P.REFUSE                           # a move to this value narrows: pending work asked under the old one is withdrawn
STALE, NOTHING_TO_RESTORE = "stale_version", "nothing_to_restore"
KEEP = 64                                    # versions kept: the newest, and enough history for an undo
_SCHEMA = """
CREATE TABLE IF NOT EXISTS policy (
  version INTEGER PRIMARY KEY, ts REAL NOT NULL, made_by TEXT, surface TEXT NOT NULL, body TEXT NOT NULL,
  moved TEXT NOT NULL DEFAULT '[]'
);
"""


class Store:
    """ONE kernel's permission record (``Kernel.policy``). Every method takes the spine's lock."""

    def __init__(self, spine, enforcer, door) -> None:
        self.spine, self.enforcer, self.door = spine, enforcer, door
        self.admins: frozenset = frozenset()     # as the roster file last stated them (``set_admins``)
        self.kept_admin = False                  # True: the file named no admin and the ones before were kept
        self.version, self.status = 0, NONE
        self._policy, self._stale = P.DEFAULT, True
        with spine._lock:
            spine._db.executescript(_SCHEMA)
            self.current()

    # ---- the policy in force --------------------------------------------------------------------------------------------
    def current(self) -> P.Policy:
        """The policy every door decides from NOW (``Door.policy``). Read again from the newest row after anything that
        wrote the table; otherwise one flag test."""
        with self.spine._lock:
            if self._stale:
                row = self.spine._db.execute("SELECT version, body FROM policy ORDER BY version DESC LIMIT 1").fetchone()
                if row is None:
                    self.version, self.status, self._policy = 0, NONE, P.DEFAULT
                else:
                    self.version = row[0]
                    try:
                        self.status, self._policy = OK, self._parse(row[1])
                    except P.Invalid:
                        self.status, self._policy = DAMAGED, P.STRICTEST
                self._stale = False
            return self._policy

    def _parse(self, raw) -> P.Policy:
        policy = P.parse(raw)
        policy.clock = self.spine._clock             # a guest's grant runs out by the KERNEL's clock
        return policy

    def people(self) -> dict:
        """The CURRENT roster's people, as the door decides from them (``Door.roster``)."""
        people, roster = self.enforcer.store.people, self.door.roster
        if roster is None:
            return dict(people)
        current = roster()
        return {member: person for member, person in people.items() if member in current}

    def set_admins(self, stated, *, by: str | None = None) -> frozenset:
        """Take the roster file's ``admins`` (``policy.admins_after``: adults on the current roster only; an empty list is
        nobody, never everybody; the last admin is kept when the file names none; ``by``, the admin making the change when
        one is known, is not removed by their own change)."""
        with self.spine._lock:
            recorded = [r[0] for r in self.spine._db.execute(
                "SELECT made_by FROM policy WHERE made_by IS NOT NULL ORDER BY version DESC")]
            self.admins, self.kept_admin = P.admins_after(stated if isinstance(stated, (list, tuple, set, frozenset)) else (),
                                                          self.people(), previous=self.admins, recorded=recorded, by=by)
            return self.admins

    def is_admin(self, person) -> bool:
        who = self.people().get(person)
        return who is not None and who.role == ADULT and person in self.admins

    # ---- reading --------------------------------------------------------------------------------------------------------
    def get(self, skill: str, *, person: str | None = None, via: str | None = None) -> dict:
        """The projection for ONE entry: a roster member, or the panel (``via="panel"``, no person). Every cell with its
        value and the lookup that decided it, the version, and whether the record is whole."""
        if (person is None) == (via != PANEL) or via not in (None, PANEL):
            raise ValueError("one entry: a person, or the panel")
        with self.spine._lock:
            self._manifest(skill, GET, None)
            policy, who = self.current(), None
            if person is not None:
                who = self.people().get(person)
                if who is None:
                    self._refuse(skill, GET, UNKNOWN_PERSON, None)
            return {"version": self.version, "status": self.status, "entry": PANEL if who is None else who.id,
                    "kind": P._kind(who), "admin": who is not None and self.is_admin(who.id), "expired": policy.lapsed(who),
                    "cells": policy.projection(who)}

    def history(self, skill: str, person: str, *, limit: int = 20) -> dict:
        """The versions kept, newest first, for an admin's history and undo: who (an id, or None once forgotten), when, by
        which surface, whether the version still reads, and WHICH cells it moved for whom (``moved``: ``[entry, cell,
        value]``, codes only, never free text). ``complete`` is False when the history MAY BE INCOMPLETE: older versions
        were pruned, a version is missing or unreadable, or a forget removed a person from it."""
        if type(limit) is not int or not 0 < limit <= KEEP:
            raise ValueError("malformed limit")
        with self.spine._lock:
            self._admin(skill, SET, person)
            db = self.spine._db
            rows = db.execute("SELECT version, ts, made_by, surface, body, moved FROM policy ORDER BY version DESC LIMIT ?",
                              (limit,)).fetchall()
            oldest, count, gaps = db.execute(
                "SELECT COALESCE(MIN(version), 1), COUNT(*), COALESCE(SUM(surface = ? OR made_by IS NULL), 0) FROM policy",
                (FORGET_SURFACE,)).fetchone()
            versions = [{"version": v, "ts": ts, "by": by, "surface": surface, "good": self._good(body) is not None,
                         "moved": json.loads(moved)} for v, ts, by, surface, body, moved in rows]
            whole = oldest == 1 and count == self.version and not gaps and all(v["good"] for v in versions)
            return {"version": self.version, "status": self.status, "complete": bool(whole), "versions": versions}

    # ---- changing -------------------------------------------------------------------------------------------------------
    def set(self, skill: str, person: str, surface: str, changes, *, mode: str = COMMIT, expect: int | None = None) -> dict:
        """Make ``changes`` (``policy.apply``) to the policy in force. ``mode="preview"`` validates and answers the impact
        and writes nothing. ``expect``: the version the admin was shown; a different one in force is refused
        ``stale_version`` (a read-back is never confirmed against a record that moved). Refused: raises ``Refused`` with a
        closed code (an invariant's, a shape code, ``admins_only``, ``not_in_manifest``, ``unknown_person``)."""
        self._shape(surface, mode, expect)
        with self.spine._lock:
            self._admin(skill, SET, person)
            self.current()
            self._expect(skill, person, expect, mode)
            if self.status == DAMAGED:              # nothing to change: the admin restores first
                self._invalid(skill, person, DAMAGED, mode)
            return self._change(skill, person, surface, mode,
                                lambda people: P.apply(self._policy.body(), changes, people, self.spine._clock()))

    def restore(self, skill: str, person: str, surface: str, *, version: int | None = None, mode: str = COMMIT,
                expect: int | None = None) -> dict:
        """Put an earlier version back, as a NEW version (so an undo is itself in the history). ``version``: that one;
        None: the newest version that still reads (the way out of a damaged record)."""
        self._shape(surface, mode, expect)
        if version is not None and type(version) is not int:
            raise ValueError("malformed version")
        with self.spine._lock:
            self._admin(skill, SET, person)
            self.current()
            self._expect(skill, person, expect, mode)
            rows = self.spine._db.execute("SELECT version, body FROM policy WHERE version = ?", (version,)).fetchall() \
                if version is not None else self.spine._db.execute("SELECT version, body FROM policy ORDER BY version DESC")
            body = next((good for _v, text in rows if (good := self._good(text)) is not None), None)
            if body is None:
                self._invalid(skill, person, NOTHING_TO_RESTORE, mode)
            return self._change(skill, person, surface, mode, lambda people: P.apply(body, (), people, self.spine._clock()))

    def _change(self, skill: str, person: str, surface: str, mode: str, make) -> dict:
        people = self.people()
        try:
            body = P.validate(make(people), people)
        except P.Invalid as bad:
            self._invalid(skill, person, bad.code, mode)
        new = self._parse(body)
        moved = P.impact(self._policy, new, people)
        # ``narrowed``: the entries a cell was TAKEN from, so the caller can withdraw that person's pending work in that area
        # (a widened cell never applies to work already asked: that was decided when it was asked)
        out = {"version": self.version, "impact": moved, "risky": any(m["risky"] for m in moved), "committed": False,
               "narrowed": [{"entry": m["entry"], "area": P.CELLS[m["cell"]].area, "cell": m["cell"]}
                            for m in moved if m["value"] == NARROWED]}
        if mode == PREVIEW or (self.status == OK and body == self._policy.body()):
            return out                              # a preview, or nothing to store
        version = self.version + 1
        payload = {"action": SET, "skill": skill, "grant_id": None, "proof": None, "verified": False, "outcome": "done",
                   "reversible": False, "via": surface, "policy": version, "moved": len(moved)}

        def row(_seq: int) -> None:                 # INSIDE the receipt's transaction: a version never exists without it
            self._insert(version, person, surface, body, [[m["entry"], m["cell"], m["value"]] for m in moved])

        self.spine._kernel_append(Event(Kind.ACTION_RECEIPT, KERNEL, subject=person, payload=payload,
                                        visibility=Visibility.PRIVATE), row)
        self.spine._db.execute("PRAGMA wal_checkpoint(TRUNCATE)")       # on disk before the answer
        self.version, self.status, self._policy, self._stale = version, OK, new, False
        return {**out, "version": version, "committed": True}

    def _insert(self, version: int, by: str | None, surface: str, body: dict, moved=()) -> None:
        db = self.spine._db
        db.execute("INSERT INTO policy (version, ts, made_by, surface, body, moved) VALUES (?,?,?,?,?,?)",
                   (version, self.spine._clock(), by, surface, json.dumps(body, sort_keys=True, separators=(",", ":")),
                    json.dumps(list(moved), separators=(",", ":"))))
        db.execute("DELETE FROM policy WHERE version <= ?", (version - KEEP,))

    @staticmethod
    def _good(text) -> dict | None:
        """A stored body that still reads, as the body it states now; else None."""
        try:
            return P.parse(text).body()
        except P.Invalid:
            return None

    # ---- who may -------------------------------------------------------------------------------------------------------
    @staticmethod
    def _shape(surface, mode, expect) -> None:
        if surface not in SURFACES or mode not in (COMMIT, PREVIEW) or (expect is not None and type(expect) is not int):
            raise ValueError("malformed policy change")

    def _manifest(self, skill: str, verb: str, person: str | None) -> None:
        manifest = self.enforcer.store.manifests.get(skill)
        if manifest is None or verb not in manifest.acts:
            self._refuse(skill, verb, NOT_IN_MANIFEST, person if person in self.enforcer.store.people else None)

    def _admin(self, skill: str, verb: str, person: str) -> None:
        """Invariant 4: the manifest names the verb, the person is on the current roster, an adult, and an admin."""
        self._manifest(skill, verb, person)
        if not isinstance(person, str) or person not in self.people():
            self._refuse(skill, verb, UNKNOWN_PERSON, None)
        if not self.is_admin(person):
            self._refuse(skill, verb, ADMINS_ONLY, person)

    def _expect(self, skill: str, person: str, expect: int | None, mode: str) -> None:
        if expect is not None and expect != self.version:
            self._invalid(skill, person, STALE, mode)

    def _invalid(self, skill: str, person: str, code: str, mode: str) -> None:
        """A change the record does not take: the code goes back; only a real attempt (not a preview) is recorded."""
        if mode == PREVIEW:
            raise Refused(code, reason=code, wire=code)
        self._refuse(skill, SET, code, person)

    def _refuse(self, skill: str, verb: str, reason: str, person: str | None) -> None:
        """A refusal event with fixed codes (``door.Door._refuse``'s shape); an unknown id is never recorded."""
        self.spine.refusals += 1
        record = Event(Kind.REFUSAL, KERNEL, subject=person, visibility=Visibility.KERNEL,
                       payload={"who": skill, "attempted": f"act {verb}", "reason": reason})
        if self.spine._payload_refusal(record):
            record = Event(Kind.REFUSAL, KERNEL, visibility=Visibility.KERNEL)
        self.spine._append([record])
        raise Refused(reason, reason=reason, wire=reason)

    # ---- forget ---------------------------------------------------------------------------------------------------------
    @staticmethod
    def _without(text: str, subject: str):
        """``(body text without the subject's cells, did it name them)`` for one stored body. A body that cannot be read
        is blanked when the id appears in it at all (it stays unreadable; nothing of them is kept)."""
        try:
            raw = json.loads(text)
        except (ValueError, RecursionError):
            raw = None
        if not isinstance(raw, dict) or not all(isinstance(raw.get(s, {}), dict) for s in ("profiles", "expires")):
            return ("", True) if subject in text else (text, False)
        if subject not in raw.get("profiles", {}) and subject not in raw.get("expires", {}):
            return text, False
        for section in ("profiles", "expires"):
            raw.get(section, {}).pop(subject, None)
        return json.dumps(raw, sort_keys=True, separators=(",", ":")), True

    @staticmethod
    def _moves_without(text: str, subject: str):
        """``(the moved list without the subject's, did it name them)``."""
        try:
            moved = json.loads(text)
            kept = [m for m in moved if m[0] != subject]
        except (ValueError, TypeError, IndexError, KeyError):
            return "[]", True
        return json.dumps(kept, separators=(",", ":")), len(kept) != len(moved)

    def purge(self, subject: str, events) -> None:
        """The kernel's store purge (``Kernel.register_store_purge``), called INSIDE a forget's transaction. Only a
        whole-person forget (``events is None``) reaches the record: a scoped one erases events, and a cell is not one."""
        if events is not None:
            return
        db, newest = self.spine._db, None
        for version, by, text, moved in db.execute("SELECT version, made_by, body, moved FROM policy ORDER BY version").fetchall():
            clean, named = self._without(text, subject)
            moves, moved_them = self._moves_without(moved, subject)
            if named or moved_them or by == subject:
                db.execute("UPDATE policy SET made_by = ?, body = ?, moved = ? WHERE version = ?",
                           (None if by == subject else by, clean, moves, version))
            newest = (version, clean, named)
        if newest is not None and newest[2] and (good := self._good(newest[1])) is not None:
            self._insert(newest[0] + 1, None, FORGET_SURFACE, good)     # a new version: a cached copy of the old one is stale
        self._stale = True                           # read again after the forget lands (or does not)

    def purged(self, subject: str, events) -> bool:
        """The read-back of ``purge``: no version names the subject, as a profile or as who made it."""
        if events is not None:
            return True
        return not any(by == subject or self._without(text, subject)[1] or self._moves_without(moved, subject)[1]
                       for by, text, moved in self.spine._db.execute("SELECT made_by, body, moved FROM policy"))
