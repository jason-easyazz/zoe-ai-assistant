"""abilities.py: Zoe's abilities are DISCOVERED from her code (the judge, step 2 of 9), never a hand-kept list."""
from __future__ import annotations

import copy

import pytest

import abilities as ab
import self_model

pytestmark = pytest.mark.ci_safe

#: files that build an intent from a VARIABLE name (classifier output, a pending confirmation, an expert's choice): their
#: names come from outside the scan. A NEW such site must be looked at (does it invent an intent the scan cannot see?)
#: and then added here; a site that goes away is removed.
DYNAMIC_INTENT_SITES = {
    "services/zoe-data/expert_dispatch.py", "services/zoe-data/intent_classifier_llm.py",
    "services/zoe-data/intent_router.py", "services/zoe-data/pi_intent_lab.py", "services/zoe-data/routers/chat.py",
    "services/zoe-data/routers/system.py", "services/zoe-data/routers/voice_tts.py",
}


@pytest.fixture(scope="module")
def found():
    return ab.abilities()


def _keys(records, kind):
    return {r["key"].split(":", 1)[1] for r in records if r["kind"] == kind}


def test_records_are_sorted_unique_and_shaped(found):
    keys = [r["key"] for r in found]
    assert keys == sorted(keys) and len(keys) == len(set(keys))
    for r in found:
        assert set(r) == {"key", "kind", "source", "protected", "protected_from"}
        prefix = "flag" if r["kind"] == "mode" else r["kind"]
        assert r["kind"] in ab.KINDS and r["key"].startswith(prefix + ":") and r["source"] and r["protected_from"]
        assert isinstance(r["protected"], bool)


def test_every_source_contributes(found):
    reg = self_model.registry()
    assert _keys(found, "tool") == set(reg["tools"]) and len(reg["tools"]) >= 20
    assert _keys(found, "domain") == set(self_model.router_domains()) and len(_keys(found, "domain")) >= 10
    assert _keys(found, "job") == set(ab.night_jobs()) and {"digest", "self_review"} <= _keys(found, "job")
    assert len(_keys(found, "intent")) >= 50 and {"timer_create", "list_add", "memory_forget_entity"} <= _keys(found, "intent")
    assert len(_keys(found, "mode")) >= 50 and "mode" not in ab.ENFORCED


def test_a_tool_added_to_a_registry_copy_is_discovered_with_no_code_change():
    reg = copy.deepcopy(self_model.registry())
    reg["tools"] += ["boil_kettle", "water_plants"]
    reg["groups"] = [[g, ts + ["boil_kettle"] if g == "timers" else ts] for g, ts in reg["groups"]]
    by_key = {r["key"]: r for r in ab.abilities(reg=reg)}
    assert by_key["tool:boil_kettle"]["protected"] is False                # takes its group's (timers) door area
    assert by_key["tool:water_plants"]["protected"] is True                 # no group, no door: the safe side
    assert by_key["tool:water_plants"]["protected_from"].startswith(ab.UNKNOWN)


def test_the_intent_scan_finds_a_new_intent_and_never_a_condition(tmp_path):
    src = tmp_path / "kettle_intents.py"
    src.write_text(
        "def detect(text, kind, row):\n"
        "    if text == 'pour':\n"
        "        return Intent('kettle_pour', {})\n"
        "    if kind:\n"
        "        return Intent('kettle_on' if kind == 'hot' else 'kettle_off', {})\n"
        "    return Intent(row['intent_name'], {})\n"
        "def run(intent):\n"
        "    if intent.name in {'kettle_descale', 'kettle_pour'}:\n"
        "        return 1\n", encoding="utf-8")
    scan = ab.intent_scan([src])
    assert set(scan["intents"]) == {"kettle_pour", "kettle_on", "kettle_off", "kettle_descale"}
    assert scan["dynamic"] == [str(src)]


def test_dynamic_intent_sites_are_pinned():
    now = set(ab.intent_scan()["dynamic"])
    assert now - DYNAMIC_INTENT_SITES == set(), (
        f"new dynamic Intent(<variable>) site(s) {sorted(now - DYNAMIC_INTENT_SITES)}: check the names it can produce "
        "are declared as Intent('<name>') literals somewhere (else the judge cannot see them), then pin it here")
    assert DYNAMIC_INTENT_SITES - now == set(), f"remove {sorted(DYNAMIC_INTENT_SITES - now)}: no longer dynamic"


def test_night_jobs_are_read_as_text():
    assert ab.night_jobs('X = 1\nMODEL_JOBS = ("brew", "sweep")\n') == ["brew", "sweep"]
    assert ab.night_jobs("nothing here\n") == []


def test_mode_flags_need_off_and_another_mode():
    class S:
        def __init__(self, allowed):
            self.allowed = allowed

    flags = {"A": S(("off", "shadow", "on")), "B": S(("off", "kernel")), "C": S(("legacy", "agree")), "D": S(None)}
    assert ab.mode_flags(flags) == ["A", "B"]


def test_protected_is_derived_from_declared_metadata(found):
    by_key = {r["key"]: r for r in found}
    assert by_key["tool:set_timer"]["protected"] is False                   # timers door: plain verbs
    assert by_key["tool:remember_fact"]["protected"] is True                # memory door: memory.* verbs
    assert "adults-only" in by_key["tool:home"]["protected_from"]           # home door: adults-only verbs
    assert by_key["domain:smart_home"]["protected"] is True and by_key["domain:timers"]["protected"] is False
    assert by_key["intent:memory_forget_entity"]["protected"] is True       # needs the member's identity
    assert by_key["intent:weather"]["protected"] is False                   # household-safe read, no side effect
    assert all(r["protected"] for r in found if r["protected_from"].startswith(ab.UNKNOWN))
    assert all(r["protected"] for r in found if r["kind"] == "job")


def test_verb_classes():
    assert ab._verb_classes(["memory.forget", "memory.remember"]) == {"forgetting", "memory"}
    assert ab._verb_classes(["lock.open.adults", "routine.edit_given", "send.external"]) == {"adults-only", "children", "privacy"}
    assert ab._verb_classes(["timer.create", "item.add", "send.panel"]) == set()
