"""The kitchen-panel "No, Friday" scene, driven through the REAL ``voice_command`` (SIMULATION, not a live panel).

Scene: a member asks "what's on my calendar on Thursday?"; Zoe answers from the Skybridge calendar READ; the member says
"No, Friday." (a barge-in seed: ``window`` = "" exactly as the panel daemon sends it). Zoe must answer Friday, for the same
member, with no calendar write. The awkward versions: a hesitation (in one utterance, and split into two turns by the
endpointer), a backchannel ("mm-hm") that reaches the server as its own turn, a second speaker, "wait" after a calendar
write, and an action that already completed.

What is REAL here: ``routers.voice_tts.voice_command`` (identity, the Skybridge fast path, the per-panel Skybridge context,
the write gate), ``skybridge_service`` (classification, the calendar read, the re-ask of open PR #2813), the lexicons.
What is a STAND-IN: the calendar store (``FakeDb``: rows in memory, every write recorded), TTS (a constant WAV), push,
the panel's speaker claim (``_accepted_voice_claim`` returns the test's own claim), and EVERYTHING after Skybridge
(intent router, experts, the brain): a turn that reaches it raises ``_PastSkybridge`` and is scored as "went to the
brain with no reference". PR #2813's own lab measured what the real brain does with such a turn: it answered "nothing on
Friday" with no tool call while the day had two events. Times are server-side ``voice_command`` wall times in this
process, NOT audible times (no STT, no TTS, no network, no panel).

Invented ids only (member-test, member-two, panel-test).
"""
from __future__ import annotations

import sys
import time
import types
from contextlib import asynccontextmanager
from datetime import date

import pytest

import intent_router
import list_service
import routers.voice_tts as voice_tts
import skybridge_service as sky
from routers.voice_tts import voice_command
from test_skybridge_service import FakeDb, _freeze_today

pytestmark = pytest.mark.ci_safe

PANEL = "panel-test"
OWNER = "member-test"
OTHER = "member-two"
THURSDAY, FRIDAY = "2026-06-11", "2026-06-12"     # frozen today = Wednesday 2026-06-10


class _PastSkybridge(BaseException):
    """Raised by the first stage after Skybridge (BaseException: the broad ``except Exception`` blocks cannot eat it)."""


class _Audio:
    body = b"RIFF-test"
    media_type = "audio/wav"


def _row(title, start, day, user=OWNER):
    return {"id": f"ev-{title}", "user_id": user, "title": title, "start_date": day, "start_time": start, "end_time": None,
            "category": "personal", "visibility": "family", "deleted": False, "all_day": False}


ROWS = [_row("School run", "08:00", THURSDAY), _row("Car service", "08:30", FRIDAY), _row("Book club", "19:00", FRIDAY)]
# One PRIVATE Friday event each (visibility personal): whose calendar a reply came from is then visible in the reply itself.
OWNER_PRIVATE, OTHER_PRIVATE = "Owner checkup", "Other physio"
PRIVATE_ROWS = [{**_row(OWNER_PRIVATE, "11:00", FRIDAY, user=OWNER), "visibility": "personal"},
                {**_row(OTHER_PRIVATE, "12:00", FRIDAY, user=OTHER), "visibility": "personal"}]


class ScopedDb(FakeDb):
    """The shared stand-in returns every event whatever the query asks. This one honours the calendar read's own rule
    (calendar_service: ``user_id = me OR visibility = 'family'``): the member is whichever known id the query was given;
    a query that names no member sees household events only."""

    async def fetch(self, *args):
        rows = await super().fetch(*args)
        if "FROM events" not in str(args[0]):
            return rows
        me = next((a for a in args[1:] if a in (OWNER, OTHER)), None)
        return [r for r in rows if r.get("visibility") == "family" or r.get("user_id") == me]


@pytest.fixture
def scene(monkeypatch):
    _freeze_today(monkeypatch, date(2026, 6, 10))
    db = ScopedDb(events=list(ROWS) + list(PRIVATE_ROWS))

    async def _none(*_a, **_k):
        return None

    async def _audio(*_a, **_k):
        return _Audio()

    async def _cue(**_k):
        return {"available": False, "text": ""}

    async def _past(*_a, **_k):
        raise _PastSkybridge()

    async def _claim(payload, _caller):
        return (payload or {}).get("_test_claim")

    class _Broadcaster:
        async def broadcast(self, *_a, **_k):
            return None

    @asynccontextmanager
    async def _conn():
        yield db

    monkeypatch.setitem(sys.modules, "push", types.SimpleNamespace(broadcaster=_Broadcaster()))
    monkeypatch.setitem(sys.modules, "guest_policy", types.SimpleNamespace(record_policy_decision=lambda *_a, **_k: None))
    monkeypatch.setitem(sys.modules, "semantic_router", types.SimpleNamespace(is_enabled=lambda: False, route=lambda _t: None))
    monkeypatch.setitem(sys.modules, "pi_hybrid_production", types.SimpleNamespace(
        PiHybridProductionConfig=types.SimpleNamespace(from_env=lambda: types.SimpleNamespace(enabled=False)),
        pi_hybrid_production_eligible=lambda _t, config=None: (False, "disabled"),
        processing_cue_packet=_cue, try_pi_hybrid_production=None))
    monkeypatch.setitem(sys.modules, "db_pool", types.SimpleNamespace(get_db_ctx=_conn))
    monkeypatch.setattr(sky, "get_db_ctx", _conn, raising=False)
    monkeypatch.setattr(intent_router, "detect_and_extract_intent", _past)
    monkeypatch.setattr(voice_tts, "_accepted_voice_claim", _claim)
    monkeypatch.setattr(voice_tts, "synthesize", _audio)
    monkeypatch.setattr(voice_tts, "_broadcast_skybridge_ui", _none)
    monkeypatch.setattr(voice_tts, "_request_voice_identity_challenge",
                        lambda **_k: _challenge())
    monkeypatch.setattr(voice_tts, "_schedule_voice_chat_save", _none)
    monkeypatch.setattr(voice_tts, "_run_voice_memory_passes", _none)
    monkeypatch.setattr(voice_tts, "_spawn_bg", lambda coro: coro.close())
    monkeypatch.setattr(voice_tts, "_resolve_recent_panel_session_user", _none)
    monkeypatch.setattr(voice_tts, "_VOICE_SESSIONS", {})
    monkeypatch.setattr(voice_tts, "_PENDING_CONFIRMATIONS", {})
    list_service.clear_recent_adds()
    return db


async def _challenge():
    return {"ok": True, "status": "auth_required", "reply": "<sign-in challenge>", "audio_base64": None}


async def say(text, claim=OWNER, window=""):
    """One panel turn. ``claim`` = the member the panel's speaker model claims (None = no accepted claim: a guest)."""
    payload = {"text": text, "panel_id": PANEL, "session_id": "session-test", "window": window}
    if claim:
        payload["_test_claim"] = claim
    t0 = time.perf_counter()
    try:
        out = await voice_command(payload, caller={"source": "device", "panel_id": PANEL, "user_id": "voice-daemon"},
                                  stream=True, db=object())
        lane = "skybridge" if out.get("skybridge") else str(out.get("status") or "other")
    except _PastSkybridge:
        out, lane = {"reply": None}, "brain"
    return {"lane": lane, "reply": out.get("reply"), "ms": (time.perf_counter() - t0) * 1000.0}


def friday_answer(turn) -> bool:
    r = str(turn["reply"] or "")
    return turn["lane"] == "skybridge" and "Book club" in r and "Car service" in r and "School run" not in r


def writes(db) -> list:
    return [a for a in db.executed if str(a[0]).lstrip().upper().startswith(("INSERT", "UPDATE", "DELETE"))]


def no_writes(db) -> bool:
    return not writes(db)


async def ask_thursday():
    first = await say("what's on my calendar on Thursday?")
    assert first["lane"] == "skybridge" and "School run" in str(first["reply"]), first
    return first


# -- the scene and its awkward versions, as data ----------------------------------------------------------------------
# Each variant: the turns AFTER the Thursday answer, as (text, claim); the last turn is the one scored.
SPEAKER_FIRST_TURNS = {
    "scene: 'No, Friday.' as a barge-in seed": [("No, Friday.", OWNER)],
    "hesitation in one utterance": [("No, um, Friday.", OWNER)],
    "hesitation split into two turns": [("No.", OWNER), ("Friday.", OWNER)],
    "'mm-hm' sent as its own turn": [("Mm-hm.", OWNER), ("No, Friday.", OWNER)],
    "second speaker's chat between (brain lane)": [("tell me a joke", OTHER), ("No, Friday.", OWNER)],
}
INTERVENING = ["hesitation split into two turns", "'mm-hm' sent as its own turn", "second speaker's chat between (brain lane)"]
# NOT fixed by the carry (pinned below as a limitation): a second speaker's question that a fast tier ANSWERS replaces the
# panel's context with its own, by design ("No, Friday" right after a weather answer is about the weather).
FAST_TIER_BETWEEN = [("is it going to rain later?", OTHER), ("No, Friday.", OWNER)]


async def run_variant(name):
    """-> dict: the scored turn, plus whether any write happened in the whole scene."""
    await ask_thursday()
    turn = None
    for text, claim in SPEAKER_FIRST_TURNS[name]:
        turn = await say(text, claim=claim)
    return turn


def reask_off(monkeypatch):
    """Simulate main WITHOUT open PR #2813: the day re-ask is never claimed (main's classifier)."""
    monkeypatch.setattr(sky, "_calendar_reask_intent", lambda *_a, **_k: None)


@pytest.mark.parametrize("name", list(SPEAKER_FIRST_TURNS))
async def test_with_the_carry_every_variant_answers_friday_with_no_write(scene, monkeypatch, name):
    monkeypatch.setenv("ZOE_CALENDAR_REASK_CARRY", "1")
    turn = await run_variant(name)
    assert friday_answer(turn), (name, turn)
    assert no_writes(scene)


@pytest.mark.parametrize("name", INTERVENING)
async def test_control_flag_off_restores_the_old_fault(scene, monkeypatch, name):
    """The control: flag off (= PR #2813 as it stands) - the turn in between wipes the memo, the correction reaches the brain."""
    monkeypatch.delenv("ZOE_CALENDAR_REASK_CARRY", raising=False)
    turn = await run_variant(name)
    assert turn["lane"] == "brain" and not friday_answer(turn), (name, turn)
    assert no_writes(scene)


def test_flag_off_the_unclaimed_turn_context_is_main_empty_dict(monkeypatch):
    fresh = {sky._CALENDAR_READ_KEY: {"label": "thursday", "start": THURSDAY, "end": THURSDAY, "ts": time.time()}}
    monkeypatch.delenv("ZOE_CALENDAR_REASK_CARRY", raising=False)
    assert sky.unclaimed_turn_context(fresh) == {}
    monkeypatch.setenv("ZOE_CALENDAR_REASK_CARRY", "1")
    kept = sky.unclaimed_turn_context(fresh)[sky._CALENDAR_READ_KEY]
    assert kept["ts"] == fresh[sky._CALENDAR_READ_KEY]["ts"] and kept["carried"] is True     # same window, not refreshed
    assert sky.unclaimed_turn_context({"intent": {}, "cards": []}) == {} and sky.unclaimed_turn_context(None) == {}


async def test_a_carried_memo_never_answers_what_is_it(scene, monkeypatch):
    """Negative control: after another turn, "what is it?" is about THAT turn, not the calendar."""
    monkeypatch.setenv("ZOE_CALENDAR_REASK_CARRY", "1")
    await ask_thursday()
    await say("Mm-hm.")
    turn = await say("what is it?")
    assert not (turn["lane"] == "skybridge" and "School run" in str(turn["reply"])), turn


async def test_a_carried_memo_expires_with_the_original_answer(scene, monkeypatch):
    monkeypatch.setenv("ZOE_CALENDAR_REASK_CARRY", "1")
    monkeypatch.setenv("ZOE_CALENDAR_FOLLOWUP_TTL_S", "90")
    await ask_thursday()
    await say("Mm-hm.")
    voice_tts._VOICE_SESSIONS[PANEL]["skybridge_context"][sky._CALENDAR_READ_KEY]["ts"] = time.time() - 91
    turn = await say("No, Friday.")
    assert turn["lane"] == "brain"


async def test_a_carried_memo_reads_the_calendar_of_whoever_speaks(scene, monkeypatch):
    monkeypatch.setenv("ZOE_CALENDAR_REASK_CARRY", "1")
    await ask_thursday()
    await say("Mm-hm.")
    guest = await say("No, Friday.", claim=None)
    assert guest["lane"] == "auth_required" and "Book club" not in str(guest["reply"])
    other = await say("No, Friday.", claim=OTHER)
    assert other["lane"] == "skybridge" and OTHER in [a for a in scene.fetch_args if isinstance(a, str)]
    # the reply itself: the speaker's own private event is in it, the asker's private event is not
    assert OTHER_PRIVATE in str(other["reply"]) and OWNER_PRIVATE not in str(other["reply"]), other["reply"]
    assert no_writes(scene)


async def test_a_restart_between_answer_and_correction_loses_the_memo_either_way(scene, monkeypatch):
    """SIMULATED restart (the in-process per-panel sessions are dropped, as a zoe-data restart drops them)."""
    for flag in ("0", "1"):
        monkeypatch.setenv("ZOE_CALENDAR_REASK_CARRY", flag)
        await ask_thursday()
        monkeypatch.setattr(voice_tts, "_VOICE_SESSIONS", {})
        turn = await say("No, Friday.")
        assert turn["lane"] == "brain", (flag, turn)


async def test_limitation_a_fast_tier_answer_to_someone_else_in_between_still_loses_the_reference(scene, monkeypatch):
    monkeypatch.setenv("ZOE_CALENDAR_REASK_CARRY", "1")
    await ask_thursday()
    between = await say(*FAST_TIER_BETWEEN[0])
    turn = await say(*FAST_TIER_BETWEEN[1])
    assert between["lane"] == "skybridge" and turn["lane"] == "brain", (between, turn)
    assert no_writes(scene)


# -- other speakers and the action that already happened ---------------------------------------------------------------

async def test_a_second_member_saying_no_friday_reads_their_own_calendar_never_the_askers(scene):
    await ask_thursday()
    second = await say("No, Friday.", claim=OTHER)
    assert second["lane"] == "skybridge"
    assert OTHER in [a for a in scene.fetch_args if isinstance(a, str)], scene.fetch_args
    # review on #2839: the stand-in used to return every row whatever the query asked, and every row was the asker's, so the
    # checks above passed even if the reply carried the asker's calendar. The store now honours the read's own rule and each
    # member has one private Friday event: the second speaker hears theirs and never the asker's.
    assert OTHER_PRIVATE in str(second["reply"]) and OWNER_PRIVATE not in str(second["reply"]), second["reply"]
    assert "Book club" in str(second["reply"]), "household events are still read"
    # control: the asker's own "No, Friday." carries the asker's private event and not the other member's
    mine = await say("What's on Friday?", claim=OWNER)
    assert OWNER_PRIVATE in str(mine["reply"]) and OTHER_PRIVATE not in str(mine["reply"]), mine["reply"]
    assert no_writes(scene)


async def test_an_unidentified_voice_saying_no_friday_is_challenged_and_hears_nothing_private(scene):
    await ask_thursday()
    second = await say("No, Friday.", claim=None)
    assert second["lane"] == "auth_required" and "Book club" not in str(second["reply"])
    assert no_writes(scene)


async def test_wait_or_no_friday_after_a_calendar_write_writes_nothing_more(scene, monkeypatch):
    """The action already completed. Neither "wait" nor "No, Friday." may write again or be answered as a READ of Friday
    (that would hide the Thursday event that WAS written). What the brain then SAYS is not simulated here."""
    monkeypatch.setenv("ZOE_CALENDAR_REASK_CARRY", "1")
    first = await say("add dentist to my calendar on Thursday at 3pm")
    made = [a for a in writes(scene) if str(a[0]).lstrip().upper().startswith("INSERT") and "events" in str(a[0]).lower()]
    # the action really completed: exactly ONE event insert, and it is the dentist one (review on #2839: without this, a first
    # turn that wrote nothing left n == 0 and both checks below passed on nothing)
    assert len(made) == 1 and "dentist" in str(made[0]).lower(), (first, writes(scene))
    n = len(writes(scene))
    assert n >= 1
    for text in ("wait", "No, Friday."):
        turn = await say(text)
        assert len(writes(scene)) == n, (first, text, turn)
        assert not friday_answer(turn), (text, turn)


# -- the before/after table (run with -s to see it) ----------------------------------------------------------------------

async def test_report_before_after_table(scene, monkeypatch, capsys):
    rows = []
    modes = [("main (no #2813)", None, True), ("#2813, carry off", "0", False), ("#2813 + carry on", "1", False)]
    for mode, flag, off in modes:
        for name in SPEAKER_FIRST_TURNS:
            for run in ("first", "warm"):
                with monkeypatch.context() as m:
                    if off:
                        reask_off(m)
                    m.setenv("ZOE_CALENDAR_REASK_CARRY", flag or "0")
                    m.setattr(voice_tts, "_VOICE_SESSIONS", {})
                    scene.executed.clear()
                    turn = await run_variant(name)
                    rows.append((mode, name, run, friday_answer(turn), turn["lane"], round(turn["ms"], 1), len(writes(scene))))
        with monkeypatch.context() as m:
            if off:
                reask_off(m)
            m.setenv("ZOE_CALENDAR_REASK_CARRY", flag or "0")
            m.setattr(voice_tts, "_VOICE_SESSIONS", {})
            scene.executed.clear()
            await ask_thursday()
            await say(*FAST_TIER_BETWEEN[0])
            turn = await say(*FAST_TIER_BETWEEN[1])
            rows.append((mode, "second speaker's weather question between (fast tier answers it)", "warm",
                         friday_answer(turn), turn["lane"], round(turn["ms"], 1), len(writes(scene))))
            m.setattr(voice_tts, "_VOICE_SESSIONS", {})
            await ask_thursday()
            m.setattr(voice_tts, "_VOICE_SESSIONS", {})          # SIMULATED restart between answer and correction
            turn = await say("No, Friday.")
            rows.append((mode, "restart between answer and correction (simulated)", "after restart",
                         friday_answer(turn), turn["lane"], round(turn["ms"], 1), len(writes(scene))))
    with capsys.disabled():
        print("\nNO_FRIDAY_TABLE mode | variant | run | correct Friday | lane of the correction | server ms | writes")
        for r in rows:
            print("NO_FRIDAY_ROW " + " | ".join(str(x) for x in r))
    assert all(r[6] == 0 for r in rows)
