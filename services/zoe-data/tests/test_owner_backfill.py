"""The one-time owner backfill (``zoe_agent.backfill_owner_user_id``): a wing-only row (no ``user_id`` key) gets ``user_id`` = its
wing, so the member's own-row lookup (``provenance_answers._own_row`` -> ``list_own_rows_strict``, ``user_id`` only) reaches it and
"forget it" can reject it. Nothing else is touched. Temp store only (an in-memory Chroma stand-in in a temp data directory),
invented ids.

The stand-in's ``update`` follows Chroma 1.5.9's rule for an update's metadata (``rust/segment/src/sqlite_metadata.rs``,
``Operation::Update`` -> ``write_metadata``): each given key is written, a key given as None is deleted, every key NOT given is
left as it was; the document is untouched when none is given.
"""
from __future__ import annotations

import logging
import os
import stat

import pytest

import memory_provenance as mp
import provenance_answers as pa
import zoe_agent
from test_provenance_answers import NOW, OTHER, ROW_SISTER, SAY_SISTER, UID, _clean, put, run, svc  # noqa: F401 - fixtures

pytestmark = pytest.mark.ci_safe


@pytest.fixture
def store(svc, tmp_path):  # noqa: F811 - the imported fixture
    """The svc's collection with Chroma's update-merge rule and paging, plus a temp data directory."""
    col = svc._col

    def update(*, ids, metadatas=None, documents=None, **_kw):
        for i, m in zip(ids, metadatas or [None] * len(ids)):
            doc, meta = col.rows[i]
            meta = dict(meta)
            for k, v in (m or {}).items():
                if v is None:
                    meta.pop(k, None)
                else:
                    meta[k] = v
            col.rows[i] = (doc, meta)
    real_get = col.get

    def get(*, ids=None, where=None, include=None, limit=None, offset=None, **kw):
        out = real_get(ids=ids, where=where, include=include, **kw)
        lo = offset or 0
        hi = None if limit is None else lo + limit
        return {k: v[lo:hi] for k, v in out.items()}
    col.update, col.get = update, get
    return col, str(tmp_path / "palace")


def _wing_only(svc, *, wing=UID, text=ROW_SISTER):  # noqa: F811
    ref = put(svc, text, excerpt=SAY_SISTER)
    meta = svc._col.rows[ref.id][1]
    del meta["user_id"]
    meta["wing"] = wing
    return ref


def _explained(row_id):
    return mp.Explained(seq=1, row_id=row_id, ts=NOW, text=ROW_SISTER, quote="", turn_id="")


def test_a_wing_only_row_is_missed_by_the_strict_lookup_until_the_backfill_and_forgettable_after(svc, store):  # noqa: F811
    col, data = store
    ref = _wing_only(svc)
    # control: the strict user_id-only lookup (steady state) does not reach a row the backfill has not given a user_id
    assert run(pa.forget_it(UID, _explained(ref.id), svc=svc)) == pa.FORGET_NOT_FOUND_REPLY
    assert col.rows[ref.id][1]["status"] == "approved"
    assert zoe_agent.backfill_owner_user_id(data_dir=data, col=col) == 1
    assert col.rows[ref.id][1]["user_id"] == UID and col.rows[ref.id][1]["wing"] == UID
    reply = run(pa.forget_it(UID, _explained(ref.id), svc=svc))
    assert reply.startswith("Done - I forgot"), reply
    assert col.rows[ref.id][1]["status"] == "rejected"


def test_only_the_user_id_key_is_added_and_every_other_row_is_byte_identical(svc, store):  # noqa: F811
    col, data = store
    target = _wing_only(svc)
    owned = put(svc, "User keeps bees on the roof", excerpt="I keep bees on the roof")
    other = put(svc, "User sails on weekends", user=OTHER, excerpt="I sail on weekends")
    col.rows[other.id][1]["wing"] = UID                          # another member's row carrying this member's wing
    empty_owner = put(svc, "User grows basil", excerpt="I grow basil")
    col.rows[empty_owner.id][1]["user_id"] = ""                  # a user_id KEY, empty: never a target
    shared = _wing_only(svc, wing="zoe", text="User likes the old radio")
    blank = _wing_only(svc, wing="  ", text="User owns a red kite")
    before = {rid: (doc, dict(meta)) for rid, (doc, meta) in col.rows.items()}
    assert zoe_agent.backfill_owner_user_id(data_dir=data, col=col) == 1
    for rid in (owned.id, other.id, empty_owner.id, shared.id, blank.id):
        assert col.rows[rid] == before[rid], rid
    doc, meta = col.rows[target.id]
    assert doc == before[target.id][0]
    assert meta == {**before[target.id][1], "user_id": UID}


def test_the_ids_file_holds_ids_only_with_mode_0600_and_the_log_holds_a_count_only(svc, store, caplog):  # noqa: F811
    col, data = store
    a, b = _wing_only(svc), _wing_only(svc, text="User walks the dog at six")
    with caplog.at_level(logging.INFO, logger=zoe_agent.logger.name):
        assert zoe_agent.backfill_owner_user_id(data_dir=data, col=col) == 2
    path = os.path.join(data, zoe_agent._OWNER_BACKFILL_IDS)
    assert sorted(open(path).read().split()) == sorted([a.id, b.id])
    assert stat.S_IMODE(os.stat(path).st_mode) == 0o600
    logged = " ".join(r.getMessage() for r in caplog.records)
    assert "2" in logged and a.id not in logged and UID not in logged and "dog" not in logged


def test_a_second_run_is_a_no_op(svc, store):  # noqa: F811
    col, data = store
    _wing_only(svc)
    assert zoe_agent.backfill_owner_user_id(data_dir=data, col=col) == 1
    late = _wing_only(svc, text="User paints on Sundays")      # appears after the marker: the step does not run again
    snapshot = {rid: (doc, dict(meta)) for rid, (doc, meta) in col.rows.items()}
    calls = []
    col.get = lambda **kw: calls.append(kw)
    assert zoe_agent.backfill_owner_user_id(data_dir=data, col=col) == 0
    assert calls == [] and {rid: (d, dict(m)) for rid, (d, m) in col.rows.items()} == snapshot
    assert "user_id" not in snapshot[late.id][1]


def test_a_failure_part_way_writes_no_marker_and_the_next_start_finishes(svc, store, monkeypatch):  # noqa: F811
    col, data = store
    monkeypatch.setattr(zoe_agent, "_OWNER_BACKFILL_PAGE", 1)  # one row per update: the second one fails
    first, second = _wing_only(svc), _wing_only(svc, text="User swims at the pool")
    real_update = col.update
    n = []

    def flaky(**kw):
        n.append(1)
        if len(n) == 2:
            raise RuntimeError("store hiccup")
        return real_update(**kw)
    col.update = flaky
    assert zoe_agent.backfill_owner_user_id(data_dir=data, col=col) is None
    assert not os.path.exists(os.path.join(data, zoe_agent._OWNER_BACKFILL_DONE))
    col.update = real_update
    assert zoe_agent.backfill_owner_user_id(data_dir=data, col=col) == 1      # the row already done is no longer a target
    assert os.path.exists(os.path.join(data, zoe_agent._OWNER_BACKFILL_DONE))
    assert col.rows[first.id][1]["user_id"] == UID and col.rows[second.id][1]["user_id"] == UID


# ── the same step against the REAL Chroma library (skipped where chromadb is not installed, e.g. CI's interpreter) ─────────

def test_the_backfill_on_a_real_chroma_store_adds_only_user_id(tmp_path):
    """A throwaway ``PersistentClient`` in a temp directory (never the live store), the installed chromadb: only the wing-only row
    gains ``user_id``; its document and other keys are unchanged; every other row is byte-identical; a second run is a no-op."""
    chromadb = pytest.importorskip("chromadb")
    client = chromadb.PersistentClient(path=str(tmp_path / "chroma"),
                                       settings=chromadb.Settings(anonymized_telemetry=False, allow_reset=True))
    col = client.get_or_create_collection("demo_drawers", embedding_function=None)
    rows = {
        "demo-wing-only": ("User keeps a demo kayak", {"wing": "demo-member", "status": "approved", "room": "hobbies"}),
        "demo-owned": ("User reads demo novels", {"user_id": "demo-member", "wing": "demo-member", "status": "approved",
                                                  "room": "books"}),
        "demo-shared": ("User liked the demo radio", {"wing": "zoe", "status": "approved", "room": "media"}),
    }
    col.add(ids=list(rows), documents=[d for d, _m in rows.values()], metadatas=[m for _d, m in rows.values()],
            embeddings=[[0.1, 0.2, 0.3]] * len(rows))

    def snapshot():
        got = col.get(ids=list(rows), include=["documents", "metadatas", "embeddings"])
        return {rid: (doc, dict(meta), [float(x) for x in emb])
                for rid, doc, meta, emb in zip(got["ids"], got["documents"], got["metadatas"], got["embeddings"])}
    before = snapshot()
    data = str(tmp_path / "palace")
    assert zoe_agent.backfill_owner_user_id(data_dir=data, col=col) == 1
    after = snapshot()
    doc, meta, emb = after["demo-wing-only"]
    assert doc == before["demo-wing-only"][0] and emb == before["demo-wing-only"][2]
    assert meta == {**before["demo-wing-only"][1], "user_id": "demo-member"}
    assert after["demo-owned"] == before["demo-owned"] and after["demo-shared"] == before["demo-shared"]
    assert open(os.path.join(data, zoe_agent._OWNER_BACKFILL_IDS)).read().split() == ["demo-wing-only"]
    # a second run: the marker stops it, nothing changes; and with the marker removed the row is no longer a target
    assert zoe_agent.backfill_owner_user_id(data_dir=data, col=col) == 0
    os.remove(os.path.join(data, zoe_agent._OWNER_BACKFILL_DONE))
    assert zoe_agent.backfill_owner_user_id(data_dir=data, col=col) == 0
    assert snapshot() == after


def test_a_row_still_unmigrated_after_the_pass_writes_no_marker(svc, store):  # noqa: F811
    """Offset paging is not a snapshot: when the confirming scan still finds a target, no marker (the next start runs again)."""
    col, data = store
    _wing_only(svc)
    col.update = lambda **_kw: None                                       # an update that silently did not land
    assert zoe_agent.backfill_owner_user_id(data_dir=data, col=col) is None
    assert not os.path.exists(os.path.join(data, zoe_agent._OWNER_BACKFILL_DONE))


# ── the start-up chain (``main._owner_backfill_chain``): v1's gate, then v2, whatever v1 said ──────────────────────────────

def _chain(gate, backfill):
    import main

    return run(main._owner_backfill_chain(gate=gate, backfill=backfill))


@pytest.fixture
def fresh_chain(monkeypatch):
    import main

    monkeypatch.setitem(main._OWNER_CHAIN, "v1_ran", False)
    return main


def test_v1_failing_does_not_block_v2(fresh_chain, svc, store):  # noqa: F811
    col, data = store
    ref = _wing_only(svc)

    async def v1_raises(report=None):
        raise RuntimeError("v1 store hiccup")

    async def v1_false(report=None):
        return False
    for gate in (v1_raises, v1_false):
        calls = []
        assert _chain(gate, lambda force=False: calls.append(force) or zoe_agent.backfill_owner_user_id(
            data_dir=data, col=col, force=force)) is True
        assert calls == [False]
    assert col.rows[ref.id][1]["user_id"] == UID
    assert run(pa.forget_it(UID, _explained(ref.id), svc=svc)).startswith("Done - I forgot")   # strict and available


def test_a_later_v1_run_forces_a_v2_pass_despite_its_old_marker(fresh_chain, svc, store):  # noqa: F811
    col, data = store
    assert zoe_agent.backfill_owner_user_id(data_dir=data, col=col) == 0          # an earlier start: v2's marker exists
    assert os.path.exists(os.path.join(data, zoe_agent._OWNER_BACKFILL_DONE))
    moved = _wing_only(svc, wing="zoe")                                             # a legacy row v1 has not re-tagged yet

    async def v1_runs_now(report=None):
        for _doc, meta in col.rows.values():                                       # v1: wing "zoe" -> the member, wing only
            if meta.get("wing") == "zoe":
                meta["wing"] = UID
        report["ran"] = True
        return True
    forces = []
    assert _chain(v1_runs_now, lambda force=False: forces.append(force) or zoe_agent.backfill_owner_user_id(
        data_dir=data, col=col, force=force)) is True
    assert forces == [True] and col.rows[moved.id][1]["user_id"] == UID
    ev = run(pa.evidence_for_row(UID, moved.id, svc=svc))
    assert not ev.refusal, ev


def test_a_failed_forced_pass_keeps_forcing_until_one_completes(fresh_chain, svc, store):  # noqa: F811
    col, data = store

    async def v1_runs_now(report=None):
        report["ran"] = True
        return True

    async def v1_already(report=None):
        return True
    forces = []
    assert _chain(v1_runs_now, lambda force=False: forces.append(force) or None) is False      # v2 failed
    assert _chain(v1_already, lambda force=False: forces.append(force) or 0) is True           # the retry still forces
    assert _chain(v1_already, lambda force=False: forces.append(force) or 0) is True           # then back to normal
    assert forces == [True, True, False]
