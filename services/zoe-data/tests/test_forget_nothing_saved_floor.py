"""A forget that matched nothing never says "nothing saved" while the member's own rows name what they named (#3156).

The class (invented wording): a member said "my neighbour Orlith is secretly saving for a wooden boat"; the capture stored it in
Zoe's words; next turn "forget what I said about Orlith saving up" routed as an ENTITY forget of the whole phrase, the strict
whole-phrase match found nothing, recall served nothing near those words (a squared-L2 distance past ``recall_gate.SIM_BEST``),
and the reply was "I don't have anything saved about Orlith saving up" - false, the row was still stored and served.

Pinned here (``forget_topic.nothing_saved_floor``): when no row matched and recall serves nothing near, a not-forgotten row of the
member's own (or a recent turn of theirs) that names the LEADING part of the words ("Orlith", "neighbour") turns the reply into one
fixed sentence - she could not tell which memory, nothing was removed, the Memories page lists them. Nothing is deleted, nothing is
quoted. Every "nothing saved" reply of the chat forget is in one inventory, so a new one cannot skip the floor.

Every behaviour case drives the real typed path (``intent_router.detect_intent`` -> ``execute_intent``) against a real
``MemoryService`` over the in-memory collection of ``test_forget_reworded_entity`` (search distances set per row). Invented names.
"""
from __future__ import annotations

import ast
import asyncio
import pathlib
import re

import pytest

import forget_topic
import intent_router
import memory_forgotten
import memory_service
import turn_forget
from test_forget_reworded_entity import FAR, _seed, _status, svc  # noqa: F401  (svc: fixture)
from test_value_correction_forget import forget_env  # noqa: F401  (fixture)

pytestmark = pytest.mark.ci_safe

A = "member-fx-reworded-a"
B = "member-fx-reworded-b"
SAID = "my neighbour Orlith is secretly saving for a wooden boat"
STORED = "User's neighbour Orlith is secretly saving for a wooden boat"
#: names Orlith and shares no other word with the forget: the one-row forget (test_forget_reworded_name_one_row) never takes it
BEES = "User's neighbour Orlith keeps bees on the shed roof"
ASK = "forget what I said about Orlith saving up"
ENTITY_NOTHING = "I don't have anything saved about Orlith saving up."
TOPIC_NOTHING = "I couldn't find anything saved about that, so nothing was changed."
LEDGER_SALT = "unit-test-floor-ledger-salt-0123456789"


def _say(text: str, user: str = A) -> str:
    intent = intent_router.detect_intent(text, log_miss=False, user_id=user)
    assert intent is not None and intent.name == "memory_forget_entity", intent
    return asyncio.run(intent_router.execute_intent(intent, user))


def _quotes_nothing(reply: str) -> bool:
    return not any(w in reply.lower() for w in ("boat", "wooden", "secretly", "library", "bees", "shed"))


# ── the reproduction: the entity path ─────────────────────────────────────────────────────────────────────────────────────────────

def test_the_reworded_entity_forget_says_it_cannot_tell_and_removes_nothing(svc):
    _seed(svc, "r-boat", BEES, dist=FAR)
    reply = _say(ASK)
    assert reply.startswith(forget_topic.CANT_TELL_REPLY), reply
    assert "anything saved" not in reply and _quotes_nothing(reply), reply
    assert _status(svc, "r-boat") == "approved"                       # nothing deleted on that alone


def test_nothing_naming_the_word_still_says_nothing_saved(svc):
    _seed(svc, "r-job", "Pellam works at the library", dist=FAR)      # the control: no row names Orlith
    assert _say(ASK).startswith(ENTITY_NOTHING)
    assert _status(svc, "r-job") == "approved"


# ── the topic path's nothing-found reply follows the same floor ───────────────────────────────────────────────────────────────────

@pytest.mark.parametrize("ask", ["forget what I said about my neighbour saving up", "forget that Orlith is saving up for a boat"])
def test_the_topic_forget_that_matched_nothing_says_it_cannot_tell(svc, ask):
    _seed(svc, "r-boat", STORED, dist=FAR, source_excerpt=SAID)
    reply = _say(ask)
    assert reply.startswith(forget_topic.CANT_TELL_REPLY) and _quotes_nothing(reply), reply
    assert _status(svc, "r-boat") == "approved"


@pytest.mark.parametrize("ask", ["forget what I said about my neighbour saving up", "forget that Orlith is saving up for a boat"])
def test_the_topic_control_with_nothing_naming_it_still_finds_nothing(svc, ask):
    _seed(svc, "r-job", "Pellam works at the library", dist=FAR)
    assert _say(ask).startswith(TOPIC_NOTHING)


# ── owner scope and the forget walls ──────────────────────────────────────────────────────────────────────────────────────────────

def test_another_members_row_never_counts(svc):
    _seed(svc, "r-b-boat", STORED, owner=B, dist=FAR, visibility="family", source_excerpt=SAID)
    assert _say(ASK).startswith(ENTITY_NOTHING)
    assert _status(svc, "r-b-boat") == "approved"


def test_the_members_own_row_is_the_control_for_owner_scope(svc):
    _seed(svc, "r-b-boat", STORED, owner=B, dist=FAR, visibility="family")
    _seed(svc, "r-a-boat", BEES, owner=A, dist=FAR)
    assert _say(ASK).startswith(forget_topic.CANT_TELL_REPLY)


def test_a_row_naming_something_already_forgotten_never_counts(svc, monkeypatch):
    monkeypatch.setenv(memory_forgotten.SALT_ENV, LEDGER_SALT)
    asyncio.run(memory_forgotten.add(A, "Orlith"))                     # forgotten earlier; this row was left behind
    _seed(svc, "r-left", BEES, dist=FAR)
    assert _say(ASK).startswith(ENTITY_NOTHING)


def test_the_same_row_without_the_ledger_entry_is_the_control(svc, monkeypatch):
    monkeypatch.setenv(memory_forgotten.SALT_ENV, LEDGER_SALT)
    _seed(svc, "r-left", BEES, dist=FAR)
    assert _say(ASK).startswith(forget_topic.CANT_TELL_REPLY)


# ── said, not filed yet ───────────────────────────────────────────────────────────────────────────────────────────────────────────

def test_a_recent_turn_with_nothing_stored_yet_cannot_tell(svc):
    turn_forget.note_user_turn(A, SAID)
    turn_forget.note_user_turn(A, ASK)                                 # the forget itself is noted too: it never counts
    reply = _say(ASK)
    assert reply.startswith(forget_topic.CANT_TELL_REPLY) and _quotes_nothing(reply), reply


def test_only_the_forget_command_noted_is_the_control(svc):
    turn_forget.note_user_turn(A, ASK)
    assert _say(ASK).startswith(ENTITY_NOTHING)


# ── a bare true name keeps main's replies ─────────────────────────────────────────────────────────────────────────────────────────

def test_a_bare_true_name_with_nothing_saved_is_unchanged(svc):
    _seed(svc, "r-job", "Pellam works at the library", dist=FAR)
    assert _say("forget everything about Orlith").startswith("I don't have anything saved about Orlith.")


def test_a_bare_true_name_said_just_now_is_unchanged(svc):
    """The bare name's own tombstone (and ledger) wall the late capture, so "nothing saved" stays true: main's reply."""
    turn_forget.note_user_turn(A, SAID)
    assert _say("forget everything about Orlith").startswith("I don't have anything saved about Orlith.")


def test_a_bare_true_name_with_a_row_is_mains_forget(svc):
    _seed(svc, "r-boat", STORED, dist=FAR)
    assert _say("forget everything about Orlith").startswith("Okay — I've forgotten 1 thing about Orlith.")
    assert _status(svc, "r-boat") == "archived"


# ── a check that could not run is never "nothing saved" ──────────────────────────────────────────────────────────────────────────

def test_an_unreadable_store_under_the_floor_is_never_nothing_saved(svc, monkeypatch):
    _seed(svc, "r-boat", STORED, dist=FAR)

    async def down(*_a, **_k):
        raise memory_service.MemoryServiceError("store down")

    assert asyncio.run(forget_topic.nothing_saved_floor(svc, A, "Orlith saving up")) == forget_topic.CANT_TELL_REPLY   # control
    monkeypatch.setattr(svc, "list_by_status", down)
    assert asyncio.run(forget_topic.nothing_saved_floor(svc, A, "Orlith saving up")) == forget_topic.RECALL_UNREADABLE


@pytest.mark.parametrize("words,lead", [("Orlith saving up", "Orlith"), ("Mary Jane's bike", "Mary Jane"),
                                        ("my neighbour saving up", "neighbour"), ("Marlo's savings", "Marlo"),
                                        ("the kayak fund", "kayak"), ("all of the things", "")])
def test_the_leading_part(words, lead):
    assert forget_topic.lead_words(words) == lead


# ── the inventory: every "nothing saved" reply of the chat forget goes through the floor ──────────────────────────────────────────

_NOTHING_RE = re.compile(r"\b(?:anything|nothing)\s+(?:is\s+|was\s+)?(?:saved|stored)\b|\bnothing\s+to\s+forget\b", re.IGNORECASE)
_HERE = pathlib.Path(__file__).resolve().parent.parent
#: (module, enclosing function) of every reply literal saying nothing is saved, and the function that must ask the floor before it
#: can be said. ``<module>`` RECALL_UNREADABLE is "I can't say nothing is saved": not a claim, never floored.
_INVENTORY = {("intent_router", "execute_intent"): "execute_intent", ("forget_topic", "reply"): "_general",
              ("forget_topic", "<module>"): None}


def _nothing_literals(source: str) -> set:
    """``{enclosing function}`` of every non-docstring string literal in ``source`` saying nothing is saved. Pure."""
    tree = ast.parse(source)
    docs = {id(n.body[0].value) for n in ast.walk(tree)
            if isinstance(n, (ast.Module, ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)) and n.body
            and isinstance(n.body[0], ast.Expr) and isinstance(getattr(n.body[0], "value", None), ast.Constant)}
    found: set = set()

    def visit(node, fn):
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
            fn = node.name
        if isinstance(node, ast.Constant) and isinstance(node.value, str) and id(node) not in docs and _NOTHING_RE.search(node.value):
            found.add(fn)
        for child in ast.iter_child_nodes(node):
            visit(child, fn)

    visit(tree, "<module>")
    return found


def _calls_floor(source: str, fn: str) -> bool:
    for node in ast.walk(ast.parse(source)):
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)) and node.name == fn:
            return any(isinstance(c, ast.Call) and getattr(c.func, "attr", getattr(c.func, "id", "")) == "nothing_saved_floor"
                       for c in ast.walk(node))
    return False


def test_every_nothing_saved_reply_is_in_the_inventory_and_asks_the_floor():
    for mod in ("intent_router", "forget_topic"):
        src = (_HERE / f"{mod}.py").read_text()
        for fn in _nothing_literals(src):
            assert (mod, fn) in _INVENTORY, (f"{mod}.{fn} says nothing is saved without the floor: ask "
                                             "forget_topic.nothing_saved_floor first and add it to _INVENTORY")
            guard = _INVENTORY[(mod, fn)]
            assert guard is None or _calls_floor(src, guard), (mod, fn, guard)


def test_the_inventory_scan_flags_a_new_reply_which_is_its_control():
    planted = ("async def new_forget(user_id):\n    \"\"\"Nothing saved here is a docstring.\"\"\"\n"
               "    return \"I don't have anything saved about that.\"\n")
    assert _nothing_literals(planted) == {"new_forget"}
    assert ("forget_topic", "new_forget") not in _INVENTORY and not _calls_floor(planted, "new_forget")
