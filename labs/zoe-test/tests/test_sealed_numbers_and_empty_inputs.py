"""Every number on a scorecard comes from sealed results only; explicit voice failures are kept; empty inputs still
write a scorecard. Offline; temp dirs only."""
import json
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import checks  # noqa: E402
import runner  # noqa: E402

CASES = [{"id": f"s{i}", "family": "c", "kind": "unknown_fact", "data": {"say": "who founded Tarrowby?", "bait": []},
          "salt": f"{i + 1:032x}"} for i in range(2)]


def _rec(case_id, ms, origin="sealed", status="pass"):
    return {"case_id": case_id, "origin": origin, "family": "c", "covers": None, "law": None, "label": "p1",
            "user": "x", "status": status, "why": "", "cleanup": {"left": {}, "memory_cleaned": True},
            "turns": [{"tag": "ask", "ms": ms, "error": None}],
            "checks": [{"name": "says_she_does_not_know", "judge": "RULE", "ok": status == "pass", "why": ""}],
            "tested_revision": {"checkout_commit": "a" * 40}}


def _score(tmp_path, records, voice=None, first=None):
    tmp_path.mkdir(parents=True, exist_ok=True)
    sealed = tmp_path / "s"
    sealed.mkdir()
    (sealed / "cases.json").write_text(json.dumps(CASES))
    man = tmp_path / "m.json"
    m = checks.build_manifest(CASES, "2026-12-22T01:00:00")
    man.write_text(json.dumps(m))
    out = tmp_path / "o"
    out.mkdir()
    if records is not None:
        (out / "results.jsonl").write_text("".join(json.dumps({**r, "seal": m["set_sha256"]}) + "\n"
                                                   for r in records))
    argv = ["score", "--sealed", str(sealed), "--manifest", str(man), "--runs", str(out),
            "--md", str(tmp_path / "c.md"), "--json", str(tmp_path / "c.json")]
    for opt, payload, name in (("--voice", voice, "v.json"), ("--first-sound", first, "f.json")):
        if payload is not None:
            (tmp_path / name).write_text(json.dumps(payload))
            argv += [opt, str(tmp_path / name)]
    assert runner.main(argv) == 0
    return (tmp_path / "c.md").read_text(), json.loads((tmp_path / "c.json").read_text())


BASE = [_rec("s0", 1000), _rec("s1", 2000)]


# ── (1) public turns never move a number ────────────────────────────────────────────────────────────────────────────

def test_a_slow_public_turn_changes_no_latency_number(tmp_path):
    _, plain = _score(tmp_path / "a", BASE)
    _, with_pub = _score(tmp_path / "b", BASE + [_rec("pub-x", 900000, origin="public")])
    assert with_pub["latency"] == plain["latency"]
    assert with_pub["families"] == plain["families"] and with_pub["variation"] == plain["variation"]


def test_control_a_slow_sealed_turn_does_move_latency(tmp_path):
    _, plain = _score(tmp_path / "a", BASE)
    _, slow = _score(tmp_path / "b", BASE + [{**_rec("s1", 900000), "label": "p2"}])
    assert slow["latency"]["n"] == plain["latency"]["n"] + 1 and slow["latency"]["p90_ms"] == 900000
    assert slow["latency"]["by_kind"]["unknown_fact"]["n"] == 3


# ── (2) explicit voice failures stay in n ───────────────────────────────────────────────────────────────────────────

VOICE = {"created_at": "2026-12-21T17:00:51Z", "status": "fail", "revision": {"commit": "b" * 40}, "clip_results": [
    {"clip_id": "aaaaaa111111", "verdict": "OK", "result": "pass"},
    {"clip_id": "bbbbbb222222", "verdict": "EMPTY", "result": "fail", "kind": "stt-empty"},
    {"clip_id": "cccccc333333", "verdict": "EMPTY", "result": "unchecked"},     # silence clip: not scored
]}


def test_an_stt_empty_fail_counts_and_is_listed_by_hash(tmp_path):
    md, card = _score(tmp_path, BASE, voice=VOICE)
    v = card["voice_replay"]
    assert (v["passed"], v["n"], v["empty"], v["clips"]) == (1, 2, 1, 3)
    assert [f["id"] for f in v["failures"]] == ["bbbbbb222222"]
    assert "**1 / 2**" in md and "bbbbbb222222 (stt-empty)" in md and "cccccc333333" not in md


def test_control_unscored_silence_clips_are_still_dropped(tmp_path):
    voice = {**VOICE, "clip_results": [VOICE["clip_results"][0], VOICE["clip_results"][2]]}
    md, card = _score(tmp_path, BASE, voice=voice)
    assert (card["voice_replay"]["passed"], card["voice_replay"]["n"]) == (1, 1) and "**1 / 1**" in md


# ── (3) empty inputs still write a scorecard ────────────────────────────────────────────────────────────────────────

@pytest.mark.parametrize("clips", [[], [{"clip_id": "dddddd444444", "verdict": "EMPTY", "result": "unchecked"}]],
                         ids=["no-clips", "all-empty"])
def test_a_voice_file_with_no_scoreable_clip_still_writes_the_scorecard(tmp_path, clips):
    md, card = _score(tmp_path, BASE, voice={**VOICE, "clip_results": clips})
    assert "No voice evidence in this file" in md and card["voice_replay"]["n"] == 0


def test_all_empty_inputs_still_write_a_scorecard(tmp_path):
    md, card = _score(tmp_path, None, voice={"clip_results": []}, first={"medians": {}})
    assert "No voice evidence in this file" in md and "What this scorecard cannot tell you yet" in md
    assert card["latency"]["n"] == 0 and "median -" in md
    assert card["labels"] == [] and card["families"] == {} and card["variation"] == {}


def test_zero_n_in_every_family_and_an_empty_second_pass_still_render(tmp_path):
    recs = [{**_rec("s0", 1000), "status": "not_run", "turns": [], "checks": []},
            {**_rec("s1", 1000), "label": "p2", "status": "error", "turns": [], "checks": []}]
    md, card = _score(tmp_path, recs)
    assert card["variation"]["n"] == 0 and "## Pass `p1`" in md and "## Pass `p2`" in md
    for label in ("p1", "p2"):
        fams = card["families"][label]
        assert sorted(fams) == ["a", "b", "c"]
        assert [(fams[f]["n"], fams[f]["passed"]) for f in "abc"] == [(0, 0), (0, 0), (0, 0)]
    assert [x["id"] for x in card["families"]["p1"]["c"]["not_run"]] == ["s0"]
    assert [x["id"] for x in card["families"]["p2"]["c"]["errors"]] == ["s1"]
