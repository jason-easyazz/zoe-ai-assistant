"""Every forget and the member erase also drop the corrections kept for a digest still in flight (``correction_apply._PENDING``).

An entry holds the member's words, their earlier turns and both values for 30 minutes. No forget reached it, so what had been forgotten
stayed readable in the process. Each path is the real one over a fake collection. Invented names and values."""
from __future__ import annotations

import ast
import asyncio
from pathlib import Path

import pytest

import correction_apply as ca
import correction_open_relation as cor
import turn_forget
import value_correction as vc
from test_correction_open_relation import graph  # noqa: F401  (a fixture: ``store`` asks for it)
from test_correction_verb_phrase import _Audit, _approved, _seed, store  # noqa: F401  (fixture)
from test_memory_implicit_supersede import UID
from test_value_correction_forget import forget_env  # noqa: F401  (fixture)

pytestmark = pytest.mark.ci_safe

OTHER = "member-fx-somebody-else"
TAUGHT = "my grandad Kevin sells beetroot at the weekend market"
ROW = "User's grandad Kevin sells beetroot at the weekend market"
COMPACT = "Kevin: sells beetroot at the weekend market"
KEV = "actually I mixed that up, Kevin sells pumpkins, not beetroot"
# the words of this turn hold the topic, the row stored from it does not (#3156): the forget stops before it changes anything
MONEY, BOAT = "my uncle Corvin is putting money aside for a boat", "User's uncle Corvin is saving up for a boat"


@pytest.fixture
def kept(store, forget_env, monkeypatch):  # noqa: F811
    """A real correction with a digest in flight (``value_correction``'s note, with its callback), one of main's own notes of another session, and another member's."""
    import memory_extractor

    svc, col = store

    async def recent(*_a, **_k):
        return [TAUGHT]
    monkeypatch.setattr(memory_extractor, "_load_recent_user_messages", recent)
    monkeypatch.setattr(ca, "_PENDING", {})
    monkeypatch.setattr(vc, "_CLEARED", {})
    monkeypatch.setenv("ZOE_MEMORY_PHYSICAL_ERASE", "0")
    svc._audit_collection = lambda: _Audit()
    col.delete = lambda ids: [col.rows.pop(i, None) for i in ids]
    turn_forget.reset()
    _seed(svc, ROW, COMPACT)
    turn_forget.note_user_turn(UID, MONEY)
    asyncio.run(svc.ingest(BOAT, user_id=UID, source="turn_digest", status="approved", user_turn_id=min(turn_forget.extractor_turn_ids(MONEY))))
    assert asyncio.run(cor.apply(KEV, UID, "s2", svc=svc, own=KEV)) == 2
    ca.note_correction(UID, "s-main", "bike shop", "pike shop", "it's a bike shop, not a pike shop", ["I manage a pike shop"])
    ca.note_correction(OTHER, "s2", "bike shop", "pike shop", "it's a bike shop, not a pike shop", ["I manage a pike shop"])
    assert [callable(e.fix) for e in ca._PENDING[UID, "s2"]] == [True] and ca._PENDING[UID, "s-main"][0].fix is None
    yield svc, col
    turn_forget.reset()


def _held(user=UID) -> list:
    return sorted(s for u, s in ca._PENDING if u == user)


async def _name(svc):
    import memory_forget_cascade

    await memory_forget_cascade.cascade_forget(UID, "Kevin")


async def _another_name(svc):
    import memory_forget_cascade

    await memory_forget_cascade.cascade_forget(UID, "Quenda")


async def _topic(svc):
    import forget_topic

    res = await forget_topic.forget(svc, UID, "the weekend market")
    assert not res.store_down and not getattr(res, "rows_left", 0)


async def _that(svc):
    import intent_router

    turn_forget.note_user_turn(UID, KEV)
    await intent_router._execute_forget_last(UID)


async def _rows(svc):
    ids = [i for i, (text, _m) in svc._collection().rows.items() if "Kevin" in text]
    assert (await svc.erase_rows(UID, ids, actor="test", reason="synthetic erase"))["rows_removed"]


async def _member(svc):
    await svc.delete_user(UID, actor="test", reason="synthetic erase")


FORGETS = [_name, _another_name, _topic, _that, _rows, _member]


@pytest.mark.parametrize("forget", FORGETS)
def test_a_forget_drops_every_pending_note_of_the_member_and_nobody_elses(kept, forget):
    svc, _col = kept
    assert _held() == ["s-main", "s2"]
    asyncio.run(forget(svc))
    assert _held() == [] and _held(OTHER) == ["s2"]


@pytest.mark.parametrize("forget", FORGETS)
def test_control_without_the_clear_the_words_stay(kept, monkeypatch, forget):
    svc, _col = kept
    monkeypatch.setattr(ca, "clear_pending", lambda _uid: 0)
    asyncio.run(forget(svc))
    assert _held() == ["s-main", "s2"] and ca._PENDING[UID, "s2"][0].utterance == KEV


def test_a_topic_forget_that_changes_nothing_keeps_them(kept):
    """It stops before the first clear and stamps nothing (#3164), so a digest in flight is still corrected."""
    import forget_topic

    svc, col = kept
    before = _approved(col)
    res = asyncio.run(forget_topic.forget(svc, UID, "my uncle's money"))
    assert res.rows_left and not res.store_down and vc._CLEARED == {} and _approved(col) == before
    assert _held() == ["s-main", "s2"]
    assert ca.correct_fact(UID, "s2", COMPACT, TAUGHT).fact == COMPACT.replace("beetroot", "pumpkins")


@pytest.mark.parametrize("who", [None, "", 42, "  "])
def test_a_member_that_cannot_be_read_clears_nobody(kept, who):
    assert ca.clear_pending(who) == 0 and _held() == ["s-main", "s2"]
    assert ca.clear_pending(f" {UID.upper()} ") == 2 and _held() == [] and _held(OTHER) == ["s2"]


# ── STRUCTURE: whoever clears (and so stamps) value_correction's memory clears these too ─────────────────────────

HERE = Path(vc.__file__).resolve().parent


def _calls(fn) -> set:
    return {getattr(c.func, "id", None) or getattr(c.func, "attr", None) for c in ast.walk(fn) if isinstance(c, ast.Call)}


def _functions(source: str) -> list:
    return [n for n in ast.walk(ast.parse(source)) if isinstance(n, (ast.FunctionDef, ast.AsyncFunctionDef))]


def _stampers() -> set:
    """The functions of ``value_correction`` that end in ``_note_clear``, from its own source."""
    fns, out = _functions((HERE / "value_correction.py").read_text(encoding="utf-8")), {"_note_clear"}
    while True:
        more = {f.name for f in fns if _calls(f) & out} | out
        if more == out:
            return out - {"_note_clear"}
        out = more


def _missing(source: str, stampers: set) -> tuple:
    """``(functions that call a stamper of value_correction, those of them that do not clear the pending notes)``."""
    users = []
    for f in _functions(source):
        if any(isinstance(c.func, ast.Attribute) and c.func.attr in stampers and getattr(c.func.value, "id", "") == "value_correction"
               for c in ast.walk(f) if isinstance(c, ast.Call)):
            users.append(f)
    return [f.name for f in users], [f.name for f in users if "clear_pending" not in _calls(f)]


def test_every_function_that_stamps_a_clear_also_drops_the_pending_notes():
    stampers = _stampers()
    assert {"forget_user", "forget_matching", "forget_in_texts", "forget_turns"} <= stampers
    found = []
    for path in [p for d in (HERE, HERE / "routers") for p in sorted(d.glob("*.py")) if p.name != "value_correction.py"]:
        source = path.read_text(encoding="utf-8")
        if any(s in source for s in stampers):
            users, missing = _missing(source, stampers)
            assert missing == [], path.name
            found += users
            assert "from value_correction import forget" not in source, path.name          # the module's name is what is looked for
    assert len(found) >= 6


def test_control_the_structure_check_sees_a_missing_clear():
    source = "async def f(u):\n    import value_correction\n    value_correction.forget_user(u)\n"
    assert _missing(source, _stampers()) == (["f"], ["f"])


def test_the_clear_awaits_nothing_and_imports_nothing():
    """It runs on the event loop, inside the member's memory lock: a dict and no more. And a forget module can import it first."""
    import subprocess
    import sys

    fn = next(f for f in _functions((HERE / "correction_apply.py").read_text(encoding="utf-8")) if f.name == "clear_pending")
    assert isinstance(fn, ast.FunctionDef) and not [n for n in ast.walk(fn) if isinstance(n, (ast.Await, ast.Import, ast.ImportFrom))]
    for first in ("correction_apply", "forget_topic", "memory_forget_cascade", "memory_service", "intent_router"):
        done = subprocess.run([sys.executable, "-c", f"import {first}, correction_apply; correction_apply.clear_pending"], cwd=HERE, capture_output=True, text=True)
        assert done.returncode == 0, done.stderr[-300:]
