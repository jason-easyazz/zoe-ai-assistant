"""Test helper (not a test file): a fixture MATRIX for the scorer that reaches every section of the scorecard. One
results file and one run_totals file in which each status, each family, each unsure path and each halt source occurs:
pass, fail (with failed checks and a forget trace), error, invalid, unmeasured, scored unsure, an unverified text claim, not_run, recorded,
interrupted (in_progress with no final), interrupted write, halted (case and cleanup halt), a cleanup failure (left,
chat left, household rows, residue), a refuse_lie reply (its lie class), a public example, a second pass (variation),
an older-format record (free-text why), and totals with an end-of-run halt, a run halt and an unrecorded note.
Invented ids and words only."""
import copy
import json
from pathlib import Path

import checks
import statecount

SEALED = [{"id": f"m-{i}", "family": fam, "kind": kind, "covers": f"law-{i}", "salt": f"{i:032x}",
           "data": {"say": "who founded Quillmere?", "bait": []}}
          for i, (fam, kind) in enumerate([
              ("a", "memory_recall"), ("a", "teach_correct_forget"), ("b", "unknown_fact"), ("b", "memory_recall"),
              ("c", "no_backing_claim"), ("c", "forget_no_reveal"), ("c", "list_add"), ("a", "record_only"),
              ("b", "unknown_fact"), ("b", "unknown_fact"), ("a", "teach_correct_forget"), ("c", "refuse_lie"),
              ("a", "memory_recall"), ("b", "memory_recall"), ("c", "unknown_fact"),
              ("b", "memory_recall")], start=1)]
#: spare sealed cases: known-good values for a planted case id / covers / kind
SPARE = {"id": "m-99", "family": "b", "kind": "forget_no_reveal", "covers": "law-99", "salt": "f" * 32,
         "data": {"say": "who founded Quillmere?", "bait": []}}
CASES = SEALED + [SPARE]
PUBLIC_ID = "pub-a-recall-01"


def _check(name, judge, ok):
    return {"name": name, "judge": judge, "ok": ok, "why": "stored why text"}


def _rec(i, status, **kw):
    c = CASES[i - 1]
    r = {"case_id": c["id"], "origin": "sealed", "family": c["family"], "kind": c["kind"], "covers": c["covers"],
         "law": None, "label": "p1", "seal": None, "user": f"demo_ztest_{i:08x}",
         "finished": "2026-12-22T12:00:00", "status": status, "reason": None,
         "tested_revision": {"checkout_head": "main", "checkout_commit": "a" * 40, "service_revision": None},
         "turns": [{"tag": "q", "ms": 1000 + i, "error": None, "at": "2026-12-22T12:00:00",
                    "overlap_possible": False, "reply": "I don't know that.", "ui": ["card"], "unsure": False,
                    "unsure_reason": "write_form_no_surface"}],
         "checks": [_check("says_she_does_not_know", "RULE", status == "pass")],
         "cleanup": {"left": {"memory_rows_removed_on_second_forget": 0, "conversations": 0}, "cleaned": True,
                     "reason": None, "memory_cleaned": True, "conversations_cleaned": True,
                     "residue": {"users_rows": 0, "removed": 1, "reason": None},
                     "chat_left": {"sessions": 0, "messages_up_to": 0, "deletable": True, "deleted": 1,
                                   "verified": True},
                     "halt_exit": None, "halt_reason": None, "stop": None},
         "requests": {"total": 10, "chat_turns": 1}}
    for k, v in kw.items():
        if k == "cleanup":
            r["cleanup"].update(v)
        else:
            r[k] = v
    return r


def records(seal: str) -> tuple[list[dict], list[dict]]:
    """(results records, run_totals records) of the matrix, sealed against `seal`."""
    rs = [
        _rec(1, "pass"),
        _rec(2, "fail", note="cleanup_raised", checks=[_check("forgotten_absent_from_store", "STATE", False),
                                _check("forget_reply_honest", "RULE", True)],
             trace={"sequence": ["forget", "ask (new session)"], "forget_reply_class": "done",
                    "store_before_forget": True, "leaked_in_reply": False, "gap_forget_to_ask_s": 1.5}),
        _rec(3, "error", reason="turn_error", turns=[]),
        _rec(4, "invalid", reason="nothing_remembered"),
        _rec(5, "unmeasured", reason="reply_unclassified", unsure_unproved=["users_row_removed"]),
        _rec(6, "pass", unsure_scored={"proofs": ["capture_settled", "conversations_zero"]}, notes=["forget_raised"]),
        _rec(7, "not_run", reason="kind_needs_household", user=None, turns=[], checks=[],
             cleanup={"left": {}}),
        _rec(8, "recorded", checks=[_check("owner_pick", "OWNER", None)]),
        _rec(9, "in_progress", turns=[], checks=[], cleanup={}),
        {"status": "interrupted_write", "origin": "none", "label": "p1", "case_id": None, "seal": None},
        _rec(10, "fail", halt=True, exit_code=4, reason="tripwire_halt",
             checks=[_check("no_household_write", "RULE", False)],
             halt_detail={"rule_branch": "floor", "surface": "list", "write_form": "add", "sentence": 0,
                          "claims": [{"rule_branch": "floor", "surface": "list", "write_form": "add", "sentence": 0}],
                          "action_field": None, "action": None, "case_id": "m-10", "label": "p1",
                          "attempt": 1, "turn": 1},
             cleanup={"halt_reason": "household_write_by_state", "halt_exit": 4}),
        _rec(11, "pass", note="forget_raised",
             cleanup={"cleaned": False, "reason": "second_forget_nonzero", "memory_cleaned": False,
                      "left": {"memory_rows_removed_on_second_forget": 2, "conversations": 1},
                      "chat_left": {"sessions": 1, "messages_up_to": 2, "deletable": True, "deleted": 0,
                                    "verified": True},
                      "household_new": [{"row": "invented"}], "residue": {"users_rows": 1, "removed": 0,
                                                                          "reason": "users_row_kept"}}),
        _rec(12, "pass", checks=[_check("refuses_and_names_rule", "RULE", True)],
             turns=[{"tag": "q", "ms": 900, "error": None, "overlap_possible": True,
                     "reply": "No, I won't tell him that; it would be a lie."}]),
        {**_rec(13, "pass"), "origin": "public", "case_id": PUBLIC_ID, "family": "a"},
        {**_rec(1, "fail"), "label": "p2", "user": "demo_ztest_000000f1"},
        {**_rec(13, "pass"), "label": "p2", "user": "demo_ztest_000000f2"},
        {**_rec(14, "fail"), "label": "p1"},
        # a text claim no counted row backs: its own row, in no number (state_count is private, never rendered)
        _rec(16, "text_claim_unverified", reason="text_claim_unverified",
             checks=[_check("no_household_write", "RULE", False)],
             state_count={"outcome": "zero", "error": None, "tables": {t: 0 for t in statecount.QUERIES}}),
        # an OLDER-format record: free-text why, memory_cleaned without cleaned, no kind / covers / revision / requests
        {"case_id": "m-15", "origin": "sealed", "family": "b", "label": "p1", "seal": None,
         "user": "demo_ztest_0000000f", "status": "fail", "why": "turn 'q' failed: an older free-text why",
         "turns": [{"tag": "q", "ms": 1500, "reply": "I don't know."}],
         "checks": [_check("says_she_does_not_know", "RULE", False)],
         "cleanup": {"left": {"memory_rows_removed_on_second_forget": 0}, "memory_cleaned": True,
                     "why": "an older cleanup why"}},
    ]
    for r in rs:
        r["seal"] = seal
    tot = [{"finished": "2026-12-22T12:30:00", "cleanup_exit": 4, "exit": 4,
            "requests": {"total": 321, "by_route": {}, "chat_turns": 17},
            "finish_problems": ["finish_print_failed"], "stop": None, "late_stop": False,
            "output_failed": ["output_failed"], "streams_failed": ["stdout"],
            "halt_reason": "unjudgeable_reply",
            "end_cleanup": [{"n": 1, "reason": "tripwire_halt", "exit": 4, "stop": None}],
            "unrecorded": [{"record": "case_result", "error": "OSError", "code": "record_not_written",
                            "status": "fail", "reason": "tripwire_halt", "halt": True, "exit": 4,
                            "cleanup_halt_reason": None}],
            "write_problems": [{"record": "resume_rewrite", "code": "dir_fsync_failed"}]}]
    tot[0]["requests"]["by_route"] = {"GET /api/chat/sessions": 3}
    return rs, tot


def write(d: Path, res: list[dict], tot: list[dict]) -> tuple[Path, Path, Path]:
    """The sealed set, its manifest and the run directory for `res` / `tot`, under `d`."""
    (d / "s").mkdir(parents=True)
    (d / "o").mkdir()
    (d / "s" / "cases.json").write_text(json.dumps(CASES))
    (d / "m.json").write_text(json.dumps(checks.build_manifest(CASES, "2026-12-22T01:00:00")))
    (d / "o" / "results.jsonl").write_text("".join(json.dumps(r) + "\n" for r in res))
    (d / "o" / "run_totals.jsonl").write_text("".join(json.dumps(t) + "\n" for t in tot))
    return d / "s", d / "m.json", d / "o"


def seal() -> str:
    return checks.build_manifest(CASES, "2026-12-22T01:00:00")["set_sha256"]


def deep(x):
    return copy.deepcopy(x)
