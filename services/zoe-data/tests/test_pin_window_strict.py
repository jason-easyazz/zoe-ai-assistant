"""``ZOE_PIN_WINDOW_STRICT`` (default OFF): a PIN sign-in does not vouch for a voice the speaker gate did not verify.

Off = today's behaviour, pinned here and by ``test_voice_session.py::test_an_unverified_voice_keeps_only_a_fresh_pin_sign_in``.
On: a REFUSED voice inside a member's PIN window is an unidentified voice for that turn; a turn with no verdict keeps the
member; both meet the existing step-up check; a verified voice of the PIN member and the PIN replay are unchanged.
Uses the ``voice_command`` rig of ``test_voice_session`` (real identity block, faked lanes; invented ids).
"""
from __future__ import annotations

import asyncio
import sys
import types

import pytest

import fast_tiers
import routers.voice_tts as v
import voice_session as vs
from test_voice_session import PANEL_ID, _claim, _clean, _on, _private_cards, _wire  # noqa: F401 (_clean: autouse)

pytestmark = pytest.mark.ci_safe

REFUSED = {"speaker": {"verified": False, "member": None, "score": None}}
FORGET = "forget everything about Robin"


def _strict(monkeypatch, on=True):
    if on:
        monkeypatch.setenv("ZOE_PIN_WINDOW_STRICT", "1")
    else:
        monkeypatch.delenv("ZOE_PIN_WINDOW_STRICT", raising=False)


def _rig(monkeypatch, *, strict):
    _strict(monkeypatch, strict)
    run, rec = _wire(monkeypatch, panel_user="casey")
    rec["memory_users"] = []

    async def passes(_text, _reply, user_id, _sid, **_kw):
        rec["memory_users"].append(user_id)

    monkeypatch.setattr(v, "_run_voice_memory_passes", passes)
    return run, rec


def test_the_helper_is_false_whenever_the_flag_is_off(monkeypatch):
    """Control: the same arguments are True with the flag on (next assertion), so False here is the flag's doing."""
    kw = dict(caller_source="device", own_identity=None, pin_user="casey", verdict=False)
    _strict(monkeypatch, False)
    assert vs.pin_window_borrowed(**kw) is False and vs.pin_window_strict() is False
    _strict(monkeypatch)
    assert vs.pin_window_borrowed(**kw) is True
    assert vs.pin_window_borrowed(**{**kw, "verdict": None}) is True
    assert vs.pin_window_borrowed(**{**kw, "verdict": True}) is False              # a verified voice
    assert vs.pin_window_borrowed(**{**kw, "own_identity": "casey"}) is False      # the turn named its own member
    assert vs.pin_window_borrowed(**{**kw, "pin_user": None}) is False             # nobody signed in
    assert vs.pin_window_borrowed(**{**kw, "caller_source": "session"}) is False   # not a panel device


@pytest.mark.asyncio
async def test_flag_off_a_refused_voice_keeps_the_pin_members_scope(monkeypatch):
    """The flag-off pin (today's behaviour). Control: the flag-on test below, same rig and payload, gets the challenge."""
    run, rec = _rig(monkeypatch, strict=False)
    resp = await run(dict(REFUSED))
    assert rec["resolver_users"] == ["casey"] and not rec["challenges"]
    assert resp["reply"].startswith("You have 2 events today") and len(_private_cards(rec)) == 1
    resp = await run(dict(REFUSED), text=FORGET)                 # and no step-up is added
    assert not rec["challenges"]


@pytest.mark.asyncio
async def test_flag_on_a_refused_voice_gets_the_challenge_and_no_member_scope(monkeypatch):
    """Control run: with the ``_pin_borrowed and _speaker_verified is False`` demotion removed, the resolver ran as the member."""
    run, rec = _rig(monkeypatch, strict=True)
    resp = await run(dict(REFUSED))
    assert rec["resolver_users"] == ["guest"] and len(rec["challenges"]) == 1 and resp["status"] == "awaiting_pin"
    assert not _private_cards(rec)
    assert "casey" not in rec["memory_users"]


@pytest.mark.asyncio
async def test_flag_on_a_turn_with_no_verdict_is_unchanged(monkeypatch):
    """Control: the refused-voice test above (same rig, flag on) shows the flag does act when there IS a refusal."""
    run, rec = _rig(monkeypatch, strict=True)
    resp = await run({})
    assert rec["resolver_users"] == ["casey"] and not rec["challenges"]
    assert resp["reply"].startswith("You have 2 events today") and len(_private_cards(rec)) == 1
    assert rec["memory_users"] == ["casey"]


@pytest.mark.asyncio
async def test_flag_on_a_verified_voice_of_the_pin_member_is_unchanged(monkeypatch):
    """Control: the refused-voice test above. A verified voice also passes the step-up phrase to the ordinary path."""
    run, rec = _rig(monkeypatch, strict=True)
    resp = await run(_claim())
    assert rec["resolver_users"] == ["casey"] and not rec["challenges"]
    assert resp["reply"].startswith("You have 2 events today") and len(_private_cards(rec)) == 1
    await run(_claim(), text=FORGET)
    assert not rec["challenges"]


@pytest.mark.asyncio
@pytest.mark.parametrize("payload", [dict(REFUSED), {}], ids=["refused", "no_verdict"])
async def test_flag_on_an_unverified_voice_meets_the_step_up_check_before_a_forget(monkeypatch, payload):
    """Control run: with ``or _pin_borrowed`` removed from the step-up condition, no step-up challenge was raised (the
    no-verdict turn ran as the member). The flag-off pin above is the standing control."""
    run, rec = _rig(monkeypatch, strict=True)
    resp = await run(payload, text=FORGET)
    assert resp["status"] == "awaiting_pin" and rec["challenges"][-1]["step_up"] is True
    assert rec["resolver_users"] == [] and rec["memory_users"] == []      # nothing ran, nothing was erased or filed


@pytest.mark.asyncio
async def test_flag_on_the_pin_replay_is_not_stepped_up_again(monkeypatch):
    """Control: the test above (a device turn with the same words is challenged)."""
    run, rec = _rig(monkeypatch, strict=True)
    caller = {"source": "pin_resume", "panel_id": PANEL_ID, "user_id": "casey"}
    await v.voice_command({"text": FORGET, "panel_id": PANEL_ID, "identified_user_id": "casey"},
                          caller=caller, stream=False, db=object())
    assert not rec["challenges"]


def _passes(monkeypatch, verdict):
    import latent_intent_detector
    import memory_digest
    import memory_extractor
    import person_extractor
    import person_extractor_llm
    import struggle_detector

    called: list[str] = []

    def rec(name):
        async def fn(*_a, **_k):
            called.append(name)
            return 0
        return fn

    monkeypatch.setattr(memory_extractor, "extract_and_ingest", rec("extract"))
    monkeypatch.setattr(memory_digest, "run_turn_digest", rec("digest"))
    monkeypatch.setattr(person_extractor, "process_text", rec("person"))
    monkeypatch.setattr(person_extractor_llm, "process_text_llm", rec("person_llm"))
    monkeypatch.setattr(latent_intent_detector, "detect_and_store", rec("suggest"))
    monkeypatch.setattr(v, "_spawn_bg", lambda coro: asyncio.get_event_loop().create_task(coro))
    monkeypatch.setattr(struggle_detector, "observe", lambda *a, **k: False)

    async def go():
        await v._run_voice_memory_passes("Robin moved to the coast.", "Okay.", "casey", "voice-s1", speaker_verified=verdict)
        await asyncio.sleep(0)

    asyncio.run(go())
    return called


def test_flag_on_a_refused_voice_files_nothing_about_other_people(monkeypatch):
    """Controls in the test: flag off + refused, and flag on + no verdict, both still run the two person passes."""
    _strict(monkeypatch)
    called = _passes(monkeypatch, False)
    assert "person" not in called and "person_llm" not in called and "extract" in called
    assert {"person", "person_llm"} <= set(_passes(monkeypatch, None))
    _strict(monkeypatch, False)
    assert {"person", "person_llm"} <= set(_passes(monkeypatch, False))


def _correction(monkeypatch, verdict):
    calls: list[str] = []

    async def maybe_apply(*_a, **_k):
        calls.append("apply")
        return None

    async def none(*_a, **_k):
        return None

    monkeypatch.setitem(sys.modules, "correction_apply", types.SimpleNamespace(
        enabled=lambda: True, maybe_apply=maybe_apply, maybe_fix_recent=none, maybe_swap=none,
        global_swap_allowed=lambda _t: False))
    monkeypatch.delenv("ZOE_ROSTER_NEUTRAL_ASK", raising=False)
    asyncio.run(fast_tiers._conversation_quality_tier("you've got that wrong", "casey", "s1", verdict))
    return calls


def test_flag_on_a_refused_voice_corrects_no_stored_note(monkeypatch):
    """Controls in the test: flag off + refused, and flag on + no verdict / verified, all still reach the correction."""
    _strict(monkeypatch)
    assert _correction(monkeypatch, False) == []
    assert _correction(monkeypatch, None) == ["apply"] and _correction(monkeypatch, True) == ["apply"]
    _strict(monkeypatch, False)
    assert _correction(monkeypatch, False) == ["apply"]


# -- ZOE_SPEAKER_LATE_CLAIM: a late (or missing) claim's UNVERIFIED verdict never borrows the PIN sign-in, strict or not --------

LATE_UNVERIFIED = {"speaker": {"verified": False, "member": None, "score": None}}


async def _late(run, payload, **kw):
    """Run the turn as voice_turn_stream's late-claim hand-off does: ``_SPEAKER_LATE_TURN`` set for the command's task only."""
    token = v._SPEAKER_LATE_TURN.set(True)
    try:
        task = asyncio.ensure_future(run(payload, **kw))
    finally:
        v._SPEAKER_LATE_TURN.reset(token)
    return await task


@pytest.mark.asyncio
async def test_strict_off_a_late_unverified_voice_does_not_borrow_the_pin_member(monkeypatch):
    """voice_turn_stream's late-claim path marks the command's task late; its unverified verdict is an unidentified voice
    even with ZOE_PIN_WINDOW_STRICT off. Control: ``test_flag_off_a_refused_voice_keeps_the_pin_members_scope`` (same
    verdict, not late) keeps casey's scope."""
    run, rec = _rig(monkeypatch, strict=False)
    await _late(run, dict(LATE_UNVERIFIED))
    assert rec["resolver_users"] == ["guest"], rec["resolver_users"]
    assert not _private_cards(rec) and "casey" not in rec["memory_users"]
    assert v._SPEAKER_LATE_TURN.get() is False


@pytest.mark.parametrize("flag", ["0", "1"])
@pytest.mark.parametrize("key", ["_speaker_late", "speaker_late"])
@pytest.mark.asyncio
async def test_a_late_marker_in_the_request_payload_is_ignored(monkeypatch, flag, key):
    """A direct /voice/command carrying the late marker with an unverified verdict keeps the fresh PIN member, flag off OR
    on: only voice_turn_stream's context variable counts. Negative control: before the fix the payload key alone made this
    turn a guest."""
    monkeypatch.setenv("ZOE_SPEAKER_LATE_CLAIM", flag)
    run, rec = _rig(monkeypatch, strict=False)
    await run({**REFUSED, key: True})
    assert rec["resolver_users"] == ["casey"], rec["resolver_users"]


@pytest.mark.asyncio
async def test_strict_off_a_late_verified_claim_still_has_the_member(monkeypatch):
    run, rec = _rig(monkeypatch, strict=False)
    resp = await _late(run, _claim())
    assert rec["resolver_users"] == ["casey"] and not rec["challenges"]
    assert resp["reply"].startswith("You have 2 events today") and len(_private_cards(rec)) == 1
