"""The practice runs' CLIs (dreaming, the digest, the clean read) and the digest's and clean read's entry functions (``night_dry_run``;
the seam and the dreaming cycle: test_night_dry_run.py, whose fakes these reuse): NO write, the same model calls, and in a practice run
each CLI's stdout is exactly its one counts line. Invented placeholder text only."""
from __future__ import annotations

import asyncio
import contextlib
import importlib.util
import sys
import types
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent))
import test_night_dry_run as T  # noqa: E402
from test_night_dry_run import Wrote, _run, armed, world  # noqa: E402,F401 - ``world``: the shared fixture

import db_pool  # noqa: E402
import memory_digest as md  # noqa: E402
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


def test_digest_dry_run_writes_nothing_and_calls_the_model_as_a_real_run(world):
    real, real_writes, real_calls = _run(_digest(False), world, dry=False)
    with nd.scope():
        dry, dry_writes, dry_calls = _run(_digest(True), world, dry=True)
        ledger = nd.summary()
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
        llm_calls.append(len(text))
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
    """The evolution phases make no model call and write proposal rows and the Multica board: a rehearsal skips both, counted by name.
    The control: a real run calls both."""
    calls = []
    cli = _digest_cli(monkeypatch, calls)
    with nd.scope():
        assert asyncio.run(cli.main(False, True)) == 0
    out = capsys.readouterr().out
    assert calls == [] and one_line(out, "digest") and "digest.evolution_measure:1" in out and "digest.evolution_notice:1" in out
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
