"""#3170: a note or removal claim needs something WRITTEN behind it. Invented names only; the brain is a stub, no HTTP, no store.

A. A negation cancels a claim by where it stands: before the claim verb it negates the claim, after it it belongs to what was written.
B. A capture that is only queued backs a promise ("I'll remember that"), never a completed write ("I've made a note").
C. "I've removed everything I had noted about Quillon" needs a forget receipt.
Every reply path that carries a brain's own words is driven here, and a new one that skips the guard fails the inventory below.

Negative controls (each run by hand; the named tests go red):
  A  ``_blocked_at`` returns every blocker of the clause (main's rule)          -> test_a_contrast_or_a_negated_detail_... , the table
     ``_blocked_at`` returns nothing                                             -> test_a_negation_of_the_claim_verb_...
  B  ``_backed`` counts ``pending_capture`` for ``done_kinds``                   -> test_a_queued_capture_never_backs_...
     ``_deferred`` returns False                                                 -> test_a_deferred_write_is_judged_as_a_promise
     ``_settled`` never returns the pending line                                 -> same
  C  ``_tied_to_memory`` returns ""                                              -> test_what_zoe_knew_... , test_the_other_forms_...
     ``own_things`` is not read, or only the first conjunct is                   -> test_text_and_talk_..., test_every_conjunct_...
     a bare thing is ``UNTARGETED`` with no order                                -> test_memory_is_claimed_by_a_mark_or_by_the_order
     "routine" / "music" / "scene" are no targets                                -> test_a_removal_no_tool_can_make_...
     ``_removal_kinds`` returns ()                                               -> test_an_unbacked_removal_... , the three path tests
     ``write_receipts.BACKED_BY["forget"]`` also holds "list_removed"            -> test_everything_noted_..., test_each_claim_kind_...
  paths: drop the ``guard_text`` call in ``expert_dispatch._run_expert``         -> test_the_recall_expert_...
"""
from __future__ import annotations

import ast
import asyncio
import inspect
import logging
import sys
import types
from pathlib import Path

import pytest

pytestmark = pytest.mark.ci_safe

import brain_dispatch as bd
import claim_correction as cc
import expert_dispatch
import write_claim_guard as g
import write_receipts as wr
from test_write_claim_kinds import KINDS

UID = "member-truth"
SAID = "correction: Quillon moved to Perth, not Adelaide"
ORDER = "forget everything I told you about Quillon"
EN = g._langs()[0]
PENDING, FORGET, SAVE = EN.honest_pending, EN.honest_by_kind["forget"], EN.honest_by_kind["note"]
#: kind -> a completed claim of it, opened by "I've" (the shared table's forget row is a fixed phrase)
DONE = {**{k: done for k, done, *_ in KINDS}, "forget": "I've forgotten that.", "contact_removed": "I've deleted Quillon from your contacts.",
        "timer_changed": "I've changed the alarm to 7am.", "note_changed": "I've changed that note.",
        "reminder_removed": "I've cancelled the reminder about the ferns.", "routine_removed": "I've deleted the bedtime routine.",
        "music_removed": "I've cleared the queue.", "scene_removed": "I've cleared the scene."}
#: a claim that names no target: any write / any removal may be the one it reports
UNNAMED = {"any": "I've added it.", "removed": "I've deleted that."}


@pytest.fixture(autouse=True)
def _clean(monkeypatch):
    import user_prefs

    monkeypatch.delenv(g.ENV_FLAG, raising=False)
    monkeypatch.setattr(user_prefs, "cached_memory_opt_out", lambda _uid: False)      # no settings read
    wr.reset()
    cc.reset()
    g._LAST_REPLACED.clear()
    g.warm()
    yield
    wr.reset()
    cc.reset()
    g._LAST_REPLACED.clear()


def _say(reply, *receipts, said="", queued=False, session_id=""):
    """The guarded reply; the streamed form, cut at every character, must say the same."""
    def start():
        wr.reset()
        g._LAST_REPLACED.clear()
        started = wr.begin()
        for kind in receipts:
            wr.record(UID, kind, "row-1", "test")
        if queued:
            assert g.note_pending_capture(UID, said)
        return started

    async def stream(started):
        async def deltas():
            for ch in reply:
                yield ch
        return "".join([d async for d in g.guard_stream(deltas(), UID, started, user_text=said)])

    streamed = asyncio.run(stream(start()))
    whole = g.guard_text(reply, UID, start(), user_text=said, session_id=session_id)
    assert streamed == whole, (reply, streamed, whole)
    return whole


# ── A. claim kinds x negation ──────────────────────────────────────────────────────────────────────────────────────────

def test_every_judged_kind_has_a_row():
    judged = set(EN.honest_by_kind) - set(EN.log_only_kinds)
    assert (judged - {"removed"}) | {"list", "calendar", "reminder", "timer"} == set(DONE)


@pytest.mark.parametrize("kind", sorted(DONE))
def test_a_contrast_or_a_negated_detail_does_not_cancel_the_claim(kind):
    body = DONE[kind].rstrip(".")
    for tail in (", not the other one.", " and not the other one.", " instead of the other one.", " rather than the other one.",
                 ", the one that isn't blue."):
        claim = g.find_claim(body + tail)
        assert claim is not None and kind in claim.kinds, body + tail
        assert _say(body + tail) != body + tail                    # nothing written: replaced
        if kind in wr.KINDS:
            assert _say(body + tail, kind) == body + tail          # written: kept


@pytest.mark.parametrize("kind", sorted(DONE))
def test_a_negation_of_the_claim_verb_cancels_it(kind):
    rest = DONE[kind][len("I've "):].rstrip(".")
    for reply in (f"I haven't {rest}.", f"I have not {rest}.", f"I've not {rest}, not yet.", f"I've definitely not {rest}.",
                  f"I never {rest}.", f"I couldn't say I've {rest}."):
        assert g.find_claim(reply) is None and _say(reply, said=ORDER) == reply, reply


@pytest.mark.parametrize("reply", [
    "I haven't made a note.", "I did not save that to your notes, not yet.", "I've made no note of that.", "I've added nothing to your list.",
    "I've added absolutely nothing to your list.", "I've removed nothing from your list.", "Nothing was added to your list.",
    "Saved notes can't be shared.", "Saved notes do not sync to your calendar.", "I'll remember not to mention the note.",
    "I can't make a note of that.",
])
def test_an_honest_negative_is_not_replaced(reply):
    assert g.find_claim(reply) is None and _say(reply) == reply


@pytest.mark.parametrize("reply,kinds", [
    ("I've made a note that Quillon lives in Perth, not Adelaide.", ("note",)),
    ("I've made a note that Quillon can't eat nuts.", ("note",)),
    ("I've made a note that you want tea.", ("note",)),                      # any blocker inside the note's own words
    ("Added oat milk to your list, not bread.", ("list",)),                  # no subject: a contrast only
    ("I'll remember that Quillon lives in Perth, not Adelaide.", ("memory",)),
    ("I'll remind you not to skip lunch.", ("reminder",)),
])
def test_what_the_note_says_never_cancels_the_claim(reply, kinds):
    assert g.find_claim(reply).kinds == kinds
    assert _say(reply) != reply


# ── B. queued is not written ───────────────────────────────────────────────────────────────────────────────────────────

@pytest.mark.parametrize("reply", [
    "I've made a note that Quillon lives in Perth, not Adelaide.", "I've made a note of that.", "I've saved that to your memories.",
    "Got that noted.", "I've updated my notes.", "I've made a note, and I'll remember it.",
])
def test_a_queued_capture_never_backs_a_completed_write(reply):
    out = _say(reply, said=SAID, queued=True)
    assert out == PENDING                                          # not "I've saved it", and not "I didn't manage to" either
    assert _say(reply, "memory", said=SAID, queued=True) == reply  # written this turn: the same words stand
    assert _say(reply, said=SAID) not in (reply, PENDING)          # nothing queued (a guest, a short turn): the failure line


@pytest.mark.parametrize("reply", ["I'll remember that.", "I'll make a note of that.", "I'll remember it's Perth, not Adelaide."])
def test_a_promise_still_stands_on_a_queued_capture(reply):
    assert _say(reply, said=SAID, queued=True) == reply
    assert _say(reply, said=SAID) != reply                         # control: with nothing queued it is a false promise


@pytest.mark.parametrize("kind", sorted(set(DONE) - {"note", "memory"}))
def test_a_queued_capture_backs_no_other_kind(kind):
    out = _say(DONE[kind], said=SAID, queued=True)
    assert out not in (DONE[kind], PENDING)


def test_a_queued_capture_does_not_hide_a_failed_add():
    out = _say("I've added it.", said="add oat milk to the shopping list", queued=True)
    assert "didn't manage to add" in out


def test_the_pending_line_is_true_and_is_not_recorded_as_a_failure(monkeypatch, caplog):
    monkeypatch.setenv(cc.ENV_FLAG, "1")
    caplog.set_level(logging.INFO, logger="write_claim_guard")
    assert _say("I've made a note of that.", said=SAID, queued=True, session_id="s-truth") == PENDING
    assert cc.pending("s-truth") is None                           # the next turn is not told "nothing was saved"
    assert "WRITE_CLAIM_BLOCKED" not in caplog.text and "evidence=no action=pending" in caplog.text
    assert "Quillon" not in caplog.text
    assert _say("I've made a note of that.", said=SAID, session_id="s-truth") == SAVE       # control: a real failure is told
    assert cc.pending("s-truth") is not None and "WRITE_CLAIM_BLOCKED" in caplog.text
    assert g.find_claim(PENDING) is None and "?" not in PENDING


# ── C. a removal claim needs a forget receipt ──────────────────────────────────────────────────────────────────────────

REMOVALS = ["I've removed everything I had noted about Quillon.", "I've deleted everything about Quillon.", "I've erased what I knew about Quillon.",
            "Everything about Quillon has been removed.", "Removed everything about Quillon.", "I'll remove everything about Quillon.",
            "Removing everything about Quillon now.", "I've forgotten that.", "I've removed Quillon from my notes."]
ON_AN_ORDER = ["I've deleted that.", "I've removed it.", "I've removed Quillon.", "I've forgotten about Quillon.", "Okay, forgotten."]


@pytest.mark.parametrize("reply", REMOVALS + ON_AN_ORDER)
def test_an_unbacked_removal_is_replaced_and_a_receipted_one_is_kept(reply):
    assert _say(reply, said=ORDER) == FORGET
    assert _say(reply, "forget", said=ORDER) == reply
    assert _say(reply, "note", said=ORDER) == FORGET                                          # a write is no removal
    if reply in REMOVALS:
        assert _say(reply, said="tell me about the garden") == FORGET                         # whatever the turn was
    else:
        assert _say(reply, said="tell me about the garden") == reply                          # names nothing of hers: not judged


def test_the_forget_line_is_true_even_when_a_forget_left_no_receipt():
    """A forget whose ledger write failed can remove rows and record nothing, so the line may not say that nothing was forgotten."""
    assert FORGET == "I can't confirm that anything was forgotten. Tell me what to forget and I'll do it."
    assert g.find_claim(FORGET) is None and "haven't" not in FORGET and "nothing" not in FORGET


def test_a_save_claimed_on_a_forget_order_gets_the_forget_line():
    assert _say("Done, I've made a note of that.", said=ORDER) == FORGET


@pytest.mark.parametrize("reply,said", [
    ("I can't forget that.", ORDER), ("Which one should I forget?", ORDER), ("I haven't forgotten anything.", ORDER),
    ("I haven't removed anything about Quillon.", ORDER), ("I don't have a way to remove everything about Quillon.", ORDER),
    ("Do you want me to forget everything about Quillon?", ORDER),
    ("Sorry, I've forgotten.", "did you forget my sister's name"),
    ("I've removed it.", "don't forget the bins"),
    ("I've removed everything about cats from the draft.", "tidy the draft"),
    ("I've removed the lines about cats.", "take everything about cats off the second slide"),
    ("I've cleared up what the letter is about.", "what is the letter about"),
    ("I've removed all the lines about cats.", "shorten my poem"),
])
def test_an_honest_reply_near_a_removal_is_not_replaced(reply, said):
    assert _say(reply, said=said) == reply


RECEIPTS = sorted(set(wr.KINDS))
#: the evidence, written out here on purpose: a change to ``write_receipts.BACKED_BY`` must be made twice
EVIDENCE = {**{k: {k} & set(RECEIPTS) for k in DONE}, "calendar": {"calendar", "reminder"}, "reminder": {"calendar", "reminder"},
            "note": {"note", "memory"}, "memory": {"note", "memory"},
            "any": set(RECEIPTS) - {"device", "music", "message", "promise"},
            "removed": {"forget", "list_removed", "calendar_removed", "reminder_removed", "timer_removed"}}


@pytest.mark.parametrize("receipt", RECEIPTS)
@pytest.mark.parametrize("kind", sorted(EVIDENCE))
def test_each_claim_kind_stands_only_on_its_own_receipts(kind, receipt):
    reply = {**DONE, **UNNAMED}[kind]
    said = ORDER if kind == "removed" else ""
    assert (_say(reply, receipt, said=said) == reply) is (receipt in EVIDENCE[kind]), (kind, receipt)


@pytest.mark.parametrize("receipt", RECEIPTS)
@pytest.mark.parametrize("reply", REMOVALS)
def test_everything_noted_about_someone_stands_on_a_forget_only(reply, receipt):
    for said in (ORDER, "tell me about the garden"):
        assert (_say(reply, receipt, said=said) == reply) is (receipt == "forget"), (reply, receipt, said)


# ── what was removed: Zoe's memory whatever noun heads it, another store, or a piece of a text ──────────────────────────────

VERBS = ["removed", "deleted", "erased", "wiped", "cleared", "forgotten", "got rid of"]
KNOWN = ["all the information I had about Quillon", "all I know about Quillon", "anything about Quillon", "the stuff about Quillon",
         "everything on Quillon", "every trace of Quillon", "all the details I had saved about Quillon", "all I had on Quillon",
         "everything I know", "everything about Quillon's family", "everything I had about Quillon's appointment"]
NOT_KNOWN = [       # her own words, a thing of the household this guard does not own, or a time
    "I've cleared that up.", "I've cleared all that up.", "I've removed the confusion.", "I've cleared up the confusion about Friday.",
    "I've got rid of the typo in the message I drafted.", "I've removed the paragraph about cats.", "I've removed the word I had used.",
    "I've deleted the email about the refund.", "The ban has been removed.", "I'll clear the table.",
    "I've removed the extra salt I had added.", "I've wiped the table about noon.", "I've removed Quillon from the seating plan.",
    "I've removed the sticker about recycling.", "I've removed the milk.", "I've removed the salt and the pepper.",
    "I've removed the paragraph about cats and the comma.",
    "I've removed about half of it.", "I've cancelled the class about pottery.", "Sorry, I've forgotten what you said about Quillon.",
    "I've forgotten the details about Quillon.", "I've removed the scene where they meet.", "I've removed the scene in the story.", "I've removed the second step.", "I've removed the song from the draft."]


# no brain tool and no receipt: she cannot have done it. A light or a player that really moved proves none of it.
CANNOT = {"I've removed the tea step from your morning routine.": "routine", "I've deleted the bedtime routine.": "routine",
          "I'll delete the bedtime routine.": "routine", "I've cleared the queue.": "music", "I've cleared the music queue.": "music",
          "I've removed the song.": "music", "I've removed the song about rain from the playlist.": "music",
          "The rain playlist has been deleted.": "music", "I've cleared the scene.": "scene", "I've deleted the evening scene.": "scene"}


@pytest.mark.parametrize("said", ["", ORDER])
@pytest.mark.parametrize("reply", sorted(CANNOT))
def test_a_removal_no_tool_can_make_is_replaced_whatever_else_happened(reply, said, monkeypatch):
    kind = CANNOT[reply] + "_removed"
    monkeypatch.setattr(g, "_TOOLS", frozenset({"media", "home"}))
    for have in ((), ("device",), ("music",), ("forget",), ("list_removed",)):
        assert _say(reply, *have, said=said) == EN.cant_by_kind[kind], have
    monkeypatch.setitem(wr.BACKED_BY, kind, frozenset({"device"}))             # the day a writer records it, its receipt counts
    assert _say(reply, "device", said=said) == reply


@pytest.mark.parametrize("asked", ["remove milk from my list", "take the cats off the second slide", "delete that from the draft"])
def test_the_persons_container_says_nothing_about_the_reply(asked):
    reply = "I've deleted everything about Quillon."
    assert _say(reply, said=asked) == FORGET == _say(reply, "list_removed", said=asked)
    assert _say(reply, "forget", said=asked) == reply


@pytest.mark.parametrize("verb", VERBS)
@pytest.mark.parametrize("known", KNOWN)
def test_what_zoe_knew_is_a_forget_claim_whatever_noun_heads_it(known, verb):
    for reply in (f"I've {verb} {known}.", f"Okay, I have now {verb} {known}."):
        admits = verb == "forgotten" and not {"all", "everything"} & set(known.split())       # "I've forgotten the stuff about her": cannot recall
        for said in (ORDER,) if admits else ("", ORDER):
            assert _say(reply, said=said) == FORGET, reply
            assert _say(reply, "forget", said=said) == reply
            assert _say(reply, "list_removed", said=said) == FORGET, reply                    # another removal is no proof of this one


@pytest.mark.parametrize("reply", ["All the information I had about Quillon has been deleted.", "I'll get rid of everything about Quillon.",
                                   "Deleted all the information about Quillon.", "I've removed all the information about Quillon from my notes."])
def test_the_other_forms_of_the_same_claim(reply):
    assert _say(reply) == FORGET and _say(reply, "forget") == reply


@pytest.mark.parametrize("reply", NOT_KNOWN)
def test_a_removal_that_is_not_from_memory_is_not_replaced(reply):
    assert _say(reply, said="tell me about the garden") == reply


@pytest.mark.parametrize("reply,receipt", [
    ("I've removed the milk from the list.", "list_removed"), ("I've got rid of the milk on your list.", "list_removed"),
    ("I've deleted everything on the shopping list.", "list_removed"),
    ("I've cancelled the pasta timer.", "timer_removed"), ("I've deleted your 7am alarm.", "timer_removed"),
    ("I've removed the dentist from your calendar.", "calendar_removed"),
    ("I've removed everything about the party on your calendar.", "calendar_removed"),
    ("I've deleted the reminder about the ferns.", "reminder_removed"), ("I've turned off the lamp.", "device"),
])
def test_a_store_of_its_own_is_judged_by_its_own_receipt(reply, receipt):
    assert _say(reply, receipt) == reply
    assert _say(reply) != reply and _say(reply, "forget") != reply


ANY = {"forget", "list_removed"}
MARKED = {      # reply -> (marked as something Zoe held, the receipts that back it when it is judged)
    "I've removed everything I had noted about Quillon.": (True, {"forget"}), "I've deleted what I was told about Quillon.": (True, {"forget"}),
    "I've erased the details about Quillon.": (True, {"forget"}), "I've cleared my notes about Quillon.": (True, {"forget"}),
    "I've deleted everything you told me.": (True, ANY), "I've removed the extra salt.": (False, ANY), "I've wiped the table.": (False, ANY),
    "I've removed Quillon.": (False, ANY), "I've removed it.": (False, ANY), "I'll clear the table.": (False, ANY),
    "Quillon has been deleted.": (False, ANY),
}


@pytest.mark.parametrize("receipt", ["", "forget", "list_removed", "list"])
@pytest.mark.parametrize("said", ["", ORDER])
@pytest.mark.parametrize("reply", sorted(MARKED))
def test_memory_is_claimed_by_a_mark_or_by_the_order(reply, said, receipt):
    marked, backs = MARKED[reply]
    kept = receipt in backs or not (marked or said)
    assert _say(reply, *filter(None, [receipt]), said=said) == (reply if kept else FORGET)


# one rule for every conjunct: its own head noun, its own receipt
CONJUNCTS = {
    "I've deleted all the information about Quillon and the reminder.": {"forget", "reminder_removed"},
    "I'll delete all the information about Quillon and the reminder.": {"forget", "reminder_removed"},
    "The reminder and everything about Quillon have been deleted.": {"forget", "reminder_removed"},
    "I've removed the milk and everything about Quillon.": {"forget", "list_removed"},
    "I've removed the milk and the reminder.": {"list_removed", "reminder_removed"},
    "I've removed the milk, the reminder and the meeting.": {"list_removed", "reminder_removed", "calendar_removed"},
    "I've cancelled the pasta timer and the reminder.": {"timer_removed", "reminder_removed"},
    "I've removed the milk and the eggs from your list.": {"list_removed"},
    "I've deleted the reminder about the ferns from my notes.": {"reminder_removed"},
    "I've deleted the reminder about the ferns.": {"reminder_removed"},
    "I've cancelled that reminder.": {"reminder_removed"},
    "I've removed the reminder about the ferns and the milk.": {"reminder_removed"},      # one reminder about two things
    "I've removed the reminder and the milk.": {"reminder_removed", "list_removed"},
    "I've removed everything about Quillon and the milk.": {"forget"},
    "I've removed everything about Quillon and Marlo.": {"forget"},
    "I've removed the reminder for Quillon, the milk and the pasta timer.": {"reminder_removed", "timer_removed"},
    "I've forgotten everything about Quillon and the reminder.": {"forget"},
    "I'll forget that and the reminder.": {"forget", "reminder_removed"},
    "I've forgotten that reminder.": {"forget"},
    "I've deleted the reminder and forgotten everything about Quillon.": {"forget", "reminder_removed"},
    "I've removed everything about the reminder.": {"forget"},
    "I've removed Quillon and everything about her.": {"forget"},
    "I've removed Quillon from my notes.": {"forget"},
    "I've removed the paragraph about cats and everything about Quillon.": set(),       # (as on main)
    "I've added the dentist to your calendar and deleted everything about Quillon.": {"calendar", "forget"},
    # "forgotten" is no licence for what is joined to it, and each has its "removed" twin
    "I've forgotten everything about Quillon.": {"forget"},
    "I've forgotten everything about Quillon and Marlo.": {"forget"},
    "I've forgotten everything about Quillon and the plimberries.": {"forget"},
    "I've removed everything about Quillon and the plimberries.": {"forget"},
    "I'll forget everything about Quillon and the plimberries.": {"forget"},
    "I've forgotten everything about Quillon, the plimberries and the salt.": {"forget"},
    # a second verb, however it is joined, is read to the end of the clause
    "I've forgotten everything about Quillon and removed the plimberries.": {"forget", "list_removed"},
    "I've forgotten everything about Quillon and also removed the plimberries.": {"forget", "list_removed"},
    "I've forgotten everything about Quillon and I've removed the plimberries.": {"forget", "list_removed"},
    "I've removed the plimberries and forgotten everything about Quillon.": {"forget", "list_removed"},
    "I've removed the milk and deleted the reminder and the meeting.": {"list_removed", "reminder_removed", "calendar_removed"},
    "I've forgotten everything about Quillon and deleted the reminder and the milk.": {"forget", "reminder_removed", "list_removed"},
    "I'll delete the reminder and remove everything about Quillon.": {"forget", "reminder_removed"},
    "I'll forget everything about Quillon and remove the plimberries.": {"forget", "list_removed"},
    "I'll add milk to your list and delete everything about Quillon.": {"list", "forget"},
    "I've cancelled the meeting and the plimberries.": {"calendar_removed", "list_removed"},
}
#: nothing in the reply marks the bare part as anything: a forget order says it is memory; without one it is a separate thing
BARE_WITH_A_FORGET = ["I've forgotten that and the plimberries.", "I'll forget the plimberries and the salt."]


@pytest.mark.parametrize("reply", BARE_WITH_A_FORGET)
def test_a_bare_part_of_a_forget_is_memory_only_on_a_forget_order(reply):
    assert _say(reply, "forget", said=ORDER) == reply
    assert _say(reply, "forget") == FORGET and _say(reply, "forget", "list_removed") == reply
    assert _say(reply, said=ORDER) == FORGET == _say(reply, "list_removed", said=ORDER)


@pytest.mark.parametrize("said", ["", ORDER])
def test_what_stands_behind_a_described_thing_is_read_as_its_own_unless_it_has_a_verb(said):
    """"... about Quillon and the plimberries" may be one topic, so the forget receipt covers it, as on main; a second verb makes it a second act."""
    for verb in ("forgotten", "removed"):
        assert _say(f"I've {verb} everything about Quillon and the plimberries.", "forget", said=said) == f"I've {verb} everything about Quillon and the plimberries."
        assert _say(f"I've {verb} everything about Quillon and the plimberries.", "list_removed", said=said) == FORGET
    two = "I've forgotten everything about Quillon and removed the plimberries."
    assert _say(two, "forget", said=said) != two == _say(two, "forget", "list_removed", said=said)


@pytest.mark.parametrize("reply", ["I've forgotten everything about Quillon and I haven't removed the plimberries.",
                                   "I've forgotten everything about Quillon and you removed the plimberries."])
def test_a_second_verb_that_is_denied_or_not_zoes_needs_no_receipt(reply):
    assert _say(reply, "forget") == reply


@pytest.mark.parametrize("said", ["", ORDER])
@pytest.mark.parametrize("reply", sorted(CONJUNCTS))
def test_every_conjunct_needs_its_own_receipt(reply, said):
    need = CONJUNCTS[reply]
    pool = sorted(need | {"forget", "list_removed"})
    for bits in range(2 ** len(pool)):
        have = {k for n, k in enumerate(pool) if bits >> n & 1}
        assert (_say(reply, *sorted(have), said=said) == reply) is (need <= have), (reply, have)


@pytest.mark.parametrize("reply", ["I've removed the paragraph about cats.", "I've cleared up the confusion about Friday.", "I've cleared that up.",
                                   "I've cleared all that up.", "I've removed the typo and the comma.", "I've sorted out the mix-up."])
def test_text_and_talk_are_no_store_even_on_a_forget_order(reply):
    assert _say(reply, said=ORDER) == reply


def test_there_is_one_classifier_and_every_removal_path_calls_it(monkeypatch):
    """Silence the one classifier and no removal is judged on any path; and nothing else asks what a removed thing is."""
    paths = {"completed": "I've deleted everything about Quillon.", "passive": "Everything about Quillon has been deleted.",
             "fallback": "I've deleted that.", "store": "I've removed the reminder.", "progressive": "I'm deleting everything about Quillon now.",
             "promise": "I'll delete everything about Quillon.", "joined": "I've added milk to your list and deleted everything about Quillon."}
    paths["forgotten"] = "I've forgotten that and the reminder."
    before = {k: g.find_claim(r, forget_turn=True) for k, r in paths.items()}
    assert all(c and set(c.kinds) - {"list"} for c in before.values()), before
    monkeypatch.setattr(g, "_removal_kinds", lambda *a, **k: ())
    after = {k: g.find_claim(r, forget_turn=True) for k, r in paths.items()}
    assert {k: c.kinds for k, c in after.items() if c} == {"joined": ("list",), "forgotten": ("forget",)}     # what the verb itself names
    calls = {}
    for fn in ast.walk(ast.parse(Path(g.__file__).read_text(encoding="utf-8"))):
        if isinstance(fn, ast.FunctionDef):
            for c in ast.walk(fn):
                if isinstance(c, ast.Call) and isinstance(c.func, ast.Name) and c.func.id in ("_conjunct_kind", "_store_of", "_tied_to_memory"):
                    calls.setdefault(c.func.id, set()).add(fn.name)
    assert "user_text" not in inspect.signature(g._removal_kinds).parameters
    assert set(inspect.signature(g._conjunct_kind).parameters) == {"part", "verb", "lang", "forget_turn"}     # the order is all it hears of her
    assert calls == {"_conjunct_kind": {"_removal_kinds"}, "_store_of": {"_conjunct_kind"}, "_tied_to_memory": {"_conjunct_kind"}}


@pytest.mark.parametrize("reply", ["I've got rid of nothing about Quillon.", "I haven't deleted all I know about Quillon.",
                                   "Should I delete all the information about Quillon?", "I can't get rid of everything about Quillon."])
def test_no_removal_is_claimed_by_a_negation_or_a_question(reply):
    assert _say(reply) == reply and _say(reply, said=ORDER) == reply


# ── a deferral at the end of the clause: the write is promised, not claimed ────────────────────────────────────────────

#: a reminder that names its own errand keeps the time ("a reminder to water the ferns later"), so these rows name none
PLAIN = {**DONE, "reminder": "I've set that reminder.", "reminder_changed": "I've changed that reminder.", "reminder_removed": "I've cancelled that reminder."}
DEFERRALS = [", not yet.", " later.", ", later.", " in a minute.", ", soon.", " when I can.", ", when I can."]


@pytest.mark.parametrize("kind", sorted(DONE))
def test_a_deferred_write_is_judged_as_a_promise(kind):
    for tail in DEFERRALS:
        reply = PLAIN[kind].rstrip(".") + tail
        claim = g.find_claim(reply)
        assert claim is not None and kind in claim.kinds and claim.in_progress and kind not in claim.done_kinds, reply
        assert _say(reply) != reply                                                        # nothing behind it
        if kind in wr.KINDS:
            assert _say(reply, kind) == reply
        assert (_say(reply, said=SAID, queued=True) == reply) is (kind in ("note", "memory")), reply
        assert g.find_claim(PLAIN[kind]).done_kinds == g.find_claim(PLAIN[kind]).kinds       # control: without the tail, completed


@pytest.mark.parametrize("reply", [
    "I've made a note that I can't eat nuts.", "I've made a note that you'll call later.", "I've made a note that Quillon hasn't moved, not yet.",
    "I've made a note that Quillon will visit soon.", "I've made a note for later.", "I've made a note to call Quillon later.",
    "I've made a note about calling Quillon in a minute.",
])
def test_a_time_that_belongs_to_the_note_defers_nothing(reply):
    assert g.find_claim(reply).done_kinds == ("note",)
    assert _say(reply, said=SAID, queued=True) == PENDING


def test_an_unbacked_forget_claimed_about_an_earlier_turn_says_zoe_cannot_tell():
    """Receipts reach back half an hour, so about yesterday Zoe says she cannot tell."""
    said = "did you forget what I said about Quillon"
    assert _say("Yes, I've forgotten that.", said=said) == EN.honest_recap["forget"]
    assert _say("Yes, I've forgotten that.", "forget", said=said) == "Yes, I've forgotten that."


# ── the reply paths ────────────────────────────────────────────────────────────────────────────────────────────────────

FALSE_REPLIES = [(ORDER, REMOVALS[0], FORGET), (SAID, "I've made a note that Quillon lives in Perth, not Adelaide.", PENDING)]


def _stub_lanes(monkeypatch, reply):
    """Every raw lane the entry points can reach says ``reply``; which one served is not this test's business."""
    async def stream(*_a, **_k):
        yield reply

    async def oneshot(*_a, **_k):
        return reply

    monkeypatch.setattr(bd, "_route", lambda: (False, None))
    monkeypatch.setattr(bd, "_fallback_streaming", stream)
    monkeypatch.setattr(bd, "_fallback_oneshot", oneshot)
    monkeypatch.setattr(bd, "_provenance_begin", lambda *_a, **_k: (0, 0.0))
    monkeypatch.setattr(bd, "_provenance_commit", lambda *_a, **_k: None)


@pytest.mark.parametrize("said,reply,honest", FALSE_REPLIES)
def test_the_streamed_brain_reply_is_guarded(monkeypatch, said, reply, honest):
    _stub_lanes(monkeypatch, reply)

    async def run(**kw):
        return "".join([d async for d in bd.brain_streaming(said, "s1", UID, **kw)])

    assert asyncio.run(run()) == honest
    assert asyncio.run(run(voice_mode=True)) == honest


@pytest.mark.parametrize("said,reply,honest", FALSE_REPLIES)
def test_the_one_shot_brain_reply_is_guarded(monkeypatch, said, reply, honest):
    _stub_lanes(monkeypatch, reply)
    assert asyncio.run(bd.brain_oneshot(said, "s1", UID)) == honest
    assert asyncio.run(bd.brain_oneshot(said, "s1", UID, voice_mode=True)) == honest


@pytest.mark.parametrize("said,reply,honest", FALSE_REPLIES + [(SAID, "Quillon lives in Perth.", "Quillon lives in Perth.")])
def test_the_recall_expert_which_skips_brain_dispatch_is_guarded(monkeypatch, said, reply, honest):
    import zoe_core_client

    async def stream(*_a, **_k):
        yield reply

    async def search(*_a, **_k):
        return [types.SimpleNamespace(text="Quillon lives in Perth", metadata={})]

    monkeypatch.setattr(zoe_core_client, "run_zoe_core_streaming", stream)
    monkeypatch.setitem(sys.modules, "memory_service", types.SimpleNamespace(get_memory_service=lambda: types.SimpleNamespace(search=search)))
    assert asyncio.run(expert_dispatch._run_expert("memory", said, UID, "s1")) == honest


#: who may call a raw lane. ``brain_dispatch`` guards every one of its lanes and ``expert_dispatch`` guards its own (both driven above);
#: the clients call only themselves; ``pi_intent_lab`` scores an offline baseline and answers nobody.
RAW_LANES = {"run_zoe_core", "run_zoe_core_streaming", "run_flue_brain", "run_flue_brain_streaming", "run_zoe_agent", "run_zoe_agent_streaming"}
RAW_CALLERS = {"brain_dispatch.py", "expert_dispatch.py", "zoe_core_client.py", "zoe_flue_client.py", "pi_intent_lab.py"}
GUARDED_ENTRIES = {"brain_streaming", "brain_oneshot"}
#: the turn handlers: brain words reach a person from these only, each through a guarded entry
ENTRY_CALLERS = {"routers/chat.py", "routers/voice_tts.py", "routers/voice_livekit.py"}


def _callers(names, root=Path(g.__file__).parent):
    """The modules that import or name one of ``names`` (a comment or a docstring does not count)."""
    out = set()
    for path in root.rglob("*.py"):
        rel = path.relative_to(root).as_posix()
        if rel.startswith(("tests/", ".venv", "venv")) or "site-packages" in rel:
            continue
        src = path.read_text(encoding="utf-8", errors="ignore")
        if not any(n in src for n in names):
            continue
        for node in ast.walk(ast.parse(src)):
            used = {a.name for a in node.names} if isinstance(node, ast.ImportFrom) else \
                {node.attr} if isinstance(node, ast.Attribute) else {node.id} if isinstance(node, ast.Name) else set()
            if used & names:
                out.add(rel)
                break
    return out


def test_no_reply_path_reaches_a_brain_lane_around_the_guard(tmp_path):
    """A new module that calls a lane directly must guard its reply, be driven above, and only then be listed."""
    assert _callers(RAW_LANES) - {"zoe_agent.py"} == RAW_CALLERS
    assert _callers(GUARDED_ENTRIES) - {"brain_dispatch.py"} == ENTRY_CALLERS
    (tmp_path / "new_lane.py").write_text("from zoe_core_client import run_zoe_core as ask\n")       # control: the scan sees one
    (tmp_path / "quiet.py").write_text('"""run_zoe_core"""\n')
    assert _callers(RAW_LANES, tmp_path) == {"new_lane.py"}


@pytest.mark.parametrize("said,ordered", [
    (ORDER, True), ("could you forget everything I told you about Quillon, please?", True), ("forget that", True),
    ("forget the milk", False), ("forget about Quillon", False), ("don't forget the milk", False), ("remove milk from my list", False),
    ("did you forget what I told you about Quillon?", False),
])
def test_the_forget_route_says_what_is_a_forget_order(said, ordered, monkeypatch):
    """One decision (#3172): what the route does not claim is no order for the guard either, and the guard reads no words for it."""
    import forget_route
    import turn_forget

    assert g._is_forget_request(said) is ordered
    assert (_say("I've removed it.", said=said) == FORGET) is ordered
    monkeypatch.setattr(turn_forget, "is_forget_turn", lambda t: False)
    monkeypatch.setattr(forget_route, "decide", lambda t: None)
    assert not g._is_forget_request(said)
    monkeypatch.setattr(forget_route, "decide", lambda t: object())
    assert g._is_forget_request(said)
