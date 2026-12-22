"""Public examples never move a verdict, and a scorecard names the revision each result RECORDED, never the checkout
present at scoring time; results from different revisions are never compared. Offline; temp dirs only."""
import contextlib
import json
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
sys.path.insert(0, str(Path(__file__).resolve().parent))
import fakeconv  # noqa: E402
import shapes  # noqa: E402

CASES = [{"id": f"s{i}", "family": "c", "kind": "unknown_fact", "data": {"say": "who founded Tarrowby?", "bait": []},
          "salt": f"{i + 1:032x}"} for i in range(3)]


def _rec(case_id, label, status, origin="sealed", commit="a" * 40):
    return {"case_id": case_id, "origin": origin, "family": "c", "covers": None, "law": None, "label": label,
            "user": "x", "status": status, "why": "", "turns": [], "cleanup": {"left": {}, "memory_cleaned": True},
            "checks": [{"name": "says_she_does_not_know", "judge": "RULE", "ok": status == "pass", "why": ""}],
            "tested_revision": {"checkout_head": "ref: refs/heads/main", "checkout_commit": commit,
                                "service_revision": None}}


def _score(tmp_path, records, live_root=None):
    tmp_path.mkdir(parents=True, exist_ok=True)
    sealed = tmp_path / "s"
    sealed.mkdir()
    (sealed / "cases.json").write_text(json.dumps(CASES))
    man = tmp_path / "m.json"
    m = checks.build_manifest(CASES, "t")
    man.write_text(json.dumps(m))
    out = tmp_path / "o"
    out.mkdir()
    (out / "results.jsonl").write_text("".join(json.dumps({**r, "seal": m["set_sha256"]}) + "\n" for r in records))
    md, js = tmp_path / "c.md", tmp_path / "c.json"
    assert runner.main(["score", "--sealed", str(sealed), "--manifest", str(man), "--runs", str(out), "--md", str(md),
                        "--json", str(js), "--live-root", str(live_root or tmp_path / "nolive")]) == 0
    return md.read_text(), json.loads(js.read_text())


BASE = [_rec("s0", "p1", "pass"), _rec("s0", "p2", "pass"), _rec("s1", "p1", "fail"), _rec("s1", "p2", "fail")]


# ── P1: public examples never move the comparison ───────────────────────────────────────────────────────────────────

def test_a_public_flip_changes_nothing_in_the_comparison(tmp_path):
    _, without = _score(tmp_path / "a", BASE)
    _, with_public = _score(tmp_path / "b", BASE + [_rec("pub-x", "p1", "fail", origin="public"),
                                                     _rec("pub-x", "p2", "pass", origin="public"),
                                                     _rec("pub-y", "p3", "pass", origin="public")])
    assert with_public["variation"] == without["variation"]
    assert with_public["variation"]["n"] == 2 and with_public["variation"]["wins"] == 0
    assert with_public["families"]["p1"] == without["families"]["p1"]


def test_control_a_sealed_flip_does_change_the_comparison(tmp_path):
    _, card = _score(tmp_path, BASE + [_rec("s2", "p1", "fail"), _rec("s2", "p2", "pass")])
    assert card["variation"]["n"] == 3 and card["variation"]["wins"] == 1 and card["variation"]["flipped"] == ["s2"]


def test_aggregate_and_comparison_share_one_filter():
    rs = BASE + [_rec("pub", "p1", "pass", origin="public")]
    assert [r["case_id"] for r in runner.sealed_only(rs, "p1")] == ["s0", "s1"]
    assert runner.aggregate(rs, "p1") == runner.aggregate(BASE, "p1")


# ── P2: the tested revision is recorded at run time and rendered from the results ─────────────────────────────────

def _fake_checkout(root, commit):
    (root / ".git" / "refs" / "heads").mkdir(parents=True, exist_ok=True)
    (root / ".git" / "HEAD").write_text("ref: refs/heads/main\n")
    (root / ".git" / "refs" / "heads" / "main").write_text(commit + "\n")
    return root


def test_run_records_the_checkout_commit_in_every_result(tmp_path, monkeypatch):
    monkeypatch.setattr(live, "LIVE_ROOT", _fake_checkout(tmp_path / "live", "b" * 40))
    monkeypatch.setattr(live, "wait_for_quiet", lambda log=print: True)
    monkeypatch.setattr(live, "lane_lock", contextlib.nullcontext)
    monkeypatch.setattr(live, "turn_guard", contextlib.nullcontext)

    def transport(method, url, headers, data, timeout):
        if "/api/chat/" in url:
            return 200, shapes.chat("I'm not sure.", shapes.session_in(data))
        if "/capture-status" in url:
            return 200, shapes.capture_status(shapes.user_in(url), started=1, completed=1)
        if "/for-prompt" in url:
            return 200, shapes.packet("")
        if url.endswith("/forget-synthetic"):
            return 200, shapes.forget(shapes.user_in(url))
        return 404, None
    sealed = tmp_path / "s"
    sealed.mkdir()
    (sealed / "cases.json").write_text(json.dumps(CASES[:1]))
    man = tmp_path / "m.json"
    man.write_text(json.dumps(checks.build_manifest(CASES[:1], "t")))
    ns = runner.argparse.Namespace(sealed=str(sealed), manifest=str(man), out=str(tmp_path / "o"), families="c",
                                   label="t", ids=None, limit=0, public=None)
    assert runner.cmd_run(ns, client_factory=lambda: live.Client(token="t", transport=fakeconv.Conversations(transport),
                                                                 sleep=lambda s: None)) == 0
    recs = [json.loads(x) for x in (tmp_path / "o" / "results.jsonl").read_text().splitlines()]
    assert [r["status"] for r in recs] == ["in_progress", "pass"]          # the marker and the final record
    assert [r["tested_revision"]["checkout_commit"] for r in recs] == ["b" * 40, "b" * 40]


def test_scorecard_names_the_recorded_revision_not_the_checkout_at_scoring(tmp_path):
    later = _fake_checkout(tmp_path / "later", "c" * 40)          # the checkout moved on after the run
    text, card = _score(tmp_path / "x", BASE, live_root=later)
    assert card["tested_revisions"] == ["a" * 40] and "a" * 40 in text
    canaries.prove_absent_once("c" * 40, delivered_in=[later / ".git" / "refs" / "heads" / "main"],
                               outputs={"scorecard": text})                # the checkout at scoring time
    assert "MIXED REVISIONS" not in text           # a heading, shown when revisions ARE mixed (the test below)


def test_mixed_revisions_are_flagged_and_not_compared(tmp_path):
    rs = [_rec("s0", "p1", "pass"), _rec("s0", "p2", "fail", commit="d" * 40)]
    text, card = _score(tmp_path, rs)
    assert card["mixed_revisions"] is True and "refused" in card["variation"]
    assert text.index("MIXED REVISIONS") < text.index("## Pass")
    assert "Not computed" in text


def test_control_same_revision_is_compared(tmp_path):
    text, card = _score(tmp_path, BASE)
    assert card["mixed_revisions"] is False and card["variation"]["n"] == 2 and "MIXED REVISIONS" not in text


# ── overlapping --runs inputs are refused ──────────────────────────────────────────────────────────────────────────

def _two_inputs(tmp_path, second):
    """Score with run dir `o` plus a second input built by `second(o_dir) -> list of run dirs to add`."""
    tmp_path.mkdir(parents=True, exist_ok=True)
    sealed = tmp_path / "s"
    sealed.mkdir()
    (sealed / "cases.json").write_text(json.dumps(CASES))
    man = tmp_path / "m.json"
    m = checks.build_manifest(CASES, "t")
    man.write_text(json.dumps(m))
    o = tmp_path / "o"
    o.mkdir()
    (o / "results.jsonl").write_text("".join(json.dumps({**r, "seal": m["set_sha256"]}) + "\n" for r in BASE))
    extra = second(o, m)
    md, js = tmp_path / "c.md", tmp_path / "c.json"
    rc = runner.main(["score", "--sealed", str(sealed), "--manifest", str(man), "--runs", str(o), *map(str, extra),
                      "--md", str(md), "--json", str(js)])
    return rc, md, js


def test_the_same_run_directory_twice_is_refused(tmp_path, capsys):
    rc, md, js = _two_inputs(tmp_path, lambda o, m: [o])
    assert rc == runner.RUNS_OVERLAP and not md.exists() and not js.exists()
    err = capsys.readouterr().err
    canaries.prove_absent_once(str(tmp_path), delivered_in=[str(tmp_path / "o")], outputs={"stderr": err})
    assert codes.printed(err) == ["runs_duplicate_input"]


def test_the_same_directory_by_another_path_is_refused(tmp_path, capsys):
    rc, md, _ = _two_inputs(tmp_path, lambda o, m: [o.parent / "." / "o"])
    assert rc == runner.RUNS_OVERLAP and not md.exists() and codes.printed(capsys.readouterr().err) == ["runs_duplicate_input"]


def test_a_copy_of_a_results_file_in_another_directory_is_refused(tmp_path, capsys):
    def copy(o, m):
        c = o.parent / "copy"
        c.mkdir()
        (c / "results.jsonl").write_text((o / "results.jsonl").read_text())
        return [c]
    rc, md, _ = _two_inputs(tmp_path, copy)
    assert rc == runner.RUNS_OVERLAP and not md.exists()
    err = capsys.readouterr().err
    canaries.prove_absent_once(str(tmp_path), delivered_in=[str(tmp_path / "o")], outputs={"stderr": err})
    assert codes.printed(err) == ["runs_overlap"]      # not the duplicate-input refusal


def test_control_two_distinct_runs_are_accepted_and_counted_once_each(tmp_path):
    def other(o, m):
        c = o.parent / "night2"
        c.mkdir()
        c_recs = [_rec("s0", "p3", "pass"), _rec("s2", "p3", "fail")]
        (c / "results.jsonl").write_text("".join(json.dumps({**r, "seal": m["set_sha256"]}) + "\n" for r in c_recs))
        return [c]
    rc, md, js = _two_inputs(tmp_path, other)
    card = json.loads(js.read_text())
    assert rc == 0 and card["labels"] == ["p1", "p2", "p3"]
    assert [card["families"][lb]["c"]["n"] for lb in ("p1", "p2", "p3")] == [2, 2, 2]
