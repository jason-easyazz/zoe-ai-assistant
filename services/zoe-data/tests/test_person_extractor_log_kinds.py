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
