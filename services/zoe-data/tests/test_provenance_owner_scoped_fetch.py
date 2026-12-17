"""provenance_answers reads ONLY the acting member's own rows: a row id taken from a reply record or an explained answer is looked up
in the owner's scoped listing (``pa._own_row`` -> ``list_own_rows_strict(user_id=...)``), never fetched by a bare id.

One spy test per read site (explain's ``evidence_for_row``, the fix's twin lookup, ``_finish_superseded``, ``forget_it``): the
store's collection records every id it is asked to load, and an id that belongs to another (invented) member must never appear.
Each site also has its own-row control (the member's own row is still read and used). Synthetic data only, fake Chroma.
"""
from __future__ import annotations

import asyncio
from types import SimpleNamespace

import pytest

import memory_actor
import memory_provenance as mp
import provenance_answers as pa
from test_provenance_answers import NOW, OTHER, ROW_SISTER, SAY_SISTER, UID, _clean, put, run, svc  # noqa: F401 - fixtures

pytestmark = pytest.mark.ci_safe


@pytest.fixture
def strict():
    """The steady state (conftest): the one-time owner backfill is done, so the lookup goes straight to the strict listing."""
    import memory_service
    assert memory_service.owner_backfill_done() is True


@pytest.fixture
def by_id(svc):  # noqa: F811 - the imported fixture
    """Every by-id read at the store's collection boundary, as ``(id, include)``, in order. ``include`` None is Chroma's default
    (documents AND metadatas)."""
    seen: list = []
    real_get = svc._col.get

    def spy_get(*, ids=None, include=None, **kw):
        for i in ids or ():
            seen.append((i, tuple(include) if include is not None else None))
        return real_get(ids=ids, include=include, **kw)
    svc._col.get = spy_get
    return seen


class _WordsLoaded(list):
    """The ids whose DOCUMENT (the row's words) was fetched: a view over :func:`by_id`."""

    def __init__(self, reads):
        super().__init__()
        self._reads = reads

    def _ids(self):
        return [i for i, inc in self._reads if inc is None or "documents" in inc]

    def __contains__(self, rid):
        return rid in self._ids()

    def __repr__(self):
        return repr(self._reads)

    def clear(self):
        self._reads.clear()


@pytest.fixture
def loaded(by_id):
    """Every id whose words the store's collection is asked to LOAD (``get(ids=..., include=[... "documents" ...])``)."""
    return _WordsLoaded(by_id)


def _other_row(svc, **kw):  # noqa: F811
    return put(svc, ROW_SISTER, user=OTHER, excerpt=SAY_SISTER, scope="shared", **kw)


def _explained(row_id: str) -> "mp.Explained":
    return mp.Explained(seq=1, row_id=row_id, ts=NOW, text=ROW_SISTER, quote="", turn_id="")


def test_explain_never_loads_another_members_row(svc, loaded):  # noqa: F811
    other = _other_row(svc)
    loaded.clear()
    ev = run(pa.evidence_for_row(UID, other.id, svc=svc))
    assert ev.refusal == pa.NOT_FOUND_REPLY and not ev.wording
    assert other.id not in loaded, loaded
    # own-row control: the member's own row is still read and worded
    own = put(svc, ROW_SISTER, excerpt=SAY_SISTER)
    loaded.clear()
    ev = run(pa.evidence_for_row(UID, own.id, svc=svc))
    assert not ev.refusal and ev.wording == ROW_SISTER and own.id in loaded


def test_the_fix_twin_lookup_never_loads_another_members_row(svc, loaded, monkeypatch):  # noqa: F811
    """The fix's own re-read of the named row (for its twins): even past the evidence check, another member's id is not loaded."""
    import correction_apply

    monkeypatch.setenv("ZOE_CORRECTION_APPLY", "1")
    other = _other_row(svc)

    async def passed(user_id, row_id, *, svc=None):     # the evidence wall stubbed open: the twin lookup must hold on its own
        return pa.Evidence(row_id=row_id, wording=ROW_SISTER)

    async def applied(user_id, row_id, new, **_kw):
        return SimpleNamespace(reply="Fixed.")
    monkeypatch.setattr(pa, "evidence_for_row", passed)
    monkeypatch.setattr(correction_apply, "apply_row_correction", applied)
    loaded.clear()
    assert run(pa.fix(UID, "s1", "no, it's Tuesday", "Tuesday", _explained(other.id), svc=svc)) == "Fixed."
    assert other.id not in loaded, loaded
    # own-row control: the member's own row IS read for its twins
    own = put(svc, ROW_SISTER, excerpt=SAY_SISTER)
    loaded.clear()
    assert run(pa.fix(UID, "s1", "no, it's Tuesday", "Tuesday", _explained(own.id), svc=svc)) == "Fixed."
    assert own.id in loaded


def test_finish_superseded_never_loads_or_corrects_another_members_row(svc, loaded, monkeypatch):  # noqa: F811
    import memory_space

    other = _other_row(svc)
    svc._col.rows[other.id][1]["status"] = "superseded"
    corrected = []

    async def correct_row(user_id, row_id, new, **_kw):
        corrected.append(row_id)
        return "corrected"
    monkeypatch.setattr(memory_space, "correct_row", correct_row)
    acting = memory_actor.member(UID)
    loaded.clear()
    assert run(pa._finish_superseded(UID, "s1", "no, it's Tuesday", "Tuesday", other.id, svc=svc, acting=acting)) == ""
    assert other.id not in loaded and not corrected, (loaded, corrected)
    # own-row control: the member's own superseded row is finished
    own = put(svc, ROW_SISTER, excerpt=SAY_SISTER)
    svc._col.rows[own.id][1]["status"] = "superseded"
    out = run(pa._finish_superseded(UID, "s1", "no, it's Tuesday", "Tuesday", own.id, svc=svc, acting=acting))
    assert out.startswith("Fixed: ") and corrected == [own.id]


def test_forget_it_never_loads_another_members_row(svc, loaded):  # noqa: F811
    other = _other_row(svc)
    before = dict(svc._col.rows[other.id][1])
    loaded.clear()
    assert run(pa.forget_it(UID, _explained(other.id), svc=svc)) == pa.FORGET_NOT_FOUND_REPLY   # the plain miss's reply
    assert other.id not in loaded, loaded
    assert svc._col.rows[other.id][1] == before                          # untouched


def test_the_own_row_scan_runs_off_the_event_loop():
    """A member can hold thousands of rows: after the awaited listing, the scan for the id runs in a worker thread, not on the loop."""
    import threading

    loop_thread = threading.get_ident()           # asyncio.run drives the loop on this thread
    touched: list = []

    class Row:
        def __init__(self, rid):
            self._id, self.metadata = rid, {"user_id": UID, "status": "approved"}

        @property
        def id(self):
            touched.append(threading.get_ident())
            return self._id

    rows = [Row(f"demo-scan-{i:04d}") for i in range(200)]

    class Store:
        async def list_own_rows_strict(self, *, user_id, include_expired=False):
            return list(rows)

        list_all_rows_strict = list_own_rows_strict

    assert run(pa._own_row(UID, "demo-scan-0199", Store())) is rows[-1]
    assert touched and loop_thread not in touched, "the scan ran on the event loop thread"


# ── the lookup lists rows by ``user_id`` ONLY: never by ``wing`` ───────────────────────────────────────────────────────────

ODD_KEY = " " + UID.upper() + " "          # the same member's key, differing in case and surrounding spaces


def _odd_key_row(svc):  # noqa: F811
    """The asker's row whose ``user_id`` is spelled differently while its ``wing`` is the asker's exact key."""
    ref = put(svc, ROW_SISTER, excerpt=SAY_SISTER)
    meta = svc._col.rows[ref.id][1]
    meta["user_id"] = ODD_KEY
    meta["wing"] = UID
    assert pa._owns(meta, UID) and meta["user_id"] != UID
    return ref


@pytest.fixture
def listed(svc):  # noqa: F811
    """Every by-``where`` read at the collection boundary: ``(where, ids it returned)``, in order."""
    seen: list = []
    real_get = svc._col.get

    def spy_get(*, ids=None, where=None, **kw):
        out = real_get(ids=ids, where=where, **kw)
        if ids is None and where is not None:
            seen.append((where, list(out.get("ids") or [])))
        return out
    svc._col.get = spy_get
    return seen


def test_a_foreign_row_carrying_the_askers_wing_is_never_loaded(svc, listed, loaded, strict):  # noqa: F811
    """Another member's row stamped with the asker's ``wing``: the lookup's listing asks for ``user_id`` only, so the row is not
    even among the ids the collection returns (its metadata is never read), and the asker is answered the plain miss."""
    other = _other_row(svc)
    svc._col.rows[other.id][1]["wing"] = UID
    before = dict(svc._col.rows[other.id][1])
    own = put(svc, ROW_SISTER + " too", excerpt=SAY_SISTER)
    listed.clear()
    loaded.clear()
    assert run(pa.evidence_for_row(UID, other.id, svc=svc)).refusal == pa.NOT_FOUND_REPLY
    assert run(pa.forget_it(UID, _explained(other.id), svc=svc)) == pa.FORGET_NOT_FOUND_REPLY
    assert listed and all(where == {"user_id": UID} for where, _ids in listed), listed
    assert all(other.id not in ids for _w, ids in listed), listed
    assert other.id not in loaded and svc._col.rows[other.id][1] == before
    # own-row control: the asker's own row is still listed and found
    listed.clear()
    ev = run(pa.evidence_for_row(UID, own.id, svc=svc))
    assert not ev.refusal and any(own.id in ids for _w, ids in listed), (ev, listed)


def test_a_row_whose_user_id_differs_from_the_askers_by_case_is_a_plain_miss(svc, strict):  # noqa: F811
    """After the backfill's marker the listing matches ``user_id`` exactly, so a row filed under another spelling of the asker's key is not found (explain and
    forget answer the plain miss, the row is unchanged) even when its ``wing`` is the asker's exact key."""
    ref = _odd_key_row(svc)
    before = dict(svc._col.rows[ref.id][1])
    assert run(pa.evidence_for_row(UID, ref.id, svc=svc)).refusal == pa.NOT_FOUND_REPLY
    assert run(pa.forget_it(UID, _explained(ref.id), svc=svc)) == pa.FORGET_NOT_FOUND_REPLY
    assert svc._col.rows[ref.id][1] == before


@pytest.fixture
def listings(svc):  # noqa: F811
    """Every owner key the store's owner listings (wide and strict) are asked for, in order."""
    keys: list = []
    for name in ("list_own_rows_strict", "list_all_rows_strict"):
        real = getattr(svc, name)

        async def spy(*, user_id, include_expired=False, _real=real):
            keys.append(user_id)
            return await _real(user_id=user_id, include_expired=include_expired)
        setattr(svc, name, spy)
    return keys


def test_a_missing_id_costs_exactly_one_listing(svc, listings, loaded):  # noqa: F811
    """A miss is answered from the one listing: no further listings under other spellings of the asker's key, no words loaded."""
    put(svc, ROW_SISTER, excerpt=SAY_SISTER)
    loaded.clear()
    ev = run(pa.evidence_for_row(UID, "demo-no-such-row", svc=svc))
    assert ev.refusal == pa.NOT_FOUND_REPLY
    assert listings == [UID], listings
    assert "demo-no-such-row" not in loaded
    listings.clear()
    assert run(pa.forget_it(UID, _explained("demo-no-such-row"), svc=svc)) == pa.FORGET_NOT_FOUND_REPLY
    assert listings == [UID], listings


def test_another_members_row_costs_exactly_one_listing(svc, listings, loaded):  # noqa: F811
    other = _other_row(svc)
    loaded.clear()
    assert run(pa.evidence_for_row(UID, other.id, svc=svc)).refusal == pa.NOT_FOUND_REPLY
    assert listings == [UID] and other.id not in loaded, (listings, loaded)


def test_a_forget_that_finds_nothing_is_never_spoken_as_gone(svc):  # noqa: F811
    reply = run(pa.forget_it(UID, _explained("demo-no-such-row"), svc=svc))
    assert reply == pa.FORGET_NOT_FOUND_REPLY and "gone" not in reply


# ── a row whose owner key AND wing both differ from the asker's exact key by case / spaces: today's honest outcome ──────────

def _padded_row(svc):  # noqa: F811
    """The asker's row with ``user_id`` AND ``wing`` both padded and mixed-case: the exact-key listing never returns it."""
    ref = put(svc, ROW_SISTER, excerpt=SAY_SISTER)
    meta = svc._col.rows[ref.id][1]
    meta["user_id"] = meta["wing"] = "  " + UID[:1].upper() + UID[1:].lower() + " "
    assert pa._owns(meta, UID) and meta["user_id"] != UID and meta["wing"] != UID
    return ref


def test_a_row_under_a_padded_mixed_case_owner_and_wing_is_a_plain_miss(svc, by_id):  # noqa: F811
    """Not found by the one owner-scoped listing: explain and forget give the plain miss reply and the row is unchanged. (A forget
    of it on main reached ``review``, whose authority check compares the acting member with the EXACT owner key and refuses the
    reject, so no forget reach is lost; explaining it is.) No by-id read of it is made at all."""
    ref = _padded_row(svc)
    before = dict(svc._col.rows[ref.id][1])
    by_id.clear()
    assert run(pa.evidence_for_row(UID, ref.id, svc=svc)).refusal == pa.NOT_FOUND_REPLY
    assert run(pa.forget_it(UID, _explained(ref.id), svc=svc)) == pa.FORGET_NOT_FOUND_REPLY
    assert svc._col.rows[ref.id][1] == before
    assert all(i != ref.id for i, _inc in by_id), by_id


def test_a_foreign_id_never_reaches_the_stores_get_at_all(svc, by_id):  # noqa: F811
    """Not even its metadata: a row's metadata can carry the owner's verbatim words (``source_excerpt``), so another member's id is
    never read by id, whatever ``include`` - not through ``svc.get``, not at the collection."""
    other = _other_row(svc)
    before = dict(svc._col.rows[other.id][1])
    gets = []
    real_get = svc.get

    async def spy_get(rid, **kw):
        gets.append(rid)
        return await real_get(rid, **kw)
    svc.get = spy_get
    by_id.clear()
    assert run(pa.evidence_for_row(UID, other.id, svc=svc)).refusal == pa.NOT_FOUND_REPLY
    assert run(pa.forget_it(UID, _explained(other.id), svc=svc)) == pa.FORGET_NOT_FOUND_REPLY
    assert other.id not in gets, gets
    assert all(i != other.id for i, _inc in by_id), by_id
    assert svc._col.rows[other.id][1] == before


# ── before the one-time owner backfill is done: the lookup WAITS for it (strict listing always) ─────────────────────────────

def _wing_only_row(svc):  # noqa: F811
    ref = put(svc, ROW_SISTER, excerpt=SAY_SISTER)
    del svc._col.rows[ref.id][1]["user_id"]
    return ref


@pytest.fixture
def pending(monkeypatch):
    """The window before the backfill is done, with a chain registered: ``runs`` counts chain runs, ``plan`` decides each run."""
    import memory_service

    monkeypatch.setattr(memory_service, "_OWNER_BACKFILL_DONE", False)
    state = {"runs": 0, "plan": []}

    async def chain():
        state["runs"] += 1
        step = state["plan"].pop(0) if state["plan"] else (lambda: True)
        out = step()
        return (await out) if asyncio.iscoroutine(out) else out
    memory_service.set_owner_backfill_runner(chain)
    return state


def _owner_listings(listed):
    """The own-row lookup's listings among every by-``where`` read (others - e.g. the twin scan's status listing - are not it)."""
    return [(w, ids) for w, ids in listed if "$and" not in w and "status" not in w]


def _backfill_rows(svc):  # noqa: F811
    """The v2 step on the fake store: a wing-only row gets user_id = its wing."""
    def step():
        for _doc, meta in svc._col.rows.values():
            if "user_id" not in meta and meta.get("wing"):
                meta["user_id"] = meta["wing"]
        return True
    return step


def test_before_the_backfill_a_request_waits_for_it_then_finds_the_wing_only_row(svc, pending, listed):  # noqa: F811
    ref = _wing_only_row(svc)
    pending["plan"] = [_backfill_rows(svc)]
    reply = run(pa.forget_it(UID, _explained(ref.id), svc=svc))
    assert reply.startswith("Done - I forgot"), reply
    assert pending["runs"] == 1 and svc._col.rows[ref.id][1]["status"] == "rejected"
    own = _owner_listings(listed)
    assert own and all(w == {"user_id": UID} for w, _ids in own), listed       # strict, even in the window


def test_a_failed_backfill_is_store_down_with_a_back_off_then_a_retry(svc, pending, monkeypatch):  # noqa: F811
    import memory_service

    ref = _wing_only_row(svc)
    before = dict(svc._col.rows[ref.id][1])
    pending["plan"] = [lambda: False]
    assert run(pa.forget_it(UID, _explained(ref.id), svc=svc)) == pa.STORE_DOWN_REPLY
    with pytest.raises(Exception):
        run(pa.evidence_for_row(UID, ref.id, svc=svc))                # explain's caller maps a raise to STORE_DOWN_REPLY
    assert pending["runs"] == 1                                          # inside the back-off: no new run per request
    assert svc._col.rows[ref.id][1] == before
    monkeypatch.setattr(memory_service, "_OWNER_BACKFILL_FAILED_AT", memory_service._OWNER_BACKFILL_FAILED_AT - 3600)
    pending["plan"] = [_backfill_rows(svc)]
    assert run(pa.forget_it(UID, _explained(ref.id), svc=svc)).startswith("Done - I forgot")
    assert pending["runs"] == 2 and memory_service.owner_backfill_done() is True


def test_concurrent_requests_share_one_backfill(svc, pending, listed):  # noqa: F811
    ref = _wing_only_row(svc)
    gate = {}

    async def slow():
        gate["ev"] = gate.get("ev") or asyncio.Event()
        await asyncio.sleep(0.05)
        return _backfill_rows(svc)()
    pending["plan"] = [slow]

    async def many():
        return await asyncio.gather(*(pa.evidence_for_row(UID, ref.id, svc=svc) for _ in range(5)))
    evs = run(many())
    assert pending["runs"] == 1, pending
    assert all(not ev.refusal and ev.wording == ROW_SISTER for ev in evs), evs
    own = _owner_listings(listed)
    assert len(own) == 5 and all(w == {"user_id": UID} for w, _ids in own), listed


def test_a_backfill_that_outlasts_the_budget_is_store_down_and_is_not_cancelled(svc, pending, monkeypatch):  # noqa: F811
    import memory_service

    monkeypatch.setattr(pa, "READ_BUDGET_S", 0.1)
    ref = _wing_only_row(svc)
    finished = []

    async def slow():
        await asyncio.sleep(0.3)
        finished.append(1)
        return True
    pending["plan"] = [slow]

    async def go():
        reply = await pa.forget_it(UID, _explained(ref.id), svc=svc)
        await asyncio.sleep(0.4)                                          # the shared task keeps running past the caller's budget
        return reply
    assert run(go()) == pa.STORE_DOWN_REPLY
    assert finished == [1] and memory_service.owner_backfill_done() is True
    assert svc._col.rows[ref.id][1]["status"] == "approved"


def test_with_no_chain_registered_the_window_is_store_down(svc, monkeypatch):  # noqa: F811
    import memory_service

    monkeypatch.setattr(memory_service, "_OWNER_BACKFILL_DONE", False)
    ref = _wing_only_row(svc)
    assert run(pa.forget_it(UID, _explained(ref.id), svc=svc)) == pa.STORE_DOWN_REPLY


def test_a_foreign_row_with_the_askers_wing_is_never_listed_in_the_window(svc, pending, listed, loaded):  # noqa: F811
    other = _other_row(svc)
    svc._col.rows[other.id][1]["wing"] = UID
    pending["plan"] = [_backfill_rows(svc)]
    listed.clear()
    loaded.clear()
    assert run(pa.forget_it(UID, _explained(other.id), svc=svc)) == pa.FORGET_NOT_FOUND_REPLY
    assert listed and all(w == {"user_id": UID} and other.id not in ids for w, ids in listed), listed
    assert other.id not in loaded
