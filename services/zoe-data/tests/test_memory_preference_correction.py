"""QA round 3: "my favourite tea is Earl Grey" retires the older "likes smoked lapsang souchong tea" however the old fact was worded
(a preference of one kind of thing shares ONE attribute key). Narrow: "likes tea", several things, other people and two "likes"
rows never supersede. Invented demo data, in-memory doubles, no database or model. ``ci_safe``."""
from __future__ import annotations

import pytest

import memory_quality as mq  # noqa: E402
from test_qa10_memory_corrections import UID, _Store, _idle, _texts, quiet  # noqa: F401  (fixture re-used)

pytestmark = pytest.mark.ci_safe

OLD = "User likes smoked lapsang souchong tea"
NEW = "User's favourite tea is Earl Grey"


def test_favourite_replaces_likes_row():
    assert mq.classify_against_existing(NEW, [("m1", OLD)]) == ("update", "m1")


@pytest.mark.parametrize("new,old", [
    ("User's favourite coffee is a flat white", "User loves strong espresso coffee"),
    ("User prefers oat milk latte", "User's favourite latte is soy"),
    ("User's colour of choice is teal", "User enjoys deep green colour"),
    ("User's tea of choice is Earl Grey", OLD),
])
def test_other_wordings_share_the_key(new, old):
    assert mq.classify_against_existing(new, [("m1", old)]) == ("update", "m1")


@pytest.mark.parametrize("new,old", [
    ("User likes tea", OLD),                                         # no value: asserts nothing replaceable
    ("User likes tea and coffee", OLD),                              # several things
    ("User's favourite coffee is a flat white", OLD),                # a different thing
    ("Dana's favourite tea is Earl Grey", OLD),                      # a different person
    ("User's favourite tea is Earl Grey", "Dana likes smoked tea"),  # ... either way round
    ("User likes jazz music", "User likes rock music"),              # two "likes" rows can both be true
    ("User's son's favourite tea is Earl Grey", "User's daughter's tea of choice is jasmine"),   # different children
    ("User's favourite tea is Earl Grey", "User's mother's tea of choice is jasmine"),   # a relative's preference
    ("User's favourite breakfast is toast", "User likes a flat white with breakfast"),   # trailing qualifier
])
def test_no_wrong_supersede(new, old):
    assert mq.classify_against_existing(new, [("m1", old)])[0] == "add"


def test_same_value_is_not_a_correction():
    assert mq.classify_against_existing(NEW, [("m1", "User's favourite tea is Earl Grey")])[0] == "skip"


def test_end_to_end_recall_returns_only_the_new_value(quiet):
    store = _Store(OLD)
    _idle(store, NEW)
    live = _texts(store, "tea")                 # what a "what kind of tea do I like" recall can serve
    assert live == [NEW]
    assert store.replaced == [(OLD, NEW)]


def test_end_to_end_unrelated_likes_survive(quiet):
    store = _Store(OLD)
    _idle(store, "User likes tea and coffee")
    assert OLD in _texts(store, "tea")


def test_restating_the_same_value_in_other_words_keeps_the_richer_row():
    old = "User's favourite tea is Earl Grey, a smoky blend"
    assert mq.classify_against_existing("User likes Earl Grey tea", [("m1", old)]) == ("skip", "m1")


@pytest.mark.parametrize("text,key", [
    ("User's favourite tea is Earl Grey", "favourite tea"),      # already keyed this way on main (possessive form)
    ("User likes smoked lapsang souchong tea", None),            # main: no key; the preference path has its own
    ("my dad's name is Neil", "father name"),
    ("User's tea of choice is jasmine", "tea choice"),
    ("The weather is nice", None),
])
def test_shared_attribute_key_is_exactly_as_on_main(text, key):
    """memory_authority also uses _attribute_key: the preference path must not change what it returns."""
    assert mq._attribute_key(text) == key


def test_preference_key_is_separate():
    assert mq._preference_key("User likes smoked lapsang souchong tea") == "favourite tea"
    assert mq._preference_key("User's tea of choice is jasmine") == "favourite tea"


def test_same_relative_in_other_words_is_the_same_owner():
    assert mq.classify_against_existing("User's mum's favourite tea is Earl Grey", [("m1", "User's mother's tea of choice is jasmine")]) == ("update", "m1")


def test_a_past_preference_never_retires_a_current_one():
    assert mq.classify_against_existing("User's favourite tea was jasmine", [("m1", OLD)])[0] == "add"
    assert mq.classify_against_existing("User's tea of choice was jasmine", [("m1", OLD)])[0] == "add"
    assert mq.classify_against_existing(NEW, [("m1", OLD)]) == ("update", "m1")


@pytest.mark.parametrize("new,old", [
    ("User's favourite tea is not Earl Grey", OLD),                                            # negated: rules one out only
    ("User's favourite tea isn't Earl Grey", OLD),
    ("User's favourite tea is no longer Earl Grey", OLD),
    ("User's favourite tea is Earl Grey at work", "User's tea of choice is jasmine at home"),   # separate contexts
    ("User's favourite tea is Earl Grey with milk", OLD),
    ("User likes everything except green tea", "User's favourite tea is jasmine"),               # exception: names no liked value
    ("User likes all teas but green tea", "User's favourite tea is jasmine"),
    ("User likes no green tea", "User's favourite tea is jasmine"),
    ("User doesn't like green tea", "User's favourite tea is jasmine"),
])
def test_negated_or_qualified_preferences_never_retire_a_current_one(new, old):
    assert mq.classify_against_existing(new, [("m1", old)])[0] == "add"
    assert mq.classify_against_existing(NEW, [("m1", OLD)]) == ("update", "m1")


@pytest.mark.parametrize("order", ["likes_first", "fav_first"])
def test_the_conflicting_favourite_is_replaced_not_the_likes_row(order):
    rows = [("like", "User likes Earl Grey tea"), ("fav", "User's favourite tea is jasmine")]
    if order == "fav_first":
        rows.reverse()
    assert mq.classify_against_existing(NEW, rows) == ("update", "fav")


@pytest.mark.parametrize("new,old", [
    ("User's favourite tea is Earl Grey", "User likes decaf Earl Grey tea"),      # same value: the favourite is new information
    ("User's favourite tea is Earl Grey", "User likes making green tea"),         # an activity is not a preferred value
    ("User likes making green tea", "User's favourite tea is Earl Grey"),
])
def test_a_favourite_naming_a_liked_value_is_kept_beside_the_like(new, old):
    assert mq.classify_against_existing(new, [("m1", old)]) == ("add", None)


def test_a_richer_like_never_replaces_the_favourite_it_restates():
    """Control while writing: without the stored-singular branch -> ("update", "m1") and the favourite is lost."""
    assert mq.classify_against_existing("User enjoys decaffeinated Earl Grey tea", [("m1", "User's favourite tea is Earl Grey")]) == ("add", None)


@pytest.mark.parametrize("new", ["User likes chamomile tea", "User loves green tea", "User enjoys mint tea"])
def test_liking_another_thing_never_replaces_a_favourite(new):
    """Control while writing: without the stored-singular guard -> ("update", "m1") and the favourite is lost."""
    assert mq.classify_against_existing(new, [("m1", "User's favourite tea is Earl Grey")]) == ("add", None)
    assert mq.classify_against_existing("User prefers oat milk latte", [("m1", "User's favourite latte is soy")]) == ("update", "m1")


@pytest.mark.parametrize("new,old", [
    ("User's favourite tea is Earl Grey", "User likes the smell of green tea"),                  # an aspect of a tea, not a liked tea
    ("User's tea of choice is anything except green tea", "User likes smoked lapsang souchong tea"),  # an exclusion names no value
    ("User's favourite tea is anything but green tea", "User likes smoked lapsang souchong tea"),
    ("User's favourite tea is green and jasmine", "User likes Earl Grey tea"),                   # several values: not one favourite
])
def test_an_aspect_exception_or_several_values_never_retire_a_like(new, old):
    """Codex review 2026-12-07: each of these returned ("update", "m1") and lost a still-true like; the parent commit added."""
    assert mq.classify_against_existing(new, [("m1", old)]) == ("add", None)
