"""A forget of "<Name> <other words>" takes the ONE row that can only mean, and nothing when in doubt (#3156).

The class (invented wording): "forget what I said about Orlith saving up" routes as an ENTITY forget of the whole phrase; no row holds
it, so nothing was removed while "User's neighbour Orlith is secretly saving for a wooden boat" stayed stored and served.

Pinned here (``forget_topic.forget_reworded_name``): the phrase splits into its leading NAME (capitalised, a name on its own) and
its other CONTENT words (stop words and particles like "up" never count, inflection-stemmed: saving = saves = saved). Exactly ONE
of the member's own approved, not-forgotten rows naming the person AND holding one of those words goes, through the row forget every
screen uses (``memory_space.forget_row``); zero or two-plus, or no content word: nothing is deleted and the truth floor answers
(``forget_topic.CANT_TELL_REPLY`` when something names the person). A bare name, a possessive and the topic forget are unchanged.
Said but not filed yet: the late capture is walled by a 300 s tombstone on the LEAD only (the bare-name wall, without its durable
ledger entry).

Every case drives the real typed path (``intent_router.detect_intent`` -> ``execute_intent``) against a real ``MemoryService`` over
the in-memory collection of ``test_forget_reworded_entity``. Invented names only.
"""
from __future__ import annotations

import asyncio

import pytest

import forget_topic
import intent_router
import memory_forgotten
import memory_tombstones
import turn_forget
from test_forget_reworded_entity import FAR, _seed, _status, svc  # noqa: F401  (svc: fixture)
from test_value_correction_forget import forget_env  # noqa: F401  (fixture)

pytestmark = pytest.mark.ci_safe

A = "member-fx-reworded-a"
B = "member-fx-reworded-b"
SAID = "my neighbour Orlith is secretly saving for a wooden boat"
STORED = "User's neighbour Orlith is secretly saving for a wooden boat"
BEES = "User's neighbour Orlith keeps bees on the shed roof"
SEAT = "Orlith saved the user a seat at the match"
ASK = "forget what I said about Orlith saving up"
GONE = ("rejected", "archived")
LEDGER_SALT = "unit-test-reworded-name-salt-0123456789"


def _say(text: str, user: str = A) -> str:
    intent = intent_router.detect_intent(text, log_miss=False, user_id=user)
    assert intent is not None and intent.name == "memory_forget_entity", intent
    return asyncio.run(intent_router.execute_intent(intent, user))


# ── the matrix: one stored row (a third-person extraction, the member's own words kept with it) ──────────────────────────────────

MATRIX = [
    # (ask, the row goes?, the reply starts with)
    (ASK, True, "Okay — I've forgotten 1 thing about Orlith saving up."),
    ("forget what I said about Orlith saving", True, "Okay — I've forgotten 1 thing about Orlith saving."),
    ("forget what I said about Orlith", True, "Okay — I've forgotten 1 thing about Orlith."),            # bare name: main's
    ("forget what I told you about Orlith's boat", True, "Done"),                                        # possessive: #3115's
    ("forget what I said about Orlith saving for a boat", True, "Done"),                                 # topic forget
    ("forget the thing about Orlith and the boat", True, "Done"),                                        # topic forget
    ("forget what I said about my neighbour saving up", False, forget_topic.CANT_TELL_REPLY),           # every-word rule: misses
    ("forget that Orlith is saving up for a boat", False, forget_topic.CANT_TELL_REPLY),                # honestly (follow-up)
    ("forget what I said about Orlith up", False, forget_topic.CANT_TELL_REPLY),                        # a particle alone
    ("forget what I said about orlith saving up", False, forget_topic.CANT_TELL_REPLY),                 # no lead to tell apart
]


@pytest.mark.parametrize("ask,goes,starts", MATRIX)
def test_the_rewording_matrix(svc, ask, goes, starts):
    _seed(svc, "r-boat", STORED, dist=FAR, source_excerpt=SAID)
    reply = _say(ask)
    assert reply.startswith(starts), reply
    assert (_status(svc, "r-boat") in GONE) is goes, (_status(svc, "r-boat"), reply)
    assert "anything saved" not in reply


# ── only the ONE row; in doubt, nothing ───────────────────────────────────────────────────────────────────────────────────────────

def test_of_two_rows_naming_the_person_only_the_one_sharing_the_word_goes(svc):
    _seed(svc, "r-boat", STORED, dist=FAR, source_excerpt=SAID)
    _seed(svc, "r-bees", BEES, dist=FAR)
    reply = _say(ASK)
    assert reply.startswith("Okay — I've forgotten 1 thing about Orlith saving up."), reply
    assert _status(svc, "r-boat") in GONE and _status(svc, "r-bees") == "approved"


def test_two_rows_sharing_the_word_remove_nothing_and_cannot_tell(svc):
    _seed(svc, "r-boat", STORED, dist=FAR, source_excerpt=SAID)
    _seed(svc, "r-seat", SEAT, dist=FAR)                                # "saved" = "saving": a second candidate
    reply = _say(ASK)
    assert reply.startswith(forget_topic.CANT_TELL_REPLY), reply
    assert _status(svc, "r-boat") == "approved" and _status(svc, "r-seat") == "approved"


def test_a_row_naming_the_person_but_no_other_word_is_never_taken(svc):
    _seed(svc, "r-bees", BEES, dist=FAR)
    reply = _say(ASK)
    assert reply.startswith(forget_topic.CANT_TELL_REPLY), reply
    assert _status(svc, "r-bees") == "approved"


def test_another_members_row_is_never_a_candidate(svc):
    _seed(svc, "r-b-boat", STORED, owner=B, dist=FAR, visibility="family", source_excerpt=SAID)
    reply = _say(ASK)
    assert reply.startswith("I don't have anything saved about Orlith saving up."), reply
    assert _status(svc, "r-b-boat") == "approved"


def test_the_members_own_row_beside_it_is_the_control(svc):
    _seed(svc, "r-b-boat", STORED, owner=B, dist=FAR, visibility="family")
    _seed(svc, "r-a-boat", STORED, owner=A, dist=FAR)
    assert _say(ASK).startswith("Okay — I've forgotten 1 thing about Orlith saving up.")
    assert _status(svc, "r-a-boat") in GONE and _status(svc, "r-b-boat") == "approved"


def test_a_row_naming_someone_already_forgotten_is_never_a_candidate(svc, monkeypatch):
    monkeypatch.setenv(memory_forgotten.SALT_ENV, LEDGER_SALT)
    asyncio.run(memory_forgotten.add(A, "Orlith"))
    _seed(svc, "r-left", STORED, dist=FAR)
    reply = _say(ASK)
    assert not reply.startswith("Okay") and _status(svc, "r-left") == "approved", reply


def test_without_the_ledger_entry_the_same_row_goes_which_is_the_control(svc, monkeypatch):
    monkeypatch.setenv(memory_forgotten.SALT_ENV, LEDGER_SALT)
    _seed(svc, "r-left", STORED, dist=FAR)
    assert _say(ASK).startswith("Okay") and _status(svc, "r-left") in GONE


def test_a_forget_that_did_not_finish_never_says_forgotten(svc, monkeypatch):
    _seed(svc, "r-boat", STORED, dist=FAR)

    async def refuse(*_a, **_k):
        return None                                                    # the store refused the reject

    monkeypatch.setattr(svc, "review", refuse)
    reply = _say(ASK)
    assert reply.startswith(forget_topic.UNFINISHED_REPLY) and not reply.startswith("Okay"), reply
    assert _status(svc, "r-boat") == "approved"


@pytest.mark.parametrize("name,split", [("Orlith saving up", ("Orlith", frozenset({"sav"}))),
                                        ("Orlith saves", ("Orlith", frozenset({"sav"}))),
                                        ("Mary Jane saved", ("Mary Jane", frozenset({"sav"}))),
                                        ("Orlith up", None), ("Orlith", None), ("Mary Jane", None),
                                        ("orlith saving", None), ("Orlith's boat", None)])
def test_the_split(name, split):
    assert forget_topic.split_reworded(name) == split


# ── said, not filed yet: the late capture is walled on the LEAD for 300 s ─────────────────────────────────────────────────────────

def test_a_forget_before_the_capture_lands_walls_the_late_capture(svc):
    turn_forget.note_user_turn(A, SAID)
    reply = _say(ASK)
    assert reply.startswith(forget_topic.CANT_TELL_REPLY), reply      # nothing was stored, nothing removed: never "forgotten"
    assert memory_tombstones.matching_tombstone(A, STORED) == "orlith"  # the late write of that fact is refused at ingest
    # the narrow cost, the bare-name wall's for its 300 s: any other write naming Orlith; never another person, never forever
    assert memory_tombstones.matching_tombstone(A, "Orlith's birthday is in June") == "orlith"
    assert memory_tombstones.matching_tombstone(A, "Pellam works at the library") is None
    assert memory_tombstones.matching_tombstone(B, STORED) is None


def test_without_the_turn_nothing_is_walled_which_is_the_control(svc):
    _say(ASK)
    assert memory_tombstones.matching_tombstone(A, STORED) is None    # today's tombstone is the whole phrase only


def test_a_turn_naming_the_person_without_the_word_walls_nothing(svc):
    turn_forget.note_user_turn(A, "my neighbour Orlith keeps bees")
    _say(ASK)
    assert memory_tombstones.matching_tombstone(A, STORED) is None


def test_the_late_capture_is_refused_by_the_real_ingest(svc):
    turn_forget.note_user_turn(A, SAID)
    _say(ASK)
    import memory_actor

    out = asyncio.run(svc.ingest(STORED, acting=memory_actor.AUTOMATIC, user_id=A, source="chat_extractor", source_excerpt=SAID))
    assert out is None and not any("wooden boat" in t for t, _m in svc._col.rows.values())


def test_the_same_ingest_lands_without_the_forget_which_is_its_control(svc):
    import memory_actor

    out = asyncio.run(svc.ingest(STORED, acting=memory_actor.AUTOMATIC, user_id=A, source="chat_extractor", source_excerpt=SAID))
    assert out is not None and any("wooden boat" in t for t, _m in svc._col.rows.values())


# ── nothing shared is taken; every twin meets the rule on its own; the versions of a taken row still go (review of f6a755abc) ────

FAMILY_TWIN = "User's neighbour Orlith is secretly saving for a boat"          # same breath, same words, family-visible
OTHER_TWIN = "User's neighbour Orlith is secretly building a wooden boat"     # same breath, ANOTHER claim: names Orlith, no "saving"
OLD_VERSION = "User's neighbour Orlith wants a canoe"                          # an earlier value the taken row superseded


def _turn(**kw):
    return dict(user_turn_id="ut-fx-orlith-1", source_excerpt=SAID, **kw)


def test_a_family_visible_row_owned_by_the_requester_survives(svc):
    _seed(svc, "r-fam", STORED, dist=FAR, visibility="family", source_excerpt=SAID)
    reply = _say(ASK)
    assert reply.startswith(forget_topic.CANT_TELL_REPLY), reply          # the only row naming Orlith is shared: nothing removed
    assert _status(svc, "r-fam") == "approved"


def test_a_shared_scope_row_is_never_taken_either(svc):
    _seed(svc, "r-shared", STORED, dist=FAR, scope="shared", source_excerpt=SAID)
    assert _say(ASK).startswith(forget_topic.CANT_TELL_REPLY)
    assert _status(svc, "r-shared") == "approved"


def test_the_private_twin_goes_and_the_family_twin_stays(svc):
    _seed(svc, "r-priv", STORED, dist=FAR, **_turn())
    _seed(svc, "r-fam", FAMILY_TWIN, dist=FAR, visibility="family", **_turn())
    reply = _say(ASK)
    assert reply.startswith("Okay — I've forgotten 1 thing about Orlith saving up."), reply
    assert _status(svc, "r-priv") in GONE and _status(svc, "r-fam") == "approved"


def test_the_plain_row_forget_takes_the_family_twin_which_is_the_control(svc):
    import memory_space

    _seed(svc, "r-priv", STORED, dist=FAR, **_turn())
    _seed(svc, "r-fam", FAMILY_TWIN, dist=FAR, visibility="family", **_turn())
    assert asyncio.run(memory_space.forget_row(A, "r-priv", svc=svc)) == "forgotten"
    assert _status(svc, "r-fam") in GONE                                     # the screen's own forget: the member chose that row


def test_a_twin_about_another_fact_stays_and_the_matching_row_goes(svc):
    _seed(svc, "r-boat", STORED, dist=FAR, **_turn())
    _seed(svc, "r-build", OTHER_TWIN, dist=FAR, **_turn())
    reply = _say(ASK)
    assert reply.startswith("Okay — I've forgotten 1 thing about Orlith saving up."), reply
    assert _status(svc, "r-boat") in GONE and _status(svc, "r-build") == "approved"


def test_the_plain_cascade_takes_that_twin_which_is_the_control(svc):
    import memory_space

    _seed(svc, "r-boat", STORED, dist=FAR, **_turn())
    _seed(svc, "r-build", OTHER_TWIN, dist=FAR, **_turn())
    assert asyncio.run(memory_space.forget_row(A, "r-boat", svc=svc)) == "forgotten"
    assert _status(svc, "r-build") in GONE                                   # twins_of calls it the same utterance's twin


def test_an_earlier_version_of_the_taken_row_goes_with_it(svc):
    _seed(svc, "r-boat", STORED, dist=FAR, supersedes_id="r-old", **_turn())
    _seed(svc, "r-old", OLD_VERSION, dist=FAR, status="superseded", superseded_by_id="r-boat")
    reply = _say(ASK)
    assert reply.startswith("Okay — I've forgotten 1 thing about Orlith saving up."), reply
    assert _status(svc, "r-boat") in GONE and _status(svc, "r-old") in GONE   # forgotten means forever: the history goes
