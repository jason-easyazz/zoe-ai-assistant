"""The jobs' PRACTICE runs (``night_dry_run``; fakes from test_night_dry_run.py): dreaming, digest, clean read, their entry functions
and CLIs. NO write, the same model prompts as a real run, one counts line on a practice CLI's stdout. Invented placeholder text only."""
from __future__ import annotations

import asyncio
import contextlib
import importlib.util
import os
import sys
import types
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent))
import test_night_dry_run as T  # noqa: E402
from test_night_dry_run import FakeSvc, Wrote, _run, armed, world  # noqa: E402,F401 - ``world``: the shared fixture

from test_memory_authority_matrix import UID as MATRIX_UID, svc  # noqa: E402,F401 - a real MemoryService on an in-memory store
import db_pool  # noqa: E402
import memory_digest as md  # noqa: E402
import memory_service  # noqa: E402
import night_dry_run as nd  # noqa: E402

pytestmark = pytest.mark.ci_safe

UID, REPO = T.UID, T.REPO


def _load_script(name: str, rel: str):
    spec = importlib.util.spec_from_file_location(name, REPO / rel)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def one_line(out: str, job: str) -> bool:
    """A practice CLI's whole stdout: exactly one ``NIGHT_DRY_RUN job=<job>`` line."""
    return out.splitlines() == [out.strip()] and out.startswith(f"NIGHT_DRY_RUN job={job} ")


# ── the digest ─────────────────────────────────────────────────────────────────────────────────────────────────────────

def _digest(dry):
    return lambda: md.run_memory_digest(UID, dry_run=dry)


def _record_prompts(world, monkeypatch):
    """Every model prompt, as TEXT, into ``world.prompts``."""
    world.prompts = []
    inner = md.httpx.AsyncClient

    class Recording(inner):
        async def post(self, url, json=None, **k):
            if isinstance(json, dict) and json.get("messages"):
                world.prompts.append("\n".join(str(m.get("content", "")) for m in json["messages"]))
            return await super().post(url, json=json, **k)
    import httpx
    for mod in (md.httpx, httpx):
        monkeypatch.setattr(mod, "AsyncClient", Recording)


def test_digest_dry_run_writes_nothing_and_calls_the_model_as_a_real_run(world, monkeypatch):
    _record_prompts(world, monkeypatch)
    real, real_writes, real_calls = _run(_digest(False), world, dry=False)
    real_prompts, world.prompts[:] = list(world.prompts), []
    with nd.scope():
        dry, dry_writes, dry_calls = _run(_digest(True), world, dry=True)
        ledger = nd.summary()
    assert world.prompts == real_prompts and real_prompts               # the prompts as text, not their labels
    assert real_writes, "control: the real run reaches a writer"
    assert dry_writes == [], dry_writes
    assert dry_calls == real_calls and "facts" in dry_calls
    assert sum(ledger.values()) >= 1 and set(ledger) <= {k for k in ledger if "." in k}
    assert "error" not in dry, dry


def test_digest_negative_control_job_guard_and_door_removed(world, monkeypatch):
    """Take away the digest's own ingest / supersede guards AND the memory door: the writes reach the fake and the dry run is red."""
    real_skip = nd.skip
    monkeypatch.setattr(nd, "skip", lambda kind, n=1: False if kind.startswith("digest.") else real_skip(kind, n))
    monkeypatch.setattr(nd, "read_only_memory", lambda s: s)
    with nd.scope():
        _out, writes, _calls = _run(_digest(True), world, dry=True)
    assert any(w.startswith("svc.") for w in writes), writes


def test_digest_job_guard_alone_holds_without_the_door(world, monkeypatch):
    """Layer 1 on its own: with the memory door removed, the digest's own guards still keep every write from the service."""
    monkeypatch.setattr(nd, "read_only_memory", lambda s: s)
    with nd.scope():
        _out, writes, _calls = _run(_digest(True), world, dry=True)
        ledger = nd.summary()
    assert writes == [] and any(k.startswith("digest.") for k in ledger), (writes, ledger)


def test_digest_door_alone_holds_without_the_job_guards(world, monkeypatch):
    """Layer 2 on its own: with the digest's guards removed, the memory door refuses (and counts) every service write."""
    real_skip = nd.skip
    monkeypatch.setattr(nd, "skip", lambda kind, n=1: False if kind.startswith("digest.") else real_skip(kind, n))
    with nd.scope():
        _out, writes, _calls = _run(_digest(True), world, dry=True)
        ledger = nd.summary()
    assert writes == [] and any(k.startswith("memory.") for k in ledger), (writes, ledger)


def test_digest_transcript_redaction_is_skipped(world, monkeypatch):
    calls = []
    import forget_redact
    import memory_forget_cascade

    async def sweep(*a, **k):
        calls.append("sweep")

    async def retry(*a, **k):
        calls.append("retry")
    monkeypatch.setattr(forget_redact, "sweep_transcripts", sweep)
    monkeypatch.setattr(memory_forget_cascade, "retry_pending", retry)
    with nd.scope():
        asyncio.run(md._redact_forgotten_transcript(UID))
    assert calls == []
    asyncio.run(md._redact_forgotten_transcript(UID))
    assert calls == ["sweep", "retry"], "control: a real run sweeps"


# ── the clean read ─────────────────────────────────────────────────────────────────────────────────────────────────────

def _clean_read(world, monkeypatch, dry):
    import omi_recordings
    import omi_repass_clean as orc

    world.conn.rows = {"FROM omi_segments s JOIN omi_recordings": [("seg-1", UID, "so um we went to the the shops today", False),
                                                                    ("seg-2", UID, "and then we had lunch by the river", False)]}

    async def same(_uid, text, strict=False):
        return text
    monkeypatch.setattr(omi_recordings, "_redact_forgotten", same)
    llm_calls = []

    async def llm(text):
        llm_calls.append(text)                          # the text the model would read, not its length
        return text

    @contextlib.asynccontextmanager
    async def factory():
        yield db_pool.AsyncpgCompat(world.conn)
    world.rec.writes.clear()
    world.rec.raising = dry
    with armed():
        out = asyncio.run(orc.run(llm=llm, db_factory=factory, dry_run=dry))
    return out, list(world.rec.writes), llm_calls


def test_clean_read_dry_run_updates_nothing(world, monkeypatch):
    real, real_writes, real_calls = _clean_read(world, monkeypatch, False)
    with nd.scope():
        dry, dry_writes, dry_calls = _clean_read(world, monkeypatch, True)
    assert real_writes == ["db.update.omi_segments"] * 2, "control: the real run updates both segments"
    assert dry_writes == []
    assert dry_calls == real_calls
    assert dry["dry_run"] is True and dry["would_write"] == 2 and dry["turns"] == real["turns"]
    assert "dry_run" not in real


def test_clean_read_negative_controls(world, monkeypatch):
    """The job guard alone holds (the door counts nothing); the door alone holds (the guard removed); both removed: the UPDATE lands."""
    real_skip = nd.skip
    monkeypatch.setattr(nd, "skip", lambda kind, n=1: False if kind == "db.update.omi_segments" else real_skip(kind, n))
    with nd.scope():
        _out, writes, _ = _clean_read(world, monkeypatch, True)
        assert writes == [] and nd.summary() == {"db.update.omi_segments": 2}, "the database door holds without the job guard"
    monkeypatch.setattr(db_pool, "_dry_run_refuses", lambda _sql: False)
    with nd.scope(), pytest.raises(Wrote):
        _clean_read(world, monkeypatch, True)


# ── dreaming ───────────────────────────────────────────────────────────────────────────────────────────────────────────

def _dream(dry):
    return lambda: md.run_dreaming_cycle(UID, run_agent_sync_phase=True, dry_run=dry)


def pin_day(monkeypatch, sunday: bool) -> None:
    """The REAL weekly-night rule, on a pinned clock: noon UTC on Sunday 2026-12-13 or Wednesday 2026-12-16, household zone UTC."""
    import datetime as dtm

    real = dtm.datetime
    instant = real(2026, 12, 13 if sunday else 16, 12, 0, tzinfo=dtm.timezone.utc)

    class Clock(real):
        @classmethod
        def utcnow(cls):
            return instant.replace(tzinfo=None)

        @classmethod
        def now(cls, tz=None):
            return instant.astimezone(tz) if tz else instant.replace(tzinfo=None)
    monkeypatch.setenv("ZOE_TIMEZONE", "UTC")
    monkeypatch.setattr(dtm, "datetime", Clock)


@pytest.fixture(params=[False, True], ids=["weekday", "sunday"])
def dreaming(world, monkeypatch, request):
    pin_day(monkeypatch, request.param)
    world.day = "sunday" if request.param else "weekday"
    for i in range(5):                                 # one concept cluster: the weekly synthesis makes its model call and ingests
        world.col.rows[f"garden-{i}"] = (f"User planted row {i} of beans.", {"user_id": UID, "status": "approved", "concept_tags": "garden"})
    _portrait_world(world, monkeypatch)
    import agent_sync

    async def none():
        return []

    async def no():
        return False
    for name in ("_collect_mcp_tools", "_collect_openclaw_skills", "_collect_ui_pages"):
        monkeypatch.setattr(agent_sync, name, none)
    monkeypatch.setattr(agent_sync, "_brain_registers_web_search", no)
    monkeypatch.setattr(agent_sync, "_patch_hermes_soul", lambda *a, **k: (_ for _ in ()).throw(Wrote("file:soul")))
    return world


def _portrait_world(world, monkeypatch):
    """The fake store serves ``load_for_prompt`` from its rows (the real ranking), a real ingest stores its row, prompts are recorded as text."""
    _record_prompts(world, monkeypatch)

    async def load_for_prompt(user_id, limit=20, **_k):
        rows = [memory_service.MemoryRef(i, t, dict(m)) for i, (t, m) in world.col.rows.items() if m.get("user_id") == user_id]
        return nd.rank_for_prompt(rows, user_id, limit)

    async def ingest(text, user_id=None, **k):        # the real ingest's shape: its final write goes through guarded_write
        import erase_watermark as ew
        rid, md = f"new-{len(world.col.rows)}", {"user_id": user_id, "status": "approved", "source": k.get("source") or "",
                                                 "memory_type": k.get("memory_type") or "", "confidence": k.get("confidence", 0.7)}

        async def write():
            world.rec.hit("svc.ingest")
            world.col.rows[rid] = (text, md)
            return [rid]
        await ew.guarded_write(user_id, k.get("source") or "ingest", write, lambda _c: asyncio.sleep(0))
        return memory_service.MemoryRef(rid, text, dict(md))
    world.svc.load_for_prompt, world.svc.ingest = load_for_prompt, ingest
    import user_portrait
    # the portrait's minimum is one above the stored rows: only the night's synthesis insight lets it run (the threshold case)
    monkeypatch.setattr(user_portrait, "_MIN_MEMORIES_FOR_PORTRAIT", sum(1 for _t, m in world.col.rows.values() if m.get("user_id") == UID) + 1)


def test_dreaming_dry_run_writes_nothing_and_makes_the_same_prompts_as_a_real_run(dreaming):
    """Every prompt, as text, matches a real run, the Sunday portrait included. Failing before (36ec56d39): it lacked the insight."""
    rows = dict(dreaming.col.rows)
    real, real_writes, real_calls = _run(_dream(False), dreaming, dry=False)
    real_prompts, dreaming.prompts[:] = list(dreaming.prompts), []
    dreaming.col.rows.clear()
    dreaming.col.rows.update(rows)                     # the store as it was before the real run
    with nd.scope():
        dry, dry_writes, dry_calls = _run(_dream(True), dreaming, dry=True)
        ledger = nd.summary()
    assert dreaming.prompts == real_prompts and bool(real_prompts) is (dreaming.day == "sunday")      # a weekday in this world calls no model
    portrait = [p for p in real_prompts if "deep, warm understanding of a person" in p]
    assert (len(portrait) == 1 and "vegetable garden" in portrait[0]) is (dreaming.day == "sunday")
    assert real_writes, "control: the real run reaches a writer"
    assert dry_writes == [], dry_writes
    sunday = dreaming.day == "sunday"
    assert ("concept" in dry_calls) is sunday and ("synthesis" in dry_calls) is sunday
    assert ("svc.ingest" in real_writes) is sunday, "control: on Sunday the real synthesis ingest succeeds"
    assert sum(ledger.values()) >= 1, ledger


def test_without_the_in_memory_rows_the_sunday_portrait_is_not_made(dreaming, monkeypatch):
    """The negative control (the code before round 3): with refused ingests kept nowhere, the practice Sunday loses the portrait call."""
    if dreaming.day != "sunday":
        pytest.skip("the portrait is a Sunday phase")
    monkeypatch.setattr(nd, "_shadow", lambda ref: None)
    with nd.scope():
        _run(_dream(True), dreaming, dry=True)
    assert not [p for p in dreaming.prompts if "deep, warm understanding of a person" in p]


def test_dreaming_negative_control_guards_and_doors_removed(dreaming, monkeypatch):
    real_skip = nd.skip
    monkeypatch.setattr(nd, "skip", lambda kind, n=1: False if kind.startswith("night_write.") else real_skip(kind, n))
    monkeypatch.setattr(nd, "read_only_memory", lambda s: s)
    monkeypatch.setattr(db_pool, "_dry_run_refuses", lambda _sql: False)          # and the database door (a weekday's writes are SQL)
    monkeypatch.setattr(nd, "read_only_sql", lambda _name, fn: fn)
    with nd.scope():
        _out, writes, _calls = _run(_dream(True), dreaming, dry=True)
    assert writes, "with the night-write guard and the doors gone, the dry run reaches a writer"


@pytest.mark.parametrize("dry", [False, True], ids=["real", "practice"])
def test_dreaming_runs_inside_its_own_night_cycle(world, monkeypatch, dry):
    """``run_dreaming_cycle`` carries ``night_cycle``: its phases see the cycle start. Failing before (ec861bfbc): the decorator was on a day helper."""
    import erase_watermark as ew

    pin_day(monkeypatch, False)
    seen = []

    async def rem(_uid):
        seen.append(ew._cycle.get())
        return {}
    monkeypatch.setattr(md, "_rem_reinforce_pass", rem)
    with nd.scope(dry):
        _run(lambda: md.run_dreaming_cycle(UID, run_agent_sync_phase=False, dry_run=dry), world, dry=dry)
    assert len(seen) == 1 and seen[0] is not None and ew._cycle.get() is None


@pytest.mark.parametrize("dry", [False, True], ids=["real", "practice"])
@pytest.mark.parametrize("sunday", [False, True], ids=["wednesday", "sunday"])
def test_weekly_phases_run_only_on_the_weekly_night(world, monkeypatch, dry, sunday):
    """The function's own day rule decides (no stand-in). Failing before (ec861bfbc): an unawaited coroutine was the day test, so they ran nightly."""
    pin_day(monkeypatch, sunday)
    calls = []

    for name in ("deep_sleep", "synthesis"):
        monkeypatch.setattr(md, f"_{name}_pass", lambda _uid, n=name: asyncio.sleep(0, calls.append(n) or {}))
    with nd.scope(dry):
        _run(lambda: md.run_dreaming_cycle(UID, run_agent_sync_phase=False, dry_run=dry), world, dry=dry)
    assert calls == (["deep_sleep", "synthesis"] if sunday else [])


def test_a_tick_scheduled_inside_a_practice_cycle_never_writes(world, monkeypatch):
    """A search's access tick inside a practice cycle never writes, at return or later. Failing before (42701341): it wrote late."""
    import threading

    class TickSvc(FakeSvc):
        _schedule_tick = memory_service.MemoryService._schedule_tick
        _track_background_task = memory_service.MemoryService._track_background_task

        def __init__(self, *a):
            super().__init__(*a)
            self._background_tasks, self._pending_lock, self._pending_ticks = set(), threading.Lock(), {}

        async def search(self, text, user_id=None, limit=5, **_k):
            self._schedule_tick(user_id, ["today-0"], name="memory_tick_access_search", query=text)
            return []

        async def tick_access(self, user_id, ids, query=None):
            await asyncio.sleep(0.05)
            self._col.update(ids=ids, metadatas=[{}])
    monkeypatch.setattr(memory_service, "_service_singleton", TickSvc(world.rec, world.col))
    pin_day(monkeypatch, False)

    async def rem(uid):
        await memory_service.get_memory_service().search("garden", user_id=uid)
        return {}
    monkeypatch.setattr(md, "_rem_reinforce_pass", rem)
    world.rec.raising = False

    async def go():
        await md.run_dreaming_cycle(UID, run_agent_sync_phase=False, dry_run=True)
        at_return = list(world.rec.writes)
        await asyncio.sleep(0.2)
        return at_return
    with armed():
        at_return = asyncio.run(go())
    assert at_return == [] and world.rec.writes == [] and not nd.active()


def test_reject_ledger_keeps_counts_in_memory(monkeypatch, tmp_path):
    import memory_reject_ledger as rl

    path = str(tmp_path / "ledger.json")
    monkeypatch.setattr(rl, "_MEM", {"h": {"k": 1}})
    with nd.scope():
        rl._flush_locked(path, force=True)
        assert not os.path.exists(path) and rl._MEM == {"h": {"k": 1}} and nd.summary() == {"file.reject_ledger": 1}
    rl._flush_locked(path, force=True)
    assert os.path.exists(path), "control: a real flush writes the file"


# ── the CLIs ──

def test_digest_cli_practice_summary_records_nothing(monkeypatch):
    import memory_metrics as mm

    monkeypatch.setattr(sys, "path", list(sys.path))
    cli = _load_script("night_digest_dry", "scripts/night/jobs/night_digest.py")
    before = dict(mm._LAST_RUN)
    out = cli.dry_summary([{"user_id": UID, "extracted": 2, "new": 0}], input_seen=True)
    assert out["users"] == 1 and out["effect_count"] == 2 and out["verdict"]
    assert dict(mm._LAST_RUN) == before, "the practice summary is computed, never recorded"


def _digest_cli(monkeypatch, calls):
    """night_digest.py's ``main`` with the database, the pass and both evolution phases replaced (each records its call)."""
    import evolution_notice
    import memory_metrics

    monkeypatch.setattr(sys, "path", list(sys.path))
    cli = _load_script("night_digest_evo", "scripts/night/jobs/night_digest.py")

    async def nothing(*_a, **_k):
        return None

    async def passed(*_a, **_k):
        return {"results": [], "input_seen": False}

    def phase(name):
        async def run():
            calls.append(name)
            return {}
        return run
    for k, v in (("init_pool", nothing), ("close_pool", nothing)):
        monkeypatch.setattr(db_pool, k, v)
    monkeypatch.setattr(md, "run_nightly_digest_pass", passed)
    monkeypatch.setattr(memory_metrics, "record_digest_run", lambda *a, **k: {"users": 0, "verdict": "idle"})
    monkeypatch.setattr(evolution_notice, "run_evolution_notice", phase("notice"))
    monkeypatch.setattr(evolution_notice, "run_measure_phase", phase("measure"))
    monkeypatch.setattr(nd, "enable", lambda: None)          # the CLI's process-wide switch: the test holds the mode in a scope instead
    return cli


def test_a_digest_rehearsal_skips_both_evolution_phases_and_counts_each(monkeypatch, capsys):
    """Both evolution phases (no model call; they write proposals and the Multica board) are skipped and counted; a real run calls both."""
    calls = []
    cli = _digest_cli(monkeypatch, calls)
    with nd.scope():
        assert asyncio.run(cli.main(False, True)) == 0
    out = capsys.readouterr().out
    assert calls == [] and one_line(out, "digest") and "digest.evolution_measure:1" in out and "digest.evolution_notice:1" in out and "digest.run_record:1" in out
    assert asyncio.run(cli.main(False, False)) == 0 and calls == ["notice", "measure"]


@pytest.mark.parametrize("dry", [True, False], ids=["practice", "control-real"])
def test_the_clean_read_cli_prints_its_practice_counts_line(monkeypatch, capsys, dry):
    """Failing before (ec861bfbc): the clean read's practice run printed only its NIGHT_JOB line, never the NIGHT_DRY_RUN line the rehearsal reads."""
    monkeypatch.setattr(sys, "path", list(sys.path))
    cli = _load_script("zoe_omi_cleanread_dry", "scripts/maintenance/zoe-omi-cleanread.py")

    async def amain():
        nd.would("db.update.omi_segments", 2) if dry else None
        return 0, {"status": "ok", "turns": 2, **({"dry_run": True, "would_write": 2} if dry else {})}
    monkeypatch.setattr(cli, "amain", amain)
    with nd.scope(dry):
        assert cli.main() == 0
    out = capsys.readouterr().out
    assert (one_line(out, "cleanread") and "would_write=2" in out) if dry else out.startswith("NIGHT_JOB omi_cleanread")


@pytest.mark.parametrize("rel", ["scripts/night/jobs/night_digest.py", "scripts/maintenance/zoe-omi-cleanread.py",
                                 "scripts/maintenance/zoe-nightly-dreaming.py"])
def test_each_cli_has_dry_run_and_enables_it_before_the_pool(rel):
    src = (REPO / rel).read_text(encoding="utf-8")
    assert '"--dry-run"' in src and src.index("night_dry_run.enable()") < src.index("await init_pool()")


# ── the dreaming CLI ───────────────────────────────────────────────────────────────────────────────────────────────────

def _cli(monkeypatch, name="zoe_nightly_dreaming_cli", dreams=(), **patch):
    """The dreaming CLI with its database and phases replaced (``patch``: more attributes to replace)."""
    monkeypatch.setattr(sys, "path", list(sys.path))
    cli = _load_script(name, "scripts/maintenance/zoe-nightly-dreaming.py")

    async def nothing(*_a):
        return None

    async def rows(_db):
        return list(dreams)

    @contextlib.asynccontextmanager
    async def ctx():
        yield object()
    for k, v in (("init_pool", nothing), ("close_pool", nothing), ("get_db_ctx", ctx)):
        monkeypatch.setattr(db_pool, k, v)
    for k, v in {"run_dreaming": rows, "run_music_digest": rows, "surface_count_logs": lambda: None,
                 "memory_quality_snapshot": lambda: {"approved": 1}, **patch}.items():
        monkeypatch.setattr(cli, k, v)
    monkeypatch.setattr(nd, "enable", lambda: None)             # the CLI's process-wide switch: the test holds the mode in a scope instead
    return cli


@pytest.mark.parametrize("dry", [True, False], ids=["practice", "control-real"])
def test_dreaming_cli_practice_run_prints_counts_only(monkeypatch, capsys, dry):
    """A dreaming row can carry memory text (the lint report): a practice run prints counts only. Failing before (ec861bfbc): it printed the rows."""
    cli = _cli(monkeypatch, dreams=[{"user_id": UID, "lint": {"duplicates": [{"text": "invented words about a quokka named Pemberton"}]}}])
    with nd.scope(dry):
        rc = asyncio.run(cli.main(skip_compaction=True, dry_run=dry))
    out = capsys.readouterr().out
    if dry:                                            # stdout is exactly the counts line (round 2: headings, snapshot and progress went there too)
        assert rc == 0 and one_line(out, "dreaming")
    else:
        assert rc == 0 and "1 users processed" in out and "quokka" in out


@pytest.mark.parametrize("advised", [True, False])
def test_compaction_practice_reads_and_decides_but_never_posts(monkeypatch, advised):
    """The practice trigger reads the health and decides; the POST is counted only when a real run sends it. Failing before (ec861bfbc): counted blind."""
    import datetime as dtm

    sent = []

    def api(method, path, timeout):
        sent.append(method)
        return 200, ({"live_rows": 10, "compaction_advised": advised, "tombstone_ratio": 4.0, "threshold": 3} if method == "GET" else {"ok": True})
    cli = _cli(monkeypatch, "zoe_nightly_dreaming_compact", _api=api)
    monkeypatch.delenv("ZOE_MEMORY_INDEX_COMPACT_DAY", raising=False)
    sunday = dtm.datetime(2026, 12, 13, 2, 30)
    with nd.scope():
        assert cli.weekly_index_compaction(sunday) == 0
        assert sent == ["GET"] and nd.summary() == ({"api.compact_index": 1} if advised else {})
    sent.clear()
    assert cli.weekly_index_compaction(sunday) == 0 and sent == (["GET", "POST"] if advised else ["GET"]), "control: the real run posts when advised"


def test_only_compaction_practice_runs_only_the_trigger(monkeypatch, capsys):
    """``--only-compaction --dry-run`` is the practice of ``--only-compaction``: the trigger alone. Failing before (ec861bfbc): it ran the whole dreaming job."""
    ran = []

    async def dreams(_db):
        ran.append("dreaming")
        return []
    cli = _cli(monkeypatch, "zoe_nightly_dreaming_only", run_dreaming=dreams, run_compaction_trigger=lambda: ran.append("trigger") or 0)
    with nd.scope():
        rc = asyncio.run(cli.main(only_compaction=True, dry_run=True))
    out = capsys.readouterr().out
    assert rc == 0 and ran == ["trigger"] and one_line(out, "dreaming")


def test_dreaming_memory_quality_snapshot_appends_nothing(world, monkeypatch, tmp_path):
    monkeypatch.setattr(sys, "path", list(sys.path))     # the script prepends the live checkout's path: keep it out of this session
    cli = _load_script("zoe_nightly_dreaming_dry", "scripts/maintenance/zoe-nightly-dreaming.py")
    fake = types.ModuleType("palace_client")

    class Client:
        def get_collection(self, _name):
            return types.SimpleNamespace(get=lambda include=None: {"metadatas": [{"status": "approved"}, {"status": "pending"}]})
    fake.open_palace_client = lambda _p: Client()
    monkeypatch.setitem(sys.modules, "palace_client", fake)
    monkeypatch.setenv("HOME", str(tmp_path))
    with nd.scope(), armed():
        world.rec.writes.clear()
        entry = cli.memory_quality_snapshot()
        assert world.rec.writes == [] and entry["approved"] == 1 and nd.summary() == {"file.memory_quality_log": 1}
    world.rec.raising = False
    with armed():
        cli.memory_quality_snapshot()
    assert world.rec.writes, "control: a real run appends to the jsonl"


# ── seam checks that live with the jobs (moved from part 1 for its size ceiling) ─────────────────────────────────────────

def test_an_access_tick_is_suppressed_at_its_source():
    """``MemoryService._schedule_tick`` (the real code) starts no task in a practice run and counts the tick."""
    import threading

    svc = types.SimpleNamespace(_background_tasks=set(), _pending_lock=threading.Lock(), _pending_ticks={})
    svc._track_background_task = lambda coro, name: (coro.close(), started.append(name))
    svc._tick_access = svc.tick_access = lambda *a, **k: asyncio.sleep(0)
    started = []
    with nd.scope():
        memory_service.MemoryService._schedule_tick(svc, UID, ["row-1"], name="memory_tick_access_search", query="garden")
        assert started == [] and nd.summary() == {"memory.tick_access": 1}
    memory_service.MemoryService._schedule_tick(svc, UID, ["row-1"], name="memory_tick_access_search", query="garden")
    assert started == ["memory_tick_access_search"], "control: a real read ticks"


def test_a_real_up_to_date_store_is_unchanged_by_a_practice_open(monkeypatch, tmp_path):
    """Real chromadb (skipped without it): a store reopened cold in practice mode keeps every file byte for byte."""
    chromadb = pytest.importorskip("chromadb")
    palace = tmp_path / "palace"
    chromadb.PersistentClient(path=str(palace)).get_or_create_collection("c")
    snap = {p: p.read_bytes() for p in palace.rglob("*") if p.is_file()}
    monkeypatch.setattr(memory_service, "_AUDIT_CLIENTS", {})
    from chromadb.api.shared_system_client import SharedSystemClient
    SharedSystemClient.clear_system_cache()
    with nd.scope():
        memory_service._palace_client(str(palace)).get_collection("c").count()
    assert {p: p.read_bytes() for p in palace.rglob("*") if p.is_file()} == snap

def test_init_pool_is_read_only_only_in_a_practice_run(monkeypatch):
    seen = []

    class Pool:
        def is_closing(self):
            return False

    async def create_pool(*a, **k):
        seen.append(k)
        return Pool()
    monkeypatch.setattr(db_pool.asyncpg, "create_pool", create_pool)
    monkeypatch.setenv("POSTGRES_URL", "postgresql://u@127.0.0.1:9/x")

    async def go():
        monkeypatch.setattr(db_pool, "_pool", None)
        await db_pool.init_pool()
    asyncio.run(go())
    with nd.scope():
        asyncio.run(go())                                 # a scope's first init creates an ORDINARY pool (round 3, fix 6)
    monkeypatch.setattr(nd, "_ENABLED", nd._Run())        # enable(): the whole process
    asyncio.run(go())
    monkeypatch.setattr(db_pool, "_pool", None)
    plain = {"min_size": 2, "max_size": 10, "command_timeout": 30}
    assert seen[0] == seen[1] == plain, "failing before (f8c9f851f): the scope's init cached a read-only global pool"
    assert seen[2]["server_settings"] == {"default_transaction_read_only": "on"}


def test_a_practice_reject_never_reaches_the_process_buffer_or_the_metric(monkeypatch, tmp_path):
    """Failing before (92ae15c35): a practice reject reached the process buffer (flushed later) and the real metric."""
    import memory_metrics
    import memory_reject_ledger as rl

    bumped = []
    monkeypatch.setattr(memory_metrics, "memory_quality_reject_count",
                        types.SimpleNamespace(labels=lambda **k: types.SimpleNamespace(inc=lambda: bumped.append(k))))
    monkeypatch.setattr(rl, "_MEM", {})
    monkeypatch.setattr(rl, "_path", lambda: None)
    with nd.scope():
        rl.record_reject("digest", "dedup")
        assert rl._MEM == {} and bumped == [] and nd.summary() == {"file.reject_ledger": 1}
    rl.record_reject("digest", "dedup")
    assert sum(sum(b.values()) for b in rl._MEM.values()) == 1 and len(bumped) == 1, "control: a real reject is counted"


def test_the_clean_read_reports_a_practice_run_on_every_way_out(monkeypatch):
    """Failing before (92ae15c35): with the feature off (or the pool failing) the practice run's summary lost ``dry_run``."""
    monkeypatch.setattr(sys, "path", list(sys.path))
    cli = _load_script("zoe_omi_cleanread_early", "scripts/maintenance/zoe-omi-cleanread.py")
    monkeypatch.setenv("ZOE_OMI_CLEAN_READ", "off")
    monkeypatch.setattr(nd, "enable", lambda: None)
    with nd.scope():
        rc, summary = asyncio.run(cli.amain(["--dry-run"]))
    assert rc == 0 and summary == {"status": "flag_off", "dry_run": True}


def test_a_practice_connection_whose_read_only_set_fails_is_never_handed_out():
    """Failing before (f8c9f851f): a failed (or cancelled) SET left the connection with its caller, writable."""
    closed = []

    async def refuse(sql):
        raise RuntimeError("set failed")
    conn = types.SimpleNamespace(execute=refuse, terminate=lambda: closed.append("terminated"))
    pool = types.SimpleNamespace(acquire=lambda: asyncio.sleep(0, conn), release=lambda c: asyncio.sleep(0, closed.append("released")),
                                 get_size=lambda: 1, get_idle_size=lambda: 0)
    with nd.scope(), pytest.raises(RuntimeError):
        asyncio.run(db_pool._acquire(pool))
    assert closed == ["terminated", "released"]


@pytest.mark.parametrize("sql", ["SELECT set_config('default_transaction_read_only', 'off', false)", "RESET ALL",
                                 "SELECT nextval('s')", "SELECT setval('s', 1)"])
def test_session_changes_and_sequence_calls_count_as_writes(sql):
    """Failing before (f8c9f851f): ``SELECT set_config(...)`` passed the classifier as a read."""
    assert nd.is_write_sql(sql)


def test_an_in_memory_insight_is_not_served_once_a_source_is_forgotten(dreaming, monkeypatch):
    """A source forgotten before the portrait: its insight is not served (control: without the liveness check it is)."""
    if dreaming.day != "sunday":
        pytest.skip("the portrait is a Sunday phase")
    real_synth = md._synthesis_pass

    async def synth_then_forget(uid):
        out = await real_synth(uid)
        text, meta = dreaming.col.rows["garden-0"]
        dreaming.col.rows["garden-0"] = (text, {**meta, "status": "rejected"})      # the member forgot one source
        return out
    monkeypatch.setattr(md, "_synthesis_pass", synth_then_forget)
    with nd.scope():
        _run(_dream(True), dreaming, dry=True)
    assert not any("vegetable garden" in p for p in dreaming.prompts if "deep, warm understanding of a person" in p)
    dreaming.prompts.clear()
    dreaming.col.rows["garden-0"] = ("User planted row 0 of beans.", {"user_id": UID, "status": "approved", "concept_tags": "garden"})
    monkeypatch.setattr(nd, "_live_sources", lambda svc, uid, ids: set(ids))
    with nd.scope():
        _run(_dream(True), dreaming, dry=True)
    assert any("vegetable garden" in p for p in dreaming.prompts), "control: without the check the forgotten row's insight is served"


@pytest.mark.parametrize("refusal", ["none", "opted_out", "off_the_record", "pii"])
def test_a_practice_row_is_kept_only_when_the_real_ingest_would_store_it(svc, monkeypatch, refusal):
    """The REAL ingest decides (its own opt-out, off-the-record and scrub gates); only its write is skipped. "none" is the control: the
    same call keeps one row, so a refusal that is not honoured fails here. Failing before (4de672ec7): the in-memory path ran its own
    scrub only, so an opted-out or off-the-record insight was kept."""
    import memory_actor
    import memory_provenance

    text = "User's door code is 4321" if refusal == "pii" else "User tends the vegetable garden every weekend morning."
    monkeypatch.setattr(memory_service, "_user_opted_out", lambda _u: asyncio.sleep(0, refusal == "opted_out"))
    monkeypatch.setattr(memory_provenance, "blocks_write", lambda *a: refusal == "off_the_record")

    async def go():
        await nd.ReadOnlyMemory(svc).ingest(text, user_id=MATRIX_UID, source="synthesis", memory_type="insight", confidence=0.85,
                                            status="approved", acting=memory_actor.AUTOMATIC)
        return [row.text for row, _src in nd._run().shadow.get(MATRIX_UID, [])]
    with nd.scope():
        kept = asyncio.run(go())
    assert svc._col.rows == {}, "nothing is written"
    if refusal == "none":
        assert kept == [text]
    elif refusal == "pii":
        assert len(kept) <= 1 and all("4321" not in t for t in kept)        # the real scrub: redacted or refused, never raw
    else:
        assert kept == []


@pytest.mark.parametrize("rel,job", [("scripts/night/jobs/night_digest.py", "digest"), ("scripts/maintenance/zoe-nightly-dreaming.py", "dreaming")])
def test_a_practice_cli_that_raises_still_ends_with_its_counts_line(monkeypatch, capsys, rel, job):
    monkeypatch.setattr(sys, "path", list(sys.path))
    cli = _load_script(f"raises_{job}", rel)

    async def boom(*_a):
        raise RuntimeError("job failed")
    monkeypatch.setattr(cli, "_main", boom)
    with nd.scope(), pytest.raises(RuntimeError):
        asyncio.run(cli.main(False, dry_run=True) if job == "dreaming" else cli.main(False, True))
    assert one_line(capsys.readouterr().out, job)
