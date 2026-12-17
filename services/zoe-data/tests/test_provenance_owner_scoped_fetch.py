"""provenance_answers reads ONLY the acting member's own rows: a row id taken from a reply record or an explained answer is looked up
in the owner's scoped listing (``pa._own_row`` -> ``list_all_rows_strict(user_id=...)``), never fetched by a bare id.

One spy test per read site (explain's ``evidence_for_row``, the fix's twin lookup, ``_finish_superseded``, ``forget_it``): the
store's collection records every id it is asked to load, and an id that belongs to another (invented) member must never appear.
Each site also has its own-row control (the member's own row is still read and used). Synthetic data only, fake Chroma.
"""
from __future__ import annotations

from types import SimpleNamespace

import pytest

import memory_actor
import memory_provenance as mp
import provenance_answers as pa
from test_provenance_answers import NOW, OTHER, ROW_SISTER, SAY_SISTER, UID, _clean, put, run, svc  # noqa: F401 - fixtures

pytestmark = pytest.mark.ci_safe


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
        async def list_all_rows_strict(self, *, user_id, include_expired=False):
            return list(rows)

    assert run(pa._own_row(UID, "demo-scan-0199", Store())) is rows[-1]
    assert touched and loop_thread not in touched, "the scan ran on the event loop thread"


# ── ownership is ``_owns``'s rule over ONE listing: case and surrounding spaces of a row's owner key are ignored ──────────────

ODD_KEY = " " + UID.upper() + " "          # the same member's key, differing in case and surrounding spaces


def _odd_key_row(svc):  # noqa: F811
    """The asker's row whose ``user_id`` is spelled differently while its ``wing`` is the asker's exact key: the store's scoped
    listing returns it (it matches on ``wing``) and only ``_owns``'s normalisation then accepts it as the asker's."""
    ref = put(svc, ROW_SISTER, excerpt=SAY_SISTER)
    meta = svc._col.rows[ref.id][1]
    meta["user_id"] = ODD_KEY
    meta["wing"] = UID
    assert pa._owns(meta, UID) and meta["user_id"] != UID
    return ref


@pytest.fixture
def listings(svc):  # noqa: F811
    """Every owner key the store's scoped listing is asked for, in order."""
    keys: list = []
    real = svc.list_all_rows_strict

    async def spy(*, user_id, include_expired=False):
        keys.append(user_id)
        return await real(user_id=user_id, include_expired=include_expired)
    svc.list_all_rows_strict = spy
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


def test_the_pick_is_owns_rule_not_an_exact_key_match(svc, listings):  # noqa: F811
    """Positive control for the compare: a listed row whose ``user_id`` differs only in case and spaces is the asker's, found by
    the one listing."""
    ref = _odd_key_row(svc)
    ev = run(pa.evidence_for_row(UID, ref.id, svc=svc))
    assert not ev.refusal and ev.wording == ROW_SISTER, ev
    assert listings == [UID], listings


def test_explain_finds_the_askers_row_filed_under_an_odd_case_key(svc):  # noqa: F811
    ref = _odd_key_row(svc)
    ev = run(pa.evidence_for_row(UID, ref.id, svc=svc))
    assert not ev.refusal and ev.wording == ROW_SISTER, ev


def test_correct_finds_the_askers_row_filed_under_an_odd_case_key(svc, monkeypatch):  # noqa: F811
    import correction_apply

    monkeypatch.setenv("ZOE_CORRECTION_APPLY", "1")
    ref = _odd_key_row(svc)
    applied = []

    async def apply(user_id, row_id, new, **_kw):
        applied.append((row_id, new))
        return SimpleNamespace(reply="Fixed.")
    monkeypatch.setattr(correction_apply, "apply_row_correction", apply)
    assert run(pa.fix(UID, "s1", "no, it's Tuesday", "Tuesday", _explained(ref.id), svc=svc)) == "Fixed."
    assert applied == [(ref.id, ROW_SISTER.replace("Thursday", "Tuesday"))]


def test_forget_finds_the_askers_row_filed_under_an_odd_case_key(svc):  # noqa: F811
    """The forget REACHES the row (it asks the store to reject that id) and is never answered "not found" or "gone". Whether the
    store's own write wall then accepts a row filed under an odd-case key is the store's rule, unchanged here."""
    ref = _odd_key_row(svc)
    asked = []
    real_review = svc.review

    async def review(rid, **kw):
        asked.append(rid)
        return await real_review(rid, **kw)
    svc.review = review
    reply = run(pa.forget_it(UID, _explained(ref.id), svc=svc))
    assert ref.id in asked, (asked, reply)
    assert reply != pa.FORGET_NOT_FOUND_REPLY and "gone" not in reply, reply


def test_a_forget_that_finds_nothing_is_never_spoken_as_gone(svc):  # noqa: F811
    reply = run(pa.forget_it(UID, _explained("demo-no-such-row"), svc=svc))
    assert reply == pa.FORGET_NOT_FOUND_REPLY and "gone" not in reply


# ── the asker's row filed under another spelling of their key in BOTH owner fields: the metadata-only fallback ───────────────

def _padded_row(svc):  # noqa: F811
    """The asker's row with ``user_id`` AND ``wing`` both padded and mixed-case: the exact-key listing never returns it."""
    ref = put(svc, ROW_SISTER, excerpt=SAY_SISTER)
    meta = svc._col.rows[ref.id][1]
    meta["user_id"] = meta["wing"] = "  " + UID[:1].upper() + UID[1:].lower() + " "
    assert pa._owns(meta, UID) and meta["user_id"] != UID and meta["wing"] != UID
    return ref


def test_forget_it_reaches_the_askers_row_under_a_padded_mixed_case_owner_and_wing(svc, by_id):  # noqa: F811
    """The forget FINDS the row (metadata-only ownership read first) and asks the store to reject THAT id - as main did after its
    bare read. The store's own write wall then judges the reject: ``review``'s authority check compares the acting member with the
    row's owner key exactly, so today it refuses this row (``None``) and the reply is the store-down one, never "not found" and
    never "forgot" - main's outcome for the same row, unchanged here."""
    ref = _padded_row(svc)
    assert ref.id not in {r.id for r in run(svc.list_all_rows_strict(user_id=UID, include_expired=True))}   # the listing misses
    by_id.clear()
    asked = []
    real_review = svc.review

    async def review(rid, **kw):
        asked.append((rid, kw.get("decision")))
        return await real_review(rid, **kw)
    svc.review = review
    reply = run(pa.forget_it(UID, _explained(ref.id), svc=svc))
    assert (ref.id, "reject") in asked, (asked, reply)
    assert reply != pa.FORGET_NOT_FOUND_REPLY and "gone" not in reply, reply
    assert by_id[0] == (ref.id, ("metadatas",)), by_id                    # ownership read first, metadata only


def test_explain_reaches_the_askers_row_under_a_padded_mixed_case_owner_and_wing(svc):  # noqa: F811
    ref = _padded_row(svc)
    ev = run(pa.evidence_for_row(UID, ref.id, svc=svc))
    assert not ev.refusal and ev.wording == ROW_SISTER, ev


def test_a_foreign_id_gets_the_plain_miss_and_only_its_metadata_is_read(svc, by_id):  # noqa: F811
    """The fallback's ownership check reads ONE row's metadata, never its words; a foreign row is answered exactly as no row."""
    other = _other_row(svc)
    before = dict(svc._col.rows[other.id][1])
    by_id.clear()
    assert run(pa.evidence_for_row(UID, other.id, svc=svc)).refusal == pa.NOT_FOUND_REPLY
    assert run(pa.evidence_for_row(UID, "demo-no-such-row", svc=svc)).refusal == pa.NOT_FOUND_REPLY
    assert [r for r in by_id if r[0] == other.id] == [(other.id, ("metadatas",))], by_id
    by_id.clear()
    assert run(pa.forget_it(UID, _explained(other.id), svc=svc)) == pa.FORGET_NOT_FOUND_REPLY
    assert run(pa.forget_it(UID, _explained("demo-no-such-row"), svc=svc)) == pa.FORGET_NOT_FOUND_REPLY
    assert all(inc == ("metadatas",) for _i, inc in by_id), by_id
    assert svc._col.rows[other.id][1] == before
