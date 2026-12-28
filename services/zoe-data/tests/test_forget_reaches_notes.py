"""A forget that NAMES a note reaches the note; a general topic forget never deletes one and never says a bare "forgotten" while
the member's own notes still say it (live test 2026-12-06: "forget the note about ..." erased only the memory row about making the
note, replied "Done - I forgot", and note_search read the note back, secret included, thirty seconds later).

The notes live in the notes-and-journal scenarios' SQLite world (``notes_journal_scenarios.World``: the ``notes`` table in its 0001
shape behind the pooled ``?`` handle); the delete is the REAL brain ``note_delete`` tool (``mcp_server.handle_tool`` ->
``note_service.tool_delete_note_record``) and the read-back is the real ``note_search`` tool. The memory side of the forget
(``forget_topic.forget``) is stubbed to a ``Result``: its own suites pin it. Invented ids and words only.

Negative controls (in this file): ``test_control_a_skipped_delete_is_read_back`` replaces the delete with one that reports success
and deletes nothing; the same read-back the live case asserts on then still finds the note. ``test_control_a_soft_delete_leaves_the_
words_in_the_raw_row`` removes the blanking (the plain soft delete): the raw row still holds the words. By hand (2026-12-06): the
earlier-deleted rows left out of ``forget_topic._split`` -> ``test_a_note_deleted_earlier_has_its_words_erased_by_a_later_forget``
fails (both); ``category`` left out of the erase statement -> the raw-row and category tests fail; the matched revision dropped
from the erase's WHERE -> ``test_a_note_changed_between_the_match_and_the_erase_is_left_alone`` fails (the recipe is erased).
"""
from __future__ import annotations

import asyncio
import contextlib

import pytest

import forget_topic
import intent_router

pytestmark = pytest.mark.ci_safe

A, B = "member-a", "member-b"
LIVE = "forget the note about the shed router wifi password"


def run(coro):
    return asyncio.run(coro)


@pytest.fixture
def world(monkeypatch):
    import calendar_scenarios
    import db_compat
    import mcp_server
    import notes_journal_scenarios

    log: list = []
    w = notes_journal_scenarios.World(log)
    w.log = log

    @contextlib.asynccontextmanager
    async def pooled():
        yield w.db

    monkeypatch.setattr(db_compat, "get_compat_db", pooled)
    monkeypatch.setattr(mcp_server, "_pg_get_db", pooled)
    w.con.execute("DELETE FROM notes")
    w.con.commit()
    try:
        yield w
    finally:
        w.con.close()
        calendar_scenarios._restore()


def _note(w, note_id, user_id, title, content, visibility="personal"):
    w.con.execute("INSERT INTO notes (id, user_id, title, content, visibility) VALUES (?, ?, ?, ?, ?)",
                  (note_id, user_id, title, content, visibility))
    w.con.commit()


def _live_ids(w) -> set:
    return {r[0] for r in w.con.execute("SELECT id FROM notes WHERE deleted = 0")}


def _search(w, user_id, query) -> list:
    import mcp_server

    return run(mcp_server._execute_tool(w.db, "note_search", {"query": query}, {"user_id": user_id}))["notes"]


@pytest.fixture
def memory(monkeypatch):
    """The memory side: a stub ``forget`` returning ``memory.res`` (one row forgotten unless a test sets another)."""
    import memory_service

    class M:
        res = forget_topic.Result(found=1, forgotten=1, preview="User created note titled 'the shed router'")
        calls: list = []
        refusal = None             # what the dry check (``_refusal``) answers: None = the forget would run

    async def fake(svc, user_id, topic, *, acting=None, also=None):
        M.calls.append((user_id, topic))
        return M.res

    async def dry(svc, user_id, topic, also=None):
        return M.refusal

    monkeypatch.setattr(forget_topic, "forget", fake)
    monkeypatch.setattr(forget_topic, "_refusal", dry)
    monkeypatch.setattr(memory_service, "get_memory_service", lambda: object())
    monkeypatch.setattr(memory_service, "is_guest_memory_user", lambda _u: False)
    return M


def _say(text, user_id=A):
    intent = intent_router.detect_intent(text, log_miss=False)
    assert intent.name == "memory_forget_entity" and intent.slots.get("topic"), intent
    return run(forget_topic.execute(user_id, intent.slots["topic"], note=bool(intent.slots.get("note")),
                                     many=bool(intent.slots.get("many"))))


# ── the live case ────────────────────────────────────────────────────────────────────────────────────────────────────

def test_the_live_case_deletes_the_note_and_search_finds_nothing(world, memory):
    _note(world, "n-shed", A, "the shed router", "wifi password is plover-42")
    assert _search(world, A, "shed router")                                   # the precondition: the note reads back
    reply = _say(LIVE)
    assert "n-shed" not in _live_ids(world)                                   # soft-deleted by the real tool
    assert _search(world, A, "shed router") == [] and _search(world, A, "plover") == []
    assert reply.startswith("Done — I deleted your note about the shed router wifi password")
    assert "forgot what I'd remembered" in reply and "n-shed" not in reply and "plover" not in reply
    assert memory.calls[-1] == (A, "the shed router wifi password")         # the memory of it is forgotten too


def _raw(w, note_id) -> dict:
    """The RAW row, deleted or not: what is still in the table, whatever the active-row reads say."""
    return dict(w.con.execute("SELECT title, content, tags, category, deleted FROM notes WHERE id = ?", (note_id,)).fetchone())


def _words_left(w, *words) -> list:
    """Every value, in any column of any row, still holding one of ``words``."""
    return [v for r in w.con.execute("SELECT * FROM notes") for v in tuple(r) if any(x in str(v) for x in words)]


def test_the_forgotten_note_s_words_are_gone_from_the_raw_row(world, memory):
    _note(world, "n-shed", A, "the shed router", "wifi password is plover-42")
    world.con.execute("UPDATE notes SET tags = 'router,wifi', category = 'router stuff' WHERE id = 'n-shed'")
    world.con.commit()
    _say(LIVE)
    row = _raw(world, "n-shed")
    assert row["deleted"] == 1 and not row["title"] and not row["content"] and not row["tags"], row
    assert row["category"] == "general", row                                  # back to the column default: no typed word left
    assert not _words_left(world, "plover", "router")                         # no column of any row keeps a word of it


def _soft_delete(w, user_id, note_id):
    """The ordinary delete (the brain's note_delete, no erase): the row is hidden and keeps its words."""
    import mcp_server

    assert run(mcp_server._execute_tool(w.db, "note_delete", {"note_id": note_id}, {"user_id": user_id}))["status"] == "deleted"


@pytest.mark.parametrize("how", ["named", "general"])
def test_a_note_deleted_earlier_has_its_words_erased_by_a_later_forget(world, memory, how):
    _note(world, "n-old", A, "the shed router", "wifi password is plover-42")
    world.con.execute("UPDATE notes SET tags = 'wifi', category = 'router stuff' WHERE id = 'n-old'")
    world.con.commit()
    _soft_delete(world, A, "n-old")
    assert "plover" in _raw(world, "n-old")["content"]                       # the precondition: the soft delete kept the words
    reply = _say(LIVE) if how == "named" else run(forget_topic.execute(A, "the shed router"))
    row = _raw(world, "n-old")
    assert not row["title"] and not row["content"] and not row["tags"] and row["category"] == "general", row
    assert not _words_left(world, "plover", "router")
    assert "deleted your" not in reply and "notes still mention" not in reply   # residue, never "your note" to ask about
    if how == "general":
        assert reply == forget_topic.reply(memory.res, "the shed router")


def test_an_old_deleted_note_that_cannot_be_cleared_is_said(world, memory, monkeypatch):
    async def no(*_a, **_k):
        return "failed"

    _note(world, "n-old", A, "the shed router", "wifi password is plover-42")
    _soft_delete(world, A, "n-old")
    monkeypatch.setattr(forget_topic, "_delete_note", no)
    reply = run(forget_topic.execute(A, "the shed router"))
    assert reply.endswith("An old note you'd deleted still holds it and I couldn't clear it just now - say it again in a minute.")


def test_the_brain_s_note_delete_still_finds_no_deleted_note(world):
    import mcp_server

    _note(world, "n-old", A, "the shed router", "wifi password is plover-42")
    _soft_delete(world, A, "n-old")
    out = run(mcp_server._execute_tool(world.db, "note_delete", {"note_id": "n-old"}, {"user_id": A}))
    assert "not found" in out["error"] and "plover" in _raw(world, "n-old")["content"]


def test_another_member_s_deleted_note_is_never_touched(world, memory):
    _note(world, "n-b", B, "the shed router", "wifi password is plover-42", visibility="family")
    _soft_delete(world, B, "n-b")
    reply = _say(LIVE)
    assert _raw(world, "n-b")["content"] == "wifi password is plover-42" and "shared note" not in reply


def test_a_topic_only_in_the_category_is_found_and_erased(world, memory):
    _note(world, "n-cat", A, "spare key", "under the blue pot")
    world.con.execute("UPDATE notes SET category = 'shed router' WHERE id = 'n-cat'")
    world.con.commit()
    reply = _say("forget the note about the shed router")
    row = _raw(world, "n-cat")
    assert row["deleted"] == 1 and row["category"] == "general" and not row["content"], row
    assert reply.startswith("Done — I deleted your note about the shed router")


def test_control_a_soft_delete_leaves_the_words_in_the_raw_row(world, memory, monkeypatch):
    """The control: the blanking step removed (the delete runs as the plain soft delete). The note leaves every read, yet the raw
    row still holds the words - exactly what the test above rules out."""
    import note_service

    real = note_service.tool_delete_note_record

    async def soft(*a, erase=False, expect=None, **k):
        return await real(*a, **k)

    monkeypatch.setattr(note_service, "tool_delete_note_record", soft)
    _note(world, "n-shed", A, "the shed router", "wifi password is plover-42")
    _say(LIVE)
    assert _search(world, A, "plover") == [] and "plover" in _raw(world, "n-shed")["content"]


def test_the_brain_s_own_note_delete_still_only_soft_deletes(world):
    import mcp_server

    _note(world, "n-shed", A, "the shed router", "wifi password is plover-42")
    out = run(mcp_server._execute_tool(world.db, "note_delete", {"note_id": "n-shed"}, {"user_id": A}))
    assert out["status"] == "deleted" and _raw(world, "n-shed")["content"] == "wifi password is plover-42"


def test_a_tool_call_cannot_ask_for_the_erase(world):
    """The erase is the forget's alone: ``_erase`` must be the in-process token, which no JSON argument can be. A model or MCP
    client that sends ``"_erase": true`` gets the ordinary soft delete."""
    import mcp_server

    _note(world, "n-shed", A, "the shed router", "wifi password is plover-42")
    out = run(mcp_server._execute_tool(world.db, "note_delete", {"note_id": "n-shed", "_erase": True}, {"user_id": A}))
    assert out["status"] == "deleted" and _raw(world, "n-shed")["content"] == "wifi password is plover-42"


def test_control_a_skipped_delete_is_read_back(world, memory, monkeypatch):
    """The control: a delete that says yes and does nothing. The live case's read-back sees the note, so that test is not
    vacuous."""
    async def says_yes(_user_id, _note, **_k):
        return "deleted"

    monkeypatch.setattr(forget_topic, "_delete_note", says_yes)
    _note(world, "n-shed", A, "the shed router", "wifi password is plover-42")
    _say(LIVE)
    assert _search(world, A, "shed router")


# ── which notes go ───────────────────────────────────────────────────────────────────────────────────────────────────

def test_two_own_notes_go_others_and_unrelated_stay(world, memory):
    _note(world, "n-1", A, "shed router", "the old one blinks")
    _note(world, "n-2", A, "spare key", "under the shed router shelf", visibility="family")      # A's own household note
    _note(world, "n-3", A, "the garden hose", "replace in spring")                              # A's, another topic
    _note(world, "n-4", B, "shed router", "reboot weekly", visibility="family")                 # B's, shared with A
    _note(world, "n-5", B, "shed router", "B's private one")                                    # B's, private: unseen by A
    reply = _say("delete my notes about the shed router")
    assert _live_ids(world) == {"n-3", "n-4", "n-5"}
    assert "deleted your 2 notes about the shed router" in reply
    assert "A shared note still mentions it" in reply and "isn't yours" in reply
    assert "member-b" not in reply and "n-4" not in reply


@pytest.mark.parametrize("how", ["refused", "raises"])
def test_a_refused_or_failing_delete_is_never_called_forgotten(world, memory, monkeypatch, how):
    import note_service

    async def refuse(*_a, **_k):
        raise note_service.NoteRefused("adults_only") if how == "refused" else RuntimeError("store down")

    monkeypatch.setattr(note_service, "tool_delete_note_record", refuse)
    _note(world, "n-shed", A, "the shed router", "wifi password is plover-42")
    memory.calls.clear()
    reply = _say(LIVE)
    assert "n-shed" in _live_ids(world)
    assert "still in Notes" in reply
    low = reply.lower()
    assert "forgot" not in low and "deleted your" not in low and not reply.startswith("Done")
    assert memory.calls == []                                                 # nothing forgotten while the note is there


def test_no_own_note_says_so_and_still_forgets_the_memory(world, memory):
    reply = _say("forget the note about the shed router")
    assert reply.startswith("I couldn't find a note of yours about the shed router.") and "forgotten what I'd remembered" in reply


# ── a general topic forget ───────────────────────────────────────────────────────────────────────────────────────────

def test_a_general_forget_keeps_the_note_and_says_it_is_still_there(world, memory):
    _note(world, "n-shed", A, "the shed router", "wifi password is plover-42")
    reply = run(forget_topic.execute(A, "the shed router"))
    assert "n-shed" in _live_ids(world)
    on_main = forget_topic.reply(memory.res, "the shed router")
    assert reply.startswith(on_main) and reply != on_main
    assert "One of your notes still mentions it" in reply and "'delete my note about the shed router'" in reply
    offered = "delete my note about the shed router"                          # the phrase offered really is a named-note forget
    assert forget_topic.names_note(offered) and forget_topic.parse(offered) == "the shed router"


def test_a_general_forget_with_no_matching_note_is_as_on_main_and_costs_one_query(world, memory):
    _note(world, "n-3", A, "the garden hose", "replace in spring")
    world.log.clear()
    reply = run(forget_topic.execute(A, "the shed router"))
    assert reply == forget_topic.reply(memory.res, "the shed router")
    assert [e for e in world.log if e[0] == "sql"] and len([e for e in world.log if e[0] == "sql"]) == 1


def test_a_general_forget_whose_notes_cannot_be_read_says_so(world, memory, monkeypatch):
    async def down(*_a, **_k):
        raise RuntimeError("pool down")

    monkeypatch.setattr(forget_topic, "_topic_notes", down)
    reply = run(forget_topic.execute(A, "the shed router"))
    assert reply == forget_topic.reply(memory.res, "the shed router") + " I couldn't check your notes just now, so one may still mention it."


def _statements(w) -> tuple:
    """(reads, writes) the notes store saw."""
    sql = [e[1] for e in w.log if e[0] == "sql"]
    writes = [q for q in sql if q.startswith("UPDATE")]
    return len(sql) - len(writes), len(writes)


def test_a_forget_that_did_not_run_writes_no_notes(world, memory):
    memory.res = forget_topic.Result(store_down=True)
    _note(world, "n-shed", A, "the shed router", "wifi password")
    _soft_delete(world, A, "n-shed")
    world.log.clear()
    reply = run(forget_topic.execute(A, "the shed router"))
    assert reply == forget_topic.reply(memory.res, "the shed router") and _statements(world) == (1, 0)
    assert "wifi" in _raw(world, "n-shed")["content"]


# ── the cost of an ordinary topic forget is bounded (review round 4) ─────────────────────────────────────────────────

@pytest.mark.parametrize("old,cap,writes,more", [(0, 20, 0, False), (3, 20, 3, False), (3, 2, 2, True)])
def test_earlier_deleted_notes_cost_at_most_the_cap(world, memory, monkeypatch, old, cap, writes, more):
    """One read always; one compare-and-erase (after its lookup) per earlier-deleted matching note, at most ``RESIDUE_CAP``; the
    rest are said, never a bare "forgotten"."""
    monkeypatch.setattr(forget_topic, "RESIDUE_CAP", cap)
    for i in range(old):
        _note(world, f"n-old{i}", A, "the shed router", f"old text {i}")
        _soft_delete(world, A, f"n-old{i}")
    world.log.clear()
    reply = run(forget_topic.execute(A, "the shed router"))
    assert _statements(world) == (1 + writes, writes)                          # each write's lookup is the tool's own read
    assert len([i for i in range(old) if not _raw(world, f"n-old{i}")["content"]]) == writes
    assert reply.endswith("More old notes you'd deleted still hold it - say it again and I'll clear the rest.") == more
    if not old:
        assert reply == forget_topic.reply(memory.res, "the shed router")


# ── which words name a note ──────────────────────────────────────────────────────────────────────────────────────────

@pytest.mark.parametrize("text,topic,many", [
    (LIVE, "the shed router wifi password", False),
    ("delete my note about the shed router", "the shed router", False),
    ("forget my notes about the shed router", "the shed router", True),
    ("remove the note about the shed router", "the shed router", False),
    ("please delete all my notes about the garden hose", "the garden hose", True),
    ("ok forget that note about the shed router", "the shed router", False),
    ("forget all my note about the shed router", "the shed router", False),     # a determiner alone never makes it plural
    ("delete all the note about the shed router", "the shed router", False),
    ("forget those notes about the shed router", "the shed router", True),
])
def test_named_note_forgets(text, topic, many):
    assert forget_topic.names_note(text) and forget_topic.names_notes_plural(text) is many
    intent = intent_router.detect_intent(text, log_miss=False)
    assert intent.name == "memory_forget_entity" and intent.slots == {"topic": topic, "note": True, **({"many": True} if many else {})}


@pytest.mark.parametrize("text", [
    "make a note to forget the milk",
    "don't forget the note for the plumber",
    "forget it",
    "note that I forgot my keys",
    "forget about the note",
    "don't remember the note about the shed router",
    "forget what I told you about the shed router",
    "stop saving the notes about the shed router",
    "remind me to delete the note about the shed router",
    "what's in my note about the shed router",
    "delete the note",
    "forget the notebook about the shed",
    "add a note about forgetting the shed router",
    "forget that I wrote a note about the shed router",
    "I forgot the note about the shed router",
    "forget the thing about the shed router",
])
def test_these_never_delete_a_note(text):
    assert not forget_topic.names_note(text)
    intent = intent_router.detect_intent(text, log_miss=False)
    assert not (intent and intent.slots.get("note")), intent


# ── another keyword inside the topic claims the words ("panel status"): the forget route still reads the note ────────────

@pytest.fixture
def route(monkeypatch):
    """``forget_route.answer`` with the real ``execute_intent``: what the topic forget was asked. Only the brain's session and prefix are stubbed."""
    import forget_redact

    async def nothing(*_a, **_k):
        return None

    real, asked = forget_topic.execute, []

    async def execute(user_id, topic, **kw):
        asked.append((topic, kw["note"], kw["many"]))
        return await real(user_id, topic, **kw)

    monkeypatch.setattr(intent_router, "_note_forget_session", nothing)
    monkeypatch.setattr(forget_redact, "roster_forget", nothing)
    monkeypatch.setattr(forget_topic, "execute", execute)
    return asked


@pytest.mark.parametrize("text,many", [
    ("delete my note about panel status", False),
    ("could you please delete the note about panel status?", False),
    ("delete my notes about panel status", True),
    ("Zoe, forget all my notes about panel status please", True),
])
def test_a_note_forget_whose_words_another_keyword_claims_deletes_the_notes(world, memory, route, text, many):
    import forget_route

    found = intent_router.detect_intent(forget_route._normalise(text), log_miss=False)
    assert found.name != "memory_forget_entity", "the precondition: another keyword claims the words"
    _note(world, "n-1", A, "panel status", "the hall one is plover-42")
    if many:
        _note(world, "n-2", A, "panel status again", "the shed one is plover-43")
    _note(world, "n-other", A, "garden hose", "buy a washer")
    _note(world, "n-theirs", B, "panel status", "theirs")
    out = run(forget_route.answer(text, A))
    assert route == [("panel status", True, many)], "the forget of the named notes ran, not the general topic forget"
    assert _live_ids(world) == {"n-other", "n-theirs"} and _search(world, A, "plover") == []
    assert "deleted" in out.reply and out.forget_claimed


def test_a_topic_another_keyword_claims_deletes_no_note_it_does_not_name(world, memory, route):
    import forget_route

    _note(world, "n-1", A, "panel status", "the hall one is plover-42")
    run(forget_route.answer("forget what I told you about panel status", A))
    assert route == [("panel status", False, False)] and _live_ids(world) == {"n-1"}


# ── erase only the exact revision matched (outside audit, 2026-12-06) ────────────────────────────────────────────────
# The race, made deterministic: the step between the match (``_topic_notes``) and the erase (``_delete_note``) is wrapped so the
# row is changed first, by the real tools where one exists.

def _between(monkeypatch, w, change):
    real = forget_topic._delete_note

    async def changed_first(user_id, note, **k):
        await change(w)
        return await real(user_id, note, **k)

    monkeypatch.setattr(forget_topic, "_delete_note", changed_first)


async def _edit_to_a_recipe(w):
    import mcp_server

    out = await mcp_server._execute_tool(w.db, "note_update", {"note_id": "n-shed", "title": "cake", "content": "two eggs and flour"},
                                         {"user_id": A})
    assert out["status"] == "updated"


async def _recategorise(w):
    w.con.execute("UPDATE notes SET category = 'baking' WHERE id = 'n-shed'")
    w.con.commit()


async def _member_deletes(w):
    import mcp_server

    out = await mcp_server._execute_tool(w.db, "note_delete", {"note_id": "n-shed"}, {"user_id": A})
    assert out["status"] == "deleted"


@pytest.mark.parametrize("change,live", [(_edit_to_a_recipe, 0), (_recategorise, 0), (_member_deletes, 1)])
def test_a_note_changed_between_the_match_and_the_erase_is_left_alone(world, memory, monkeypatch, change, live):
    """The auditor's case (and two more): matched, then changed, then the erase. The row as it is NOW stays intact, nothing is
    called deleted or forgotten, the reply says the note changed, and the memory forget does not run."""
    _note(world, "n-shed", A, "the shed router", "wifi password is plover-42")
    _between(monkeypatch, world, change)
    memory.calls.clear()
    reply = _say(LIVE)
    row = _raw(world, "n-shed")
    assert row["deleted"] == live and row["content"], row
    if change is _edit_to_a_recipe:
        assert row["title"] == "cake" and row["content"] == "two eggs and flour"
    if change is _recategorise:
        assert row["category"] == "baking" and "plover" in row["content"]
    low = reply.lower()
    assert "changed while i was looking" in low and "forgot" not in low and "deleted your" not in low and "i deleted" not in low
    assert memory.calls == []


def test_an_unchanged_note_still_erases_through_the_compare(world, memory, monkeypatch):
    async def nothing(_w):
        return None

    _note(world, "n-shed", A, "the shed router", "wifi password is plover-42")
    _between(monkeypatch, world, nothing)
    reply = _say(LIVE)
    assert not _raw(world, "n-shed")["content"] and reply.startswith("Done — I deleted your note")


def test_an_earlier_deleted_note_that_changed_is_left_and_said(world, memory, monkeypatch):
    async def touched(w):
        w.con.execute("UPDATE notes SET content = 'something else entirely' WHERE id = 'n-shed'")
        w.con.commit()

    _note(world, "n-shed", A, "the shed router", "wifi password is plover-42")
    _soft_delete(world, A, "n-shed")
    _between(monkeypatch, world, touched)
    reply = run(forget_topic.execute(A, "the shed router"))
    assert _raw(world, "n-shed")["content"] == "something else entirely"
    assert reply.endswith("An old note you'd deleted still holds it and I couldn't clear it just now - say it again in a minute.")


def test_an_erase_that_changed_nothing_tells_the_kernel_it_failed(world, monkeypatch):
    """The door was asked and said yes; the compare-and-erase then matched no row: the kernel hears ``failed`` (no delete
    happened), never ``done``; the tool answers ``changed``."""
    import kernel_door
    import mcp_server

    heard = []
    monkeypatch.setattr(kernel_door, "wrote", lambda decision, outcome="done": heard.append(outcome))
    _note(world, "n-shed", A, "the shed router", "wifi password is plover-42")
    stale = {"title": "the shed router", "content": "an older text", "category": "general", "tags": None, "deleted": 0}
    out = run(mcp_server._execute_tool(world.db, "note_delete", {"note_id": "n-shed", "_erase": mcp_server.FORGET_ERASE,
                                                                 "_expect": stale}, {"user_id": A}))
    assert out["status"] == "changed" and heard == ["failed"] and _raw(world, "n-shed")["content"] == "wifi password is plover-42"


# ── the real memory side (review round 4): a note's memory MIRROR goes with it; a refused forget touches no note ────────

@pytest.fixture
def real_memory(monkeypatch):
    """A real ``MemoryService`` on a collection stand-in that honours ``where`` (the pattern of test_qa4_memory_fixes)."""
    import exact_words
    import memory_service
    import turn_forget
    from test_memory_authority import _Col

    for k in ("ZOE_MEMORY_AUTHORITY", "ZOE_AFFECT_CONSENT_GATE"):
        monkeypatch.delenv(k, raising=False)
    monkeypatch.setenv("ZOE_MEMORY_PHYSICAL_ERASE", "0")
    svc = memory_service.MemoryService(data_dir="/nonexistent/zoe-test-forget-notes")
    col = _Col()
    svc._collection = lambda: col
    svc.col = col
    from routers import notes

    svc.mirror_writer = notes._store_note_memory      # taken BEFORE the notes world stands in for it (ask for this fixture first)

    async def nothing(**_kw):
        return None

    async def not_opted_out(_uid):
        return False

    async def no_conversation_notes(*_a, **_k):      # their table is not in the notes world's SQLite store; pinned elsewhere
        return 0

    import conversation_notes

    svc._append_audit = nothing
    monkeypatch.setattr(conversation_notes, "erase_topic", no_conversation_notes)
    monkeypatch.setattr(memory_service, "_user_opted_out", not_opted_out)
    monkeypatch.setattr(memory_service, "get_memory_service", lambda: svc)
    turn_forget.reset()
    exact_words.set_backend(exact_words.MemoryBackend())
    yield svc
    exact_words.set_backend(None)
    turn_forget.reset()


FILLER = "bring the ladder round to the side gate and check the gutters for leaves before the rain comes " * 4


def _mirror(svc, note: dict) -> str:
    """The screen's create writes the note's memory mirror (``routers/notes._store_note_memory``, the real writer)."""
    run(svc.mirror_writer(None, A, note, "created"))
    rows = [(rid, t) for rid, (t, m) in svc.col.rows.items() if m.get("entity_id") == note["id"]]
    assert len(rows) == 1, svc.col.rows
    return rows[0][0]


def _served(svc, rid) -> bool:
    return any(r.id == rid for r in run(svc.load_for_prompt(A, limit=50)) + run(svc.search("gutters ladder", user_id=A, limit=50)))


@pytest.mark.parametrize("erase", ["0", "1"])
def test_a_named_note_forget_takes_its_memory_mirror_by_identity(real_memory, world, monkeypatch, erase):
    """The note's topic words sit past the 300 characters its mirror keeps, so only the mirror's identity (``entity_id``) finds
    it. Physical erase off: archived (never served); on: handed to ``erase_rows`` and its text leaves the store (``erase_rows``
    needs a live palace directory, so it is stood in for, as test_memory_space does)."""
    monkeypatch.setenv("ZOE_MEMORY_PHYSICAL_ERASE", erase)
    erased: list = []

    async def erase_rows(user_id, ids, **_k):
        erased.extend(ids)
        for i in ids:
            real_memory.col.rows.pop(i, None)
        return {"rows_removed": len(ids)}

    monkeypatch.setattr(real_memory, "erase_rows", erase_rows)
    body = FILLER + "the code for the shed router is plover-42"
    _note(world, "n-long", A, "gate jobs", body)
    rid = _mirror(real_memory, {"id": "n-long", "title": "gate jobs", "content": body})
    assert "shed" not in real_memory.col.rows[rid][0] and _served(real_memory, rid)     # the precondition: no topic word in it
    reply = _say("forget the note about the shed router")
    assert reply.startswith("Done — I deleted your note about the shed router"), reply
    assert not _raw(world, "n-long")["content"]
    assert not _served(real_memory, rid)
    if erase == "1":
        assert rid in erased and rid not in real_memory.col.rows
    else:
        assert real_memory.col.rows[rid][1].get("status") == "archived"


def test_a_refused_forget_touches_no_note(real_memory, world):
    """More memory rows than ``MAX_ROWS`` hold the topic: the forget refuses, and the dry check made that answer BEFORE the note
    was touched."""
    for i in range(forget_topic.MAX_ROWS + 1):
        run(real_memory.ingest(f"User fixed the shed router on day {i} of the month {i * 7}", user_id=A, source="brain_tool"))
    assert len([1 for t, m in real_memory.col.rows.values() if "shed router" in t]) > forget_topic.MAX_ROWS
    _note(world, "n-shed", A, "the shed router", "wifi password is plover-42")
    reply = _say("forget the note about the shed router")
    assert "haven't forgotten any" in reply and "deleted" not in reply.lower()
    row = _raw(world, "n-shed")
    assert row["deleted"] == 0 and row["content"] == "wifi password is plover-42" and row["title"] == "the shed router"


# ── one intended note; the default category is never a match (follows #2834) ─────────────────────────────────────────
# Live bug: "forget the note about general" matched every note holding only the table's default category ``general`` and erased
# them all (a cake recipe, train times). Controls: ``_match_text`` without the default-category rule -> the red control fails
# (both notes erased); the singular check removed -> the two-notes-one-topic test fails (both erased).

def test_red_control_default_category_notes_are_never_erased_by_a_singular_forget(world, memory):
    _note(world, "n-cake", A, "cake recipe", "two eggs and flour")          # category: the column default, 'general'
    _note(world, "n-train", A, "train times", "7:40 from platform two")
    assert _raw(world, "n-cake")["category"] == "general"
    reply = _say("forget the note about general")
    assert _live_ids(world) == {"n-cake", "n-train"}                          # no note is a match: none erased
    assert _raw(world, "n-cake")["content"] and _raw(world, "n-train")["content"]
    assert "I couldn't find a note of yours about general" in reply and "deleted your" not in reply


def test_a_singular_forget_matching_several_notes_asks_which_and_changes_nothing(world, memory):
    _note(world, "n-1", A, "shed router", "the old one blinks")
    _note(world, "n-2", A, "spare key", "under the shed router shelf")
    memory.calls.clear()
    reply = _say("forget the note about the shed router")
    assert _live_ids(world) == {"n-1", "n-2"} and not memory.calls
    assert "2 of your notes" in reply and '"shed router"' in reply and '"spare key"' in reply and "Which one" in reply
    assert "blinks" not in reply and "shelf" not in reply                   # titles only, never the words of the body
    assert "haven't deleted or forgotten anything" in reply
    assert _raw(world, "n-1")["content"] and _raw(world, "n-2")["content"]


@pytest.mark.parametrize("said", ["forget all my note about the shed router", "delete all the note about the shed router"])
def test_all_with_a_singular_noun_asks_which_and_erases_nothing(world, memory, said):
    """Red control for the Codex 2026-12-07 blocker: "all my note" once set many=True and erased every match."""
    _note(world, "n-1", A, "shed router", "the old one blinks")
    _note(world, "n-2", A, "spare key", "under the shed router shelf")
    memory.calls.clear()
    reply = _say(said)
    assert _live_ids(world) == {"n-1", "n-2"} and not memory.calls and "Which one" in reply
    assert _raw(world, "n-1")["content"] and _raw(world, "n-2")["content"]


def test_a_plural_request_still_erases_every_match(world, memory):
    _note(world, "n-1", A, "shed router", "the old one blinks")
    _note(world, "n-2", A, "spare key", "under the shed router shelf")
    reply = _say("forget all my notes about the shed router")
    assert _live_ids(world) == set() and "deleted your 2 notes" in reply


def test_a_single_match_is_erased_and_the_reply_says_what_remains(world, memory):
    _note(world, "n-1", A, "shed router", "the old one blinks")
    _note(world, "n-2", A, "cake recipe", "two eggs and flour")
    reply = _say("forget the note about the shed router")
    assert _live_ids(world) == {"n-2"} and reply.startswith("Done — I deleted your note about the shed router")
    assert _raw(world, "n-2")["content"] == "two eggs and flour"


def test_a_meaningful_category_still_matches(world, memory):
    _note(world, "n-cat", A, "spare key", "under the blue pot")
    _note(world, "n-other", A, "cake recipe", "two eggs and flour")
    world.con.execute("UPDATE notes SET category = 'garage' WHERE id = 'n-cat'")
    world.con.commit()
    reply = _say("forget the note about garage")
    assert _live_ids(world) == {"n-other"} and reply.startswith("Done — I deleted your note about garage")


def test_a_default_category_does_not_hide_a_real_title_match(world, memory):
    _note(world, "n-g", A, "general store hours", "open nine to five")       # the word is in the TITLE: still a match
    _note(world, "n-train", A, "train times", "7:40")
    _say("forget the note about general")
    assert _live_ids(world) == {"n-train"}


def test_a_plural_erase_leaves_a_note_edited_since_the_match_and_says_changed(world, memory, monkeypatch):
    """Two own notes match "the shed router"; between the match and the erase the member EDITS n-1 (the real note_update tool).
    The plural erase takes n-2, leaves n-1 with its NEW words and says it changed; the memory forget does not run."""
    import mcp_server

    _note(world, "n-1", A, "shed router", "the old one blinks")
    _note(world, "n-2", A, "spare key", "under the shed router shelf")
    _note(world, "n-b", B, "shed router", "reboot weekly", visibility="family")
    done = []

    async def edit_n1(_w):
        if not done:
            done.append(1)
            out = await mcp_server._execute_tool(world.db, "note_update", {"note_id": "n-1", "title": "cake", "content": "two eggs and flour"},
                                                 {"user_id": A})
            assert out["status"] == "updated"

    _between(monkeypatch, world, edit_n1)
    memory.calls.clear()
    reply = _say("forget all my notes about the shed router")
    row = _raw(world, "n-1")
    assert row["deleted"] == 0 and row["title"] == "cake" and row["content"] == "two eggs and flour", row    # the edit survives
    assert _raw(world, "n-2")["deleted"] == 1 and not _raw(world, "n-2")["content"]
    assert _raw(world, "n-b")["content"] == "reboot weekly"                                                 # another member's: untouched
    low = reply.lower()
    assert "changed while i was looking" in low and "deleted one of your notes" in low and "forgot" not in low
    assert memory.calls == []


def test_a_singular_single_match_beside_a_shared_note_keeps_the_wording(world, memory):
    _note(world, "n-1", A, "shed router", "the old one blinks")
    _note(world, "n-b", B, "shed router", "reboot weekly", visibility="family")
    reply = _say("forget the note about the shed router")
    assert _live_ids(world) == {"n-b"} and "A shared note still mentions it" in reply and "isn't yours" in reply
