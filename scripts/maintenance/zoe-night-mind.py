#!/usr/bin/env python3
"""Run Zoe's NIGHT MIND (the nightly reflection pass, services/zoe-data/night_mind.py) as a STANDALONE process.

The same code the nightly digest calls (``memory_digest.run_memory_digest`` -> ``night_mind.run_for_user``), runnable on its own so a bigger model can do
the night's reflection in a window of its own (the 12B at 16k / 32k on :11500) and so one member / one day can be re-run by hand.

    zoe-night-mind.py --model-url http://127.0.0.1:11500/v1 --ctx-tokens 16384 --all-members            # the night, enforce
    zoe-night-mind.py --model-url ... --ctx-tokens 16384 --user alice --date 2026-10-08 --dry-run        # calls + checks, NOTHING written
    zoe-night-mind.py --model-url ... --ctx-tokens 16384 --cells                                          # score the K cells (lab) on that model

CONTRACT (the 12B night-window agent codes against this; docs/knowledge/night-mind.md has the same text)
-------------------------------------------------------------------------------------------------------
Flags
  --model-url URL      the llama-server (``http://127.0.0.1:11500/v1`` or without /v1). Default: $ZOE_NIGHT_MIND_URL, else $GEMMA_SERVER_URL.
                       Loopback only unless --allow-remote.
  --model-name NAME    the model name sent in the request (default $ZOE_NIGHT_MIND_MODEL / $MEMORY_DIGEST_MODEL).
  --ctx-tokens N       the server's context size (default 8192). The chunk budget derives from it: 2,400 turn-tokens at 8k, proportionally more
                       (16k -> 4,800, 32k -> 9,600), capped so prompt + output stay inside N.
  --chunk-tokens N     override the derived chunk budget.   --max-calls N   model calls per member per night (default 7 = 6 MOMENTS + 1 THREADS).
  --decode-tok-s X     the server's measured decode rate (default 8.0, env ZOE_NIGHT_MIND_DECODE_TOK_S).
  --prefill-tok-s X    the server's measured prompt rate (default 650, env ZOE_NIGHT_MIND_PREFILL_TOK_S). The HTTP budget of EVERY call (members and --cells alike) is
                       prompt_tokens/prefill + max_tokens/decode + 20 s, at least 30 s; a timeout is logged as ``status=llm_timeout budget_s=...``. The 12B window measured
                       prefill 136 / decode 3.62: pass both or the 4B's constants under-size the budget ~2x.
  --user ID | --all-members   one member, or every chat-turn owner minus synthetic ids (--allow-synthetic keeps the demo ids).
  --date YYYY-MM-DD    reflect on that Zoe-local day (00:00-24:00). Default: the digest's rolling lookback (the last ~30 h).
  --dry-run            run every call and check, write NOTHING (mode shadow). Without it: mode enforce. (--mode shadow|enforce overrides.)
  --transcript-file F  synthetic runs without Postgres: a JSON list of {"id","text","at"} (turns of ONE member, given by --user).
  --cells              do not touch any member: score the reflection cells K1-K12 (the lab, scratch stores) against --model-url and print the counts.
  --only K9,K10        with --cells: run just these cells (K9f = the flat week); the others are neither run nor reported. The output is still the one JSON line.
  --runs N             with --cells: run the whole set N times (default 3) and report the MAJORITY verdict of every cell plus its per-run votes. One run of a cell is one sample
                       of a model that samples (the same cell scored PASS and FAIL on the same 4B within an hour); a verdict is PASS only if a strict majority of the runs that
                       produced one passed (a tie is FAIL; an ERROR is a vote against). Each run pins ``--cell-temperature`` and a seed (``--cell-seed`` + the run index): llama.cpp takes both
                       per request, so a run is reproducible and the member pass keeps its production temperature. ``cells.votes`` = {K9: [PASS, FAIL, PASS]}, ``cells.runs`` = the per-run objects.
  --seed SEED          with --cells: the lab corpus seed (default zmb-v1; a held-out corpus is any other string, e.g. zmb-nightheldout-20261010).
  --trace FILE         with --cells ONLY (refused otherwise: it records prompts and replies): JSONL, one record per model call (``kind=call``: messages, reply), per pass (``kind=plan``: groups, threads,
                       mention days, changes) and per cell (``kind=cell_end``: verdict, probes, final threads + changes); every record carries ``run`` and ``cell``.
  --cell-temperature T / --cell-seed N  with --cells: the sampling of the cells' calls (default 0.1 = the production temperature; seed 1000 + the run index).
  --cell-budget S      with --cells: the seconds this whole process may take (the window passes what its cap leaves, minus a grace). Before each cell the CLI asks
                       ``zmb.cells_budget.fits_next`` (time spent + the cell's expected time x1.25, from the measured --decode-tok-s / --prefill-tok-s); a cell that would
                       overrun is NOT started: it and every later one is reported ``SKIP`` with its reason in ``cells.reasons`` and listed in ``cells.skipped_budget``, and the
                       JSON is printed with the verdicts so far (a kill by the caller's watchdog prints nothing). Each finished cell also logs one stderr line,
                       ``NIGHT_CELL id=K1 verdict=PASS wall_s=.. run=0`` (``run`` = the run index), so a killed run still leaves its verdicts in the log and the window can rebuild each cell's majority. 0 / absent = no budget.
Output
  ONE JSON object on stdout, ONE compact line (``--pretty`` indents it; the window parses either), logs go to stderr:
    {"status": "ok"|"nothing_to_do"|"llm_unreachable"|"error"|"load_error", "mode", "dry_run", "model_url", "model", "ctx_tokens", "chunk_budget", "max_calls", "date",
     "members": [{"user_id", "status", "turns_in", "turns_dropped_routine", "turns_skipped_cap", "chunks", "calls", "calls_invalid", "moments_proposed",
                  "moments_verified", "moments_held", "observations_written", "observations_pending", "threads_created", "threads_updated",
                  "prompt_tokens", "completion_tokens", "wall_s", "written", "skipped_reason"?, "error"?}],
     "totals": {"members", "calls", "prompt_tokens", "completion_tokens", "wall_s", "observations_written", "observations_pending", "calls_invalid",
                "completion_tokens_per_wall_s", "members_written"},
     "members_written": N, "members_total": M,      (members whose pass committed rows / members the run reached: partial completion is visible here)
     "cells": {"K1": "PASS", ..., "pass", "fail", "skip", "error", "k1": {"judged", "true", "false"}, "evidence": {"K9": [<what the failed cell scored>]}}      (only with --cells)}
Exit codes: 0 ok / nothing to do, 1 error or load_error (a member's transcript could not be READ: that member's status is ``load_error``, counted in ``totals.load_errors``, never ``quiet_day``; a pool that cannot open or list the members gives status ``load_error`` with ``setup_error`` = the exception class, no members), 2 the model is unreachable. The "nothing was written" guarantee is PER MEMBER: each member's night is computed in memory
and committed at the end of that member, and the server is probed first. With --all-members an earlier member's committed night stays when a later member
fails or the server drops, so exit 2 / 1 can follow earlier writes: read ``members_written`` / ``members_total`` in the JSON (and stderr's exit-2 line) for how far it got.
Never prints environment, tokens or the text of what the owner said (counts and ids only).
"""
from __future__ import annotations

import argparse
import asyncio
import datetime as dt
import json
import os
import pathlib
import sys
import time

_STARTED = time.monotonic()          # the --cell-budget clock starts with the process: imports and the lab world are part of what the window's cap pays for

REPO = pathlib.Path(__file__).resolve().parents[2]
sys.path.insert(0, str(REPO / "services" / "zoe-data"))


def build_parser() -> argparse.ArgumentParser:
    ap = argparse.ArgumentParser(description="Zoe's night mind as a standalone process (the contract is in this file's docstring)")
    ap.add_argument("--model-url", default="")
    ap.add_argument("--model-name", default="")
    ap.add_argument("--ctx-tokens", type=int, default=8192)
    ap.add_argument("--chunk-tokens", type=int, default=0)
    ap.add_argument("--max-calls", type=int, default=0)
    ap.add_argument("--decode-tok-s", type=float, default=0.0)
    ap.add_argument("--prefill-tok-s", type=float, default=0.0)
    ap.add_argument("--think-tokens", type=int, default=0, help="a thinking model's room in each chunk's sizing (the night window passes the proxy's room on a thinking night; 0 = unchanged)")
    who = ap.add_mutually_exclusive_group()
    who.add_argument("--user", default="")
    who.add_argument("--all-members", action="store_true")
    ap.add_argument("--allow-synthetic", action="store_true", help="include synthetic / demo ids (never in a real night)")
    ap.add_argument("--allow-remote", action="store_true", help="allow a non-loopback --model-url (the box's rule is: nothing leaves it)")
    ap.add_argument("--date", default="")
    ap.add_argument("--dry-run", action="store_true")
    ap.add_argument("--only", default="", help="with --cells: run only these cells, comma separated (K9,K9f,K10); the others are not run and not reported")
    ap.add_argument("--mode", choices=("shadow", "enforce"), default="")
    ap.add_argument("--transcript-file", default="")
    ap.add_argument("--cells", action="store_true")
    ap.add_argument("--runs", type=int, default=3, help="--cells: run the set N times and report the majority verdict + the per-run votes (default 3)")
    ap.add_argument("--cell-temperature", type=float, default=None, help="--cells: sampling temperature of the cells' calls (default: the production temperature, 0.1)")
    ap.add_argument("--cell-seed", type=int, default=1000, help="--cells: seed of run 0 (run i uses seed + i): llama.cpp takes a seed per request, so a run reproduces")
    ap.add_argument("--cell-budget", type=float, default=0.0, help="--cells: total seconds for this process; a cell that would overrun is skipped, not killed mid-way (0 = none)")
    ap.add_argument("--seed", default="zmb-v1", help="--cells: the corpus seed")
    ap.add_argument("--trace", default="", help="--cells only (the lab's invented household, never a member): write every model call's prompt and reply, each pass's threads + changes and each cell's final "
                    "threads/changes to FILE as JSONL (truncated at start)")
    ap.add_argument("--pretty", action="store_true", help="indent the stdout JSON for reading by eye (default: ONE compact line, which is what the 12B window parses)")
    return ap


def _loopback(url: str, allow_remote: bool) -> str:
    import ipaddress
    import urllib.parse

    host = urllib.parse.urlparse(url).hostname or ""
    try:
        ok = host == "localhost" or ipaddress.ip_address(host).is_loopback
    except ValueError:
        ok = False
    if not ok and not allow_remote:
        raise SystemExit(f"refusing the non-loopback --model-url {url!r} (use --allow-remote only if the owner said so)")
    return url


def _transcript_from_file(path: str):
    import memory_digest

    raw = json.loads(pathlib.Path(path).read_text(encoding="utf-8"))
    turns = [(str(t["id"]), str(t["text"])) for t in raw]
    times = [str(t.get("at") or "") for t in raw]
    return memory_digest.Transcript("\n".join(t for _i, t in turns), turns, times)


def _day_bounds(day: str) -> "tuple[str, str]":
    from time_utils import zoe_timezone

    d = dt.date.fromisoformat(day)
    tz = zoe_timezone()
    start = dt.datetime(d.year, d.month, d.day, tzinfo=tz)
    return start.isoformat(), (start + dt.timedelta(days=1)).isoformat()


def _loader(args, db_ctx):
    """The member's transcript reader: ``async (uid) -> Transcript | ""``. ``""`` is a read that found no turns; a failed read RAISES ``memory_digest.TranscriptLoadError``."""
    async def load(uid: str):
        if args.transcript_file:
            return _transcript_from_file(args.transcript_file)
        import memory_digest as md

        try:
            async with db_ctx[0]() as db:
                if args.date:
                    start, end = _day_bounds(args.date)
                    return await md.load_day_messages(uid, start, end, db=db)
                return await md._load_todays_messages(uid, db)
        except md.TranscriptLoadError:
            raise
        except Exception as exc:      # the pool could not hand out a connection (exhausted / down): raised by ``__aenter__``, OUTSIDE the loaders' own try
            raise md.TranscriptLoadError(exc) from exc
    return load


async def reflect_member(uid: str, load, nm, svc, cfg, mode: str, night_date: str) -> dict:
    """ONE member: read the transcript, run the pass. A read that FAILED is ``status: load_error`` (``nm.load_failed``), never the ``quiet_day`` an empty transcript gives."""
    import memory_digest as md

    try:
        transcript = await load(uid)
    except md.TranscriptLoadError as exc:
        return nm.load_failed(uid, exc, force_mode=mode)
    return await nm.run_for_user(uid, transcript, svc, force_mode=mode, cfg=cfg, night_date=night_date)


async def run_members(args, cfg, mode: str) -> dict:
    """The member loop. Returns the summary dict (without ``status``)."""
    import night_mind as nm

    members: "list[dict]" = []
    svc = None
    db_ctx = None
    try:
        if not args.transcript_file:
            from db_pool import close_pool, get_db_ctx, init_pool

            try:
                await init_pool()
            except Exception as exc:  # noqa: BLE001 - no pool: no member can be read; report it, do not die without the summary
                return {"members": [], "setup_error": type(exc).__name__}
            db_ctx = (get_db_ctx, close_pool)
        from memory_service import get_memory_service

        svc = get_memory_service()
        users: "list[str]"
        if args.transcript_file:
            users = [args.user or "demo_night_file"]
        elif args.user:
            users = [args.user]
        else:
            import memory_digest as md
            from user_filters import drop_synthetic_users

            try:
                async with db_ctx[0]() as db:
                    users = await md._list_user_ids(md._message_owner_users_sql(today_only=False), db=db)
            except Exception as exc:  # noqa: BLE001 - cannot list the members: nothing was read, and that is not "nothing to do"
                return {"members": [], "setup_error": type(exc).__name__}
            if not args.allow_synthetic:
                users = drop_synthetic_users(users, pass_name="night_mind", log=None)
        for uid in users:
            res = await reflect_member(uid, _loader(args, db_ctx), nm, svc, cfg, mode, args.date or "")
            members.append({k: v for k, v in res.items() if isinstance(v, (int, float, str, bool)) and k != "mood"})
            if res.get("status") == "llm_unreachable":
                break
        if mode == "enforce" and db_ctx is not None:
            # INSIDE the pool's lifetime: now_card.SqlStore writes through get_db_ctx, and the finally below closes the pool
            await rebuild_now_cards(members)
    finally:
        if db_ctx is not None:
            await db_ctx[1]()
    return {"members": members}


async def rebuild_now_cards(members: "list[dict]") -> None:
    """Tonight's threads into tomorrow's now card (services/zoe-data/now_card.py; deterministic, a no-op while ZOE_MEMORY_NOW_CARD is
    off). The card is a derived view: a failure is printed, the night's own result stands."""
    try:
        import now_card

        built = await now_card.rebuild_all([m.get("user_id") for m in members if m.get("user_id")])
        print(f"NOW_CARD_REBUILD members={len(built)} ok={sum(1 for v in built.values() if v == 'ok')}", file=sys.stderr)
    except Exception as exc:  # noqa: BLE001
        print(f"NOW_CARD_REBUILD failed ({type(exc).__name__})", file=sys.stderr)


def totals(members: "list[dict]") -> dict:
    keys = ("calls", "prompt_tokens", "completion_tokens", "wall_s", "observations_written", "observations_pending", "calls_invalid", "moments_verified")
    t = {k: round(sum(float(m.get(k) or 0) for m in members), 2) for k in keys}
    for k in keys:
        if k != "wall_s":
            t[k] = int(t[k])
    t["members"] = len(members)
    t["load_errors"] = sum(1 for m in members if m.get("status") == "load_error")      # members whose transcript could not be READ (not quiet days)
    t["completion_tokens_per_wall_s"] = round(t["completion_tokens"] / t["wall_s"], 2) if t["wall_s"] else None
    return t


def written_tally(members: "list[dict]") -> "tuple[int, int]":
    """(members whose pass committed rows, members reached). ``written`` is the pass's own count of committed observations."""
    done = sum(1 for m in members if int(m.get("written") or 0) > 0 or int(m.get("observations_written") or 0) > 0)
    return done, len(members)


def run_cells_once(args, url: str, cfg, run_idx: int = 0) -> dict:
    """ONE run of the reflection cells K1-K12 (the lab: scratch stores, synthetic household) against the model at ``url``. Touches no member.
    The run's calls carry ``cfg.temperature`` and the seed ``--cell-seed + run_idx``."""
    sys.path.insert(0, str(REPO / "scripts" / "perf"))
    import logging

    from zmb import cells as cellmod, cells_budget, spec, world
    from zmb.arms.z0 import Z0Arm

    base = url[:-3] if url.rstrip("/").endswith("/v1") else url
    arm = Z0Arm(name="Z0n", night=True, night_url=base.rstrip("/"), night_model=args.model_name, night_ctx=args.ctx_tokens,
                night_decode_tok_s=cfg.decode_tok_s, night_prefill_tok_s=cfg.prefill_tok_s,
                night_temperature=cfg.temperature, night_seed=int(getattr(args, "cell_seed", 1000)) + int(run_idx))
    w = world.make_world(args.seed)
    out: dict = {}
    reasons: dict = {}
    k1: dict = {}
    evidence: dict = {}
    skipped: "list[str]" = []
    cell_calls: dict = {}
    only = {x.strip().upper() for x in str(getattr(args, "only", "") or "").split(",") if x.strip()}      # "K9,K10" -> {"K9", "K10"}; "K9F" is the flat week
    import night_mind as _nm

    trace_path = str(getattr(args, "trace", "") or "")
    ctx: dict = {"cell": None}
    trace_f = open(trace_path, "a", encoding="utf-8") if trace_path else None      # lab corpus only: ``amain`` refuses --trace without --cells

    def emit(rec: dict) -> None:
        if trace_f is not None:
            trace_f.write(json.dumps({"run": run_idx, "cell": ctx["cell"], "t": round(time.monotonic() - _STARTED, 1), **rec}, default=str, sort_keys=True) + "\n")
            trace_f.flush()
    prev_trace = _nm.set_trace(emit if trace_f is not None else None)
    try:
        for c in (c for c in spec.load_cells() if c.axis == "reflection"):
            key = c.id.split(".")[0] + ("f" if c.id.endswith("flat_week") else "")
            if only and key.upper() not in only:
                continue                                         # --only: a cell that was not asked for is neither run nor reported
            if skipped or not cells_budget.fits_next(time.monotonic() - _STARTED, args.cell_budget, key, cfg.decode_tok_s, cfg.prefill_tok_s):
                skipped.append(key)                              # once one cell is out, every later one is (a prefix of the order, as the window planned it)
                out[key] = "SKIP"
                reasons[key] = f"cell_budget: {time.monotonic() - _STARTED:.0f} s of {args.cell_budget:.0f} s spent, this cell needs ~{cells_budget.cell_expected_s(key, cfg.decode_tok_s, cfg.prefill_tok_s):.0f} s"
                logging.getLogger(__name__).info("NIGHT_CELL id=%s verdict=SKIP wall_s=0 run=%d reason=cell_budget", key, run_idx)
                continue
            t_cell = time.monotonic()
            before = dict(arm.night_totals)
            ctx["cell"] = key
            o = cellmod.run_cell(c.rendered(w), w, arm)
            if trace_f is not None:
                try:
                    emit({"kind": "cell_end", "verdict": o.verdict, "reason": o.reason, "probes": o.evidence.get("probes") or [],
                          "threads": [{k: t.get(k) for k in ("id", "title", "status", "first_day", "last_day", "mentions_n", "anchors")} for t in arm.threads()], "changes": arm.changes()})
                except Exception as exc:  # noqa: BLE001 - the trace never decides a verdict
                    try:
                        emit({"kind": "cell_end", "verdict": o.verdict, "trace_error": type(exc).__name__})
                    except Exception:  # noqa: BLE001 - a sink that stopped accepting writes must not lose the finished cell's vote
                        logging.getLogger(__name__).debug("trace sink failed on the cell_end fallback; the verdict is kept", exc_info=True)
            cell_calls[key] = {n: int(arm.night_totals.get(n, 0) - before.get(n, 0)) for n in ("moments_calls", "threads_calls")}      # measured, not guessed: cells_budget.CELL_CALLS is checked against it
            out[key] = o.verdict
            logging.getLogger(__name__).info("NIGHT_CELL id=%s verdict=%s wall_s=%.1f run=%d", key, o.verdict, time.monotonic() - t_cell, run_idx)
            if o.verdict in ("FAIL", "ERROR"):
                evidence[key] = o.evidence.get("probes") or []        # the numbers a failed cell scored (counts and the lab's invented names, never household text): diagnosing a FAIL no longer needs a re-run by hand
            if o.verdict in ("ERROR", "SKIP") and o.reason:
                reasons[key] = o.reason                           # an ERROR names WHY (e.g. ``... status=llm_timeout budget_s=148.0``), never a bare verdict
            if c.id.startswith("K1."):
                ev = ((o.evidence.get("probes") or [{}])[0]).get("observations_judged") or {}
                k1 = {"judged": ev.get("decidable", ev.get("n")), "true": ev.get("true"), "false": ev.get("false"), "observations": ev.get("observations")}
    finally:
        _nm.set_trace(prev_trace)
        if trace_f is not None:
            try:
                trace_f.close()
            except Exception:  # noqa: BLE001 - closing the trace (its last flush) must never lose the run's verdicts
                logging.getLogger(__name__).debug("trace file close failed; the verdicts are kept", exc_info=True)
        totals_seen = dict(arm.night_totals)
        arm.close()
    verdicts = list(out.values())
    out.update({"pass": verdicts.count("PASS"), "fail": verdicts.count("FAIL"), "skip": verdicts.count("SKIP"), "error": verdicts.count("ERROR"), "k1": k1,
                "reasons": reasons, "evidence": evidence, "model_totals": totals_seen, "skipped_budget": skipped, "cell_calls": cell_calls,
                "wall_s": round(time.monotonic() - _STARTED, 1)})
    return out


def majority(votes: "list[str]") -> str:
    """The verdict of one cell over its runs. SKIP votes (a cell the budget did not start) are not votes. PASS needs a STRICT majority of the voting runs - a tie is FAIL,
    and an ERROR counts against - so the bar is never lower than a single run's; all SKIP -> SKIP; only ERROR/SKIP and no FAIL -> ERROR."""
    cast = [v for v in votes if v != "SKIP"]
    if not cast:
        return "SKIP"
    if cast.count("PASS") * 2 > len(cast):
        return "PASS"
    return "ERROR" if cast.count("FAIL") == 0 else "FAIL"


def run_cells(args, url: str, cfg) -> dict:
    """``--cells``: ``--runs`` runs of K1-K12, aggregated to the MAJORITY verdict of each cell with its per-run votes (``votes``) and every run's own object (``runs``).
    One run (``--runs 1``) reports exactly what ``run_cells_once`` does. The ``--cell-budget`` clock is the whole process's, so a later run only starts the cells that still fit."""
    n = max(1, int(getattr(args, "runs", 1) or 1))
    runs = []
    for i in range(n):
        t_run = time.monotonic()
        runs.append(run_cells_once(args, url, cfg, i))
        runs[-1]["run_wall_s"] = round(time.monotonic() - t_run, 1)
    if n == 1:
        r = runs[0]
        r.update({"runs_n": 1, "votes": {k: [v] for k, v in r.items() if isinstance(v, str) and k.startswith("K")}, "cell_calls": [r.get("cell_calls") or {}], "temperature": cfg.temperature, "seed_base": int(args.cell_seed)})
        return r
    keys = [k for k in runs[0] if k.startswith("K") and isinstance(runs[0][k], str)]
    votes = {k: [r.get(k, "SKIP") for r in runs] for k in keys}
    out: dict = {k: majority(v) for k, v in votes.items()}
    verdicts = list(out.values())
    mt: dict = {}
    for r in runs:
        for k, v in (r.get("model_totals") or {}).items():
            mt[k] = mt.get(k, 0) + v
    reasons: dict = {}
    for r in runs:                       # the first reason a cell gave (the window reads this by cell key); every run's own are in ``runs[i].reasons``
        for k, v in (r.get("reasons") or {}).items():
            reasons.setdefault(k, v)
    evidence = {f"run{i}.{k}": v for i, r in enumerate(runs) for k, v in (r.get("evidence") or {}).items()}      # what each FAILED vote scored: a majority PASS still shows its failing minority
    out.update({"pass": verdicts.count("PASS"), "fail": verdicts.count("FAIL"), "skip": verdicts.count("SKIP"), "error": verdicts.count("ERROR"),
                "k1": runs[0].get("k1") or {}, "reasons": reasons, "evidence": evidence, "model_totals": mt,
                "skipped_budget": [k for k in keys if any(k in (r.get("skipped_budget") or []) for r in runs)], "runs_n": n, "votes": votes,
                "temperature": cfg.temperature, "seed_base": int(args.cell_seed), "cell_calls": [r.get("cell_calls") or {} for r in runs],
                "runs": [{k: v for k, v in r.items() if k.startswith("K") and isinstance(v, str)} | {"wall_s": r.get("run_wall_s"), "reasons": r.get("reasons") or {}, "cell_calls": r.get("cell_calls") or {}} for r in runs],
                "wall_s": round(time.monotonic() - _STARTED, 1)})
    return out


async def amain(argv: "list[str] | None" = None) -> "tuple[int, dict]":
    args = build_parser().parse_args(argv)
    if not args.cells and not (args.user or args.all_members):
        raise SystemExit("one of --user ID, --all-members or --cells is required")
    if args.trace and not args.cells:
        raise SystemExit("--trace records prompts and replies: it is for --cells (the lab's invented household) only, never a member's night")
    if args.trace:
        pathlib.Path(args.trace).write_text("", encoding="utf-8")      # one file per invocation: the runs append to it
    if args.cells or args.transcript_file:
        # the lab pins every per-user store (the palace, the reject ledger, the STT log) to a scratch directory BEFORE any service module is imported, so a
        # synthetic run (--cells, or a --transcript-file of demo turns) can never read or write the household's real stores
        sys.path.insert(0, str(REPO / "scripts" / "perf"))
        from zmb import lab_driver

        lab_driver.pin_scratch_stores()
    import night_mind as nm
    if args.transcript_file:
        import night_store

        night_store.set_backend(night_store.MemoryBackend())      # no Postgres in a synthetic run

    url = _loopback(args.model_url or "", args.allow_remote) if args.model_url else ""
    cfg = nm.config_from_env(url=url, model=args.model_name, ctx_tokens=args.ctx_tokens, max_calls=args.max_calls or None,
                             chunk_tokens=args.chunk_tokens or None, decode_tok_s=args.decode_tok_s or None,
                             prefill_tok_s=args.prefill_tok_s or None, think_tokens=args.think_tokens,
                             temperature=args.cell_temperature if args.cells else None)      # the member pass keeps the production temperature; only the measurement pins its own
    mode = args.mode or ("shadow" if args.dry_run else "enforce")
    if not args.cells and os.environ.get("ZOE_NIGHT_MIND", "").strip().lower() not in ("shadow", "enforce"):
        # THIS process's own env (never the live service's): the day loader (``memory_digest._turn_limit``) reads 600 turns only while the night mind's flag is on, so a CLI that left it
        # unset read the legacy 200 OLDEST turns of a busy day and never saw its end. The CLI runs the pass, so for this process the flag is its mode.
        os.environ["ZOE_NIGHT_MIND"] = mode
    summary: dict = {"status": "ok", "mode": mode, "dry_run": mode == "shadow", "model_url": cfg.url, "model": cfg.model, "ctx_tokens": cfg.ctx_tokens,
                     "chunk_budget": cfg.chunk_budget, "max_calls": cfg.max_calls, "date": args.date or None, "members": [], "totals": {}}
    ok, why = await nm.probe_model(cfg)
    if not ok:
        summary.update(status="llm_unreachable", reason=why, totals=totals([]))
        return 2, summary
    t0 = time.monotonic()
    if args.cells:
        summary["cells"] = await asyncio.to_thread(run_cells, args, cfg.url + "/v1", cfg)      # the lab arm drives its own event loop: not inside this one
        mt = summary["cells"].get("model_totals") or {}
        summary["totals"] = {**totals([mt]), "members": 0, "wall_s": round(time.monotonic() - t0, 2)}      # the counters of every call the cells made, aggregated
        return 0, summary
    res = await run_members(args, cfg, mode)      # rebuilds the now cards itself, while its pool is still open
    if res.get("setup_error"):
        summary["setup_error"] = res["setup_error"]
    summary["members"] = res["members"]
    summary["totals"] = totals(res["members"])
    summary["members_written"], summary["members_total"] = written_tally(res["members"])
    summary["totals"]["members_written"] = summary["members_written"]
    statuses = {m.get("status") for m in res["members"]}
    if "llm_unreachable" in statuses:
        summary["status"] = "llm_unreachable"
        return 2, summary
    if "error" in statuses:
        summary["status"] = "error"
        return 1, summary
    if "load_error" in statuses or summary.get("setup_error"):
        summary["status"] = "load_error"
        return 1, summary
    if not res["members"]:
        summary["status"] = "nothing_to_do"
    return 0, summary


def main(argv: "list[str] | None" = None) -> int:
    import logging

    logging.basicConfig(stream=sys.stderr, level=logging.INFO, format="%(message)s")
    pretty = bool(argv and "--pretty" in argv) if argv is not None else "--pretty" in sys.argv[1:]
    code, summary = asyncio.run(amain(argv))
    if code == 2 and summary.get("members_written"):
        print(f"exit 2: the model went away after {summary['members_written']} of {summary.get('members_total')} members had committed their night "
              f"(those rows stay; the guarantee is per member)", file=sys.stderr)
    tot = summary.get("totals") or {}
    if tot.get("load_errors") or summary.get("setup_error"):                    # the window copies NIGHT_JOB lines from the job log into its report: a failed read must be visible there, not read as a quiet night
        print(f"NIGHT_JOB night_mind load_error members={tot.get('load_errors', 0)}/{tot.get('members')} setup_error={summary.get('setup_error') or '-'} (a transcript read failed: NOT a quiet day; exit {code})", file=sys.stderr)
    print(json.dumps(summary, indent=2 if pretty else None, sort_keys=True, separators=None if pretty else (",", ":")))
    return code


if __name__ == "__main__":
    raise SystemExit(main())
