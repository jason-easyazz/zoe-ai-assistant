"""A model-supplied fact/relationship kind is never logged verbatim: it can carry a household member's words.
Only the kinds the code defines are logged; anything else is the fixed token ``other``."""
import logging

import pytest

pytestmark = pytest.mark.ci_safe

import person_extractor as pe

MARKER = "zzinventedmarkerwords"   # letters only: it would survive any stripping of hyphens or digits


@pytest.mark.parametrize("raw,want", [("birthday", "birthday"), ("Preference", "preference"), ("spouse", "spouse"),
                                      (MARKER, "other"), ("", "other"), (None, "other")])
def test_log_kind_allowlists(raw, want):
    assert pe.log_kind(raw) == want


def test_log_kind_vocabulary_matches_the_code_defined_kinds():
    """The static allowlist covers every relationship key the code defines (routers.people and the extractor's role map), so
    ``log_kind`` never needs to import the router at log time."""
    from routers.people import RELATIONSHIP_TYPES

    defined = {k for entries in RELATIONSHIP_TYPES.values() for k, _a, _b in entries} | {t for t, _g in pe._ROLE_TO_TYPE.values()}
    assert defined <= pe._LOGGABLE_KINDS, sorted(defined - pe._LOGGABLE_KINDS)


def test_log_kind_does_no_work_until_a_line_is_formatted(monkeypatch):
    """Review (Codex, #2746): ``log_kind`` sat on the turn path, building a set and importing ``routers.people`` for every
    call, even for a disabled debug line. Now a disabled line does nothing: no str/lower, no lookup, no import.
    Control: the same label formatted (``str``) is computed, and an enabled line carries it."""
    import builtins

    imports = []
    real_import = builtins.__import__
    looked = []

    class _Spy(frozenset):
        def __contains__(self, item):
            looked.append(item)
            return frozenset.__contains__(self, item)
    monkeypatch.setattr(pe, "_LOGGABLE_KINDS", _Spy(pe._LOGGABLE_KINDS))
    builtins.__import__ = lambda name, *a, **k: imports.append(name) or real_import(name, *a, **k)
    try:
        logger = logging.getLogger("test.log_kind.quiet")
        logger.setLevel(logging.WARNING)
        logger.debug("kind %s", pe.log_kind("spouse"))
        logger.info("kind %s", pe.log_kind(MARKER))
    finally:
        builtins.__import__ = real_import
    assert looked == [] and imports == []
    assert str(pe.log_kind("spouse")) == "spouse" and looked == ["spouse"]     # control: formatting computes the label


@pytest.mark.asyncio
async def test_held_edge_log_never_carries_the_raw_kind(monkeypatch, caplog):
    async def _basis(*a, **k):
        return "unsure"

    async def _hold(*a, **k):
        return None

    monkeypatch.setattr(pe, "_attach_hold_basis", _basis)
    monkeypatch.setattr(pe, "_hold_edge_belief", _hold)
    monkeypatch.setattr(pe, "_held_extra", lambda *a, **k: {})

    class Res:
        tier = "t"

    with caplog.at_level(logging.DEBUG, logger=pe.logger.name):
        held = await pe._held_edge(Res(), "Ana", "u1", "Ana", "Bo", MARKER, "family", None, "o", "a", "")
    assert held is True
    assert "PERSON_NOT_GUESSED" in caplog.text
    assert MARKER not in caplog.text
    assert "edge other held" in caplog.text


@pytest.mark.asyncio
async def test_non_name_skip_log_never_carries_the_raw_fact_type(caplog):
    with caplog.at_level(logging.DEBUG, logger=pe.logger.name):
        written = await pe.apply_person_fact("He", MARKER, "likes tea", user_id="u1", source="t")
    assert written is False
    assert "skipped non-name from the model (other)" in caplog.text    # the skip line was emitted: the code path ran
    assert MARKER not in caplog.text
