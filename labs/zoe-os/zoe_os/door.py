"""The door: the kernel DECIDES and RECORDS a change to something production holds; the thing itself stays where it is.

Owner decision 2026-11-18 (``docs/architecture/zoe-os-cutover-plan.md``): for each AREA (lists, reminders, ...) production asks
before a change ("may this person do this verb to this thing?"), makes the change itself in its own store, then reports the
outcome. Nothing here holds a list or a reminder. This module is the ONE mechanism every area shares; an area is only a name, its
verbs and its permission table (``Area``; ``lists.AREA``, ``remind_door.AREA``). A new area adds a table, never a second door.

What is recorded, and what is NOT:

* an ASK that is allowed leaves one receipt event (outcome ``allowed``: the verb, the acting person, the id of the thing changed and of its parts, and
  its owner and visibility AS TOLD by the caller, plus the caller's turn id when given) and one write-ahead intent row;
* the REPORT closes that intent with a second small receipt (``done`` or ``failed``) that cites the first;
* an ask that is never reported is an open intent: the next start gives it an ``uncertain`` receipt (``Dispatcher.recover``), like
  every other action the kernel did not see finish;
* a REFUSAL is a refusal event (who asked, the verb, a fixed reason code; the thing's id only when the person is known).

IDS ONLY. No text, no name, no contents, no before-state snapshot, and no row per existing part: the cost of an
act does not grow with the thing changed (``tests/test_lists_door.py`` pins rows per act and that ``snapshot_dependencies`` stays empty).
Because no TEXT is ever stored for these verbs, a forget has nothing of the text to scrub here; the ids, the acting person and
the told owner are ordinary event fields and member links, so a person's forget reaches these records like any other.

ORDER AGAINST A FORGET (the caller's asks run on their own connection, so one can reach the kernel AFTER a later forget of a
member it names). The caller sends its erase stamp for every member an ask names (``stamps``), and its whole-person forgets carry
the same stamp (``spine.forget(stamp=...)``, kept as that person's erase mark). Under the kernel lock, an ask whose stamp for the
acting person or the owner is NOT STRICTLY NEWER than that person's mark was made before their forget was sent: it writes nothing that names
anyone (an allowed one is refused ``erased``, with a bare refusal event; a refused one keeps its reason code, unnamed). A strictly
newer stamp is recorded as usual: a forgotten member who acts again is recorded afresh (the caller moves its count on only once
this kernel has confirmed the forget, so equal means "read before that forget was confirmed"). A named member with a mark and NO stamp
(an older caller) is treated as older. A report needs no stamp to be safe (a whole-person forget removes every open ask that names
the person, as actor or owner, so there is nothing left to close), and one that carries a stale stamp is refused the same way.
Scoped forgets (entity, topic, seqs) set no mark: an ask holds ids only, so it cannot write back what they erased.
An AREA forget (``spine.forget(area=...)``: the person's records of one area's door, ``Door.records``) keeps its stamp as
their mark FOR THAT AREA: a later ask of that area naming them, stamped not strictly newer, writes nothing that names anyone,
exactly as above; other areas are untouched, and a verb that records a forget already made (``Area.forgets``) is not held back
when it names no thing. A person the kernel holds records of beyond the door (a watch-only shadow's) is forgotten WHOLE instead
(``Spine._beyond_doors``): decided by what is held, never by the caller's flags.

The rules are household rules by ROLE (``capability.Person.role``), not a consent a skill collected: a thing belongs to its owner
or to the house, whatever skill carried the request. The calling skill is still bounded by its manifest (it must name the verb).
Not on the roster = unknown = refused (least access), for an actor AND for an owner (``Area.former``: the CURRENT roster, for
both; lists alone keeps former members). An owner the kernel does not know at all is not a person it could later forget, so
their id is never written.
"""
from __future__ import annotations

import json
import re
from dataclasses import dataclass
from typing import Callable

from .events import Event, Kind, Visibility
from .spine import KERNEL, Decision, Refused, erase_stamp

HOUSEHOLD, PRIVATE = "household", "private"
PANEL = "panel"                         # ``via``: the shared panel acting for the house, nobody identified
OUTCOMES = ("done", "failed")
MAX_PARTS = 16
UNKNOWN_PERSON, NOT_OWNER, ADULTS_ONLY, NOT_IN_MANIFEST = "unknown_person", "not_owner", "adults_only", "not_in_manifest"
ERASED = "erased"                       # the ask or report was made before a forget of a member it names: nothing is recorded
MAX_STAMPS = 4
#: WHO STARTED THE WORK an ask belongs to (``started_by``, a closed code; ``door_ask_by`` and the confirmation ops carry it, the
#: older ``door_ask`` does not and is decided exactly as before). Work NOBODY started may read and draft: it never performs a
#: verb its area lists as ``guarded`` and it never ASKS a person anything: the answer is the refusal ``nobody_asked``, recorded.
STARTED_BY = ("member_spoken", "member_touch", "routine", "night_job", "notice", "inbound_message", "transcript", "system")
NOBODY = frozenset({"night_job", "notice", "inbound_message", "transcript"})
NOBODY_ASKED, UNCERTAIN_TARGET = "nobody_asked", "uncertain_target"
#: READ-ONLY IS A CLOSED LIST. A confirmation's action that a dead kernel left running ends ``did_not_run`` (safe to ask
#: again) only when its verb is here; every other verb, a new or unknown one included, counts as having changed something
#: and ends ``uncertain``. (The lookups area's verbs; ``tests/test_confirmations.py`` pins the two equal.)
READ_ONLY = frozenset({"lookup.weather", "lookup.web_search", "lookup.web_fetch"})
_ID = re.compile(r"[A-Za-z0-9._:@_-]{1,80}\Z")   # the id shapes Zoe uses: uuids, and ids such as ``member_ova`` / ``demo_bar_0001``


@dataclass(frozen=True)
class Area:
    """One area of the door. ``decide(people, verb, actor, *, via, owner, visibility) -> Decision`` is its whole permission table;
    ``target`` is the record's key for the id of the thing changed, ``parts`` the key for the ids of its parts (None: it has none).
    An area whose acts change no THING (lookups, messages) has ``target=None``, and may also refuse ``owner`` and ``turn``
    (``owner=False`` / ``turn=False``): an ask for it that supplies any field the area does not have is malformed and rejected
    BEFORE anything is read or written, so no caller text (a query, an address) can ride in on an id-shaped field.

    ``former``: who ACTS in this area, and whose things can be changed in it. False (the default, every area but lists): only
    the CURRENT roster; a member taken off it whom the kernel still holds a record for (kept so they can be forgotten) is nobody
    here, ``unknown_person``, exactly as a stranger is: they change nothing, and NOBODY changes what is theirs (an ask that
    names them as the owner is refused, whoever asks). What they left is removed by FORGETTING them, which never asks this
    door, or changed again once they are back on the roster. True: such a member still acts, with least access, and still
    owns (``lists``: the rule main pinned for it before the other areas existed, ``tests/test_roster_sync.py``; changing it
    is a household decision, not a refactor)."""
    name: str
    verbs: tuple
    decide: Callable
    target: str | None
    parts: str | None = None
    owner: bool = True
    turn: bool = True
    former: bool = False
    #: True: ``decide`` is also handed ``target=`` (the id asked about), because its table depends on WHAT the thing is and
    #: must not take the caller's verb for it (home control: the target must be able to be the verb's kind, ``home_door.fits``).
    sees_target: bool = False
    #: ``(target, owner) -> bool``: what a REAL id of this area looks like, for an area whose ids a caller could fill with text
    #: (memory: ``memory_door.is_row_id``). A target that is not one is DROPPED before the ask is decided or recorded (the
    #: act is still decided and recorded, with no target), so nothing but a real id is ever written. None: any id (``_ID``).
    target_shape: Callable | None = None
    #: the verbs that RECORD a forget production has already made (memory: ``memory.forget``). Such a record told with no
    #: target holds nothing of what was forgotten, so an AREA forget keeps it (``Door.records``) and the area's erase mark does
    #: not hold it back (``ask``): a forget's own report is never erased by that forget. One that NAMES a thing gets neither.
    forgets: tuple = ()
    #: the verbs work nobody started never performs (``NOBODY``): home control's lock and cover verbs and ``device.set.*``,
    #: every send.
    guarded: tuple = ()
    #: True: a target whose last write ended ``uncertain`` takes no further write until production reports it READ its state
    #: (``uncertain_targets``, ``confirmations.Confirmations.read``): the kernel does not guess what a device did.
    fenced: bool = False
    #: the verbs a fenced target still takes: a stop always works (home control: ``home_door.UNFENCED``).
    unfenced: tuple = ()


def _id(value, *, optional: bool = True) -> str | None:
    if value is None and optional:
        return None
    if not isinstance(value, str) or not _ID.match(value):
        raise ValueError("not an id")
    return value


def _stamps(value) -> dict:
    """``{member id: erase stamp}`` as the caller sent it, checked: ids and stamp pairs only."""
    if value is None:
        return {}
    if not isinstance(value, dict) or len(value) > MAX_STAMPS:
        raise ValueError("malformed stamps")
    return {_id(member, optional=False): erase_stamp(stamp) for member, stamp in value.items()}


def accepted_target(spec: Area, target, owner):
    """The target as the door keeps it: id-shaped, and dropped (None) when it is not a real id of the area
    (``Area.target_shape``: it could be caller text). The ONE place both the door and a confirmation row take it from."""
    target = _id(target)
    if target is not None and spec.target_shape is not None and not spec.target_shape(target, _id(owner)):
        return None                  # not a real id of this area: never decided on, never written
    return target


def settle(db, intent: int, state: str, clock) -> None:
    """The confirmation row (if any) whose action ran under ``intent`` takes its final state, INSIDE the transaction that
    closes the intent; an uncertain end fences the row's target. ``receipts.Dispatcher.recover`` calls this for every ask a
    dead kernel left open, so a row left ``executing`` becomes ``uncertain`` by the same pass and is never run again.
    ``clock`` is read only when a fence is really written: an ask with no row costs an older caller nothing, not even a tick."""
    db.execute("UPDATE confirmations SET state = ? WHERE intent = ? AND state = 'executing'", (state, intent))
    if state == "uncertain":
        for (target,) in db.execute("SELECT fence FROM confirmations WHERE intent = ? AND fence IS NOT NULL", (intent,)).fetchall():
            db.execute("INSERT INTO uncertain_targets (target, ts) VALUES (?, ?) ON CONFLICT (target) DO UPDATE SET ts = excluded.ts", (target, clock()))


class Door:
    """``ask`` then ``report``, for every area. Both run under the spine lock (the server takes it; direct callers get it here)."""

    def __init__(self, spine, enforcer, areas) -> None:
        self.spine, self.enforcer = spine, enforcer
        #: ``() -> the ids on the CURRENT roster``, or None: everyone in the kernel's people is on it. THIS kernel's own (never a
        #: module global: two kernels in one process must not read each other's). The shadow daemon installs its own
        #: (``build``): it keeps a member taken off people.json in the kernel's people while a record names them.
        self.roster: Callable[[], frozenset] | None = None
        #: True once this kernel's store holds a confirmation row (``confirmations.Confirmations`` sets it). Until then an older
        #: caller's ask and report touch neither record table: exactly main's queries.
        self.records_in_use = False
        self.areas = {area.name: area for area in areas}
        self.verbs = {verb: area for area in areas for verb in area.verbs}
        if len(self.verbs) != sum(len(area.verbs) for area in areas):
            raise ValueError("a verb belongs to one area")       # a report finds its ask's area by the verb

    def ask(self, skill: str, area: str, verb: str, person: str, *, via: str | None = None, target: str | None = None, parts=(),
            owner: str | None = None, visibility: str | None = None, turn: str | None = None, stamps=None,
            started_by: str | None = None, question: bool = False, more: dict | None = None, then=None) -> dict:
        """Allowed: ``{"ask": intent id, "seq": the record}``. Refused: raises ``Refused`` whose wire text is the reason code.
        ``stamps``: the caller's erase stamp per member named (module docstring, "ORDER AGAINST A FORGET").
        ``started_by``: who started the work (``STARTED_BY``); None (every older caller) is decided and recorded as before.
        ``question``: decide only, for a question to a person (``confirmations``): a refusal is recorded, nothing is opened.
        ``more`` joins the receipt; ``then(intent, seq)`` runs inside the transaction that stores it."""
        if started_by is not None and started_by not in STARTED_BY:
            raise ValueError("unknown origin")
        spec = self.areas.get(area) if isinstance(area, str) else None
        if spec is None or verb not in spec.verbs or via not in (None, PANEL) or visibility not in (None, HOUSEHOLD, PRIVATE):
            raise ValueError("unknown area, verb, surface or visibility")
        if not isinstance(person, str) or not isinstance(parts, (list, tuple)) or len(parts) > MAX_PARTS \
                or (parts and spec.parts is None) or (target is not None and spec.target is None) \
                or (owner is not None and not spec.owner) or (turn is not None and not spec.turn):
            raise ValueError("malformed ask")       # a field this area does not have: rejected, nothing read or written
        target, owner, turn = accepted_target(spec, target, owner), _id(owner), _id(turn)
        parts = [_id(i, optional=False) for i in parts]
        visibility = visibility or PRIVATE
        stamps = _stamps(stamps)
        with self.spine._lock:
            people = self.enforcer.store.people
            # made before a forget of the acting person or the owner: decided, but nothing that names anyone is written
            named = [m for m in (None if via == PANEL else person, owner) if m]
            # ... or before an AREA forget of theirs: only a told forget that names no thing is let through (one naming a row
            # would put a content-derived id back after that row's forget)
            stale = any(self.spine.erased_after(m, stamps.get(m)) for m in named) or (
                (verb not in spec.forgets or target is not None) and any(
                    self.spine.area_erased_after(m, spec.name, stamps.get(m)) for m in named))
            known = via != PANEL and person in people and not stale
            manifest = self.enforcer.store.manifests.get(skill)
            acting = self._acting(people, spec)
            verdict = Decision(False, NOT_IN_MANIFEST) if manifest is None or verb not in manifest.acts else \
                spec.decide(acting, verb, person, via=via, owner=owner, visibility=visibility,
                            **({"target": target} if spec.sees_target else {}))
            if verdict.allowed and owner is not None and owner not in acting:
                # Not on the roster = refused, for an OWNER as for an actor, and by the SAME roster (``_acting``: the current
                # one, unless the area is ``former``): a member taken off it, kept only so their records can be forgotten, owns
                # nothing anyone may change here, whoever asks and whatever the area's table says (no table has to remember
                # it). An owner the kernel does not know at all is besides not a person it could later FORGET: never written.
                verdict = Decision(False, UNKNOWN_PERSON)
            if verdict.allowed and started_by in NOBODY and (question or verb in spec.guarded):
                verdict = Decision(False, NOBODY_ASKED)      # nobody started this: it does not run and nobody is asked
            # the fence binds the record's asks only (``started_by``): an older caller's ``door_ask`` runs exactly main's queries
            if verdict.allowed and started_by is not None and spec.fenced and target is not None and verb not in spec.unfenced \
                    and self.spine._db.execute(
                    "SELECT 1 FROM uncertain_targets WHERE target = ?", (target,)).fetchone():
                verdict = Decision(False, UNCERTAIN_TARGET)  # its last write may or may not have landed: read it first
            if not verdict.allowed:
                # THE ONE RULE for every area: a refusal keeps the thing's id only when the asker is known and the thing is
                # nobody else's (no owner told, or the asker's own). An owner off the roster means the id is caller text with
                # nobody behind it; an id of ANOTHER member's thing can carry that member's id inside it (a memory row id
                # does), and a refusal is linked to the asker only, so it would outlive its owner's forget.
                tied = known and (owner is None or owner == person)
                self._refuse(skill, verb, verdict.reason, person if known else None, spec.target, target if tied else None)
            if stale:
                self._refuse(skill, verb, ERASED, None, spec.target, None)
            if question:
                return {"known": known}
            grant = self.enforcer.store.of(skill, person) if known else None
            payload = {"action": verb, "skill": skill, "grant_id": grant.id if grant else None, "proof": None, "verified": False,
                       "outcome": "allowed", "reversible": False, "vis": visibility}
            for key, value in ((spec.target, target), (spec.parts, parts), ("owner", owner), ("turn", turn), ("via", via)):
                if key and value:
                    payload[key] = value
            if started_by is not None:
                payload["started_by"] = started_by
            payload.update(more or {})
            opened: list = []

            def open_ask(seq: int) -> None:      # INSIDE the receipt's transaction: an allowed receipt never exists without its
                opened.append(self.spine._db.execute(    # open ask (a crash between the two would leave one recovery cannot close)
                    "INSERT INTO intents (ts, skill, action, person, grant_id, accept_seq, caused_by, undoes) VALUES (?,?,?,?,?,?,?,?)",
                    (self.spine._clock(), skill, verb, person if known else PANEL, payload["grant_id"], None,
                     json.dumps([seq]), None)).lastrowid)
                if then is not None:
                    then(opened[0], seq)
                if self.records_in_use and verb in spec.forgets and target is not None:  # an ALLOWED told forget of one thing, in its own receipt's
                    self.spine._db.execute(                      # transaction: no question about it outlives it. A refused
                        "DELETE FROM confirmations WHERE area = ? AND target = ?", (spec.name, target))   # one deletes nothing

            record = self.spine._kernel_append(self._event(person if known else None, payload), open_ask)
            return {"ask": opened[0], "seq": record.seq}

    def records(self, seqs: set, area: str) -> set | None:
        """Of ``seqs`` (a person's events), the records of ``area``'s door: every receipt and refusal of its verbs, except a
        told forget's own record that names no thing (``Area.forgets``). What an AREA forget erases (``spine.forget(area=)``),
        with what derives from them. None: the door has no such area. Call under the lock."""
        spec = self.areas.get(area) if isinstance(area, str) else None
        if spec is None:
            return None
        out: set = set()
        for chunk in [sorted(seqs)[i:i + 500] for i in range(0, len(seqs), 500)]:
            for seq, kind, raw in self.spine._db.execute(
                    f"SELECT seq, kind, payload FROM events WHERE tombstoned = 0 AND kind IN ('action_receipt', 'refusal')"
                    f" AND seq IN ({','.join('?' * len(chunk))})", chunk):
                body = json.loads(raw or "{}")
                tried = body.get("attempted") or ""
                verb = body.get("action") if kind == "action_receipt" else tried[4:] if tried.startswith("act ") else None
                if verb in spec.verbs and not (verb in spec.forgets and not body.get(spec.target or "")):
                    out.add(seq)
        return out

    def _acting(self, people: dict, spec: Area) -> dict:
        """The people an area's table is decided from: the CURRENT roster only, unless the area says a former member still acts
        (``Area.former``). Every area gets this from here, so no table can forget it, and ``ask`` checks the OWNER against the
        same map. The people map itself (former members kept) still answers whose record a refusal or a report is."""
        if spec.former or self.roster is None:
            return people
        current = self.roster()
        return {member: person for member, person in people.items() if member in current}

    def report(self, skill: str, ask: int, outcome: str | None, *, stamps=None, sent: int | None = None) -> dict:
        """Close one open ask of this skill's with what production says happened. Told, never verified: ``verified`` stays False.
        ``stamps``: the stamps the ask carried; a stale one refuses the report (``erased``) before anything is read or written.
        ``sent`` (``door_outcome``; None = the older ``door_report``, recorded as before): the FACT of whether the request left.
        0: it did not, the record says ``did_not_run`` (asking again is safe). 1 and the answer ``done``: ``done``. 1 and
        anything else (no answer, or a failure after it left): ``uncertain``, and a fenced area's target takes no further
        write until it is read."""
        if type(ask) is not int or (outcome not in OUTCOMES if sent is None else
                                    type(sent) is not int or sent not in (0, 1) or outcome not in ((None, *OUTCOMES) if sent else (None,))):
            raise ValueError("malformed report")
        told = outcome if sent is None else "did_not_run" if not sent else "done" if outcome == "done" else "uncertain"
        stamps = _stamps(stamps)
        with self.spine._lock:
            if any(self.spine.erased_after(member, stamp) for member, stamp in stamps.items()):
                self._refuse(skill, "report", ERASED, None, "", None)
            row = self.spine._db.execute(
                "SELECT action, person, caused_by FROM intents WHERE id = ? AND skill = ? AND receipt_seq IS NULL",
                (ask, skill)).fetchone()
            if row is None or row[0] not in self.verbs:
                raise ValueError("no such open ask")
            got = [(c, self.spine._get(c)) for c in json.loads(row[2] or "[]")]      # one read per cause, as main
            verb, person, causes = row[0], row[1], tuple(c for c, e in got if e)
            first = next((e for _, e in got if e), None)
            # the record's work only for the record's asks (``started_by`` in the receipt) or its report (``sent``): an older
            # caller's ask reported the older way runs exactly main's queries
            record = sent is not None or (first is not None and "started_by" in first.payload)
            payload = {"action": verb, "skill": skill, "grant_id": None, "proof": None, "verified": False, "outcome": told,
                       "reversible": False, "told_by": skill}
            if sent is not None:
                payload["sent"] = sent
            spec = self.verbs[verb]
            fence = first.payload.get(spec.target) if record and told == "uncertain" and spec.fenced and first else None

            def close(seq: int) -> None:
                db = self.spine._db
                db.execute("UPDATE intents SET receipt_seq = ? WHERE id = ?", (seq, ask))
                # a confirmation's action: its row ends with it; without the sent fact only ``done`` is known to be done
                if record:
                    settle(db, ask, told if told in ("done", "did_not_run") else "uncertain", self.spine._clock)
                if fence:
                    db.execute("INSERT INTO uncertain_targets (target, ts) VALUES (?, ?) ON CONFLICT (target) DO UPDATE SET ts = excluded.ts", (fence, self.spine._clock()))

            ev = self.spine._kernel_append(self._event(person if person in self.enforcer.store.people else None, payload, causes), close)
            return {"seq": ev.seq, "outcome": told}

    def fence_of(self, action: str, receipt: dict) -> str | None:
        """The target an ``uncertain`` end of this allowed receipt fences: a fenced area's write asked with the record's
        ``door_ask_by`` (it carries ``started_by``). An older caller's ``door_ask`` is never fenced (as before the record)."""
        spec = self.verbs.get(action)
        if spec is None or not spec.fenced or action in spec.unfenced or "started_by" not in receipt:
            return None
        return receipt.get(spec.target)

    @staticmethod
    def _event(person: str | None, payload: dict, causes: tuple = ()) -> Event:
        """A known person's record is theirs; the panel's (nobody identified) is the household's."""
        return Event(Kind.ACTION_RECEIPT, KERNEL, subject=person, caused_by=causes, payload=payload,
                     visibility=Visibility.PRIVATE if person else Visibility.HOUSEHOLD)

    def _refuse(self, skill: str, verb: str, reason: str, person: str | None, key: str, target: str | None) -> None:
        """A refusal event with fixed codes. ``ask`` passes a target only for a known asker and a thing that is nobody
        else's; caller text with nobody behind it, and another member's id, are never recorded."""
        self.spine.refusals += 1
        payload = {"who": skill, "attempted": f"act {verb}", "reason": reason}
        if person and target:
            payload[key] = target
        record = Event(Kind.REFUSAL, KERNEL, subject=person, visibility=Visibility.KERNEL, payload=payload)
        if self.spine._payload_refusal(record):
            record = Event(Kind.REFUSAL, KERNEL, visibility=Visibility.KERNEL)
        self.spine._append([record])
        raise Refused(reason, reason=reason, wire=reason)
