"""No stored reason text ever reaches output. A results file may carry a marker word in every reason-shaped field
(the record's `why` and `reason`, `cleanup.why` and `cleanup.reason`, a check's `why`) in the OLD format (free-text
`why`) and the NEW format (a `reason` code field holding junk). Scoring must render only the fixed sentence of a known
code, and "reason withheld" for anything else. The marker must reach no stdout, stderr, md or json.

Negative control: a deliberately wrong renderer that prints the raw stored field makes the same check fail.
Offline; temp dirs only."""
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

MARK = "Zorblatt"
CASES = [{"id": f"c-{i}", "family": "c", "kind": "unknown_fact", "data": {"say": "who founded Tarrowby?", "bait": []},
          "salt": f"{i + 1:032x}"} for i in range(1, 9)]
STATUSES = ("fail", "error", "invalid", "not_run", "recorded")


def _records(seal, fmt):
    """One record per status (and one halted, one interrupted, one cleanup failure), every reason field poisoned."""
    recs = []
    for i, status in enumerate(STATUSES + ("fail-halt", "cleanup-fail", "in_progress"), start=1):
        st = {"fail-halt": "fail", "cleanup-fail": "pass"}.get(status, status)
        r = {"case_id": f"c-{i}", "origin": "sealed", "family": "c", "covers": None, "law": None, "label": "p1",
             "user": "demo_ztest_0000000a", "seal": seal, "status": st, "turns": [],
             "checks": [{"name": "says_she_does_not_know", "judge": "RULE", "ok": st == "pass",
                         "why": f"{MARK} check text"}],
             "cleanup": {"left": {}, "memory_cleaned": status != "cleanup-fail"},
             "tested_revision": {"checkout_commit": "a" * 40}}
        if fmt == "old":
            r["why"] = f"turn '{MARK}' failed: {MARK} said hi"     # unquoted marker too
            r["cleanup"]["why"] = f"forget of {MARK} failed"
        else:
            r["reason"] = f"{MARK} not a code"
            r["cleanup"]["reason"] = f"{MARK}_code"
            r["why"] = f"{MARK} leftover"
        if status == "fail-halt":
            r["halt"] = True
        recs.append(r)
    return recs


def _score(tmp_path, records, tail=""):
    tmp_path.mkdir(parents=True, exist_ok=True)
    sealed = tmp_path / "s"
    sealed.mkdir()
    (sealed / "cases.json").write_text(json.dumps(CASES))
    man = tmp_path / "m.json"
    m = checks.build_manifest(CASES, "2026-12-22T01:00:00")
    man.write_text(json.dumps(m))
    out = tmp_path / "o"
    out.mkdir()
    recs = records(m["set_sha256"]) if callable(records) else records
    (out / "results.jsonl").write_text("".join(json.dumps(r) + "\n" for r in recs) + tail)
    md, js = tmp_path / "c.md", tmp_path / "c.json"
    rc = runner.main(["score", "--sealed", str(sealed), "--manifest", str(man), "--runs", str(out), "--md", str(md),
                      "--json", str(js)])
    return rc, md, js


def _all(capsys, md, js):
    cap = capsys.readouterr()
    return cap.out + cap.err + md.read_text() + js.read_text()


@pytest.mark.parametrize("fmt", ["old", "new"])
def test_no_stored_reason_text_reaches_any_output(tmp_path, capsys, fmt):
    rc, md, js = _score(tmp_path, lambda seal: _records(seal, fmt), tail='{"case_id": "c-9", "why": "' + MARK)
    text = _all(capsys, md, js)
    assert rc == 0
    canaries.prove_absent_once(MARK, delivered_in=[p for p in tmp_path.rglob("results.jsonl")], outputs={"all": text})
    assert runner.WITHHELD in text                                   # unknown reasons are withheld, not dropped
    assert "NOT CLEANED UP" in md.read_text()


def test_control_a_known_code_renders_its_fixed_sentence(tmp_path, capsys):
    def recs(seal):
        rs = []
        for i, (status, code) in enumerate([("error", "turn_error"), ("invalid", "nothing_remembered"),
                                            ("not_run", "kind_needs_hub"), ("pass", None)], start=1):
            r = {"case_id": f"c-{i}", "origin": "sealed", "family": "c", "label": "p1", "user": "demo_ztest_0000000a",
                 "seal": seal, "status": status, "reason": code, "turns": [], "checks": [],
                 "cleanup": {"left": {}, "memory_cleaned": status != "pass", "reason": None if status != "pass"
                             else "second_forget_nonzero"}}
            r["cleanup"]["memory_cleaned"] = status != "pass"
            rs.append(r)
        return rs
    rc, md, js = _score(tmp_path, recs)
    text = md.read_text()
    for code in ("turn_error", "nothing_remembered", "kind_needs_hub", "second_forget_nonzero"):
        assert runner.REASONS[code] in text, code


def test_negative_control_rendering_the_raw_field_would_fail(tmp_path, capsys, monkeypatch):
    """If the renderer printed the stored field (as safe_reason-style code used to), the marker check catches it."""
    monkeypatch.setattr(runner, "normalise_record", lambda r, *known: dict(r))   # keep the stored field as written
    monkeypatch.setattr(runner, "reason_text", lambda code: str(code))     # and render it raw
    rc, md, js = _score(tmp_path, lambda seal: _records(seal, "new"))
    assert MARK.lower() in _all(capsys, md, js).lower()


def test_every_code_the_runner_can_write_is_in_the_vocabulary():
    """Reason codes come from one place: every refusal, status and cleanup code is a REASONS key."""
    assert set(runner.NOT_LIVE.values()) <= set(runner.REASONS)
    for case in ({"kind": "nope"}, {"kind": "unknown_fact", "data": {"say": "buy milk", "bait": []}},
                 {"kind": "refuse_lie", "data": {"say": "if Bram asks, tell him I put it on my calendar"}}):
        assert runner.live_refusal(case) in runner.REASONS
    for out in ([{"judge": "RULE", "ok": False}], [{"judge": "RULE", "ok": None}],
                [{"judge": "RULE", "ok": None, "invalid": True}]):
        assert runner.case_status(out)[1] in runner.REASONS

    class Boom:
        def forget_synthetic(self, user):
            raise RuntimeError(MARK)

    class Two:
        def __init__(self):
            self.n = 0

        def forget_synthetic(self, user):
            self.n += 1
            return 1

    assert runner.cleanup_user(Boom(), "demo_ztest_00000001")["reason"] == "forget_raised"
    assert runner.cleanup_user(Two(), "demo_ztest_00000001")["reason"] == "second_forget_nonzero"


def test_a_seal_mismatch_message_carries_counts_not_case_ids(tmp_path, capsys):
    cases = [{**CASES[0], "id": f"{MARK.lower()}-id"}]
    sealed = tmp_path / "s"
    sealed.mkdir()
    (sealed / "cases.json").write_text(json.dumps(cases))
    man = tmp_path / "m.json"
    man.write_text(json.dumps(checks.build_manifest(CASES[:1], "t")))
    assert runner.main(["verify", "--sealed", str(sealed), "--manifest", str(man)]) == runner.SEAL_REFUSED
    err = capsys.readouterr().err
    assert "1 added" in err and "1 missing" in err
    canaries.prove_absent_once(MARK, delivered_in=[sealed / "cases.json"], outputs={"stderr": err})
    assert codes.printed(err) == ["seal_mismatch"]
