"""A topic forget reaches EVERY source recall serves the member, and says "forgotten" only when nothing recall serves still matches.

The live test (2026-12-06, a demo account, invented wording): "forget what I told you about my favourite tea" logged
``forget_topic found=0``, replied "Done - I've forgotten", and the tea (Earl Grey) was recalled in a fresh session. The topic forget
matched a row only when its TEXT held every topic word, while recall serves rows that name the fact another way: a digest paraphrase
in US spelling ("favorite"), a row that names only the VALUE ("User drinks Earl Grey"), a paraphrase whose own words are only in its
``source_excerpt``, and a family-visible row ANOTHER member shared (served to every member, never findable by an own-rows listing).
And a forget that could not finish ("I won't bring it up meanwhile") left recall serving the topic on the very next turn.

Every case runs the REAL ``forget_topic.forget`` against a REAL ``MemoryService`` over an in-memory collection, then reads back
through the real recall reads (the ranked prompt read, the recency read, the durable hop, the semantic search, the served-rows
read). Invented placeholder data only; no model, no network, no database (``ci_safe``).
"""
from __future__ import annotations

import asyncio
import datetime

import pytest

import forget_topic
import memory_service
import memory_tombstones
import os_shadow
import turn_forget
from memory_service import MemoryService
from test_memory_authority import _Col
from test_value_correction_forget import forget_env  # noqa: F401  (a fixture: the topic forget's other stores, in memory)

pytestmark = pytest.mark.ci_safe

A = "member-forget-reach-a"
B = "member-forget-reach-b"
TOPIC = "my favourite tea"
SAID = "my favourite tea is earl grey"
CONTROL = "User's dog is named Teddy."


class _QCol(_Col):
    """``_Col`` plus deletes and an unranked ``query`` (every row, distance 0): enough for the real semantic-search filter."""

    def delete(self, *, ids):
        for i in ids:
            self.rows.pop(i, None)

    def query(self, *, n_results=10, where=None, include=None, **_kw):
        keys = [k for k in self.rows if where is None or __import__("test_memory_authority")._match(self.rows[k][1], where)]
        return {"ids": [keys], "documents": [[self.rows[k][0] for k in keys]],
                "metadatas": [[dict(self.rows[k][1]) for k in keys]], "distances": [[0.0 for _ in keys]]}


def _now_iso() -> str:
    return datetime.datetime.now(datetime.timezone.utc).isoformat()


def _meta(owner: str, **kw) -> dict:
    md = {"user_id": owner, "wing": owner, "status": "approved", "memory_type": "fact", "added_at": _now_iso(),
          "added_ts": datetime.datetime.now(datetime.timezone.utc).timestamp(), "confidence": 0.9,
          "authority": "user_stated", "origin": "voice_fact", "authority_basis": "explicit_source"}
    md.update(kw)
    return md


@pytest.fixture
def svc(monkeypatch, forget_env, tmp_path):  # noqa: F811
    monkeypatch.setenv("ZOE_MEMORY_PHYSICAL_ERASE", "0")       # archive hides; the residue case below turns erasure on itself
    monkeypatch.delenv("ZOE_OS_LIST_SHADOW", raising=False)
    monkeypatch.setenv("ZOE_OS_SHADOW_DIR", str(tmp_path / "no-shadow"))
    s = MemoryService(data_dir="/nonexistent/zoe-test-forget-recall-reach")
    col = _QCol()
    s._collection = lambda: col

    async def no_audit(**_kw):
        return None

    async def opted_in(_uid):
        return False

    async def inline(fn, *args, **kwargs):
        return fn(*args, **kwargs)

    s._append_audit = no_audit
    s._run_sync = inline
    s._schedule_tick = lambda *a, **k: None
    monkeypatch.setattr(memory_service, "_user_opted_out", opted_in)
    monkeypatch.setattr(memory_service, "get_memory_service", lambda: s)
    s._col = col
    yield s
    memory_tombstones.clear_all()


def _seed(svc, rid: str, text: str, owner: str = A, **kw) -> None:
    svc._col.rows[rid] = (text, _meta(owner, **kw))


def _served(svc, user: str = A) -> dict:
    """What every recall read hands ``user``, by reader."""
    now = datetime.datetime.now(datetime.timezone.utc)
    return {
        "load_for_prompt": [r.text for r in asyncio.run(svc.load_for_prompt(user, limit=50))],
        "load_recent_for_prompt": [r.text for r in asyncio.run(svc.load_recent_for_prompt(user, window_s=86400, limit=50))],
        "load_durable_for_hop": [r.text for r in asyncio.run(svc.load_durable_for_hop(user))],
        "semantic_search": [r.text for r in svc._semantic_search(TOPIC, user, 10)],
        "served_rows": [r.text for r in asyncio.run(svc.served_rows(user))],
        "visible_rows": [r.text for r in svc._visible_rows(user, now)],
    }


def _tea(texts) -> list:
    return [t for t in texts if any(w in t.lower() for w in ("tea", "earl", "grey", "lapsang", "bergamot"))]


# ── the table: every source recall can serve the fact from x the topic forget ─────────────────────────────────────────────────────
# (row id, row text, owner, extra metadata, what the member SAID before - the evidence their own values come from)
SOURCES = {
    "own_verbatim": ("r-verbatim", SAID, A, {}, ()),
    "own_digest_us_spelling": ("r-us", "User's favorite tea is Earl Grey.", A, {"authority": "user_stated_derived"}, ()),
    "own_value_only": ("r-value", "User drinks Earl Grey every morning.", A, {}, (SAID,)),
    "own_excerpt_only": ("r-excerpt", "User likes a black brew with bergamot.", A, {"source_excerpt": SAID}, ()),
    "own_pending": ("r-pending", "User's favourite tea is Earl Grey.", A, {"status": "pending"}, ()),
    "family_row_another_member_shared": ("r-family", "Their favourite tea is Earl Grey.", B, {"visibility": "family"}, ()),
}


@pytest.mark.parametrize("case", sorted(SOURCES))
def test_after_a_topic_forget_no_recall_read_serves_the_topic(svc, case):
    rid, text, owner, extra, said = SOURCES[case]
    _seed(svc, rid, text, owner, **extra)
    _seed(svc, "r-control", CONTROL)
    for s in said:
        turn_forget.note_user_turn(A, s)
    before = _served(svc)
    if extra.get("status") != "pending":         # control: the instrument sees the row before the forget (a pending row is unserved)
        assert any(_tea(v) for v in before.values()), before
    res = asyncio.run(forget_topic.forget(svc, A, TOPIC))
    reply = forget_topic.reply(res, TOPIC)
    after = _served(svc)
    assert not any(_tea(v) for v in after.values()), (case, after, reply)
    assert all(CONTROL in v for k, v in after.items() if k != "semantic_search" or v), after   # the rest of memory is untouched
    assert not res.store_down and not res.left
    if owner == A:
        assert res.found == 1 and res.forgotten == 1 and reply.startswith("Done"), reply
        assert svc._col.rows[rid][1]["status"] == "archived"
    else:
        assert res.held == 1 and "someone else in the household" in reply and not reply.startswith("I couldn't find")
        assert rid in svc._col.rows and svc._col.rows[rid][1]["status"] == "approved"     # not theirs to erase
        assert _tea(_served(svc, B)["load_for_prompt"]) == [text]                          # the other member keeps their own row


def test_the_corrected_pair_both_values_go_when_the_topic_is_forgotten(svc):
    """A correction leaves the old value superseded and the new one approved, plus the digest's paraphrase of each: all go."""
    _seed(svc, "r-old", SAID, status="superseded")
    _seed(svc, "r-new", "actually my favourite tea is lapsang souchong")
    _seed(svc, "r-digest-new", "User's favorite tea is Lapsang Souchong.", authority="user_stated_derived")
    _seed(svc, "r-control", CONTROL)
    res = asyncio.run(forget_topic.forget(svc, A, TOPIC))
    assert res.found == 3 and res.forgotten == 3, res
    assert {svc._col.rows[r][1]["status"] for r in ("r-old", "r-new", "r-digest-new")} == {"archived"}
    assert not any(_tea(v) for v in _served(svc).values())


def test_a_corrected_earlier_value_with_no_topic_word_goes_through_the_history_walk(svc):
    """The lapsang / Earl Grey flap: "I drink lapsang souchong" was corrected by "actually my favourite tea is earl grey". The old
    row names no topic word and no value of the new one; only the supersession chain links it. Stacked on #2766: the topic forget
    takes each found row's history through ``memory_space.chain_of`` and its same-utterance twins (the screen / guardian / "forget it" walk)."""
    _seed(svc, "r-old", "User drinks lapsang souchong every morning.", status="superseded", superseded_by_id="r-new")
    _seed(svc, "r-new", SAID, supersedes_id="r-old")
    _seed(svc, "r-control", CONTROL)
    res = asyncio.run(forget_topic.forget(svc, A, TOPIC))
    assert res.forgotten == 2 and not res.store_down, res
    assert svc._col.rows["r-old"][1]["status"] == "archived"           # not left behind as a history answer ("before that ...")
    assert svc._col.rows["r-control"][1]["status"] == "approved"


def test_the_history_walk_is_what_takes_the_earlier_value(svc, monkeypatch):
    """Control for the test above: with #2766's walk not consulted, the corrected earlier value stays."""
    import memory_space

    async def no_history(*_a, **_k):
        return []

    monkeypatch.setattr(memory_space, "chain_of", no_history)
    _seed(svc, "r-old", "User drinks lapsang souchong every morning.", status="superseded", superseded_by_id="r-new")
    _seed(svc, "r-new", SAID, supersedes_id="r-old")
    asyncio.run(forget_topic.forget(svc, A, TOPIC))
    assert svc._col.rows["r-old"][1]["status"] == "superseded"


def test_a_history_walk_that_cannot_complete_changes_nothing(svc, monkeypatch):
    import memory_space

    async def broken(*_a, **_k):
        raise memory_space.ChainIncomplete("could not read")

    monkeypatch.setattr(memory_space, "chain_of", broken)
    _seed(svc, "r-new", SAID)
    res = asyncio.run(forget_topic.forget(svc, A, TOPIC))
    assert res.store_down and svc._col.rows["r-new"][1]["status"] == "approved"
    assert not _tea(_served(svc)["load_for_prompt"])                    # ... and withheld meanwhile (the shield)


def test_a_family_row_the_member_stated_themself_is_theirs_and_is_forgotten(svc):
    """The chat-scope suspect: a row the member stated with household scope carries THEIR id, so it is found and forgotten."""
    _seed(svc, "r-shared-own", "User's favourite tea is Earl Grey.", visibility="family")
    res = asyncio.run(forget_topic.forget(svc, A, TOPIC))
    assert res.forgotten == 1 and not res.held
    assert not _tea(_served(svc, B)["load_for_prompt"])          # gone for everyone, not just withheld


# ── a forget that cannot finish: the recall shield makes "I won't bring it up meanwhile" true ─────────────────────────────────────
def _shadow_down(monkeypatch):
    async def down(*_a, **_k):
        raise os_shadow.ShadowForgetUnavailable("kernel did not confirm")

    async def marked(*_a, **_k):
        return None

    monkeypatch.setattr(os_shadow, "erase_topic", down)
    monkeypatch.setattr(__import__("memory_forget_cascade"), "_mark_pending", marked)


def test_a_parked_forget_withholds_the_topic_from_recall_and_says_so(svc, monkeypatch):
    _seed(svc, "r-verbatim", SAID)
    _seed(svc, "r-us", "User's favorite tea is Earl Grey.", authority="user_stated_derived")
    _seed(svc, "r-control", CONTROL)
    _shadow_down(monkeypatch)
    res = asyncio.run(forget_topic.forget(svc, A, TOPIC))
    reply = forget_topic.reply(res, TOPIC)
    assert res.store_down and "I won't bring it up meanwhile" in reply and "forgotten" not in reply.replace("can't say that's forgotten", "")
    assert svc._col.rows["r-verbatim"][1]["status"] == "approved"     # nothing was erased (fail closed, the repeat finds it)
    after = _served(svc)
    assert not any(_tea(v) for v in after.values()), after            # ... and nothing about it is served meanwhile
    assert CONTROL in after["load_for_prompt"]
    # a row about the topic that arrives while the forget is parked is withheld too (the topic words, not only the ids found)
    _seed(svc, "r-late", "User loves favourite tea time with Earl Grey.")
    assert not _tea(_served(svc)["load_for_prompt"])


def test_the_shield_is_what_withholds_it(svc, monkeypatch):
    """Control for the test above: with the recall shield dropped, the parked forget's rows ARE served (the bug)."""
    _seed(svc, "r-verbatim", SAID)
    _shadow_down(monkeypatch)
    monkeypatch.setattr(memory_tombstones, "recall_hidden", lambda *_a, **_k: False)
    asyncio.run(forget_topic.forget(svc, A, TOPIC))
    assert _tea(_served(svc)["load_for_prompt"]) == [SAID]


def test_a_retry_that_succeeds_says_forgotten_and_lifts_the_shield(svc, monkeypatch):
    _seed(svc, "r-verbatim", SAID)
    _seed(svc, "r-control", CONTROL)
    _shadow_down(monkeypatch)
    assert asyncio.run(forget_topic.forget(svc, A, TOPIC)).store_down
    monkeypatch.undo()                                                     # the kernel answers again
    monkeypatch.setenv("ZOE_MEMORY_PHYSICAL_ERASE", "0")
    monkeypatch.setenv("ZOE_OS_SHADOW_DIR", "/nonexistent/no-shadow")
    res = asyncio.run(forget_topic.forget(svc, A, TOPIC))
    reply = forget_topic.reply(res, TOPIC)
    assert reply.startswith("Done — I forgot") and "couldn't reach" not in reply, reply
    assert svc._col.rows["r-verbatim"][1]["status"] == "archived"
    assert not memory_tombstones._shields.get(A)                            # the forget completed: nothing left withheld
    memory_tombstones.clear_matching(A, "remember that my favourite tea is rooibos")
    _seed(svc, "r-reteach", "my favourite tea is rooibos")                 # a re-teach after the forget is recalled normally
    assert "my favourite tea is rooibos" in _served(svc)["load_for_prompt"]


def test_a_reteach_while_parked_is_recalled_but_the_old_rows_stay_withheld(svc, monkeypatch):
    _seed(svc, "r-verbatim", SAID)
    _shadow_down(monkeypatch)
    asyncio.run(forget_topic.forget(svc, A, TOPIC))
    memory_tombstones.clear_matching(A, "remember that my favourite tea is rooibos")
    _seed(svc, "r-reteach", "my favourite tea is rooibos")
    served = _served(svc)["load_for_prompt"]
    assert "my favourite tea is rooibos" in served and SAID not in served


def test_an_erase_that_only_left_disk_residue_says_forgotten_not_unreachable(svc, monkeypatch):
    """2026-12-06: the retry erased (``memory.forget decision=not_checked reason=erased``) but MEMORY_PHYSICAL_ERASE reported
    ``clean=False`` (the head of the erased text still in the palace file), the plan failed on that alone, and the reply said
    "I couldn't reach my notes". The rows are gone: say forgotten, and that traces are still being cleared (the plan stays parked)."""
    _seed(svc, "r-verbatim", SAID)
    monkeypatch.setenv("ZOE_MEMORY_PHYSICAL_ERASE", "1")
    plans = []

    async def plan_erase(user_id, *, rows=(), words=None):
        plans.append(os_shadow.Plan(user_id, {"rows": list(rows)}))       # a REAL plan: the shadow is in play, as live
        return plans[-1]

    async def erase_rows(user_id, ids, **_k):
        for i in ids:
            svc._col.rows.pop(i, None)
        return {"rows_removed": len(ids), "physical": {"ok": False, "verify": {"sqlite_hits": 6, "clean": False}}}

    monkeypatch.setattr(os_shadow, "plan_erase", plan_erase)
    monkeypatch.setattr(svc, "erase_rows", erase_rows, raising=False)
    res = asyncio.run(forget_topic.forget(svc, A, TOPIC))
    reply = forget_topic.reply(res, TOPIC)
    assert res.residue and not res.store_down and reply.startswith("Done — I forgot") and "leftover traces" in reply, reply
    assert plans[0].has_failed                                             # still parked for the shadow's replay of the scrub
    assert not _tea(_served(svc)["load_for_prompt"])


def test_a_read_back_that_finds_the_topic_still_served_is_never_forgotten(svc, monkeypatch):
    """The second line: whatever the lookups missed, the read-back of what recall serves decides the reply."""
    _seed(svc, "r-verbatim", SAID)
    real = forget_topic._owned_rows

    async def blind(svc_, user_id, groups, values=()):
        return []                                                          # a lookup that misses the row entirely

    monkeypatch.setattr(forget_topic, "_owned_rows", blind)
    res = asyncio.run(forget_topic.forget(svc, A, TOPIC))
    reply = forget_topic.reply(res, TOPIC)
    assert res.left == 1 and not reply.startswith("Done") and "still saved" in reply, reply
    assert not _tea(_served(svc)["load_for_prompt"])                        # withheld meanwhile
    monkeypatch.setattr(forget_topic, "_owned_rows", real)
    assert forget_topic.reply(asyncio.run(forget_topic.forget(svc, A, TOPIC)), TOPIC).startswith("Done — I forgot")


def test_value_groups_takes_only_short_values_from_the_clause_holding_the_topic():
    g = forget_topic.topic_groups(TOPIC)
    assert forget_topic.value_groups(g, [SAID]) == [[frozenset({"earl"}), frozenset({"grey", "gray"})]]
    assert forget_topic.value_groups(g, ["my favourite tea is earl grey, and my dog is called Teddy"]) == \
        [[frozenset({"earl"}), frozenset({"grey", "gray"})]]
    assert forget_topic.value_groups(g, ["my favourite tea changes with the weather every single week of the year"]) == []
    assert forget_topic.value_groups(g, ["I walked the dog"]) == []


# ── A: phrasing - the natural ways to ask, and the look-alikes that must never forget anything ───────────────────────────────────
POSITIVES = {
    "forget about the bassoon": "the bassoon",
    "please forget that I play the bassoon": "I play the bassoon",
    "forget that I play the bassoon": "I play the bassoon",
    "don't remember that I play the bassoon": "I play the bassoon",
    "delete what you know about my favourite tea": "my favourite tea",
    "stop remembering my favourite tea": "my favourite tea",
    "stop remembering that I play the bassoon": "I play the bassoon",
    "please forget about my favourite tea": "my favourite tea",
    "forget what I told you about my favourite tea": "my favourite tea",
    "Forget about the bassoon.": "the bassoon",
}
NEGATIVES = (
    "forget it", "oh forget it", "forget it, nevermind", "never mind, forget it", "don't forget to buy milk",
    "I forgot my keys", "forget about dinner, let's go out", "forget about it", "forget about my day", "forget about dinner",
    "don't forget about the dentist tomorrow", "don't forget that I have a meeting at 3", "forget that, play some music",
    "I'll never forget that trip", "forget that I said that", "forget that I told you", "forget about tonight",
    "can you forget about work and tell me a joke", "you forgot to add milk", "forget about everything", "forget about work",
    "forget about it, it's fine", "remind me not to forget my keys", "stop remembering things",
)


@pytest.mark.parametrize("text", sorted(POSITIVES))
def test_a_natural_forget_phrasing_is_a_topic_forget(text):
    import intent_router

    assert forget_topic.parse(text) == POSITIVES[text]
    intent = intent_router.detect_intent(text, log_miss=False, user_id=A)
    assert intent is not None and intent.name == "memory_forget_entity" and intent.slots.get("topic") == POSITIVES[text], intent
    assert turn_forget.is_forget_instruction(text)                         # saved off the record like every forget command


@pytest.mark.parametrize("text", NEGATIVES)
def test_a_look_alike_never_forgets_a_topic(text):
    import intent_router

    assert forget_topic.parse(text) is None
    intent = intent_router.detect_intent(text, log_miss=False, user_id=A)
    assert intent is None or "topic" not in (intent.slots or {}), intent


def test_there_are_at_least_twelve_negatives():
    assert len(NEGATIVES) >= 12


def test_a_first_person_forget_is_not_the_previous_turn_retraction():
    """The live bug: "please forget that I play the bassoon" ran memory_forget_last, which erased whichever turn came before."""
    import intent_router

    intent = intent_router.detect_intent("please forget that I play the bassoon", log_miss=False, user_id=A)
    assert intent.name != "memory_forget_last"
    assert intent_router.detect_intent("forget that I said that", log_miss=False, user_id=A).name == "memory_forget_last"


def test_the_forget_lane_wins_over_a_router_head_that_names_another_area(monkeypatch):
    """The router picked a music tool for "please forget that I play the bassoon": the explicit topic forget is allowed whatever the
    head says (fast_tiers.intent_gate, reason=explicit_topic_forget); the router itself is not edited."""
    import fast_tiers
    import semantic_router

    monkeypatch.setenv("ZOE_INTENT_ROUTER_GATE", "1")
    monkeypatch.setattr(semantic_router, "head_verdict", lambda _t: {"domain": "music", "conf": 0.99})
    for text in ("please forget that I play the bassoon", "forget about the bassoon", "stop remembering my favourite tea"):
        assert fast_tiers.intent_gate("memory_forget_entity", text, lane="chat") is True


# ── reviewer conditions on the recall shield (2026-12-06) ─────────────────────────────────────────────────────────────────────────
# (a) a shielded row is still reached by the eventual erase, and the shield lifts only when that forget completes;
# (b) the shield only changes what the FORGETTING member's recall serves.
class _NoAudit:
    def get(self, **_kw):
        return {"ids": [], "documents": [], "metadatas": []}

    def upsert(self, **_kw):
        pass

    def delete(self, **_kw):
        pass


def _erase_on(svc, monkeypatch):
    """Physical erase ON over the in-memory store: the real ``erase_rows`` (owned-rows check, delete by id, audit), the disk scrub
    stubbed clean, the registry step a no-op (it needs Postgres)."""
    import memory_value_registry

    async def scrub(_needles):
        return {"ok": True}

    async def no_registry(*_a, **_k):
        return 0

    monkeypatch.setenv("ZOE_MEMORY_PHYSICAL_ERASE", "1")
    monkeypatch.setattr(svc, "_physical_erase", scrub, raising=False)
    monkeypatch.setattr(svc, "_audit_collection", lambda: _NoAudit(), raising=False)
    monkeypatch.setattr(memory_value_registry, "erase_for_rows", no_registry)
    monkeypatch.setattr(memory_service, "_invalidate_agent_user_facts_cache", lambda _u: None)


@pytest.mark.parametrize("erase", ["physical_on", "physical_off"])
def test_a_shielded_row_is_erased_when_the_member_retries_and_only_then_does_the_shield_lift(svc, monkeypatch, erase):
    _seed(svc, "r-verbatim", SAID)
    _seed(svc, "r-us", "User's favorite tea is Earl Grey.", authority="user_stated_derived")
    _seed(svc, "r-control", CONTROL)
    with monkeypatch.context() as down:
        _shadow_down(down)
        assert asyncio.run(forget_topic.forget(svc, A, TOPIC)).store_down
    shielded = memory_tombstones._shields.get(A)
    assert shielded and {"r-verbatim", "r-us"} <= set().union(*(e["ids"] for e in shielded))
    # an UNRELATED forget that completes does not lift it
    _seed(svc, "r-bike", "User's bike is a red roadster.")
    assert asyncio.run(forget_topic.forget(svc, A, "my bike")).forgotten == 1
    assert memory_tombstones._shields.get(A) and not _tea(_served(svc)["load_for_prompt"])
    if erase == "physical_on":
        _erase_on(svc, monkeypatch)
    # the shield must never make the erase skip a row: with EVERY row reading as shielded, the retry still reaches both
    with monkeypatch.context() as every_row_shielded:
        every_row_shielded.setattr(memory_tombstones, "recall_hidden", lambda *_a, **_k: True)
        res = asyncio.run(forget_topic.forget(svc, A, TOPIC))
    assert res.forgotten == 2 and not res.store_down, res
    if erase == "physical_on":
        assert "r-verbatim" not in svc._col.rows and "r-us" not in svc._col.rows      # GONE from the store
    else:
        assert {svc._col.rows[r][1]["status"] for r in ("r-verbatim", "r-us")} == {"archived"}   # hidden by status, as main
    assert not memory_tombstones._shields.get(A)                                          # lifted only now
    assert CONTROL in _served(svc)["load_for_prompt"]


def test_the_parked_replay_that_erases_the_shielded_rows_lifts_the_shield(svc, monkeypatch):
    """A forget whose erase was parked (the shadow did not confirm it) is finished by the replay, with no member retry: the rows go
    and the shield lifts with them - not before."""
    _seed(svc, "r-verbatim", SAID)
    _erase_on(svc, monkeypatch)
    memory_tombstones.shield(A, ids=["r-verbatim"], groups=[forget_topic.topic_groups(TOPIC)])
    real_erase = svc.erase_rows

    async def refused(*_a, **_k):
        raise memory_service.MemoryServiceError("erase_rows failed: Zoe OS shadow erasure failed (ShadowForgetUnavailable)")

    monkeypatch.setattr(svc, "erase_rows", refused, raising=False)
    with pytest.raises(memory_service.MemoryServiceError):
        asyncio.run(turn_forget.finish_parked(A, {"rows": ["r-verbatim"]}))
    assert memory_tombstones._shields.get(A)                                              # not lifted by a failed replay
    monkeypatch.setattr(svc, "erase_rows", real_erase, raising=False)
    assert asyncio.run(turn_forget.finish_parked(A, {"rows": ["r-verbatim"]})) == {}
    assert "r-verbatim" not in svc._col.rows and not memory_tombstones._shields.get(A)


def test_the_shield_changes_only_the_forgetting_members_recall(svc, monkeypatch):
    """Two invented members. A's parked forget of "my favourite tea" withholds the topic from A only: B's own row and the family row
    B authored are served to B exactly as before, and neither is changed in the store."""
    _seed(svc, "r-a", SAID)
    _seed(svc, "r-b-own", "my favourite tea is jasmine", owner=B)
    _seed(svc, "r-b-family", "Our favourite tea at home is Earl Grey.", owner=B, visibility="family")
    before_b = {k: sorted(v) for k, v in _served(svc, B).items()}
    with monkeypatch.context() as down:
        _shadow_down(down)
        assert asyncio.run(forget_topic.forget(svc, A, TOPIC)).store_down
    assert not _tea(_served(svc, A)["load_for_prompt"])                        # A: nothing about it, B's family row included
    assert {k: sorted(v) for k, v in _served(svc, B).items()} == before_b       # B: unchanged, own row and authored family row
    assert {svc._col.rows[r][1]["status"] for r in ("r-b-own", "r-b-family")} == {"approved"}
    # A's completed forget: A's row goes, B's family row is withheld from A (held) and never erased; B still recalls both
    res = asyncio.run(forget_topic.forget(svc, A, TOPIC))
    assert res.forgotten == 1 and res.held == 1
    assert svc._col.rows["r-b-family"][1]["status"] == "approved" and "r-b-own" in svc._col.rows
    assert {k: sorted(v) for k, v in _served(svc, B).items()} == before_b
    assert not _tea(_served(svc, A)["load_for_prompt"])
