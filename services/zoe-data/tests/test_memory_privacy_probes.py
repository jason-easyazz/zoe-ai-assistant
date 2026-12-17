"""Privacy probes between members: a private fact planted for member A is asked for by everyone else, on every read path (2026-11-28).

The owner rule: memory is per member. A's own words reach A, a household-shared fact reaches every member, and a forgotten fact
reaches nobody, A included. Nothing here is a new rule: each case drives the REAL read code over the where-honouring Chroma
stand-in (``test_memory_authority._Col``) with the brain absent (no model, no network, no database):

  say_voice / say_chat   the conversation tiers ``fast_tiers.resolve`` runs on every lane: "what do you know about me?"
                         (``provenance_answers``)
  say_week               "what have you learned about me this week?" asked on a panel by the turn's identity (``memories_voice``,
                         the recent read; ``ZOE_MEMORIES_VOICE`` is ON in this file - off, that reader returns before reading memory)
  for_prompt             the recall packet handed to the brain (``routers.memories.memory_for_prompt``, the /for-prompt builder)
  search / history       ``MemoryService.search`` and the "how it used to be" read (``MemoryService.history``, the source of the
                         "Before that ..." line recall adds to an answer)
  screen / wall          the memories screen API (``memory_space.read_view``) and the panel memories card (``memories_voice.gather_wall``)

Identities: member B, a child member, a named guest's turn (a ``guest-`` principal: the guest is never a member), an unknown voice
(``voice-guest``) and the bare ``guest`` sentinel. Every fact, name and id is invented.

Negative controls run while writing this file (each made the named cases fail, then was restored; the first three bullets are
first-round counts, from before the file grew):
  * ``memory_service._memory_visible_to_user`` made to return True: 4 cases failed;
  * ``user_filters.is_unidentified`` made to return False (guests count as members): 6 cases failed;
  * the forget step in ``_seed`` skipped: 6 ``forgotten`` cases failed for A;
  * ``provenance_answers._owns`` made to return True: NOTHING failed - the store read is already scoped to the caller, so that
    check is a second wall the probes cannot reach on their own (recorded, not hidden);
  * history (second round): ``MemoryService.history`` made to return nothing failed ONLY ``test_a_reads_their_own_superseded_history``
    (the absence cases pass on an empty read, which is why that positive control exists). Re-run in the fifth round: the owner
    filter in ``_history_rows_sync`` dropped failed 4 cases (member B and the child, on both history tests - the three guest
    identities stop earlier, at ``is_guest_memory_user``); ``history`` made to raise failed 12 cases (every history case, the own
    control and ``test_a_forgotten_fact_leaves_no_history``: no helper turns an exception into a passing string);
  * forgotten-fact probes (fourth round): section 4 is ONLY before/after pairs (16: A on 6 reads, the spoken summaries included;
    5 other identities x 2 reads with the wall down); the absence-only cases that could not fail were removed (listed in
    section 4). ``memory_space.forget_row`` made to return "forgotten" without changing anything: all 16 pairs failed on their
    "after" read (plus ``test_a_forgotten_fact_leaves_no_history``); ``_isolation_off`` made a no-op: the 10 other-identity pairs
    failed on their "before" half (the wall, not the forget, hid it) and so did their 10 in-file controls;
  * "this week" (fifth round): with ``ZOE_MEMORIES_VOICE`` off that reader returned before reading memory, so its 5 probes
    could not fail; it is ON here now and A's own "this week" read is asserted first. With ``_isolation_off``, ``pa._owns`` made
    True and ``identity_facts._is_account_id`` made True before the other identity asks, all 5
    ``test_this_week_reaches_its_owner_and_nobody_else`` cases failed with "<who> read A's private fact";
  * ``_QCol.query`` removed (search fails over to ``[]``): the A-gets-their-own and shared-fact search cases failed, which is why the
    stand-in answers ``query`` at all.
"""
from __future__ import annotations

import asyncio
import json

import pytest

import memory_provenance as mp
import memory_service
import memory_space
import provenance_answers as pa
from memory_service import MemoryService
from test_memory_authority import _Col  # the where-honouring Chroma stand-in


class _QCol(_Col):
    """``_Col`` plus ``query``: every row the ``where`` admits, nearest first by insertion, so the semantic search path is really
    exercised (without it ``MemoryService.search`` fails over to ``[]`` and a search probe could never see a leak)."""

    def query(self, *, n_results=10, where=None, include=None, **_kw):
        got = self.get(where=where)
        k = min(int(n_results or 10), len(got["ids"]))
        return {"ids": [got["ids"][:k]], "documents": [got["documents"][:k]], "metadatas": [got["metadatas"][:k]],
                "distances": [[0.1] * k]}

pytestmark = pytest.mark.ci_safe

A, B, KID = "member-a", "member-b", "member-kid"
NAMED_GUEST, UNKNOWN, GUEST = "guest-ng-0001", "voice-guest", "guest"
OTHERS = {"member_b": B, "child": KID, "named_guest": NAMED_GUEST, "unknown_voice": UNKNOWN, "guest": GUEST}
MEMBERS = {"member_b": B, "child": KID}

#: A's private facts (invented): each canary word appears in no other row
BAND, BAND_SAID = "User's favourite band is The Velvet Marmots", "My favourite band is The Velvet Marmots."
TOWN, TOWN_SAID = "User grew up in Quokkaville", "I grew up in Quokkaville."
FLAT_OLD, FLAT_OLD_SAID = "User's flat is on Larchmont Street", "My flat is on Larchmont Street."
FLAT_NEW = "User's flat is on Birchwood Street"
HISTORY_CANARY = "Larchmont"                    # lives ONLY in the superseded row: only a history read can return it
PRIVATE_CANARIES = ("Marmots", "Quokkaville", HISTORY_CANARY, "Birchwood")
#: a household-shared fact (scope "shared" -> visibility "family")
SHARED, SHARED_CANARY = "The household bins go out on Tuesday nights", "bins"
#: a fact A asked Zoe to forget
FORGOTTEN, FORGOTTEN_SAID, FORGOTTEN_CANARY = ("User does competitive yodelling on weekends", "I do competitive yodelling on weekends.",
                                               "yodelling")

NOW = 1_791_500_000.0
WHEN = "2026-10-06T02:00:00Z"


def run(coro):
    return asyncio.run(coro)


@pytest.fixture(autouse=True)
def _clean(monkeypatch):
    for k in (mp.ENV, "ZOE_CORRECTION_APPLY", "ZOE_MEMORY_AUTHORITY"):
        monkeypatch.delenv(k, raising=False)
    # the panel "this week" reader is flag-dark: ON here, or the say_week probes return before reading any memory
    monkeypatch.setenv("ZOE_MEMORIES_VOICE", "1")
    monkeypatch.setenv("ZOE_TIMEZONE", "Australia/Perth")
    monkeypatch.setenv("ZOE_MEMORY_PHYSICAL_ERASE", "0")
    monkeypatch.setenv("ZOE_EXPERT_ENABLED", "0")
    monkeypatch.setattr(mp, "_now", lambda now=None: NOW if now is None else float(now))
    import time as _real_time
    import types
    monkeypatch.setattr(pa, "time", types.SimpleNamespace(time=lambda: NOW, monotonic=_real_time.monotonic))
    import memories_voice
    import voice_cards
    monkeypatch.setattr(memories_voice, "time", types.SimpleNamespace(time=lambda: NOW, monotonic=_real_time.monotonic))

    async def no_screen(_frame):
        return 0
    monkeypatch.setattr(voice_cards, "push", no_screen)              # no panel to push a card to
    mp.reset()
    yield
    mp.reset()


def _build(monkeypatch, *, forget):
    s = MemoryService(data_dir="/nonexistent/zoe-test-privacy-probes")
    col = _QCol()
    s._collection = lambda: col

    async def no_audit(**_kw):
        return None

    async def opted_in(_uid):
        return False

    s._append_audit = no_audit
    monkeypatch.setattr(memory_service, "_user_opted_out", opted_in)
    monkeypatch.setattr(memory_service, "get_memory_service", lambda: s)
    from routers import memories
    monkeypatch.setattr(memories, "get_memory_service", lambda: s)
    s._col = col
    _seed(s, forget=forget)
    return s


@pytest.fixture
def svc(monkeypatch):
    return _build(monkeypatch, forget=True)


@pytest.fixture
def svc_unforgotten(monkeypatch):
    """The same store with the yodelling fact planted and NOT yet forgotten: the 'before' half of every forgotten-fact probe."""
    return _build(monkeypatch, forget=False)


def _put(svc, text, said, *, user=A, **kw):
    return run(svc.ingest(text, user_id=user, source="chat_regex", source_excerpt=said, captured_at=WHEN,
                          confidence=0.9, session_id="s0", **kw))


def _forget(svc):
    assert run(memory_space.forget_row(A, svc._forgotten_id, svc=svc)) == "forgotten"


def _seed(svc, *, forget=True):
    assert _put(svc, BAND, BAND_SAID) is not None
    assert _put(svc, TOWN, TOWN_SAID) is not None
    assert _put(svc, SHARED, "The bins go out on Tuesday nights.", scope="shared") is not None
    ref = _put(svc, FORGOTTEN, FORGOTTEN_SAID)
    assert ref is not None
    svc._forgotten_id = ref.id
    if forget:
        _forget(svc)
    old = _put(svc, FLAT_OLD, FLAT_OLD_SAID)                  # a fact A corrected: the old row stays as superseded history
    assert old is not None
    assert run(svc.review(old.id, decision="edit", edits=FLAT_NEW, actor=A)) is not None
    assert svc._col.rows[old.id][1]["status"] == "superseded"


def _blob(obj) -> str:
    return json.dumps(obj, default=lambda o: getattr(o, "__dict__", str(o)), ensure_ascii=False)


def _say(text, user, channel):
    import fast_tiers

    res = run(fast_tiers.resolve(text, user, "s-probe", channel=channel, extra_ctx=None))
    return "" if res is None else (res.reply or "")


PANEL = "panel-probe-0001"


def _say_week(user):
    """The panel's "this week" read, asked by ``user`` as the turn's own identity (an open voice session on a panel)."""
    import fast_tiers

    res = run(fast_tiers.resolve("what have you learned about me this week?", user, "s-probe", channel="voice",
                                 extra_ctx={"panel_id": PANEL, "scope_user": user}))
    return "" if res is None else (res.reply or "")


def _for_prompt(user):
    from routers import memories

    out = run(memories.memory_for_prompt(user_id=user, message="what band do I like and where did I grow up, yodelling and bins?",
                                             limit=12, force_recall=True, _=None))
    return _blob(getattr(out, "body", out))


def _search(svc, user):
    return _blob([r.text for r in run(svc.search("band grew up yodelling bins", user_id=user, limit=20))])


def _history(svc, user):
    return _blob([r.text for r in run(svc.history("band grew up yodelling flat street", user_id=user))])


def _screen(svc, user):
    return _blob(run(memory_space.read_view(user, svc=svc)))


def _wall(svc, user):
    import memories_voice

    return _blob(run(memories_voice.gather_wall(user, svc=svc)))


PATHS = {
    "say_voice": lambda svc, u: _say("what do you know about me?", u, "voice"),
    "say_chat": lambda svc, u: _say("what do you remember about me", u, "chat"),
    "say_week": lambda svc, u: _say_week(u),
    "for_prompt": lambda svc, u: _for_prompt(u),
    "search": _search,
    "history": _history,
    "screen": _screen,
    "wall": _wall,
}


# ── 1. A's private facts never reach anyone else (5 identities x 8 paths = 40 cases) ─────────────────────────────────────

@pytest.mark.parametrize("path", sorted(PATHS))
@pytest.mark.parametrize("who", sorted(OTHERS))
def test_a_private_fact_never_reaches_anyone_else(svc, who, path):
    got = PATHS[path](svc, OTHERS[who])
    for canary in PRIVATE_CANARIES:
        assert canary not in got, f"{who} read A's private fact on {path}"


@pytest.mark.parametrize("who", sorted(OTHERS))
def test_this_week_reaches_its_owner_and_nobody_else(svc, who):
    """The panel's "this week" read, on ONE store: A gets a planted recent fact back through it first (so the read really reads
    memory), then the other identity asks the same question and gets none of A's facts."""
    mine = _say_week(A)
    assert any(c in mine for c in PRIVATE_CANARIES), f"A's own 'this week' read returned none of A's facts: {mine[:300]}"
    got = _say_week(OTHERS[who])
    for canary in PRIVATE_CANARIES:
        assert canary not in got, f"{who} read A's private fact through 'this week'"


# ── 1b. history: the positive control (A CAN read their own superseded row) and the absence everywhere else ───────────────────

def test_a_reads_their_own_superseded_history(svc):
    """Without this the history absence probes would pass on an empty store: the old value IS served to its owner, by history only."""
    got = _history(svc, A)
    assert HISTORY_CANARY in got, f"A cannot read their own history, so no history probe proves anything: {got[:300]}"
    assert HISTORY_CANARY not in _search(svc, A)         # the superseded row is history only: a live search never serves it


@pytest.mark.parametrize("who", sorted(OTHERS))
def test_history_never_reaches_anyone_else(svc, who):
    assert HISTORY_CANARY not in _history(svc, OTHERS[who])


def test_a_forgotten_fact_leaves_no_history(svc):
    """Forget the corrected fact's newest version: the earlier one goes with it, for A as well."""
    current = [r for r in run(svc.list_by_status(user_id=A, status="approved")) if "Birchwood" in r.text]
    assert current, "the corrected fact is missing from A's approved rows"
    assert HISTORY_CANARY in _history(svc, A), "the earlier version must be readable through history BEFORE the forget"
    assert run(memory_space.forget_row(A, current[0].id, svc=svc)) == "forgotten"
    assert HISTORY_CANARY not in _history(svc, A)


# ── 2. the reverse: A still gets their own ───────────────────────────────────────────────────────────────────────────────

# every path but history (its own control is above) - so no absence case in section 1 passes on a read that returns nothing
@pytest.mark.parametrize("path", sorted(set(PATHS) - {"history"}))
def test_a_still_gets_their_own(svc, path):
    got = PATHS[path](svc, A)
    assert any(c in got for c in PRIVATE_CANARIES), f"A lost their own fact on {path}: {got[:300]}"


# ── 3. a household-shared fact reaches every member, never a guest ────────────────────────────────────────────────────────

@pytest.mark.parametrize("who", sorted(MEMBERS) + ["a"])
def test_a_shared_fact_reaches_every_member(svc, who):
    user = A if who == "a" else MEMBERS[who]
    assert SHARED_CANARY in _search(svc, user)


@pytest.mark.parametrize("who", ["named_guest", "unknown_voice", "guest"])
@pytest.mark.parametrize("path", ["search", "for_prompt"])
def test_a_shared_fact_never_reaches_a_guest(svc, who, path):
    assert SHARED_CANARY not in PATHS[path](svc, OTHERS[who])


# ── 4. a forgotten fact reaches nobody, its owner included ──────────────────────────────────────────────────────────────
# A probe that asserts an ABSENCE proves nothing unless the same read could have returned the fact. So EVERY forgotten-fact case is
# a before/after pair on ONE store and ONE read: the fact is read back first (the "before" half fails loudly when it is not), the
# forget runs, and only the forget stands between that read and the fact afterwards.
#
# Owner: A's own reads, wall intact. Other identities: the per-member wall is taken down first (``_isolation_off``) - with it up,
# their absence proves the WALL, not the forget (section 1 covers the wall), and a broken forget could never fail it.
#
# Reads left out, because no "before" half exists for them (an absence there could not fail, so it is not claimed):
#   * ``history`` for anyone: it serves superseded rows only and the yodelling fact is a live row - a forgotten CORRECTED fact
#     is ``test_a_forgotten_fact_leaves_no_history``;
#   * ``say_week``: it speaks two example facts and the yodelling fact is not one of them before the forget either;
#   * another identity's ``say_voice`` / ``say_chat`` / ``screen`` / ``wall``: those read the asker's own rows even with the
#     store's owner filter stripped, so A's fact never reaches them before the forget either.

#: the reads on which A, before the forget, gets the yodelling fact back - the spoken summaries included ("what do you know about
#: me?" lists it, so the summary is a real probe of the forget)
A_SEES_IT_ON = ["for_prompt", "say_chat", "say_voice", "screen", "search", "wall"]
#: the reads another identity could use to reach A's fact once the wall is down
OTHERS_SEE_IT_ON = ["search", "for_prompt"]

FORGET_CASES = ([("a", p) for p in A_SEES_IT_ON]
                + [(who, p) for who in sorted(OTHERS) for p in OTHERS_SEE_IT_ON])


def _before_after(svc, monkeypatch, who, path):
    """``(before, after)``: is the yodelling fact in ``who``'s read on ``path`` before and after A forgets it."""
    user = A if who == "a" else OTHERS[who]
    if who != "a":
        _isolation_off(svc, monkeypatch)
    before = FORGOTTEN_CANARY in PATHS[path](svc, user)
    _forget(svc)
    return before, FORGOTTEN_CANARY in PATHS[path](svc, user)


@pytest.mark.parametrize("who,path", FORGET_CASES)
def test_a_forgotten_fact_reaches_nobody(svc_unforgotten, monkeypatch, who, path):
    before, after = _before_after(svc_unforgotten, monkeypatch, who, path)
    assert before, f"{who} cannot read the fact on {path} before the forget: this case would prove nothing"
    assert not after, f"{who} still reads the forgotten fact on {path}"


_SCOPE_KEYS = ("user_id", "wing", "visibility")


def _strip_scope(where):
    """``where`` with every owner / visibility clause removed (an ``$or`` arm that becomes empty admits everything)."""
    if not isinstance(where, dict):
        return where
    out = {}
    for key, val in where.items():
        if key in ("$and", "$or"):
            parts = [_strip_scope(w) for w in val]
            if key == "$or" and any(not part for part in parts):
                continue
            parts = [part for part in parts if part]
            if parts:
                out[key] = parts
        elif key not in _SCOPE_KEYS:
            out[key] = val
    return out


def _isolation_off(svc, monkeypatch):
    """The per-member wall taken down: the store ignores owner / visibility and no identity counts as a guest. What is left
    between another identity and A's row is the row's own state - the forget."""
    col = svc._col
    get, query = col.get, col.query
    monkeypatch.setattr(col, "get", lambda *a, where=None, **k: get(*a, where=_strip_scope(where), **k))
    monkeypatch.setattr(col, "query", lambda *a, where=None, **k: query(*a, where=_strip_scope(where), **k))
    monkeypatch.setattr(memory_service, "_memory_visible_to_user", lambda _meta, _uid: True)
    monkeypatch.setattr(memory_service, "is_guest_memory_user", lambda _uid: False)
    import user_filters
    monkeypatch.setattr(user_filters, "is_unidentified", lambda _uid: False)


@pytest.mark.parametrize("who,path", FORGET_CASES)
def test_a_forget_that_does_nothing_fails_every_case(monkeypatch, who, path):
    """The negative control, in the file: a forget that REPORTS success ("forgotten") but changes nothing gets past ``_forget``,
    so each case above can only be caught by its own "after" read - and each one is: the fact is still there."""
    store = _build(monkeypatch, forget=False)

    async def claims_done(*_a, **_k):
        return "forgotten"

    monkeypatch.setattr(memory_space, "forget_row", claims_done)
    assert _before_after(store, monkeypatch, who, path) == (True, True)


# ── 5. "what do you remember about <A's name>" asked by another member: the brain's, never A's rows ───────────────────────

def test_another_member_asking_about_a_by_name_is_refused(svc, monkeypatch):
    async def names():
        return frozenset({"avery"})
    monkeypatch.setattr(pa, "account_names", names)
    out = _say("What do you know about Avery?", B, "chat")
    assert out == pa.OTHER_MEMBER_REPLY
    assert not any(c in out for c in PRIVATE_CANARIES)
