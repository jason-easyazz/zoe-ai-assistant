"""No stored field reaches score's output unshaped. Every field the scorer reads back from a results file
(runner.normalise_record) or a run_totals file (runner.normalise_totals) goes through a fixed vocabulary or a shape
check before anything renders it (scorecard md and json, stdout, stderr). Proved by planting ONE canary in ONE field
at a time, in EVERY leaf and as an extra key of every object, of an old-format and a new-format file (a real fake-
service run's records plus a halted case, an end-of-run halt and an unrecorded note): each canary is delivered (it is
in the file scored) and absent from md, json, stdout and stderr. Control: the known kinds and codes render.
Offline; temp dirs only."""
import copy
import json
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import checks  # noqa: E402
import runner  # noqa: E402
sys.path.insert(0, str(Path(__file__).resolve().parent))
import canaries  # noqa: E402
from guards import each  # noqa: E402
from test_record_write import CASE, _run  # noqa: E402


def _paths(x, at=()):
    """Every leaf path of a JSON value, and every object's own path (for an extra key)."""
    if isinstance(x, dict):
        yield ("obj", at)
        for k, v in x.items():
            yield from _paths(v, at + (k,))
    elif isinstance(x, list):
        for i, v in enumerate(x):
            yield from _paths(v, at + (i,))
    else:
        yield ("leaf", at)


def _plant(doc, kind, path, canary):
    doc = copy.deepcopy(doc)
    node = doc
    for k in path[:-1] if kind == "leaf" else path:
        node = node[k]
    if kind == "leaf":
        node[path[-1]] = canary
    else:
        node[canary] = canary
    return doc


def _base(tmp_path, fmt):
    """(results records, totals records, seal) of one format."""
    base = tmp_path / "base"
    base.mkdir()
    assert _run(base) == 0
    seal = checks.build_manifest([CASE], "t")["set_sha256"]
    res = [json.loads(x) for x in (base / "o" / "results.jsonl").read_text().splitlines()]
    tot = [json.loads(x) for x in (base / "o" / "run_totals.jsonl").read_text().splitlines()]
    final = [r for r in res if r["status"] != "in_progress"][0]
    halted = {**copy.deepcopy(final), "status": "fail", "halt": True, "exit_code": 4, "reason": "tripwire_halt",
              "checks": [{**c, "ok": False} for c in final["checks"]],
              "user": "demo_ztest_0000000b",
              "trace": {"sequence": ["forget", "ask (new session)"], "first_reply_class": "refused", "turns": 2},
              "cleanup": {**final["cleanup"], "halt_reason": "household_write_by_state",
                          "chat_left": {"sessions": 1, "messages_up_to": 2}, "household_new": ["row"],
                          "residue": {"users_rows": 0}}}
    tot[0]["end_cleanup"] = [{"n": 1, "reason": "tripwire_halt", "exit": 4, "stop": None}]
    tot[0]["unrecorded"] = [{"record": "case_result", "error": "OSError", "code": "record_not_written",
                             "status": "fail", "reason": "tripwire_halt", "halt": True, "exit": 4,
                             "cleanup_halt_reason": None}]
    tot[0]["halt_reason"] = "unjudgeable_reply"
    if fmt == "new":
        return res + [halted], tot, seal
    old = {k: v for k, v in final.items() if k not in ("kind", "covers", "law", "tested_revision", "requests")}
    old["why"] = "free text of an older file"
    old["cleanup"] = {"left": final["cleanup"].get("left", {}), "memory_cleaned": True, "why": "older cleanup text"}
    old_tot = {"finished": tot[0]["finished"], "requests": tot[0]["requests"], "end_cleanup": tot[0]["end_cleanup"]}
    return [old, {**old, "user": "demo_ztest_0000000c", "status": "fail", "halt": True, "reason": "tripwire_halt"}], \
        [old_tot], seal


def _score(d: Path, res, tot):
    (d / "o").mkdir(parents=True)
    (d / "s").mkdir()
    (d / "s" / "cases.json").write_text(json.dumps([CASE]))
    (d / "m.json").write_text(json.dumps(checks.build_manifest([CASE], "t")))
    (d / "o" / "results.jsonl").write_text("".join(json.dumps(r) + "\n" for r in res))
    (d / "o" / "run_totals.jsonl").write_text("".join(json.dumps(t) + "\n" for t in tot))
    md, js = d / "c.md", d / "c.json"
    rc = runner.main(["score", "--sealed", str(d / "s"), "--manifest", str(d / "m.json"), "--runs", str(d / "o"),
                      "--md", str(md), "--json", str(js), "--live-root", str(d / "nolive")])
    return rc, md, js


@pytest.mark.parametrize("fmt", ["old", "new"])
def test_a_canary_in_any_stored_field_reaches_no_output(tmp_path, capsys, fmt):
    res, tot, _seal = _base(tmp_path, fmt)
    capsys.readouterr()
    targets = [("results", i, k, p) for i, r in enumerate(res) for k, p in _paths(r)] + \
              [("totals", i, k, p) for i, t in enumerate(tot) for k, p in _paths(t)]
    each(targets, at_least=60, what="planted fields")
    leaks, crashes = [], []
    for n, ((which, i, kind, path), fits) in enumerate((t, f) for t in targets for f in ("letters", True, False)):
        led = canaries.Ledger()
        c = led.new(f"{which}{n}")
        if fits == "letters":                                         # fits the [a-z_] shapes (check names, keys)
            led.channel.pop(c)
            c = c.translate(str.maketrans("0123456789", "ghijklmnop"))
            led.channel[c] = f"{which}{n} letters"
        value = c if fits else c + " Said Hi, Quillmere!"          # fits every id / label shape, or fits none
        r2, t2 = list(res), list(tot)
        if which == "results":
            r2[i] = _plant(res[i], kind, path, value)
        else:
            t2[i] = _plant(tot[i], kind, path, value)
        d = tmp_path / f"p{n}"
        try:
            rc, md, js = _score(d, r2, t2)
        except Exception as exc:  # noqa: BLE001 - a crash on a planted value is a finding too, named below
            crashes.append((which, kind, path, type(exc).__name__))
            capsys.readouterr()
            continue
        io = capsys.readouterr()
        led.scan(d / "o" / "results.jsonl", d / "o" / "run_totals.jsonl")
        try:
            led.prove_absent({"stdout": io.out, "stderr": io.err, "md": md if md.exists() else "",
                              "json": js if js.exists() else ""})
        except AssertionError:
            if not (fits and (which, kind, path[-1:]) in SHAPE_ONLY):
                leaks.append((which, kind, path, fits))
    assert leaks == [] and crashes == [], (leaks[:20], crashes[:20])


#: the ONE stored field guarded by a shape, not a vocabulary: the operator's own pass label (`[a-z0-9-]{1,32}`, else
#: hashed). A value that fits the shape renders as itself by design; pinned below
SHAPE_ONLY = {("results", "leaf", ("label",))}


def test_a_label_that_fits_the_shape_renders_and_one_that_does_not_is_hashed(tmp_path, capsys):
    res, tot, _seal = _base(tmp_path, "new")
    _rc, md, _js = _score(tmp_path / "a", [{**r, "label": "pass-2"} for r in res], tot)
    assert "pass-2" in md.read_text()
    _rc, md, _js = _score(tmp_path / "b", [{**r, "label": "Pass Two!"} for r in res], tot)
    assert "Pass Two" not in md.read_text() and "label-" in md.read_text()


def test_control_the_known_kinds_and_codes_render(tmp_path, capsys):
    res, tot, _seal = _base(tmp_path, "new")
    rc, md, js = _score(tmp_path / "c", res, tot)
    card = json.loads(js.read_text())
    ids = {h["id"]: h["code"] for h in card["household_halts"]}
    assert ids["run 1, unrecorded case_result"] == "tripwire_halt"
    assert ids["run 1, end-of-run id 1"] == "tripwire_halt" and ids["run 1"] == "unjudgeable_reply"
    assert runner.REASONS["tripwire_halt"] in md.read_text()


def test_an_unknown_record_kind_renders_as_other(tmp_path, capsys):
    res, tot, _seal = _base(tmp_path, "new")
    tot[0]["unrecorded"][0]["record"] = "Tarrowby said hello"
    _rc, _md, js = _score(tmp_path / "c", res, tot)
    ids = [h["id"] for h in json.loads(js.read_text())["household_halts"]]
    assert "run 1, unrecorded other" in ids and not any("Tarrowby" in x for x in ids)
