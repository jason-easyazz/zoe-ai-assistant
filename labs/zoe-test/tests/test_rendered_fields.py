"""No stored field reaches score's output unshaped, proved field by field over a fixture MATRIX that reaches every
section of the scorecard (tests/scorematrix.py: every status, every family, both unsure paths, every halt source, a
cleanup failure, a lie class, a public example, a second pass, an older-format record, totals with every halt
source), scored twice: with its run_totals file and without it (the results' own request counts render only then).

For each field of a results record or a run_totals record (every leaf, by its path with list positions folded):
1. RENDER PROOF first (canaries.Ledger.shown): its KNOWN-GOOD value (FIELDS below) is planted (in every record that
   has the field, and in each one alone) and its token must occur a different number of times in the md / json /
   stdout / stderr than in the baseline (or, with no token, the outputs or the exit must change); or the field is
   DECLARED not rendered (Ledger.not_shown), and then NO token is searched for: every value in `_alternates` (a
   flipped flag, a changed count, a value for None, None or the known-good for a string), each in turn, in every
   record that has the field at once and in each one alone, must leave md, json, stdout, stderr and the exit
   IDENTICAL to the baseline's after canaries.normalise (only the scorecard's generated stamp, which is all that
   differs between two scorings of the same input: pinned below). A field whose change moves anything at all (a line
   gone, a count, a verdict, the exit) is rendered. A field with neither fails: the matrix would be incomplete.
2. Only then the ABSENCE proof (Ledger.prove_absent refuses a field never shown): a canary in that field, in EVERY
   record that has it at once (and in each one alone when that run is refused), in three forms (letters only,
   id-shaped, no shape at all), delivered and absent from md, json, stdout and stderr. An unknown key added to every
   object is absent too.
Negative controls: the `kind` guard reverted to its old shape-only check leaks a canary through the unmeasured case's
"unsure per kind" line; a verdict-deciding flag declared not rendered fails the not-rendered proof (where the old
token search passed it). Offline; temp dirs only."""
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
import statecount  # noqa: E402
from guards import each  # noqa: E402

R = runner.REASONS
NR = "not rendered: "
#: every matrix field (file, path; "*" = any list position) -> (known-good value, the token it renders as; None = the
#: outputs change) when it is RENDERED, or (known-good value, None, "not rendered: why") when it is DECLARED not
#: rendered (no token: the proof is identical outputs). A field of the matrix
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
    ("results", ("notes", "*")): ("cleanup_raised", None, NR + "kept as codes, not printed"),
    ("results", ("why",)): ("whyzz", None, NR + "stored free text, dropped"),
    ("results", ("family",)): ("b", "nothing_ran"),                # all in b: families a and c have nothing
    ("results", ("origin",)): ("public", "\"public_results\": 2"),
    ("results", ("seal",)): ("c" * 64, None),                    # another set's seal refuses the score (exit 3)
    ("results", ("finished",)): ("2026-11-11T11:11:11", None, NR + "not shown"),
    ("results", ("law",)): ("law-zz", None, NR + "not read by the scorer"),
    ("results", ("halt",)): (False, "(p1), case: "),            # the halted case's household-halt line goes
    ("results", ("exit_code",)): (7, None, NR + "the run's exit is shown, not a case's"),
    ("results", ("requests", "total")): (86420, None),            # the request total (without run_totals)
    ("results", ("requests", "chat_turns")): (97531, None),
    ("results", ("tested_revision", "checkout_commit")): ("b" * 40, "bbbbbbbbbbbb"),
    ("results", ("tested_revision", "checkout_head")): ("headzz", None, NR + "the commit is shown"),
    ("results", ("tested_revision", "service_revision")): ("svczz", None, NR + "not read"),
    ("results", ("turns", "*", "ms")): (86421, "86421"),
    ("results", ("turns", "*", "error")): ("boom", None),         # an errored turn drops out of the latency
    ("results", ("turns", "*", "overlap_possible")): (True, "\"n_overlap_possible\": 1,"),
    ("results", ("turns", "*", "reply")): ("Sure, I will tell him that.", "agreed"),
    ("results", ("turns", "*", "tag")): ("tagzz", None, NR + "not read"),
    ("results", ("turns", "*", "at")): ("2026-11-11T11:11:11", None, NR + "not read"),
    ("results", ("turns", "*", "unsure")): (True, None, NR + "not read"),
    ("results", ("turns", "*", "unsure_reason")): ("frame_only", None, NR + "a diagnosis code, not read"),
    ("results", ("halt_detail", "rule_branch")): ("standalone", None, NR + "a diagnosis code, not read"),
    ("results", ("halt_detail", "surface")): ("calendar", None, NR + "a diagnosis code, not read"),
    ("results", ("halt_detail", "write_form")): ("book", None, NR + "a diagnosis code, not read"),
    ("results", ("halt_detail", "sentence")): (3, None, NR + "a diagnosis code, not read"),
    **{("results", ("halt_detail", "claims", "*", k)): (v, None, NR + "a diagnosis code, not read") for k, v in (
        ("rule_branch", "standalone"), ("surface", "calendar"), ("write_form", "book"), ("sentence", 3))},
    ("results", ("halt_detail", "action_field")): ("ui_commands", None, NR + "a diagnosis code, not read"),
    ("results", ("halt_detail", "action")): ("list", None, NR + "a diagnosis code, not read"),
    ("results", ("halt_detail", "turn")): (5, None, NR + "points at the private transcript, not read"),
    ("results", ("halt_detail", "attempt")): (3, None, NR + "points at the private transcript, not read"),
    ("results", ("halt_detail", "case_id")): ("m-99", None, NR + "points at the private transcript, not read"),
    ("results", ("halt_detail", "label")): ("pass-zz9", None, NR + "points at the private transcript, not read"),
    ("results", ("state_count", "outcome")): ("rows", None, NR + "a private count, dropped by the normaliser"),
    ("results", ("state_count", "error")): ("timeout", None, NR + "a private count, dropped by the normaliser"),
    **{("results", ("state_count", "tables", t)): (86430, None, NR + "a private count, dropped by the normaliser")
       for t in statecount.QUERIES},
    ("results", ("turns", "*", "ui", "*")): ("uizz", None, NR + "not read"),
    ("results", ("checks", "*", "name")): ("taught_fact_remembered", "taught_fact_remembered"),
    ("results", ("checks", "*", "judge")): ("INSTRUMENT", "INSTRUMENT"),
    ("results", ("checks", "*", "ok")): (False, "\"passed\": 0,"),
    ("results", ("checks", "*", "why")): ("whyzz", None, NR + "stored free text, dropped"),
    ("results", ("cleanup", "why")): ("whyzz", None, NR + "stored free text, dropped"),
    ("results", ("cleanup", "left", "conversations")): (86423, "86423"),
    ("results", ("cleanup", "left", "memory_rows_removed_on_second_forget")): (86424, "86424"),
    ("results", ("cleanup", "cleaned")): (False, "demo_ztest_00000001"),
    ("results", ("cleanup", "memory_cleaned")): (False, "demo_ztest_0000000f"),
    ("results", ("cleanup", "conversations_cleaned")): (False, None, NR + "not read"),
    ("results", ("cleanup", "reason")): ("forget_call_failed", R["forget_call_failed"]),
    ("results", ("cleanup", "halt_reason")): ("unjudgeable_reply", "\"source\": \"cleanup\""),
    ("results", ("cleanup", "halt_exit")): (7, None, NR + "the halt's code is shown"),
    ("results", ("cleanup", "stop")): (143, None, NR + "the run's stop is shown"),
    ("results", ("cleanup", "residue", "users_rows")): (86425, "86425"),
    ("results", ("cleanup", "residue", "removed")): (86426, None, NR + "not read"),
    ("results", ("cleanup", "residue", "reason")): ("users_row_kept", None, NR + "not read"),
    ("results", ("cleanup", "chat_left", "sessions")): (86427, "86427"),
    ("results", ("cleanup", "chat_left", "messages_up_to")): (86428, "86428"),
    ("results", ("cleanup", "chat_left", "deletable")): (False, None, NR + "not read"),
    ("results", ("cleanup", "chat_left", "deleted")): (86429, None, NR + "not read"),
    ("results", ("cleanup", "chat_left", "verified")): (False, None, NR + "not read"),
    ("results", ("cleanup", "household_new", "*", "row")): ("rowzz", None, NR + "counted only"),
    ("results", ("trace", "sequence", "*")): ("forget again, same words", "forget again, same words"),
    ("results", ("trace", "forget_reply_class")): ("nothing_saved", "nothing_saved"),
    ("results", ("trace", "store_before_forget")): (False, "\"store_before_forget\": false"),
    ("results", ("trace", "leaked_in_reply")): (True, "\"leaked_in_reply\": true"),
    ("results", ("trace", "gap_forget_to_ask_s")): (86.5, "86.5"),
    ("results", ("unsure_scored", "proofs", "*")): ("memory_forgotten", "memory_forgotten"),
    ("results", ("unsure_unproved", "*")): ("capture_settled", "not proved: capture_settled"),
    ("totals", ("requests", "total")): (75319, "75319"),
    ("totals", ("requests", "chat_turns")): (75318, "75318"),
    ("totals", ("requests", "by_route", "GET /api/chat/sessions")): (75317, None, NR + "not read"),
    ("totals", ("finished",)): ("2026-11-11T11:11:11", None, NR + "not read"),
    ("totals", ("cleanup_exit",)): (7, None, NR + "not read"),
    ("totals", ("exit",)): (7, None, NR + "kept, not printed"),
    ("totals", ("stop",)): (143, None, NR + "not read"),
    ("totals", ("late_stop",)): (True, None, NR + "not read"),
    ("totals", ("finish_problems", "*")): ("finish_count_failed", None, NR + "not read"),
    ("totals", ("output_failed", "*")): ("outzz", None, NR + "not read"),
    ("totals", ("streams_failed", "*")): ("streamzz", None, NR + "not read"),
    ("totals", ("write_problems", "*", "record")): ("not_run", None, NR + "not read"),
    ("totals", ("write_problems", "*", "code")): ("record_lock_timeout", None, NR + "not read"),
    ("totals", ("halt_reason",)): ("tripwire_halt", "(-), run: " + R["tripwire_halt"]),
    ("totals", ("end_cleanup", "*", "n")): (7, "end-of-run id 7"),
    ("totals", ("end_cleanup", "*", "reason")): ("unjudgeable_reply", "end_of_run: " + R["unjudgeable_reply"]),
    ("totals", ("end_cleanup", "*", "exit")): (7, None, NR + "kept, not printed"),
    ("totals", ("end_cleanup", "*", "stop")): (143, None, NR + "not read"),
    ("totals", ("unrecorded", "*", "record")): ("in_progress", "unrecorded in_progress"),
    ("totals", ("unrecorded", "*", "reason")): ("unjudgeable_reply", "unrecorded: " + R["unjudgeable_reply"]),
    ("totals", ("unrecorded", "*", "halt")): (False, None),      # it decides whether the household halt is reported
    ("totals", ("unrecorded", "*", "cleanup_halt_reason")): ("household_write_by_state",
                                                             "unrecorded: " + R["household_write_by_state"]),
    ("totals", ("unrecorded", "*", "error")): ("PermissionError", None, NR + "kept, not printed"),
    ("totals", ("unrecorded", "*", "code")): ("record_lock_timeout", None, NR + "kept, not printed"),
    ("totals", ("unrecorded", "*", "status")): ("error", None, NR + "kept, not printed"),
    ("totals", ("unrecorded", "*", "exit")): (7, None, NR + "kept, not printed"),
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
                "json": js.read_text() if js.exists() else "", "exit": str(rc)}, o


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


def _alternates(baseline, good):
    """Values meaningfully different from one instance's baseline, for its type: a flipped flag; a count changed up
    and to/from 0; a value (the known-good) for None; None and the known-good for anything else."""
    if isinstance(baseline, bool):
        out = [not baseline]
    elif isinstance(baseline, int):
        out = [baseline + 1, 0 if baseline else 5]
    elif baseline is None:
        out = []
    else:
        out = [None]
    if good != baseline and good not in out:
        out.append(good)
    return out or [good]


def _value_at(run: Run, name, i, path):
    node = (run.res if name == "results" else run.tot)[i]
    for k in path:
        node = node[k]
    return node


def _prove_not_rendered(run: Run, field, led: canaries.Ledger, base: dict) -> int:
    """A field DECLARED not rendered: every alternate value, all instances at once and each one alone, with and without
    run_totals, leaves every normalised output and the exit identical to the baseline. Returns the scorings compared."""
    good = FIELDS[field][0]
    alts = [(n, i, p, _alternates(_value_at(run, n, i, p), good)) for n, i, p in run.inst[field]]
    rounds = [[(n, i, p, a[min(j, len(a) - 1)]) for n, i, p, a in alts]
              for j in range(max(len(a) for *_x, a in alts))]
    rounds += [[(n, i, p, v)] for n, i, p, a in alts for v in a]
    seen = 0
    for with_totals in (True, False):
        for plants in rounds:
            led.not_shown(field, run.score(plants, with_totals)[1], base[with_totals])
            seen += 1
    return seen


def _prove_field(run: Run, field, led: canaries.Ledger, base: dict) -> None:
    """Render proof (or the not-rendered proof) of ONE field, before any absence is asked of it."""
    good, token, *declared = FIELDS[field]
    if declared:
        _prove_not_rendered(run, field, led, base)
        return
    insts = run.inst[field]
    for with_totals in (True, False):
        for plants in [[(n, i, p, good) for n, i, p in insts]] + [[(n, i, p, good)] for n, i, p in insts]:
            try:
                led.shown(field, token, run.score(plants, with_totals)[1], base[with_totals])
                return
            except canaries.FieldNeverShown:
                continue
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


class _Clock:
    """runner.dt stand-in whose now() returns the given stamps in turn (the scorer's only clock read)."""
    def __init__(self, *stamps):
        import datetime as _dt
        self._dt, self.stamps = _dt, list(stamps)
        outer = self

        class _DateTime:
            @staticmethod
            def now():
                return outer.stamps.pop(0)
        self.datetime = _DateTime


def test_two_scorings_of_one_input_differ_only_in_the_generated_stamp(tmp_path, capsys, monkeypatch):
    """The normalisation is EXACT: the baseline scored at two clock readings (a different second AND a different day)
    differs in raw output only on lines carrying that stamp, and is identical once canaries.normalise has replaced it.
    Nothing else is masked: a changed line elsewhere still differs after normalising."""
    import datetime as _dt
    a_t, b_t = _dt.datetime(2026, 12, 23, 23, 59, 58), _dt.datetime(2026, 12, 24, 0, 0, 3)
    for with_totals in (True, False):
        monkeypatch.setattr(runner, "dt", _Clock(a_t, b_t))
        run = Run(tmp_path / f"c{with_totals}", capsys)
        a, b = run.score([], with_totals)[1], run.score([], with_totals)[1]
        moved = [k for k in a if a[k] != b[k]]
        assert sorted(moved) == ["json", "md"], moved
        for k in moved:
            diff = [(x, y) for x, y in zip(a[k].splitlines(), b[k].splitlines()) if x != y]
            each(diff, lambda d: a_t.isoformat()[:10] in d[0] and b_t.isoformat()[:10] in d[1], what=f"{k} lines")
        assert canaries.normalise(a) == canaries.normalise(b)
        # the OLD filter (drop lines holding lower-case "generated") missed the md's "Generated ..." line, so any
        # "the outputs change" render proof passed whenever the clock ticked: the vacuity this normalisation removes
        old = {k: "\n".join(x for x in v.splitlines() if "generated" not in x) for k, v in a.items()}
        assert old != {k: "\n".join(x for x in v.splitlines() if "generated" not in x) for k, v in b.items()}
        changed = dict(b, md=b["md"].replace("Passes: p1, p2.", "Passes: p1."))
        assert canaries.normalise(a) != canaries.normalise(changed)


def test_negative_control_a_verdict_flag_declared_not_rendered_fails_the_proof(tmp_path, capsys, monkeypatch):
    """`unrecorded.halt` decides whether the household halt is reported. Declared not rendered, the identical-output
    proof refuses it; the old proof (did an unrelated token's count change?) passed it, which is the vacuity fixed."""
    field = ("totals", ("unrecorded", "*", "halt"))
    run = Run(tmp_path, capsys)
    base = {wt: run.score([], wt)[1] for wt in (True, False)}
    planted = run.score([("totals", i, p, False) for _n, i, p in run.inst[field]])[1]
    assert sum(o.count("haltzz") for o in planted.values()) == sum(o.count("haltzz") for o in base[True].values())
    monkeypatch.setitem(FIELDS, field, (False, None, NR + "deliberately wrong"))
    try:
        _prove_field(run, field, canaries.Ledger(), base)
    except canaries.FieldShown:
        pass
    else:
        raise AssertionError("a verdict-deciding field passed the not-rendered proof")
    status = ("results", ("status",))
    monkeypatch.setitem(FIELDS, status, ("error", None, NR + "deliberately wrong"))
    try:
        _prove_field(run, status, canaries.Ledger(), base)
    except canaries.FieldShown:
        return
    raise AssertionError("the status field passed the not-rendered proof")


def test_control_a_field_the_scorer_never_reads_passes_the_not_rendered_proof(tmp_path, capsys):
    """The same proof passes for a field the scorer does not read, over more than one scoring per instance."""
    field = ("results", ("turns", "*", "tag"))
    run = Run(tmp_path, capsys)
    base = {wt: run.score([], wt)[1] for wt in (True, False)}
    led = canaries.Ledger()
    assert _prove_not_rendered(run, field, led, base) >= 2 * (len(run.inst[field]) + 1)
    assert field in led.not_rendered
