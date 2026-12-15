"""The confirmation record: a durable row for every action a person is ASKED about first, from the question to what happened.

Production asks a person "shall I?" before some actions (anything that could open the house, a send outside it). The question,
the yes and the outcome live HERE, in the kernel's own store, not in a caller's memory: a restart loses none of them, a yes
buys exactly the action that was asked about, and that action is started at most once.

    asked -> confirmed -> executing -> done | did_not_run | uncertain
    asked -> declined | expired | withdrawn          confirmed -> expired | withdrawn | did_not_run

A row holds IDS AND CODES ONLY (the door's rule): who, on which surface, the area, verb and target, the ids of the turn and
utterance that asked and of the question shown or spoken, and a HASH of the exact arguments. Never the words of either.
The target is the one the door keeps (``door.accepted_target``). SURFACE, UTTERANCE, QUESTION, TURN AND PARTS ARE OPAQUE IDS
SUPPLIED BY THE CALLER: the kernel checks only their shape (``door._id``: 1-80 of ``[A-Za-z0-9._:@-]``); it holds no registry
of them and does NOT check that they are free of words. "Never words" there rests on the caller passing ids.

The rules, each one a test in ``tests/test_confirmations.py``:

* ASK (``ask``): the area's table is asked first, exactly as for ``door_ask``; a refusal is recorded and no row is made. Work
  nobody started (``door.NOBODY``) never asks: ``nobody_asked``.
* A YES IS BOUND TO ONE ROW (``answer``). A tap names the row AND the question it was shown under: a row id with another
  row's question is ``wrong_question``; another person's, surface's or skill's row is ``not_yours`` / ``no_such_confirmation``.
  The first answer wins (``already_answered``); the same answer delivered again (same ``answer_id``) is the same result.
* A BARE YES (no row id) answers only the NEWEST unanswered row that person was asked on that surface, and only if the caller
  says the last question they saw is that row's (``question``) and their newest utterance before the answer is the one that
  asked (``newest_utterance``). Anything else is ``stale``. The kernel compares ids; it does not guess.
* THE YES IS RE-CHECKED, twice: when it is given the area's table is asked again (a person who lost the right in between gets
  the table's refusal, and the row ends ``did_not_run``); when the action is started (``run``) the table is asked a last time
  and the arguments' hash must equal the one stored (``changed``: nothing runs). An expired or withdrawn row runs nothing.
* RUN ONCE: ``run`` moves the row to ``executing`` in the SAME transaction that writes the door's receipt and opens its
  write-ahead ask, BEFORE production sends anything, and only one caller is ever given the go (``already_run`` after).
* THE OUTCOME is the door's report on that ask (``door_outcome``, ``Door.report``) with the ``sent`` fact: not sent =
  ``did_not_run`` (asking again is safe), sent and answered done = ``done``, sent otherwise = ``uncertain``.
* A KERNEL THAT STOPPED while a row was ``executing`` finds its ask open at the next start: ``receipts.Dispatcher.recover``
  closes it ``uncertain`` and the row with it (``door.settle``). It is never run again.
* WITHDRAWN (``withdraw``): a stop or "never mind" for a turn ends every row that turn opened and no later yes revives one.
* DECLINED stays declined. The same action asked again is a NEW row. A no comes back with the fixed sentence ``SAY[DECLINED]``.
* THE REQUESTER'S CURRENT STANDING decides, at the yes and at the run: the row names who asked, and the table is asked about
  THAT person as they stand now; never as they stood at the question, never whoever is at the panel now.
* NARROWING SOMEONE'S ACCESS ends their open rows at once (``withdraw_pending``: ``withdrawn``, and a later yes is told
  ``access_changed``). Widening it afterwards revives nothing: a row is only ever what was asked.
* UNCERTAIN UNTIL READ: an uncertain end on a fenced area's target (home control) refuses further writes to that target
  (``uncertain_target``) until production reports it read the device's state (``read``).

No model is called and nothing here is a rule engine: the area tables decide, this module only keeps the row honest.
"""
from __future__ import annotations

import hashlib
import json
import re
import uuid

from . import door as _door
from .door import NOT_IN_MANIFEST, PANEL, Door
from .spine import Refused

RECORD = 1          # the version of this record's ops, sent back by ``ask``
ASKED, CONFIRMED, EXECUTING, DONE, DID_NOT_RUN = "asked", "confirmed", "executing", "done", "did_not_run"
UNCERTAIN, DECLINED, EXPIRED, WITHDRAWN = "uncertain", "declined", "expired", "withdrawn"
YES, NO = "yes", "no"
DEFAULT_TTL_S, MAX_TTL_S = 30, 900
NO_SUCH, WRONG_QUESTION, NOT_YOURS, ALREADY_ANSWERED = "no_such_confirmation", "wrong_question", "not_yours", "already_answered"
NOTHING_ASKED, STALE, NOT_CONFIRMED, CHANGED, ALREADY_RUN = "nothing_asked", "stale", "not_confirmed", "changed", "already_run"
ACCESS_CHANGED = "access_changed"
#: what a caller (and the model behind it) is handed with a final answer: fixed sentences, so "no" is never read as "try again"
SAY = {DECLINED: "Denied. It did not run. Do not run it again or ask again; a new request needs a fresh ask.",
       ALREADY_RUN: "That approval was already used. It authorises nothing else; a new request needs a fresh ask."}
_HASH = re.compile(r"[0-9a-f]{64}\Z")
_ROW = re.compile(r"[0-9a-f]{32}\Z")      # a row id: ``uuid4().hex``, made HERE (never by the database, never by a caller)
_COLS = ("id", "expires", "state", "skill", "person", "via", "surface", "area", "verb", "target", "parts", "owner", "visibility",
         "args_hash", "turn", "utterance", "question", "started_by", "answer", "answer_id", "intent", "ended")
_SELECT = f"SELECT {', '.join(_COLS)} FROM confirmations "


def args_hash(args) -> str:
    """THE canonical hash of an action's arguments: what a caller stores at the question and gives again at the run."""
    return hashlib.sha256(json.dumps(args, sort_keys=True, separators=(",", ":"), ensure_ascii=False).encode()).hexdigest()


class Confirmations:
    """Every method runs under the spine lock, and a state only ever moves by a statement that names the state it leaves."""

    def __init__(self, door: Door) -> None:
        self.door, self.spine, self.db = door, door.spine, door.spine._db
        door.records_in_use = self.db.execute("SELECT 1 FROM confirmations LIMIT 1").fetchone() is not None

    # ---- the question ----------------------------------------------------------------------------------------------
    def ask(self, skill: str, area: str, verb: str, person: str, *, surface: str, args_hash: str, utterance: str, question: str,
            started_by: str, turn: str, ttl_s: int = DEFAULT_TTL_S, via: str | None = None, target: str | None = None, parts=(),
            owner: str | None = None, visibility: str | None = None, stamps=None) -> dict:
        """A person is about to be asked. Allowed: ``{"confirmation": row id, "expires": when, "record": RECORD}``."""
        surface, utterance, question, turn = (_door._id(v, optional=False) for v in (surface, utterance, question, turn))
        if not isinstance(args_hash, str) or not _HASH.match(args_hash) or type(ttl_s) is not int or not 0 < ttl_s <= MAX_TTL_S \
                or started_by not in _door.STARTED_BY:
            raise ValueError("malformed confirmation")
        spec = self.door.areas.get(area) if isinstance(area, str) else None
        if spec is not None:            # only the shape the door keeps: never caller text (an unknown area: the door refuses)
            target = _door.accepted_target(spec, target, owner)
        row = {"skill": skill, "area": area, "verb": verb, "person": person, "via": via, "target": target,
               "parts": json.dumps(list(parts) if isinstance(parts, (list, tuple)) else None), "owner": owner,
               "visibility": visibility, "turn": turn, "started_by": started_by}
        with self.spine._lock:
            known = self._decide(row, stamps, question=True)["known"]
            now, spec = self.spine._clock(), self.door.areas[area]
            made = uuid.uuid4().hex
            self.db.execute(
                "INSERT INTO confirmations (id, ts, expires, state, skill, person, via, surface, area, verb, target, parts, owner,"
                " visibility, args_hash, turn, utterance, question, started_by, fence) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                (made, now, now + ttl_s, ASKED, skill, person if known else PANEL, via, surface, area, verb, target, row["parts"], owner,
                 visibility, args_hash, turn, utterance, question, started_by, target if spec.fenced else None))
            self.door.records_in_use = True
            return {"confirmation": made, "expires": now + ttl_s, "record": RECORD}

    def _decide(self, row: dict, stamps, **how) -> dict:
        """The door, asked about a row's action with the row's own stored ids (never a caller's second telling of them)."""
        spec = self.door.areas.get(row["area"]) if isinstance(row["area"], str) else None
        return self.door.ask(row["skill"], row["area"], row["verb"], row["person"], via=row["via"], target=row["target"],
                             parts=json.loads(row["parts"]), owner=row["owner"], visibility=row["visibility"],
                             turn=row["turn"] if spec is not None and spec.turn else None, stamps=stamps,
                             started_by=row["started_by"], **how)

    # ---- the answer ------------------------------------------------------------------------------------------------
    def answer(self, skill: str, answer: str, answer_id: str, person: str, *, surface: str, question: str,
               confirmation: str | None = None, via: str | None = None, newest_utterance: str | None = None, stamps=None) -> dict:
        """A yes or a no. ``{"confirmation": row id, "answer": answer}``, the same for the same answer delivered again."""
        if answer not in (YES, NO) or via not in (None, PANEL) or not isinstance(person, str) \
                or (confirmation is not None and not (isinstance(confirmation, str) and _ROW.match(confirmation))):
            raise ValueError("malformed answer")
        answer_id, surface, question = (_door._id(v, optional=False) for v in (answer_id, surface, question))
        newest_utterance, who = _door._id(newest_utterance), PANEL if via == PANEL else person
        with self.spine._lock:
            prior = self.db.execute(_SELECT + "WHERE skill = ? AND answer_id = ?", (skill, answer_id)).fetchone()
            if prior is not None:           # this very answer again: the same result, nothing moves. Reused for another: no.
                done = dict(zip(_COLS, prior))
                if (done["person"], done["via"], done["surface"]) != (who, via, surface):
                    self._refuse(skill, done, NOT_YOURS)      # checked BEFORE anything is replayed: not their answer to repeat
                if done["answer"] != answer or confirmation not in (None, done["id"]):
                    self._refuse(skill, None, ALREADY_ANSWERED)
                if done["question"] != question:
                    self._refuse(skill, done, WRONG_QUESTION)
                return self._answered(done["id"], answer)
            if confirmation is None:        # a bare yes: only the newest unanswered question they saw, with nothing said since
                found = self.db.execute(_SELECT + "WHERE skill = ? AND surface = ? AND person = ? AND (via = ? OR (via IS NULL AND ? IS NULL))"
                                        " AND state = 'asked' AND expires > ? ORDER BY ts DESC, id DESC LIMIT 1",
                                        (skill, surface, who, via, via, self.spine._clock())).fetchone()
                if found is None:
                    self._refuse(skill, None, NOTHING_ASKED)
                row = dict(zip(_COLS, found))
                if row["question"] != question or newest_utterance != row["utterance"]:
                    self._refuse(skill, row, STALE)
            else:
                row = self._row(skill, confirmation)
                if row["question"] != question:
                    self._refuse(skill, row, WRONG_QUESTION)
                if (row["person"], row["via"], row["surface"]) != (who, via, surface):
                    self._refuse(skill, row, NOT_YOURS)
            if row["state"] != ASKED:       # the first answer won, or the row ended unanswered
                self._refuse(skill, row, self._ended(row) if row["state"] in (EXPIRED, WITHDRAWN) else ALREADY_ANSWERED)
            if answer == YES:
                try:
                    self._decide(row, stamps, question=True)        # are they STILL allowed? The table again, now
                except Refused:
                    self._move(row, ASKED, DID_NOT_RUN)
                    raise
            self._move(row, ASKED, CONFIRMED if answer == YES else DECLINED, answer, answer_id)
            return self._answered(row["id"], answer)

    @staticmethod
    def _answered(confirmation: str, answer: str) -> dict:
        return {"confirmation": confirmation, "answer": answer} | ({"say": SAY[DECLINED]} if answer == NO else {})

    @staticmethod
    def _ended(row: dict) -> str:
        """The code for a row that ended unanswered or unrun: why it was withdrawn, when the kernel was told why."""
        return row["ended"] or row["state"]

    # ---- the run ---------------------------------------------------------------------------------------------------
    def run(self, skill: str, confirmation: str, args_hash: str, *, stamps=None) -> dict:
        """The one go-ahead: ``{"ask": the door's ask id to report against, "seq": the receipt}``, given once."""
        if not isinstance(args_hash, str) or not _HASH.match(args_hash):
            raise ValueError("malformed run")
        with self.spine._lock:
            row = self._row(skill, confirmation)
            if row["state"] != CONFIRMED:
                self._refuse(skill, row, {ASKED: NOT_CONFIRMED, DECLINED: DECLINED, EXPIRED: EXPIRED, WITHDRAWN: self._ended(row)}.get(
                    row["state"], ALREADY_RUN))      # a second use of an approval is ``already_run``, never "expired"
            if args_hash != row["args_hash"]:       # what they approved is not what would be sent: nothing runs, ask again
                self._move(row, CONFIRMED, DID_NOT_RUN)
                self._refuse(skill, row, CHANGED)
            try:
                return self._decide(row, stamps, more={"confirmation": row["id"]}, then=lambda intent, _seq: self.db.execute(
                    "UPDATE confirmations SET state = ?, intent = ? WHERE id = ?", (EXECUTING, intent, row["id"])))
            except Refused:
                self._move(row, CONFIRMED, DID_NOT_RUN)
                raise

    # ---- stop, look, read ------------------------------------------------------------------------------------------
    def withdraw(self, skill: str, turn: str) -> dict:
        """A stop / never-mind for ``turn``: every row it opened that has not started ends ``withdrawn``."""
        with self.spine._lock:
            return {"withdrawn": self.db.execute(
                "UPDATE confirmations SET state = ? WHERE skill = ? AND turn = ? AND state IN (?, ?)",
                (WITHDRAWN, skill, _door._id(turn, optional=False), ASKED, CONFIRMED)).rowcount}

    def withdraw_pending(self, person: str, area: str | None = None, *, skill: str | None = None) -> dict:
        """``person``'s access was NARROWED (in ``area``, or everywhere): every question of theirs still open, and every yes
        not yet run, ends now, whichever skill asked; widening has no such op. A caller on the wire (``skill``) reaches only the
        areas its manifest holds a verb of (``not_in_manifest`` when ``area`` is not one, before anything changes). ``skill``
        None: the kernel's own trusted caller (the daemon's roster re-read), every area."""
        if area is not None and area not in self.door.areas:
            raise ValueError("unknown area")
        person = _door._id(person, optional=False)
        with self.spine._lock:
            areas = list(self.door.areas) if area is None else [area]
            if skill is not None:
                manifest = self.door.enforcer.store.manifests.get(skill)
                held = set(manifest.acts) if manifest is not None else set()
                areas = [a for a in areas if held & set(self.door.areas[a].verbs)]
                if not areas:
                    self._refuse(skill, None, NOT_IN_MANIFEST)
            marks = ",".join("?" * len(areas))
            return {"withdrawn": self.db.execute(
                f"UPDATE confirmations SET state = ?, ended = ? WHERE person = ? AND state IN (?, ?) AND area IN ({marks})",
                (WITHDRAWN, ACCESS_CHANGED, person, ASKED, CONFIRMED, *areas)).rowcount}

    def state(self, skill: str, confirmation: str) -> dict:
        with self.spine._lock:
            row = self._row(skill, confirmation)
            return {"confirmation": row["id"], "state": row["state"], "expires": row["expires"]}

    def read(self, skill: str, area: str, target: str) -> dict:
        """Production READ ``target``'s state (told, like a report): the fence an uncertain write left on it is lifted."""
        spec = self.door.areas.get(area) if isinstance(area, str) else None
        if spec is None or not spec.fenced:
            raise ValueError("no such fenced area")
        target = _door._id(target, optional=False)
        with self.spine._lock:
            manifest = self.door.enforcer.store.manifests.get(skill)
            if manifest is None or not set(spec.verbs) & set(manifest.acts):
                self._refuse(skill, None, NOT_IN_MANIFEST)
            return {"cleared": self.db.execute("DELETE FROM uncertain_targets WHERE target = ?", (target,)).rowcount}

    # ---- the row ---------------------------------------------------------------------------------------------------
    def _row(self, skill: str, confirmation: str) -> dict:
        """This skill's row, with a question nobody answered in time (or a yes nobody ran in time) ended ``expired``."""
        found = self.db.execute(_SELECT + "WHERE id = ? AND skill = ?", (confirmation, skill)).fetchone() \
            if isinstance(confirmation, str) and _ROW.match(confirmation) else None
        if found is None:
            self._refuse(skill, None, NO_SUCH)
        row = dict(zip(_COLS, found))
        if row["state"] in (ASKED, CONFIRMED) and row["expires"] <= self.spine._clock():
            self._move(row, row["state"], EXPIRED)
        return row

    def _move(self, row: dict, left: str, state: str, answer: str | None = None, answer_id: str | None = None) -> None:
        self.db.execute("UPDATE confirmations SET state = ?, answer = COALESCE(?, answer), answer_id = COALESCE(?, answer_id)"
                        " WHERE id = ? AND state = ?", (state, answer, answer_id, row["id"], left))
        row["state"] = state

    def _refuse(self, skill: str, row: dict | None, reason: str) -> None:
        """A recorded refusal with a fixed code, naming nobody: the skill, the verb (when there is a row) and the reason."""
        self.door._refuse(skill, row["verb"] if row else "confirm", reason, None, "", None)
