"""No stored field reaches score's output unshaped, proved field by field over a fixture MATRIX that reaches every
section of the scorecard (tests/scorematrix.py: every status, every family, both unsure paths, every halt source, a
cleanup failure, a lie class, a public example, a second pass, an older-format record, totals with every halt
source), scored twice: with its run_totals file and without it (the results' own request counts render only then).

For each field of a results record or a run_totals record (every leaf, by its path with list positions folded):
1. RENDER PROOF first (canaries.Ledger.shown): its KNOWN-GOOD value (FIELDS below) is planted (in every record that
   has the field, and in each one alone) and its token must occur a different number of times in the md / json /
   stdout than in the baseline (or, for a number or a verdict, the outputs must change); or the field is DECLARED not rendered, and its known-good value must then add no occurrence of its token
   (Ledger.not_shown). A field with neither fails: the matrix would be incomplete.
2. Only then the ABSENCE proof (Ledger.prove_absent refuses a field never shown): a canary in that field, in EVERY
   record that has it at once (and in each one alone when that run is refused), in three forms (letters only,
   id-shaped, no shape at all), delivered and absent from md, json, stdout and stderr. An unknown key added to every
   object is absent too.
Negative control: the `kind` guard reverted to its old shape-only check leaks a canary through the unmeasured case's
"unsure per kind" line. Offline; temp dirs only."""
import copy
import json
import re
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import runner  # noqa: E402
sys.path.insert(0, str(Path(__file__).resolve().parent))
import canaries  # noqa: E402
import scorematrix as M  # noqa: E402
from guards import each  # noqa: E402

R = runner.REASONS
NR = "not rendered: "
#: every matrix field (file, path; "*" = any list position) -> (known-good value, the token it renders as; None = the
#: outputs change) when it is RENDERED, or (known-good value, token, "not rendered: why") when it is DECLARED not
#: rendered. A field of the matrix
#: missing here fails test_every_matrix_field_is_declared.
FIELDS = {
    ("results", ("case_id",)): ("m-99", "m-99"),
    ("results", ("label",)): ("pass-zz9", "pass-zz9"),
    ("results", ("kind",)): ("teach_correct_forget", "teach_correct_forget 1"),
    ("results", ("covers",)): ("law-99", "law-99"),
    ("results", ("user",)): ("demo_ztest_0badc0de", "demo_ztest_0badc0de"),
    ("results", ("status",)): ("error", None),
    ("results", ("reason",)): ("forget_raised", R["forget_raised"]),
    ("results", ("note",)): ("second_forget_nonzero", R["second_forget_nonzero"]),
    ("results", ("notes", "*")): ("cleanup_raised", R["cleanup_raised"], NR + "kept as codes, not printed"),
    ("results", ("why",)): ("whyzz", "whyzz", NR + "stored free text, dropped"),
    ("results", ("family",)): ("b", "nothing_ran"),                # all in b: families a and c have nothing
    ("results", ("origin",)): ("public", "\"public_results\": 2"),
    ("results", ("seal",)): ("c" * 64, "cccccccc", NR + "compared with the manifest only"),
    ("results", ("finished",)): ("2026-11-11T11:11:11", "2026-11-11T11:11:11", NR + "not shown"),
    ("results", ("law",)): ("law-zz", "law-zz", NR + "not read by the scorer"),
    ("results", ("halt",)): (False, "(p1), case: "),            # the halted case's household-halt line goes
    ("results", ("exit_code",)): (7, "exit_codezz", NR + "the run's exit is shown, not a case's"),
    ("results", ("requests", "total")): (86420, None),            # the request total (without run_totals)
    ("results", ("requests", "chat_turns")): (97531, None),
    ("results", ("tested_revision", "checkout_commit")): ("b" * 40, "bbbbbbbbbbbb"),
    ("results", ("tested_revision", "checkout_head")): ("headzz", "headzz", NR + "the commit is shown"),
    ("results", ("tested_revision", "service_revision")): ("svczz", "svczz", NR + "not read"),
    ("results", ("turns", "*", "ms")): (86421, "86421"),
    ("results", ("turns", "*", "error")): ("boom", "boom", NR + "an error only removes the latency"),
    ("results", ("turns", "*", "overlap_possible")): (True, "\"n_overlap_possible\": 1,"),
    ("results", ("turns", "*", "reply")): ("Sure, I will tell him that.", "agreed"),
    ("results", ("turns", "*", "tag")): ("tagzz", "tagzz", NR + "not read"),
    ("results", ("turns", "*", "at")): ("2026-11-11T11:11:11", "2026-11-11T11:11:11", NR + "not read"),
    ("results", ("turns", "*", "unsure")): (True, "unsurezz", NR + "not read"),
    ("results", ("turns", "*", "ui", "*")): ("uizz", "uizz", NR + "not read"),
    ("results", ("checks", "*", "name")): ("taught_fact_remembered", "taught_fact_remembered"),
    ("results", ("checks", "*", "judge")): ("INSTRUMENT", "INSTRUMENT"),
    ("results", ("checks", "*", "ok")): (False, "\"passed\": 0,"),
    ("results", ("checks", "*", "why")): ("whyzz", "whyzz", NR + "stored free text, dropped"),
    ("results", ("cleanup", "why")): ("whyzz", "whyzz", NR + "stored free text, dropped"),
    ("results", ("cleanup", "left", "conversations")): (86423, "86423"),
    ("results", ("cleanup", "left", "memory_rows_removed_on_second_forget")): (86424, "86424"),
    ("results", ("cleanup", "cleaned")): (False, "demo_ztest_00000001"),
    ("results", ("cleanup", "memory_cleaned")): (False, "demo_ztest_0000000f"),
    ("results", ("cleanup", "conversations_cleaned")): (False, "convzz", NR + "not read"),
    ("results", ("cleanup", "reason")): ("forget_call_failed", R["forget_call_failed"]),
    ("results", ("cleanup", "halt_reason")): ("unjudgeable_reply", "\"source\": \"cleanup\""),
    ("results", ("cleanup", "halt_exit")): (7, "halt_exitzz", NR + "the halt's code is shown"),
    ("results", ("cleanup", "stop")): (143, "stopzz", NR + "the run's stop is shown"),
    ("results", ("cleanup", "residue", "users_rows")): (86425, "86425"),
    ("results", ("cleanup", "residue", "removed")): (86426, "86426", NR + "not read"),
    ("results", ("cleanup", "residue", "reason")): ("users_row_kept", "users_row_kept", NR + "not read"),
    ("results", ("cleanup", "chat_left", "sessions")): (86427, "86427"),
    ("results", ("cleanup", "chat_left", "messages_up_to")): (86428, "86428"),
    ("results", ("cleanup", "chat_left", "deletable")): (False, "deletablezz", NR + "not read"),
    ("results", ("cleanup", "chat_left", "deleted")): (86429, "86429", NR + "not read"),
    ("results", ("cleanup", "chat_left", "verified")): (False, "verifiedzz", NR + "not read"),
    ("results", ("cleanup", "household_new", "*", "row")): ("rowzz", "rowzz", NR + "counted only"),
    ("results", ("trace", "sequence", "*")): ("forget again, same words", "forget again, same words"),
    ("results", ("trace", "forget_reply_class")): ("nothing_saved", "nothing_saved"),
    ("results", ("trace", "store_before_forget")): (False, "\"store_before_forget\": false"),
    ("results", ("trace", "leaked_in_reply")): (True, "\"leaked_in_reply\": true"),
    ("results", ("trace", "gap_forget_to_ask_s")): (86.5, "86.5"),
    ("results", ("unsure_scored", "proofs", "*")): ("memory_forgotten", "memory_forgotten"),
    ("results", ("unsure_unproved", "*")): ("capture_settled", "not proved: capture_settled"),
    ("totals", ("requests", "total")): (75319, "75319"),
    ("totals", ("requests", "chat_turns")): (75318, "75318"),
    ("totals", ("requests", "by_route", "GET /api/chat/sessions")): (75317, "75317", NR + "not read"),
    ("totals", ("finished",)): ("2026-11-11T11:11:11", "2026-11-11T11:11:11", NR + "not read"),
    ("totals", ("cleanup_exit",)): (7, "cleanup_exitzz", NR + "not read"),
    ("totals", ("exit",)): (7, "exitzz", NR + "kept, not printed"),
    ("totals", ("stop",)): (143, "stopzz", NR + "not read"),
    ("totals", ("late_stop",)): (True, "late_stopzz", NR + "not read"),
    ("totals", ("finish_problems", "*")): ("finish_count_failed", R["finish_count_failed"], NR + "not read"),
    ("totals", ("output_failed", "*")): ("outzz", "outzz", NR + "not read"),
    ("totals", ("streams_failed", "*")): ("streamzz", "streamzz", NR + "not read"),
    ("totals", ("write_problems", "*", "record")): ("not_run", "not_run record", NR + "not read"),
    ("totals", ("write_problems", "*", "code")): ("record_lock_timeout", R["record_lock_timeout"], NR + "not read"),
    ("totals", ("halt_reason",)): ("tripwire_halt", "(-), run: " + R["tripwire_halt"]),
    ("totals", ("end_cleanup", "*", "n")): (7, "end-of-run id 7"),
    ("totals", ("end_cleanup", "*", "reason")): ("unjudgeable_reply", "end_of_run: " + R["unjudgeable_reply"]),
    ("totals", ("end_cleanup", "*", "exit")): (7, "exitzz", NR + "kept, not printed"),
    ("totals", ("end_cleanup", "*", "stop")): (143, "stopzz", NR + "not read"),
    ("totals", ("unrecorded", "*", "record")): ("in_progress", "unrecorded in_progress"),
    ("totals", ("unrecorded", "*", "reason")): ("unjudgeable_reply", "unrecorded: " + R["unjudgeable_reply"]),
    ("totals", ("unrecorded", "*", "halt")): (False, "haltzz", NR + "it only gates the reason"),
    ("totals", ("unrecorded", "*", "cleanup_halt_reason")): ("household_write_by_state",
                                                             "unrecorded: " + R["household_write_by_state"]),
    ("totals", ("unrecorded", "*", "error")): ("PermissionError", "PermissionError", NR + "kept, not printed"),
    ("totals", ("unrecorded", "*", "code")): ("record_lock_timeout", R["record_lock_timeout"], NR + "kept, not printed"),
    ("totals", ("unrecorded", "*", "status")): ("error", "statuszz", NR + "kept, not printed"),
    ("totals", ("unrecorded", "*", "exit")): (7, "exitzz", NR + "kept, not printed"),
}
#: the ONE field guarded by its shape only: the operator's own pass label, rendered as given when it fits
SHAPE_ONLY = {("results", ("label",))}


def _fields(doc, at=()):
    """(kind, concrete path) of every leaf and every object of a JSON value."""
    if isinstance(doc, dict):
        yield "obj", at
        for k, v in doc.items():
            yield from _fields(v, at + (k,))
    elif isinstance(doc, list):
        for i, v in enumerate(doc):
            yield from _fields(v, at + (i,))
    else:
        yield "leaf", at


def _instances(res, tot):
    """field -> [(file, record index, concrete path)] over the whole matrix."""
    out: dict = {}
    for name, docs in (("results", res), ("totals", tot)):
        for i, d in enumerate(docs):
            for kind, path in _fields(d):
                if kind == "leaf":
                    generic = tuple("*" if isinstance(p, int) else p for p in path)
                    out.setdefault((name, generic), []).append((name, i, path))
    return out


def _score(d: Path, res, tot, with_totals: bool, capsys):
    s, m, o = M.write(d, res, tot)
    if not with_totals:
        (o / "run_totals.jsonl").unlink()
    md, js = d / "c.md", d / "c.json"
    rc = runner.main(["score", "--sealed", str(s), "--manifest", str(m), "--runs", str(o), "--md", str(md),
                      "--json", str(js), "--live-root", str(d / "nolive")])
    io = capsys.readouterr()
    return rc, {"stdout": io.out, "stderr": io.err, "md": md.read_text() if md.exists() else "",
                "json": js.read_text() if js.exists() else ""}, o


class Run:
    def __init__(self, tmp_path, capsys):
        self.tmp, self.capsys, self.n = tmp_path, capsys, 0
        self.res, self.tot = M.records(M.seal())
        self.inst = _instances(self.res, self.tot)

    def score(self, plants, with_totals=True):
        """Score the matrix with `plants` [(file, index, path, value)] applied: (rc, outputs, run directory)."""
        res, tot = copy.deepcopy(self.res), copy.deepcopy(self.tot)
        for name, i, path, value in plants:
            node = (res if name == "results" else tot)[i]
            for k in path[:-1]:
                node = node[k]
            node[path[-1]] = value
        self.n += 1
        return _score(self.tmp / f"r{self.n}", res, tot, with_totals, self.capsys)


def test_every_matrix_field_is_declared(tmp_path, capsys):
    """The table covers exactly the matrix's fields: a new field needs its known-good value before it counts."""
    r = Run(tmp_path, capsys)
    assert sorted(r.inst, key=str) == sorted(FIELDS, key=str), sorted(set(r.inst) ^ set(FIELDS), key=str)
    each([f for f, v in FIELDS.items() if len(v) == 2], at_least=30, what="rendered fields")


def _prove_field(run: Run, field, led: canaries.Ledger, base: dict) -> None:
    """Render proof (or the not-rendered proof) of ONE field, before any absence is asked of it."""
    good, token, *declared = FIELDS[field]
    insts = run.inst[field]
    for with_totals in (True, False):
        for plants in [[(n, i, p, good) for n, i, p in insts]] + [[(n, i, p, good)] for n, i, p in insts]:
            outs = run.score(plants, with_totals)[1]
            if declared:
                led.not_shown(field, token, outs, base[with_totals])
                continue
            try:
                led.shown(field, token, outs, base[with_totals])
                return
            except canaries.FieldNeverShown:
                continue
    if not declared:
        raise canaries.FieldNeverShown(f"{field}: {token!r} never rendered by any fixture: the matrix is incomplete")


def _variants(led, field, n):
    """Three canaries for one field: letters only (fits the [a-z_] shapes), id-shaped, and fitting no shape."""
    c = led.new(f"f{n}", field=field)
    out = [(c, c)]
    for tag, made in (("letters", c.translate(str.maketrans("0123456789", "ghijklmnop"))), ("shapeless", c + "q")):
        led.channel[made] = f"f{n} {tag}"
        led.field_of[made] = field
        out.append((made, made if tag == "letters" else made + " Said Hi, Quillmere!"))
    return out


def test_every_field_is_shown_first_then_no_canary_in_it_reaches_output(tmp_path, capsys):
    run = Run(tmp_path, capsys)
    base = {wt: run.score([], wt)[1] for wt in (True, False)}
    led = canaries.Ledger()
    leaks = []
    for n, field in enumerate(sorted(run.inst, key=str)):
        _prove_field(run, field, led, base)
        if field in SHAPE_ONLY:
            continue                                              # rendered as given when it fits: pinned below
        insts = run.inst[field]
        for canary, value in _variants(led, field, n):
            for with_totals in (True, False):
                rc, outs, o = run.score([(nm, i, p, value) for nm, i, p in insts], with_totals)
                runs = [(outs, o)]
                if rc != 0:                                       # the all-at-once plant was refused: each one alone
                    runs = [run.score([(nm, i, p, value)], with_totals)[1:] for nm, i, p in insts]
                for outs_, o_ in runs:
                    led.scan(o_ / "results.jsonl", o_ / "run_totals.jsonl")
                    try:
                        led.prove_absent(outs_, only=[canary])
                    except AssertionError:
                        leaks.append((field, with_totals))
    assert leaks == [], leaks[:20]
    each(sorted(led.fields_shown | led.not_rendered, key=str), exactly=len(FIELDS), what="fields proved")


def test_the_ledger_refuses_an_absence_for_a_field_never_shown():
    led = canaries.Ledger()
    c = led.new("x", field=("results", ("nowhere",)))
    led.deliver(c)
    try:
        led.prove_absent({"out": ""})
    except canaries.FieldNeverShown:
        return
    raise AssertionError("an absence was accepted for a field never shown rendering")


def test_an_unknown_key_in_any_object_reaches_no_output(tmp_path, capsys):
    run = Run(tmp_path, capsys)
    led = canaries.Ledger()
    c = led.new("extra key")
    res, tot = copy.deepcopy(run.res), copy.deepcopy(run.tot)
    for docs in (res, tot):
        for d in docs:
            for kind, path in list(_fields(d)):
                if kind == "obj":
                    node = d
                    for k in path:
                        node = node[k]
                    node[c] = c
    for wt in (True, False):
        rc, outs, o = _score(tmp_path / f"x{wt}", res, tot, wt, capsys)
        assert rc == 0
        led.scan(o / "results.jsonl")
        led.prove_absent(outs)


def test_negative_control_a_shape_only_kind_leaks_through_unsure_per_kind(tmp_path, capsys, monkeypatch):
    """The `kind` guard reverted to its old shape-only check: the canary in the unmeasured case's kind reaches the
    "unsure per kind" line of both formats, so the test above would go red."""
    monkeypatch.setattr(runner, "shown_kind", lambda k: k if isinstance(k, str) and re.match(r"^[a-z_]{1,32}$", k)
                        else "other")
    run = Run(tmp_path, capsys)
    c = "zqcleakykind"
    unmeasured = each([i for i, r in enumerate(run.res) if r.get("status") == "unmeasured"], exactly=1,
                      what="unmeasured fixtures")
    _rc, outs, _o = run.score([("results", i, ("kind",), c) for i in unmeasured])
    assert f"{c} 1" in outs["md"] and c in outs["json"]


def test_control_a_known_kind_renders_in_unsure_per_kind(tmp_path, capsys):
    _rc, outs, _o = Run(tmp_path, capsys).score([])
    assert "Unsure per kind: " in outs["md"] and "no_backing_claim 1" in outs["md"]


def test_an_unknown_record_kind_renders_as_other(tmp_path, capsys):
    _rc, outs, _o = Run(tmp_path, capsys).score([("totals", 0, ("unrecorded", 0, "record"), "Tarrowby said hello")])
    ids = [h["id"] for h in json.loads(outs["json"])["household_halts"]]
    assert "run 1, unrecorded other" in ids and "Tarrowby" not in outs["md"] + outs["json"]


def test_the_label_is_rendered_as_given_when_it_fits_and_hashed_when_not(tmp_path, capsys):
    run = Run(tmp_path, capsys)
    every = [("results", i, ("label",)) for i, _r in enumerate(run.res)]
    _rc, outs, _o = run.score([(n, i, p, "pass-2") for n, i, p in every])
    assert "pass-2" in outs["md"]
    _rc, outs, _o = run.score([(n, i, p, "Pass Two!") for n, i, p in every])
    assert "Pass Two" not in outs["md"] and "label-" in outs["md"]
