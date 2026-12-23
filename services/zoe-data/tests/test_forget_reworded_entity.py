"""A forget of "<name>'s <thing>" reaches a fact stored in other words, and never says nothing was saved while recall serves it (#3115).

The live fault (an independent test, 2026-12-21; invented wording here): a member's fact was stored in Zoe's words ("Marlo is saving
up for a kayak"); "forget everything about Marlo's savings" routed as an ENTITY forget of the name "Marlo's savings"
(``_looks_like_person_name`` accepts a possessive), the strict whole-name match found no row, and the reply was "I don't have anything
saved about Marlo's savings" - while the row stayed in the recall packet and a new session repeated it.

The contract pinned here:
* a possessive-plus-noun entity forget whose strict name match finds nothing runs the TOPIC forget on the same words (its stemming:
  "savings" = "saving"), so the row goes and the reply is the confirmed one;
* "nothing saved" is said only when the name match, the topic forget AND recall (the semantic search recall runs, owner rows only,
  recall's own near bar ``recall_gate.SIM_NEAR``) all find nothing. A fact recall serves under other words ("putting money aside") is
  read back and NOT erased; the member's next forget in those words takes it;
* other facts about the same person stay; another member's similar fact is never read back or touched; a store that cannot be read
  never yields "nothing saved"; a TRUE name ("Marlo") still takes main's entity forget, untouched.

Every case drives the real typed path (``intent_router.detect_intent`` -> ``execute_intent``) against a REAL ``MemoryService`` over an
in-memory collection whose search distances the test sets, and reads back through the real recall packet
(``routers.memories.memory_for_prompt``). Invented placeholder people and facts only (``ci_safe``).
"""
from __future__ import annotations

import asyncio
import json

import pytest

import forget_topic
import intent_router
import memory_forgotten
import memory_service
import memory_tombstones
from memory_service import MemoryService
from test_forget_recall_reach import _QCol, _meta
from test_value_correction_forget import forget_env  # noqa: F401  (a fixture: the topic forget's other stores, in memory)

pytestmark = pytest.mark.ci_safe

A = "member-fx-reworded-a"
B = "member-fx-reworded-b"
ASK = "forget everything about Marlo's savings"
SAVE = "Marlo is saving up for a kayak"
ASIDE = "Marlo is putting money aside for a kayak"
BDAY = "Marlo's birthday is in June"
JOB = "Marlo works at the library"
PIP_JOB = "Pip works at the library"
PIP_ASIDE = "Pip is putting money aside for a kayak"     # near the words, names no Marlo
NOTHING = "I don't have anything saved about Marlo's savings."
FAR = 1.2          # beyond every bar of recall_gate (SIM_MID 0.90)
NEAR = 0.45        # well inside recall_gate.SIM_NEAR


class _DCol(_QCol):
    """``_QCol`` with search distances the test sets per row (``dist``; unset = ``FAR``), nearest first: recall's ranking."""

    def __init__(self):
        super().__init__()
        self.dist: dict = {}

    def query(self, *, n_results=10, where=None, include=None, **_kw):
        out = super().query(n_results=n_results, where=where, include=include)
        keys = sorted(out["ids"][0], key=lambda k: self.dist.get(k, FAR))[:n_results]
        return {"ids": [keys], "documents": [[self.rows[k][0] for k in keys]],
                "metadatas": [[dict(self.rows[k][1]) for k in keys]], "distances": [[self.dist.get(k, FAR) for k in keys]]}


@pytest.fixture
def svc(monkeypatch, forget_env, tmp_path):  # noqa: F811
    monkeypatch.setenv("ZOE_MEMORY_PHYSICAL_ERASE", "0")
    monkeypatch.delenv("ZOE_OS_LIST_SHADOW", raising=False)
    monkeypatch.setenv("ZOE_OS_SHADOW_DIR", str(tmp_path / "no-shadow"))
    s = MemoryService(data_dir="/nonexistent/zoe-test-forget-reworded")
    col = _DCol()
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
    from routers import memories

    monkeypatch.setattr(memories, "_svc", lambda: s)

    async def no_notes(*_a, **_k):        # the notes table (Postgres) is the far edge: the member has no notes
        return []

    monkeypatch.setattr(forget_topic, "_topic_notes", no_notes)
    memory_forgotten.set_backend(memory_forgotten.MemoryBackend())
    s._col = col
    forget_topic._RESUME.clear()
    yield s
    memory_forgotten.set_backend(None)
    memory_tombstones.clear_all()
    forget_topic._RESUME.clear()


def _seed(svc, rid: str, text: str, owner: str = A, dist: float = FAR, **kw) -> None:
    svc._col.rows[rid] = (text, _meta(owner, **kw))
    svc._col.dist[rid] = dist


def _say(text: str, user: str = A) -> str:
    """The typed path: the deterministic detector, then the executor (what chat and voice both run for a forget)."""
    intent = intent_router.detect_intent(text, log_miss=False, user_id=user)
    assert intent is not None and intent.name == "memory_forget_entity", intent
    return asyncio.run(intent_router.execute_intent(intent, user))


def _packet(user: str = A, session: str = "sess-fx-1") -> str:
    """The recall packet a turn about the topic gets (a NEW session when ``session`` is new)."""
    from routers import memories

    out = asyncio.run(memories.memory_for_prompt(user_id=user, message="what is Marlo saving up for?", limit=12,
                                                  force_recall=True, session_id=session, _=None))
    body = getattr(out, "body", None)
    return json.dumps(json.loads(body) if body else out, default=str)


def _status(svc, rid: str) -> str:
    return svc._col.rows[rid][1]["status"]


# ── (a) the live fault: a reworded fact is forgotten and the reply is the confirmed one ───────────────────────────────────────────

def test_the_possessive_forget_reaches_the_reworded_fact_and_confirms(svc):
    _seed(svc, "r-save", SAVE, dist=NEAR)
    _seed(svc, "r-bday", BDAY, dist=0.75)
    _seed(svc, "r-job", JOB)
    assert "kayak" in _packet()                                   # control: recall serves it before the forget
    reply = _say(ASK)
    assert reply.startswith("Done") and "kayak" in reply, reply
    assert "anything saved" not in reply
    assert _status(svc, "r-save") == "archived"
    assert "kayak" not in _packet(), "still served in the same session"
    assert "kayak" not in _packet(session="sess-fx-new"), "still served in a new session"


BOAT = "User's aunt Orsowan is secretly saving up for a sailing boat"


@pytest.mark.parametrize("ask", ["please forget what I told you about Orsowan's savings",
                                 "forget about Orsowan's savings",
                                 "please forget everything about Orsowan's savings"])
def test_the_live_reproduction_is_forgotten_and_gone_from_every_later_packet(svc, ask):
    """The independent test's sequence (invented words): teach -> the packet serves it -> the forget -> the packet right after, and a
    new session's question about forgetting, serve nothing of it. On main step 2 said "I don't have anything saved about ..."."""
    _seed(svc, "r-boat", BOAT, dist=NEAR)
    _seed(svc, "r-job", JOB)
    assert "sailing boat" in _packet()                            # step 1 (control): the packet serves the taught fact
    reply = _say(ask)
    assert "anything saved" not in reply and reply.startswith("Done") and "sailing boat" in reply, reply     # step 2
    assert _status(svc, "r-boat") == "archived"
    assert "sailing boat" not in _packet()                        # step 3: right after, same session
    from routers import memories

    out = asyncio.run(memories.memory_for_prompt(user_id=A, message="what did I ask you to forget earlier?", limit=12,
                                                  force_recall=True, session_id="sess-fx-later", _=None))
    body = getattr(out, "body", None)
    assert "sailing boat" not in json.dumps(json.loads(body) if body else out, default=str)     # step 4: a new session
    assert "library" in _packet(session="sess-fx-later")          # the rest of memory is still served


def test_the_route_is_the_entity_forget_of_the_possessive_name():
    """Root cause pin: the words route as an ENTITY forget of the whole possessive phrase (the topic parse never sees them)."""
    intent = intent_router.detect_intent(ASK, log_miss=False)
    assert intent is not None and intent.name == "memory_forget_entity" and intent.slots.get("name") == "Marlo's savings"


# ── (b) a removal that fails is never "nothing saved" ─────────────────────────────────────────────────────────────────────────────

def test_a_failed_removal_says_it_is_still_saved_never_nothing_saved(svc, monkeypatch):
    _seed(svc, "r-save", SAVE, dist=NEAR)

    async def refuse(*_a, **_k):
        return None                                               # the archive did not land

    monkeypatch.setattr(svc, "review", refuse)
    reply = _say(ASK)
    assert "anything saved" not in reply and "still saved" in reply, reply
    assert _status(svc, "r-save") == "approved"


def test_the_healthy_removal_is_the_control_for_the_failed_one(svc):
    _seed(svc, "r-save", SAVE, dist=NEAR)
    reply = _say(ASK)
    assert "still saved" not in reply and reply.startswith("Done"), reply


# ── (c) narrowness: only the topic's row goes ─────────────────────────────────────────────────────────────────────────────────────

def test_other_facts_about_the_same_person_survive(svc):
    _seed(svc, "r-save", SAVE, dist=NEAR)
    _seed(svc, "r-bday", BDAY, dist=NEAR)          # recall ranks these near too (a broad "Marlo" question would serve them)
    _seed(svc, "r-job", JOB, dist=NEAR)
    reply = _say(ASK)
    assert reply.startswith("Done"), reply
    assert _status(svc, "r-save") == "archived"
    assert _status(svc, "r-bday") == "approved" and _status(svc, "r-job") == "approved"
    after = _packet()
    assert "June" in after and "library" in after and "kayak" not in after


# ── (d) genuinely nothing saved: the "nothing saved" reply stands ─────────────────────────────────────────────────────────────────

def test_genuinely_nothing_saved_still_says_so(svc):
    _seed(svc, "r-job", PIP_JOB)                    # far from the words, and names no Marlo: nothing about him is saved
    assert _say(ASK).startswith(NOTHING)
    assert _status(svc, "r-job") == "approved"


def test_another_fact_naming_marlo_is_never_nothing_saved(svc):
    """#3156: a row naming the person (here his job), far from the words: "nothing saved" would be false. The fixed can't-tell
    sentence, nothing removed (``forget_topic.nothing_saved_floor``)."""
    _seed(svc, "r-job", JOB)
    reply = _say(ASK)
    assert reply.startswith(forget_topic.CANT_TELL_REPLY) and "library" not in reply, reply
    assert _status(svc, "r-job") == "approved"


def test_a_near_fact_is_the_control_for_nothing_saved(svc):
    _seed(svc, "r-aside", ASIDE, dist=NEAR)
    assert not _say(ASK).startswith(NOTHING)


# ── (e) owner scope ───────────────────────────────────────────────────────────────────────────────────────────────────────────────

def test_another_members_similar_fact_is_never_read_back_or_touched(svc):
    _seed(svc, "r-b-save", SAVE, owner=B, dist=NEAR, visibility="family")
    _seed(svc, "r-b-aside", ASIDE, owner=B, dist=NEAR, visibility="family")
    reply = _say(ASK)
    assert reply.startswith(NOTHING), reply
    assert "kayak" not in reply
    assert _status(svc, "r-b-save") == "approved" and _status(svc, "r-b-aside") == "approved"


def test_the_members_own_fact_is_the_control_for_owner_scope(svc):
    _seed(svc, "r-b-aside", ASIDE, owner=B, dist=NEAR, visibility="family")
    _seed(svc, "r-a-aside", ASIDE, owner=A, dist=NEAR)
    reply = _say(ASK)
    assert reply.startswith(forget_topic.CLOSE_REPLY) and "kayak" not in reply, reply


# ── (f) a store that cannot be read is never "nothing saved" ──────────────────────────────────────────────────────────────────────

def test_an_unreadable_store_never_says_nothing_saved(svc, monkeypatch):
    _seed(svc, "r-save", SAVE, dist=NEAR)

    async def down(*_a, **_k):
        raise memory_service.MemoryServiceError("store down")

    monkeypatch.setattr(svc, "list_all_by_status_strict", down)      # the topic forget's leftovers read: the store is not readable
    reply = _say(ASK)
    assert "anything saved" not in reply, reply
    assert "couldn't" in reply


def test_unreadable_notes_are_said_never_nothing_saved(svc, monkeypatch):
    async def notes_down(*_a, **_k):
        raise RuntimeError("notes down")

    monkeypatch.setattr(forget_topic, "_topic_notes", notes_down)
    reply = _say(ASK)
    assert not reply.startswith(NOTHING) and "couldn't check your notes" in reply, reply


def test_the_whole_listing_down_is_mains_store_down_reply(svc, monkeypatch):
    async def down(*_a, **_k):
        raise memory_service.MemoryServiceError("store down")

    monkeypatch.setattr(svc, "list_by_status", down)
    reply = _say(ASK)
    assert reply == "I couldn't reach the memory store right now, so nothing was changed.", reply


# ── a paraphrase beyond stemming: read back, never erased, never denied ───────────────────────────────────────────────────────────

def test_a_paraphrase_beyond_stemming_is_read_back_and_kept(svc):
    _seed(svc, "r-aside", ASIDE, dist=NEAR)
    _seed(svc, "r-job", JOB)
    reply = _say(ASK)
    assert "anything saved" not in reply, reply
    assert reply.startswith(forget_topic.CLOSE_REPLY) and "aside" not in reply and "library" not in reply, reply
    assert _status(svc, "r-aside") == "approved"                    # nothing deleted on a recall hit alone
    # ... and the member's forget in those words takes it through the normal word path
    again = _say("forget what I told you about Marlo putting money aside")
    assert again.startswith("Done"), again
    assert _status(svc, "r-aside") == "archived"


# ── the read-back NEVER quotes a memory: one fixed sentence whatever is near (Codex review of 82af4069d) ───────────────────────────
# each stored row carries a UNIQUE invented marker word; no marker may reach the reply, and the reply is byte-identical in every case

ORDINARY = ("r-ord", "Marlo zorbquill is putting coins in a jar", {})
PRIVATE = ("r-priv", "Marlo vexmorrow has a heart condition and sees a cardiologist", {"memory_type": "health"})
OFF_WALL = ("r-wall", "Marlo and his brother had a blazzwick fight and are not speaking", {})     # no sensitive class
MARKERS = ("zorbquill", "vexmorrow", "blazzwick")
CASES = {"ordinary": [ORDINARY], "private": [PRIVATE], "off_the_wall": [OFF_WALL], "mixed": [ORDINARY, PRIVATE, OFF_WALL]}


def test_the_read_back_is_one_fixed_sentence_with_no_memory_words_in_every_case(svc):
    replies = {}
    for case, rows in CASES.items():
        svc._col.rows.clear()
        svc._col.dist.clear()
        for rid, text, extra in rows:
            _seed(svc, rid, text, dist=NEAR, **extra)
        replies[case] = _say(ASK)
        assert replies[case].startswith(forget_topic.CLOSE_REPLY), (case, replies[case])
        assert not any(m in replies[case].lower() for m in MARKERS), (case, replies[case])
        assert all(_status(svc, rid) == "approved" for rid, _t, _e in rows)
    assert len(set(replies.values())) == 1, replies        # byte-identical: which sentence she chose reveals nothing


# ── the topic forget's own "nothing found" reply follows the same rule ────────────────────────────────────────────────────────────

def test_the_topic_forget_reads_back_what_recall_serves_instead_of_nothing_found(svc):
    _seed(svc, "r-aside", ASIDE, dist=NEAR)
    reply = _say("forget what I told you about the kayak fund")
    assert reply.startswith(forget_topic.CLOSE_REPLY), reply
    assert _status(svc, "r-aside") == "approved"


def test_the_topic_forget_with_nothing_near_still_finds_nothing(svc):
    _seed(svc, "r-job", JOB)
    reply = _say("forget what I told you about the kayak fund")
    assert reply.startswith("I couldn't find anything saved about that"), reply


# ── a TRUE name keeps main's entity forget exactly ────────────────────────────────────────────────────────────────────────────────

def test_a_true_name_keeps_mains_entity_forget(svc, monkeypatch):
    _seed(svc, "r-save", SAVE, dist=NEAR)
    _seed(svc, "r-bday", BDAY, dist=NEAR)
    _seed(svc, "r-other", "The library closes at five", dist=NEAR)
    reply = _say("forget everything about Marlo")
    assert reply.startswith("Okay — I've forgotten 2 things about Marlo."), reply
    assert _status(svc, "r-save") == "archived" and _status(svc, "r-bday") == "archived"
    assert _status(svc, "r-other") == "approved"


def test_a_true_name_with_nothing_saved_never_runs_the_topic_forget(svc, monkeypatch):
    _seed(svc, "r-aside", ASIDE, dist=NEAR)          # recall ranks it near, but a true name is main's strict whole-name forget
    calls = []
    real = forget_topic.forget

    async def spy(*a, **k):
        calls.append(a[2])
        return await real(*a, **k)

    monkeypatch.setattr(forget_topic, "forget", spy)
    reply = _say("forget everything about Zelda")
    # the reply is checked against recall (review of a097f581e): what it serves is read back, never "nothing saved", never erased
    assert reply.startswith(forget_topic.CLOSE_REPLY) and "aside" not in reply, reply
    assert calls == [] and _status(svc, "r-aside") == "approved"
    _say(ASK)                                        # control: the possessive phrase does reach the topic forget
    assert calls == ["Marlo's savings"]


def test_a_true_name_with_nothing_near_still_says_nothing_saved(svc):
    _seed(svc, "r-job", JOB)                          # recall asked, nothing near: the one case "nothing saved" is true
    assert _say("forget everything about Zelda").startswith("I don't have anything saved about Zelda.")
    assert _status(svc, "r-job") == "approved"


def test_a_true_name_whose_search_fails_is_never_nothing_saved(svc, monkeypatch):
    _seed(svc, "r-job", JOB)
    _search_breaks(svc, monkeypatch)
    reply = _say("forget everything about Zelda")
    assert reply.startswith(forget_topic.RECALL_UNREADABLE), reply


def test_a_search_that_times_out_inside_the_forget_is_never_nothing_saved(svc, monkeypatch):
    """The REAL search timing out inside ``MemoryService.search`` (its ``asyncio.wait_for``), not a stub of the search."""
    _seed(svc, "r-aside", ASIDE, dist=NEAR)
    real = svc._run_sync

    async def slow(fn, *a, **k):
        if getattr(fn, "__name__", "") == "_semantic_search":
            await asyncio.sleep(5)
        return await real(fn, *a, **k)

    monkeypatch.setattr(svc, "_run_sync", slow)
    reply = _say(ASK)
    assert not reply.startswith(NOTHING) and reply.startswith(forget_topic.RECALL_UNREADABLE), reply
    assert _status(svc, "r-aside") == "approved"


def test_a_private_near_row_is_never_read_out(svc):
    _seed(svc, "r-health", "Marlo has a heart condition and sees a cardiologist", dist=NEAR, memory_type="health")
    reply = _say(ASK)
    assert reply.startswith(forget_topic.CLOSE_REPLY) and "cardiologist" not in reply and "private" not in reply, reply
    assert _status(svc, "r-health") == "approved"


# ── a search that FAILS inside the forget path is never "nothing saved" (review of a097f581e) ──────────────────────────────────────

def _search_breaks(svc, monkeypatch):
    def boom(*_a, **_k):
        raise RuntimeError("vector index unreadable")

    monkeypatch.setattr(svc, "_semantic_search", boom)


def test_a_failed_recall_search_is_never_nothing_saved_and_erases_nothing(svc, monkeypatch):
    _seed(svc, "r-aside", PIP_ASIDE, dist=NEAR)     # names no Marlo: only the read-back stands between it and "nothing saved"
    _search_breaks(svc, monkeypatch)
    reply = _say(ASK)
    assert not reply.startswith(NOTHING) and reply.startswith(forget_topic.RECALL_UNREADABLE), reply
    assert _status(svc, "r-aside") == "approved"


def test_the_swallowing_search_is_the_control_it_would_have_said_nothing_saved(svc, monkeypatch):
    _seed(svc, "r-aside", PIP_ASIDE, dist=NEAR)
    _search_breaks(svc, monkeypatch)
    real = svc.search

    async def swallowing(*a, strict=False, **k):       # the default every other caller keeps: a failure reads as no hits
        return await real(*a, **k)

    monkeypatch.setattr(svc, "search", swallowing)
    assert _say(ASK).startswith(NOTHING)


def test_other_callers_keep_the_swallowing_search(svc, monkeypatch):
    _search_breaks(svc, monkeypatch)
    assert asyncio.run(svc.search("anything", user_id=A, limit=6)) == []
    with pytest.raises(RuntimeError):
        asyncio.run(svc.search("anything", user_id=A, limit=6, strict=True))


# ── the exact match went: its reworded siblings go too (word match only) ──────────────────────────────────────────────────────────

EXACT = "Marlo's savings are kept in a glass jar"
PIP = "Pip is saving up for a bike"


def test_an_exact_row_and_its_reworded_sibling_both_go(svc):
    _seed(svc, "r-exact", EXACT)
    _seed(svc, "r-save", SAVE)
    _seed(svc, "r-job", JOB)
    _seed(svc, "r-pip", PIP)
    reply = _say(ASK)
    assert reply.startswith("Okay — I've forgotten 2 things about Marlo's savings."), reply
    assert _status(svc, "r-exact") == "archived" and _status(svc, "r-save") == "archived"
    assert _status(svc, "r-job") == "approved" and _status(svc, "r-pip") == "approved"     # one shared word only: kept
    assert "kayak" not in _packet() and "glass jar" not in _packet()


def test_an_unfinished_sibling_pass_claims_only_the_exact_row(svc, monkeypatch):
    _seed(svc, "r-exact", EXACT)
    _seed(svc, "r-save", SAVE)

    async def down(*_a, **_k):
        raise memory_service.MemoryServiceError("store down")

    monkeypatch.setattr(svc, "list_all_by_status_strict", down)
    reply = _say(ASK)
    assert reply.startswith("Okay — I've forgotten 1 thing about Marlo's savings.") and forget_topic.UNTIL_FINISHED in reply, reply
    assert _status(svc, "r-exact") == "archived" and _status(svc, "r-save") == "approved"


def test_a_true_name_with_a_similarly_worded_row_is_mains_forget_exactly(svc, monkeypatch):
    _seed(svc, "r-exact", EXACT)
    _seed(svc, "r-marla", "Marla is saving up for a kayak")
    calls = []

    async def spy(*a, **k):
        calls.append(a[2])
        return forget_topic.Result()

    monkeypatch.setattr(forget_topic, "forget", spy)
    reply = _say("forget everything about Marlo")
    assert reply.startswith("Okay — I've forgotten 1 thing about Marlo."), reply
    assert calls == [] and _status(svc, "r-marla") == "approved" and _status(svc, "r-exact") == "archived"


# ── the nearest hit is the nearest by DISTANCE, not the first of the search's blended order (review of 2e6ee4004) ──────────────────

def test_the_nearest_owned_hit_by_distance_qualifies_even_when_ranked_second(svc):
    # the search's order blends in confidence and use: the far, hot, confident row comes FIRST
    _seed(svc, "r-job", JOB, dist=0.90, confidence=0.95, access_count=5000)
    _seed(svc, "r-aside", ASIDE, dist=0.75, confidence=0.3)          # under SIM_BEST only: it qualifies as the nearest
    hits = asyncio.run(svc.search("Marlo's savings", user_id=A, limit=6))
    assert [h.id for h in hits][:2] == ["r-job", "r-aside"], [h.id for h in hits]     # blended order differs from distance order
    import recall_gate

    first_ranked_rule = [h for i, h in enumerate(hits) if h.score <= recall_gate.SIM_NEAR or (i == 0 and h.score <= recall_gate.SIM_BEST)]
    assert first_ranked_rule == []          # control: the old first-ranked rule served nothing here -> it would have said "nothing saved"
    reply = _say(ASK)
    assert reply.startswith(forget_topic.CLOSE_REPLY), reply
    assert _status(svc, "r-aside") == "approved"


# ── the sibling sweep can never run for a TRUE name ───────────────────────────────────────────────────────────────────────────────

MARLOS = "The Marlos next door keep a kayak on the roof"        # a topic sweep of "Marlo" would take it ("marlos" -> "marlo")


def test_a_true_name_never_sweeps_a_word_sharing_row(svc):
    _seed(svc, "r-exact", EXACT)
    _seed(svc, "r-marlos", MARLOS)
    reply = _say("forget everything about Marlo")
    assert reply.startswith("Okay — I've forgotten 1 thing about Marlo."), reply      # main's reply, main's single row
    assert _status(svc, "r-exact") == "archived" and _status(svc, "r-marlos") == "approved"


def test_the_sweep_would_take_that_row_which_is_the_control(svc):
    _seed(svc, "r-marlos", MARLOS)
    n, tail = asyncio.run(forget_topic.forget_siblings(A, "Marlo"))
    assert n == 1 and tail == "" and _status(svc, "r-marlos") == "archived"


# ── an ALREADY-forgotten row is never read back or hinted at (Codex review of 4070975b1) ────────────────────────────────────────────

LEDGER_SALT = "unit-test-reworded-ledger-salt-0123456789"      # synthetic, >= 16 chars
LEFT = "Quillon is putting money aside for a kayak"              # names Quillon, forgotten EARLIER; left behind (an archive failed)
LEFT_PRIVATE = "Quillon has a heart condition and sees a cardiologist"


def _forgot_quillon_earlier(monkeypatch):
    monkeypatch.setenv(memory_forgotten.SALT_ENV, LEDGER_SALT)
    asyncio.run(memory_forgotten.add(A, "Quillon"))


def test_a_ledger_forgotten_near_row_is_never_quoted_and_the_reply_is_mains(svc, monkeypatch):
    _forgot_quillon_earlier(monkeypatch)
    _seed(svc, "r-left", LEFT, dist=NEAR)
    reply = _say(ASK)
    assert reply.startswith(NOTHING), reply                       # main's reply here (measured on main's code: the same)
    assert "Quillon" not in reply and "kayak" not in reply
    assert _status(svc, "r-left") == "approved"


def test_a_ledger_forgotten_private_row_does_not_even_trigger_the_close_sentence(svc, monkeypatch):
    _forgot_quillon_earlier(monkeypatch)
    _seed(svc, "r-left-private", LEFT_PRIVATE, dist=NEAR, memory_type="health")
    reply = _say(ASK)
    assert reply.startswith(NOTHING) and "close to it" not in reply, reply


def test_a_forgotten_row_beside_a_live_one_the_live_one_alone_decides(svc, monkeypatch):
    _forgot_quillon_earlier(monkeypatch)
    _seed(svc, "r-left", LEFT, dist=0.30)
    _seed(svc, "r-aside", ASIDE, dist=NEAR)
    reply = _say(ASK)
    assert reply.startswith(forget_topic.CLOSE_REPLY) and "Quillon" not in reply, reply


def test_a_not_forgotten_near_row_gives_the_close_sentence_which_is_the_control(svc, monkeypatch):
    monkeypatch.setenv(memory_forgotten.SALT_ENV, LEDGER_SALT)        # the ledger is on, but nothing about Quillon was forgotten
    _seed(svc, "r-left", LEFT, dist=NEAR)
    reply = _say(ASK)
    assert reply.startswith(forget_topic.CLOSE_REPLY) and "Quillon" not in reply, reply


def test_a_typed_topic_of_only_stop_words_still_asks_recall(svc):
    """The typed topic forget has no stop-word shortcut: an empty topic finds nothing and recall is asked like any other."""
    _seed(svc, "r-aside", ASIDE, dist=NEAR)
    assert asyncio.run(forget_topic.execute(A, "all of the things")).startswith(forget_topic.CLOSE_REPLY)
    svc._col.dist["r-aside"] = FAR                     # control: nothing near -> the topic forget's own "nothing saved"
    assert asyncio.run(forget_topic.execute(A, "all of the things")).startswith("I couldn't find anything saved about that")
