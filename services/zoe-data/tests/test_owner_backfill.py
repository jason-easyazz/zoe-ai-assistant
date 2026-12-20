"""The one-time owner backfill (``zoe_agent.backfill_owner_user_id``): a wing-only row (no ``user_id`` key) gets ``user_id`` = its
wing, so the member's own-row lookup (``provenance_answers._own_row`` -> ``get_own_row_strict``, ``user_id`` only) reaches it and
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
            if i not in col.rows:        # Chroma: an update of an id that no longer exists is skipped (update_record -> None)
                continue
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
    data = str(tmp_path / "palace")
    _old_v1_flag(data)
    return col, data


def _old_v1_flag(data):
    """v1's done-flag as an earlier start left it (v1 ran long ago), beside where v2's marker goes."""
    os.makedirs(data, exist_ok=True)
    path = os.path.join(data, ".migration_v1_done")
    with open(path, "w") as fh:
        fh.write("migrated 0 records\n")
    os.utime(path, (1_000_000_000, 1_000_000_000))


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
    col.rows[empty_owner.id][1]["user_id"] = ""                  # a blank owner, but on the shared "zoe" wing: never a target
    col.rows[empty_owner.id][1]["wing"] = "zoe"
    shared = _wing_only(svc, wing="zoe", text="User likes the old radio")
    blank = _wing_only(svc, wing="  ", text="User owns a red kite")
    before = {rid: (doc, dict(meta)) for rid, (doc, meta) in col.rows.items()}
    assert zoe_agent.backfill_owner_user_id(data_dir=data, col=col) == 1
    for rid in (owned.id, other.id, empty_owner.id, shared.id, blank.id):
        assert col.rows[rid] == before[rid], rid
    doc, meta = col.rows[target.id]
    assert doc == before[target.id][0]
    assert meta == {**before[target.id][1], "user_id": UID}


def _old_targets(metas_by_id: list) -> list:
    """The predicate before the fix (only a MISSING ``user_id`` key): the negative control."""
    return [(rid, m["wing"]) for rid, m in metas_by_id
            if isinstance(m, dict) and "user_id" not in m and isinstance(m.get("wing"), str) and m["wing"].strip()
            and m["wing"].strip().lower() != "zoe"]


@pytest.mark.parametrize("blank", ["", "  "])
def test_a_blank_user_id_row_on_the_members_wing_is_missed_until_the_backfill_and_forgettable_after(svc, store, blank):  # noqa: F811
    """On main, ownership and ``review()`` fall back to ``wing`` when ``user_id`` is blank, so such a row is forgettable there. The
    strict lookup matches ``user_id`` only, so the backfill must give it ``user_id`` = its wing (and change nothing else)."""
    col, data = store
    ref = put(svc, ROW_SISTER, excerpt=SAY_SISTER)
    col.rows[ref.id][1].update(user_id=blank, wing=UID)
    real = put(svc, "User rides a demo tandem", excerpt="I ride a demo tandem")       # a real user_id: byte-identical after
    col.rows[real.id][1]["wing"] = OTHER
    shared = put(svc, "User liked the demo jukebox", excerpt="I liked the demo jukebox")
    col.rows[shared.id][1].update(user_id=blank, wing="zoe")                         # blank owner on the shared wing: untouched
    metas = [(rid, dict(m)) for rid, (_d, m) in col.rows.items()]
    assert ref.id not in [rid for rid, _w in _old_targets(metas)]                     # negative control: the old predicate misses it
    assert zoe_agent.owner_backfill_targets(metas) == [(ref.id, UID, None)]
    if blank == "":     # exactly "": the owner read's blank-owner arm reaches it even before the backfill
        assert run(svc.get_own_row_strict(ref.id, user_id=UID)).id == ref.id
    else:               # whitespace-only: only the backfill makes it reachable
        assert run(pa.forget_it(UID, _explained(ref.id), svc=svc)) == pa.FORGET_NOT_FOUND_REPLY
    assert col.rows[ref.id][1]["status"] == "approved"
    before = {rid: (doc, dict(meta)) for rid, (doc, meta) in col.rows.items()}
    assert zoe_agent.backfill_owner_user_id(data_dir=data, col=col) == 1
    doc, meta = col.rows[ref.id]
    assert doc == before[ref.id][0] and meta == {**before[ref.id][1], "user_id": UID}
    assert col.rows[real.id] == before[real.id] and col.rows[shared.id] == before[shared.id]
    reply = run(pa.forget_it(UID, _explained(ref.id), svc=svc))
    assert reply.startswith("Done - I forgot"), reply
    assert col.rows[ref.id][1]["status"] == "rejected"


def test_a_row_forgotten_or_rejected_between_the_scan_and_the_update_is_not_resurrected_or_reopened(svc, store):  # noqa: F811
    """The race inside v2: its scan picks two wing-only rows; before its update one is ERASED and the other REJECTED by a
    forget. The update must not bring the erased row back, and the rejected row keeps its status and words (the only key the
    update may add is ``user_id`` = its own wing)."""
    col, data = store
    erased, rejected = _wing_only(svc), _wing_only(svc, text="User grows demo tomatoes")
    rejected_before = (col.rows[rejected.id][0], dict(col.rows[rejected.id][1]))
    real_get = col.get
    raced = []

    def get(**kw):
        out = real_get(**kw)
        if not raced and kw.get("ids") is None:                          # right after v2's first scan: the forget lands
            raced.append(1)
            del col.rows[erased.id]
            col.rows[rejected.id][1]["status"] = "rejected"
        return out
    col.get = get
    assert zoe_agent.backfill_owner_user_id(data_dir=data, col=col) == 2
    assert erased.id not in col.rows                                     # not resurrected
    doc, meta = col.rows[rejected.id]
    assert meta["status"] == "rejected" and doc == rejected_before[0]
    assert meta == {**rejected_before[1], "status": "rejected", "user_id": UID}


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
    _old_v1_flag(data)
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

def _chain(backfill):
    """The chain, then what the single-flight runner (``memory_service.start_owner_backfill``) does with its result."""
    import main
    import memory_service

    done = run(main._owner_backfill_chain(backfill=backfill))
    memory_service.mark_owner_backfill_done(done)
    return done


@pytest.fixture
def fresh_chain(monkeypatch):
    import main

    monkeypatch.setitem(main._OWNER_CHAIN, "v1_ran", False)
    monkeypatch.setattr(main, "_known_member_ids", _members)     # the users table's ids (invented): no DB in this lane
    return main


async def _members():
    return [UID, OTHER]


def _start(main, report, monkeypatch):
    """What ``_run_mempalace_startup`` does after v1 with the provenance answers ON."""
    monkeypatch.setenv("ZOE_MEMORY_PROVENANCE_ANSWERS", "1")
    started = []
    assert main._start_owner_backfill(report, start=lambda: started.append(1)) is True
    return started


def test_v1_failing_or_false_does_not_block_v2(fresh_chain, svc, store, monkeypatch):  # noqa: F811
    """v1 is awaited by the lifespan (as main); whatever it returned, v2 is registered and started, unforced."""
    col, data = store
    ref = _wing_only(svc)
    assert _start(fresh_chain, {}, monkeypatch) == [1]                  # v1 raised or returned False: no "ran" in its report
    calls = []
    assert _chain(lambda force=False, member_ids=None: calls.append(force) or zoe_agent.backfill_owner_user_id(
        data_dir=data, col=col, force=force, member_ids=member_ids)) is True
    assert calls == [False] and col.rows[ref.id][1]["user_id"] == UID
    assert run(pa.forget_it(UID, _explained(ref.id), svc=svc)).startswith("Done - I forgot")   # strict and available


def _spy_startup(main, monkeypatch, flag):
    """Run ``main._run_mempalace_startup`` with the gate and the v2 start replaced by recorders; returns (gate calls, v2 starts,
    flag reads, modules newly imported)."""
    import sys

    monkeypatch.setenv("ZOE_MEMORY_PROVENANCE_ANSWERS", flag)
    gates, starts, reads = [], [], []

    async def gate(*a, **kw):
        gates.append((a, kw))
        return True
    real_env_bool = main.env_bool

    def env_bool(*a, **kw):
        reads.append(a)
        return real_env_bool(*a, **kw)
    monkeypatch.setattr(main, "_run_mempalace_migration_gate", gate)
    monkeypatch.setattr(main, "_start_owner_backfill", lambda *a, **kw: starts.append(a) or True)
    monkeypatch.setattr(main, "env_bool", env_bool)
    before = set(sys.modules)
    run(main._run_mempalace_startup())
    return gates, starts, reads, set(sys.modules) - before


def test_with_the_provenance_answers_off_start_up_is_mains_v1_call_exactly(fresh_chain, monkeypatch):
    """OFF: one lone flag read, the v2 runner REGISTERED but nothing started (no task), then ``_run_mempalace_migration_gate()``
    with NO arguments (main's call: no report, so no marker removal and no deferral), nothing imported."""
    import memory_service

    monkeypatch.setattr(memory_service, "_OWNER_BACKFILL_RUNNER", None)
    monkeypatch.setattr(memory_service, "_OWNER_BACKFILL_TASK", None)
    gates, starts, reads, imported = _spy_startup(fresh_chain, monkeypatch, "0")
    assert gates == [((), {})] and starts == [] and imported == set()
    assert reads == [("ZOE_MEMORY_PROVENANCE_ANSWERS", True)]
    assert memory_service._OWNER_BACKFILL_RUNNER is fresh_chain._owner_backfill_chain
    assert memory_service._OWNER_BACKFILL_TASK is None and fresh_chain._OWNER_CHAIN["v1_ran"] is False


def test_flag_off_at_start_then_on_later_the_first_lookup_starts_the_backfill(fresh_chain, svc, store, monkeypatch):  # noqa: F811
    """Started with the provenance answers OFF, turned on later in the same process: the first missed lookup starts the
    registered backfill and a wing-only row becomes reachable (no permanent store-down)."""
    import memory_service

    col, data = store
    ref = _wing_only(svc)
    monkeypatch.setattr(memory_service, "_OWNER_BACKFILL_RUNNER", None)
    monkeypatch.setattr(memory_service, "_OWNER_BACKFILL_TASK", None)
    monkeypatch.setattr(memory_service, "_OWNER_BACKFILL_FAILED_AT", None)
    monkeypatch.setattr(memory_service, "_OWNER_BACKFILL_DONE", False)
    _spy_startup(fresh_chain, monkeypatch, "0")
    real = zoe_agent.backfill_owner_user_id
    monkeypatch.setattr(zoe_agent, "backfill_owner_user_id",
                        lambda force=False, member_ids=None: real(data_dir=data, col=col, force=force, member_ids=member_ids))
    monkeypatch.setenv("ZOE_MEMORY_PROVENANCE_ANSWERS", "1")
    reply = run(pa.forget_it(UID, _explained(ref.id), svc=svc))
    assert reply.startswith("Done - I forgot"), reply
    assert col.rows[ref.id][1]["user_id"] == UID and memory_service.owner_backfill_done() is True


def test_with_the_provenance_answers_off_an_error_in_v1_reaches_the_lifespan_handler_as_on_main(fresh_chain, monkeypatch):
    monkeypatch.setenv("ZOE_MEMORY_PROVENANCE_ANSWERS", "0")

    async def gate(*a, **kw):
        raise RuntimeError("db down")
    monkeypatch.setattr(fresh_chain, "_run_mempalace_migration_gate", gate)
    monkeypatch.setattr(fresh_chain, "_start_owner_backfill", lambda *a, **kw: pytest.fail("v2 started with the flag off"))
    with pytest.raises(RuntimeError):
        run(fresh_chain._run_mempalace_startup())


def test_with_the_provenance_answers_on_v1_reports_and_v2_starts(fresh_chain, monkeypatch):
    gates, starts, reads, _imported = _spy_startup(fresh_chain, monkeypatch, "1")
    assert [kw for _a, kw in gates] == [{"report": {}}] and starts == [({},)]
    assert reads == [("ZOE_MEMORY_PROVENANCE_ANSWERS", True)]


def test_with_the_provenance_answers_off_v1_leaves_the_marker_and_writes_its_db_flag_even_if_removal_would_fail(
        fresh_chain, svc, store, monkeypatch):  # noqa: F811
    """Main's gate: v1 runs, v2's marker is NOT touched (even a removal that would fail cannot defer v1's DB flag)."""
    col, data = store
    assert zoe_agent.backfill_owner_user_id(data_dir=data, col=col) == 0          # an earlier start: v2's marker exists
    marker = os.path.join(data, zoe_agent._OWNER_BACKFILL_DONE)
    real_remove = os.remove

    def stuck(path, *a, **kw):
        if os.path.basename(path) == zoe_agent._OWNER_BACKFILL_DONE:
            raise PermissionError("read-only")
        return real_remove(path, *a, **kw)
    monkeypatch.setattr(zoe_agent.os, "remove", stuck)
    ok, inserts = _gate(fresh_chain, col, data, db_flag=False, report=None)
    assert ok is True and len(inserts) == 1 and os.path.exists(marker)


def _lookup_chain(main, col, data, monkeypatch, passes):
    """A new process with the flag ON: the chain registered on this temp store, not done yet, so the first lookup starts it."""
    import memory_service

    _restart(main, monkeypatch)
    real = zoe_agent.backfill_owner_user_id

    def bf(force=False, member_ids=None):
        passes.append(force)
        return real(data_dir=data, col=col, force=force, member_ids=member_ids)
    memory_service.set_owner_backfill_runner(lambda: main._owner_backfill_chain(backfill=bf))


def test_flag_on_after_a_v1_that_ran_with_the_flag_off_the_first_lookup_runs_v2_forced(fresh_chain, svc, store, monkeypatch):  # noqa: F811
    col, data = store
    assert zoe_agent.backfill_owner_user_id(data_dir=data, col=col) == 0          # flag on once: v2's marker exists
    marker = os.path.join(data, zoe_agent._OWNER_BACKFILL_DONE)
    moved = _wing_only(svc, wing="zoe")
    ok, _ins = _gate(fresh_chain, col, data, db_flag=False, report=None)          # a flag-OFF start: v1 runs, marker untouched
    assert ok is True and os.path.exists(marker) and "user_id" not in col.rows[moved.id][1]
    assert zoe_agent.owner_backfill_marker_stale(data) is True
    passes, scans = [], []
    _lookup_chain(fresh_chain, col, data, monkeypatch, passes)                    # flag ON next start: DB flag skips v1
    real_get = col.get
    col.get = lambda **kw: scans.append(1) or real_get(**kw)
    assert run(pa.forget_it(UID, _explained(moved.id), svc=svc)).startswith("Done - I forgot")
    assert passes == [False] and scans                                             # the chain did not know; the marker said stale
    assert col.rows[moved.id][1]["user_id"] == UID
    assert zoe_agent.owner_backfill_marker_stale(data) is False                    # the new marker vouches for this v1


def test_flag_on_with_a_marker_newer_than_v1_v2_is_not_re_run(fresh_chain, svc, store, monkeypatch):  # noqa: F811
    col, data = store
    ref = _wing_only(svc)
    assert zoe_agent.backfill_owner_user_id(data_dir=data, col=col, member_ids=MEMBERS) == 1   # after v1 (long ago): marker newer than v1
    passes, scans = [], []
    _lookup_chain(fresh_chain, col, data, monkeypatch, passes)
    real_get = col.get

    def get(**kw):
        if kw.get("include") == ["metadatas"] and "where" not in kw and "ids" not in kw:   # v2's metadata-only paged scan
            scans.append(1)
        return real_get(**kw)
    col.get = get
    assert run(pa.forget_it(UID, _explained(ref.id), svc=svc)).startswith("Done - I forgot")
    assert passes == []                                     # a strict hit needs no backfill state at all
    assert run(pa.forget_it(UID, _explained("demo-no-such-row"), svc=svc)) == pa.FORGET_NOT_FOUND_REPLY   # a miss runs the chain
    assert passes == [False] and scans == []


@pytest.mark.parametrize("case", ["no v1 line", "v1 flag absent", "v1 flag replaced"])
def test_a_marker_whose_relation_to_v1_cannot_be_trusted_is_stale(store, case):
    _col, data = store
    marker = os.path.join(data, zoe_agent._OWNER_BACKFILL_DONE)
    flag = os.path.join(data, ".migration_v1_done")
    assert zoe_agent.owner_backfill_marker_stale(data) is False                    # no marker: nothing to trust
    with open(marker, "w") as fh:
        fh.write(f"backfilled 0 rows\nv1 {zoe_agent._v1_flag_fingerprint(data)}\n")
    assert zoe_agent.owner_backfill_marker_stale(data) is False
    if case == "no v1 line":
        with open(marker, "w") as fh:
            fh.write("backfilled 0 rows\n")
    elif case == "v1 flag absent":
        os.remove(flag)
    else:
        os.remove(flag)
        _old_v1_flag(data)
        os.utime(flag, (1_000_000_001, 1_000_000_001))
    assert zoe_agent.owner_backfill_marker_stale(data) is True


def test_a_v1_that_ran_this_start_forces_a_v2_pass_despite_its_old_marker(fresh_chain, svc, store, monkeypatch):  # noqa: F811
    col, data = store
    assert zoe_agent.backfill_owner_user_id(data_dir=data, col=col) == 0          # an earlier start: v2's marker exists
    assert os.path.exists(os.path.join(data, zoe_agent._OWNER_BACKFILL_DONE))
    moved = _wing_only(svc, wing="zoe")
    for _doc, meta in col.rows.values():                                           # v1 (awaited) re-tags wing "zoe" -> member
        if meta.get("wing") == "zoe":
            meta["wing"] = UID
    _start(fresh_chain, {"ran": True}, monkeypatch)
    forces = []
    assert _chain(lambda force=False, member_ids=None: forces.append(force) or zoe_agent.backfill_owner_user_id(
        data_dir=data, col=col, force=force, member_ids=member_ids)) is True
    assert forces == [True] and col.rows[moved.id][1]["user_id"] == UID
    assert not run(pa.evidence_for_row(UID, moved.id, svc=svc)).refusal


def test_a_failed_forced_pass_keeps_forcing_until_one_completes(fresh_chain, monkeypatch):
    _start(fresh_chain, {"ran": True}, monkeypatch)
    forces = []
    assert _chain(lambda force=False, member_ids=None: forces.append(force) or None) is False      # v2 failed
    assert _chain(lambda force=False, member_ids=None: forces.append(force) or 0) is True          # the retry still forces
    assert _chain(lambda force=False, member_ids=None: forces.append(force) or 0) is True          # then back to normal
    assert forces == [True, True, False]


# ── a pass owed is recorded by the ABSENCE of v2's marker, so a failed pass or a crash survives a restart ──────────────────

def _fake_db(flag_rows, inserts):
    import contextlib

    class _DB:
        async def execute_fetchall(self, _sql, _params):
            return flag_rows

        async def execute(self, _sql, params):
            inserts.append(params)

    @contextlib.asynccontextmanager
    async def ctx():
        yield _DB()
    return ctx


def _v1_retag(col, data):
    """v1 as the gate runs it: wing "zoe" -> the member's wing (``wing`` only, never ``user_id``), then its own flag."""
    for _doc, meta in col.rows.values():
        if meta.get("wing") == "zoe":
            meta["wing"] = UID
    os.makedirs(data, exist_ok=True)
    flag = os.path.join(data, ".migration_v1_done")
    if os.path.exists(flag):            # v1 runs only when its flag is absent (someone removed it): it writes a NEW one
        os.remove(flag)
    with open(flag, "w") as fh:
        fh.write("migrated 1 records\n")


def _gate(main, col, data, *, db_flag, report, invalidate=None):
    inserts = []
    ok = run(main._run_mempalace_migration_gate(
        get_db_ctx=_fake_db([("true",)] if db_flag else [], inserts), migrate=lambda: _v1_retag(col, data),
        flag_path=os.path.join(data, ".migration_v1_done"), report=report, invalidate=invalidate))
    return ok, inserts


def _restart(main, monkeypatch):
    """A new process on the same store dir: nothing in memory survives (v1-ran fact, done-bool)."""
    import memory_service

    monkeypatch.setitem(main._OWNER_CHAIN, "v1_ran", False)
    monkeypatch.setattr(memory_service, "_OWNER_BACKFILL_DONE", False)


def _unforced_chain(col, data, forces):
    return _chain(lambda force=False, member_ids=None: forces.append(force) or zoe_agent.backfill_owner_user_id(data_dir=data, col=col, force=force, member_ids=member_ids))


def test_a_failed_forced_pass_then_a_restart_scans_again_and_the_row_is_forgettable(fresh_chain, svc, store, monkeypatch):  # noqa: F811
    import memory_service

    col, data = store
    early = _wing_only(svc, text="User bakes demo bread")
    assert zoe_agent.backfill_owner_user_id(data_dir=data, col=col) == 1          # an earlier start: v2's marker exists
    marker = os.path.join(data, zoe_agent._OWNER_BACKFILL_DONE)
    moved = _wing_only(svc, wing="zoe")
    _v1_retag(col, data)                                                            # v1 ran this start: a new wing-only row
    _start(fresh_chain, {"ran": True}, monkeypatch)
    monkeypatch.setattr(memory_service, "_OWNER_BACKFILL_DONE", True)
    real_update = col.update

    def broken(**_kw):
        raise RuntimeError("store hiccup")
    col.update = broken
    assert _chain(lambda force=False, member_ids=None: zoe_agent.backfill_owner_user_id(data_dir=data, col=col, force=force, member_ids=member_ids)) is False
    assert not os.path.exists(marker)                                               # the old marker went first
    assert memory_service.owner_backfill_done() is False
    col.update = real_update
    _restart(fresh_chain, monkeypatch)
    forces = []
    assert _unforced_chain(col, data, forces) is True and forces == [False]
    assert col.rows[moved.id][1]["user_id"] == UID and os.path.exists(marker)
    ids = open(os.path.join(data, zoe_agent._OWNER_BACKFILL_IDS)).read().split()
    assert early.id in ids and moved.id in ids                                      # appended, earlier ids kept
    assert run(pa.forget_it(UID, _explained(moved.id), svc=svc)).startswith("Done - I forgot")


def test_v1_ran_but_the_process_died_before_v2_started_so_the_next_start_runs_v2(fresh_chain, svc, store, monkeypatch):  # noqa: F811
    col, data = store
    assert zoe_agent.backfill_owner_user_id(data_dir=data, col=col) == 0          # an earlier start: v2's marker exists
    moved = _wing_only(svc, wing="zoe")
    report = {}
    ok, inserts = _gate(fresh_chain, col, data, db_flag=False, report=report)
    assert ok is True and report == {"ran": True} and len(inserts) == 1           # v1 ran and its DB flag is set
    assert not os.path.exists(os.path.join(data, zoe_agent._OWNER_BACKFILL_DONE))  # ...and v2's marker is gone: a pass is owed
    # the process dies here, before v2 starts; the next start: the DB flag skips v1, nothing in memory says v1 ran
    _restart(fresh_chain, monkeypatch)
    report = {}
    ok, inserts = _gate(fresh_chain, col, data, db_flag=True, report=report)
    assert ok is True and report == {} and inserts == []
    _start(fresh_chain, report, monkeypatch)
    forces = []
    assert _unforced_chain(col, data, forces) is True and forces == [False]
    assert col.rows[moved.id][1]["user_id"] == UID
    assert run(pa.forget_it(UID, _explained(moved.id), svc=svc)).startswith("Done - I forgot")


def test_a_completed_pass_leaves_a_marker_and_the_next_start_does_no_scan(fresh_chain, svc, store, monkeypatch):  # noqa: F811
    col, data = store
    _wing_only(svc)
    _start(fresh_chain, {}, monkeypatch)
    assert _unforced_chain(col, data, []) is True
    assert os.path.exists(os.path.join(data, zoe_agent._OWNER_BACKFILL_DONE))
    _restart(fresh_chain, monkeypatch)
    ok, _ins = _gate(fresh_chain, col, data, db_flag=True, report={},
                     invalidate=lambda _d: pytest.fail("v1 did not run: the marker stays"))
    assert ok is True
    calls = []
    col.get = lambda **kw: calls.append(kw)
    assert _unforced_chain(col, data, []) is True and calls == []


def test_a_marker_that_cannot_be_removed_is_never_trusted(fresh_chain, svc, store, monkeypatch):  # noqa: F811
    import memory_service

    col, data = store
    assert zoe_agent.backfill_owner_user_id(data_dir=data, col=col) == 0
    marker = os.path.join(data, zoe_agent._OWNER_BACKFILL_DONE)
    real_remove = os.remove

    def stuck(path, *a, **kw):
        if os.path.basename(path) == zoe_agent._OWNER_BACKFILL_DONE:
            raise PermissionError("read-only")
        return real_remove(path, *a, **kw)
    monkeypatch.setattr(zoe_agent.os, "remove", stuck)
    # the forced pass: not done, no scan, the in-process bool cleared
    monkeypatch.setattr(memory_service, "_OWNER_BACKFILL_DONE", True)
    calls = []
    real_get = col.get
    col.get = lambda **kw: calls.append(kw) or real_get(**kw)
    _start(fresh_chain, {"ran": True}, monkeypatch)
    assert _chain(lambda force=False, member_ids=None: zoe_agent.backfill_owner_user_id(data_dir=data, col=col, force=force, member_ids=member_ids)) is False
    assert calls == [] and memory_service.owner_backfill_done() is False and os.path.exists(marker)
    # v1's gate: the DB flag is deferred, so the next start runs the gate (and the removal) again
    ok, inserts = _gate(fresh_chain, col, data, db_flag=False, report={})
    assert ok is False and inserts == []


# ── the scan reads every row's metadata (Chroma cannot filter a missing key): only id, user_id and wing ever leave a page ──────

def test_the_real_backfill_scan_lets_only_id_user_id_and_wing_out_and_the_waiting_lookup_gets_none_of_it(
        fresh_chain, svc, store, monkeypatch, caplog):  # noqa: F811
    import main
    import memory_service

    col, data = store
    mine = _wing_only(svc)                                                  # carries the member's excerpt in its metadata
    other = put(svc, "User collects demo stamps", user=OTHER, excerpt="I collect demo stamps", scope="shared")
    col.rows[other.id][1]["demo_extra"] = "a field of another member's row"
    assert col.rows[mine.id][1].get("source_excerpt") == SAY_SISTER
    seen_in, seen_out = [], []
    real_targets = zoe_agent.owner_backfill_targets

    def spy_targets(pairs, *rest):
        seen_in.extend(pairs)
        out = real_targets(pairs, *rest)
        seen_out.extend(out)
        return out
    monkeypatch.setattr(zoe_agent, "owner_backfill_targets", spy_targets)
    results = []

    async def runner():
        done = await main._owner_backfill_chain(
            backfill=lambda force=False, member_ids=None: zoe_agent.backfill_owner_user_id(data_dir=data, col=col, force=force, member_ids=member_ids))
        results.append(done)
        return done
    monkeypatch.setattr(memory_service, "_OWNER_BACKFILL_DONE", False)
    memory_service.set_owner_backfill_runner(runner)
    with caplog.at_level(logging.DEBUG):
        reply = run(pa.forget_it(UID, _explained(mine.id), svc=svc))          # the lookup waits on the real backfill
    assert reply.startswith("Done - I forgot"), reply
    # what left each page: (id, {user_id, wing}) only - never an excerpt or any other key, of anyone's row
    assert {rid for rid, _m in seen_in} >= {mine.id, other.id}
    assert all(m is None or set(m) <= {"user_id", "wing"} for _rid, m in seen_in), seen_in
    assert seen_out == [(mine.id, UID, None)]
    # the waiting lookup was handed a bare done-bool, nothing from the scan; and nothing of the rows was logged
    assert results == [True] and all(type(r) is bool for r in results)
    logged = " ".join(r.getMessage() for r in caplog.records)
    assert SAY_SISTER not in logged and "demo stamps" not in logged and "another member" not in logged
    assert other.id not in logged and mine.id not in logged


# ── kind 2: a user_id that differs from a KNOWN member id only by case / surrounding spaces is canonicalised ─────────────────

MEMBERS = [UID, OTHER]
PADDED = "  " + UID.upper() + " "              # the member's own key, spelled with other case and padding (invented)


def _owner_spelled(svc, owner, *, wing=UID, text=ROW_SISTER):  # noqa: F811
    ref = put(svc, text, excerpt=SAY_SISTER)
    svc._col.rows[ref.id][1].update(user_id=owner, wing=wing)
    return ref


@pytest.mark.parametrize("wing", [UID, PADDED])
def test_a_case_or_space_variant_of_a_known_member_id_is_canonicalised_and_forgettable_after(svc, store, wing):  # noqa: F811
    """On main ``_owns`` normalises, so "forget it" reached this row; the strict read matches exactly. The backfill, given the
    known member ids, writes ``user_id`` = the canonical id (only that key); then the strict read finds it and forget reaches it."""
    col, data = store
    ref = _owner_spelled(svc, PADDED, wing=wing)
    assert run(pa.forget_it(UID, _explained(ref.id), svc=svc)) == pa.FORGET_NOT_FOUND_REPLY    # control: missed before
    before = (col.rows[ref.id][0], dict(col.rows[ref.id][1]))
    assert zoe_agent.backfill_owner_user_id(data_dir=data, col=col, member_ids=MEMBERS) == 1
    doc, meta = col.rows[ref.id]
    assert doc == before[0] and meta == {**before[1], "user_id": UID}
    lines = open(os.path.join(data, zoe_agent._OWNER_BACKFILL_IDS)).read().splitlines()
    assert lines == [f'{ref.id}\t"{PADDED}"'] and stat.S_IMODE(os.stat(os.path.join(data, zoe_agent._OWNER_BACKFILL_IDS)).st_mode) == 0o600
    assert run(svc.get_own_row_strict(ref.id, user_id=UID)).id == ref.id
    reply = run(pa.forget_it(UID, _explained(ref.id), svc=svc))
    assert reply.startswith("Done - I forgot"), reply
    assert col.rows[ref.id][1]["status"] == "rejected"


def test_a_blank_owner_on_a_padded_wing_of_a_known_member_gets_the_canonical_id(svc, store):  # noqa: F811
    col, data = store
    ref = _wing_only(svc, wing=PADDED)
    assert zoe_agent.backfill_owner_user_id(data_dir=data, col=col, member_ids=MEMBERS) == 1
    assert col.rows[ref.id][1]["user_id"] == UID and col.rows[ref.id][1]["wing"] == PADDED
    assert open(os.path.join(data, zoe_agent._OWNER_BACKFILL_IDS)).read().split() == [ref.id]      # undo: remove the key
    assert run(pa.forget_it(UID, _explained(ref.id), svc=svc)).startswith("Done - I forgot")


def test_unknown_ambiguous_and_already_canonical_owners_are_left_exactly_as_they_were(svc, store, caplog):  # noqa: F811
    col, data = store
    unknown = _owner_spelled(svc, " DEMO_STRANGER_9 ", text="User keeps demo ferrets")      # matches no known member
    twin_a = _owner_spelled(svc, " DEMO_TWIN ", text="User plays demo chess")               # two members share this key
    twin_b = _owner_spelled(svc, "Demo_Twin", text="User plays demo go")
    canonical = put(svc, "User bakes demo bread", excerpt="I bake demo bread")              # already exactly UID
    other = put(svc, "User runs demo marathons", user=OTHER, excerpt="I run demo marathons")
    before = {rid: (doc, dict(meta)) for rid, (doc, meta) in col.rows.items()}
    written = []
    real_update = col.update

    def spy_update(**kw):
        written.extend(kw["ids"])
        return real_update(**kw)
    col.update = spy_update
    with caplog.at_level(logging.INFO, logger=zoe_agent.logger.name):
        assert zoe_agent.backfill_owner_user_id(
            data_dir=data, col=col, member_ids=MEMBERS + ["Demo_Twin", "demo_twin"]) == 0
    assert written == []
    assert {rid: (doc, dict(meta)) for rid, (doc, meta) in col.rows.items()} == before
    assert all(r in before for r in (unknown.id, twin_a.id, twin_b.id, canonical.id, other.id))
    logged = " ".join(r.getMessage() for r in caplog.records)
    assert "1 ambiguous" in logged and "twin" not in logged.lower() and "stranger" not in logged.lower()


def test_owner_backfill_targets_kind_two_is_pure_and_exact():
    canon, ambiguous = zoe_agent.owner_canon_map([UID, OTHER, "Demo_Twin", "demo_twin"])
    assert ambiguous == 1 and canon == {UID.casefold(): UID, OTHER.casefold(): OTHER}
    metas = [("r1", {"user_id": PADDED, "wing": UID}), ("r2", {"user_id": UID, "wing": UID}),
             ("r3", {"user_id": " demo_twin", "wing": "x"}), ("r4", {"user_id": "nobody", "wing": UID})]
    assert zoe_agent.owner_backfill_targets(metas, canon) == [("r1", UID, PADDED)]
    assert zoe_agent.owner_backfill_targets(metas) == []                     # without the member ids: kind 1 only, as before


def test_a_box_whose_marker_predates_the_canonicalisation_runs_it_once_then_not_again(fresh_chain, svc, store, monkeypatch):  # noqa: F811
    col, data = store
    assert zoe_agent.backfill_owner_user_id(data_dir=data, col=col) == 0          # v2 completed before this step existed
    marker = os.path.join(data, zoe_agent._OWNER_BACKFILL_DONE)
    assert zoe_agent._OWNER_CANON_LINE not in open(marker).read()
    assert zoe_agent.owner_backfill_marker_stale(data) is False                    # still trusted by a pass without member ids
    assert zoe_agent.owner_backfill_marker_stale(data, canon=True) is True
    ref = _owner_spelled(svc, PADDED)
    _start(fresh_chain, {}, monkeypatch)
    forces = []
    assert _unforced_chain(col, data, forces) is True and forces == [False]        # the chain hands over the users-table ids
    assert col.rows[ref.id][1]["user_id"] == UID
    assert zoe_agent._OWNER_CANON_LINE in open(marker).read().splitlines()
    assert zoe_agent.owner_backfill_marker_stale(data, canon=True) is False
    _restart(fresh_chain, monkeypatch)
    calls = []
    col.get = lambda **kw: calls.append(kw)
    assert _unforced_chain(col, data, []) is True and calls == []                   # once only: the next start does no scan


def _users_down(main, monkeypatch, reads):
    async def down():
        reads.append(1)
        raise RuntimeError("db down")
    monkeypatch.setattr(main, "_known_member_ids", down)


def test_the_chain_is_not_done_and_scans_nothing_when_the_member_ids_cannot_be_read(fresh_chain, svc, store, monkeypatch):  # noqa: F811
    col, data = store
    reads, calls = [], []
    _users_down(fresh_chain, monkeypatch, reads)
    real_get = col.get
    col.get = lambda **kw: calls.append(kw) or real_get(**kw)
    assert _unforced_chain(col, data, []) is False
    assert reads == [1] and calls == [] and not os.path.exists(os.path.join(data, zoe_agent._OWNER_BACKFILL_DONE))


@pytest.fixture
def users_down(fresh_chain, svc, store, monkeypatch):  # noqa: F811
    """A new process whose users read fails and whose backfill has no marker: the pass cannot finish (not done)."""
    col, data = store
    reads: list = []
    _users_down(fresh_chain, monkeypatch, reads)
    _lookup_chain(fresh_chain, col, data, monkeypatch, [])
    return col, data, reads


def _returned_by_id(col):
    """Every id the collection RETURNED for a by-id read (what reached this process)."""
    seen: list = []
    real_get = col.get

    def get(**kw):
        out = real_get(**kw)
        if kw.get("ids") is not None:
            seen.extend(out.get("ids") or [])
        return out
    col.get = get
    return seen


def test_users_read_down_a_correctly_owned_row_is_still_explained_and_forgotten(svc, users_down):  # noqa: F811
    """A forget is never held up by an unrelated failure: the strict read goes first and its hit is the asker's own row."""
    col, _data, reads = users_down
    own = put(svc, ROW_SISTER, excerpt=SAY_SISTER)                     # exactly owned
    other = put(svc, "User collects demo shells", user=OTHER, excerpt="I collect demo shells")
    col.rows[other.id][1]["wing"] = UID
    other_before = dict(col.rows[other.id][1])
    returned = _returned_by_id(col)
    assert not run(pa.evidence_for_row(UID, own.id, svc=svc)).refusal
    reply = run(pa.forget_it(UID, _explained(own.id), svc=svc))
    assert reply.startswith("Done - I forgot"), reply
    assert col.rows[own.id][1]["status"] == "rejected"
    # another member's row: the strict read misses it, the backfill is not done -> store-down; never returned, never changed
    assert run(pa.forget_it(UID, _explained(other.id), svc=svc)) == pa.STORE_DOWN_REPLY
    assert other.id not in returned and col.rows[other.id][1] == other_before
    assert reads                                                         # the users read really was attempted and failed


def test_users_read_down_a_variant_owned_row_gets_the_store_down_reply_and_is_unchanged(svc, users_down):  # noqa: F811
    col, _data, reads = users_down
    ref = _owner_spelled(svc, PADDED)
    before = dict(col.rows[ref.id][1])
    assert run(pa.forget_it(UID, _explained(ref.id), svc=svc)) == pa.STORE_DOWN_REPLY
    assert col.rows[ref.id][1] == before and reads


def test_a_marker_with_the_canon_line_means_done_with_no_users_read(fresh_chain, svc, store, monkeypatch):  # noqa: F811
    col, data = store
    assert zoe_agent.backfill_owner_user_id(data_dir=data, col=col, member_ids=MEMBERS) == 0
    assert zoe_agent._OWNER_CANON_LINE in open(os.path.join(data, zoe_agent._OWNER_BACKFILL_DONE)).read().splitlines()
    reads, scans = [], []
    _users_down(fresh_chain, monkeypatch, reads)
    _restart(fresh_chain, monkeypatch)
    col.get = lambda **kw: scans.append(kw)
    assert _unforced_chain(col, data, []) is True and reads == [] and scans == []


# ── a stale full-metadata write after the stamp: the blank owner ("") comes back, the widened owner read still reaches it ───

def test_a_tick_that_writes_back_a_blank_owner_after_the_stamp_and_marker_leaves_the_row_forgettable(svc, store):  # noqa: F811
    """The reviewer's interleaving: a metadata writer (the consolidation tick) reads the row's FULL metadata, the backfill then
    stamps ``user_id`` and writes its done marker, and the writer puts its stale dict back (``user_id`` = "" again). The owner
    read's second arm (wing = the asker, ``user_id`` exactly "") still returns it, so "forget it" reaches it."""
    col, data = store
    ref = _owner_spelled(svc, "")
    real_get = col.get
    state = {"stamped": False}

    def get(**kw):
        out = real_get(**kw)
        if not state["stamped"] and kw.get("ids") == [ref.id] and kw.get("include") == ["metadatas"]:
            state["stamped"] = True               # the tick has READ; now the backfill stamps and finishes before it writes
            assert zoe_agent.backfill_owner_user_id(data_dir=data, col=col, member_ids=MEMBERS) == 1
            assert col.rows[ref.id][1]["user_id"] == UID
        return out
    col.get = get
    svc._tick_consolidation_sync(UID, [ref.id])
    col.get = real_get
    meta = col.rows[ref.id][1]
    assert state["stamped"] and meta["user_id"] == "" and meta["consolidation_count"] == 1      # the stale write undid the stamp
    assert os.path.exists(os.path.join(data, zoe_agent._OWNER_BACKFILL_DONE))
    assert run(svc.get_own_row_strict(ref.id, user_id=UID)).id == ref.id
    reply = run(pa.forget_it(UID, _explained(ref.id), svc=svc))
    assert reply.startswith("Done - I forgot"), reply
    assert col.rows[ref.id][1]["status"] == "rejected"


def test_the_owner_read_returns_a_blank_owner_row_only_to_its_wing_and_never_another_members_row(svc, store):  # noqa: F811
    col, _data = store
    blank_mine = _owner_spelled(svc, "", text="User keeps demo moths")                       # wing UID, user_id ""
    blank_other = _owner_spelled(svc, "", wing=OTHER, text="User keeps demo crickets")       # wing OTHER, user_id ""
    blank_shared = _owner_spelled(svc, "", wing="zoe", text="User keeps demo beetles")       # the shared wing
    spaces_mine = _owner_spelled(svc, "  ", text="User keeps demo wasps")                    # whitespace-only: not the "" arm
    foreign_my_wing = put(svc, "User keeps demo ants", user=OTHER, excerpt="I keep demo ants")
    col.rows[foreign_my_wing.id][1]["wing"] = UID                                           # another member's row on my wing
    foreign = put(svc, "User keeps demo bees", user=OTHER, excerpt="I keep demo bees")

    def got(rid, who):
        row = run(svc.get_own_row_strict(rid, user_id=who))
        return None if row is None else row.id
    assert got(blank_mine.id, UID) == blank_mine.id and got(blank_mine.id, OTHER) is None
    assert got(blank_other.id, UID) is None and got(blank_other.id, OTHER) == blank_other.id
    assert got(blank_shared.id, UID) is None and got(blank_shared.id, OTHER) is None
    assert got(spaces_mine.id, UID) is None                                                  # left to the backfill, as stated
    assert got(foreign_my_wing.id, UID) is None and got(foreign.id, UID) is None
    assert got(foreign_my_wing.id, OTHER) == foreign_my_wing.id
