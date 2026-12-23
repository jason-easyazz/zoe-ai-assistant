"""Every number on a scorecard comes from sealed results only; explicit voice failures are kept; empty inputs still
write a scorecard. Offline; temp dirs only."""
import json
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import checks  # noqa: E402
import runner  # noqa: E402
sys.path.insert(0, str(Path(__file__).resolve().parent))
import codes  # noqa: E402
import canaries  # noqa: E402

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
    # records None = an existing but EMPTY results file (accepted); a missing file is refused (tests below)
    (out / "results.jsonl").write_text("".join(json.dumps({**r, "seal": m["set_sha256"]}) + "\n"
                                               for r in (records or [])))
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
    assert "**1 / 2**" in md and "bbbbbb222222 (stt-empty)" in md
    canaries.prove_absent_once("cccccc333333", delivered_in=[json.dumps(VOICE)], outputs={"scorecard": md})  # unscored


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


# ── instrument files: the instrument's own shape, the summary shape, and nothing else ─────────────────────────────

REPO = Path(__file__).resolve().parents[3]


def _instrument_file():
    """A first-sound file in the instrument's OWN shape: the per-shape summary comes from its summarize()."""
    sys.path.insert(0, str(REPO / "scripts" / "perf"))
    import measure_first_sound as mfs
    rows = [{"cond": "now", "shape": "chat", "path": "brain", "first_audio_s": a, "first_sound_s": s}
            for a, s in ((2.0, 2.5), (3.0, 3.5), (4.0, 4.5))]
    summary = mfs.summarize(rows)
    return {"when": "2026-12-21T14:27:43", "conditions": {"now": {}}, "summary": summary, "rows": rows}, summary


def test_the_instruments_own_file_yields_its_medians(tmp_path):
    payload, summary = _instrument_file()
    md, card = _score(tmp_path, BASE, first=payload)
    got = card["first_sound"]["medians"]["now/chat"]
    assert got == {"n": summary["now/chat"]["brain_turns"],
                   "first_sound_s": summary["now/chat"]["median_s"]["first_sound_s"],
                   "first_audio_s": summary["now/chat"]["median_s"]["first_audio_s"]}
    assert got == {"n": 3, "first_sound_s": 3.5, "first_audio_s": 3.0}
    assert "| now/chat | 3 | 3.5 | 3.0 |" in md


def test_control_the_summary_shape_still_imports(tmp_path):
    md, card = _score(tmp_path, BASE, first={"measured_at": "2026-12-21T14:23", "medians": {
        "now/all": {"n": 32, "first_sound_s": 3.51, "first_audio_s": 2.697}}})
    assert card["first_sound"]["medians"]["now/all"]["n"] == 32 and "| now/all | 32 | 3.51 | 2.697 |" in md


def test_an_operator_condition_name_is_hashed_and_an_unknown_shape_dropped(tmp_path):
    md, card = _score(tmp_path, BASE, first={"measured_at": "2026-12-21T14:23", "medians": {
        "quillmere/chat": {"n": 3, "first_sound_s": 3.5, "first_audio_s": 3.0},
        "now/quillmere": {"n": 4, "first_sound_s": 3.5, "first_audio_s": 3.0}}})
    keys = list(card["first_sound"]["medians"])
    assert keys == [f"{runner._hashed('cond', 'quillmere')}/chat"] and "quillmere" not in md


@pytest.mark.parametrize("opt,payload", [
    ("--first-sound", {"results": [1, 2]}),
    ("--first-sound", {"summary": {"now/chat": {"p50": 3}}}),
    ("--first-sound", ["not", "a", "dict"]),
    ("--voice", {"clips": []}),
    ("--voice", {"clip_results": "none"}),
    ("--voice", [1, 2]),
])
def test_an_unknown_shape_is_refused_never_imported_as_empty(tmp_path, capsys, opt, payload):
    tmp_path.mkdir(parents=True, exist_ok=True)
    sealed = tmp_path / "s"
    sealed.mkdir()
    (sealed / "cases.json").write_text(json.dumps(CASES))
    man = tmp_path / "m.json"
    man.write_text(json.dumps(checks.build_manifest(CASES, "t")))
    f = tmp_path / "in.json"
    f.write_text(json.dumps(payload))
    (tmp_path / "none").mkdir()
    (tmp_path / "none" / "results.jsonl").write_text("")
    rc = runner.main(["score", "--sealed", str(sealed), "--manifest", str(man), "--runs", str(tmp_path / "none"),
                      opt, str(f), "--md", str(tmp_path / "c.md"), "--json", str(tmp_path / "c.json")])
    assert rc == runner.INPUT_REFUSED and not (tmp_path / "c.md").exists()
    err = capsys.readouterr().err
    assert codes.printed(err) == ["input_shape"]
    canaries.prove_absent_once(str(f), delivered_in=[str(f)], outputs={"stderr": err})          # the path given


@pytest.mark.parametrize("opt", ["--voice", "--first-sound"])
def test_a_missing_or_unreadable_instrument_file_is_refused(tmp_path, opt, capsys):
    tmp_path.mkdir(parents=True, exist_ok=True)
    sealed = tmp_path / "s"
    sealed.mkdir()
    (sealed / "cases.json").write_text(json.dumps(CASES))
    man = tmp_path / "m.json"
    man.write_text(json.dumps(checks.build_manifest(CASES, "t")))
    (tmp_path / "bad.json").write_text("{not json")
    (tmp_path / "none").mkdir()
    (tmp_path / "none" / "results.jsonl").write_text("")
    for f in (tmp_path / "missing.json", tmp_path / "bad.json"):
        rc = runner.main(["score", "--sealed", str(sealed), "--manifest", str(man), "--runs", str(tmp_path / "none"),
                          opt, str(f), "--md", str(tmp_path / "c.md"), "--json", str(tmp_path / "c.json")])
        assert rc == runner.INPUT_REFUSED and not (tmp_path / "c.md").exists()
        assert codes.printed(capsys.readouterr().err) == ["input_shape"]     # not runs_input_missing (also exit 2)


def test_control_a_real_shaped_voice_file_imports(tmp_path):
    md, card = _score(tmp_path, BASE, voice=VOICE)
    assert card["voice_replay"]["n"] == 2


# ── a missing --runs input is refused, never silently skipped ──────────────────────────────────────────────────────

def _runs_box(tmp_path):
    tmp_path.mkdir(parents=True, exist_ok=True)
    sealed = tmp_path / "s"
    sealed.mkdir()
    (sealed / "cases.json").write_text(json.dumps(CASES))
    man = tmp_path / "m.json"
    man.write_text(json.dumps(checks.build_manifest(CASES, "t")))
    return sealed, man


def _score_runs(tmp_path, sealed, man, runs):
    md, js = tmp_path / "c.md", tmp_path / "c.json"
    rc = runner.main(["score", "--sealed", str(sealed), "--manifest", str(man), "--runs", str(runs),
                      "--md", str(md), "--json", str(js)])
    return rc, md, js


@pytest.mark.parametrize("make", ["missing-dir", "dir-without-results"])
def test_a_missing_runs_input_is_refused_before_any_scorecard(tmp_path, capsys, make):
    sealed, man = _runs_box(tmp_path)
    runs = tmp_path / "Zorblatt-runs"
    if make == "dir-without-results":
        runs.mkdir()
    rc, md, js = _score_runs(tmp_path, sealed, man, runs)
    cap = capsys.readouterr()
    assert rc == runner.RUNS_MISSING == 2 and not md.exists() and not js.exists()
    assert runner.REASONS["runs_input_missing"] in cap.err and codes.printed(cap.err) == ["runs_input_missing"]
    for given in (str(runs), "zorblatt"):                              # the --runs path, and the word inside it
        canaries.prove_absent_once(given, delivered_in=[str(runs)], outputs={"stdout": cap.out, "stderr": cap.err})


def test_control_an_existing_empty_results_file_is_accepted(tmp_path):
    sealed, man = _runs_box(tmp_path)
    runs = tmp_path / "runs"
    runs.mkdir()
    (runs / "results.jsonl").write_text("")
    rc, md, js = _score_runs(tmp_path, sealed, man, runs)
    assert rc == 0 and md.exists() and json.loads(js.read_text())["labels"] == []


def test_a_voice_clip_kind_outside_the_clip_checks_vocabulary_reads_as_other(tmp_path):
    p = tmp_path / "voice.json"
    p.write_text(json.dumps({"created_at": "2026-12-21T14:23:00", "status": "fail", "clip_results": [
        {"clip_id": "ab12cd", "verdict": "FAIL", "result": "fail", "kind": "stt-empty"},
        {"clip_id": "ab12ce", "verdict": "FAIL", "result": "fail", "kind": "quillmere-said-hi"}]}))
    got = {r["id"]: r["kind"] for r in runner.import_voice(p)["failures"]}
    assert got == {"ab12cd": "stt-empty", "ab12ce": "other"}
