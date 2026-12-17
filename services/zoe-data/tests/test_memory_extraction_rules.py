"""Every prompt that turns conversation into memory or self-knowledge carries the reading rules, BEFORE the words it reads (2026-11-28).

The rules (``memory_extraction_rules``): a question does not confirm a fact; a plan is not an event; owning is not buying; the day
something was said is not the day it happened; a temporary exception does not replace a lasting fact; never infer a trait or a mood
from one remark; a one-off request is not a standing preference unless they said "always" / "from now on". The self-review and
struggle prompts carry the do-not-capture rule instead: no negative claim about a tool, no environment failure, no failed attempt
written up as a procedure.

Replay-style: each case builds the prompt the way the live code does (the model call FAKED where the code path allows - the per-turn
digest's template, the nightly / idle digest's ``_facts_call`` and the emotional pass's ``_emotional_call`` with ``httpx`` replaced by
a recorder - and the module's own builder elsewhere), then asserts each rule is in the text the model receives and comes before the
data it reads. No model is called.

Negative controls run while writing this file (each restored): ``FACT_RULES`` dropped from ``memory_digest._shared_rules`` failed
the 5 digest cases (three turn-digest modes, the nightly call, and the idle consolidation driven end to end through
``consolidate_session``); the rule removed from ``self_review._SYSTEM`` failed the
self-review case; the bullet removed from ``omi_day_review.USER`` failed the day-review case.
"""
from __future__ import annotations

import asyncio
import json

import pytest

import memory_extraction_rules as rules

pytestmark = pytest.mark.ci_safe

FACT = (rules.QUESTION_RULE, rules.PLAN_RULE, rules.OWNING_RULE, rules.REPORTED_RULE, rules.EXCEPTION_RULE, rules.MOOD_RULE,
        rules.STANDING_RULE)
DATA = "I might get a puppy, my sister said she bought one last week."


def _before(text: str, needle: str, data_marker: str) -> None:
    assert needle in text, f"missing rule: {needle!r}"
    assert data_marker in text, f"missing data marker: {data_marker!r}"
    assert text.index(needle) < text.rindex(data_marker), f"rule {needle!r} comes after the data"


class _Recorder:
    """``httpx.AsyncClient`` stand-in: records every JSON payload, answers an empty array."""

    def __init__(self):
        self.payloads: list = []

    def __call__(self, *a, **kw):
        rec = self

        class _Client:
            async def __aenter__(self):
                return self

            async def __aexit__(self, *exc):
                return False

            async def post(self, url, json=None, **_kw):
                rec.payloads.append(json)

                class _Resp:
                    def raise_for_status(self):
                        return None

                    def json(self):
                        return {"choices": [{"message": {"content": "[]"}}]}

                return _Resp()

        return _Client()


def _user_text(payload: dict) -> str:
    return "\n".join(m["content"] for m in payload["messages"])


# ── the digests (per-turn, nightly and idle consolidation share the template) ───────────────────────────────────────────

@pytest.mark.parametrize("mode", ["off", "shadow", "enforce"])
def test_the_turn_digest_prompt_carries_every_fact_rule_before_the_turn(monkeypatch, mode):
    import memory_digest

    monkeypatch.setenv("ZOE_STRUCTURAL_CLAIMS", mode)
    template, _budget = memory_digest._turn_prompt()
    text = template.format(user_message=DATA)
    for rule in FACT:
        _before(text, rule, "User said: " + DATA)


def test_the_nightly_digest_call_sends_every_fact_rule_before_the_transcript(monkeypatch):
    import memory_digest

    rec = _Recorder()
    monkeypatch.setattr(memory_digest.httpx, "AsyncClient", rec)
    asyncio.run(memory_digest._facts_call(DATA, 5.0))
    text = _user_text(rec.payloads[0])
    for rule in FACT:
        _before(text, rule, DATA)


def test_idle_consolidation_sends_every_fact_rule_before_the_transcript(monkeypatch):
    """BEHAVIOUR (it used to be a source-text pin): drive ``memory_idle_consolidation.consolidate_session`` over a session holding
    one member turn, with ``httpx`` replaced by the recorder, and read the prompt the model would have received."""
    import contextlib

    import erase_watermark
    import memory_digest
    import memory_idle_consolidation

    async def keep_all(rows, **_kw):
        return rows

    async def nothing_forgotten(_uid, turns, _reader):
        return turns

    rows = [{"role": "user", "content": DATA, "metadata": {"user_id": "member-rules"}, "at": 1}]

    class _Conn:
        async def fetch(self, *_a, **_k):
            return rows

        async def execute(self, *_a, **_k):
            return None

    @contextlib.asynccontextmanager
    async def ctx():
        yield _Conn()

    rec = _Recorder()
    monkeypatch.setattr(memory_digest.httpx, "AsyncClient", rec)
    monkeypatch.setattr(erase_watermark, "keep_after", keep_all)
    monkeypatch.setattr(memory_digest, "_skip_forgotten_turns", nothing_forgotten)
    monkeypatch.setattr(memory_idle_consolidation, "MIN_TURNS", 1)
    asyncio.run(memory_idle_consolidation.consolidate_session("s-rules", "member-rules", since=None, get_ctx=ctx))
    assert rec.payloads, "the idle consolidation never called the model: this case would prove nothing"
    for payload in rec.payloads:
        text = _user_text(payload)
        for rule in FACT:
            _before(text, rule, DATA)


def test_the_emotional_pass_sends_the_feeling_rules_before_the_transcript(monkeypatch):
    import memory_digest

    rec = _Recorder()
    monkeypatch.setattr(memory_digest.httpx, "AsyncClient", rec)
    asyncio.run(memory_digest._emotional_call(DATA, 5.0))
    text = _user_text(rec.payloads[0])
    for rule in (rules.QUESTION_RULE, rules.PLAN_RULE, rules.REPORTED_RULE, rules.MOOD_RULE):
        _before(text, rule, DATA)


@pytest.mark.parametrize("which", ["_EXTRACTION_PROMPT", "_EXTRACTION_PROMPT_CONF"])
def test_the_person_extractor_prompt_carries_every_fact_rule_before_the_text(which):
    import person_extractor_llm as pel

    text = getattr(pel, which).format(text=DATA, rules=pel._EXTRACTION_RULES)     # exactly what process_text_llm sends
    for rule in FACT:
        _before(text, rule, "Text:")


def test_the_retirement_judge_answers_none_for_a_temporary_exception():
    import memory_retire

    text = memory_retire.judge_prompt("I'm off coffee just this week", [type("R", (), {"text": "User drinks coffee daily"})()])
    _before(text, "one-off exception", "Answer with JSON only")
    for word in ("a plan", "a question"):
        assert word in text


def test_the_night_mind_moments_prompt_reads_feelings_only_as_said():
    import night_mind as nm

    text = nm.MOMENTS_USER.format(lines="[m1] Sat 3 Oct: " + DATA, cap=8)
    _before(text, rules.MOOD_RULE.replace("Never", "never"), DATA)      # before the person's words, not merely before the answer format
    _before(text, "a plan is not done", DATA)


def test_the_conversation_note_prompt_reads_mood_only_as_said():
    import conversation_notes as cn

    convo = cn.Convo(key="c1", started=0.0, ended=60.0, lines=[("them", DATA), ("zoe", "That sounds exciting.")])
    text = _user_text({"messages": cn.messages_for(convo)})
    _before(text, rules.MOOD_RULE.replace("Never", "never"), "DATA>>>")
    _before(text, "a one-off request is not a standing preference", "DATA>>>")


def test_the_pendant_day_review_prompt_carries_every_fact_rule_before_the_recordings():
    import omi_day_review as odr

    text = _user_text({"messages": odr.messages_for([])})
    for rule in FACT:
        _before(text, rule, "DATA>>>")


def test_the_portrait_prompt_needs_more_than_one_remark_for_a_pattern():
    import user_portrait

    text = user_portrait._render_portrait_prompt([DATA], [], [])
    for rule in (rules.MOOD_RULE, rules.STANDING_RULE, rules.PLAN_RULE):
        _before(text, rule, "[MEMORY FACTS")


# ── Zoe's reviews of herself: what never becomes a lesson ───────────────────────────────────────────────────────────────

def test_the_self_review_prompt_never_records_a_tool_as_broken():
    import self_review as sr

    turn = sr.Turn(id="t1", session_id="s1", user_id="member-a", ts=0.0, text=DATA, reply="Okay.")
    msgs = sr.review_prompt(turn)
    system, user = msgs[0]["content"], msgs[1]["content"]
    assert rules.SELF_REVIEW_RULES in system                           # the system message is read before the turn
    assert rules.SELF_REVIEW_RULES not in user


def test_the_struggle_proposal_prompt_never_records_a_tool_as_broken():
    import struggle_proposals as sp

    msgs = sp.messages_for({"kind": "x", "domain": "weather", "shape": "", "signals": {}, "suggestion": ""})
    assert rules.SELF_REVIEW_RULES in msgs[0]["content"]
    assert json.loads(msgs[1]["content"])["domain"] == "weather"     # the facts come after, in their own message


def test_the_rule_text_states_each_rule_once():
    joined = rules.FACT_RULES
    for rule in FACT:
        assert joined.count(rule) == 1
    assert "always" in rules.STANDING_RULE and "from now on" in rules.STANDING_RULE
    assert "does not work" in rules.SELF_REVIEW_RULES and "outage" in rules.SELF_REVIEW_RULES \
        and "failed attempt" in rules.SELF_REVIEW_RULES

