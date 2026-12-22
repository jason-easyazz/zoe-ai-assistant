"""A voice Zoe positively recognises as household member X is X for the whole turn, even at a panel someone else signed in to.

Owner decision 2026-12-22: "Zoe should be smart enough to pick the voice and log that person in". ``routers/voice_tts.VoicePrincipal``
decides the turn's speaker once: an accepted voice claim (the server's threshold + live consent), the PIN replay, or a member's own
session. With one, every voice gate acts as that person; a fresh PIN sign-in of SOMEONE ELSE neither overrides it nor is read. A
voice Zoe cannot place (no verdict, or rejected with nobody identified) still follows the fresh PIN sign-in, strict setting as before.

Driven through the REAL ``voice_command`` identity block with the identity rig of ``test_voice_identity_freshness`` (only the
database rows and the downstream lanes are faked), with ``ZOE_VOICE_SESSION`` off AND on. What each gate acted as is read where it
lands: the Skybridge read/write user (lists, calendar, reminders, notes, people), the transcript save, the memory passes, the
"that was wrong" feedback, the kernel door's actor (home-control level), the conversation the turn carries, and the panel's PIN row.
Invented ids only.

Negative control (run by hand when written): with the speaker chosen as before (``identified_user_id or <the PIN chain>`` for
attribution, and the voice session refusing a voice other than the PIN holder's), cases (a) and (b) failed with the voice session
on (the turn's scope fell to nobody); every other case passed either way.
"""
from __future__ import annotations

import asyncio
import types

import pytest

import routers.voice_tts as voice_tts
from test_voice_identity_freshness import (
    ALICE, BOB, PANEL, _PanelStore, _consent_all, _last, _ts, _turn, _voice_session_on, _wire,
)

pytestmark = pytest.mark.ci_safe

# the REAL panel deliveries, captured before any rig replaces them
_REAL_DELIVERY = {name: getattr(voice_tts, name) for name in (
    "_broadcast_skybridge_ui", "_broadcast_calendar_ui", "_broadcast_weather_ui", "_broadcast_reminder_ui",
    "_broadcast_action_form_panel", "_open_contacts_screen", "_request_auth_ui", "_queue_scoped_write_ui")}

CHILD = "kid-cy"


def _rig(monkeypatch, *, vs_on: bool, pin: str | None):
    import conversation_feedback
    import kernel_door

    store = _PanelStore()
    seen = _wire(monkeypatch, store)
    if pin:
        store.session = {"user_id": pin, "last_seen_at": _ts(30)}            # a fresh PIN sign-in at this panel
    if vs_on:
        _voice_session_on(monkeypatch)
    else:
        monkeypatch.delenv("ZOE_VOICE_SESSION", raising=False)
    seen["memory_users"], seen["feedback_users"], seen["actors"], seen["conversations"] = [], [], [], []

    async def memory(_text, _reply, user_id, *_a, **_k):
        seen["memory_users"].append(user_id)

    async def feedback(_text, user_id, *_a, **_k):
        seen["feedback_users"].append(user_id)
        return None

    real_conv = voice_tts._voice_turn_conversation

    async def conv(session_id, explicit, principal, panel_id):
        # the member whose OWN conversation the turn may open: one its voice / replay / session proves (never a PIN-path member)
        seen["conversations"].append(principal.member if getattr(principal, "proven", bool(principal.member)) else None)
        return await real_conv(session_id, explicit, principal, panel_id)

    monkeypatch.setattr(voice_tts, "_run_voice_memory_passes", memory)
    monkeypatch.setattr(conversation_feedback, "handle", feedback)
    monkeypatch.setattr(kernel_door, "rebind_actor", lambda who: seen["actors"].append(who))
    monkeypatch.setattr(voice_tts, "_voice_turn_conversation", conv)
    return store, seen


async def _say(monkeypatch, seen, **claim):
    await _consent_all(monkeypatch)
    await _turn(seen, "what's on my calendar", **claim)
    await asyncio.sleep(0)


def _acted_as(seen):
    return {"skybridge": _last(seen, "skybridge_user"), "saved": set(seen["saved_users"]), "memory": set(seen["memory_users"]),
            "feedback": set(seen["feedback_users"]), "actor": _last(seen, "actors"), "conversation": _last(seen, "conversations"),
            "counts": {k: len(seen[k]) for k in ("skybridge_user", "saved_users", "memory_users", "feedback_users", "actors",
                                                   "conversations")}}


def _all_as(got, who):
    """Every gate RAN (each collection non-empty, exact counts for this one turn) and ran as ``who`` - never only "the holder
    is absent", which a removed call would also satisfy."""
    assert got["counts"] == {"skybridge_user": 1, "saved_users": 2, "memory_users": 1, "feedback_users": 1, "actors": 1,
                             "conversations": 1}, got
    assert got["skybridge"] == who and got["actor"] == who and got["conversation"] == who, got
    assert got["saved"] == {who} and got["memory"] == {who} and got["feedback"] == {who}, got


@pytest.mark.asyncio
@pytest.mark.parametrize("vs_on", [False, True])
@pytest.mark.parametrize("who", [CHILD, BOB])
async def test_a_recognised_member_at_someone_elses_signed_in_panel_is_that_member(monkeypatch, vs_on, who):
    """(a) a child, (b) another adult: recognised at the panel ALICE signed in to - every gate acts as them, nothing as ALICE."""
    store, seen = _rig(monkeypatch, vs_on=vs_on, pin=ALICE)
    await _say(monkeypatch, seen, voice_user_id=who, voice_score=0.99)
    got = _acted_as(seen)
    _all_as(got, who)
    assert ALICE not in got["saved"] | got["memory"] | got["feedback"] and got["actor"] != ALICE, got
    assert store.session["user_id"] == ALICE and store.heartbeats == []          # ALICE's sign-in: not read, extended or replaced


@pytest.mark.asyncio
@pytest.mark.parametrize("vs_on", [False, True])
async def test_c_the_signed_in_members_own_voice_is_them(monkeypatch, vs_on):
    _store, seen = _rig(monkeypatch, vs_on=vs_on, pin=ALICE)
    await _say(monkeypatch, seen, voice_user_id=ALICE, voice_score=0.99)
    _all_as(_acted_as(seen), ALICE)


@pytest.mark.asyncio
@pytest.mark.parametrize("vs_on", [False, True])
async def test_d_a_voice_zoe_cannot_place_follows_the_pin_sign_in_as_before(monkeypatch, vs_on):
    _store, seen = _rig(monkeypatch, vs_on=vs_on, pin=ALICE)
    await _say(monkeypatch, seen)                                              # no claim at all
    got = _acted_as(seen)
    assert got["counts"]["conversations"] == 1 and got["conversation"] is None                 # decided: nobody the voice proves
    assert got["skybridge"] == ALICE and got["actor"] == ALICE and got["saved"] == {ALICE}, got
    assert got["memory"] == {ALICE} and got["feedback"] == {ALICE}, got                         # each gate ran, as the PIN holder


@pytest.mark.asyncio
@pytest.mark.parametrize("strict", [False, True])
@pytest.mark.parametrize("vs_on", [False, True])
async def test_e_a_rejected_voice_with_nobody_identified_is_as_before(monkeypatch, vs_on, strict):
    if strict:
        monkeypatch.setenv("ZOE_PIN_WINDOW_STRICT", "1")
    else:
        monkeypatch.delenv("ZOE_PIN_WINDOW_STRICT", raising=False)
    _store, seen = _rig(monkeypatch, vs_on=vs_on, pin=ALICE)
    await _say(monkeypatch, seen, voice_user_id=BOB, voice_score=0.10)        # below the threshold: refused, nobody identified
    got = _acted_as(seen)
    assert got["counts"]["conversations"] == 1 and got["conversation"] is None                 # the turn ran and was decided
    assert BOB not in got["saved"] | got["memory"] | got["feedback"] and got["actor"] != BOB
    if strict:
        assert got["skybridge"] in (None, "guest") and ALICE not in got["saved"]   # strict: the PIN does not vouch (guest / PIN asked)
    else:
        assert got["skybridge"] == ALICE and got["actor"] == ALICE                 # as before: the fresh PIN sign-in ...
        assert got["saved"] == {ALICE} and got["memory"] == {ALICE} and got["feedback"] == {ALICE}, got   # ... in every gate


@pytest.mark.asyncio
@pytest.mark.parametrize("vs_on", [False, True])
async def test_f_no_pin_session_and_a_recognised_child_is_the_child(monkeypatch, vs_on):
    _store, seen = _rig(monkeypatch, vs_on=vs_on, pin=None)
    await _say(monkeypatch, seen, voice_user_id=CHILD, voice_score=0.99)
    _all_as(_acted_as(seen), CHILD)


# --------------------------------------------------------------------------- #
# The read ORDER: the speaker is decided before the panel's sign-in is consulted
# --------------------------------------------------------------------------- #
# Spies on the PIN-session read (``_resolve_recent_panel_session_user``, which every fresh-panel lookup goes through) and on
# what ``voice_session.observe_turn`` is handed. A recognised voice asks only whether the panel's sign-in is the SPEAKER'S
# OWN (a read keyed by them, so another member's row cannot be returned); only a voice Zoe cannot place reads the panel's
# sign-in as such. The holder's own voice keeps today's rule - it extends their own PIN window - which needs that keyed read.
#
# Negative control (run by hand when written): with the read restored to before the speaker is decided (every panel turn
# reads the panel's sign-in unkeyed), the recognised-other-voice cases fail on the unkeyed-read count (1, not 0) and, with the
# voice session on, on ``pin_user`` (the PIN holder, not None); the holder's-own-voice cases fail on the read being unkeyed;
# the unplaced and rejected cases pass either way (6 failed, 20 passed).

def _spy_reads(monkeypatch):
    calls: list = []
    real = voice_tts._resolve_recent_panel_session_user

    async def spy(panel_id, db, *, only_user=None):
        got = await (real(panel_id, db, only_user=only_user) if only_user is not None else real(panel_id, db))
        calls.append((only_user, got))
        return got

    monkeypatch.setattr(voice_tts, "_resolve_recent_panel_session_user", spy)
    return calls


def _spy_observe(monkeypatch):
    import voice_session

    calls: list = []
    real = voice_session.observe_turn

    def spy(**kw):
        calls.append({"claimed": kw.get("claimed"), "pin_user": kw.get("pin_user"), "verdict": kw.get("verdict")})
        return real(**kw)

    monkeypatch.setattr(voice_session, "observe_turn", spy)
    return calls


def _unkeyed(reads):
    return [r for r in reads if r[0] is None]


def _keyed(reads):
    return [r for r in reads if r[0] is not None]


@pytest.mark.asyncio
@pytest.mark.parametrize("vs_on", [False, True])
@pytest.mark.parametrize("who", [CHILD, BOB])
async def test_a_recognised_other_voice_never_reads_the_holders_sign_in(monkeypatch, vs_on, who):
    import copy

    store, seen = _rig(monkeypatch, vs_on=vs_on, pin=ALICE)
    reads, observed = _spy_reads(monkeypatch), _spy_observe(monkeypatch)
    before = copy.deepcopy(store.session)
    await _say(monkeypatch, seen, voice_user_id=who, voice_score=0.99)
    _all_as(_acted_as(seen), who)                                              # the turn ran, as the speaker
    assert _unkeyed(reads) == [], reads                                        # the panel's sign-in: never read as such
    assert _keyed(reads) == [(who, None)], reads                               # only "is it the speaker's own?" - it is not
    assert all(p[-1] == who for p in store.session_reads if len(p) == 2) and len(store.session_reads) == 1, store.session_reads
    assert store.session == before and store.heartbeats == []                  # the row: byte-identical, last-seen included
    if vs_on:
        assert observed == [{"claimed": who, "pin_user": None, "verdict": True}], observed   # the speaker, never the holder
    else:
        assert observed == [], observed                                        # flag off: the voice session is not consulted


@pytest.mark.asyncio
@pytest.mark.parametrize("vs_on", [False, True])
async def test_an_unplaced_voice_reads_the_sign_in_exactly_once_as_before(monkeypatch, vs_on):
    store, seen = _rig(monkeypatch, vs_on=vs_on, pin=ALICE)
    reads, observed = _spy_reads(monkeypatch), _spy_observe(monkeypatch)
    await _say(monkeypatch, seen)
    assert reads == [(None, ALICE)], reads                                     # exactly one read, unkeyed, the fresh PIN
    assert store.heartbeats == []                                              # an unidentified voice never extends it
    if vs_on:
        assert observed == [{"claimed": None, "pin_user": ALICE, "verdict": None}], observed
    else:
        assert observed == [], observed


@pytest.mark.asyncio
@pytest.mark.parametrize("vs_on", [False, True])
async def test_the_holders_own_voice_reads_only_their_own_row_and_extends_it_as_today(monkeypatch, vs_on):
    """The voice already names ALICE, so nothing about the panel's sign-in is NEEDED to decide the turn. Today's rule (#1349,
    2026-10-14) is that a member's own identified turn keeps their own fresh PIN window alive - that needs to know their own row
    is fresh, so: one read keyed by ALICE, and one heartbeat, as before."""
    store, seen = _rig(monkeypatch, vs_on=vs_on, pin=ALICE)
    reads, observed = _spy_reads(monkeypatch), _spy_observe(monkeypatch)
    await _say(monkeypatch, seen, voice_user_id=ALICE, voice_score=0.99)
    _all_as(_acted_as(seen), ALICE)
    assert reads == [(ALICE, ALICE)], reads
    assert len(store.heartbeats) == 1 and store.heartbeats[0][1] == ALICE, store.heartbeats
    if vs_on:
        assert observed == [{"claimed": ALICE, "pin_user": ALICE, "verdict": True}], observed
    else:
        assert observed == [], observed


@pytest.mark.asyncio
@pytest.mark.parametrize("strict", [False, True])
@pytest.mark.parametrize("vs_on", [False, True])
async def test_a_rejected_voice_reads_the_sign_in_exactly_once_as_before(monkeypatch, vs_on, strict):
    if strict:
        monkeypatch.setenv("ZOE_PIN_WINDOW_STRICT", "1")
    else:
        monkeypatch.delenv("ZOE_PIN_WINDOW_STRICT", raising=False)
    store, seen = _rig(monkeypatch, vs_on=vs_on, pin=ALICE)
    reads, observed = _spy_reads(monkeypatch), _spy_observe(monkeypatch)
    await _say(monkeypatch, seen, voice_user_id=BOB, voice_score=0.10)
    assert reads == [(None, ALICE)], reads
    assert store.heartbeats == []
    if vs_on:
        assert len(observed) == 1 and observed[0]["pin_user"] == ALICE and observed[0]["verdict"] is False, observed
    else:
        assert observed == [], observed


# --------------------------------------------------------------------------- #
# The voice session's model gate: a voice it refuses is not recognised this turn
# --------------------------------------------------------------------------- #
# The model gate is what makes a voice count as a password. Today the server's claim acceptance applies the same acting-model
# check first, so an accepted claim the model gate refuses cannot arrive from a real panel - these tests force the gate's
# answer (``voice_session.model_gate``) to pin what the turn does if the two ever diverge: scope and attribution stay ONE
# identity (`routers/voice_tts._settle_voice_principal`) - the speaker's own fresh PIN sign-in, else a guest; never the holder.
#
# Negative control (run by hand when written): with the voice session's scope assigned over the recognised principal again
# (``_scope_identity_user = _vs_decision.scope_user`` and no settle), the refused cases fail the scope == attribution helper
# (scope nobody, attribution the speaker) and the holder's case fails on its proven conversation / window extension
# (4 failed, 32 passed); the accepting controls pass either way.

def _scope_is_attribution(got, who):
    """ONE identity for the whole turn: what the scope gates ran as (Skybridge, the kernel door's actor) is what the turn's
    writes are attributed to (the transcript, memory, feedback) - ``who`` (``guest``: no member at all)."""
    scope = {got["skybridge"] or "guest"} | ({got["actor"]} if got["counts"]["actors"] else set())
    attribution = got["saved"] | got["memory"] | got["feedback"]
    assert scope == attribution == {who}, (scope, attribution, got)


def _gate(monkeypatch, ok: bool):
    import voice_session

    monkeypatch.setattr(voice_session, "model_gate", lambda _p: (True, "resnet34") if ok else (False, "forced_for_test"))


@pytest.mark.asyncio
@pytest.mark.parametrize("who", [CHILD, BOB])
async def test_a_refused_voice_of_someone_else_at_a_signed_in_panel_is_a_guest(monkeypatch, who):
    import copy

    store, seen = _rig(monkeypatch, vs_on=True, pin=ALICE)
    reads = _spy_reads(monkeypatch)
    _gate(monkeypatch, False)
    before = copy.deepcopy(store.session)
    await _say(monkeypatch, seen, voice_user_id=who, voice_score=0.99)
    got = _acted_as(seen)
    _scope_is_attribution(got, "guest")
    assert got["counts"]["skybridge_user"] == 1 and got["counts"]["conversations"] == 1, got     # the turn ran, decided
    assert got["conversation"] is None and got["counts"]["actors"] == 0, got                      # nobody's conversation / level
    assert not ({ALICE, who} & (got["saved"] | got["memory"] | got["feedback"])), got             # never the holder, never them
    assert reads == [(who, None)] and store.session == before and store.heartbeats == [], (reads, store.heartbeats)


@pytest.mark.asyncio
async def test_a_refused_voice_of_the_holder_follows_their_own_sign_in_like_an_unplaced_voice(monkeypatch):
    store, seen = _rig(monkeypatch, vs_on=True, pin=ALICE)
    reads = _spy_reads(monkeypatch)
    _gate(monkeypatch, False)
    await _say(monkeypatch, seen, voice_user_id=ALICE, voice_score=0.99)
    got = _acted_as(seen)
    _scope_is_attribution(got, ALICE)
    assert got["counts"] == {"skybridge_user": 1, "saved_users": 2, "memory_users": 1, "feedback_users": 1, "actors": 1,
                             "conversations": 1}, got
    assert got["conversation"] is None, got                     # as an unplaced voice: the room's conversation, not a proven one
    assert reads == [(ALICE, ALICE)] and store.heartbeats == [], (reads, store.heartbeats)   # and, like it, no extension


@pytest.mark.asyncio
async def test_a_refused_voice_with_no_sign_in_at_the_panel_is_a_guest(monkeypatch):
    store, seen = _rig(monkeypatch, vs_on=True, pin=None)
    reads = _spy_reads(monkeypatch)
    _gate(monkeypatch, False)
    await _say(monkeypatch, seen, voice_user_id=BOB, voice_score=0.99)
    got = _acted_as(seen)
    _scope_is_attribution(got, "guest")
    assert got["counts"]["skybridge_user"] == 1 and got["counts"]["actors"] == 0 and got["conversation"] is None, got
    assert BOB not in got["saved"] | got["memory"] | got["feedback"], got
    assert reads == [(BOB, None)] and store.heartbeats == [], reads


@pytest.mark.asyncio
@pytest.mark.parametrize("pin,who", [(ALICE, BOB), (ALICE, CHILD), (ALICE, ALICE), (None, BOB)])
async def test_control_the_model_gate_accepting_keeps_the_speaker(monkeypatch, pin, who):
    _store, seen = _rig(monkeypatch, vs_on=True, pin=pin)
    _gate(monkeypatch, True)
    await _say(monkeypatch, seen, voice_user_id=who, voice_score=0.99)
    got = _acted_as(seen)
    _all_as(got, who)
    _scope_is_attribution(got, who)


@pytest.mark.asyncio
@pytest.mark.parametrize("vs_on", [False, True])
async def test_every_earlier_case_has_one_identity(monkeypatch, vs_on):
    """The scope == attribution helper over the rest of the matrix (recognised other / own / unplaced / rejected / no PIN)."""
    cases = [(ALICE, dict(voice_user_id=BOB, voice_score=0.99), BOB), (ALICE, dict(voice_user_id=CHILD, voice_score=0.99), CHILD),
             (ALICE, dict(voice_user_id=ALICE, voice_score=0.99), ALICE), (ALICE, {}, ALICE),
             (ALICE, dict(voice_user_id=BOB, voice_score=0.10), ALICE), (None, dict(voice_user_id=CHILD, voice_score=0.99), CHILD)]
    for pin, claim, who in cases:
        monkeypatch.undo()
        _store, seen = _rig(monkeypatch, vs_on=vs_on, pin=pin)
        await _say(monkeypatch, seen, **claim)
        _scope_is_attribution(_acted_as(seen), who)


# --------------------------------------------------------------------------- #
# Panel DELIVERIES go to the turn's own identity, through the real delivery path
# --------------------------------------------------------------------------- #
# Only the outermost transport is faked: the push socket (records frames) and the database the queue writes to (records rows;
# its ui_panel_sessions reads go to the rig's panel store, so EVERY read of the sign-in in the turn - before, during and after
# the reply, the turn's spawned tasks drained - is counted there). The real `_broadcast_skybridge_ui`, the real
# `ui_orchestrator.enqueue_ui_action`. A handled Skybridge result that is NOT a scoped read (a list add) is what reaches the queue.
#
# Negative control (run by hand when written): with the panel lookup restored in `_broadcast_skybridge_ui` (an unkeyed
# ui_panel_sessions read, its rows filed under the result), all 9 turn-delivery cases fail (the recognised other voices on the
# read and on the holder's mailbox; the controls on the delivery's own read, which they pin at 0), and the scan in
# test_panel_session_reads_scan.py flags the site (2 of its 4 fail).

class _DeliveryDb:
    def __init__(self, store):
        self.store, self.rows, self.ledger, self.panel_reads = store, [], [], 0

    async def execute(self, sql, params=()):
        u = " ".join(sql.split()).upper()
        if "UI_PANEL_SESSIONS" in u:
            self.panel_reads += 1
            return await self.store.execute(sql, params)
        if u.startswith("INSERT INTO UI_ACTIONS"):
            import json

            self.rows.append({"user_id": params[1], "panel_id": params[2], "action_type": params[5],
                              "payload": json.loads(params[6])})
        elif u.startswith("INSERT INTO UI_ACTION_LEDGER"):
            self.ledger.append(params[2])
        return _Rows()

    async def commit(self):
        return None

    def transaction(self):
        db = self

        class _Tx:
            async def __aenter__(self):
                return db

            async def __aexit__(self, *_a):
                return False

        return _Tx()


class _Rows:
    rowcount = 0

    async def fetchone(self):
        return None

    async def fetchall(self):
        return []


def _real_deliveries(monkeypatch, store, *, domain="lists", action="add"):
    import sys
    import types

    for name, fn in _REAL_DELIVERY.items():
        monkeypatch.setattr(voice_tts, name, fn)
    ddb = _DeliveryDb(store)

    async def get_db():
        yield ddb

    monkeypatch.setitem(sys.modules, "database", types.SimpleNamespace(get_db=get_db))
    frames: list = []

    class _Bc:
        async def broadcast(self, channel, event, data):
            frames.append((channel, event, data))
            return True

        async def broadcast_to_panel(self, panel, event, data):
            frames.append((panel, event, data))
            return True

        def note_panel_ack(self, *_a):
            return None

    bc = _Bc()
    monkeypatch.setitem(sys.modules, "push", types.SimpleNamespace(broadcaster=bc))
    import ui_orchestrator

    monkeypatch.setattr(ui_orchestrator, "broadcaster", bc)
    sky = sys.modules["skybridge_service"]
    recorder = sky.resolve_skybridge_request

    async def resolve(text, user_id, *, context=None, db=None, **_kw):
        await recorder(text, user_id, context=context, db=db)                          # the rig's recorder
        return {"handled": True, "spoken_summary": "Added.", "intent": {"domain": domain, "action": action},
                "skybridge_context": {"domain": domain}, "cards": [{"type": "list", "title": "Shopping"}]}

    monkeypatch.setattr(sky, "resolve_skybridge_request", resolve)
    return ddb, frames


def _unkeyed_reads(store):
    return [p for p in store.session_reads if len(p) == 1]


def _mailboxes(ddb):
    """Whose mailbox each queued delivery row is filed under, and that every one is marked for THIS panel's screen."""
    import ui_orchestrator

    assert ddb.rows and all(r["panel_id"] == PANEL and r["payload"].get(ui_orchestrator.VOICE_PANEL_KEY) == PANEL
                            for r in ddb.rows), ddb.rows
    return {r["user_id"] for r in ddb.rows}


@pytest.mark.asyncio
@pytest.mark.parametrize("vs_on", [False, True])
@pytest.mark.parametrize("who", [CHILD, BOB])
async def test_a_recognised_other_voices_panel_delivery_is_theirs_and_reads_no_sign_in(monkeypatch, vs_on, who):
    import copy

    store, seen = _rig(monkeypatch, vs_on=vs_on, pin=ALICE)
    ddb, frames = _real_deliveries(monkeypatch, store)
    before = copy.deepcopy(store.session)
    await _say(monkeypatch, seen, voice_user_id=who, voice_score=0.99)
    for _ in range(3):                                   # the turn's post-turn tasks too
        await asyncio.sleep(0)
    _all_as(_acted_as(seen), who)
    assert _unkeyed_reads(store) == [] and ddb.panel_reads == 0, (store.session_reads, ddb.panel_reads)
    assert len(ddb.rows) == 2 and _mailboxes(ddb) == {who}, ddb.rows           # the screen's nav + card: filed under them
    assert ALICE not in set(ddb.ledger), ddb.ledger
    assert frames and all(PANEL in str(ch) for ch, _e, _d in frames), frames  # the frames go to THIS panel's screen
    assert store.session == before and store.heartbeats == []


@pytest.mark.asyncio
@pytest.mark.parametrize("vs_on", [False, True])
async def test_control_the_holders_own_voice_delivers_to_the_holder(monkeypatch, vs_on):
    store, seen = _rig(monkeypatch, vs_on=vs_on, pin=ALICE)
    ddb, _frames = _real_deliveries(monkeypatch, store)
    await _say(monkeypatch, seen, voice_user_id=ALICE, voice_score=0.99)
    assert _unkeyed_reads(store) == [] and ddb.panel_reads == 0, store.session_reads
    assert len(ddb.rows) == 2 and _mailboxes(ddb) == {ALICE}


@pytest.mark.asyncio
@pytest.mark.parametrize("vs_on", [False, True])
async def test_control_an_unplaced_voice_delivers_as_today(monkeypatch, vs_on):
    store, seen = _rig(monkeypatch, vs_on=vs_on, pin=ALICE)
    ddb, _frames = _real_deliveries(monkeypatch, store)
    await _say(monkeypatch, seen)
    assert _unkeyed_reads(store) == [(PANEL,)] and ddb.panel_reads == 0, store.session_reads   # the ONE unplaced read
    assert len(ddb.rows) == 2 and _mailboxes(ddb) == {ALICE}                  # the fresh PIN sign-in's, decided by the turn


@pytest.mark.asyncio
async def test_control_an_unplaced_voice_with_no_sign_in_delivers_to_the_panel_as_a_device(monkeypatch):
    store, seen = _rig(monkeypatch, vs_on=False, pin=None)
    ddb, _frames = _real_deliveries(monkeypatch, store)
    await _say(monkeypatch, seen)
    assert _unkeyed_reads(store) == [(PANEL,)] and ddb.panel_reads == 0
    assert len(ddb.rows) == 2 and _mailboxes(ddb) == {"guest"}, ddb.rows      # nav + card, the panel as a device


# Every OTHER panel delivery a voice turn can make, called exactly as voice_command calls it (deliver_to = the turn's identity),
# through the real helper and the real queue: none reads the sign-in, every row is filed under the turn's identity.
_OTHER_DELIVERIES = {
    "weather": lambda: voice_tts._broadcast_weather_ui(PANEL, "Sunny.", turn_key="t1", deliver_to=_WHO[0]),
    "calendar_write": lambda: voice_tts._broadcast_calendar_ui(PANEL, "Added.", turn_key="t1", durable=True, deliver_to=_WHO[0]),
    "reminder_write": lambda: voice_tts._broadcast_reminder_ui(panel_id=PANEL, summary="Set.", turn_key="t1", durable=True,
                                                               deliver_to=_WHO[0]),
    "action_form": lambda: voice_tts._broadcast_action_form_panel(panel_id=PANEL, panel_type="shopping_list", data={},
                                                                 title="List", turn_key="t1", owner_user_id=_WHO[0],
                                                                 deliver_to=_WHO[0]),
    "auth_request": lambda: voice_tts._request_auth_ui(PANEL, "chal1", "step up", deliver_to=_WHO[0]),
}
_WHO: list = [None]


@pytest.mark.asyncio
@pytest.mark.parametrize("kind", sorted(_OTHER_DELIVERIES))
@pytest.mark.parametrize("who,expect", [(CHILD, CHILD), (BOB, BOB), (ALICE, ALICE), (None, "guest")])
async def test_every_other_panel_delivery_is_filed_under_the_turns_identity(monkeypatch, kind, who, expect):
    store, _seen = _rig(monkeypatch, vs_on=True, pin=ALICE)
    ddb, frames = _real_deliveries(monkeypatch, store)
    monkeypatch.setattr(voice_tts, "_skybridge_only", lambda: False)
    _WHO[0] = who
    await _OTHER_DELIVERIES[kind]()
    assert store.session_reads == [] and ddb.panel_reads == 0, (kind, store.session_reads)
    assert _mailboxes(ddb) == {expect}, (kind, ddb.rows)
    assert frames, kind


def test_voice_command_passes_the_turns_identity_to_every_delivery():
    """Structural: inside voice_command every delivery call passes deliver_to=_deliver_to (the one settled identity)."""
    import ast
    import inspect

    tree = ast.parse(inspect.getsource(voice_tts))
    helpers = set(_REAL_DELIVERY) | {"_request_voice_identity_challenge"}
    vc = next(n for n in ast.walk(tree) if isinstance(n, ast.AsyncFunctionDef) and n.name == "voice_command")
    calls = [n for n in ast.walk(vc) if isinstance(n, ast.Call) and isinstance(n.func, ast.Name) and n.func.id in helpers]
    assert len(calls) >= 15, len(calls)
    for c in calls:
        kw = {k.arg: k.value for k in c.keywords}
        assert isinstance(kw.get("deliver_to"), ast.Name) and kw["deliver_to"].id == "_deliver_to", (c.func.id, c.lineno)


# --------------------------------------------------------------------------- #
# A claim the model gate refuses is settled AT THE CLAIM: no sink records the claimed member
# --------------------------------------------------------------------------- #
# Every identity-dependent writer and in-memory ledger a voice turn reaches is spied (only the outermost sink): the clip label
# (voice_clips.record), the home door's note, the day review / transcript check / notification tail notes, the likely-speaker
# memo (warm_speaker.note), the named-guest match input, the panel's binding mirror, the voice session, the confirmation
# window, the heartbeat, the queued deliveries, the transcript / memory / feedback / actor / Skybridge / conversation gates,
# and every log line. With the gate forced to refuse, the claimed member's id is in NONE of them; with it accepting, it is in
# each one the turn reaches (the control proves the spies see it).
#
# Negative control (run by hand when written): with the claim settled only at the voice session (the order before this
# change), the refused case fails: the clip is labelled ("member", <claimed>) and the day review / home door notes carry it.

def _sinks(monkeypatch):
    import day_review_raise
    import home_opening
    import named_guests
    import notification_tail
    import transcript_check
    import voice_clips
    import warm_speaker

    rec: dict = {k: [] for k in ("clip", "home", "day_review", "transcript", "tail", "warm", "guest_accept")}

    def spy(key, real=None, ret=None):
        def f(*a, **k):
            rec[key].append((a, k))
            return real(*a, **k) if real else ret
        return f

    monkeypatch.setattr(voice_clips, "record", spy("clip", ret=True))
    monkeypatch.setattr(home_opening, "note_voice_turn", spy("home", home_opening.note_voice_turn))
    monkeypatch.setattr(day_review_raise, "note_voice_turn", spy("day_review"))
    monkeypatch.setattr(transcript_check, "note_voice_turn", spy("transcript"))
    monkeypatch.setattr(notification_tail, "note_voice_turn", spy("tail"))
    monkeypatch.setattr(warm_speaker, "note", spy("warm"))
    real_accept = named_guests.accept

    async def accept(payload, caller, *, member_identified):
        rec["guest_accept"].append(((), {"member_identified": member_identified}))
        return await real_accept(payload, caller, member_identified=member_identified)

    monkeypatch.setattr(named_guests, "accept", accept)
    return rec


def _everything(rec, store, seen, ddb, caplog):
    import voice_session

    # (store.session_reads is left out on purpose: the one keyed read asks whether the CLAIMED member's own sign-in is here - a
    # query parameter, not a record; test_a_refused_claim_reads_only_the_claimed_members_own_row pins it)
    return repr((rec, store.heartbeats, store.session, {k: v for k, v in seen.items() if k != "spawned"},
                 [(r["user_id"], r["payload"]) for r in ddb.rows], voice_tts._VOICE_SESSIONS, voice_tts._PENDING_CONFIRMATIONS,
                 voice_session.active_member(PANEL), [r.getMessage() for r in caplog.records]))


@pytest.mark.asyncio
@pytest.mark.parametrize("guest_match", [False, True])
@pytest.mark.parametrize("pin", [ALICE, None])
async def test_a_refused_claim_leaves_the_claimed_member_in_no_sink(monkeypatch, caplog, pin, guest_match):
    import logging

    import named_guests

    store, seen = _rig(monkeypatch, vs_on=True, pin=pin)
    ddb, _frames = _real_deliveries(monkeypatch, store)
    rec = _sinks(monkeypatch)
    if guest_match:                                                      # the voice would also match a named guest
        async def accept(payload, caller, *, member_identified):
            rec["guest_accept"].append(((), {"member_identified": member_identified}))
            return types.SimpleNamespace(person_id="guest-pat", owner_user_id=ALICE, child=False, name="Pat")

        monkeypatch.setattr(named_guests, "accept", accept)
    _gate(monkeypatch, False)
    with caplog.at_level(logging.DEBUG):
        await _say(monkeypatch, seen, voice_user_id=BOB, voice_score=0.99)
        for _ in range(3):
            await asyncio.sleep(0)
    assert rec["clip"] == [], rec["clip"]                                  # unlabelled: no verdict that places the voice
    assert len(rec["home"]) == 1 and rec["home"][0][0][1] is None          # the home door: no speaker
    assert rec["guest_accept"] == []                                       # no named guest may place a refused claim
    assert len(rec["day_review"]) == 1 and rec["day_review"][0][1]["claimed"] is None
    assert len(ddb.rows) == 2 and len(seen["skybridge_user"]) == 1         # the turn ran and delivered (presence) ...
    assert seen["saved_users"] == []                                       # (a guest turn's transcript is not kept)
    everything = _everything(rec, store, seen, ddb, caplog)
    assert BOB not in everything and "guest-pat" not in everything        # ... and nowhere is the claimed member (or a guest)
    assert store.session_reads == [(PANEL, BOB)]                           # the one read: keyed by the claimed member


@pytest.mark.asyncio
async def test_control_an_accepted_claim_is_in_every_sink_the_turn_reaches(monkeypatch, caplog):
    import logging

    store, seen = _rig(monkeypatch, vs_on=True, pin=ALICE)
    ddb, _frames = _real_deliveries(monkeypatch, store)
    rec = _sinks(monkeypatch)
    _gate(monkeypatch, True)
    with caplog.at_level(logging.DEBUG):
        await _say(monkeypatch, seen, voice_user_id=BOB, voice_score=0.99)
    assert rec["clip"] == [(("member", BOB), {})]                          # labelled as the speaker
    assert len(rec["home"]) == 1 and rec["home"][0][0][1] == BOB
    assert rec["guest_accept"] == [((), {"member_identified": True})]
    assert len(rec["day_review"]) == 1 and rec["day_review"][0][1]["claimed"] == BOB
    assert rec["warm"] and all(a[1] == BOB for a, _k in rec["warm"])
    assert _mailboxes(ddb) == {BOB} and set(seen["saved_users"]) == {BOB}



@pytest.mark.asyncio
async def test_a_refused_claim_reads_only_the_claimed_members_own_row(monkeypatch):
    store, seen = _rig(monkeypatch, vs_on=True, pin=ALICE)
    reads = _spy_reads(monkeypatch)
    _gate(monkeypatch, False)
    await _say(monkeypatch, seen, voice_user_id=BOB, voice_score=0.99)
    assert reads == [(BOB, None)] and store.session_reads == [(PANEL, BOB)]   # keyed by the claimed member; the holder's row unread



# -- a refused member claim is an unplaced voice: no named guest may place it --------------------------------------------------

def _guest_matches(monkeypatch):
    """A named guest the voice would match (named_guests.accept answers with one), recorded."""
    import named_guest_learning
    import named_guests

    guest = types.SimpleNamespace(person_id="guest-pat", owner_user_id=ALICE, child=False, name="Pat")
    calls = {"accept": 0, "observe": 0}

    async def accept(payload, caller, *, member_identified):
        calls["accept"] += 1
        return guest

    async def observe(*_a, **_k):
        calls["observe"] += 1
        return {}

    monkeypatch.setattr(named_guests, "accept", accept)
    monkeypatch.setattr(named_guest_learning, "observe", observe)
    return guest, calls


@pytest.mark.asyncio
@pytest.mark.parametrize("pin,expect", [(BOB, BOB), (None, "guest")])
async def test_a_refused_member_claim_is_not_placed_by_a_named_guest_match(monkeypatch, pin, expect):
    """The claimed member's OWN fresh sign-in governs (pin=BOB: the turn is BOB's via the PIN path); otherwise a plain guest -
    never the NAMED guest. The clip is unlabelled and nothing is learnt."""
    import named_guests
    import voice_clips

    store, seen = _rig(monkeypatch, vs_on=True, pin=pin)
    guest, calls = _guest_matches(monkeypatch)
    clips = []
    monkeypatch.setattr(voice_clips, "record", lambda *a, **k: clips.append(a) or True)
    _gate(monkeypatch, False)
    await _say(monkeypatch, seen, voice_user_id=BOB, voice_score=0.99)
    got = _acted_as(seen)
    assert clips == [] and calls == {"accept": 0, "observe": 0}, (clips, calls)   # unlabelled; no guest match, nothing learnt
    assert named_guests.current() is None
    _scope_is_attribution(got, expect)
    assert got["counts"]["skybridge_user"] == 1


@pytest.mark.asyncio
async def test_control_a_genuine_named_guest_turn_still_labels_and_overrides(monkeypatch):
    import voice_clips

    store, seen = _rig(monkeypatch, vs_on=True, pin=ALICE)
    guest, calls = _guest_matches(monkeypatch)
    clips = []
    monkeypatch.setattr(voice_clips, "record", lambda *a, **k: clips.append(a) or True)
    await _say(monkeypatch, seen)                                           # no member claim at all
    assert calls["accept"] == 1 and clips == [("guest", "guest-pat")], (calls, clips)
    _scope_is_attribution(_acted_as(seen), "guest")                         # the named guest is a guest, over ALICE's PIN
