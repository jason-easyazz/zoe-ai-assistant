#!/usr/bin/env python3
"""Off-box encrypted backup of the box to a household repo on the411 (architecture deep dive A5, 2026-10-18).

restic writes to a TARGET (``TargetAdapter``: the411 rest-server, default, or a local directory on another device)
and the rest-server runs in APPEND-ONLY mode (the box can add snapshots, never delete them); retention is
applied on the411 by its own prune job (``scripts/setup/offbox-backup/the411/prune.sh``). Runbook, owner steps and
the threat model: ``docs/knowledge/offbox-backup.md``.

TWO KEYS, AND WHY. restic is symmetric: the box must hold a repo key to WRITE. So the box holds a revocable device
key (``restic key add``), never the owner's master password, and everything that holds household words or secrets is
ALSO encrypted with ``age`` to a public recipient whose identity (private key) lives only in the owner's vault
(vault decision O5). A stolen box key or a compromised the411 therefore yields ciphertext for those tiers. The box
refuses to run if an age identity is found in its config directory.

Tiers (one restic snapshot each, tagged ``zoe-<tier>``):

* ``household`` - age-encrypted: the newest on-box Postgres dumps (biometric table data already excluded by
  ``postgres-nightly-backup.sh``) with their manifests, ``pg_dumpall --globals-only``, the newest MemPalace
  tarball, ``~/.zoe`` minus caches, logs, backups, pendant audio and secrets, the voice regression corpus, and the
  HOST sources a dead disk lost even with this backup installed (deep dive 2 S0-8, ``host_household_sources``):
  Home Assistant's config (its root-owned ``.storage`` via the newest helper export), ``services/zoe-data/data/``,
  and the models lock (the panel backup rides in the artefacts tier). Retention one per day for 7
  days and one per week for 35 days, NO monthly: gone within 35 days, the same bound as the on-box backups
  (``docs/knowledge/forget-reach.md``: forgotten means forever). See RETENTION for why it is time-bounded.
* ``secrets`` - age-encrypted: the live checkout's ``.env*`` files (never ``.example`` / ``.bak*``), ``ssl/``,
  ``config/``, ``~/.zoe/env`` and ``~/.zoe/secrets`` (the VAPID key's new home), and the host config that carries
  credentials (``host_secret_sources``): HA ``secrets.yaml``, the systemd user units + drop-ins, the system
  drop-ins, ``~/bin`` and the crontab. Retention 7 / 4 / 6 monthly.
* ``artefacts`` - restic only: the router's lineage checkpoint and stage-2 GGUF (trained on the committed corpus;
  no household words). Retention 7 / 4 / 6 monthly.

age ciphertext is randomised, so a naive nightly re-encryption would defeat restic's de-duplication. The age
MIRROR (``~/.cache/zoe-offbox/stage/<tier>``) keeps one ciphertext file per source file, re-encrypting only what
changed (size + mtime) and deleting what disappeared, so an unchanged corpus costs nothing and a deleted (forgotten)
file is absent from the next snapshot. Mirror names are keyed HMACs of the path; the path map is itself
age-encrypted (``index.json.age``). The stage holds ciphertext only.

Commands (all print no secret; read-only towards the box's data):

    zoe_offbox.py check            # config + tools + guards, no network
    zoe_offbox.py configured       # read-only yes/no for the night flow: exit 0 configured, 6 not configured (no network, no alert)
    zoe_offbox.py plan [--json]    # dry run: what the next backup WOULD send (counts + sizes), no config needed
    zoe_offbox.py drill-key        # OWNER: the drill key (decrypts the drill canary only; never the config dir)
    zoe_offbox.py backup           # nightly: a post-restore stage of the night flow (zoe-offbox-backup.service; no timer since 2026-12-01)
    zoe_offbox.py drill [--force]  # monthly restore + checksum + retention check (zoe-backup-verify)
    zoe_offbox.py restore --identity FILE --tier T --target DIR [--snapshot ID]   # OWNER, disaster recovery

Exit: 0 ok (``backup``: every tier shipped AND verified, ``verify_snapshot``), 1 failure or partial copy (alerted), 2 bad invocation /
not configured, 3 refused quietly (night window; no alert), 4 refused LOUDLY (missing key or target, unsafe config, low memory;
alerted). Nothing was copied on 2, 3 or 4, so none of them is a success to any reader (the unit lists no SuccessExitStatus), and
``last_backup.json`` says ``"ok": false`` for every attempt that did not end 0. ``configured`` alone answers 6 (EXIT_NOT_CONFIGURED) for not configured, so the night flow can SKIP its off-box
stage on a box without it instead of starting a unit that fails every night (2 stays ambiguous with argparse's bad invocation).
"""
from __future__ import annotations

import argparse
import fnmatch
import hashlib
import hmac
import importlib.util
import json
import os
import secrets
import shutil
import socket
import stat
import subprocess
import sys
import tempfile
import time
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Callable, Iterable, Optional

HOME = Path(os.environ.get("HOME", str(Path.home())))
REPO_ROOT = Path(__file__).resolve().parents[2]

# ── Retention: the ONE source of truth. the411's prune.sh carries the same flags; a ci_safe test pins them equal. ──
# household is TIME-bounded, not count-bounded: restic's `--keep-weekly 4` keeps the last 4 weeks THAT HAVE
# snapshots, so after a gap a 7d+4w policy keeps a snapshot of any age (measured in the lab, cell R1b). The
# `--keep-within-*` windows are relative to the NEWEST snapshot, which is right for disaster recovery: a dead box's
# last weeks are kept as its restore point instead of ageing out under it. The window is 34 days, not 35: the411
# prunes once a day, so a snapshot can sit up to one day past the window before the next prune - 34 + 1 keeps the
# HARD bound at 35 days (forgotten means forever), and the drill alerts on anything past 35, with no slack.
RETENTION: dict[str, dict[str, object]] = {
    "household": {"within-daily": "7d", "within-weekly": "34d"},
    "secrets": {"daily": 7, "weekly": 4, "monthly": 6},
    "artefacts": {"daily": 7, "weekly": 4, "monthly": 6},
}
HOUSEHOLD_MAX_AGE_DAYS = 35          # the forget-reach bound for anything holding household words: never exceeded
PRUNE_CADENCE_DAYS = 1               # the411 prunes daily; window + cadence must stay <= HOUSEHOLD_MAX_AGE_DAYS


#: restic groups by host AND PATHS by default, and applies the policy per group: a moved stage dir would leave the old path's
#: group behind for ever. One group per tier instead (host + tag), exactly as the411's prune.sh (test-pinned).
FORGET_GROUP_BY = "host,tags"


def forget_flags(tier: str) -> list[str]:
    """The `restic forget` policy flags for a tier (the411's prune.sh must carry exactly these)."""
    out: list[str] = []
    for k, v in RETENTION[tier].items():
        out += [f"--keep-{k}", str(v)]
    return out
NEWEST_MAX_AGE_HOURS = 50            # a nightly backup that has not landed in two nights is an alert
SOURCE_DUMP_MAX_AGE_HOURS = 26       # the on-box dump we ship must be from last night
DRILL_INTERVAL_DAYS = 28
QUIET_START, QUIET_END = (1, 35), (4, 55)   # the night window (12B) owns the box; never run inside it
MEM_FLOOR_MB = 1500
HOST_TAG = "zoe"                     # stable restic --host, so snapshot groups survive a hostname change

# ~/.zoe: components matched against EVERY path component below the root (fnmatch). Each line says why.
ZOE_TREE_EXCLUDES = (
    "*backup*",                # backups, palace-backups, deploy-backups, env-backups, *.backup-*: backups of backups
    "*cache*", "venvs",        # rebuildable
    "bakeoff-*", "chroma-migration-rehearsal",   # lab artefacts (the bake-off pgdata is root-owned)
    "logs", "*.log", "*.log.[0-9]*",              # text logs age out on the box (forget-reach: app_logs)
    "omi-recordings",          # pendant audio: claim-time retention + third-party voices; never off-box
    "omi-repass",              # the night re-pass's hypotheses (the words, 7-day retention) + worker outputs (speaker embeddings): never off-box
    "recall-gate-trace",       # the owner's opt-in recall-gate trace: raw turns + row text, 7-day retention; never off-box
    "compaction-salvage-*",    # transient emergency spill files
    "os-shadow",               # the Zoe OS shadow's state: a disposable copy that settles before it holds data and is never copied back by hand (os_shadow.py --restore)
    "env", "secrets",          # the secrets tier owns these
)
# ssl/ and config/ (SECRET_TREES, below) are walked RECURSIVELY as Sources: the relay's household CA lives in ssl/relay/
SECRET_GLOBS = (".env", ".env.*", "services/*/.env*", "labs/*/.env*", "modules/*/.env*",
                "services/zoe-data/data/vapid_keys.json")
SECRET_EXCLUDES = ("*.example", "*.bak*", "*.orig", "*.sample")
SECRET_TREES = ("ssl", "config")
AGE_IDENTITY_MARKER = b"AGE-SECRET-KEY-"

# ── host sources (deep dive 2 S0-8, lane J 6.3: what a dead NVMe lost even with this backup installed) ──────────
# Home Assistant's config dir. `.storage` / `.cloud` are written by HA as root (several files 0600): they arrive as
# the newest export by the root helper `zoe-ha-config-export` (zoe_host_snapshot.py, nightly), never by walking.
# NOT backed up, by choice: the recorder DB (state history; a live root-owned SQLite HA rebuilds), deps / tts /
# .cache (re-downloaded), logs.
HA_DIR_EXCLUDES = (".storage", ".cloud", ".cache", "deps", "tts", "__pycache__", ".ha_run.lock",
                   "home-assistant.log*", "*.log", "home-assistant_v2.db*",
                   "secrets.yaml")                 # the secrets tier owns it
# services/zoe-data/data: music_discovery/, music_prefs.json, and whatever lands there next. Out:
ZOE_DATA_DATA_EXCLUDES = (
    "router_head_shadow.jsonl*",   # raw utterance text; #2110 strips it after 30 days; it regenerates from chat
    "vapid_keys.json",             # the secrets tier owns it (SECRET_GLOBS)
    "zoe.db", "zoe.db-*", "zoe.db.*",   # the dead pre-Postgres SQLite (deep dive 2 D-2): never read at runtime
)
# The models LOCK, never the 80 GB of weights: paths + sha256 + source URLs (the panel-as-code work, V-3, writes
# it). The first existing candidate is shipped; ZOE_MODELS_LOCK names another.
MODELS_LOCK_CANDIDATES = ("assistant/models.lock", "models/models.lock", ".zoe/models.lock")
ETC_SYSTEMD_EXCLUDES = ("snap-*", "snap.*")   # snapd regenerates its own units (one per snap revision)
HOST_BACKUP_DIR = (".zoe-backups", "host")   # zoe_host_snapshot.py: the HA export + the on-box host archive


# ── paths ────────────────────────────────────────────────────────────────────────────────────────────────────────


@dataclass
class Paths:
    home: Path
    checkout: Path
    config_dir: Path
    state_dir: Path
    stage_dir: Path
    etc_systemd: Path = Path("/etc/systemd/system")

    @classmethod
    def from_env(cls) -> "Paths":
        home = Path(os.environ.get("ZOE_OFFBOX_HOME", str(HOME)))
        return cls(
            home=home,
            checkout=Path(os.environ.get("ZOE_OFFBOX_CHECKOUT", str(home / "assistant"))),
            config_dir=Path(os.environ.get("ZOE_OFFBOX_CONFIG_DIR", str(home / ".config" / "zoe-backup"))),
            state_dir=Path(os.environ.get("ZOE_OFFBOX_STATE_DIR", str(home / ".local" / "state" / "zoe-offbox"))),
            stage_dir=Path(os.environ.get("ZOE_OFFBOX_STAGE_DIR", str(home / ".cache" / "zoe-offbox" / "stage"))),
            etc_systemd=Path(os.environ.get("ZOE_OFFBOX_ETC_SYSTEMD", "/etc/systemd/system")),
        )


@dataclass
class Source:
    """One mirrored input: a directory tree, or a single file under a fixed mirror label."""
    label: str
    path: Optional[Path]
    excludes: tuple[str, ...] = ()
    required: bool = False
    max_age_hours: Optional[float] = None


def newest(pattern_dir: Path, glob: str, skip: str = "-weekly-") -> Optional[Path]:
    cands = [p for p in pattern_dir.glob(glob) if p.is_file() and skip not in p.name]
    return max(cands, key=lambda p: p.stat().st_mtime) if cands else None


def manifest_for(dump: Optional[Path]) -> Optional[Path]:
    """The manifest ``pg_dump_manifest.py`` wrote beside a dump (the row counts the restore drill checks)."""
    if dump is None:
        return None
    m = dump.with_name(dump.name.replace(".dump.gz", ".manifest.json"))
    return m if m.is_file() else None


def models_lock(p: Paths) -> Optional[Path]:
    env = os.environ.get("ZOE_MODELS_LOCK")
    cands = [Path(env)] if env else [p.home / c for c in MODELS_LOCK_CANDIDATES]
    return next((c for c in cands if c.is_file()), None)


def host_household_sources(p: Paths) -> list[Source]:
    """Host sources holding household words (the 35-day tier). None is ``required``: the on-box host archive
    (zoe_host_snapshot.py) and the weekly restore drill report a missing one, so an owner step that has not been taken
    yet (the HA helper) is a weekly finding, not a nightly off-box alert."""
    return [
        Source("ha/config", p.checkout / "homeassistant", HA_DIR_EXCLUDES),
        Source("ha/storage.tar.gz", newest(p.home.joinpath(*HOST_BACKUP_DIR), "ha-storage-*.tar.gz"),
               max_age_hours=SOURCE_DUMP_MAX_AGE_HOURS),
        Source("zoe-data/data", p.checkout / "services" / "zoe-data" / "data", ZOE_DATA_DATA_EXCLUDES),
        Source("models.lock", models_lock(p)),
    ]


def host_onbox_only_sources(p: Paths) -> list[Source]:
    """In the ON-BOX host archive only: the panel backup (config + ``hey_zoe.onnx``, panel-as-code V-3) goes off the
    box in the ARTEFACTS tier (``artefact_paths``, #2142), so the household tier does not ship it twice."""
    return [Source("panel", p.home / ".zoe" / "backups" / "panel")]


def host_secret_sources(p: Paths) -> list[Source]:
    """Host config that carries credentials (the secrets tier): drop-in env lines, ``~/bin`` (one script holds a
    DB password), HA's secrets.yaml, the system units + drop-ins. The crontab is added at run time
    (``crontab_source``)."""
    return [Source("ha/secrets.yaml", p.checkout / "homeassistant" / "secrets.yaml"),
            Source("systemd/user", p.home / ".config" / "systemd" / "user"),
            # every regular file under /etc/systemd/system: unit files (serena-bridge, the Jetson's nv*) and
            # *.d drop-ins; the *.wants symlinks are skipped by the walk, snapd's generated units by the excludes
            Source("systemd/system", p.etc_systemd, ETC_SYSTEMD_EXCLUDES),
            Source("bin", p.home / "bin")]


def crontab_source(out_dir: Path) -> Optional[Source]:
    """``crontab -l`` as ``<out_dir>/crontab.txt`` (no crontab = no file). The file is rewritten only when the text
    CHANGED, so an unchanged crontab keeps its inode and ctime and the age mirror re-encrypts nothing (lab B4).
    ZOE_OFFBOX_CRONTAB_FILE replaces the call (lab, tests)."""
    fake = os.environ.get("ZOE_OFFBOX_CRONTAB_FILE")
    if fake:
        if not Path(fake).is_file():
            return None
        text = Path(fake).read_bytes()
    else:
        try:
            r = subprocess.run(["crontab", "-l"], capture_output=True, timeout=30)
        except (OSError, subprocess.TimeoutExpired):
            return None
        if r.returncode != 0:          # "no crontab for zoe"
            return None
        text = r.stdout
    out_dir.mkdir(parents=True, exist_ok=True)
    out = out_dir / "crontab.txt"
    try:
        same = out.read_bytes() == text
    except OSError:
        same = False
    if not same:
        _atomic_write(out, text.decode(errors="replace"))      # 0600; never chmod an unchanged file (ctime)
    return Source("crontab", out)


def household_sources(p: Paths) -> list[Source]:
    bk = p.home / ".zoe-backups"
    zoe_dump = newest(bk / "postgres", "zoe-*.dump.gz")
    multica_dump = newest(bk / "postgres", "multica-*.dump.gz")
    return [
        Source("pg/zoe.dump.gz", zoe_dump, required=True, max_age_hours=SOURCE_DUMP_MAX_AGE_HOURS),
        Source("pg/zoe.manifest.json", manifest_for(zoe_dump)),
        Source("pg/multica.dump.gz", multica_dump, required=False, max_age_hours=SOURCE_DUMP_MAX_AGE_HOURS),
        Source("pg/multica.manifest.json", manifest_for(multica_dump)),
        Source("palace/mempalace.tar.gz", newest(bk / "mempalace", "mempalace-*.tar.gz"), required=True,
               max_age_hours=SOURCE_DUMP_MAX_AGE_HOURS),
        Source("zoe", p.home / ".zoe", ZOE_TREE_EXCLUDES, required=True),
        Source("voice-samples", p.home / ".zoe-voice-samples"),
    ] + host_household_sources(p)


def _secret_glob_files(p: Paths) -> list[tuple[str, Path]]:
    out: dict[str, Path] = {}
    for g in SECRET_GLOBS:
        for f in sorted(p.checkout.glob(g)):
            if f.is_file() and not f.is_symlink() and not any(fnmatch.fnmatch(f.name, x) for x in SECRET_EXCLUDES):
                out["checkout/" + str(f.relative_to(p.checkout))] = f
    return sorted(out.items())


def secret_sources(p: Paths) -> list[Source]:
    """The directory trees are walked as Sources (not pre-enumerated with glob), so a subtree that cannot be
    listed is REPORTED by walk_source and its last good ciphertext kept, never read as deleted."""
    srcs = [Source(label, f) for label, f in _secret_glob_files(p)]
    srcs += [Source(f"checkout/{t}", p.checkout / t, SECRET_EXCLUDES) for t in SECRET_TREES]
    srcs += [Source("zoe-env", p.home / ".zoe" / "env"), Source("zoe-secrets", p.home / ".zoe" / "secrets")]
    return srcs + host_secret_sources(p)


def secret_files(p: Paths) -> list[tuple[str, Path]]:
    """Every checkout secret file the secrets tier ships (for ``check`` and the tests)."""
    out = dict(_secret_glob_files(p))
    for t in SECRET_TREES:
        out.update(walk_source(Source(f"checkout/{t}", p.checkout / t, SECRET_EXCLUDES)))
    return sorted(out.items())


DRILL_ARTEFACT_GLOBS = ("*.gguf", "*.onnx")   # what the monthly drill restores from the artefacts tier
PANEL_WAKE_BACKUP = ".zoe/backups/panel/hey_zoe.onnx"   # relative to home; a backup run without it is a problem


def artefact_paths(p: Paths) -> list[Path]:
    # ~/.zoe/backups/panel: the panel's custom wake model (hey_zoe.onnx), in no git and on no other box (models.lock).
    # It is excluded from the household tier's ~/.zoe walk by "*backup*", so it rides here, with the other models.
    return [x for x in (p.checkout / "labs" / "functiongemma-finetune" / "runs" / "gen1" / "merged",
                        p.home / "models" / "functiongemma-router",
                        p.home / ".zoe" / "backups" / "panel") if x.exists()]


def artefact_problems(p: Paths, arts: list[Path]) -> list[str]:
    """Never a silent skip: a missing router source would let the drill compare an ever-older snapshot, and the
    panel's wake model has no other copy off the panel."""
    out: list[str] = []
    if not any("functiongemma" in str(a) for a in arts):
        out.append("artefacts: neither the router checkpoint nor the GGUF directory exists" + ("" if arts else " - no snapshot"))
    if not (p.home / PANEL_WAKE_BACKUP).is_file():
        out.append(f"artefacts: the panel wake-model backup ~/{PANEL_WAKE_BACKUP} is missing - "
                   "re-copy it from the panel (models.lock has its sha256)")
    return out


# ── the age mirror ───────────────────────────────────────────────────────────────────────────────────────────────


def excluded(rel_parts: Iterable[str], patterns: Iterable[str]) -> bool:
    pats = tuple(patterns)
    return any(fnmatch.fnmatch(part, pat) for part in rel_parts for pat in pats)


def walk_source(src: Source, errors: Optional[list[str]] = None) -> list[tuple[str, Path]]:
    """``(mirror-relative label path, file)`` for every regular file the source contributes. A directory that
    cannot be listed is appended to ``errors`` as its label-relative prefix - never silently skipped, because the
    mirror would otherwise read its absence as "deleted" and drop the files it already holds."""
    if src.path is None or not src.path.exists():
        return []
    if src.path.is_file():
        return [(src.label, src.path)]
    out = []

    def on_error(e: OSError) -> None:
        if errors is None:
            return
        try:
            rel = Path(e.filename).relative_to(src.path).as_posix()
        except (TypeError, ValueError):
            rel = "."
        errors.append(src.label if rel in ("", ".") else f"{src.label}/{rel}")

    for dirpath, dirnames, filenames in os.walk(src.path, onerror=on_error):
        rel_dir = Path(dirpath).relative_to(src.path)
        dirnames[:] = sorted(d for d in dirnames
                             if not excluded(rel_dir.parts + (d,), src.excludes)
                             and not os.path.islink(os.path.join(dirpath, d)))
        for fn in sorted(filenames):
            f = Path(dirpath) / fn
            if excluded(rel_dir.parts + (fn,), src.excludes) or f.is_symlink() or not f.is_file():
                continue
            out.append((f"{src.label}/{(rel_dir / fn).as_posix()}", f))
    return out


Encryptor = Callable[[Path, Path], str]   # (source file, ciphertext path) -> sha256 of the plaintext


def age_encryptor(age_bin: str, recipients_file: Path) -> Encryptor:
    def enc(src: Path, dst: Path) -> str:
        h = hashlib.sha256()
        with open(src, "rb") as fh:      # open FIRST: an unreadable file must not leave an age process waiting
            proc = subprocess.Popen([age_bin, "-R", str(recipients_file), "-o", str(dst)], stdin=subprocess.PIPE,
                                    stderr=subprocess.PIPE)
            assert proc.stdin is not None
            for chunk in iter(lambda: fh.read(1 << 20), b""):
                h.update(chunk)
                proc.stdin.write(chunk)
        proc.stdin.close()
        err = proc.stderr.read().decode(errors="replace") if proc.stderr else ""
        if proc.wait() != 0:
            raise RuntimeError(f"age failed on {src.name}: {err.strip()[:200]}")
        return h.hexdigest()
    return enc


@dataclass
class MirrorResult:
    encrypted: int = 0
    kept: int = 0
    removed: int = 0
    unreadable: list[str] = field(default_factory=list)


def _fingerprint(st: os.stat_result) -> list[int]:
    """What says "this file is unchanged": size, mtime AND ctime + inode. mtime alone is settable (``touch -d``,
    ``cp -p``, ``tar`` restore), so a same-size rewrite with the old mtime put back would keep stale ciphertext
    forever; ctime is set by the kernel on every write or utime and cannot be put back from user space, and a
    replace-by-rename changes the inode."""
    return [st.st_size, st.st_mtime_ns, st.st_ctime_ns, st.st_ino]


def _name_for(salt: bytes, rel: str) -> str:
    d = hmac.new(salt, rel.encode(), hashlib.sha256).hexdigest()[:40]
    return f"{d[:2]}/{d[2:]}.age"


def mirror(sources: list[Source], stage: Path, state_file: Path, salt: bytes, encrypt: Encryptor,
           encrypt_bytes: Callable[[bytes, Path], None]) -> MirrorResult:
    """Bring ``stage`` in line with ``sources``: encrypt new/changed files, keep unchanged ciphertext byte-identical
    (so restic de-duplicates it), delete ciphertext whose source is gone, and write an age-encrypted index."""
    stage.mkdir(parents=True, exist_ok=True)
    os.chmod(stage, 0o700)
    try:
        prev = json.loads(state_file.read_text())
    except (OSError, ValueError):
        prev = {}
    res = MirrorResult()
    cur: dict[str, dict] = {}
    dir_errors: list[str] = []
    for src in sources:
        for rel, f in walk_source(src, dir_errors):
            try:
                st = f.stat()
            except OSError:
                res.unreadable.append(rel)
                continue
            name = _name_for(salt, rel)
            dst = stage / name
            old = prev.get(name)
            if old and old.get("fp") == _fingerprint(st) and dst.exists():
                cur[name] = old
                res.kept += 1
                continue
            dst.parent.mkdir(parents=True, exist_ok=True)
            tmp = dst.with_suffix(".tmp")
            try:
                digest = encrypt(f, tmp)
            except (OSError, PermissionError):
                tmp.unlink(missing_ok=True)
                res.unreadable.append(rel)
                continue
            os.replace(tmp, dst)
            cur[name] = {"rel": rel, "size": st.st_size, "fp": _fingerprint(st), "sha256": digest}
            res.encrypted += 1
    res.unreadable += dir_errors
    # A file or directory we could not READ this run is not a deleted one: keep its last good ciphertext (and
    # report it) instead of dropping it from the backup.
    unread = set(res.unreadable)
    for name in set(prev) - set(cur):
        rel = prev[name].get("rel", "")
        if (rel in unread or any(rel.startswith(u + "/") for u in unread)) and (stage / name).exists():
            cur[name] = prev[name]
            res.kept += 1
            continue
        (stage / name).unlink(missing_ok=True)
        res.removed += 1
    for p in sorted(stage.rglob("*")):
        rel = p.relative_to(stage).as_posix()
        if p.is_file() and rel not in cur and rel not in ("index.json.age", "MANIFEST.sha256"):
            p.unlink()          # stray (crash mid-run): not in the index, never ship it
    for d in sorted((x for x in stage.rglob("*") if x.is_dir()), reverse=True):
        if not any(d.iterdir()):
            d.rmdir()
    index = {n: {"rel": v["rel"], "size": v["size"], "sha256": v["sha256"]} for n, v in sorted(cur.items())}
    encrypt_bytes(json.dumps(index, indent=1).encode(), stage / "index.json.age")
    _atomic_write(state_file, json.dumps(cur))
    return res


def manifest_of(root: Path) -> dict[str, str]:
    out = {}
    for p in sorted(root.rglob("*")):
        if p.is_file() and p.name != "MANIFEST.sha256":
            out[p.relative_to(root).as_posix()] = sha256_file(p)
    return out


def sha256_file(p: Path) -> str:
    h = hashlib.sha256()
    with open(p, "rb") as fh:
        for chunk in iter(lambda: fh.read(1 << 20), b""):
            h.update(chunk)
    return h.hexdigest()


def _atomic_write(path: Path, text: str, mode: int = 0o600) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp = tempfile.mkstemp(dir=path.parent, prefix=".tmp-")
    with os.fdopen(fd, "w") as fh:
        fh.write(text)
    os.chmod(tmp, mode)
    os.replace(tmp, path)


# ── config + guards ──────────────────────────────────────────────────────────────────────────────────────────────


class NotConfigured(Exception):
    pass


#: ``configured``'s answer for "off-box backup is not set up on this box" (night_window.py OFFBOX_NOT_CONFIGURED_RC; a test pins the two together)
EXIT_NOT_CONFIGURED = 6
EXIT_REFUSED_QUIET = 3     # the night window: expected, not alerted
EXIT_REFUSED_LOUD = 4      # a fault the owner must fix (alerted); the same number as zoe_restore_drill.py's loud refusal


class Refused(Exception):
    def __init__(self, msg: str, alert: bool = True):
        super().__init__(msg)
        self.alert = alert


class TargetMissing(Refused):
    """The configured target is not there (a disk not mounted, a directory gone): ALERTED, never a quiet skip."""


class KeyMissing(Refused):
    """The configuration names a key file that is not there: nothing can be encrypted or written. ALERTED."""


class TargetAdapter:
    """Where restic writes. One interface, so the owner's choice of target is one line in offbox.env
    (``ZOE_BACKUP_TARGET``) and the rest of the script never asks which one it is. No adapter carries a cloud SDK or
    opens a network connection itself: restic does the I/O."""
    kind = ""
    required: tuple[str, ...] = ()
    #: the box applies RETENTION itself (``restic forget --prune``). False when the target's own host prunes and the
    #: box may only append (the411's rest-server runs append-only and prunes with its own job).
    prunes_on_box = False

    def __init__(self, vals: dict[str, str], p: "Paths"):
        self.vals, self.p = vals, p

    def env(self) -> dict[str, str]:
        raise NotImplementedError

    def check(self) -> None:
        """Raise ``TargetMissing`` / ``Refused`` when the target cannot take a backup now."""


class RestServerTarget(TargetAdapter):
    """the411's append-only rest-server (the original design; prune runs on the411)."""
    kind = "rest"
    required = ("RESTIC_REPOSITORY", "RESTIC_REST_USERNAME", "RESTIC_REST_PASSWORD")

    def env(self) -> dict[str, str]:
        repo = self.vals["RESTIC_REPOSITORY"]
        if "@" in repo.split("://", 1)[-1].split("/", 1)[0]:
            raise Refused("RESTIC_REPOSITORY carries credentials in the URL (process listings show it); "
                          "use RESTIC_REST_USERNAME / RESTIC_REST_PASSWORD")
        out = {"RESTIC_REPOSITORY": repo, "RESTIC_REST_USERNAME": self.vals["RESTIC_REST_USERNAME"],
               "RESTIC_REST_PASSWORD": self.vals["RESTIC_REST_PASSWORD"]}
        if self.vals.get("RESTIC_CACERT"):
            out["RESTIC_CACERT"] = os.path.expanduser(self.vals["RESTIC_CACERT"])
        return out


class LocalDirTarget(TargetAdapter):
    """A restic repository in a local directory: an external disk, a NAS mount. It must be on a DIFFERENT device
    from the live data (a copy on the same NVMe is not off-box); the box owns its retention."""
    kind = "local"
    required = ("ZOE_BACKUP_TARGET_DIR",)
    prunes_on_box = True

    @property
    def path(self) -> Path:
        return Path(os.path.expanduser(self.vals["ZOE_BACKUP_TARGET_DIR"]))

    def env(self) -> dict[str, str]:
        return {"RESTIC_REPOSITORY": str(self.path)}

    def check(self) -> None:
        d = self.path
        if not d.is_absolute():
            raise Refused(f"ZOE_BACKUP_TARGET_DIR must be an absolute path, not {d}")
        if not d.is_dir():
            raise TargetMissing(f"backup target directory {d} is not there (disk not mounted?) - nothing was written")
        if not os.access(d, os.W_OK | os.X_OK):
            raise TargetMissing(f"backup target directory {d} is not writable by this account")
        if self.vals.get("ZOE_OFFBOX_ALLOW_SAME_DEVICE"):     # a key in offbox.env (lab only), never the environment
            return
        dev = d.stat().st_dev
        if dev == self.p.home.stat().st_dev:
            raise Refused(f"backup target {d} is on the same device as {self.p.home}: that is not off-box "
                          "(mount an external disk; ZOE_OFFBOX_ALLOW_SAME_DEVICE=1 in offbox.env is for the lab only)")
        if dev == self._root_dev():
            # home on its own filesystem: an UNMOUNTED disk's empty mountpoint sits on the root filesystem and would
            # pass the check above, so the backup would land on the box's own root disk. That is a missing target.
            raise TargetMissing(f"backup target directory {d} is on the box's root filesystem, not a mounted disk "
                                "(disk not mounted?) - nothing was written")

    @staticmethod
    def _root_dev() -> int:
        return os.stat("/").st_dev


TARGETS: dict[str, type[TargetAdapter]] = {a.kind: a for a in (RestServerTarget, LocalDirTarget)}
COMMON_KEYS = ("RESTIC_PASSWORD_FILE", "ZOE_BACKUP_AGE_RECIPIENTS_FILE")


@dataclass
class Config:
    env: dict[str, str]
    restic: str
    age: str
    recipients: Path
    limit_upload_kib: int
    target: Optional[TargetAdapter] = None

def _read_env_file(path: Path) -> dict[str, str]:
    out = {}
    for line in path.read_text().splitlines():
        s = line.strip()
        if s and not s.startswith("#") and "=" in s:
            k, _, v = s.partition("=")
            out[k.strip()] = v.strip().strip('"').strip("'")
    return out


def _private(path: Path) -> bool:
    return not (path.stat().st_mode & (stat.S_IRWXG | stat.S_IRWXO))


def load_config(p: Paths) -> Config:
    env_file = p.config_dir / "offbox.env"
    if not env_file.is_file():
        raise NotConfigured("offbox.env missing - off-box backup is not configured (runbook: offbox-backup.md)")
    # The age IDENTITY must never be on this box (vault O5). Refuse loudly if any file in the config dir holds one.
    for f in p.config_dir.rglob("*"):
        if f.is_file():
            try:
                if AGE_IDENTITY_MARKER in f.read_bytes():
                    raise Refused(f"{f.name} in the backup config dir holds an age IDENTITY (private key). It must live off the box; remove it")
            except OSError:
                pass
    for f in [env_file] + [x for x in p.config_dir.iterdir() if x.is_file()]:
        if not _private(f):
            raise Refused(f"{f.name} in the backup config dir is readable by group/other; chmod 600 it")
    vals = _read_env_file(env_file)
    kind = (vals.get("ZOE_BACKUP_TARGET") or "rest").strip().lower()
    if kind not in TARGETS:
        raise NotConfigured(f"ZOE_BACKUP_TARGET={kind!r} is not one of {', '.join(sorted(TARGETS))}")
    target = TARGETS[kind](vals, p)
    missing = [k for k in COMMON_KEYS + target.required if not vals.get(k)]
    if missing:
        raise NotConfigured(f"offbox.env lacks {', '.join(missing)}")
    target_env = target.env()
    pw = Path(os.path.expanduser(vals["RESTIC_PASSWORD_FILE"]))
    rec = Path(os.path.expanduser(vals["ZOE_BACKUP_AGE_RECIPIENTS_FILE"]))
    for f, key, what in ((pw, "RESTIC_PASSWORD_FILE", "the box's restic repository key"),
                         (rec, "ZOE_BACKUP_AGE_RECIPIENTS_FILE", "the owner's age recipients (the encryption key)")):
        if not f.is_file():
            # configured, but the key is gone: LOUD (alerted), unlike a box that was never configured. The message
            # names the setting, never the path it holds: it is printed, and sent in the alert.
            raise KeyMissing(f"the file {key} points to ({what}) is missing: no backup can be written; "
                             "restore it (runbook offbox-backup.md)")
    if not _private(pw):
        raise Refused("the file RESTIC_PASSWORD_FILE points to is readable by group/other; chmod 600 it")
    recips = [ln.strip() for ln in rec.read_text().splitlines() if ln.strip() and not ln.startswith("#")]
    if not recips or not all(r.startswith("age1") for r in recips):
        raise Refused("the file ZOE_BACKUP_AGE_RECIPIENTS_FILE points to must hold only age PUBLIC recipients (age1...)")
    restic = vals.get("RESTIC_BIN") or shutil.which("restic") or str(p.home / ".local" / "bin" / "restic")
    age = vals.get("AGE_BIN") or shutil.which("age") or str(p.home / ".local" / "bin" / "age")
    for b in (restic, age):
        if not (Path(b).is_file() and os.access(b, os.X_OK)):
            raise NotConfigured(f"{b} not installed (scripts/setup/offbox-backup/install_tools.sh)")
    env = {
        "PATH": "/usr/local/bin:/usr/bin:/bin", "HOME": str(p.home), "RESTIC_PASSWORD_FILE": str(pw),
        "RESTIC_CACHE_DIR": str(p.home / ".cache" / "restic"), "GOGC": "50", **target_env,
    }
    target.check()                     # last: a missing disk is an ALERT for a configured box, never a silent skip
    return Config(env=env, restic=restic, age=age, recipients=rec,
                  limit_upload_kib=int(vals.get("ZOE_BACKUP_LIMIT_UPLOAD_KIB", "2048") or 0), target=target)


def night_flow_stage() -> bool:
    """True while the night flow's post-restore stage runs this process (the flow sets NIGHT_FLOW_STAGE=1 in the user manager for the length of the stage; docs/knowledge/night-flow-plan-2026-12-01.md).
    The 12B is gone and everything is restored by then, so the clock and the night unit being active no longer mean "the 12B owns the box" - but an OPEN sleep (the WINDOW_OPEN marker) still does."""
    if os.environ.get("NIGHT_FLOW_STAGE") != "1":
        return False
    marker = Path(os.environ.get("NIGHT_DIR", str(Path.home() / ".zoe" / "night-window"))) / "WINDOW_OPEN"
    return not marker.exists()


def in_quiet_hours(now: datetime) -> bool:
    if night_flow_stage():
        return False
    t = (now.hour, now.minute)
    return QUIET_START <= t < QUIET_END


def mem_available_mb() -> int:
    try:
        for line in open("/proc/meminfo"):
            if line.startswith("MemAvailable:"):
                return int(line.split()[1]) // 1024
    except OSError:
        pass
    return 0


def preflight(now: datetime, floor_mb: int = MEM_FLOOR_MB) -> None:
    if in_quiet_hours(now):
        # not alerted: a Persistent= catch-up after a night-time boot lands here; the drill's
        # "newest snapshot older than 50 h" check catches a backup that really stopped landing
        raise Refused(f"inside the night window {QUIET_START[0]:02d}:{QUIET_START[1]:02d}-"
                      f"{QUIET_END[0]:02d}:{QUIET_END[1]:02d}; the 12B owns the box", alert=False)
    avail = mem_available_mb()
    if avail < floor_mb:
        raise Refused(f"MemAvailable {avail} MB < floor {floor_mb} MB")


# ── restic ───────────────────────────────────────────────────────────────────────────────────────────────────────


def restic(cfg: Config, *args: str, check: bool = True, timeout: int = 6 * 3600,
           text: bool = True) -> subprocess.CompletedProcess:
    r = subprocess.run([cfg.restic, *args], env=cfg.env, capture_output=True, text=text, timeout=timeout)
    if check and r.returncode != 0:
        err = r.stderr if text else r.stderr.decode(errors="replace")
        raise RuntimeError(f"restic {args[0]} exited {r.returncode}: {err.strip()[-400:]}")
    return r


def snapshots(cfg: Config, tier: str) -> list[dict]:
    r = restic(cfg, "snapshots", "--json", "--tag", f"zoe-{tier}", "--host", HOST_TAG)
    snaps = json.loads(r.stdout or "[]")
    return sorted(snaps, key=lambda s: s["time"])


def _parse_time(s: str) -> datetime:
    s = s.replace("Z", "+00:00")
    if "." in s:                       # restic prints nanoseconds; fromisoformat takes at most microseconds
        head, frac = s.split(".", 1)
        tz = frac[frac.find("+"):] if "+" in frac else (frac[frac.find("-"):] if "-" in frac else "")
        digits = frac[: len(frac) - len(tz)] if tz else frac
        s = f"{head}.{digits[:6]}{tz}"
    return datetime.fromisoformat(s)


def backup_tier(cfg: Config, tier: str, paths: list[Path]) -> str:
    args = ["backup", "--json", "--tag", f"zoe-{tier}", "--host", HOST_TAG, "--no-scan"]
    if cfg.limit_upload_kib > 0:
        args += ["--limit-upload", str(cfg.limit_upload_kib)]
    if os.environ.get("ZOE_OFFBOX_SNAPSHOT_TIME"):       # lab only: back-date a snapshot to test retention
        args += ["--time", os.environ["ZOE_OFFBOX_SNAPSHOT_TIME"]]
    r = restic(cfg, *args, *[str(x) for x in paths])
    for line in reversed(r.stdout.splitlines()):
        try:
            msg = json.loads(line)
        except ValueError:
            continue
        if msg.get("message_type") == "summary":
            return msg["snapshot_id"]
    raise RuntimeError(f"restic backup ({tier}) printed no summary")


def verify_snapshot(cfg: Config, tier: str, sid: str, sizes: dict[str, int], probe: str, probe_sha: str) -> list[str]:
    """What VERIFIED means for a nightly copy, read back FROM THE TARGET (never from restic's own summary):

    * listing - every file we sent (``sizes``: absolute path -> bytes) is in the snapshot, and
    * size    - with exactly the size we sent, and
    * checksum - one file is downloaded and its sha256 equals ours: the tier's ``MANIFEST.sha256`` (which carries the
      sha256 of every other file), or for the artefacts tier, which has none, its smallest file.

    It does not download the rest: the monthly ``drill`` restores the newest snapshots and compares every checksum.
    Returns the problems ([] = verified). A target that cannot answer is a problem too, never a pass."""
    what = f"{tier}: snapshot {sid[:8]} NOT verified"
    try:
        got = {}
        for line in restic(cfg, "ls", "--json", sid).stdout.splitlines():
            node = json.loads(line)
            if node.get("type") == "file":
                got[node["path"]] = node.get("size", 0)
        bad = [f for f, n in sizes.items() if got.get(f) != n]
        if bad or not sizes:
            return [f"{what}: {len(bad)} of {len(sizes)} file(s) missing or the wrong size on the target"]
        if hashlib.sha256(restic(cfg, "dump", sid, probe, text=False).stdout).hexdigest() != probe_sha:
            return [f"{what}: the file read back from the target does not match its checksum"]
    except Exception as exc:  # noqa: BLE001 - one tier's unanswered check must not stop the next tier from shipping
        return [f"{what}: {type(exc).__name__}: {str(exc)[:200]}"]
    return []


# ── alerting ─────────────────────────────────────────────────────────────────────────────────────────────────────


def alert(text: str) -> bool:
    """Telegram via the crash-loop watcher's sender (a separate process from zoe-data). Never carries a secret.

    Returns True when the alert was HANDED OFF: the shared ``deliver()`` returned any outcome but ``failed`` (delivered,
    uncertain, held in the outbox for retry, or given up loudly), or alerts are switched off on purpose
    (``ZOE_OFFBOX_NO_ALERT``). False when it was not: ``deliver()`` returned ``failed`` (the outbox could not store it -
    it never sends unstored) or the sender could not be loaded / raised. Never raises an Exception; a caller that keeps
    a cadence (the restore drill) records "alerted" only on True."""
    print(f"ALERT: {text}", file=sys.stderr)
    if os.environ.get("ZOE_OFFBOX_NO_ALERT"):
        return True
    try:
        spec = importlib.util.spec_from_file_location("_clw", REPO_ROOT / "scripts" / "maintenance" /
                                                      "zoe_crash_loop_watch.py")
        mod = importlib.util.module_from_spec(spec)
        assert spec.loader is not None
        spec.loader.exec_module(mod)
        outcome, reason = mod.deliver("backup", f"Zoe backup: {text}")   # the shared outbox retries it if Telegram is down
    except Exception as exc:  # noqa: BLE001 - the alert path must never mask the failure it reports
        print(f"alert not delivered: {type(exc).__name__}", file=sys.stderr)
        return False
    if outcome == "failed":
        print(f"alert not handed off: {reason}", file=sys.stderr)
        return False
    return True


# ── commands ─────────────────────────────────────────────────────────────────────────────────────────────────────


def key_alert_state(p: Paths, now: datetime, *, missing: bool) -> None:
    """Reuse the restore drill's weekly spell cadence and shared outbox, with a separate key-fault state.

    Only backup/drill call this. Configuration recovery means load_config passed, not that a backup landed.
    Fixed messages deliberately carry neither configured paths nor key material.
    """
    name = "zoe_restore_drill"
    if name not in sys.modules:
        spec = importlib.util.spec_from_file_location(name, Path(__file__).with_name(name + ".py"))
        mod = importlib.util.module_from_spec(spec)
        sys.modules[name] = mod
        assert spec.loader is not None
        spec.loader.exec_module(mod)
    cadence = sys.modules[name]
    state = p.state_dir / "key_alert.json"
    if missing:
        cadence.owner_alert(state, now, "off-box backup refused: a configured encryption key file is missing; "
                            "no backup can be written (runbook offbox-backup.md)", sender=alert)
    else:
        cadence.owner_cleared(state, "off-box backup key configuration recovered: configured key files are available again",
                              sender=alert)


def _salt(p: Paths) -> bytes:
    f = p.state_dir / "name.salt"
    if not f.exists():
        _atomic_write(f, secrets.token_hex(32))
    return bytes.fromhex(f.read_text().strip())


def _enc_bytes(cfg: Config) -> Callable[[bytes, Path], None]:
    def enc(data: bytes, dst: Path) -> None:
        tmp = dst.with_suffix(".tmp")
        r = subprocess.run([cfg.age, "-R", str(cfg.recipients), "-o", str(tmp)], input=data, capture_output=True)
        if r.returncode != 0:
            raise RuntimeError("age failed on the index")
        os.replace(tmp, dst)
    return enc


def _globals_dump(cfg: Config, tmpdir: Path) -> Optional[Source]:
    """``pg_dumpall --globals-only`` (roles, tablespaces): the per-database dumps carry no roles."""
    container = os.environ.get("ZOE_POSTGRES_CONTAINER", "zoe-database")
    if os.environ.get("ZOE_OFFBOX_SKIP_PG_GLOBALS"):
        return None
    out = tmpdir / "globals.sql.gz"
    with open(out, "wb") as fh:
        p1 = subprocess.Popen(["docker", "exec", container, "pg_dumpall", "-U", "zoe", "--globals-only"],
                              stdout=subprocess.PIPE, stderr=subprocess.DEVNULL)
        p2 = subprocess.run(["gzip", "-c"], stdin=p1.stdout, stdout=fh)
        if p1.wait() != 0 or p2.returncode != 0:
            raise RuntimeError("pg_dumpall --globals-only failed")
    return Source("pg/globals.sql.gz", out)


# ── restore proof of the ENCRYPTED archive: the drill canary ─────────────────────────────────────────────────────
# The box cannot decrypt the household tier (the identity is the owner's, vault O5), so a checksum of restored
# ciphertext proves restic, not that what was sent can be turned back into plaintext. The canary closes that: each
# backup encrypts a fresh random canary with age to a SEPARATE drill recipient whose identity the box holds
# (``drill-key``, an owner step), and the drill decrypts the RESTORED canary and checks its digest. The drill key
# opens the canary and nothing else: every household file is encrypted to the owner's recipients only.
DRILL_CANARY = "drill-canary.age"
CANARY_PREFIX = b"zoe-drill-canary v1\n"


def drill_key_paths(p: Paths) -> tuple[Path, Path]:
    """``(identity, recipient)`` of the drill key: the state dir, never the config dir (that one must hold no identity)."""
    return p.state_dir / "drill-identity.txt", p.state_dir / "drill-recipient.txt"


def write_canary(cfg: Config, p: Paths, stage: Path) -> Optional[str]:
    """Encrypt a fresh canary into ``stage`` to the drill recipient; returns its plaintext sha256 (None = no drill key)."""
    _ident, recip = drill_key_paths(p)
    if not recip.is_file():
        return None
    data = CANARY_PREFIX + secrets.token_hex(32).encode()
    out = stage / DRILL_CANARY
    r = subprocess.run([cfg.age, "-R", str(recip), "-o", str(out)], input=data, capture_output=True)
    if r.returncode != 0:
        raise RuntimeError("age failed on the drill canary")
    return hashlib.sha256(data).hexdigest()


def verify_canary(cfg: Config, p: Paths, root: Path, want_sha: Optional[str]) -> tuple[list[str], list[str]]:
    """``(findings, notes)`` for the canary in a restored household stage ``root``."""
    ident, _recip = drill_key_paths(p)
    can = root / DRILL_CANARY
    if not ident.is_file():
        return [], ["household: no drill key, so the restore was checked as ciphertext only (owner step: zoe_offbox.py drill-key)"]
    if not can.is_file():
        return ["household: the drill key exists but the restored snapshot has no drill canary"], []
    r = subprocess.run([cfg.age, "-d", "-i", str(ident), str(can)], capture_output=True)
    if r.returncode != 0:
        return ["household: the restored drill canary does not decrypt - the encrypted archive cannot be read back"], []
    if not r.stdout.startswith(CANARY_PREFIX) or (want_sha and hashlib.sha256(r.stdout).hexdigest() != want_sha):
        return ["household: the restored drill canary decrypts to the wrong plaintext"], []
    if not want_sha:     # nothing recorded to compare with: say so, never "verified"
        return [], ["household: drill canary restored and decrypted; no recorded checksum for this snapshot, "
                    "so its content was not compared"]
    return [], ["household: drill canary restored, decrypted and verified"]


def cmd_drill_key(p: Paths, age_keygen: Optional[str] = None) -> int:
    """OWNER: make the box's drill key (age-keygen). It can decrypt the canary only; refuses to overwrite one."""
    ident, recip = drill_key_paths(p)
    if ident.exists():
        print("a drill key already exists in the backup config dir; delete it first to make a new one")
        return 2
    keygen = age_keygen or shutil.which("age-keygen") or str(p.home / ".local" / "bin" / "age-keygen")
    p.state_dir.mkdir(parents=True, exist_ok=True)
    r = subprocess.run([keygen, "-o", str(ident)], capture_output=True, text=True)
    if r.returncode != 0 or not ident.is_file():
        print("age-keygen failed", file=sys.stderr)
        return 1
    os.chmod(ident, 0o600)
    pub = next((ln.split(":", 1)[1].strip() for ln in ident.read_text().splitlines() if ln.startswith("# public key:")), "")
    if not pub.startswith("age1"):
        print("age-keygen wrote no public key line", file=sys.stderr)
        return 1
    _atomic_write(recip, pub + "\n")
    print("drill key written (0600, in the backup config dir); it decrypts the drill canary only.\n"
          "The canary is written by the NEXT backup: a drill run before then restores an older snapshot that has "
          "none and reports that as a finding. Run a backup first.")
    return 0


def apply_retention(cfg: Config) -> list[str]:
    """A target the box owns (a local directory): apply RETENTION itself, the same flags the411's prune.sh carries."""
    problems = []
    for tier in RETENTION:
        r = restic(cfg, "forget", "--tag", f"zoe-{tier}", "--host", HOST_TAG, "--group-by", FORGET_GROUP_BY,
                   *forget_flags(tier), "--prune", check=False)
        if r.returncode != 0:
            problems.append(f"{tier}: retention (restic forget --prune) failed: exit {r.returncode} - "
                            "old snapshots outlive the 35-day bound until it succeeds")
    return problems


# ── dry run: what WOULD be sent ──────────────────────────────────────────────────────────────────────────────────


def plan(p: Paths) -> dict[str, dict[str, dict[str, int]]]:
    """``{tier: {group: {"files": n, "bytes": b}}}`` for what the next backup would send. Groups are the fixed source
    labels' first segment (``pg``, ``zoe``, ``voice-samples``, ``ha``, ``checkout``...): counts and sizes only, never
    a file name below a source. Read-only: needs no config, encrypts nothing, writes nothing."""
    out: dict[str, dict[str, dict[str, int]]] = {}

    def add(tier: str, srcs: list[Source]) -> None:
        groups = out.setdefault(tier, {})
        for s in srcs:
            g = groups.setdefault(s.label.split("/", 1)[0], {"files": 0, "bytes": 0, "unreadable": 0})
            errs: list[str] = []
            for _rel, f in walk_source(s, errs):
                try:
                    g["bytes"] += f.stat().st_size
                    g["files"] += 1
                except OSError:
                    g["unreadable"] += 1
            g["unreadable"] += len(errs)

    add("household", household_sources(p))
    add("secrets", secret_sources(p))
    add("artefacts", [Source(a.name, a) for a in artefact_paths(p)])
    return out


def render_plan(pl: dict[str, dict[str, dict[str, int]]]) -> str:
    lines = []
    for tier, groups in pl.items():
        files = sum(g["files"] for g in groups.values())
        size = sum(g["bytes"] for g in groups.values())
        enc = "age-encrypted to the owner's key" if tier != "artefacts" else "restic only (no household words)"
        lines.append(f"{tier}: {files} file(s), {size / 1e6:.1f} MB ({enc})")
        for name, g in sorted(groups.items()):
            extra = f", {g['unreadable']} unreadable" if g["unreadable"] else ""
            lines.append(f"  {name}: {g['files']} file(s), {g['bytes'] / 1e6:.1f} MB{extra}")
    return "\n".join(lines)


def write_backup_status(p: Paths, now: datetime, status: str, problems: list[str], snaps: Optional[dict] = None) -> None:
    """``last_backup.json``: the LATEST attempt, whatever became of it. ``ok`` is true only for a fully shipped and
    verified run; ``last_ok`` is when that last happened. Without this a failed night left the previous night's good
    record standing, and it read as fine."""
    path, stamp = p.state_dir / "last_backup.json", now.isoformat(timespec="seconds")
    try:
        last_ok = json.loads(path.read_text()).get("last_ok")
    except (OSError, ValueError, AttributeError):
        last_ok = None
    ok = status == "ok"
    _atomic_write(path, json.dumps({"time": stamp, "ok": ok, "status": status, "last_ok": stamp if ok else last_ok,
                                    "snapshots": snaps or {}, "problems": problems}, indent=1))


def record_no_backup(p: Paths, now: datetime, status: str, why: str) -> None:
    """The status of an attempt that ended without a good copy. Never raises: the exit code and the alert still stand."""
    try:
        write_backup_status(p, now, status, [why])
    except OSError as exc:
        print(f"backup status not written: {type(exc).__name__}", file=sys.stderr)


def cmd_backup(p: Paths, cfg: Config, now: datetime) -> int:
    write_backup_status(p, now, "running", [])      # a killed or timed-out run stays "running", ok=false
    salt = _salt(p)
    enc = age_encryptor(cfg.age, cfg.recipients)
    encb = _enc_bytes(cfg)
    problems: list[str] = []
    result: dict = {"snapshots": {}}
    try:
        _ship_tiers(p, cfg, now, salt, enc, encb, problems, result)
    finally:
        # Retention is its OWN step: it runs whether or not every tier shipped. A run that keeps aborting (encrypt,
        # restic or manifest failure) must not leave household snapshots past the 35-day bound.
        if cfg.target is not None and cfg.target.prunes_on_box:
            try:
                problems += apply_retention(cfg)
            except Exception as exc:  # noqa: BLE001 - never mask the tier failure that is already propagating
                problems.append(f"retention prune failed ({type(exc).__name__})")
                print(f"retention prune failed: {type(exc).__name__}", file=sys.stderr)
    write_backup_status(p, now, "problems" if problems else "ok", problems, result["snapshots"])
    if problems:
        alert("off-box backup landed with problems: " + "; ".join(problems))
        return 1
    return 0


def _ship_tiers(p: Paths, cfg: Config, now: datetime, salt, enc, encb, problems: list[str], result: dict) -> None:
    with tempfile.TemporaryDirectory(prefix="zoe-offbox-") as td:
        os.chmod(td, 0o700)
        hh = household_sources(p)
        for s in hh:
            if s.path is None or not s.path.exists():
                if s.required:
                    problems.append(f"{s.label}: source missing")
                continue
            if s.max_age_hours is not None and (now.timestamp() - s.path.stat().st_mtime) > s.max_age_hours * 3600:
                problems.append(f"{s.label}: newest on-box copy is older than {s.max_age_hours:.0f} h "
                                f"(did zoe-backup.service fail?) - shipping it anyway")
        g = _globals_dump(cfg, Path(td))
        if g:
            hh.append(g)
        sec = secret_sources(p)
        ct = crontab_source(p.state_dir)
        if ct:
            sec.append(ct)
        tiers = {"household": hh, "secrets": sec}
        for tier, srcs in tiers.items():
            stage = p.stage_dir / tier
            res = mirror(srcs, stage, p.state_dir / f"mirror-{tier}.json", salt, enc, encb)
            if res.unreadable:
                problems.append(f"{tier}: {len(res.unreadable)} unreadable file(s)/dir(s) - last good copy kept: "
                                + ", ".join(sorted(res.unreadable)[:5]))
            canary = write_canary(cfg, p, stage) if tier == "household" else None
            man = manifest_of(stage)
            listing = stage / "MANIFEST.sha256"
            listing.write_text("".join(f"{v}  {k}\n" for k, v in man.items()))
            sizes = {str(stage / k): (stage / k).stat().st_size for k in (*man, listing.name)}
            sid = backup_tier(cfg, tier, [stage])
            _atomic_write(p.state_dir / "manifests" / f"{sid}.json",
                          json.dumps({"tier": tier, "files": man, **({"canary_sha256": canary} if canary else {})}))
            unverified = verify_snapshot(cfg, tier, sid, sizes, str(listing), sha256_file(listing))
            problems += unverified
            result["snapshots"][tier] = {"id": sid, "encrypted": res.encrypted, "kept": res.kept,
                                         "removed": res.removed, "files": len(man), "verified": not unverified}
            print(f"{tier}: snapshot {sid[:8]} - {len(man)} files ({res.encrypted} re-encrypted, "
                  f"{res.kept} unchanged, {res.removed} removed)")
    arts = artefact_paths(p)
    problems += artefact_problems(p, arts)
    if arts:
        sid = backup_tier(cfg, "artefacts", arts)
        man = {}
        for a in arts:
            for f in (sorted(a.rglob("*")) if a.is_dir() else [a]):
                if f.is_file():
                    man[str(f)] = sha256_file(f)
        _atomic_write(p.state_dir / "manifests" / f"{sid}.json", json.dumps({"tier": "artefacts", "files": man}))
        sizes = {f: Path(f).stat().st_size for f in man if not Path(f).is_symlink()}    # restic stores a link as a link
        probe = min(sizes, key=lambda f: sizes[f], default="")
        unverified = verify_snapshot(cfg, "artefacts", sid, sizes, probe, man.get(probe, ""))
        problems += unverified
        result["snapshots"]["artefacts"] = {"id": sid, "files": len(man), "verified": not unverified}
        print(f"artefacts: snapshot {sid[:8]} - {len(man)} files")
    _prune_local_manifests(p, keep=200)


def _prune_local_manifests(p: Paths, keep: int) -> None:
    files = sorted((p.state_dir / "manifests").glob("*.json"), key=lambda f: f.stat().st_mtime)
    for f in files[:-keep]:
        f.unlink(missing_ok=True)


def drill_due(p: Paths, now: datetime) -> bool:
    """Due 28 days after the last PASSING drill. A failed drill does not advance the clock, so the next weekly
    verify retries it instead of leaving a broken backup unchecked for a month."""
    try:
        state = json.loads((p.state_dir / "last_drill.json").read_text())
        last = _parse_time(state["last_ok"])
    except (OSError, ValueError, KeyError, TypeError):
        return True
    return now - last >= timedelta(days=DRILL_INTERVAL_DAYS)


def retention_findings(tier: str, snaps: list[dict], now: datetime) -> list[str]:
    out = []
    if not snaps:
        return [f"{tier}: no snapshot in the repo"]
    newest_t = _parse_time(snaps[-1]["time"])
    if now - newest_t > timedelta(hours=NEWEST_MAX_AGE_HOURS):
        out.append(f"{tier}: newest snapshot is {(now - newest_t).days} day(s) old - backups are not landing")
    if tier == "household":
        oldest_t = _parse_time(snaps[0]["time"])
        if newest_t - oldest_t > timedelta(days=HOUSEHOLD_MAX_AGE_DAYS):     # hard bound, no slack
            out.append(f"household: oldest snapshot is {(newest_t - oldest_t).days} days older than the newest "
                       f"(> {HOUSEHOLD_MAX_AGE_DAYS}) - the411's prune is not running; "
                       "forgotten words outlive the forget")
    return out


def cmd_drill(p: Paths, cfg: Config, now: datetime, force: bool) -> int:
    if not force and not drill_due(p, now):
        print("drill not due (monthly); --force to run now")
        return 0
    findings: list[str] = []
    scratch_root = p.home / ".cache" / "zoe-offbox"
    scratch_root.mkdir(parents=True, exist_ok=True)
    scratch = Path(tempfile.mkdtemp(prefix="drill-", dir=scratch_root))
    os.chmod(scratch, 0o700)
    try:
        for tier in ("household", "secrets", "artefacts"):
            snaps = snapshots(cfg, tier)
            findings += retention_findings(tier, snaps, now)
            if not snaps:
                continue
            snap = snaps[-1]
            target = scratch / tier
            args = ["restore", snap["id"], "--target", str(target)]
            if tier == "artefacts":
                # a 1 GB checkpoint restore every month is not worth the WAN; the served GGUF and the panel's
                # wake model (its only copy off the panel) are small and are what a rebuild needs
                for glob in DRILL_ARTEFACT_GLOBS:
                    args += ["--include", glob]
            restic(cfg, *args)
            local = p.state_dir / "manifests" / f"{snap['id']}.json"
            if tier == "artefacts":
                want = {k: v for k, v in json.loads(local.read_text())["files"].items()
                        if any(fnmatch.fnmatch(Path(k).name, g) for g in DRILL_ARTEFACT_GLOBS)} \
                    if local.exists() else {}
                # restic restores an absolute source path P under <target>/P
                got = {"/" + f.relative_to(target).as_posix(): sha256_file(f) for f in target.rglob("*")
                       if f.is_file()}
            else:
                root = target / str(snap["paths"][0]).lstrip("/")
                got = manifest_of(root)
                if local.exists():
                    want = json.loads(local.read_text())["files"]
                else:          # a new box: compare against the manifest that travelled inside the snapshot
                    want = {ln[66:].strip(): ln[:64] for ln in (root / "MANIFEST.sha256").read_text().splitlines()}
                    findings.append(f"{tier}: no local manifest for {snap['short_id']} (new box?) - compared "
                                    "against the in-snapshot manifest only")
                if tier == "household":
                    want_sha = json.loads(local.read_text()).get("canary_sha256") if local.exists() else None
                    bad_canary, canary_notes = verify_canary(cfg, p, root, want_sha)
                    findings += bad_canary
                    for n in canary_notes:
                        print(n)
            if not want:
                findings.append(f"{tier}: nothing to compare for snapshot {snap['short_id']}")
            elif got != want:
                bad = sorted(k for k in set(want) | set(got) if want.get(k) != got.get(k))
                findings.append(f"{tier}: restore of {snap['short_id']} differs from what was sent in "
                                f"{len(bad)} file(s)")
            else:
                print(f"{tier}: snapshot {snap['short_id']} restored, {len(want)} file(s) checksum-identical")
        month = now.month
        r = restic(cfg, "check", f"--read-data-subset={month}/12", check=False)
        if r.returncode != 0:
            findings.append(f"restic check (data subset {month}/12) failed: exit {r.returncode}")
    except Exception as exc:  # noqa: BLE001 - every failure must reach the alert
        findings.append(f"drill aborted: {type(exc).__name__}: {str(exc)[:300]}")
    finally:
        shutil.rmtree(scratch, ignore_errors=True)
    hard = [f for f in findings if "in-snapshot manifest only" not in f]
    try:
        prev_ok = json.loads((p.state_dir / "last_drill.json").read_text()).get("last_ok")
    except (OSError, ValueError, AttributeError):
        prev_ok = None
    stamp = now.isoformat(timespec="seconds")
    _atomic_write(p.state_dir / "last_drill.json",
                  json.dumps({"time": stamp, "ok": not hard, "last_ok": prev_ok if hard else stamp,
                              "findings": findings}))
    for f in findings:
        print(f"FINDING: {f}")
    if hard:
        alert("monthly off-box restore drill FAILED: " + "; ".join(hard))
        return 1
    print("drill: all checks passed")
    return 0


def safe_join(root: Path, rel: object) -> Optional[Path]:
    """``root / rel`` only when ``rel`` is a non-empty RELATIVE path with no ``..`` and the result stays under
    ``root`` (symlinks resolved); otherwise None."""
    if not isinstance(rel, str) or not rel or "\x00" in rel:
        return None
    pp = Path(rel)
    if pp.is_absolute() or ".." in pp.parts:
        return None
    out = (root / pp)
    try:
        out.resolve().relative_to(root.resolve())
    except ValueError:
        return None
    return out


def is_zoe_box(p: Paths) -> bool:
    """This host RUNS the off-box backup: the unit is installed. The identity must never be used here."""
    units = p.home / ".config" / "systemd" / "user"
    return any((units / f"zoe-offbox-backup.{s}").exists() for s in ("service", "timer"))


def cmd_restore(p: Paths, cfg: Config, identity: Path, tier: str, target: Path, snapshot: str,
                allow_on_box: bool = False) -> int:
    """OWNER / disaster recovery: restic restore, then age-decrypt back to the original paths and verify each
    plaintext sha256 against the encrypted index. Run where the identity is - never on a box that runs the backup."""
    if tier != "artefacts":
        if is_zoe_box(p) and not allow_on_box:
            raise Refused("this host runs zoe-offbox-backup: the age identity must never be used on the box (vault "
                          "O5). Restore on the owner's machine; on a REPLACEMENT box before its units are installed, "
                          "pass --allow-on-box and delete the identity afterwards", alert=False)
        try:
            identity.resolve().relative_to(p.config_dir.resolve())
            raise Refused("the identity file given is inside the backup config dir; the identity never lives there", alert=False)
        except ValueError:
            pass
    target.mkdir(parents=True, exist_ok=True)
    raw = Path(tempfile.mkdtemp(prefix="raw-", dir=target))
    restic(cfg, "restore", snapshot, "--target", str(raw), "--tag", f"zoe-{tier}", "--host", HOST_TAG)
    if tier == "artefacts":
        print(f"artefacts restored (plain) under {raw}")
        return 0
    idx_files = list(raw.rglob("index.json.age"))
    if len(idx_files) != 1:
        raise RuntimeError("restored snapshot has no single index.json.age")
    stage = idx_files[0].parent
    dec = subprocess.run([cfg.age, "-d", "-i", str(identity), str(stage / "index.json.age")], capture_output=True)
    if dec.returncode != 0:
        raise RuntimeError("cannot decrypt the index with that identity")
    index = json.loads(dec.stdout)
    bad = 0
    out_root = target / "plain"
    for name, meta in index.items():
        # The index is attacker-writable (anyone with the box has the PUBLIC recipient), so neither path is trusted:
        # both must stay under their roots, or a forged index writes outside the restore dir on the owner's machine.
        src = safe_join(stage, name)
        dst = safe_join(out_root, meta["rel"])
        if src is None or dst is None:
            bad += 1
            print(f"REFUSED unsafe path in the index: {name!r} -> {str(meta.get('rel'))!r}")
            continue
        dst.parent.mkdir(parents=True, exist_ok=True)
        r = subprocess.run([cfg.age, "-d", "-i", str(identity), "-o", str(dst), str(src)],
                           capture_output=True)
        if r.returncode != 0 or sha256_file(dst) != meta["sha256"]:
            bad += 1
            print(f"MISMATCH {meta['rel']}")
    shutil.rmtree(raw, ignore_errors=True)
    print(f"{tier}: {len(index) - bad}/{len(index)} file(s) decrypted and verified under {out_root}")
    return 1 if bad else 0


def main(argv: Optional[list[str]] = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    sub = ap.add_subparsers(dest="cmd", required=True)
    sub.add_parser("check")
    sub.add_parser("configured", help="read-only: exit 0 configured, 6 not configured (the night flow asks before starting its off-box stage)")
    pl = sub.add_parser("plan", help="dry run: what the next backup WOULD send (counts and sizes only); needs no config")
    pl.add_argument("--json", action="store_true")
    sub.add_parser("drill-key", help="OWNER: make the drill key (decrypts the drill canary only)")
    nt = sub.add_parser("notify", help="send one alert line (used by zoe-backup-verify.sh)")
    nt.add_argument("text")
    b = sub.add_parser("backup")
    b.add_argument("--ignore-window", action="store_true", help="lab/manual: run inside the night window")
    d = sub.add_parser("drill")
    d.add_argument("--force", action="store_true")
    d.add_argument("--ignore-window", action="store_true")
    r = sub.add_parser("restore")
    r.add_argument("--identity", type=Path, required=True)
    r.add_argument("--tier", choices=tuple(RETENTION), required=True)
    r.add_argument("--target", type=Path, required=True)
    r.add_argument("--snapshot", default="latest")
    r.add_argument("--allow-on-box", action="store_true",
                   help="disaster recovery on a REPLACEMENT box before its backup units are installed")
    ns = ap.parse_args(argv)
    if ns.cmd == "notify":
        alert(ns.text)
        return 0
    p = Paths.from_env()
    if ns.cmd == "configured":
        # "Not configured" = the owner never set it up: no offbox.env at all (the same test zoe-backup-verify.sh uses for the off-box drill). A config that EXISTS but is
        # half-filled or unsafe answers "configured", so the run starts and fails or refuses LOUDLY, exactly as it always has. No network, no alert, nothing read but a stat.
        if not (p.config_dir / "offbox.env").is_file():
            print("not configured: no offbox.env (runbook: offbox-backup.md)")
            return EXIT_NOT_CONFIGURED
        print("configured")
        return 0
    now = datetime.now().astimezone()
    if ns.cmd == "plan":
        pl_ = plan(p)
        try:
            cfg = load_config(p)
            ready = (f"target: {cfg.target.kind if cfg.target else '?'} - ready; drill key: "
                     f"{'yes' if drill_key_paths(p)[0].is_file() else 'no (owner step: drill-key)'}")
        except (NotConfigured, Refused) as exc:
            ready = f"target: NOT READY - {exc}"
        if ns.json:      # one JSON document and nothing else, so a caller can parse stdout
            print(json.dumps({**pl_, "target_status": ready}, indent=1))
        else:
            print(render_plan(pl_))
            print(ready)
        return 0
    if ns.cmd == "drill-key":
        return cmd_drill_key(p)
    try:
        cfg = load_config(p)
        if ns.cmd in ("backup", "drill"):
            key_alert_state(p, now, missing=False)
        if ns.cmd == "check":
            print(f"configured: target {cfg.target.kind if cfg.target else '?'}, recipients {cfg.recipients}, restic {cfg.restic}, age {cfg.age}")
            print(f"household sources: {[s.label for s in household_sources(p) if s.path and s.path.exists()]}")
            print(f"secret files: {len(secret_files(p))}; artefacts: {[str(a) for a in artefact_paths(p)]}")
            return 0
        if ns.cmd == "restore":
            return cmd_restore(p, cfg, ns.identity, ns.tier, ns.target, ns.snapshot, ns.allow_on_box)
        if not getattr(ns, "ignore_window", False):
            preflight(now, int(os.environ.get("ZOE_OFFBOX_MEM_FLOOR_MB", MEM_FLOOR_MB)))
        if ns.cmd == "backup":
            return cmd_backup(p, cfg, now)
        return cmd_drill(p, cfg, now, ns.force)
    except NotConfigured as exc:
        print(f"not configured: {exc}", file=sys.stderr)
        if ns.cmd == "backup" and (p.config_dir / "offbox.env").is_file():    # half set up; a box never set up writes nothing
            record_no_backup(p, now, "failed", str(exc))
        return 2
    except Refused as exc:
        print(f"refused: {exc}", file=sys.stderr)
        if ns.cmd == "backup":      # before the alert: nothing that breaks there may leave the old record standing
            record_no_backup(p, now, "refused", str(exc))
        if ns.cmd in ("backup", "drill") and exc.alert:
            if isinstance(exc, KeyMissing):
                key_alert_state(p, now, missing=True)
            else:
                alert(f"{ns.cmd} refused on {socket.gethostname()}: {exc}")
        return EXIT_REFUSED_LOUD if exc.alert else EXIT_REFUSED_QUIET
    except Exception as exc:  # noqa: BLE001
        print(f"FAILED: {type(exc).__name__}: {exc}", file=sys.stderr)
        if ns.cmd == "backup":
            record_no_backup(p, now, "failed", f"{type(exc).__name__}: {str(exc)[:300]}")
        alert(f"{ns.cmd} FAILED: {type(exc).__name__}: {str(exc)[:300]}")
        return 1


if __name__ == "__main__":
    sys.exit(main())
