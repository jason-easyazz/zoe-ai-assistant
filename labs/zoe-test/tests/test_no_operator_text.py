"""No option or environment value of the runner or scorer reaches stdout, stderr, a log or a scorecard (md or json) as
text. Every option is driven through the real CLI (runner.main) with a marker in its value; the marker must appear
nowhere. Control: the fixed sentence for each --paused-for choice does appear. Offline; temp dirs only."""
import json
import urllib.request
import os
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import checks  # noqa: E402
import live  # noqa: E402
import runner  # noqa: E402
sys.path.insert(0, str(Path(__file__).resolve().parent))
import codes  # noqa: E402
import canaries  # noqa: E402

MARK = "Zorblatt"


@pytest.fixture
def box(tmp_path, monkeypatch):
    """A sealed set, a manifest, one results dir with a pass, and instrument files whose NAMES and free text carry the
    marker. A `run` that gets past the parser builds the real client (the gate is open): the service is made
    unreachable here, so its preflight refuses (exit 6) and nothing is sent anywhere."""
    def unreachable(*_a, **_k):
        raise OSError("connection refused")
    monkeypatch.setattr(urllib.request, "urlopen", unreachable)
    monkeypatch.setattr(live, "_token", lambda: "t")
    cases = [{"id": "c-1", "family": "c", "kind": "unknown_fact", "data": {"say": "who founded Tarrowby?", "bait": []},
              "salt": "11" * 16}]
    sealed = tmp_path / "sealed"
    sealed.mkdir()
    (sealed / "cases.json").write_text(json.dumps(cases))
    man = tmp_path / "manifest.json"
    m = checks.build_manifest(cases, "2026-12-22T01:00:00")
    man.write_text(json.dumps(m))
    runs = tmp_path / "runs"
    runs.mkdir()
    rec = {"case_id": "c-1", "origin": "sealed", "family": "c", "covers": None, "law": None, "label": "p1",
           "user": "x", "seal": m["set_sha256"], "status": "pass", "why": "", "turns": [],
           "checks": [{"name": "says_she_does_not_know", "judge": "RULE", "ok": True, "why": ""}],
           "cleanup": {"left": {}, "memory_cleaned": True}}
    (runs / "results.jsonl").write_text(json.dumps(rec) + "\n")
    voice = tmp_path / f"{MARK}-voice.json"
    voice.write_text(json.dumps({"created_at": f"{MARK} time", "status": f"{MARK} status",
                                 "revision": {"commit": MARK}, "clip_results": [
                                     {"clip_id": MARK, "verdict": "OK", "result": "pass"},
                                     {"clip_id": "abcdef12", "verdict": MARK, "result": MARK}]}))
    first = tmp_path / f"{MARK}-first.json"
    first.write_text(json.dumps({"measured_at": MARK, "scope": f"{MARK} scope",
                                 "medians": {f"{MARK}/x": {"n": 3}, "now/all": {"n": 4, "first_sound_s": MARK}}}))
    return {"tmp": tmp_path, "sealed": sealed, "man": man, "runs": runs, "voice": voice, "first": first}


def _score_args(b, **over):
    t = b["tmp"]
    args = {"--sealed": str(b["sealed"]), "--manifest": str(b["man"]), "--runs": [str(b["runs"])],
            "--md": str(t / "out" / "c.md"), "--json": str(t / "out" / "c.json"), "--live-root": str(t / "nolive")}
    args.update(over)
    argv = ["score"]
    for k, v in args.items():
        argv += [k, *v] if isinstance(v, list) else [k, v]
    return argv


def _everything(capsys, b):
    cap = capsys.readouterr()
    text = cap.out + cap.err
    for f in (b["tmp"] / "out").glob("*") if (b["tmp"] / "out").exists() else []:
        text += f.read_text()
    for f in b["tmp"].rglob("*.md"):
        text += f.read_text()
    return text


def _score_cases(b):
    t = b["tmp"]
    return {
        "score --runs": _score_args(b, **{"--runs": [str(b["runs"]), str(t / MARK)]}),
        "score --voice": _score_args(b, **{"--voice": str(b["voice"])}),
        "score --first-sound": _score_args(b, **{"--first-sound": str(b["first"])}),
        "score --md / --json": _score_args(b, **{"--md": str(t / "out" / f"{MARK}.md"),
                                                 "--json": str(t / "out" / f"{MARK}.json")}),
        "score --live-root": _score_args(b, **{"--live-root": str(t / MARK)}),
        "score --flags-not-read": _score_args(b, **{"--flags-not-read": [MARK]}),
        "score --paused-for": _score_args(b, **{"--paused-for": MARK}),
        "score --sealed": _score_args(b, **{"--sealed": str(t / MARK)}),
        "score --manifest": _score_args(b, **{"--manifest": str(t / f"{MARK}.json")}),
    }


def _run_cases(b):
    t, s, m = b["tmp"], str(b["sealed"]), str(b["man"])
    base = ["run", "--sealed", s, "--manifest", m]
    return {
        "run --label": base + ["--out", str(t / "r1"), "--label", MARK],
        "run --ids": base + ["--out", str(t / "r2"), "--ids", MARK],
        "run --families": base + ["--out", str(t / "r3"), "--families", MARK],
        "run --limit": base + ["--out", str(t / "r4"), "--limit", MARK],
        "run --out": base + ["--out", str(t / MARK)],
        "run --public (missing)": base + ["--out", str(t / "r5"), "--public", str(t / MARK)],
        "run --sealed": ["run", "--sealed", str(t / MARK), "--manifest", m, "--out", str(t / "r6")],
        "verify --sealed": ["verify", "--sealed", str(t / MARK), "--manifest", m],
        "check-sealed --manifest": ["--check-sealed", "--sealed", s, "--manifest", str(t / f"{MARK}.json")],
        "seal --manifest": ["seal", "--sealed", s, "--manifest", str(t / "seal-out" / f"{MARK}.json")],
    }




@pytest.mark.parametrize("name", ["score --runs", "score --voice", "score --first-sound", "score --md / --json",
                                  "score --live-root", "score --flags-not-read", "score --paused-for",
                                  "score --sealed", "score --manifest"])
def test_score_option_values_reach_no_output(box, capsys, name):
    argv = _score_cases(box)[name]
    try:
        runner.main(argv)
    except SystemExit:
        pass                                         # argparse refused the value: its message must not echo it
    canaries.prove_absent_once(MARK, delivered_in=[" ".join(argv)], outputs={"stdout+stderr+files": _everything(capsys, box)})


@pytest.mark.parametrize("name", ["run --label", "run --ids", "run --families", "run --limit", "run --out",
                                  "run --public (missing)", "run --sealed", "verify --sealed",
                                  "check-sealed --manifest", "seal --manifest"])
def test_run_and_other_option_values_reach_no_output(box, capsys, name):
    argv = _run_cases(box)[name]
    try:
        runner.main(argv)
    except SystemExit:
        pass
    except OSError:
        pass                                         # e.g. seal into a missing dir: a crash prints nothing of ours
    canaries.prove_absent_once(MARK, delivered_in=[" ".join(argv)], outputs={"stdout+stderr+files": _everything(capsys, box)})


@pytest.mark.parametrize("choice", sorted(runner.PAUSED_FOR))
def test_control_each_paused_for_choice_prints_its_fixed_sentence(box, capsys, choice):
    assert runner.main(_score_args(box, **{"--paused-for": choice})) == 0
    md = (box["tmp"] / "out" / "c.md").read_text()
    assert runner.PAUSED_FOR[choice] in md


def test_control_valid_labels_and_flag_names_do_appear(box, capsys):
    assert runner.main(_score_args(box, **{"--flags-not-read": ["ZOE_EXAMPLE_FLAG"]})) == 0
    md = (box["tmp"] / "out" / "c.md").read_text()
    assert "ZOE_EXAMPLE_FLAG" in md and "`p1`" in md


def test_a_stored_free_text_label_is_never_printed(box, capsys):
    rec = json.loads((box["runs"] / "results.jsonl").read_text())
    rec["label"] = f"{MARK} night"
    (box["runs"] / "results.jsonl").write_text(json.dumps(rec) + "\n")
    assert runner.main(_score_args(box)) == 0
    canaries.prove_absent_once(MARK, delivered_in=[box["runs"] / "results.jsonl"],
                               outputs={"stdout+stderr+files": _everything(capsys, box)})


@pytest.mark.parametrize("raw,want", [(MARK, 1200), ("", 1200), ("-5", 1200), ("900", 900)])
def test_min_mem_env_is_parsed_never_echoed(monkeypatch, capsys, raw, want):
    monkeypatch.setenv("ZTEST_MIN_MEM_MB", raw)
    assert live._min_mem_mb() == want
    if raw == MARK:
        io = capsys.readouterr()
        canaries.prove_absent_once(MARK, delivered_in=[raw], outputs={"stdout": io.out, "stderr": io.err})


def test_the_free_text_pause_note_option_is_gone():
    with pytest.raises(SystemExit):
        runner.main(["score", "--sealed", "x", "--runs", "x", "--md", "x", "--json", "x", "--pause-note", "anything"])


@pytest.mark.parametrize("opt,value", [("--label", MARK), ("--label", "pass 1"), ("--families", MARK),
                                       ("--ids", MARK), ("--limit", MARK)])
def test_free_text_run_options_are_refused_before_anything_runs(box, capsys, opt, value):
    """A label is printed and stored by design, so a label (and the other run selectors) must have a safe shape; any
    other value is refused by the parser, whose message does not repeat it."""
    argv = ["run", "--sealed", str(box["sealed"]), "--manifest", str(box["man"]), "--out", str(box["tmp"] / "r"), opt,
            value]
    with pytest.raises(SystemExit) as e:
        runner.main(argv)
    assert e.value.code == 2
    canaries.prove_absent_once(value, delivered_in=[" ".join(argv)], outputs={"stdout+stderr+files": _everything(capsys, box)})
    assert not (box["tmp"] / "r").exists()


def test_control_a_safe_label_is_accepted(box, capsys):
    # accepted by the parser (no input refusal); the run then stops at the preflight: the service is unreachable here,
    # so the create step refuses and the end-of-run cleanup cannot be proved (exit 5 outranks the refusal)
    assert runner.main(["run", "--sealed", str(box["sealed"]), "--manifest", str(box["man"]), "--out",
                        str(box["tmp"] / "r"), "--label", "pass-2"]) == runner.CLEANUP_FAILED
    assert codes.printed(capsys.readouterr().err) == ["preflight_create_failed"]
