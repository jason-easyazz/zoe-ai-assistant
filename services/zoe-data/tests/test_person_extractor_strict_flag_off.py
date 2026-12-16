"""ZOE_PEOPLE_STRICT_ATTACH off: ONE flag read, then main's behaviour - none of the strict-attach helpers run (no lookup,
computation or import), on the same-kind reconcile, the fact path and the edge path."""
from types import SimpleNamespace

import pytest

pytestmark = pytest.mark.ci_safe


import person_extractor as pe
from test_person_extractor_relationship_precision import _open_db

USER = "demo_flagoff_user"
_HELPERS = ("_attach_hold_basis", "_held_edge", "_held_extra", "_is_person_id", "_same_unknown_person",
            "name_context_supports", "_role_on_file", "_stated_roles")


@pytest.fixture
def spied(monkeypatch):
    """Flag reads counted; every strict-attach helper raises when called."""
    reads = []
    monkeypatch.setattr(pe, "strict_attach_enabled", lambda: reads.append(1) or False)

    def _boom(name):
        def f(*a, **k):
            raise AssertionError(f"{name} ran with the flag off")
        return f
    for n in _HELPERS:
        monkeypatch.setattr(pe, n, _boom(n))
    return reads


class _Row(SimpleNamespace):
    pass


@pytest.mark.asyncio
@pytest.mark.parametrize("entity_id", ["0b9f-person-uuid", "slug:ana", None])
async def test_reconcile_flag_off_one_read_and_no_helpers(spied, entity_id):
    row = _Row(id="r1", text="Ana: birthday 3 June", metadata={"pattern_type": "birthday", "entity_id": "slug:ana"})

    class Svc:
        async def list_by_entity(self, user_id, ids):
            return [row]

        async def review(self, *a, **k):
            return None

    await pe._reconcile_same_kind_entity_row(Svc(), "Ana: birthday 4 June", USER, "Ana", entity_id, "birthday", "t")
    assert len(spied) == 1


@pytest.mark.asyncio
async def test_fact_path_flag_off_one_read_and_no_helpers(spied, monkeypatch):
    async def _none(*a, **k):
        return False

    async def _ingest(*a, **k):
        return "m1"

    monkeypatch.setattr(pe, "_opted_out", _none)
    monkeypatch.setattr(pe, "_names_forgotten", _none)
    monkeypatch.setattr(pe, "_ingest_to_mempalace", _ingest)
    db = await _open_db()
    try:
        await pe.apply_person_fact("Ana", "preference", "likes tea", user_id=USER, source="t", db=db)
    finally:
        await db.close()
    assert len(spied) == 1


@pytest.mark.asyncio
async def test_edge_path_flag_off_one_read_and_no_helpers(spied):
    db = await _open_db()
    try:
        n = await pe.process_text("Sarah is Tom's sister", user_id=USER, db=db)
    finally:
        await db.close()
    assert n == 1
    assert len(spied) == 1
