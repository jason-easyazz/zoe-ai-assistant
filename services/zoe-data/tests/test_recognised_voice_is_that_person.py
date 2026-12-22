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

import pytest

import routers.voice_tts as voice_tts
from test_voice_identity_freshness import (
    ALICE, BOB, PANEL, _PanelStore, _consent_all, _last, _ts, _turn, _voice_session_on, _wire,
)

pytestmark = pytest.mark.ci_safe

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
