"""One panel voice conversation per SPEAKER (``ZOE_VOICE_SESSION_PER_SPEAKER``, ``voice_speaker_sessions.py``).

The fault on main: a panel keeps ONE conversation, so a different voice inside five minutes continues the first person's
history. These tests pin the per-speaker rule and each privacy wall, against the REAL store, the REAL
``routers.voice_tts.voice_command`` identity block (the rig of ``test_voice_identity_freshness``: only the database rows and
the downstream lanes are faked) and the REAL wake warm.

Every id, name and sentence here is invented. Each test's docstring names the negative control that was run for real (the
code was broken, the test was seen to fail, the code was restored); several also carry an in-test control showing the same
rig DOES produce the unwanted result on main's path (flag off), so a pass is a verdict and not a dead rig.
"""
from __future__ import annotations

import asyncio
import inspect
import re
from collections import OrderedDict
from pathlib import Path

import pytest

pytestmark = pytest.mark.ci_safe

import conversation_context
import named_guests
import routers.voice_tts as voice_tts
import voice_session_bridge as vsb
import voice_speaker_sessions as vss
import voice_speculation
from conversation_context import ConversationContext
from test_voice_identity_freshness import ALICE, BOB, PANEL, _PanelStore, _pin_replay, _ts, _turn, _wire

FLAG = "ZOE_VOICE_SESSION_PER_SPEAKER"
CHILD = "kid-test"
GUEST_PERSON = "person-guest-1"
A, B = f"m:{ALICE}", f"m:{BOB}"
T0 = 50_000.0


class _Clock:
    def __init__(self, t: float):
        self.t = t

    def __call__(self) -> float:
        return self.t


@pytest.fixture
def clock(monkeypatch):
    """One clock for the slot idle (monotonic) and for both contexts' freshness (wall)."""
    c = _Clock(T0)
    monkeypatch.setattr(vss, "_clock", c)
    monkeypatch.setattr(vss, "_wall", c)
    monkeypatch.setattr(conversation_context.time, "time", c)
    return c


@pytest.fixture
def on(monkeypatch):
    monkeypatch.setenv(FLAG, "1")


def _slots(sessions, panel=PANEL):
    return (sessions.get(panel) or {}).get("slots") or {}


# ── the key ──────────────────────────────────────────────────────────────────────────────────────────────────────────────────

def test_speaker_key_classes():
    """Who gets which slot. A refused voice (verdict False) is never the member's ``m:`` slot even under that member's fresh
    PIN; a named guest is a guest whatever member scope the panel holds.
    Control run: ``if member and verdict is not False`` -> ``if member`` made the refused-voice lines fail."""
    guest = named_guests.Guest(person_id=GUEST_PERSON, name="Invented Guest", owner_user_id=ALICE)
    key = vss.speaker_key
    assert key(scope_user=ALICE, guest=None, verdict=True, attributed_user=ALICE) == A
    assert key(scope_user=ALICE, guest=None, verdict=None, attributed_user=ALICE) == A          # fresh PIN, no verdict
    assert key(scope_user=None, guest=None, verdict=None, attributed_user="guest") == vss.ANON  # no verdict, no PIN
    assert key(scope_user=None, guest=None, verdict=False, attributed_user="guest") == vss.ANON
    assert key(scope_user=ALICE, guest=None, verdict=False, attributed_user=ALICE) == f"u:{ALICE}"
    assert key(scope_user=None, guest=None, verdict=True, attributed_user=BOB) == f"u:{BOB}"    # scope withheld from a claim
    assert key(scope_user=ALICE, guest=guest, verdict=None, attributed_user=ALICE) == f"g:{GUEST_PERSON}"
    for sentinel in ("guest", "voice-daemon", "voice-guest", "", None):
        assert key(scope_user=sentinel, guest=None, verdict=None, attributed_user=sentinel) == vss.ANON


def test_child_member_has_their_own_slot_and_the_level_is_not_this_modules(clock):
    """A child is a member: their own ``m:`` slot, apart from every adult's. The restricted home-control level is the
    principal's (``panel_principal``) and nothing here reads or writes it.
    Control run: ``speaker_key`` returning one constant key for everyone made the two sessions equal and this fail."""
    s: dict = {}
    adult = vss.commit(s, PANEL, vss.speaker_key(scope_user=ALICE, guest=None, verdict=True, attributed_user=ALICE))
    assert set(_slots(s)) == {A}
    child = vss.commit(s, PANEL, vss.speaker_key(scope_user=CHILD, guest=None, verdict=True, attributed_user=CHILD))
    assert child != adult and set(_slots(s)) == {A, f"m:{CHILD}"}
    assert "panel_principal" not in inspect.getsource(vss).replace("``panel_principal``", "")


# ── slots, clocks, eviction ──────────────────────────────────────────────────────────────────────────────────────────────────

def test_second_member_gets_a_new_session_and_the_first_resumes_their_own(clock):
    """A, then B inside five minutes: B gets a new conversation; A, back inside five minutes of A's OWN last utterance, gets
    A's again; B's turn never moved A's clock. Session ids keep main's shape and carry no speaker.
    Control run: ``speaker_key`` returning one constant key for everyone made ``sb != sa`` fail; a commit that touched every
    slot's clock made the clock assertion fail."""
    s: dict = {}
    sa = vss.commit(s, PANEL, vss.speaker_key(scope_user=ALICE, guest=None, verdict=True, attributed_user=ALICE))
    clock.t += 60
    sb = vss.commit(s, PANEL, vss.speaker_key(scope_user=BOB, guest=None, verdict=True, attributed_user=BOB))
    assert sb != sa
    assert _slots(s)[A]["last_at"] == T0, "another member's turn reset the first member's idle clock"
    clock.t += 200                                   # 260 s after A's last utterance, 200 s after B's
    assert vss.commit(s, PANEL, A) == sa
    for sid in (sa, sb):
        assert re.fullmatch(rf"voice-panel-{PANEL}-[0-9a-f]{{8}}", sid)
        assert ALICE not in sid and BOB not in sid


def test_a_member_cannot_resume_after_their_own_idle_window(clock):
    """Owner decision 3 (pending, recommended default): a member resumes inside MEMBER_RESUME_S of their OWN last utterance
    and not after. Someone else talking in between does not keep it open.
    Control run: a commit that touched every slot's clock kept A's session alive past the window and this failed."""
    s: dict = {}
    sa = vss.commit(s, PANEL, A)
    clock.t += vss.MEMBER_RESUME_S - 10
    vss.commit(s, PANEL, B)                          # B speaks just before A's window closes
    clock.t += 20                                    # A's own window has now closed
    assert vss.peek(s, PANEL, A) is None
    assert vss.commit(s, PANEL, A) != sa


def test_unknown_voice_after_a_member_gets_the_shared_slot_not_the_members(clock):
    """WALL: an unknown voice never reads a member's conversation. It gets the panel's ONE shared slot, with the shorter
    idle (owner decision 1, pending).
    Control run: UNKNOWN_IDLE_S = 10**6 made the shorter-idle assertions fail; ``if member and verdict is not False`` ->
    ``if member`` (a refused voice under the member's PIN keyed as the member) made the first assertion fail."""
    s: dict = {}
    sa = vss.commit(s, PANEL, A)
    clock.t += 30
    assert vss.speaker_key(scope_user=ALICE, guest=None, verdict=False, attributed_user=ALICE) != A
    anon = vss.commit(s, PANEL, vss.speaker_key(scope_user=None, guest=None, verdict=False, attributed_user="guest"))
    assert anon != sa and set(_slots(s)) == {A, vss.ANON}
    clock.t += 30
    assert vss.commit(s, PANEL, vss.ANON) == anon, "two unknown voices do not share the one slot"
    clock.t += vss.UNKNOWN_IDLE_S + 1
    assert vss.peek(s, PANEL, vss.ANON) is None, "the shared slot outlived its shorter idle"
    assert vss.UNKNOWN_IDLE_S < vss.MEMBER_RESUME_S


def test_named_guest_gets_their_own_slot_and_never_a_members(clock):
    """WALL: a named guest's conversation is theirs alone: not the member whose PIN is fresh, not the shared slot.
    Control run: disabling the ``g:`` branch of ``speaker_key`` (the guest fell through to ``m:``) made this fail."""
    s: dict = {}
    guest = named_guests.Guest(person_id=GUEST_PERSON, name="Invented Guest", owner_user_id=ALICE)
    sa = vss.commit(s, PANEL, A)
    gkey = vss.speaker_key(scope_user=ALICE, guest=guest, verdict=None, attributed_user=ALICE)
    sg = vss.commit(s, PANEL, gkey)
    anon = vss.commit(s, PANEL, vss.ANON)
    assert len({sa, sg, anon}) == 3
    assert vss.commit(s, PANEL, gkey) == sg and vss.peek(s, PANEL, A) == sa


def test_fifth_speaker_evicts_only_the_least_recent_slot(clock):
    """Four slots a panel; the fifth speaker drops the least recently USED one, whole, and nobody else's.
    Control run: evicting the most recent other slot (``min`` -> ``max``) made the surviving-set assertion fail."""
    s: dict = {}
    ids = {}
    for i, key in enumerate(["m:p1", "m:p2", "m:p3", "m:p4"]):
        clock.t = T0 + i
        ids[key] = vss.commit(s, PANEL, key)
    clock.t = T0 + 10
    vss.commit(s, PANEL, "m:p1")                     # p1 is used again: p2 is now the least recent
    clock.t = T0 + 11
    ids["m:p5"] = vss.commit(s, PANEL, "m:p5")
    assert set(_slots(s)) == {"m:p1", "m:p3", "m:p4", "m:p5"} and len(_slots(s)) == vss.MAX_SLOTS == 4
    for key in ("m:p1", "m:p3", "m:p4"):
        assert vss.peek(s, PANEL, key) == ids[key]
    assert vss.commit(s, PANEL, "m:p2") != ids["m:p2"], "an evicted speaker was handed their old conversation back"


def test_peek_and_reserve_write_no_clock_and_create_no_slot(clock):
    """The peek / commit split: only ``commit`` writes. A reserved id is adopted by the SAME key's next commit only, and only
    for RESERVE_S; a different speaker's commit never gets it.
    Control run: ``reserve`` returning ``commit(...)`` made the no-slot and clock assertions fail."""
    s: dict = {}
    assert vss.peek(s, PANEL, A) is None and s == {}, "a peek created a panel entry"
    held = vss.reserve(s, PANEL, A)
    assert _slots(s) == {} and s[PANEL]["last_at"] < 0
    assert vss.commit(s, PANEL, B) != held, "another speaker adopted a reserved id"
    assert vss.commit(s, PANEL, A) == held
    before = _slots(s)[A]["last_at"]
    clock.t += 100
    assert vss.reserve(s, PANEL, A) == held and vss.peek(s, PANEL, A) == held
    assert _slots(s)[A]["last_at"] == before, "a reserve / peek extended a live conversation"
    stale = vss.reserve(s, PANEL, "m:late")
    clock.t += vss.RESERVE_S + 1
    assert vss.commit(s, PANEL, "m:late") != stale, "a reservation outlived its window"


# ── the two contexts ─────────────────────────────────────────────────────────────────────────────────────────────────────────

def _say(sessions, key, intent, slots, text):
    vss.commit(sessions, PANEL, key)
    vss.turn_context(sessions, PANEL, key).activate(intent, slots, text)


def test_cancel_that_from_another_voice_cannot_bind_to_a_personal_reminder(clock):
    """WALL: A sets a reminder; B says "cancel that" seconds later. On main the one panel context bound B's words to A's
    reminder. Per speaker, B's context has nothing of A's, and a reminder is never a household item.
    In-test control: A's own "cancel that" DOES resolve to the reminder (the resolver works; B is refused, not broken).
    Control run: adding "reminder_create" to HOUSEHOLD_NOW_INTENTS and "reminder_cancel" to HOUSEHOLD_NOW_RESULTS made B's
    assertion fail."""
    s: dict = {}
    _say(s, A, "reminder_create", {"title": "invented errand"}, "remind me about the invented errand")
    clock.t += 5
    assert vss.turn_context(s, PANEL, A).resolve_coreference("cancel that")[0] == "reminder_cancel"
    vss.commit(s, PANEL, B)
    ctx_b = vss.turn_context(s, PANEL, B)
    assert ctx_b.resolve_coreference("cancel that") == (None, None)
    assert ctx_b.last_text is None and ctx_b.last_intent is None
    assert s[PANEL].get("household") is None, "a personal item was kept as a household just-now item"


def test_household_action_from_another_voice_works_inside_two_minutes_and_not_after(clock):
    """Owner decision 2 (pending, recommended default): anyone may act on an allowlisted household action someone else just
    made, inside HOUSEHOLD_NOW_S, and not after. Lights, music and volume are what the resolver can follow up today.
    FOLLOWS THE CODE, not the design's example: the resolver has no timer follow-up at all (it tests for ``timer_set``; the
    intent is ``timer_create``), for the first speaker either, so "cancel the timer" is not a coreference case. A timer is
    still kept as a household item (structure only) and still expires.
    Control run: HOUSEHOLD_NOW_S = 10**6 made the "not after" assertion on the item fail; removing the household fallback
    from ``TurnContext.resolve_coreference`` made the "inside two minutes" assertions fail."""
    s: dict = {}
    _say(s, A, "music_play", {"query": "an invented album"}, "play an invented album")
    clock.t += 30
    vss.commit(s, PANEL, vss.ANON)
    assert vss.turn_context(s, PANEL, vss.ANON).resolve_coreference("cancel that") == ("music_stop", {})
    assert s[PANEL]["household"].slots == {}, "what was asked for was kept (only the class is needed)"
    clock.t += 91                                    # 121 s after the action
    assert vss.turn_context(s, PANEL, vss.ANON).resolve_coreference("cancel that") == (None, None)

    _say(s, A, "smart_home", {"action": "turn_off", "entity": "light.invented_lamp"}, "turn the invented lamp off")
    clock.t += 20
    vss.commit(s, PANEL, B)
    name, slots = vss.turn_context(s, PANEL, B).resolve_coreference("turn it back on")
    assert (name, slots.get("action"), slots.get("entity")) == ("smart_home", "turn_on", "light.invented_lamp")
    clock.t += 101
    assert vss.turn_context(s, PANEL, B).resolve_coreference("turn it back on") == (None, None)

    _say(s, A, "timer_create", {"duration": "ten minutes", "label": "invented"}, "set an invented timer")
    item = s[PANEL]["household"]
    assert (item.intent, item.slots) == ("timer_create", {}) and item.is_fresh()
    clock.t += 119
    assert item.is_fresh()
    clock.t += 2                                     # two minutes and one second: the recommended window, as a number
    assert not item.is_fresh(), "a household item outlived two minutes"


def test_household_item_keeps_structure_only_and_only_household_lists(clock):
    """The household item has no field for words and none for who; a NAMED or personal list is not a household item.
    Control run: making ``_household_item`` accept any list made the named-list assertion fail."""
    s: dict = {}
    _say(s, A, "list_add", {"item": "invented thing", "list_type": "shopping", "raw": "words as said"},
         "add an invented thing to the shopping list")
    item = s[PANEL]["household"]
    assert item.slots == {"item": "invented thing", "list_type": "shopping"}
    assert set(vars(item)) == {"intent", "slots", "at"}
    assert ALICE not in repr(item) and "words as said" not in repr(item) and "add an invented" not in repr(item)
    s2: dict = {}
    _say(s2, A, "list_add", {"item": "invented gift", "list_type": "shopping", "list_phrase": "my invented list"}, "x")
    _say(s2, A, "list_add", {"item": "invented pill", "list_type": "pharmacy"}, "x")
    assert s2[PANEL].get("household") is None


def test_a_named_list_never_enters_the_panel_wide_context(clock):
    """PRIVACY: the intent router gives a NAMED list as ``{"list_type": "", "list_name": name}`` (``_list_slots``). The empty
    type is in ``_HOUSEHOLD_LISTS``, so the type check alone let a private list's name and item into the panel-wide item, and
    the next voice's "show the list" / "remove that" resolved to it. A named (or phrased) list stays in the speaker's own slot.
    In-test control: an ordinary household shopping add from A still resolves for B, exactly as before.
    Control run: dropping the ``list_name`` condition from ``_household_item`` made the named-list assertions fail."""
    import intent_router

    named = intent_router._list_slots("the invented club list")
    assert named == {"list_type": "", "list_name": "invented club"}, "rig: the router's named-list shape changed"
    s: dict = {}
    _say(s, A, "list_add", {"item": "invented present", **named}, "add an invented present to the invented club list")
    assert s[PANEL].get("household") is None, "a named list entered the panel-wide context"
    clock.t += 10
    vss.commit(s, PANEL, B)
    assert vss.turn_context(s, PANEL, B).resolve_coreference("show the list") == (None, None)
    assert vss.turn_context(s, PANEL, B).resolve_coreference("remove that") == (None, None)
    # ... while A's own follow-up still works (refused for B, not broken)
    assert vss.turn_context(s, PANEL, A).resolve_coreference("show the list") == ("list_get_items",
                                                                                   {"list_name": "invented club"})

    # control: a household list type still enters the panel-wide context, as before
    s2: dict = {}
    _say(s2, A, "list_add", {"item": "invented bread", **intent_router._list_slots("shopping")}, "add invented bread")
    assert s2[PANEL]["household"].slots == {"item": "invented bread", "list_type": "shopping"}
    clock.t += 10
    vss.commit(s2, PANEL, B)
    assert vss.turn_context(s2, PANEL, B).resolve_coreference("remove that") == ("list_remove_item",
                                                                                 {"item": "invented bread"})


def test_household_item_never_enters_the_brain_prompt(clock):
    """WALL: the household item feeds the coreference resolver and nothing else. What the intent classifier is told about
    "the previous turn" (``intent_router`` reads ``context.last_text`` / ``last_intent``) is the speaker's own only, and no
    other module in zoe-data can name the item: the brain prompt builders never see it.
    Control run: ``TurnContext.last_intent`` falling back to the household item made the classifier-line assertion fail;
    a ``HouseholdNow`` name added to ``zoe_flue_client.py`` made the source scan fail."""
    s: dict = {}
    _say(s, A, "smart_home", {"action": "turn_off", "entity": "light.invented_lamp"}, "turn the invented lamp off")
    vss.commit(s, PANEL, B)
    ctx = vss.turn_context(s, PANEL, B)
    assert ctx.is_fresh(), "rig: the household item should be live for B's resolver"
    # exactly what intent_router._context_turns builds for the classifier
    line = (f"previous={ctx.last_text!r}; previous_intent={ctx.last_intent}"
            if ctx and ctx.is_fresh() and ctx.last_text else "")
    assert line == "" and ctx.last_intent is None and ctx.last_slots == {}
    # ... and when B's own context has gone stale while a newer household item is live, still nothing of it shows through
    _slots(s)[B]["context"].updated_at = clock.t        # B's own (empty) context, stamped now, then left to go stale
    clock.t += 130
    assert not _slots(s)[B]["context"].is_fresh()
    _say(s, A, "smart_home", {"action": "turn_on", "entity": "light.invented_lamp"}, "turn the invented lamp on")
    stale = vss.turn_context(s, PANEL, B)
    assert stale.is_fresh() and stale.resolve_coreference("turn it back off")[0] == "smart_home"
    assert (stale.last_intent, stale.last_text, stale.last_slots) == (None, None, {})
    # The item lives in the panel entry of ``_VOICE_SESSIONS`` under the key "household". No module that can reach that store
    # (or this module) names the key, and nothing anywhere names the type.
    root = Path(vss.__file__).resolve().parent
    readers = []
    for p in root.rglob("*.py"):
        if "tests" in p.parts or p.name == "voice_speaker_sessions.py":
            continue
        text = p.read_text(errors="ignore")
        reaches = "_VOICE_SESSIONS" in text or "voice_speaker_sessions" in text
        if "HouseholdNow" in text or (reaches and re.search(r"""["']household["']""", text)):
            readers.append(p.relative_to(root).as_posix())
    assert readers == [], f"the household just-now item is read outside its module: {readers}"


# ── the bridge and the forget ────────────────────────────────────────────────────────────────────────────────────────────────

def test_bridge_chain_never_crosses_slots(clock, monkeypatch):
    """"Where we left off" chains through ONE speaker's own sessions. A's new session after a pause points at A's old one,
    never at B's, and B's first session has no predecessor.
    In-test control: main's per-panel rollover DOES chain the next speaker's session to the previous speaker's.
    Control run: passing the panel's last session id (not the slot's own) to ``note_rollover`` made this fail."""
    monkeypatch.setenv(vsb._ENV, "1")
    monkeypatch.setattr(vsb, "_PRED", OrderedDict())
    s: dict = {}
    a1 = vss.commit(s, PANEL, A)
    clock.t += 60
    b1 = vss.commit(s, PANEL, B)
    clock.t += vss.MEMBER_RESUME_S + 1               # both lapse
    a2 = vss.commit(s, PANEL, A)
    b2 = vss.commit(s, PANEL, B)
    assert vsb._PRED.get(a2) == a1 and vsb._PRED.get(b2) == b1
    assert b1 not in vsb._PRED and a1 not in vsb._PRED
    assert b1 not in vsb._chain(a2) and a1 not in vsb._chain(b2)
    # control: main's one-session-per-panel rollover chains whoever speaks next to whoever spoke before
    monkeypatch.setattr(voice_tts, "_VOICE_SESSIONS", {})
    old = voice_tts._get_or_create_voice_session(PANEL)
    voice_tts._VOICE_SESSIONS[PANEL]["last_at"] -= voice_tts._VOICE_SESSION_TTL_S + 1
    assert vsb._PRED.get(voice_tts._get_or_create_voice_session(PANEL)) == old


def test_forget_drops_the_members_slot_and_context(clock, monkeypatch):
    """A forget drops that member's slots whole (session, context, reservation) on every panel, through both forget hooks,
    and nobody else's. Their next turn is a new conversation.
    Control run: ``drop_member`` returning 0 without dropping made the assertions fail."""
    import forget_redact
    import forget_session

    for hook in (forget_redact.clear_turn_caches, forget_session.note_forget):
        s: dict = {}
        monkeypatch.setattr(voice_tts, "_VOICE_SESSIONS", s)
        _say(s, A, "reminder_create", {"title": "invented errand"}, "remind me about the invented errand")
        sa = vss.peek(s, PANEL, A)
        sb = vss.commit(s, PANEL, B)
        other = vss.commit(s, "panel-two", A)
        vss.commit(s, PANEL, f"u:{ALICE}")
        vss.reserve(s, "panel-three", A)
        hook(ALICE)
        assert A not in _slots(s) and f"u:{ALICE}" not in _slots(s) and A not in _slots(s, "panel-two")
        assert s["panel-three"]["reserved"] == {}
        assert vss.peek(s, PANEL, B) == sb, "a forget dropped another member's conversation"
        new = vss.commit(s, PANEL, A)
        assert new not in (sa, other)
        assert vss.turn_context(s, PANEL, A).resolve_coreference("cancel that") == (None, None)


# ── speculation ──────────────────────────────────────────────────────────────────────────────────────────────────────────────

async def _speculative(key, verdict):
    """Run ``session_for_turn`` inside a speculative turn; return (slots before the verdict, slots after, session or None)."""
    s: dict = {}
    spawned: list = []
    gate = voice_speculation.open_gate(f"turn-{key.replace(':', '-')}-{verdict}")
    token = voice_speculation.bind(gate)
    try:
        def spawn(coro):
            spawned.append(asyncio.ensure_future(voice_speculation.defer_until_commit(coro, "background")))

        task = asyncio.ensure_future(vss.session_for_turn(s, PANEL, key, spawn=spawn))
        await asyncio.sleep(0.05)
        before = (dict(_slots(s)), task.done())
        gate.resolve(verdict)
        try:
            sid = await task
        except asyncio.CancelledError:
            sid = None
        await asyncio.gather(*spawned, return_exceptions=True)
        return before, dict(_slots(s)), sid
    finally:
        voice_speculation.unbind(token)
        voice_speculation.close_gate(gate)


@pytest.mark.asyncio
async def test_speculative_turn_without_a_claim_picks_no_slot_before_commit():
    """A speculative turn (the panel has not yet confirmed the utterance) from an unverified voice chooses NO slot until the
    commit, and none at all on a cancel. A member's speculative turn runs on a reserved id: no slot and no clock until the
    commit, nothing on a cancel.
    Control run: ``session_for_turn`` committing straight away whatever the gate made the "before" assertions fail."""
    (slots, done), after, sid = await _speculative(vss.ANON, "commit")
    assert slots == {} and done is False, "an unverified speculative turn chose a slot before its verdict"
    assert set(after) == {vss.ANON} and after[vss.ANON]["session_id"] == sid
    (slots, done), after, sid = await _speculative(vss.ANON, "cancel")
    assert slots == {} and after == {} and sid is None
    (slots, done), after, sid = await _speculative(A, "commit")
    assert slots == {} and done is True, "a member's speculative turn should run on a reserved id, with no slot yet"
    assert set(after) == {A} and after[A]["session_id"] == sid
    (slots, done), after, sid = await _speculative(A, "cancel")
    assert slots == {} and after == {} and sid, "a cancelled speculative turn created or extended a conversation"


# ── voice_command: the real identity block ───────────────────────────────────────────────────────────────────────────────────

class _ChatStore(_PanelStore):
    """The identity rig's two tables plus ``chat_messages`` rows keyed by session, so history is really read back."""

    def __init__(self):
        super().__init__()
        self.rows: dict = {}          # session id -> [(role, content, user)]
        self.owners: dict = {}        # session id -> [user ids the chat_sessions row was asked for]

    async def execute(self, sql, params=()):
        if "FROM CHAT_MESSAGES" in " ".join(sql.split()).upper():
            got = [{0: r, 1: c} for r, c, _u in self.rows.get(params[0], [])][-params[1]:]

            class _Rows:
                async def fetchall(self_inner):
                    return list(reversed(got))

            return _Rows()
        return await super().execute(sql, params)


def _rig(monkeypatch, *, skybridge_handles=True):
    import sys
    import types

    store = _ChatStore()
    seen = _wire(monkeypatch, store, skybridge_handles=skybridge_handles)
    seen["sessions"], seen["sky_contexts"], seen["contexts"] = [], [], []

    async def save_chat(session_id, role, content, user_id=None, **_kw):
        store.rows.setdefault(session_id, []).append((role, content, user_id))
        return True

    async def ensure_session(session_id, user_id, *_a, **_k):
        store.owners.setdefault(session_id, []).append(user_id)

    monkeypatch.setitem(sys.modules, "routers.chat", types.SimpleNamespace(
        _save_chat_message=save_chat, _ensure_user_and_chat_session=ensure_session))

    async def resolve_skybridge_request(text, user_id, *, context=None, db=None, **_kw):
        seen["sky_contexts"].append(dict(context or {}))
        if not skybridge_handles:
            return {"handled": False}
        return {"handled": True, "spoken_summary": "Here it is.", "intent": {"domain": "calendar", "action": "current"},
                "skybridge_context": {"domain": "calendar", "asked_by": user_id}, "cards": []}

    monkeypatch.setitem(sys.modules, "skybridge_service",
                        types.SimpleNamespace(resolve_skybridge_request=resolve_skybridge_request))

    async def consented(_uid, *_model):
        return True

    monkeypatch.setattr(voice_tts, "_voice_claim_consented", consented)
    return store, seen


def _session_of(store, text):
    """The session a turn's words were saved into (None = never saved: a guest turn)."""
    hits = [sid for sid, rows in store.rows.items() if any(c == text for _r, c, _u in rows)]
    assert len(hits) <= 1, f"one utterance was saved into several sessions: {hits}"
    return hits[0] if hits else None


async def _history(sid):
    return [h["content"] for h in await voice_tts._load_voice_history(sid, limit=20)]


@pytest.mark.asyncio
async def test_second_member_within_five_minutes_gets_empty_history(monkeypatch, on):
    """WALL (the fault itself): A talks, B talks inside five minutes. B's turn lands in a NEW session whose history holds
    none of A's words or Zoe's replies to A, and A's holds none of B's. A, speaking again, is back in A's own.
    In-test control: with the flag off the same rig puts both members' words into ONE session's history (main's fault).
    Control run: ``speaker_key`` returning one constant key for everyone made this fail."""
    store, seen = _rig(monkeypatch)
    await _turn(seen, "alice invented question one", voice_user_id=ALICE, voice_score=0.99)
    await _turn(seen, "bob invented question", voice_user_id=BOB, voice_score=0.99)
    await _turn(seen, "alice invented question two", voice_user_id=ALICE, voice_score=0.99)
    sa, sb = _session_of(store, "alice invented question one"), _session_of(store, "bob invented question")
    assert sa and sb and sa != sb
    assert _session_of(store, "alice invented question two") == sa, "the first member did not resume their own session"
    hist_b, hist_a = await _history(sb), await _history(sa)
    assert hist_b and not any("alice" in h for h in hist_b), f"B was given A's words: {hist_b}"
    assert not any("bob" in h for h in hist_a)
    assert {u for _r, _c, u in store.rows[sa]} == {ALICE} and {u for _r, _c, u in store.rows[sb]} == {BOB}

    # control: main (flag off) continues A's session for B
    monkeypatch.delenv(FLAG)
    store2, seen2 = _rig(monkeypatch)
    await _turn(seen2, "alice invented question one", voice_user_id=ALICE, voice_score=0.99)
    await _turn(seen2, "bob invented question", voice_user_id=BOB, voice_score=0.99)
    shared = _session_of(store2, "bob invented question")
    assert shared == _session_of(store2, "alice invented question one")
    assert any("alice" in h for h in await _history(shared))


@pytest.mark.asyncio
async def test_chat_session_owner_is_the_speaker(monkeypatch, on):
    """Chat rows land in a session owned by the actual speaker: every session's ``chat_sessions`` row is asked for exactly
    one member, the one who spoke in it.
    In-test control: with the flag off one session is asked for BOTH members (main: the owner is whoever spoke first).
    Control run: ``speaker_key`` returning one constant key for everyone made the one-owner assertion fail."""
    store, seen = _rig(monkeypatch)
    for who in (ALICE, BOB, ALICE):
        await _turn(seen, f"{who} invented words", voice_user_id=who, voice_score=0.99)
    assert len(store.owners) == 2
    assert sorted(set(v).pop() for v in store.owners.values() if len(set(v)) == 1) == sorted([ALICE, BOB])
    monkeypatch.delenv(FLAG)
    store2, seen2 = _rig(monkeypatch)
    for who in (ALICE, BOB):
        await _turn(seen2, f"{who} invented words", voice_user_id=who, voice_score=0.99)
    assert [set(v) for v in store2.owners.values()] == [{ALICE, BOB}]


@pytest.mark.asyncio
async def test_unknown_and_refused_voices_never_read_a_member_slot(monkeypatch, on):
    """WALL: after a verified member, (1) a voice with no verdict and (2) a voice the gate REFUSED both get the shared slot;
    (3) a refused voice while that member's PIN is fresh is filed under the member by the existing rules but still never
    enters the member's own conversation; none of them is handed the member's Skybridge follow-up context.
    In-test control: the member's own next turn IS handed their context.
    Control run: ``if member and verdict is not False`` -> ``if member`` put the refused voice in the member's session
    and made this fail."""
    store, seen = _rig(monkeypatch)
    await _turn(seen, "alice invented question", voice_user_id=ALICE, voice_score=0.99)
    sa = _session_of(store, "alice invented question")
    slots = _slots(voice_tts._VOICE_SESSIONS)
    assert set(slots) == {A} and slots[A]["session_id"] == sa
    await _turn(seen, "unknown invented words")                                   # no verdict, no PIN
    await _turn(seen, "refused invented words", voice_user_id=ALICE, voice_score=0.10)
    assert set(slots) == {A, vss.ANON} and slots[vss.ANON]["session_id"] != sa
    assert seen["sky_contexts"][1:] == [{}, {"domain": "calendar", "asked_by": "guest"}], "the member's context leaked"
    store.session = {"user_id": ALICE, "last_seen_at": _ts(20)}                   # Alice's PIN is fresh
    await _turn(seen, "refused under pin invented words", voice_user_id=ALICE, voice_score=0.10)
    filed = _session_of(store, "refused under pin invented words")
    assert filed and filed != sa and slots[f"u:{ALICE}"]["session_id"] == filed
    assert not any("alice invented question" in h for h in await _history(filed))
    assert seen["sky_contexts"][-1] == {}
    await _turn(seen, "alice invented question two", voice_user_id=ALICE, voice_score=0.99)
    assert seen["sky_contexts"][-1] == {"domain": "calendar", "asked_by": ALICE}   # control: her own context is hers


@pytest.mark.asyncio
async def test_named_guest_turn_never_lands_in_a_members_slot(monkeypatch, on):
    """WALL, through the real handler: a voice matched to a named guest, on a panel where a member's PIN is fresh, gets the
    guest's own slot; the member's conversation is untouched and its clock is not moved.
    In-test control: the same turn with no guest match IS the PIN member's slot.
    Control run: disabling the ``g:`` branch of ``speaker_key`` made this fail."""
    store, seen = _rig(monkeypatch)
    store.session = {"user_id": ALICE, "last_seen_at": _ts(20)}
    await _turn(seen, "alice invented question")                                  # no verdict + fresh PIN = Alice's slot
    slots = _slots(voice_tts._VOICE_SESSIONS)
    assert set(slots) == {A}
    stamp = slots[A]["last_at"]
    guest = named_guests.Guest(person_id=GUEST_PERSON, name="Invented Guest", owner_user_id=ALICE)

    async def accept(payload, caller, *, member_identified):
        return guest

    monkeypatch.setattr(named_guests, "accept", accept)
    await _turn(seen, "guest invented words")
    assert set(slots) == {A, f"g:{GUEST_PERSON}"}
    assert slots[f"g:{GUEST_PERSON}"]["session_id"] != slots[A]["session_id"] and slots[A]["last_at"] == stamp
    assert seen["sky_contexts"][-1] == {}


@pytest.mark.asyncio
async def test_no_verdict_uses_the_pin_members_slot_or_the_shared_one(monkeypatch, on):
    """No verdict with a fresh PIN: the PIN member's slot. No verdict without one: the shared slot.
    Control run: ``verdict is not False`` -> ``verdict is True`` (no verdict never a member) made the PIN half fail."""
    store, seen = _rig(monkeypatch)
    await _turn(seen, "invented words one")
    slots = _slots(voice_tts._VOICE_SESSIONS)
    assert set(slots) == {vss.ANON}
    store.session = {"user_id": BOB, "last_seen_at": _ts(20)}
    await _turn(seen, "invented words two")
    assert set(slots) == {vss.ANON, B} and _session_of(store, "invented words two") == slots[B]["session_id"]


@pytest.mark.asyncio
async def test_pin_replay_lands_in_the_pin_members_slot(monkeypatch, on):
    """The PIN replay carries the session that was open when the PIN was asked for (the unknown voice's). It is re-keyed to
    the PIN member's own slot. An explicit session from any other caller still wins, untouched by this module.
    Control run: ``takes_turn`` refusing every explicit session (the replay kept the stashed, shared session) made this
    fail."""
    store, seen = _rig(monkeypatch)
    await _turn(seen, "invented words before the pin")
    slots = _slots(voice_tts._VOICE_SESSIONS)
    stashed = slots[vss.ANON]["session_id"]
    store.session = {"user_id": ALICE, "last_seen_at": _ts(1)}
    await _turn(seen, "invented replayed words", session_id=stashed, **_pin_replay(ALICE))
    landed = _session_of(store, "invented replayed words")
    assert landed and landed != stashed and slots[A]["session_id"] == landed
    await _turn(seen, "invented explicit words", session_id="bridge-session-1", voice_user_id=BOB, voice_score=0.99)
    assert _session_of(store, "invented explicit words") == "bridge-session-1" and B not in slots


@pytest.mark.asyncio
async def test_each_speaker_gets_their_own_it_and_that_through_the_handler(monkeypatch, on):
    """The handler hands intent detection the SPEAKER's context: what A's turn activated is not what B's detection sees.
    In-test control: flag off, both turns are handed the one panel context, already holding A's words.
    Control run: the handler using the panel context with the flag on (``if _slot_key is not None`` -> ``if False``) made
    this fail."""
    import sys

    async def run():
        store, seen = _rig(monkeypatch, skybridge_handles=False)
        got = []

        async def detect(text, user, context=None):
            got.append((user, context, getattr(context, "last_text", None)))
            return None

        sys.modules["intent_router"].detect_and_extract_intent = detect
        await _turn(seen, "alice invented words", voice_user_id=ALICE, voice_score=0.99)
        got[-1][1].activate("reminder_create", {"title": "invented errand"}, "alice invented words")
        await _turn(seen, "bob invented words", voice_user_id=BOB, voice_score=0.99)
        return got

    got = await run()
    assert [g[0] for g in got] == [ALICE, BOB], f"rig did not reach intent detection: {got}"
    assert isinstance(got[1][1], vss.TurnContext) and got[1][2] is None
    assert got[1][1].resolve_coreference("cancel that") == (None, None)
    monkeypatch.delenv(FLAG)
    got = await run()
    assert isinstance(got[1][1], ConversationContext) and got[1][2] == "alice invented words"


@pytest.mark.asyncio
async def test_window_turn_from_another_member_does_not_touch_the_first_members_clock(monkeypatch, on):
    """A follow-up-window turn (no wake word) from a DIFFERENT verified member goes to their own slot; the first member's
    slot and clock are untouched.
    Control run: a commit that touched every slot's clock made the clock assertion fail."""
    store, seen = _rig(monkeypatch)
    await _turn(seen, "alice invented words", voice_user_id=ALICE, voice_score=0.99)
    slots = _slots(voice_tts._VOICE_SESSIONS)
    stamp, sa = slots[A]["last_at"], slots[A]["session_id"]
    await asyncio.sleep(0.02)
    await _turn(seen, "bob invented window words", voice_user_id=BOB, voice_score=0.99, window=True)
    assert slots[A] == {**slots[A], "last_at": stamp, "session_id": sa}
    assert slots[B]["session_id"] != sa and slots[B]["last_at"] > stamp


def _commit_order_ok(route_src: str) -> bool:
    """In a /turn route: the window drop is decided before the turn is handed to ``voice_command``."""
    drop, hand = route_src.find("_window_speaker_drop("), route_src.rfind("voice_command(")
    return 0 <= drop < hand


def test_dropped_window_turn_creates_no_slot_and_extends_nothing():
    """A window turn the speaker gate drops never reaches ``voice_command``, and ``voice_command`` is the only place a
    conversation is committed: so a dropped turn creates no slot and extends nothing. Pinned on the source: both /turn
    routes decide the drop before the hand-over, and only ``voice_command`` calls ``session_for_turn``.
    In-test control: the same check fails on a route body with the two in the other order.
    Control run: a second ``_speaker_sessions.commit(...)`` call added to the router made the only-writers assertion
    fail."""
    src = inspect.getsource(voice_tts)
    for route in (voice_tts.voice_turn, voice_tts.voice_turn_stream):
        assert _commit_order_ok(inspect.getsource(route)), route.__name__
    assert not _commit_order_ok("await voice_command(p)\nif await _window_speaker_drop(p): return")
    writers = re.findall(r"_speaker_sessions\.(commit|session_for_turn|reserve|warm_session)\(", src)
    assert sorted(writers) == ["session_for_turn", "warm_session"]
    assert "_speaker_sessions.session_for_turn(" in inspect.getsource(voice_tts.voice_command)
    assert "_speaker_sessions.warm_session(" in inspect.getsource(voice_tts._prewarm_brain_for_panel)


# ── the wake ─────────────────────────────────────────────────────────────────────────────────────────────────────────────────

def _wake_rig(monkeypatch, member=""):
    import zoe_core_client
    import zoe_flue_client

    warmed: list = []

    async def fresh(panel_id, fallback_db=None):
        return member or None

    async def worker(user_id, session_id, *, voice_mode=False):
        warmed.append((user_id, session_id))
        return True

    async def kv(_member=""):
        return "warmed"

    async def facts(_user):
        return ("facts", None)

    monkeypatch.setattr(voice_tts, "_brain_prewarm_on_wake_enabled", lambda: True)
    monkeypatch.setattr(voice_tts, "_resolve_fresh_panel_member", fresh)
    monkeypatch.setattr(voice_tts, "_voice_brain_memory", facts)
    monkeypatch.setattr(zoe_core_client, "prewarm", worker)
    monkeypatch.setattr(zoe_flue_client, "warm_kv_prefix", kv)
    monkeypatch.setenv("ZOE_BRAIN_BACKEND", "core")
    monkeypatch.delenv("ZOE_BRAIN_FAILOVER", raising=False)
    return warmed


@pytest.mark.asyncio
async def test_wake_without_an_utterance_creates_and_extends_nothing(monkeypatch, on):
    """WALL of the idle clock: a wake word with no utterance creates no conversation and extends none (measured on main: 107
    of 185 wakes did). The warm still runs, on the likely speaker's LIVE session or on a reserved id; a turn that does
    follow adopts that id, so the warm is not wasted.
    In-test control: with the flag off the same wake creates a session and resets its clock (main).
    Control run: ``warm_session`` returning ``commit(...)`` made the no-slot and the clock assertions fail."""
    sessions: dict = {}
    monkeypatch.setattr(voice_tts, "_VOICE_SESSIONS", sessions)
    warmed = _wake_rig(monkeypatch)
    await voice_tts._prewarm_brain_for_panel(PANEL)
    assert warmed and warmed[-1][0] == "guest", "rig: the wake warm did not run"
    assert _slots(sessions) == {} and sessions[PANEL]["session_id"] == "", "a wake created a conversation"
    assert vss.commit(sessions, PANEL, vss.ANON) == warmed[-1][1], "the turn after the wake did not adopt the warmed id"

    warmed = _wake_rig(monkeypatch, member=ALICE)
    live = vss.commit(sessions, PANEL, A)
    sessions[PANEL]["slots"][A]["last_at"] -= 200          # Alice last spoke 200 s ago
    stamp = sessions[PANEL]["slots"][A]["last_at"]
    anon_stamp = sessions[PANEL]["slots"][vss.ANON]["last_at"]
    for _ in range(3):
        await voice_tts._prewarm_brain_for_panel(PANEL)
    assert warmed[-1] == (ALICE, live), "the wake did not warm the likely speaker's live session"
    assert sessions[PANEL]["slots"][A]["last_at"] == stamp, "a wake extended a conversation"
    assert sessions[PANEL]["slots"][vss.ANON]["last_at"] == anon_stamp and set(_slots(sessions)) == {A, vss.ANON}

    # control: main's wake creates the panel session and resets its clock
    monkeypatch.delenv(FLAG)
    main: dict = {}
    monkeypatch.setattr(voice_tts, "_VOICE_SESSIONS", main)
    await voice_tts._prewarm_brain_for_panel(PANEL)
    first = main[PANEL]["last_at"]
    main[PANEL]["last_at"] -= 200
    await voice_tts._prewarm_brain_for_panel(PANEL)
    assert main[PANEL]["session_id"] and main[PANEL]["last_at"] >= first


# ── flag off ─────────────────────────────────────────────────────────────────────────────────────────────────────────────────

@pytest.mark.asyncio
async def test_flag_off_is_main(monkeypatch):
    """Flag OFF (the default): this module chooses nothing and writes nothing. The handler mints the panel session exactly as
    main does, the panel entry has main's keys and no ``slots``, the Skybridge follow-up context is the panel's, and the
    wake uses the panel session. Every writer of the module is made to raise, so a call from the off path fails the test.
    In-test control: the same rig with the flag on DOES go through the module (``slots`` appear).
    Control run: ``enabled()`` returning True made the writers raise and this fail."""
    monkeypatch.delenv(FLAG, raising=False)
    assert vss.enabled() is False and vss.takes_turn({}, PANEL, "", "device") is False

    def boom(*_a, **_k):
        raise AssertionError("voice_speaker_sessions wrote on the flag-off path")

    with monkeypatch.context() as off:
        for name in ("commit", "reserve", "session_for_turn", "warm_session", "turn_context", "ensure_panel", "speaker_key"):
            off.setattr(vss, name, boom)
        store, seen = _rig(off)
        minted = []
        real = voice_tts._get_or_create_voice_session
        off.setattr(voice_tts, "_get_or_create_voice_session", lambda p: minted.append(real(p)) or minted[-1])
        await _turn(seen, "alice invented words", voice_user_id=ALICE, voice_score=0.99)
        await _turn(seen, "bob invented words", voice_user_id=BOB, voice_score=0.99)
        entry = voice_tts._VOICE_SESSIONS[PANEL]
        assert len(minted) == 2 and minted[0] == minted[1] == entry["session_id"]
        assert set(entry) == {"session_id", "last_at", "skybridge_context"}
        assert _session_of(store, "alice invented words") == _session_of(store, "bob invented words") == minted[0]
        assert seen["sky_contexts"] == [{}, {"domain": "calendar", "asked_by": ALICE}]     # the panel's one context, as on main
        warmed = _wake_rig(off)
        await voice_tts._prewarm_brain_for_panel(PANEL)
        assert warmed[-1][1] == minted[0] and len(minted) == 3

    monkeypatch.setenv(FLAG, "1")                         # control: on, the same rig goes through the module
    store, seen = _rig(monkeypatch)
    await _turn(seen, "alice invented words", voice_user_id=ALICE, voice_score=0.99)
    assert set(_slots(voice_tts._VOICE_SESSIONS)) == {A}


def test_flag_is_registered_and_default_off():
    """The flag is in the registry, a bool, default off. Control run: removing the registry line made this fail."""
    import flag_registry

    entry = flag_registry.FLAGS[FLAG]
    assert entry.default is False and entry.type == "bool"
