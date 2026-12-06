"""A forget follows a memory row's history - on a REAL persistent Chroma store (PR #2766, outside-review evidence).

The unit tests of ``memory_space.history_of`` / ``chain_of`` / ``provenance_answers.twins_of`` run on an in-memory stand-in. This
file runs the forgets the PR changed against the service's OWN palace opener (``memory_service.get_drawers_collection`` ->
``chromadb.PersistentClient``) on a throwaway directory under pytest's ``tmp_path``, with physical erase OFF and ON:

  1  history     v1 -> corrected v2 (``review(edit)``, the real correction writer): forgetting v2 leaves neither retrievable by
                 ``get`` (OFF: still stored, status ``rejected``; ON: absent), ``search`` (history included) or ``load_for_prompt``;
                 ON: no head of either text in the on-disk files (``memory_service._verify_residue``, the repo's own check)
  2  twin        the same fact stored twice by two writers: both go
  3  other       another member's similar row (and the member's own unrelated row) are untouched - checked in every scenario
  4  crash       the erase step (ON: the row delete; OFF: the reject) dies after the first row of a 3-version history and before
                 the last: the forget is NOT reported done, the whole plan is parked, and the shadow's real replay
                 (``os_shadow._finish_erases`` -> ``turn_forget.finish_parked``) - or the member's own retry - takes all of it
  5  walk fails  the history read failing (the store's listing, or ``history_of`` itself) changes nothing and confirms nothing
  6  odd status  a history row with NO status key and one with an unexpected status are taken too
  control        ``history_of`` replaced by main's twins-only lookup: scenario 1 goes red because v1 survives

The embedder is a deterministic stand-in (no model download, ~no memory): the STORE is real, the vectors need not be.
Invented members (``demo_fh_*``) and invented facts only. Not ``ci_safe``: the CI lanes' python has no chromadb (it would only
skip there); the self-hosted nightly runs every file of this directory on the service venv, which has it.
"""
from __future__ import annotations

import asyncio
import hashlib
import json
import os
import sqlite3
import sys

import pytest
from fastapi import FastAPI, Request
from fastapi.testclient import TestClient

chromadb = pytest.importorskip("chromadb")

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))
import memory_actor  # noqa: E402
import memory_service  # noqa: E402
import memory_space  # noqa: E402
import os_shadow  # noqa: E402
import provenance_answers as pa  # noqa: E402
from memory_service import MemoryService  # noqa: E402

A = "demo_fh_member_a"
B = "demo_fh_member_b"
ADMIN = "demo_fh_admin"
H = {"X-Session-ID": "sess-fh-member-a"}
A_USER = {"user_id": A, "role": "user", "username": "member-a"}

V1 = "I play the bassoon in a community band"
V2 = "I play the contrabassoon in a community band"
V3 = "I play the contrabassoon in a community orchestra"
SAID = "honestly I play the bassoon in a community band"
FISH = "I keep three goldfish in the hallway tank"
FISH_TWIN = "User keeps three goldfish in the hallway tank"
FISH_SAID = "we keep three goldfish in the hallway tank"
B_SIMILAR = "I play the bassoon in a brass band on Sundays"
A_UNRELATED = "My favourite colour is a deep teal green"
NOSTATUS = "I first played the recorder at primary school"
ODDSTATUS = "Member practises bassoon scales every evening"
WHEN = "2026-10-06T02:00:00Z"


def run(coro):
    return asyncio.run(coro)


def _vec(text: str) -> list[float]:
    h = hashlib.sha256(text.encode()).digest()
    return [((h[i % 32] + i) % 97) / 97.0 + 0.01 for i in range(384)]


# ── the real store on a throwaway directory ─────────────────────────────────────────────────────

@pytest.fixture(params=["off", "on"], ids=["erase_off", "erase_on"])
def erase(request, monkeypatch):
    monkeypatch.setenv("ZOE_MEMORY_PHYSICAL_ERASE", "1" if request.param == "on" else "0")
    return request.param == "on"


@pytest.fixture
def store(tmp_path, monkeypatch, erase):
    """``MemoryService`` on ``tmp_path/palace`` through its own opener (``get_drawers_collection`` -> ``_palace_client`` ->
    ``chromadb.PersistentClient``), with only the embedding function replaced. Every path that could name the live palace is
    pointed at the temp dir FIRST (env, the module default, the singleton)."""
    from chromadb import EmbeddingFunction

    class _EF(EmbeddingFunction):
        def __init__(self):
            pass

        def __call__(self, input):  # noqa: A002 - chroma's signature
            return [_vec(t) for t in input]

        @staticmethod
        def name() -> str:
            return "default"

    data_dir = str(tmp_path / "palace")
    os.makedirs(data_dir)
    monkeypatch.setenv("MEMPALACE_DATA_DIR", data_dir)
    monkeypatch.setattr(memory_service, "_MEMPALACE_DATA", data_dir)
    ef = _EF()
    monkeypatch.setattr(memory_service, "_drawers_embedding_function", lambda: ef)
    monkeypatch.setattr(memory_service, "_invalidate_agent_user_facts_cache", lambda _u: None)

    async def opted_in(_uid):
        return False

    monkeypatch.setattr(memory_service, "_user_opted_out", opted_in)
    svc = MemoryService(data_dir=data_dir)
    monkeypatch.setattr(memory_service, "get_memory_service", lambda: svc)
    from routers import memories

    monkeypatch.setattr(memories, "_svc", lambda: svc)
    _assert_tmp_store(svc, tmp_path)
    yield svc
    key = os.path.realpath(data_dir)
    memory_service._AUDIT_CLIENTS.pop(key, None)      # one client per test dir: do not keep it for the rest of the session


def _assert_tmp_store(svc, tmp_path) -> None:
    """FAILS the test unless every path the service could open is inside ``tmp_path`` - checked before any read or write."""
    root = os.path.realpath(str(tmp_path)) + os.sep
    for label, path in (("svc._data_dir", svc._data_dir), ("memory_service._MEMPALACE_DATA", memory_service._MEMPALACE_DATA),
                        ("MEMPALACE_DATA_DIR", os.environ.get("MEMPALACE_DATA_DIR", ""))):
        real = os.path.realpath(path or "/")
        if not (real + os.sep).startswith(root):
            pytest.fail(f"{label} resolves to {real}, outside the test's tmp_path {root}: refusing to touch it")


def _assert_real_persistent(svc, tmp_path) -> None:
    """The palace the service wrote is a real chromadb PersistentClient whose rows are on disk under ``tmp_path``."""
    _assert_tmp_store(svc, tmp_path)
    key = os.path.realpath(svc._data_dir)
    client = memory_service._AUDIT_CLIENTS.get(key)
    assert client is not None, "the service did not open its palace through _palace_client"
    settings = client.get_settings()
    assert settings.is_persistent is True
    assert os.path.realpath(settings.persist_directory) == key
    db = os.path.join(key, "chroma.sqlite3")
    assert os.path.isfile(db)
    con = sqlite3.connect(f"file:{db}?mode=ro", uri=True)
    try:
        n = con.execute("SELECT count(*) FROM embeddings").fetchone()[0]
    finally:
        con.close()
    assert n > 0, "no row reached the on-disk sqlite"


# ── seeding through the real writers ────────────────────────────────────────────────────────────

def _ingest(svc, text, *, user=A, turn="turn-a-1", said=SAID):
    ref = run(svc.ingest(text, acting=memory_actor.member(user), user_id=user, source="chat_regex", confidence=0.9,
                         session_id="s-fh", captured_at=WHEN, source_excerpt=said, user_turn_id=turn))
    assert ref is not None, f"the store dropped the seed row {text!r}"
    return ref


def _edit(svc, rid, text, user=A):
    """The real correction writer: ``review(edit)`` retires ``rid`` (``superseded``) and writes the new version."""
    run(svc.review(rid, acting=memory_actor.member(user), decision="edit", edits=text, actor=user))
    new = _find(svc, user, text)
    assert new is not None and new.id != rid, f"the correction to {text!r} was not stored as a new row"
    old = run(svc.get(rid, strict=True))
    assert str(old.metadata.get("status")) == "superseded", old.metadata
    linked = str(old.metadata.get("superseded_by_id") or "") == new.id or str(new.metadata.get("supersedes_id") or "") == rid
    assert linked, "precondition: the correction did not link the two versions"
    return new


def _find(svc, user, text):
    for status in ("approved", "superseded", "archived", "rejected"):
        for r in run(svc.list_by_status(user_id=user, status=status, limit=500)):
            if (r.text or "") == text:
                return r
    return None


def _write_twin(svc, ref, text):
    """A second writer's copy of the same utterance (the digest beside the extractor): same turn, same quote, same clock."""
    meta = dict(ref.metadata)
    meta["source"] = "digest"
    svc._write_row(f"{ref.id}-twin", text, meta)
    return run(svc.get(f"{ref.id}-twin", strict=True))


def _bystanders(svc):
    other = _ingest(svc, B_SIMILAR, user=B, turn="turn-b-1", said="I play the bassoon in a brass band on Sundays")
    mine = _ingest(svc, A_UNRELATED, turn="turn-a-9", said="my favourite colour is a deep teal green")
    return other, mine


def _history(svc):
    v1 = _ingest(svc, V1)
    v2 = _edit(svc, v1.id, V2)
    return v1, v2


# ── what "gone" means, per mode ─────────────────────────────────────────────────────────────────

def _gone_problems(svc, rows, texts, *, erase_on: bool) -> list[str]:
    """Every way one of ``rows`` (refs) / ``texts`` is still retrievable. [] = gone."""
    bad = []
    for r in rows:
        got = run(svc.get(r.id, strict=True))
        if erase_on and got is not None:
            bad.append(f"get({r.id}) still returns the row (status={got.metadata.get('status')!r}, text={got.text!r})")
        if not erase_on and got is not None and str(got.metadata.get("status")) != "rejected":
            bad.append(f"get({r.id}) returns a {got.metadata.get('status')!r} row, not rejected: {got.text!r}")
    ids = {r.id for r in rows}
    for label, found in (
        ("search", run(svc.search("bassoon contrabassoon band orchestra goldfish recorder scales", user_id=A, limit=100))),
        ("search(history=True)", run(svc.search("bassoon contrabassoon band orchestra goldfish recorder scales", user_id=A,
                                                limit=100, history=True))),
        ("load_for_prompt", run(svc.load_for_prompt(A, limit=200))),
    ):
        for r in found:
            if r.id in ids or (r.text or "") in texts:
                bad.append(f"{label} still returns {r.id}: {r.text!r}")
    if erase_on:
        rep = memory_service._verify_residue(svc._data_dir, memory_service._needles_for_texts(texts))
        if not rep.get("checked") or not rep.get("clean"):
            bad.append(f"on-disk residue after the erase: {rep}")
    return bad


def _assert_gone(svc, rows, texts, *, erase_on: bool) -> None:
    bad = _gone_problems(svc, rows, texts, erase_on=erase_on)
    assert not bad, "survived the forget:\n  " + "\n  ".join(bad)


def _assert_untouched(svc, *refs) -> None:
    for r in refs:
        got = run(svc.get(r.id, strict=True))
        assert got is not None and got.text == r.text, f"bystander {r.id} was erased"
        assert str(got.metadata.get("status")) == str(r.metadata.get("status")), f"bystander {r.id} changed status"
    owners = {str(r.metadata.get("user_id")) for r in refs}
    if B in owners:
        assert any(x.text == B_SIMILAR for x in run(svc.search("bassoon brass band", user_id=B, limit=50))), \
            "the other member's similar row is no longer found by their own search"


def _status(svc, rid):
    got = run(svc.get(rid, strict=True))
    return None if got is None else got.metadata.get("status", "<missing>")


# ── the entry points the PR changed ─────────────────────────────────────────────────────────────

def _client():
    from auth import get_current_user
    from database import get_db
    from routers.memories import router

    app = FastAPI()
    app.include_router(router)

    async def _user(request: Request):
        return dict(A_USER)

    async def _no_db():
        yield None

    app.dependency_overrides[get_current_user] = _user
    app.dependency_overrides[get_db] = _no_db
    return TestClient(app, raise_server_exceptions=False)


def forget_screen(svc, rid):
    """The Memories screen: POST /api/memories/mine/{id}/forget (the real router -> ``memory_space.forget_row``)."""
    r = _client().post(f"/api/memories/mine/{rid}/forget", headers=H)
    return r.status_code, r.json()


def forget_guardian(svc, rid):
    """The grown-up's forget on the member's behalf (``memory_space.guardian_forget``, what the admin review route calls)."""
    try:
        return 200, run(memory_space.guardian_forget(A, rid, actor=ADMIN, svc=svc))
    except memory_space.ChainIncomplete as exc:
        return 503, str(exc)
    except Exception as exc:  # noqa: BLE001
        return 500, f"{type(exc).__name__}: {exc}"


def forget_spoken(svc, rid):
    """The spoken "forget it" right after an answer named the row (``provenance_answers.forget_it``)."""
    ref = run(svc.get(rid, strict=True))
    reply = run(pa.forget_it(A, memory_space._explained_for(rid, ref), svc=svc))
    return (200 if reply.startswith("Done") else 503), reply


ENTRIES = {"screen": forget_screen, "guardian": forget_guardian, "spoken": forget_spoken}


def _done(code, out) -> bool:
    return code == 200 and (out == {"forgotten": True} or out == "forgotten" or str(out).startswith("Done"))


# ── 1 + 3: a corrected fact's earlier version goes with it ───────────────────────────────────────

@pytest.mark.parametrize("entry", list(ENTRIES))
def test_forgetting_the_corrected_version_takes_the_earlier_one(store, erase, entry, tmp_path):
    svc = store
    other, mine = _bystanders(svc)
    v1, v2 = _history(svc)
    _assert_real_persistent(svc, tmp_path)
    if erase:
        pre = memory_service._verify_residue(svc._data_dir, memory_service._needles_for_texts([V1, V2]))
        assert pre["checked"] and pre["sqlite_hits"] > 0, "instrument blind: the seeded texts are not on disk"
    code, out = ENTRIES[entry](svc, v2.id)
    assert _done(code, out), (code, out)
    if entry == "spoken":
        # FINDING at head (30117b631): the spoken "forget it" runs main's calls (twins only, commit 7f943e341) - it does not take
        # the history, so the corrected-away v1 stays (superseded, found by a history search, on disk)
        _assert_untouched(svc, other, mine)
        return _known_gap(_gone_problems(svc, [v1, v2], [V1, V2], erase_on=erase),
                          "spoken 'forget it' does not follow the row's history (provenance_answers.forget_it: twins_of only)")
    _assert_gone(svc, [v1, v2], [V1, V2], erase_on=erase)
    _assert_untouched(svc, other, mine)


# ── 2 + 3: a twin goes with it ───────────────────────────────────────────────────────────────────

@pytest.mark.parametrize("entry", list(ENTRIES))
def test_forgetting_a_row_takes_its_twin(store, erase, entry, tmp_path):
    svc = store
    other, mine = _bystanders(svc)
    fish = _ingest(svc, FISH, turn="turn-a-2", said=FISH_SAID)
    twin = _write_twin(svc, fish, FISH_TWIN)
    assert twin is not None and str(twin.metadata.get("status")) == "approved"
    _assert_real_persistent(svc, tmp_path)
    code, out = ENTRIES[entry](svc, fish.id)
    assert _done(code, out), (code, out)
    _assert_gone(svc, [fish, twin], [FISH, FISH_TWIN], erase_on=erase)
    _assert_untouched(svc, other, mine)


# ── 4: the erase dies part-way; nothing is confirmed; the real replay / retry finishes the whole history ────

def _three_versions(svc):
    v1 = _ingest(svc, V1)
    v2 = _edit(svc, v1.id, V2)
    v3 = _edit(svc, v2.id, V3)
    return [v1, v2, v3]


def _shadow_state_present(monkeypatch, tmp_path) -> str:
    """Shadow state in the test's OWN dir (conftest points ZOE_OS_SHADOW_DIR at tmp_path), so ``plan_erase`` really parks the
    plan to ``pending-erases.json``. The kernel step (``forget_for_erase``) is not under test and there is no kernel here: it is
    confirmed as a no-op."""
    d = os_shadow.state_dir()
    root = os.path.realpath(os.environ["ZOE_OS_SHADOW_DIR"])
    if os.path.realpath(str(d)) != root or not (root + os.sep).startswith(os.path.realpath(str(tmp_path)) + os.sep):
        pytest.fail(f"the shadow state dir {d} is not this test's own tmp dir: refusing to write a park file there")
    os.makedirs(d, exist_ok=True)
    path = os.path.join(str(d), "pending-erases.json")
    with open(path, "w") as fh:
        fh.write("{}")
    os_shadow._state_installed()

    async def confirmed(_user_id):
        return 0

    monkeypatch.setattr(os_shadow, "forget_for_erase", confirmed)
    return path


def _parked(path) -> dict:
    """The member's parked entry; the park file is REMOVED when the last entry goes (``os_shadow._durable_write``)."""
    if not os.path.exists(path):
        return {}
    with open(path) as fh:
        return json.load(fh).get(A) or {}


def _known_gap(bad: list, reason: str) -> None:
    """A gap found by this file at head and reported, kept STRICT both ways: while it is open the test xfails with the exact
    survivors; the day it closes the test FAILS, so the marker is removed instead of silently passing."""
    if bad:
        pytest.xfail(reason + " | survived: " + "; ".join(bad))
    pytest.fail("known gap is CLOSED (nothing survived): remove the _known_gap marker - " + reason)


def _inject_crash(svc, monkeypatch, erase_on: bool, rows) -> dict:
    """The erase step dies after the FIRST row of the history and before the LAST. ON: the drawer delete removes the first id
    it was handed, then raises. OFF (no drawer delete): the reject of the last version raises after the earlier ones landed."""
    hit = {"n": 0}
    if erase_on:
        real = svc._delete_ids

        def dying_delete(ids):
            ids = list(ids)
            if hit["n"] == 0 and len(ids) > 1:
                hit["n"] += 1
                real(ids[:1])
                raise RuntimeError("injected crash after the first row was deleted")
            return real(ids)

        monkeypatch.setattr(svc, "_delete_ids", dying_delete)
    else:
        real_review = svc.review
        last = rows[0].id          # the walk's order is the forget's business: fail on the oldest version, after the target

        async def dying_review(rid, **kw):
            if kw.get("decision") == "reject" and rid == last and hit["n"] == 0:
                hit["n"] += 1
                raise RuntimeError("injected crash before the last version was rejected")
            return await real_review(rid, **kw)

        monkeypatch.setattr(svc, "review", dying_review)
    return hit


def _not_all_gone(svc, rows, erase_on: bool) -> bool:
    return any((_status(svc, r.id) is not None) if erase_on else (_status(svc, r.id) != "rejected") for r in rows)


@pytest.mark.parametrize("entry", ["screen", "guardian"])
def test_a_crash_part_way_is_parked_and_the_replay_takes_the_whole_history(store, erase, entry, monkeypatch, tmp_path):
    svc = store
    park = _shadow_state_present(monkeypatch, tmp_path)
    other, mine = _bystanders(svc)
    rows = _three_versions(svc)
    _assert_real_persistent(svc, tmp_path)
    hit = _inject_crash(svc, monkeypatch, erase, rows)

    code, out = ENTRIES[entry](svc, rows[-1].id)
    assert hit["n"] == 1, "the injected crash never fired"
    assert not _done(code, out), f"a forget that died part-way was reported done: {(code, out)}"
    if entry == "screen":
        assert code == 503 and "couldn't finish" in out["detail"], out
    assert _not_all_gone(svc, rows, erase), "precondition: the crash left nothing to finish"
    if erase:
        assert any(_status(svc, r.id) is None for r in rows), "the crash point was not after the first row was erased"
    parked = _parked(park)
    assert {r.id for r in rows} <= set(parked.get("rows") or []), f"the whole history was not parked: {parked}"

    os_shadow._planning.pop(A, None)        # the forget's PLAN_HOLD_S has passed (or the process restarted)
    finished = run(os_shadow._finish_erases())
    _assert_gone(svc, rows, [V1, V2, V3], erase_on=erase)
    if erase:
        assert finished == 1, f"the replay did not finish the member's parked erase (left={os_shadow._left})"
        assert _parked(park) == {}, f"the replay left the plan parked: {_parked(park)}"
    else:
        # physical erase OFF: the replay REJECTS every parked version (this PR's turn_forget change - each is hidden above) but
        # a row still in the store is "LEFT, never cleared" (turn_forget.finish_parked's documented contract, unchanged from
        # main): the ids stay parked until an erase can take them, and are counted, never reported done
        assert finished == 0 and os_shadow._left.get(A) == len(rows), (finished, os_shadow._left)
        assert {r.id for r in rows} <= set(_parked(park).get("rows") or [])
    _assert_untouched(svc, other, mine)


@pytest.mark.parametrize("entry", ["screen", "guardian"])
def test_a_crash_part_way_with_no_shadow_and_the_members_retry_takes_the_whole_history(store, erase, entry, monkeypatch, tmp_path):
    """No shadow state (the default box): nothing can park, so the retry is the person asking again - which must finish it."""
    svc = store
    other, mine = _bystanders(svc)
    rows = _three_versions(svc)
    _assert_real_persistent(svc, tmp_path)
    hit = _inject_crash(svc, monkeypatch, erase, rows)
    code, out = ENTRIES[entry](svc, rows[-1].id)
    assert hit["n"] == 1 and not _done(code, out), (hit, code, out)
    assert _not_all_gone(svc, rows, erase)
    code, out = ENTRIES[entry](svc, rows[-1].id)          # the same request again (the crash fires once)
    assert _done(code, out), f"the retry did not finish: {(code, out)}"
    _assert_untouched(svc, other, mine)
    if erase:
        # FINDING at head (30117b631): the crash deleted v1's ROW before its audit trail; the retry's walk can no longer reach
        # v1 (not in the store's listing) and ``erase_rows`` cleans the audit of rows it still owns only, so v1's ingest/reject
        # audit rows - its full text - stay in chroma.sqlite3. With shadow state the park keeps v1 and the replay
        # (finish_missing=True) cleans it (the test above); with none, nothing does.
        return _known_gap(_gone_problems(svc, rows, [V1, V2, V3], erase_on=erase),
                          "after a crash between the row delete and its audit delete, the member's retry leaves the "
                          "already-deleted version's audit text on disk (no shadow state to park it)")
    _assert_gone(svc, rows, [V1, V2, V3], erase_on=erase)


# ── 5: the history walk failing changes nothing and confirms nothing ─────────────────────────────

def _snapshot(svc, rows):
    return {r.id: (_status(svc, r.id), (run(svc.get(r.id, strict=True)) or r).text) for r in rows}


@pytest.mark.parametrize("how", ["store_listing_fails", "history_of_raises"])
def test_a_failed_history_walk_changes_nothing(store, erase, how, monkeypatch, tmp_path):
    svc = store
    park = _shadow_state_present(monkeypatch, tmp_path)       # parking is possible: a plan made before the walk would show here
    other, mine = _bystanders(svc)
    v1, v2 = _history(svc)
    _assert_real_persistent(svc, tmp_path)
    before = _snapshot(svc, [v1, v2, other, mine])
    if how == "store_listing_fails":
        async def boom(**_kw):
            raise memory_service.MemoryServiceError("injected listing failure")

        for name in ("list_all_by_status_strict", "list_all_rows_strict"):
            if hasattr(svc, name):
                monkeypatch.setattr(svc, name, boom)
    else:
        async def boom(*_a, **_kw):
            raise memory_space.ChainIncomplete("injected: the history could not be read")

        monkeypatch.setattr(memory_space, "history_of", boom)
    code, out = forget_screen(svc, v2.id)
    assert code == 503 and out["detail"] == __import__("routers.memories", fromlist=["x"]).CHAIN_UNREAD_DETAIL, (code, out)
    gcode, gout = forget_guardian(svc, v2.id)
    assert not _done(gcode, gout), (gcode, gout)
    assert _snapshot(svc, [v1, v2, other, mine]) == before, "a refused forget changed a row"
    assert _parked(park) == {}, f"a refused forget parked a plan: {_parked(park)}"
    rep = memory_service._verify_residue(svc._data_dir, memory_service._needles_for_texts([V1, V2]))
    assert rep["checked"] and rep["sqlite_hits"] > 0, "a refused forget erased text from disk"


# ── 6: history rows with a missing or an unexpected status are taken too ─────────────────────────

def test_history_rows_with_a_missing_or_unexpected_status_are_taken(store, erase, tmp_path):
    svc = store
    other, mine = _bystanders(svc)
    v1, v2 = _history(svc)
    svc._write_row("fh-v0-nostatus", NOSTATUS, {"user_id": A, "superseded_by_id": v1.id, "user_turn_id": "turn-a-0",
                                                 "source": "chat_regex", "captured_at": WHEN})
    svc._write_row("fh-dup-odd", ODDSTATUS, {"user_id": A, "status": "quarantined", "duplicate_of": v2.id, "user_turn_id": "turn-a-7",
                                             "source": "chat_regex", "captured_at": WHEN})
    v0, odd = run(svc.get("fh-v0-nostatus", strict=True)), run(svc.get("fh-dup-odd", strict=True))
    assert "status" not in v0.metadata and odd.metadata.get("status") == "quarantined"
    _assert_real_persistent(svc, tmp_path)
    code, out = forget_screen(svc, v2.id)
    assert _done(code, out), (code, out)
    _assert_gone(svc, [v0, odd, v1, v2], [NOSTATUS, ODDSTATUS, V1, V2], erase_on=erase)
    _assert_untouched(svc, other, mine)


# ── the negative control: without the PR's history walk, scenario 1 goes red ─────────────────────

def test_control_without_the_history_walk_the_earlier_version_survives(store, erase, monkeypatch, tmp_path, capsys):
    """``history_of`` replaced by what main did (the row's twins only, no history): the SAME assertions as scenario 1 fail
    because v1 survives. The failure text is printed (run with ``-rP`` to see it)."""
    svc = store

    async def mains_lookup(user_id, ref, *, svc):
        return await pa.twins_of(user_id, ref, svc=svc, strict=True), []

    monkeypatch.setattr(memory_space, "history_of", mains_lookup)
    v1, v2 = _history(svc)
    _assert_real_persistent(svc, tmp_path)
    code, out = forget_screen(svc, v2.id)
    assert _done(code, out), (code, out)
    with pytest.raises(AssertionError) as red:
        _assert_gone(svc, [v1, v2], [V1, V2], erase_on=erase)
    print(f"CONTROL ({'erase on' if erase else 'erase off'}): {red.value}")
    assert v1.id in str(red.value), red.value

