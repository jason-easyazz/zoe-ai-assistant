""""Forget that" forgets the PREVIOUS TURN - never the newest memory write (QA round 3b, 2026-11-07).

Live, a synthetic demo user said "i secretly hate the colour of our kitchen" -> "forget that", and Zoe answered "Done - I forgot:
<an unrelated, important row about a relative's fall>" and erased it. The forget retracted the newest memory WRITE of the last
10 minutes, but the post-turn capture runs 10-30 minutes behind a chat, so the newest write was another turn's - and the kitchen
fact landed later anyway. "no, don't remember that, forget that" answered by the brain left the capture running too.

Each promise has a negative control: drop the wall and the old failure comes back.

Neutral synthetic fixtures, fake Chroma (``ci_safe``).
"""
from __future__ import annotations

import asyncio
import contextlib
import time

import pytest

import exact_words
import intent_router
import memory_service
import turn_forget
from memory_service import MemoryService
from test_memory_authority import _Col

pytestmark = pytest.mark.ci_safe

UID = "demo_bar_0000f0r9"
OTHER = "demo_bar_0000f0r8"
FALL = "my uncle had a fall last week and I keep worrying about him"
FALL_ROW = "User's uncle had a fall last week."
SHED = "i secretly hate the colour of our garden shed"
SHED_ROW = "User secretly dislikes the colour of their garden shed."


@pytest.fixture
def svc(monkeypatch):
    for k in ("ZOE_MEMORY_AUTHORITY", "ZOE_AFFECT_CONSENT_GATE"):
        monkeypatch.delenv(k, raising=False)
    monkeypatch.setenv("ZOE_MEMORY_PHYSICAL_ERASE", "0")
    s = MemoryService(data_dir="/nonexistent/zoe-test-forget-right-row")
    col = _Col()
    s._collection = lambda: col

    async def no_audit(**_kw):
        return None

    async def opted_in(_uid):
        return False

    s._append_audit = no_audit
    monkeypatch.setattr(memory_service, "_user_opted_out", opted_in)
    monkeypatch.setattr(memory_service, "get_memory_service", lambda: s)
    exact_words.set_backend(exact_words.MemoryBackend())
    turn_forget.reset()
    yield s
    turn_forget.reset()
    exact_words.set_backend(None)


def run(coro):
    return asyncio.run(coro)


def texts(svc, user=UID):
    return sorted(r.text for r in run(svc.list_by_status(user_id=user, status="approved")))


def capture(svc, turn_text, fact, *, source="turn_digest"):
    """What the post-turn capture writes for ``turn_text`` (routers.chat runs it inside the turn's capture scope)."""
    async def _go():
        with turn_forget.capture_scope(UID, turn_text):
            return await svc.ingest(fact, user_id=UID, source=source, status="approved", source_excerpt=turn_text)
    return run(_go())


def forget():
    return run(intent_router.execute_intent(intent_router.Intent("memory_forget_last", {}), UID))


# ── the round-3b failure ──────────────────────────────────────────────────────────────────────────────────────────

def test_forget_that_never_erases_another_turns_row(svc):
    turn_forget.note_user_turn(UID, FALL, now=time.time() - 600)
    assert capture(svc, FALL, FALL_ROW) is not None              # the earlier turn's capture has landed
    turn_forget.note_user_turn(UID, SHED)                        # its capture is still minutes away
    turn_forget.note_user_turn(UID, "forget that")
    out = forget()
    assert FALL_ROW in texts(svc), "a row from a DIFFERENT turn was erased"
    assert "uncle" not in out and "shed" in out, out
    # ... and the shed turn's capture, landing late, never stores anything
    assert capture(svc, SHED, SHED_ROW) is None
    assert texts(svc) == [FALL_ROW]


def test_negative_control_without_the_wall_the_late_capture_lands(svc, monkeypatch):
    monkeypatch.setattr(turn_forget, "blocks_write", lambda *a, **k: False)
    turn_forget.note_user_turn(UID, SHED)
    forget()
    assert capture(svc, SHED, SHED_ROW) is not None, "the wall is what refuses the late capture"


def test_rows_already_written_from_that_turn_are_forgotten(svc):
    turn_forget.note_user_turn(UID, FALL, now=time.time() - 600)
    capture(svc, FALL, FALL_ROW)
    turn_forget.note_user_turn(UID, SHED)
    capture(svc, SHED, SHED_ROW)
    capture(svc, SHED, "User has a garden shed.", source="chat_regex")
    out = forget()
    assert out.startswith("Done — I forgot") and "and 1 more" in out, out
    assert texts(svc) == [FALL_ROW]


def test_a_row_written_before_the_turn_is_never_its_row(svc):
    # the same words said a day earlier made their own row: "forget that" now is about TODAY's saying
    run(svc.ingest(SHED_ROW, user_id=UID, source="turn_digest", status="approved", source_excerpt=SHED))
    meta = {"source_excerpt": SHED, "added_ts": time.time() - 86400}
    assert not turn_forget.row_is_from_turn(meta, SHED, time.time())
    assert turn_forget.row_is_from_turn({"source_excerpt": SHED, "added_ts": time.time()}, SHED, time.time() - 1)


def test_no_turn_to_bind_to_asks_and_erases_nothing(svc):
    capture(svc, FALL, FALL_ROW)
    assert forget() == intent_router.FORGET_WHICH_REPLY
    assert texts(svc) == [FALL_ROW]


def test_a_question_turn_asks_which_thing(svc):
    capture(svc, FALL, FALL_ROW)
    turn_forget.note_user_turn(UID, "what's on tomorrow?")
    assert forget() == intent_router.FORGET_WHICH_REPLY
    assert texts(svc) == [FALL_ROW]


def test_a_second_forget_never_walks_back_to_an_older_turn(svc):
    turn_forget.note_user_turn(UID, FALL, now=time.time() - 60)
    capture(svc, FALL, FALL_ROW)
    turn_forget.note_user_turn(UID, SHED)
    capture(svc, SHED, SHED_ROW)
    assert forget().startswith("Done — I forgot")
    turn_forget.note_user_turn(UID, "forget that")
    assert forget() == intent_router.FORGET_ALREADY_REPLY
    assert texts(svc) == [FALL_ROW]


def test_a_second_forget_with_nothing_stored_retries_the_same_turn(svc):
    turn_forget.note_user_turn(UID, FALL, now=time.time() - 60)
    capture(svc, FALL, FALL_ROW)
    turn_forget.note_user_turn(UID, SHED)
    forget()
    turn_forget.note_user_turn(UID, "forget that")
    assert "shed" in forget()                     # the same target again, never the turn before it
    assert texts(svc) == [FALL_ROW]


# ── cross-review (#2329): ownership is the turn instance, never wording ──────────────────────────────────────────────

def test_a_longer_turn_that_contains_the_words_is_another_turn(svc):
    tea, longer = "I like green tea", "I like green tea but my sister prefers coffee"
    turn_forget.note_user_turn(UID, longer, now=time.time() - 120)
    turn_forget.note_user_turn(UID, tea)
    # the longer turn's capture lands AFTER the tea turn was said (capture lags): still the longer turn's row
    capture(svc, longer, "User's sister prefers coffee.")
    forget()
    assert texts(svc) == ["User's sister prefers coffee."]
    assert not turn_forget.row_is_from_turn({"source_excerpt": longer}, tea)
    assert not turn_forget.row_is_from_turn({"source_excerpt": tea}, longer)


def test_the_same_words_in_another_turn_are_not_walled(svc):
    turn_forget.note_user_turn(UID, SHED, now=time.time() - 300)       # said once, its capture still in flight
    turn_forget.note_user_turn(UID, "what's on tomorrow?", now=time.time() - 200)
    turn_forget.note_user_turn(UID, SHED)                             # said AGAIN, then retracted
    forget()
    first = turn_forget._turns[UID][0].tid

    async def earlier_capture():
        tok = turn_forget._CAPTURE.set((UID, first, turn_forget.turn_hash(SHED)))
        try:
            return await svc.ingest(SHED_ROW, user_id=UID, source="turn_digest", status="approved", source_excerpt=SHED)
        finally:
            turn_forget._CAPTURE.reset(tok)
    assert run(earlier_capture()) is not None, "the first saying's capture was blocked by the second's forget"
    assert capture(svc, SHED, "User dislikes their shed colour.") is None   # the retracted (newest) saying's capture is


def test_a_failed_reject_is_never_confirmed_and_the_retry_finishes(svc, monkeypatch):
    turn_forget.note_user_turn(UID, SHED)
    capture(svc, SHED, SHED_ROW)
    real = svc.review

    async def down(*a, **k):
        raise RuntimeError("store down")
    monkeypatch.setattr(svc, "review", down)
    assert forget() == intent_router.FORGET_STORE_DOWN_REPLY
    assert texts(svc) == [SHED_ROW]
    monkeypatch.setattr(svc, "review", real)
    turn_forget.note_user_turn(UID, "forget that")
    assert forget().startswith("Done — I forgot")
    assert texts(svc) == []


def test_a_stale_turn_is_no_target(svc):
    turn_forget.note_user_turn(UID, SHED, now=time.time() - turn_forget.TURN_TTL_S - 5)
    assert forget() == intent_router.FORGET_WHICH_REPLY


def test_the_wall_is_owner_scoped_and_leaves_other_turns_alone(svc):
    turn_forget.note_user_turn(UID, SHED)
    forget()
    assert capture(svc, FALL, FALL_ROW) is not None              # another turn's capture is untouched

    async def other():
        with turn_forget.capture_scope(OTHER, SHED):
            return await svc.ingest(SHED_ROW, user_id=OTHER, source="turn_digest", status="approved",
                                    source_excerpt=SHED)
    assert run(other()) is not None                              # another member saying the same words


def test_an_explicit_reteach_after_the_forget_is_stored(svc):
    turn_forget.note_user_turn(UID, SHED)
    forget()
    import ask_to_remember as atr
    out = run(atr.handle("Remember that I secretly hate the colour of our garden shed.", UID, "s1", svc=svc))
    assert out and "remember" in out.lower(), out
    assert any("shed" in t for t in texts(svc))


def test_a_digest_supersede_from_the_retracted_turn_is_refused(svc):
    ref = run(svc.ingest("User's garden shed is green.", user_id=UID, source="chat_regex", status="approved"))
    turn_forget.note_user_turn(UID, SHED)
    forget()

    async def edit():
        with turn_forget.capture_scope(UID, SHED):
            return await svc.review(ref.id, decision="edit", edits=SHED_ROW, actor="turn_digest",
                                    source_excerpt=SHED)
    assert run(edit()) is None
    assert texts(svc) == ["User's garden shed is green."]


# ── "no, don't remember that ... its not a real plan" ─────────────────────────────────────────────────────────────

def test_a_forget_with_a_short_reason_is_still_a_forget_command():
    import memory_quality
    assert memory_quality.is_forget_command("actually no, don't remember that, forget that please. its not a real plan")
    assert not memory_quality.is_forget_command("oh forget that, what's the weather")
    assert not memory_quality.is_forget_command("forget that, it's time to add milk to my list")
    intent = intent_router.detect_intent("actually no, don't remember that, forget that please. its not a real plan",
                                         log_miss=False)
    assert intent is not None and intent.name == "memory_forget_last"


def test_a_forget_the_brain_answered_still_retracts_the_turn(svc):
    from routers import chat
    plan = "random thing, i'm thinking of leaving my job to retrain as a florist"
    turn_forget.note_user_turn(UID, plan)
    capture(svc, plan, "User is thinking of retraining as a florist.", source="chat_regex")
    said = "no wait, don't remember that, forget that"
    turn_forget.note_user_turn(UID, said)
    assert run(chat._persist_memory_candidates_impl(UID, "s1", said, "Big ideas come and go.")) is True
    assert texts(svc) == []
    assert capture(svc, plan, "User is thinking of leaving their job.") is None   # the digest, landing late


def test_turn_notes_keep_no_words_once_forgotten(svc):
    turn_forget.note_user_turn(UID, SHED)
    capture(svc, SHED, SHED_ROW)
    forget()
    with turn_forget._LOCK:
        held = [t.text for t in turn_forget._turns[UID]]
    assert held == [""], "the retracted turn's words stayed in the notes"


# ── the people tables are part of the capture: a retracted turn writes none of them, and an erased row takes its lines along ──

PEOPLE_TURN = "Mira is Tobin's sister and Mira loves sailing"
_SATELLITES = ("person_activities", "person_important_dates", "person_gift_ideas", "person_bucket_list")


async def _people_db():
    from test_memory_authority_people import _db_with_0037

    db = await _db_with_0037()
    await db.execute("ALTER TABLE person_important_dates ADD COLUMN mem_id TEXT")      # the helper's table predates the column
    for table in _SATELLITES:
        await db.execute(f"CREATE TABLE IF NOT EXISTS {table} (id TEXT, person_id TEXT, user_id TEXT, activity_type TEXT, description TEXT, "
                         "source TEXT, venue TEXT, session_id TEXT, label TEXT, date_type TEXT, month INTEGER, day INTEGER, "
                         "year INTEGER, status TEXT, mem_id TEXT)")
    await db.commit()
    return db


async def _counts(db) -> dict:
    out = {}
    for table in ("people", "person_relationships", *_SATELLITES):
        async with db.execute(f"SELECT count(*) FROM {table}") as cur:
            out[table] = (await cur.fetchone())[0]
    return out


def _person_pass(retracted: bool) -> dict:
    """The capture's two person passes for PEOPLE_TURN (the regex pass, then the model's structured fact), inside its scope."""
    import person_extractor

    async def go():
        db = await _people_db()
        try:
            turn_forget.reset()
            turn_forget.note_user_turn(UID, PEOPLE_TURN)
            if retracted:
                turn_forget.retract(UID, turn_forget.previous_turn(UID))
            with turn_forget.capture_scope(UID, PEOPLE_TURN):
                await person_extractor.process_text(PEOPLE_TURN, user_id=UID, db=db)
                await person_extractor.apply_person_fact("Mira", "preference", "Mira loves sailing", user_id=UID,
                                                         source="person_extractor_llm", db=db, source_excerpt=PEOPLE_TURN)
            return await _counts(db)
        finally:
            await db.close()
    return run(go())


def test_a_retracted_turns_person_pass_writes_no_person_no_edge_and_no_satellite_row(svc):
    """ "forget that", then the turn's capture lands late: nothing reaches the people graph or its satellite tables. The same pass
    for a turn that was NOT retracted writes all three (the instrument sees a write). Negative control run 2026-11-29: with
    ``person_extractor._retracted`` returning False the retracted pass left people, an edge and an activity (red); restored."""
    wrote = _person_pass(retracted=False)
    assert wrote["people"] and wrote["person_relationships"] and wrote["person_activities"], wrote
    assert not any(_person_pass(retracted=True).values())


def test_erasing_a_row_takes_the_person_lines_written_beside_it(svc, monkeypatch):
    """``erase_rows`` follows the memory id into the satellite tables (another row's line, and another member's, stay). Negative
    control run 2026-11-29: with the ``person_extractor.erase_for_rows`` call removed from ``erase_rows`` all three lines stayed
    (red); restored."""
    import db_pool

    monkeypatch.setenv("ZOE_MEMORY_PHYSICAL_ERASE", "0")

    async def go():
        db = await _people_db()

        @contextlib.asynccontextmanager
        async def ctx():
            yield db
        monkeypatch.setattr(db_pool, "get_db_ctx", ctx)
        try:
            gone = await svc.ingest("Mira loves sailing", user_id=UID, source="voice_fact", status="approved")
            for table, user, mem in (("person_activities", UID, gone.id), ("person_gift_ideas", UID, gone.id),
                                     ("person_bucket_list", UID, "another-row"), ("person_important_dates", OTHER, gone.id)):
                await db.execute(f"INSERT INTO {table} (id, user_id, mem_id) VALUES (?, ?, ?)", (table, user, mem))
            await db.commit()
            with contextlib.suppress(memory_service.MemoryServiceError):   # no audit store in this fixture: the lines go FIRST
                await svc.erase_rows(UID, [gone.id], actor=UID)
            return await _counts(db)
        finally:
            await db.close()

    left = run(go())
    assert (left["person_activities"], left["person_gift_ideas"]) == (0, 0), left
    assert (left["person_bucket_list"], left["person_important_dates"]) == (1, 1), left


# ── the saved transcript turn: flagged by id, however many turns share its words, and Zoe's reply with it ──────────────────────────

class _Transcript:
    """``chat_messages`` in memory behind ``exact_words``' SQL seams: ``rows`` are ``(id, role, content)``, oldest first."""

    def __init__(self, monkeypatch, rows):
        self.rows, self.meta = rows, {r[0]: None for r in rows}

        class _Sql(exact_words.SqlBackend):       # the production backend's TYPE (the transcript flag acts only with it)
            def __init__(self):
                self.mem = exact_words.MemoryBackend()

            async def rows_matching(self, user_id, needle):
                return await self.mem.rows_matching(user_id, needle)

            async def delete(self, user_id, turn_ids):
                return await self.mem.delete(user_id, turn_ids)
        exact_words.set_backend(_Sql())
        for seam in ("_transcript_page", "_transcript_rows", "_reply_rows", "_set_transcript_metadata"):
            monkeypatch.setattr(exact_words, seam, getattr(self, seam))

    async def _transcript_page(self, user_id, needle, limit, offset):
        hits = [(i, c, self.meta[i]) for i, role, c in reversed(self.rows)
                if role == "user" and needle in c.lower() and "off_record" not in str(self.meta[i])]
        return hits[offset:offset + limit]

    async def _transcript_rows(self, user_id, ids):
        return [(i, c, self.meta[i]) for i, role, c in self.rows if i in ids and role == "user"]

    async def _reply_rows(self, row_id):
        at = next(n for n, r in enumerate(self.rows) if r[0] == row_id)
        return [(i, role, c == self.rows[at][2], self.meta[i]) for i, role, c in self.rows[at + 1:at + 5]]

    async def _set_transcript_metadata(self, row_id, value):
        self.meta[row_id] = value

    def flagged(self) -> set:
        return {i for i, m in self.meta.items() if "off_record" in str(m)}


def test_the_forgotten_turn_and_zoes_reply_are_flagged_however_many_turns_share_the_word(svc, monkeypatch):
    """250 NEWER turns share the turn's longest word; the turn was saved twice (the voice lane) and Zoe's reply restated it. All
    three rows go off the record and no other does - not the next turn's reply either. Negative control run 2026-11-29: with
    ``_transcript_candidates`` reading one page (the old LIMIT 200) the second save ``u2`` stays unflagged (red); with
    ``_flag_replies`` returning 0 the reply ``a1`` stays (red); both restored."""
    rows = [("u1", "user", SHED), ("u2", "user", SHED), ("a1", "assistant", "You hate the colour of your garden shed, noted."),
            ("u3", "user", "what is on tomorrow"), ("a3", "assistant", "Nothing yet.")]
    rows += [(f"n{i}", "user", f"turn {i} is about how i secretly like plums") for i in range(250)]
    tr = _Transcript(monkeypatch, rows)
    turn_forget.note_user_turn(UID, SHED)
    turn_forget.note_saved(UID, SHED, "u1")
    assert forget().startswith("Done")
    assert tr.flagged() == {"u1", "u2", "a1"}


def test_a_short_turn_is_flagged_by_its_id_and_a_saved_turn_that_cannot_be_flagged_is_not_confirmed(svc, monkeypatch):
    """A turn under six characters has no words to search by: it is flagged by its saved row id. A turn KNOWN to be saved whose row
    is not found is never "Done", and the target stays for the repeat. Negative control run 2026-11-29: without the
    ``TranscriptNotFlagged`` raise the second forget answered "Done" (red); restored."""
    tr = _Transcript(monkeypatch, [("u1", "user", "no jam"), ("a1", "assistant", "No jam, got it.")])
    turn_forget.note_user_turn(UID, "no jam")
    turn_forget.note_saved(UID, "no jam", "u1")
    assert forget().startswith("Done") and tr.flagged() == {"u1", "a1"}
    turn_forget.note_user_turn(UID, "no tea")
    turn_forget.note_saved(UID, "no tea", "lost-row")
    assert not forget().startswith("Done")
    assert turn_forget.previous_turn(UID).text == "no tea"


# ── the brain's own session copy: rotated by every forget entry point, not only the intents that remembered to ─────────────────────

@pytest.mark.parametrize("entry", ["explained", "page", "late_retraction", "member_erase"])
def test_every_forget_entry_point_rotates_the_brains_own_session(entry, svc):
    """ "forget it" after an explanation, the Memories-page forget, the late retraction (``routers.chat`` calls
    ``_execute_forget_last`` directly) and the member erase each start a fresh sidecar session. Negative control run 2026-11-29:
    with ``forget_session.note_forget`` called only from ``intent_router.execute_intent`` (main) all four stayed on the old
    session (red); restored."""
    import forget_session
    import memory_provenance as mp
    import memory_space
    import provenance_answers as pa

    async def go():
        ref = await svc.ingest(SHED_ROW, user_id=UID, source="turn_digest", status="approved", source_excerpt=SHED)
        if entry == "explained":
            await pa.forget_it(UID, mp.Explained(seq=0, row_id=ref.id, ts=0.0, text=ref.text, quote=SHED), svc=svc)
        elif entry == "page":
            await memory_space.forget_row(UID, ref.id, svc=svc)
        elif entry == "late_retraction":
            turn_forget.note_user_turn(UID, SHED)
            await intent_router._execute_forget_last(UID)
        else:
            with contextlib.suppress(Exception):      # this fixture has no palace to delete from; the rotation comes first
                await svc.delete_user(UID, actor="admin")

    assert forget_session.sidecar_session(UID, "s1") == "s1"
    run(go())
    assert forget_session.sidecar_session(UID, "s1") != "s1"


@pytest.mark.skip(reason="depends on #2732 (memory_space.chain_of): enable when provenance_answers.forget_it follows the supersede chain")
def test_forget_it_after_a_correction_also_forgets_the_earlier_value(svc):
    """PIN, not yet run: correct a fact, then "forget it" about the corrected row - the earlier value (kept as superseded history)
    must be gone too. The Memories-page forget does this through ``memory_space.chain_of`` (#2732); the spoken path must reuse it."""
    import memory_provenance as mp
    import provenance_answers as pa

    async def go():
        old = await svc.ingest("User's shed is painted teal.", user_id=UID, source="voice_fact", status="approved")
        new = await svc.review(old.id, decision="edit", edits="User's shed is painted grey.", actor=UID)
        await pa.forget_it(UID, mp.Explained(seq=0, row_id=new.id, ts=0.0, text=new.text), svc=svc)
        return [r.text for st in ("approved", "superseded") for r in await svc.list_by_status(user_id=UID, status=st)]

    assert run(go()) == []
