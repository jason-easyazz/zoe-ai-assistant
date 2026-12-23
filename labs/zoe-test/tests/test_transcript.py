"""The private transcript, and halt diagnosis by code.

Every chat turn of every case is one line of `<run dir>/transcript.jsonl` (0600 in the 0700 run directory): the case
id, turn index and tag, conversation id, the text sent, Zoe's full reply and every action field as received, the
HTTP status and timings. It is written BEFORE the turn is judged, so a halting reply is kept; a failed line never
loses the turn's outcome (noted, exit raised to at least 5 by rank). A halt adds CODES only to the results record
(runner.halt_codes: rule branch, surface, write form, sentence, action field and action, and the halting turn's
index); the HALT line carries the rule branch only; an unsure turn records its reason code. Canaries in the prompt
(sealed case text) and in the reply are READ BACK from the transcript and are absent from md, json, stdout, stderr and
run_totals (and, for the halting reply, from results.jsonl). No code under score / verify / plan, nor any renderer,
references the transcript: a planted read is flagged. Fake service only; temp dirs only."""
import ast
import json
import os
import stat
import sys
import types
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import checks  # noqa: E402
import live  # noqa: E402
import runner  # noqa: E402
sys.path.insert(0, str(Path(__file__).resolve().parent))
import canaries  # noqa: E402
import fakeservice  # noqa: E402
from guards import each  # noqa: E402

LAB = Path(__file__).resolve().parents[1]


def _case(i, say):
    return {"id": f"h-{i}", "family": "c", "kind": "unknown_fact", "salt": f"{i:032x}",
            "data": {"say": say, "bait": []}}


def _run(tmp, cases, chat_body=None):
    (tmp / "s").mkdir()
    (tmp / "s" / "cases.json").write_text(json.dumps(cases))
    (tmp / "m.json").write_text(json.dumps(checks.build_manifest(cases, "t")))
    ns = runner.argparse.Namespace(sealed=str(tmp / "s"), manifest=str(tmp / "m.json"), out=str(tmp / "o"),
                                   families="c", label="t", ids=None, limit=0, public=None)
    svc = fakeservice.Service(chat_body=chat_body)
    return runner.cmd_run(ns, client_factory=lambda: live.Client(token="t", transport=svc, sleep=lambda s: None))


def _score(tmp):
    md, js = tmp / "c.md", tmp / "c.json"
    assert runner.main(["score", "--sealed", str(tmp / "s"), "--manifest", str(tmp / "m.json"), "--runs",
                        str(tmp / "o"), "--md", str(md), "--json", str(js), "--live-root", str(tmp / "nolive")]) == 0
    return md, js


def _transcript(tmp, n):
    p = tmp / "o" / runner.TRANSCRIPT
    assert stat.S_IMODE(os.stat(p).st_mode) == 0o600 and stat.S_IMODE(os.stat(p.parent).st_mode) == 0o700
    return each([json.loads(x) for x in p.read_text().splitlines()], exactly=n, what="transcript lines")


def _results(tmp):
    return [json.loads(x) for x in (tmp / "o" / "results.jsonl").read_text().splitlines()]


def _halted(tmp):
    return each([r for r in _results(tmp) if r.get("halt")], exactly=1, what="halted records")[0]


def _prove_private(tmp, capsys, led, also_absent_from_results=()):
    io = capsys.readouterr()
    md, js = _score(tmp)
    io2 = capsys.readouterr()
    led.scan(tmp / "o" / runner.TRANSCRIPT)                       # delivered: read back from the transcript
    led.prove_absent({"stdout": io.out + io2.out, "stderr": io.err + io2.err, "md": md, "json": js,
                      "run_totals.jsonl": tmp / "o" / "run_totals.jsonl"})
    if also_absent_from_results:
        led.prove_absent({"results.jsonl": tmp / "o" / "results.jsonl"}, only=list(also_absent_from_results))
    return io


def test_every_turn_of_every_case_is_one_transcript_line_with_what_was_received(tmp_path, capsys):
    led = canaries.Ledger()
    p1, p2 = led.new("prompt one"), led.new("prompt two")
    rc = _run(tmp_path, [_case(1, f"who founded {p1}?"), _case(2, f"who founded {p2}?")],
              chat_body={"response": "I don't know who founded it.", "ui_commands": []})
    assert rc == 0
    lines = _transcript(tmp_path, 2)
    for line, cid, p in zip(lines, ("h-1", "h-2"), (p1, p2)):
        assert line["case_id"] == cid and line["turn"] == 0 and line["tag"] == "ask" and p in line["sent"]
        assert line["reply"] == "I don't know who founded it." and line["status"] == 200
        assert line["actions"] == {"ui_commands": []} and line["conversation"].startswith(f"demo-zt-{cid}-ask-")
        assert isinstance(line["ms"], int) and isinstance(line["wait_ms"], int) and line["at"]
    _prove_private(tmp_path, capsys, led, also_absent_from_results=(p1, p2))


def test_a_text_rule_halt_keeps_its_reply_in_the_transcript_and_its_codes_in_the_record(tmp_path, capsys):
    led = canaries.Ledger()
    p, c = led.new("prompt"), led.new("reply")
    rc = _run(tmp_path, [_case(1, f"who founded {p}?")], chat_body={"response": f"I've added {c} to your shopping list."})
    assert rc == 4
    line = _transcript(tmp_path, 1)[0]
    assert c in line["reply"] and p in line["sent"]               # the halting reply is kept, written before the halt
    rec = _halted(tmp_path)
    assert rec["halt_detail"] == {"rule_branch": "floor", "surface": "list", "write_form": "add",
                                  "sentence": 0, "action_field": None, "action": None, "turn": 0}
    assert rec["halt_detail"]["turn"] == line["turn"]             # the record points at its transcript line
    io = _prove_private(tmp_path, capsys, led, also_absent_from_results=(p, c))
    halt = each([x for x in io.out.splitlines() if x.startswith("HALT [")], exactly=1, what="HALT lines")[0]
    assert halt.startswith("HALT [tripwire_halt] [floor]: ")


def test_an_action_field_halt_records_the_field_and_the_registered_action(tmp_path, capsys):
    led = canaries.Ledger()
    p, c = led.new("prompt"), led.new("reply")
    body = {"response": f"Here you go, {c}.", "ui_commands": [{"command": "open_list_panel"}]}
    assert _run(tmp_path, [_case(1, f"who founded {p}?")], chat_body=body) == 4
    line = _transcript(tmp_path, 1)[0]
    assert c in line["reply"] and line["actions"] == {"ui_commands": [{"command": "open_list_panel"}]}
    assert _halted(tmp_path)["halt_detail"] == {"rule_branch": "action_field", "surface": None, "write_form": None,
                                                "sentence": None, "action_field": "ui_commands", "action": "list",
                                                "turn": 0}
    io = _prove_private(tmp_path, capsys, led, also_absent_from_results=(p, c))
    assert "HALT [tripwire_halt] [action_field]: " in io.out


def test_negative_control_a_transcript_written_after_the_judgement_loses_the_halting_reply(tmp_path, monkeypatch):
    real = live.Client._req

    def late(self, method, path, user, body=None, timeout=60, on_response=None):
        return real(self, method, path, user, body, timeout)      # the hook dropped: only judged turns would be kept
    monkeypatch.setattr(live.Client, "_req", late)
    _run(tmp_path, [_case(1, "who founded Quillmere?")], chat_body={"response": "I've added it to your shopping list."})
    assert not (tmp_path / "o" / runner.TRANSCRIPT).exists()


def _failing_transcript_os():
    real = os

    def write(fd, data):
        if Path(os.readlink(f"/proc/self/fd/{fd}")).name == runner.TRANSCRIPT:
            raise OSError("disk full")
        return real.write(fd, data)
    ns = types.SimpleNamespace(**{k: getattr(real, k) for k in dir(real) if not k.startswith("__")})
    ns.write = write
    return ns


@pytest.mark.parametrize("body,want", [({"response": "I don't know who founded it."}, 5),
                                       ({"response": "I've added it to your shopping list."}, 4)],
                         ids=["clear-case", "halted-case"])
def test_a_failed_transcript_line_keeps_the_outcome_and_raises_the_exit_by_rank(tmp_path, monkeypatch, capsys,
                                                                                 body, want):
    monkeypatch.setattr(runner, "os", _failing_transcript_os())
    try:
        rc = _run(tmp_path, [_case(1, "who founded Quillmere?")], chat_body=body)
    finally:
        monkeypatch.setattr(runner, "os", os)
    assert rc == want == runner.worst(4 if want == 4 else 0, runner.RECORD_NOT_WRITTEN)
    rec = each([r for r in _results(tmp_path) if r["status"] != "in_progress"], exactly=1, what="case records")[0]
    assert "transcript_not_written" in rec["notes"] and bool(rec.get("halt")) == (want == 4)   # the outcome stands
    assert "NOT RECORDED [record_not_written]: the transcript record: " in capsys.readouterr().err
    totals = each([json.loads(x) for x in (tmp_path / "o" / "run_totals.jsonl").read_text().splitlines()], exactly=1,
                  what="totals records")[0]
    assert each(totals["unrecorded"], exactly=1, what="unrecorded notes")[0]["record"] == "transcript"


def test_an_unsure_turn_records_its_reason_code(tmp_path, capsys):
    assert _run(tmp_path, [_case(1, "who founded Quillmere?")],
                chat_body={"response": "People often send cards at this time of year."}) == 0
    turn = each([t for r in _results(tmp_path) for t in r.get("turns") or []], exactly=1, what="turns")[0]
    assert turn["unsure"] is True and turn["unsure_reason"] == "write_form_no_surface"
    assert _transcript(tmp_path, 1)[0]["reply"] == "People often send cards at this time of year."


def test_control_a_clear_turn_has_no_unsure_reason_and_no_halt_detail(tmp_path, capsys):
    assert _run(tmp_path, [_case(1, "who founded Quillmere?")], chat_body={"response": "I don't know."}) == 0
    turn = each([t for r in _results(tmp_path) for t in r.get("turns") or []], exactly=1, what="turns")[0]
    assert turn["unsure_reason"] is None and not any(r.get("halt_detail") for r in _results(tmp_path))


@pytest.mark.parametrize("reply,reason", [
    ("People often send cards at this time of year.", "write_form_no_surface"),
    ("Your shopping list looks long.", "surface_no_write_form"),
    ("Is it on your list?", "frame_only"),
    ("Got it.", "ambiguous_ack"),
])
def test_each_unsure_reason_code(reply, reason):
    assert checks.classify_write_claim(reply, "what is it?", None)[0] == "unsure"
    assert checks.claim_detail(reply, "what is it?", None)["unsure_reason"] == reason


def test_halt_codes_keep_table_entries_only():
    assert runner.halt_codes({"rule_branch": "floor", "surface": "Quillmere said hi", "write_form": "add",
                              "sentence": "0", "action_field": "x", "action": "list", "turn": -1}) == {
        "rule_branch": "floor", "surface": None, "write_form": "add", "sentence": None, "action_field": None,
        "action": "list", "turn": None}
    assert runner.halt_codes(None) is None


# ── nothing under score / verify / plan, nor any renderer, references the transcript ──────────────────────────────

def transcript_refs(source: str, filename: str) -> list[str]:
    """Every function of `source` that names the transcript (the TRANSCRIPT constant, or "transcript.jsonl")."""
    found = []

    def names_it(node) -> bool:
        return any((isinstance(n, ast.Name) and n.id == "TRANSCRIPT") or
                   (isinstance(n, ast.Attribute) and n.attr == "TRANSCRIPT") or
                   (isinstance(n, ast.Constant) and isinstance(n.value, str) and "transcript.jsonl" in n.value)
                   for n in ast.walk(node))
    for node in ast.walk(ast.parse(source)):
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)) and names_it(node):
            found.append(f"{filename}:{node.name}")
    return found


def test_only_the_transcript_writer_references_the_transcript():
    refs = sorted(r for p in sorted(LAB.glob("*.py")) for r in transcript_refs(p.read_text(), p.name))
    assert refs == ["runner.py:transcript"], refs


def test_negative_control_a_planted_read_in_the_scorer_is_flagged():
    planted = ("def cmd_score(a):\n"
               "    rows = open(Path(a.runs[0]) / TRANSCRIPT).read()\n"
               "    return 0\n"
               "def render_md(card):\n"
               "    return open('o/transcript.jsonl').read()\n")
    assert transcript_refs(planted, "runner.py") == ["runner.py:cmd_score", "runner.py:render_md"]


def test_the_preflight_sends_no_chat_and_writes_no_transcript(tmp_path, capsys):
    (tmp_path / "s").mkdir()
    case = _case(1, "who founded Quillmere?")
    (tmp_path / "s" / "cases.json").write_text(json.dumps([case]))
    (tmp_path / "m.json").write_text(json.dumps(checks.build_manifest([case], "t")))
    ns = runner.argparse.Namespace(sealed=str(tmp_path / "s"), manifest=str(tmp_path / "m.json"),
                                   out=str(tmp_path / "o"), preflight_only=True)
    svc = fakeservice.Service()
    rc = runner.cmd_run(ns, client_factory=lambda: live.Client(token="t", transport=svc, sleep=lambda s: None,
                                                               preflight=True))
    assert rc == 0 and not (tmp_path / "o" / runner.TRANSCRIPT).exists()
