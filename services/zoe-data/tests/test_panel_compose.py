"""A composed card on the panel for a spoken answer with no built screen (``ZOE_PANEL_COMPOSE``, default off).

Pinned here (invented words only; no DB, no network, no model):

* the order: a built domain wins, a state-changing tool turn is a built domain's business, chit-chat / a clarifying
  question / an unclear turn stay text, and a sensitive answer stays text for a viewer who is not a verified member;
* the pre-check and the local composer: steps, a schedule, a comparison, a list and a few numbers each become a
  catalogue tree that fits the panel, built from the reply's own words;
* the late action: one ``panel_card`` frame on the panel's own channel, after ``voice:done``; a card for an old turn
  is dropped; a timeout, a decline and an invalid or oversized tree leave the text alone (no frame);
* flag off: a streamed voice turn sends exactly the frames it sends on main, creates no task and keeps no state;
* the decline root: only in the grammar when asked for, so the desktop composer's request is unchanged.

Negative controls run (each change made, the named test seen red, then restored):
  NC1 ``decide``: drop the ``routed != "chat"`` refusal            -> test_a_built_domain_never_gets_a_composed_card
  NC2 ``decide``: drop the ``not viewer_verified and _sensitive``  -> test_private_answer_stays_text_for_an_unverified_viewer
  NC3 ``decide``: drop the all-questions refusal                   -> test_chit_chat_clarifying_and_unclear_turns_stay_text
  NC4 ``_run``: drop the ``_latest.get(panel_id) != turn_key``     -> test_a_card_for_an_old_turn_is_dropped
  NC5 ``_run``: replace ``fit_panel(tree)`` with ``tree``          -> test_an_invalid_or_oversized_tree_is_rejected
  NC6 ``mode``: return "local" regardless of the flag              -> test_flag_off_sends_exactly_todays_frames
  NC7 ``_run``: wait_for timeout raised to 60 s                    -> test_a_timeout_leaves_the_text
  NC8 ``note_turn``: do not cancel the task in flight              -> test_a_new_turn_cancels_the_compose_in_flight
  NC9 ``compose_card``: ignore ``may_decline`` (always allow None) -> test_the_decline_root_is_opt_in
  NC10-NC12 and NC14 (where the model composer may run) and NC13: in the docstrings of those tests.
"""
from __future__ import annotations

import asyncio
import ipaddress
import json
import threading
import time
from pathlib import Path

import pytest

import panel_compose as pc
import ui_catalog
import ui_compose
import voice_session
from card_contract import CardContractError
from test_voice_stream_screen import PANEL, _settle, _turn, _wire

pytestmark = pytest.mark.ci_safe

STEPS = ("how do i fold a paper womble",
         "Sure. First, crease the sheet in half. Then fold both corners to the middle. Finally, tuck the tail under.")
LIST = ("what do i need for snark soup", "You will need leeks, two potatoes, a tin of beans, and some stock.")
COMPARE = ("is the snark bus or the womble train better",
           "The snark bus takes 40 minutes and costs three dollars. The womble train takes 25 minutes but only runs hourly.")
SCHEDULE = ("plan my saturday in gribbleton",
            "Start at 9 AM with the market, then the gallery at 11:30 AM, and lunch by the river at 1 PM.")
NUMBERS = ("how big is the gribble reef",
           "It is about 340 kilometres long. It covers roughly 12,000 hectares. The water stays near 24 degrees.")
CHAT = ("how are you today", "I'm doing well, thanks for asking! It has been a calm, quiet evening so far.")


COMPOSER = "http://127.0.0.1:18934"   # an invented composer server that is not on the voice path


def _model(monkeypatch, url=COMPOSER):
    monkeypatch.setenv(pc.ENV, "model")
    monkeypatch.setenv(pc.ENV_URL, url)


def _prime_own(addresses=()):
    """Seed the own-address cache as a completed off-loop read would (this machine owns none of the test addresses)."""
    pc._own_cache[0], pc._own_cache[1] = time.monotonic() + 600, frozenset(addresses)


@pytest.fixture(autouse=True)
def _clean(monkeypatch):
    for name in (pc.ENV, pc.ENV_BUDGET_S, pc.ENV_URL, *pc._VOICE_SERVER_ENVS):
        monkeypatch.delenv(name, raising=False)
    pc.reset()
    yield
    pc.reset()


class _Sent:
    def __init__(self, monkeypatch):
        self.frames: list[tuple[str, str, dict]] = []

        async def send(panel_id, event, data):
            self.frames.append((panel_id, event, data))
            return 1

        monkeypatch.setattr(voice_session, "send_to_panel", send)


def _decide(heard, reply, **kw):
    kw.setdefault("routed", "chat")
    kw.setdefault("viewer_verified", False)
    return pc.decide(heard=heard, reply=reply, **kw)


# ── the order ────────────────────────────────────────────────────────────────

def test_a_built_domain_never_gets_a_composed_card():
    assert _decide(*LIST) == (True, "ok")                              # control: the same answer on the chat lane
    for built in ("weather", "lists", "calendar", "smart_home", "music", "reminders", "timers"):
        assert _decide(*LIST, routed=built) == (False, "built")
    assert _decide(*LIST, tools=["list_add"]) == (False, "built"), "a tool that changes something is not ours to draw"
    assert _decide(*LIST, tools=["web_search"]) == (True, "ok"), "a lookup-only tool turn may still get a card"


def test_chit_chat_clarifying_and_unclear_turns_stay_text():
    assert _decide(*CHAT) == (False, "plain")
    assert _decide("tell me a joke", "Why did the womble cross the road? To get to the other snark.") == (False, "plain")
    assert _decide("which one", "Did you mean leeks, potatoes, or beans?") == (False, "clarifying")
    assert _decide("leeks", LIST[1]) == (False, "unclear"), "a one-word transcript is not a request we understood"
    assert _decide(LIST[0], LIST[1], degraded=True) == (False, "unclear")
    assert _decide(LIST[0], "") == (False, "empty")
    # prose with commas is not a list
    assert _decide("will it be nice", "I think so, but rain and wind are likely later on today.") == (False, "plain")
    assert _decide("who was first", "That was Orla Vance, in 1971, and she stayed for three days.") == (False, "plain")


def test_private_answer_stays_text_for_an_unverified_viewer(monkeypatch):
    import restraint

    monkeypatch.setattr(restraint, "classify", lambda text, **_k: ("health",) if "snarkitis" in str(text) else ())
    private = ("what do i take for my snarkitis", "You take the blue tablets, the green drops, and the amber syrup.")
    assert _decide(*private, viewer_verified=False) == (False, "private")
    assert _decide(*private, viewer_verified=True) == (True, "ok"), "the verified member it belongs to may see it"
    assert _decide(*LIST, viewer_verified=False) == (True, "ok"), "nothing sensitive: a guest gets the card too"

    def boom(*_a, **_k):
        raise RuntimeError("lexicon unavailable")

    monkeypatch.setattr(restraint, "classify", boom)
    assert _decide(*LIST, viewer_verified=False) == (False, "private"), "cannot tell = private"


@pytest.mark.asyncio
async def test_the_private_check_never_runs_on_the_voice_loop(monkeypatch):
    """``restraint.classify`` can load the lexicon and model data on a cold cache, so it never runs on the event loop's
    thread: ``offer`` (on the voice loop) leaves it out, and ``_run`` makes it in a worker thread. A private answer for an
    unverified viewer still gets no card, the verified member's does, and a turn that moved on during the check is stale.

    Negative control run: ``offer`` calling ``decide`` without ``privacy=False`` (the earlier wiring) -> red (classify ran
    on the loop thread).
    """
    import restraint

    monkeypatch.setenv(pc.ENV, "local")
    sent = _Sent(monkeypatch)
    loop_thread = threading.get_ident()
    threads: list[int] = []
    gate = threading.Event()

    def spy(text, **_k):
        threads.append(threading.get_ident())
        gate.wait(5)
        return ("health",) if "snarkitis" in str(text) else ()

    monkeypatch.setattr(restraint, "classify", spy)
    private = ("what do i take for my snarkitis", "You take the blue tablets, the green drops, and the amber syrup.")
    pc.note_turn(PANEL, "t1")
    gate.set()
    assert await _offer(private, turn_key="t1") == "private" and not sent.frames
    pc.note_turn(PANEL, "t2")
    assert await _offer(private, turn_key="t2", viewer_verified=True) == "sent", "the verified member's card"
    pc.note_turn(PANEL, "t3")
    assert await _offer(LIST, turn_key="t3") == "sent"
    assert threads and loop_thread not in threads, "classify ran on the voice loop's thread"
    # a newer turn while the check is still running in its thread: the old card is stale
    gate.clear()
    pc.note_turn(PANEL, "t4")
    task = _offer(LIST, turn_key="t4")
    await asyncio.sleep(0.05)
    pc._latest[PANEL] = "t5"                    # the panel moved on (without the cancel note_turn would also do)
    gate.set()
    assert await task == "stale" and len(sent.frames) == 2


# ── the pre-check and the local composer ─────────────────────────────────────

def _names(tree):
    out = [tree["component"]]
    for child in tree.get("children") or []:
        out.extend(_names(child))
    return out


def _strings(tree):
    out = [v for k, v in tree.items() if isinstance(v, str) and k != "component" and k not in ("role", "tone", "gap", "icon")]
    for child in tree.get("children") or []:
        out.extend(_strings(child))
    return out


@pytest.mark.parametrize("turn,shape,must_have", [
    (STEPS, "steps", ["Steps", "Step", "Step", "Step"]),
    (LIST, "list", ["ListRow"] * 4),
    (COMPARE, "compare", ["Compare", "Option", "Option"]),
    (SCHEDULE, "schedule", ["ListRow"] * 3),
    (NUMBERS, "numbers", ["Grid", "Stat", "Stat", "Stat"]),
])
def test_each_shape_becomes_a_catalogue_tree_that_fits_the_panel(turn, shape, must_have):
    got, tree = pc.structure(*turn)
    assert got == shape
    names = _names(pc.fit_panel(tree))
    for name in set(must_have):
        assert names.count(name) == must_have.count(name), (name, names)
    # the card shows the reply's own words: every word on it was heard or said
    said = (turn[0] + " " + turn[1]).lower()
    for s in _strings(tree):
        for word in s.lower().replace(":", " ").split():
            assert word.strip(".,?!") in said, f"{word!r} is on the card but was never said"


def test_local_card_details():
    rows = [c for c in pc.compose_local(*SCHEDULE)["children"] if c["component"] == "ListRow"]
    assert [(r["title"], r["detail"]) for r in rows] == [
        ("Start with the market", "9 AM"), ("The gallery", "11:30 AM"), ("Lunch by the river", "1 PM")]
    opts = [c for c in pc.compose_local(*COMPARE)["children"] if c["component"] == "Compare"][0]["children"]
    assert [(o["label"], o["value"]) for o in opts] == [("The snark bus", "40 minutes"), ("The womble train", "25 minutes")]
    assert pc.compose_local(*CHAT) is None


def test_a_signed_number_or_a_fraction_is_never_shown_wrong():
    """A value after a minus sign, a dash or a slash is never put on a card: no "20 metres" for -20, no "2 cup" for 1/2.

    Negative control run: ``_NUM_RX`` back to ``(?<![\\w.:])`` with no ``(?![/\\d])`` -> the minus, fraction and range rows
    go red (a card is built with the sign or the numerator lost).
    """
    heard = "how far down are the gribble sites"
    for reply in ("The first site is -20 metres. The second site is 30 metres.",
                  "The first site is −20 metres. The second site is 30 metres.",
                  "The first mix needs 1/2 cup of flour. The second mix needs 3/4 cup of flour.",
                  "The snark walk takes 5-10 minutes. The womble walk takes 20 minutes."):
        assert pc.compose_local(heard, reply) is None, reply
    assert pc.compose_local("is the snark bus or the womble train better",
                            "The snark bus is -3 dollars. The womble train is 4 dollars.") is None
    # control: the same shape with plain numbers is a card, with the values whole
    tree = pc.compose_local(heard, "The first site is 20 metres. The second site is 30 metres.")
    stats = [c for c in tree["children"] if c["component"] == "Grid"][0]["children"]
    assert [s["value"] for s in stats] == ["20 metres", "30 metres"]


def test_a_dotted_or_coloned_time_is_read_whole_or_not_at_all():
    """"7.30am" is one time, never "30am" with "7." left in the title; a value inside a longer dotted / coloned run
    (10:30:15, 12.03.2026, 1.2.3) is never shown as part of itself.

    Negative control run: ``_CLOCK_RX`` / ``_NUM_RX`` back to the earlier patterns -> red (a "30am" detail, a "7." title,
    a dated or seconds card built from a fragment).
    """
    plan = "plan my saturday in gribbleton"
    tree = pc.compose_local(plan, "Begin at 7.30am with breakfast. Leave at 8.30am for the station.")
    rows = [(r["title"], r["detail"]) for r in tree["children"] if r["component"] == "ListRow"]
    assert rows == [("Begin with breakfast", "7.30am"), ("Leave for the station", "8.30am")]
    assert pc.compose_local(plan, "Begin at 10:30:15 with breakfast. Leave at 11:45:00 for the station.") is None
    assert pc.compose_local(plan, "Begin on 12.03.2026 at the market. Then 13.03.2026 at the gallery.") is None
    heard = "how far down are the gribble sites"
    assert pc.compose_local(heard, "The first site is 12.03.2026 metres. The second site is 30 metres.") is None
    tree = pc.compose_local(heard, "Version 1.2.3 has 40 snarks. Version 1.2.4 has 50 snarks.")
    stats = [c for c in tree["children"] if c["component"] == "Grid"][0]["children"]
    assert [x["value"] for x in stats] == ["40 snarks", "50 snarks"], "a version is never a value"
    # control: a plain decimal is still one whole value
    tree = pc.compose_local(heard, "The first site is 20.5 metres. The second site is 30 metres.")
    assert [x["value"] for x in [c for c in tree["children"] if c["component"] == "Grid"][0]["children"]] == [
        "20.5 metres", "30 metres"]


def test_a_list_is_never_split_inside_a_number():
    """A comma or colon with a digit on both sides is inside a value (1,000 / 1,000,000 / a decimal 1,5 / 10:30): a list
    row is the whole quantity, never "1" and "000 grams of rice", and a quantity never straddles the title and a row.

    Negative controls run: the list split back to ``body.split(",")`` -> red (rows "1" and "000 ..."); ``_LEAD_RX`` back to
    the greedy ``^(.*\\b...)`` -> red (title "You need 1,000 grams of", row "Rice").
    """
    def rows(reply):
        tree = pc.compose_local("what do i need for snark soup", reply)
        assert tree is not None, reply
        return ([c["text"] for c in tree["children"] if c.get("role") == "title"],
                [c["title"] for c in tree["children"] if c["component"] == "ListRow"])

    assert rows("You need 1,000 grams of rice, 500 grams of beans, and 300 grams of peas.") == (
        ["You need"], ["1,000 grams of rice", "500 grams of beans", "300 grams of peas"])
    assert rows("You need 1,5 kg of rice, 2 kg of beans, and 3 kg of peas.") == (
        ["You need"], ["1,5 kg of rice", "2 kg of beans", "3 kg of peas"])
    assert rows("Pack 1,000,000 snarks, two wombles, and a hat.")[1] == ["1,000,000 snarks", "Two wombles", "A hat"]
    assert rows("Stops at 10:30, the snark mill, the womble pond, and the gate.") == (
        [], ["Stops at 10:30", "The snark mill", "The womble pond", "The gate"])
    # control: a plain list and a lead colon still split as before
    assert rows(LIST[1])[1] == ["Leeks", "Two potatoes", "A tin of beans", "Some stock"]
    assert rows("Bring these: leeks, two potatoes, and some stock.") == (["Bring these"], ["Leeks", "Two potatoes", "Some stock"])


def test_an_over_long_reply_field_declines_the_card_instead_of_cutting_it():
    """The card replaces the answer, so a field over the panel bound means no card, never a sliced instruction.

    Negative control run: ``_fit`` returning ``text[:bound]`` (the earlier slicing) -> red (a two-step card with the end
    of the long step cut off).
    """
    long_step = "Then check every womble socket on the landing, " + "slowly and carefully " * 6 + "ensuring the power stays off."
    assert len(long_step) > pc.MAX_FIELD_CHARS
    assert pc.compose_local("how do i check the wombles", "First, switch off the snark mains. " + long_step) is None
    # control: the same answer with a step inside the bound is a card
    assert pc.compose_local("how do i check the wombles",
                            "First, switch off the snark mains. Then check every womble socket on the landing.") is not None


# ── panel bounds ─────────────────────────────────────────────────────────────

def _stack(*children):
    return {"component": "Stack", "children": list(children)}


def test_fit_panel_refuses_what_the_panel_cannot_hold():
    ok = _stack({"component": "Text", "text": "Womble"},
                {"component": "ActionButton", "action": {"label": "More", "query": "tell me more about wombles"}})
    assert pc.fit_panel(ok)["children"][1]["action"]["query"] == "tell me more about wombles"
    bad = [
        _stack(*[{"component": "ListRow", "title": f"snark {i}"} for i in range(pc.MAX_ROWS + 1)]),
        _stack({"component": "Text", "text": "w" * (pc.MAX_BODY_CHARS + 1)}),
        _stack({"component": "ActionButton", "action": {"label": "Do it", "intent": "lights_off"}}),
        _stack({"component": "ActionButton", "action": {"label": "Go", "route": "/touch/home.html"}}),
        _stack({"component": "ActionButton", "action": {"label": "Go", "query": "q" * (pc.MAX_QUERY_CHARS + 1)}}),
        _stack(*[{"component": "ActionButton", "action": {"label": "a", "query": "b"}}] * (pc.MAX_ACTIONS + 1)),
        _stack(_stack(_stack(_stack(_stack({"component": "Text", "text": "deep"}))))),
        _stack({"component": "Marquee", "text": "not in the catalogue"}),
        _stack({"component": "Text", "text": "x", "html": "<b>x</b>"}),
        _stack({"component": "Image", "src": "//elsewhere.example/x.png"}),
        _stack({"component": "Image", "src": "/\t/elsewhere.example/x.png"}),     # the browser drops the tab: "//elsewhere"
        _stack({"component": "MediaTile", "src": "/\n/elsewhere.example/x.png"}),
        _stack({"component": "Image", "src": "/\\elsewhere.example/x.png"}),     # a browser reads "\\" as "/"
        {"component": "Text", "text": "a leaf cannot be the root"},
        {"component": ui_catalog.DECLINE},
    ]
    for tree in bad:
        with pytest.raises(CardContractError):
            pc.fit_panel(tree)


# ── the late action ──────────────────────────────────────────────────────────

def _offer(turn, turn_key="t1", panel=PANEL, **kw):
    kw.setdefault("routed", "chat")
    kw.setdefault("viewer_verified", False)
    return pc.offer(panel_id=panel, turn_key=turn_key, heard=turn[0], reply=turn[1], **kw)


@pytest.mark.asyncio
async def test_local_card_goes_to_the_panels_own_channel_once(monkeypatch):
    monkeypatch.setenv(pc.ENV, "local")
    sent = _Sent(monkeypatch)
    pc.note_turn(PANEL, "t1")
    task = _offer(STEPS)
    assert task is not None and not sent.frames, "offer only creates a task: nothing is composed or sent inline"
    assert await task == "sent"
    (panel, event, data), = sent.frames
    assert (panel, event) == (PANEL, "panel_card")
    assert data["panel_id"] == PANEL and data["turn"] == "t1" and data["engine"] == "local"
    assert data["tree"] == pc.fit_panel(pc.compose_local(*STEPS))
    assert _offer(CHAT) is None and pc.STATS.get("plain") == 1 and len(sent.frames) == 1


@pytest.mark.asyncio
async def test_a_card_for_an_old_turn_is_dropped(monkeypatch):
    monkeypatch.setenv(pc.ENV, "local")
    sent = _Sent(monkeypatch)
    pc.note_turn(PANEL, "t1")
    pc.note_turn(PANEL, "t2")
    assert _offer(STEPS, turn_key="t1") is None, "the panel has moved on before the offer"
    # ...and when the panel moves on WHILE the card is being composed (the state changes under the task)
    gate = asyncio.Event()

    async def slow(_how, heard, reply):
        await gate.wait()
        return pc.compose_local(heard, reply)

    monkeypatch.setattr(pc, "_compose", slow)
    task = _offer(STEPS, turn_key="t2")
    await _settle()
    pc._latest[PANEL] = "t3"          # a newer turn, without the cancel note_turn would do
    gate.set()
    assert await task == "stale"
    assert not sent.frames
    # control: the same card for the turn that IS the latest goes out
    pc.note_turn(PANEL, "t4")
    assert await _offer(STEPS, turn_key="t4") == "sent" and len(sent.frames) == 1


@pytest.mark.asyncio
async def test_a_new_turn_cancels_the_compose_in_flight(monkeypatch):
    _model(monkeypatch)
    sent = _Sent(monkeypatch)
    started = asyncio.Event()

    async def composer(*_a, **_k):
        started.set()
        await asyncio.sleep(30)

    monkeypatch.setattr(ui_compose, "compose_card", composer)
    pc.note_turn(PANEL, "t1")
    task = _offer(STEPS)
    await started.wait()
    pc.note_turn(PANEL, "t2")         # the household speaks again: the request to the composer is closed
    with pytest.raises(asyncio.CancelledError):
        await task
    assert not sent.frames and PANEL not in pc._tasks


@pytest.mark.parametrize("how", ["local", "model"])
@pytest.mark.asyncio
async def test_an_old_card_never_lands_after_a_newer_turn_mid_send(monkeypatch, how):
    """The newest-turn check in ``_run`` is followed by an awaited fan-out over the panel's sockets. A newer turn that
    starts while that send is suspended must win: the old card reaches no socket after the newer turn's frame.

    Interleaving: the card reaches socket A, the send suspends before socket B, turn t2 starts on the panel and sends its
    own frame, then the send would resume. In model mode the address-cache warm-up in ``note_turn`` fails, too.

    Negative control run: ``note_turn`` with the cancel back AFTER ``_kick_own_refresh`` (the earlier order) -> the
    model row goes red (the old card reaches socket B after t2's frame).
    """
    if how == "model":
        _model(monkeypatch)
        _prime_own()

        async def composer(heard, reply, **_k):
            return {"component": "compose", "props": {"tree": pc.compose_local(heard, reply)}}

        monkeypatch.setattr(ui_compose, "compose_card", composer)
    else:
        monkeypatch.setenv(pc.ENV, how)
    wire: list[tuple[str, str]] = []           # (socket, turn) in the order the panel receives them
    mid_send, resume = asyncio.Event(), asyncio.Event()

    async def fan_out(panel_id, event, data):
        wire.append(("A", data["turn"]))
        mid_send.set()
        await resume.wait()                    # a socket send that suspends
        wire.append(("B", data["turn"]))
        return 2

    monkeypatch.setattr(voice_session, "send_to_panel", fan_out)
    pc.note_turn(PANEL, "t1")
    task = _offer(STEPS, turn_key="t1")
    await mid_send.wait()
    if how == "model":
        def broken():
            raise OSError("address cache warm-up failed")

        monkeypatch.setattr(pc, "_kick_own_refresh", broken)
    pc.note_turn(PANEL, "t2")                  # the household speaks again while the card is on the wire
    wire.extend([("A", "t2"), ("B", "t2")])    # the newer turn's own frame
    resume.set()
    with pytest.raises(asyncio.CancelledError):
        await task
    await _settle()
    assert wire == [("A", "t1"), ("A", "t2"), ("B", "t2")], wire
    assert PANEL not in pc._tasks


@pytest.mark.parametrize("phase", ["composing", "sending", "offered"])
@pytest.mark.asyncio
async def test_a_turn_answered_before_note_turn_still_beats_the_old_card(monkeypatch, phase):
    """A canned fast path on /turn_stream (the conversation opener / ender) answers before ``voice_command``'s
    ``note_turn``. ``abandon`` at every turn-entry seam makes the old card lose wherever it is: still composing, on the
    wire, or about to be offered.

    Negative controls run: ``abandon`` as a no-op -> every row goes red; the ``/turn_stream`` call removed -> the seam
    assertion goes red.
    """
    monkeypatch.setenv(pc.ENV, "local")
    wire: list[str] = []
    gate, mid = asyncio.Event(), asyncio.Event()

    async def slow(_how, heard, reply):
        if phase == "composing":
            mid.set()
            await gate.wait()
        return pc.compose_local(heard, reply)

    async def send(panel_id, event, data):
        if phase == "sending":
            mid.set()
            await gate.wait()
        wire.append(data["turn"])
        return 1

    monkeypatch.setattr(pc, "_compose", slow)
    monkeypatch.setattr(voice_session, "send_to_panel", send)
    pc.note_turn(PANEL, "t1")
    if phase == "offered":
        pc.abandon(PANEL)                       # the fast-path turn arrives before t1's reply is complete
        assert _offer(STEPS, turn_key="t1") is None and not wire
        return
    task = _offer(STEPS, turn_key="t1")
    await mid.wait()
    pc.abandon(PANEL)                           # a new turn reaches the panel by a path that never calls note_turn
    gate.set()
    with pytest.raises(asyncio.CancelledError):
        await task
    assert not wire and PANEL not in pc._tasks


def _real_turn_harness(monkeypatch, tmp_path):
    """test_voice_human_feel's harness: the REAL voice_turn_stream -> voice_command -> chat-tier body, only STT / TTS / push
    / the brain faked (its module fixture's resets done here, since a fixture does not travel with an import)."""
    import test_voice_human_feel as hf
    import voice_ack_bank
    import voice_spacer
    import voice_turn_mailbox as mailbox

    monkeypatch.setenv("ZOE_ACK_CACHE_DIR", str(tmp_path / "acks"))
    voice_spacer.reset()
    voice_ack_bank.reset()
    mailbox.speaker_claims.reset()
    mailbox.played_reports.reset()
    return hf


@pytest.mark.parametrize("action", ["cancel", "commit"])
def test_a_speculative_turn_offers_a_card_only_after_its_verdict_released_the_screen(monkeypatch, tmp_path, action):
    """A REAL speculative turn (ZOE_SPECULATIVE_TURN) through voice_turn_stream -> voice_command's chat body, driven by
    test_voice_human_feel's harness (only STT / TTS / push / the brain are faked), the verdict arriving after the brain
    finished: no offer and no card before the verdict; on a cancel no card is ever offered or sent for the turn;
    on a commit the card is offered after the verdict released the screen and goes out as one ``panel_card`` frame.

    Negative controls run: the ``_ui_allowed()`` half of the offer guard removed -> the cancel row goes red (offered and
    sent on a cancelled turn); the offer moved above ``await _finish_panel_screen(final_reply)`` (guard reduced to
    ``_pc_on``) -> both rows go red (offered before the verdict).
    """
    import voice_speculation as vs

    hf = _real_turn_harness(monkeypatch, tmp_path)
    monkeypatch.setenv("ZOE_SPECULATIVE_TURN", "1")
    monkeypatch.setenv(pc.ENV, "local")
    marks: list = []
    real_offer = pc.offer

    def spy_offer(**kw):
        marks.append("offer")
        return real_offer(**kw)

    monkeypatch.setattr(pc, "offer", spy_offer)
    sent = _Sent(monkeypatch)
    turn_id = "spec0fedcba98765"

    def verdict():
        gate = vs.get_gate(turn_id)
        if gate is not None:
            marks.append(action)
            gate.resolve(action)

    def brain_started():   # the verdict is timed from the brain's start, so a cold first turn cannot reorder it
        marks.append("brain")
        asyncio.get_running_loop().call_later(0.6, verdict)

    seen: list = []
    app = hf._app(monkeypatch, seen, recorder=hf._Recorder(), text=STEPS[0],
                  brain_lines=("First, crease the sheet in half.", "Then fold both corners to the middle.",
                               "Finally, tuck the tail under."), brain_hook=brain_started)
    import brain_dispatch
    faked = brain_dispatch.brain_streaming

    async def brain(*a, **k):
        async for piece in faked(*a, **k):
            yield piece
        marks.append("reply")                    # the whole answer is in hand: an offer could be made from here on
    monkeypatch.setattr(brain_dispatch, "brain_streaming", brain)
    hf._post(app, speculative=True, turn_id=turn_id)
    assert marks[:3] == ["brain", "reply", action], f"the reply was complete before the verdict arrived: {marks}"
    cards = [f for f in sent.frames if f[1] == pc.FRAME]
    if action == "cancel":
        assert "offer" not in marks and cards == [], (marks, sent.frames)
        assert not pc._tasks
    else:
        assert marks == ["brain", "reply", "commit", "offer"], "offered once, and only after the verdict released the screen"
        assert len(cards) == 1 and cards[0][0] == "hall-panel", sent.frames
        assert cards[0][2]["tree"], cards


class _PendingCard:
    """Stands in for the previous turn's compose task (abandon only asks ``done()`` and calls ``cancel()``)."""
    cancelled = False

    def done(self):
        return False

    def cancel(self):
        self.cancelled = True


def test_a_turn_stream_turn_abandons_the_old_card_before_anything_answers(monkeypatch, tmp_path):
    """Behaviour of the /turn_stream seam, through the real route: a new turn whose transcript is empty answers before
    ``voice_command`` (so before ``note_turn``) - the previous turn's card still loses: its task is cancelled and its turn
    is no longer the panel's latest, so a card already past the compose is stale.

    Negative control run: the ``_panel_compose.abandon(panel_id)`` line in ``voice_turn_stream`` removed -> red.
    """
    hf = _real_turn_harness(monkeypatch, tmp_path)
    monkeypatch.setenv(pc.ENV, "local")
    monkeypatch.delenv("ZOE_STT_EMPTY_REPAIR", raising=False)
    old = _PendingCard()
    pc._latest["hall-panel"], pc._tasks["hall-panel"] = "t-old", old
    seen: list = []
    frames = hf._post(hf._app(monkeypatch, seen, text=""))
    assert frames == [{"transcript": "", "done": True, "reply": ""}], "the turn answered without reaching voice_command"
    assert old.cancelled and "hall-panel" not in pc._tasks
    assert pc._latest["hall-panel"] != "t-old"


def test_every_turn_entry_seam_abandons_the_old_card(monkeypatch):
    """Structural pin for the /turn and /command seams (the /turn_stream seam is driven behaviourally above), plus the
    flag-off property: with nothing recorded, abandon does nothing and reads no flag (behaviourally, below)."""
    from routers import voice_tts

    src = Path(voice_tts.__file__).read_text(encoding="utf-8")
    for lane in ("turn_stream", "turn", "command"):
        i = src.index(f'panel_id = _lane_panel_id(payload, caller, "{lane}")')
        assert "_panel_compose.abandon(panel_id)" in src[i:i + 400], lane
    pc.reset()

    reads: list = []
    monkeypatch.setattr(pc, "flag", lambda name: reads.append(name))
    pc.abandon(PANEL)
    assert not reads, "abandon read a flag"
    assert not pc._latest and not pc._tasks and not pc.STATS


@pytest.mark.asyncio
async def test_a_timeout_leaves_the_text(monkeypatch):
    _model(monkeypatch)
    monkeypatch.setenv(pc.ENV_BUDGET_S, "0.2")
    sent = _Sent(monkeypatch)

    async def composer(*_a, **_k):
        await asyncio.sleep(5)
        return {"component": "compose", "props": {"tree": pc.compose_local(*STEPS)}}

    monkeypatch.setattr(ui_compose, "compose_card", composer)
    pc.note_turn(PANEL, "t1")
    t0 = asyncio.get_running_loop().time()
    assert await _offer(STEPS) == "timeout"
    assert asyncio.get_running_loop().time() - t0 < 2.0
    assert not sent.frames


@pytest.mark.asyncio
async def test_an_invalid_or_oversized_tree_is_rejected(monkeypatch):
    _model(monkeypatch)
    sent = _Sent(monkeypatch)
    trees = [
        _stack({"component": "Marquee", "text": "unknown"}),
        _stack(*[{"component": "ListRow", "title": f"snark {i}"} for i in range(20)]),
        _stack({"component": "ActionButton", "action": {"label": "Lights off", "intent": "lights_off"}}),
    ]

    async def composer(*_a, **_k):
        return {"component": "compose", "props": {"tree": trees.pop(0)}}

    monkeypatch.setattr(ui_compose, "compose_card", composer)
    for i in range(3):
        pc.note_turn(PANEL, f"t{i}")
        assert await _offer(STEPS, turn_key=f"t{i}") == "invalid"
    assert not sent.frames

    async def declined(*_a, **kw):
        assert kw.get("may_decline") is True
        return None

    monkeypatch.setattr(ui_compose, "compose_card", declined)
    pc.note_turn(PANEL, "t9")
    assert await _offer(STEPS, turn_key="t9") == "declined" and not sent.frames


@pytest.mark.asyncio
async def test_model_composer_is_not_called_without_structure(monkeypatch):
    _model(monkeypatch)

    async def composer(*_a, **_k):
        raise AssertionError("the pre-check must refuse chit-chat before any model call")

    monkeypatch.setattr(ui_compose, "compose_card", composer)
    pc.note_turn(PANEL, "t1")
    assert _offer(CHAT) is None


# ── where the model composer may run ─────────────────────────────────────────

@pytest.mark.asyncio
async def test_model_composing_never_runs_on_the_voice_brain(monkeypatch):
    """The panel's model composer posts only to ZOE_PANEL_COMPOSE_URL, never to a server on the voice turn's path.

    Negative controls run: NC10 ``endpoint`` returning the URL without the ``voice_servers`` check -> the voice-brain
    rows below go red (a call is made); NC11 ``offer`` without the ``how == "model"`` endpoint check -> the unset row
    goes red (a task is created); NC12 ``_compose`` without its own re-check -> the direct ``_compose`` row goes red.
    """
    calls: list[dict] = []

    async def fake(heard, reply, **kw):
        calls.append(kw)
        return {"component": "compose", "props": {"tree": pc.compose_local(heard, reply)}}

    monkeypatch.setattr(ui_compose, "compose_card", fake)
    sent = _Sent(monkeypatch)
    monkeypatch.setenv(pc.ENV, "model")
    pc.note_turn(PANEL, "t0")
    assert _offer(STEPS, turn_key="t0") is None and pc.STATS.get("no_endpoint") == 1, "unset = no model composing"
    brainish = ["http://127.0.0.1:11434", "http://localhost:11434/v1", "127.0.0.1:11434", "http://[::1]:11434/",
                "http://0.0.0.0:11434", "http://127.0.0.1:11436", "not a url :::"]
    for i, url in enumerate(brainish, 1):
        _model(monkeypatch, url)
        pc.note_turn(PANEL, f"t{i}")
        assert _offer(STEPS, turn_key=f"t{i}") is None, url
    assert pc.STATS.get("voice_brain") == len(brainish)
    # the voice brain moved to another server: that one is refused too, and the old port is still refused
    monkeypatch.setenv("GEMMA_SERVER_URL", "http://10.9.8.7:8088/v1")
    for url in ("http://10.9.8.7:8088", "http://127.0.0.1:11434"):
        _model(monkeypatch, url)
        assert pc.endpoint() == ("", "voice_brain"), url
    # the call site itself re-checks, so nothing that reaches it can post to the brain
    _model(monkeypatch, "http://127.0.0.1:11434")
    with pytest.raises(PermissionError):
        await pc._compose("model", *STEPS)
    assert not calls and not sent.frames
    # control: a separate composer server is used, and only it
    _model(monkeypatch)
    pc.note_turn(PANEL, "t9")
    assert await _offer(STEPS, turn_key="t9") == "sent"
    assert calls == [{"may_decline": True, "base_url": COMPOSER}]
    assert sent.frames[0][2]["engine"] == "model"


def test_a_name_and_an_address_for_the_brain_cannot_slip_past(monkeypatch):
    """Two spellings of one server, one a name and one an address (or two forms of one address), are refused without a
    lookup: a literal address is compared by value, and a name on a brain port fails closed on EITHER side.

    Negative control run: NC14 the old ``endpoint``/``_server_key`` (composer-side-only name rule, host compared as
    written) -> the brain-by-name, mapped, numeric, default-port, this-machine and v6-spelling rows go red (allowed).
    """
    for name in ("GEMMA_SERVER_URL", "ZOE_BRAIN_BASE_URL", "ZOE_LLAMA_URL", "LLAMA_SERVER_URL", "ZOE_ROUTER_SIDECAR_URL"):
        monkeypatch.delenv(name, raising=False)
    _prime_own()
    refused = [
        ("http://brain.example.test:8088/v1", "http://192.0.2.10:8088"),        # brain by name, composer by address
        ("http://192.0.2.10:8088", "http://[::ffff:192.0.2.10]:8088/"),          # the v4-mapped v6 form
        ("http://192.0.2.10:8088", "http://3221225994:8088"),                    # the same address as one number
        ("http://brain.example.test/v1", "http://192.0.2.10:80"),                # a default port written out
        ("http://192.0.2.10:8088", "http://BRAIN.example.test.:8088"),           # composer by name, case, trailing dot
        ("http://brain.example.test:8088", "http://localhost:8088"),             # this machine vs an unresolved name
        ("http://[2001:db8::a]:8088", "http://[2001:DB8:0:0::A]:8088"),          # two spellings of one v6 address
    ]
    for brain, composer in refused:
        monkeypatch.setenv("GEMMA_SERVER_URL", brain)
        _model(monkeypatch, composer)
        assert pc.endpoint() == ("", "voice_brain"), (brain, composer)
    allowed = [
        ("http://192.0.2.10:8088", "http://192.0.2.20:8088"),                    # provably another machine
        ("http://brain.example.test:8088", "http://192.0.2.10:9000"),            # not a brain port
    ]
    for brain, composer in allowed:
        monkeypatch.setenv("GEMMA_SERVER_URL", brain)
        _model(monkeypatch, composer)
        assert pc.endpoint() == (composer, ""), (brain, composer)


@pytest.mark.asyncio
async def test_own_addresses_are_read_off_the_loop_once_and_a_failed_read_is_retried(monkeypatch):
    """The kernel tables are never read on the event loop: ``endpoint`` only consults the cache, and an empty or expired
    cache fails closed while ONE read runs in a worker thread. A good read is used for ``_OWN_TTL_S``; a read that fails
    keeps failing closed and is NOT cached, so the next miss reads again.

    Negative controls run: ``_own_addresses`` reading the tables inline on a miss -> the "no read on the loop" and
    worker-thread rows go red; without the cache -> the read count goes red; caching the failure as an empty set -> the
    fail-closed-after-failure row goes red.
    """
    for name in ("GEMMA_SERVER_URL", "ZOE_BRAIN_BASE_URL", "ZOE_LLAMA_URL", "LLAMA_SERVER_URL", "ZOE_ROUTER_SIDECAR_URL"):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setenv("GEMMA_SERVER_URL", "http://192.0.2.10:8088")
    composer = "http://192.0.2.20:8088"
    _model(monkeypatch, composer)
    loop_thread = threading.get_ident()
    reads: list[int] = []
    fail = [False]

    def read():
        reads.append(threading.get_ident())
        if fail[0]:
            raise OSError("table unreadable")
        return {ipaddress.IPv4Address("198.51.100.7")}

    monkeypatch.setattr(pc, "_read_own_addresses", read)

    assert pc.endpoint() == ("", "voice_brain"), "nothing read yet: fail closed"
    assert reads == [], "a cache miss never reads the tables on the event loop"
    await pc.ensure_own_addresses()
    assert len(reads) == 1 and reads[0] != loop_thread, "the read ran once, in a worker thread"
    assert pc.endpoint() == (composer, "") and pc.endpoint() == (composer, "")
    await pc.ensure_own_addresses()
    assert len(reads) == 1, "two endpoint() calls and a fresh ensure, one read of the tables"

    pc._own_cache[0] = 0.0                      # the TTL has passed
    assert pc.endpoint() == ("", "voice_brain") and len(reads) == 1, "expired: fail closed, still no read on the loop"
    await pc.ensure_own_addresses()
    assert pc.endpoint() == (composer, "") and len(reads) == 2, "read again (off the loop) once the TTL has passed"

    pc.reset()
    fail[0] = True
    await pc.ensure_own_addresses()
    assert len(reads) == 3 and pc.endpoint() == ("", "voice_brain"), "unreadable tables fail closed"
    fail[0] = False
    await pc.ensure_own_addresses()
    assert len(reads) == 4 and pc.endpoint() == (composer, ""), "the failure was not cached: the next miss read again"


@pytest.mark.asyncio
async def test_a_model_compose_reads_the_tables_off_the_loop_before_its_check(monkeypatch):
    """``_compose`` (model mode) waits for a fresh off-loop read before its authoritative ``endpoint`` check, so a cold
    cache does not refuse a composer that is provably another machine on a brain port.

    Negative control run: ``_compose`` without ``ensure_own_addresses`` -> PermissionError (cold cache fails closed).
    """
    for name in ("GEMMA_SERVER_URL", "ZOE_BRAIN_BASE_URL", "ZOE_LLAMA_URL", "LLAMA_SERVER_URL", "ZOE_ROUTER_SIDECAR_URL"):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setenv("GEMMA_SERVER_URL", "http://192.0.2.10:8088")
    composer = "http://192.0.2.20:8088"
    _model(monkeypatch, composer)
    loop_thread = threading.get_ident()
    reads: list[int] = []

    def read():
        reads.append(threading.get_ident())
        return {ipaddress.IPv4Address("198.51.100.7")}

    calls: list[dict] = []

    async def fake(heard, reply, **kw):
        calls.append(kw)
        return {"component": "compose", "props": {"tree": pc.compose_local(heard, reply)}}

    monkeypatch.setattr(pc, "_read_own_addresses", read)
    monkeypatch.setattr(ui_compose, "compose_card", fake)
    assert await pc._compose("model", *STEPS)
    assert calls == [{"may_decline": True, "base_url": composer}]
    assert len(reads) == 1 and reads[0] != loop_thread


def test_the_old_brain_value_is_off(monkeypatch):
    """``ZOE_PANEL_COMPOSE=brain`` (the earlier draft's value) is no longer a mode: it reads as the default, off.

    Negative control run: NC13 ``brain`` added back to the registry's allowed values -> red.
    """
    monkeypatch.setenv(pc.ENV, "brain")
    assert pc.mode() == "off" and not pc.enabled()


# ── the voice path, end to end ───────────────────────────────────────────────

_STEP_SENTENCES = ["Sure.", "First, crease the sheet in half.", "Then fold both corners to the middle.",
                   "Finally, tuck the tail under."]
# What a streamed brain turn tells the panel on main, in order: captured 2026-11-28 by running this same wiring in a
# `git archive` export of main 4523da0b7. Flag off and flag on, every one of these frames is byte for byte main's; flag on
# adds ONE later panel_card frame on panel_<id> (the only frame that carries the turn's key).
_MAIN_FRAMES = ["voice:transcript", "voice:thinking", "voice:responding", "voice:responding", "voice:responding", "voice:responding",
                "voice:responding", "ui_action", "voice:done"]

_CH = "panel_panel-stream"
# The same turn's full frames (channel, event, payload; the payloads carry no timestamps), as the flag-off code sends them.
_MAIN_FULL_FRAMES = [
    (_CH, "voice:transcript", {"panel_id": "panel-stream", "text": "how do i fold a paper womble"}),
    (_CH, "voice:thinking", {"panel_id": "panel-stream"}),
    (_CH, "voice:responding", {"panel_id": "panel-stream", "text": "Let me check.", "processing_ack": True}),
    (_CH, "voice:responding", {"panel_id": "panel-stream", "text": "Sure."}),
    (_CH, "voice:responding", {"panel_id": "panel-stream", "text": "First, crease the sheet in half."}),
    (_CH, "voice:responding", {"panel_id": "panel-stream", "text": "Then fold both corners to the middle."}),
    (_CH, "voice:responding", {"panel_id": "panel-stream", "text": "Finally, tuck the tail under."}),
    (_CH, "ui_action", {"action": {"id": "voice_card_panel-stream", "action_type": "show_card", "payload": {
        "type": "answer", "data": {"text": "Sure. First, crease the sheet in half. Then fold both corners to the middle. "
                                           "Finally, tuck the tail under."}, "panel_id": "panel-stream"}}}),
    (_CH, "voice:done", {"panel_id": "panel-stream"}),
]


async def _streamed_turn(monkeypatch):
    async def agent(*_a, **_k):
        for s in _STEP_SENTENCES:
            yield s + " "

    bc = _wire(monkeypatch, agent)
    sent = _Sent(monkeypatch)
    resp = await _turn(text="how do i fold a paper womble")
    chunks = [c async for c in resp.body_iterator]
    for _ in range(5):
        await _settle()
    return bc, sent, json.loads(chunks[-1].decode())


@pytest.mark.asyncio
async def test_flag_off_sends_exactly_todays_frames(monkeypatch):
    def boom(*_a, **_k):
        raise AssertionError("with the flag off nothing is composed")

    monkeypatch.setattr(pc, "structure", boom)
    monkeypatch.setattr(pc, "_compose", boom)
    bc, sent, done = await _streamed_turn(monkeypatch)
    assert bc.names() == _MAIN_FRAMES
    assert bc.events == _MAIN_FULL_FRAMES, "channel, event AND payload of every frame, not just the event names"
    assert not sent.frames and not pc._latest and not pc._tasks and not pc.STATS
    assert done["reply"] == " ".join(_STEP_SENTENCES)


@pytest.mark.asyncio
async def test_flag_on_sends_todays_frames_plus_one_late_card(monkeypatch):
    """Flag on, every existing frame is byte for byte main's (channel, event, payload, serialised); the turn's key travels
    ONLY on the one extra panel_card frame.

    Negative control run: the earlier ``_send_responding`` that added ``turn`` to each answer frame -> red.
    """
    monkeypatch.setenv(pc.ENV, "local")
    bc, sent, done = await _streamed_turn(monkeypatch)
    assert bc.names() == _MAIN_FRAMES, "the turn's own frames are untouched; the card is a separate, later frame"
    assert [json.dumps(f, sort_keys=True) for f in bc.events] == [json.dumps(f, sort_keys=True) for f in _MAIN_FULL_FRAMES]
    assert done["reply"] == " ".join(_STEP_SENTENCES), "what is spoken does not change"
    (panel, event, data), = sent.frames
    assert (panel, event, data["engine"]) == (PANEL, "panel_card", "local") and data["turn"]
    assert [c["component"] for c in data["tree"]["children"]] == ["Text", "Text", "Steps"]
    assert pc.STATS == {"sent": 1}


def test_a_fresh_pin_alone_is_not_a_verified_viewer():
    """The composed card's private-answer gate (``viewer_verified``): only a voice that passed the speaker gate this turn
    AND is the turn's member - the SAME member, not merely both set. A fresh panel PIN session with an unidentified voice
    (verdict None or False), or with another member's verified voice, is not.

    Negative controls run: ``_compose_viewer_verified`` returning ``bool(scope_user)`` (the earlier wiring) -> the PIN rows
    go red; dropping the voice == scope comparison -> the member A / member B row goes red.
    """
    from routers import voice_tts

    a, b = "demo-member-0001", "demo-member-0002"
    assert voice_tts._compose_viewer_verified(True, a, a) is True
    assert voice_tts._compose_viewer_verified(True, f" {a} ", a) is True, "same normalisation as every identity boundary"
    assert voice_tts._compose_viewer_verified(True, a, b) is False, "voice of member A, PIN scope of member B"
    assert voice_tts._compose_viewer_verified(None, a, a) is False, "PIN session, no voice verdict"
    assert voice_tts._compose_viewer_verified(None, None, a) is False, "PIN session, no voice verdict"
    assert voice_tts._compose_viewer_verified(False, None, a) is False, "PIN session, voice not matched"
    assert voice_tts._compose_viewer_verified(True, a, None) is False
    assert voice_tts._compose_viewer_verified(True, None, a) is False
    assert voice_tts._compose_viewer_verified(True, "guest", "guest") is False
    assert voice_tts._compose_viewer_verified(True, "", "") is False


@pytest.mark.parametrize("speaker, pin, expected", [
    ("verified_member", False, True),
    ("unverified_voice", False, False),
    ("guest", False, False),
    ("none", True, False),
])
def test_the_real_turn_hands_offer_the_speaker_gates_viewer(monkeypatch, tmp_path, speaker, pin, expected):
    """The wiring, driven through the real /turn_stream route (test_voice_stream_speaker_verdict's three speakers): the
    ``viewer_verified`` the offer receives is True only for the member whose voice claim passed the gate THIS turn. An
    unverified voice, a guest, and a recent panel PIN session with no voice verdict at all are not.

    Negative control run: the offer's ``viewer_verified=`` passed as ``bool(_ident_for_scope)`` -> the PIN row goes red.
    """
    import test_voice_stream_speaker_verdict as sv
    import routers.voice_tts as vt

    hf = _real_turn_harness(monkeypatch, tmp_path)
    monkeypatch.setenv(pc.ENV, "local")
    got: list = []
    real_offer = pc.offer

    def spy_offer(**kw):
        got.append(kw["viewer_verified"])
        return real_offer(**kw)

    monkeypatch.setattr(pc, "offer", spy_offer)
    _Sent(monkeypatch)
    seen: list = []
    app = hf._app(monkeypatch, seen, text=LIST[0], brain_lines=(LIST[1],))
    if not sv.SPEAKERS.get(speaker, (None, False))[1]:
        async def refused(*_a, **_k):
            return None
        monkeypatch.setattr(vt, "_accepted_voice_claim", refused)
    if pin:
        async def pin_member(*_a, **_k):
            return sv.MEMBER
        monkeypatch.setattr(vt, "_resolve_fresh_panel_member", pin_member)
    extras = sv.SPEAKERS[speaker][0] if speaker in sv.SPEAKERS else {}
    hf._post(app, **extras)
    assert got == [expected], got
    if pin:
        brain_users = [x["user_id"] for x in seen if isinstance(x, dict)]
        assert brain_users == [sv.MEMBER], f"the PIN session scoped the turn to the member: {seen}"


# ── the decline root ─────────────────────────────────────────────────────────

class _Resp:
    def __init__(self, content):
        self._content = content

    def raise_for_status(self):
        return None

    def json(self):
        return {"choices": [{"message": {"content": self._content}}]}


class _Client:
    bodies: list = []
    content = ""

    def __init__(self, *_a, **_k):
        pass

    async def __aenter__(self):
        return self

    async def __aexit__(self, *_a):
        return False

    urls: list = []

    async def post(self, url, json=None):
        _Client.urls.append(url)
        _Client.bodies.append(json)
        return _Resp(_Client.content)


@pytest.mark.asyncio
async def test_the_decline_root_is_opt_in(monkeypatch):
    monkeypatch.setattr(ui_compose.httpx, "AsyncClient", _Client)
    _Client.bodies, _Client.content = [], json.dumps({"component": ui_catalog.DECLINE})
    # desktop chat (no may_decline): the grammar has no decline root, the prompt does not mention one, and a model
    # that somehow answered with it gets no card through the ordinary validation path
    assert await ui_compose.compose_card("q", "a") is None
    body = _Client.bodies[-1]
    schema = body["response_format"]["json_schema"]["schema"]
    assert schema == ui_catalog.llm_schema() and "anyOf" not in schema and schema["required"] == ["component", "children"]
    assert ui_catalog.DECLINE not in body["messages"][1]["content"]
    # the panel path: the root is in the grammar and the answer is "no card"
    assert await ui_compose.compose_card("q", "a", may_decline=True) is None
    body = _Client.bodies[-1]
    roots = body["response_format"]["json_schema"]["schema"]["anyOf"]
    assert roots[1]["properties"]["component"] == {"const": ui_catalog.DECLINE} and roots[0] == {
        k: v for k, v in ui_catalog.llm_schema().items() if k != "$defs"}
    assert ui_catalog.DECLINE in body["messages"][1]["content"]
    # a real tree still comes back on the panel path
    _Client.content = json.dumps(pc.compose_local(*LIST))
    card = await ui_compose.compose_card("q", "a", may_decline=True)
    assert card["props"]["tree"]["component"] == "Stack"
    with pytest.raises(CardContractError):
        ui_catalog.validate_component_tree({"component": ui_catalog.DECLINE})
    # the panel's composer server, in either /v1 convention; desktop chat keeps GEMMA_SERVER_URL
    for given in (COMPOSER, COMPOSER + "/v1", COMPOSER + "/v1/"):
        await ui_compose.compose_card("q", "a", may_decline=True, base_url=given)
        assert _Client.urls[-1] == COMPOSER + "/v1/chat/completions"
    await ui_compose.compose_card("q", "a")
    assert _Client.urls[-1] == ui_compose._GEMMA_URL + "/chat/completions"


# ── every spelling of "this machine" on the brain's port is the brain ────────

def test_any_local_spelling_of_the_brain_is_refused(monkeypatch):
    """The exclusion compares what an address IS, not how it is written: loopback names, shorthand and mapped forms,
    this machine's hostname and an address the machine owns all fold to the brain's host. Nothing is resolved.

    Negative control run: ``_server_key`` folding only the old loopback names -> the owned-address, hostname, shorthand
    and mapped rows go red.
    """
    own = "192.0.2.7"   # documentation range, stands in for the machine's LAN address
    monkeypatch.setattr(pc, "_owns_address", lambda ip: str(ip) == own)
    monkeypatch.setattr(pc.socket, "gethostname", lambda: "womble-box")
    monkeypatch.setattr(pc.socket, "getaddrinfo", lambda *a, **k: (_ for _ in ()).throw(AssertionError("no lookups")))
    monkeypatch.delenv("GEMMA_SERVER_URL", raising=False)
    for url in ("http://localhost:11434", "http://127.0.0.1:11434", "http://[::1]:11434", "http://127.1:11434",
                "http://[::ffff:127.0.0.1]:11434", "http://localhost.:11434", "http://%s:11434/v1" % own,
                "http://womble-box:11434", "http://womble-box.lan:11434", "http://anything.localhost:11436"):
        _model(monkeypatch, url)
        assert pc.endpoint() == ("", "voice_brain"), url
    # a name we cannot classify without a lookup is refused on the brain's port, never allowed
    _model(monkeypatch, "http://alias.example.test:11434")
    assert pc.endpoint() == ("", "voice_brain")
    # the brain configured by an owned LAN address is the same server as loopback
    monkeypatch.setenv("GEMMA_SERVER_URL", "http://%s:8088" % own)
    for url in ("http://127.0.0.1:8088", "http://womble-box:8088"):
        _model(monkeypatch, url)
        assert pc.endpoint() == ("", "voice_brain"), url
    monkeypatch.delenv("GEMMA_SERVER_URL")
    # controls: a different port, or a genuinely different host, is allowed
    for url in (COMPOSER, "http://%s:18934" % own, "http://192.0.2.9:11434", "http://192.0.2.9:18934",
                "http://alias.example.test:18934", "http://womble-box:18934"):
        _model(monkeypatch, url)
        assert pc.endpoint() == (url, ""), url


# ── the tool-start parse belongs to the flag ─────────────────────────────────

async def _tool_turn(monkeypatch):
    import routers.voice_tts as vt

    calls: list[str] = []
    real = vt._voice_tool_name_from_sentinel

    def counting(delta):
        calls.append(delta)
        return real(delta)

    monkeypatch.setattr(vt, "_voice_tool_name_from_sentinel", counting)
    monkeypatch.setenv("ZOE_VOICE_TOOL_FILLER", "false")   # the spacer parses the sentinel too: only the compose parse is left

    async def agent(*_a, **_k):
        yield '__TOOL__:{"phase": "start", "name": "list_add"}'
        for s in _STEP_SENTENCES:
            yield s + " "

    _wire(monkeypatch, agent)
    sent = _Sent(monkeypatch)
    resp = await _turn(text="how do i fold a paper womble")
    [c async for c in resp.body_iterator]
    for _ in range(5):
        await _settle()
    return calls, sent


@pytest.mark.asyncio
async def test_flag_off_never_parses_tool_sentinels_for_compose(monkeypatch):
    """With ZOE_PANEL_COMPOSE off the turn does not parse tool-start sentinels at all (main's path).

    Negative control run: ``_pc_on`` forced True -> the first assertion goes red (the parse ran).
    """
    calls, sent = await _tool_turn(monkeypatch)
    assert calls == [] and not sent.frames and not pc.STATS


@pytest.mark.asyncio
async def test_flag_on_parses_tool_sentinels_for_compose(monkeypatch):
    """Control: with the flag on the parse runs and a state-changing tool turn gets no card."""
    monkeypatch.setenv(pc.ENV, "local")
    calls, sent = await _tool_turn(monkeypatch)
    assert len(calls) == 1 and "list_add" in calls[0]
    assert not sent.frames and pc.STATS.get("built") == 1
