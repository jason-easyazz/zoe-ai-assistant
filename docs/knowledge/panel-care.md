---
type: Runbook
title: Panel care - deploy that reverts itself, drift check, settings backup and restore
description: How the operator updates the wall panel's voice daemon with scripts/setup/panel_care.py (stage, parse-check with the panel's own interpreter, backup, swap, restart, verify, automatic revert), checks what the panel runs against the repo, rolls back by hand, backs up and restores the panel's settings outside the repo, compares env NAMES with the example, reads panel health, ships a rendered reflex sound bank (reflex-bank), and the one-time setup. Lists what was not verified on the real panel.
tags: [panel, deploy, rollback, backup, settings, runbook, voice-daemon]
timestamp: 2026-12-03T12:00:00+08:00
---

# Panel care

`scripts/setup/panel_care.py` (stdlib Python, run from the box, from a clean worktree, never the live
checkout) is the ONE tool for the panel's voice daemon and its settings. It replaced
`scripts/setup/deploy-pi-voice.sh` (removed 2026-12-03; git keeps it), which baked in an address and
user, installed pip packages unattended and only printed a rollback. Tests: `tests/unit/test_panel_care.py`
(a fake ssh runs every remote command in a temp "panel home"; nothing reaches a real host).

## One-time setup (operator)

1. An ssh config alias for the panel in `~/.ssh/config` on the box (key login, `BatchMode` works). The
   address and user live there and nowhere in the repo.
2. `export PANEL_SSH_HOST=<your alias>` (or pass `--host <alias>` every time). There is no default.
3. Defaults match the panel's layout: daemon in `~/.zoe-voice/` (relative to the panel user's home, so the
   user name does not matter), interpreter `~/.zoe-voice/venv/bin/python3`, USER unit `zoe-voice`, log file
   `~/.zoe-voice/voice.log`, `/health` on 127.0.0.1:7777. Override with `--daemon-dir`, `--python`,
   `--unit`, `--log-file`, `--health-port`.

## Check drift (changes nothing)

    python3 scripts/setup/panel_care.py check

Per shipped file: same as the source, an older committed version (names the commit), not on the panel,
or "matches NO known commit" (a hand edit on the panel). Then `BUILD.json`, the unit state and `/health`
(status, uptime, build, code sha, speaker model). A running daemon whose `code_sha256` is not the source
daemon's is drift too (files changed without a restart, or an interrupted deploy). Exit 0 = same files, the
source daemon running, and healthy; 1 = drift or unhealthy; 2 = unreachable.

## Deploy

    python3 scripts/setup/panel_care.py deploy --dry-run    # read-only probes + the plan
    python3 scripts/setup/panel_care.py deploy

Order: refuse uncommitted shipped files (`--allow-dirty` ships them, `BUILD.json` then says
`<sha>-dirty`) -> read the panel (md5 and mode per file, the commit each matches) -> refuse a panel file
that matches no commit (`--force-drift` overwrites it) -> nothing changed (content AND mode) = "nothing to
do", exit 0 - but only when the running daemon's `code_sha256` is the source daemon's (when reported) and the panel is
healthy; otherwise it REFUSES (exit 1, nothing changed: with the files already matching there is no older version
to revert to, so a restart is left to a human) -> `pi-requirements.txt` changed = stop, exit 6 (below) -> take the lock directory
`~/.zoe-voice/.panel-care.lock/` -> re-read the panel under the lock (a change since the plan = exit 3,
nothing touched) -> stage the COMPLETE new set (changed files + `BUILD.json`) in
`.panel-care.lock/new.<run generation>/` (per run, so a staging writer left over from a cut ssh can never
reach a later run's files), each with the mode git records (100755 -> 755, else 644), and check their md5 ->
parse-check each with the PANEL's interpreter (`.py` compiled without writing bytecode, `.json` loaded, `.sh`
`bash -n`) -> copy the COMPLETE backup (every file the swap replaces, `cp -p`, plus an `ABSENT` list of the
names it adds) to `~/.zoe-voice/.panel-care-backups/<YYYYmmdd-HHMMSS>/` -> swap -> `systemctl --user restart
zoe-voice` -> verify. Verify = md5 AND mode of every shipped file equal the source; the unit is `active`
(30 s); `/health` answers (30 s), reaches `status: ok` (120 s; the daemon says `degraded` while an acting
ResNet34 model is not ready), names this build, and MUST report `code_sha256` equal to the shipped daemon's;
the log written since the restart has a `Listening on panel=` line (90 s), and the unit is still active with
no traceback after a settle window (`--settle`, 5 s).

**What is atomic and what is not.** Each live change is a `rename()` inside the daemon directory, which is
atomic per file. The swap is one rename per changed file plus one for `BUILD.json`, all in ONE remote job,
so a reader can briefly see some new files beside old ones. A whole-set swap (one directory rename) is not
possible because the daemon directory also holds the venv, the env file and the log. Staging and the backup are
complete directories prepared before anything live changes. A revert copies each backup to a temp name and
renames it in (atomic per file, not as a set).

**Remote jobs and recovery.** Every mutating remote step (the backup copy, the swap, the restart, the revert copy-back, a restore's renames and
`daemon-reload`, pruning) runs as a job: its own session (`setsid`) under a remote `timeout` (`--ssh-timeout`, 60 s), its
session id in `.panel-care.lock/job-*.pid`, its output in a log beside it. Cutting the local ssh does not stop
a remote shell, so from the swap on, EVERY way out (a failed check, an ssh timeout or dropped connection, a
hung restart `--restart-timeout` 90 s, Ctrl-C, any error) goes through one recovery that FIRST writes a fence
(a job that had not started yet refuses to start), kills every recorded job session and CONFIRMS with
`pgrep -s` that none is left, and that the user manager has no queued job for the unit. A probe that FAILS
(a missing lock dir, an unreadable pid file, a pgrep error, a failed `systemctl --user list-jobs`) is "unknown",
never "nothing running": with no positive answer inside the window the job counts as not confirmed stopped. Only then does it copy the backup back, remove the names the deploy added,
restart, and verify the old version the same way, including its mode and sha256 (read from the backup; only
demanded when the running daemon reported `code_sha256` before the deploy, since an older daemon predates the
field): exit 4 "back on the previous version ... verified healthy". If a job cannot be confirmed stopped:
exit 5, nothing is restored (the job could still be changing files), and the lock is KEPT. If the recovery
itself fails or hangs: exit 5 with a table of which version each file is now, the unit and `/health` state,
and the exact commands. Success prunes backup sets beyond the last 5 (`--keep`). Only a strict exception
class name from a traceback is printed (a dotted identifier); anything else prints as "traceback (class
unreadable)", never log text. Shipped set (`SHIPPED_FILES`): the daemon, every sibling module it imports, the
ResNet34 embedder + its public artifacts + fetch helper, the hand-run enrolment flow, `pi-requirements.txt`.
The unit file is never shipped (the Jetson template once killed the panel daemon); it is restored from a
settings backup.

**Requirements changed (exit 6).** A pip install cannot be reverted by the tool, so it stops before touching
anything and prints the pin lines added and removed. By hand, on the panel: copy the venv
(`cp -a ~/.zoe-voice/venv ~/.zoe-voice/venv.bak-<date>`), stage the new file from the repo and run
`~/.zoe-voice/venv/bin/pip install -r <that file>`, then re-run `deploy --requirements-installed`. To undo:
stop the unit, move the venv copy back, restart.

Not jobs, by design: taking the lock (`mkdir`; a job needs the lock dir), the unlock (removes the lock only while
it still holds this run's generation, so a late one never removes another run's lock), and the staging writes
(their data comes over stdin, too large for a job's argument; each goes to a per-run path that nothing later
reuses).

From the swap (deploy) or the first staged write (restore) the lock is KEPT unless an outcome is verified: deployed,
restored, or reverted and verified. Ctrl-C or any error while the recovery stops and confirms the jobs counts as
"not confirmed": exit 5 with the state report, never re-raised (as for any other Ctrl-C after the swap).

Known limit: a restore staging write whose ssh was cut can reach the panel after the recovery's one sweep of
`<path>.panel-care.new.*` and leave such a file beside its target. It is created owner-only (umask 077) and
nothing ever renames it live (each run stages and renames under its own generation's name); delete it by hand.
Deploy staging has no such leftover: its per-run directory is gone, so a late write fails.

**Remote jobs, and the files that track them.** Every tracked job runs through `Panel.job` (the generation-checked
wrapper). Jobs: deploy backup copy, swap, restart (deploy, restore and both recoveries), revert copy-back, prune,
restore rename, restore `daemon-reload`, the recovery's rename and `daemon-reload`. The lock is never removed
until `stop_jobs` has confirmed every one of them gone, on every way out (success, refusal, error, Ctrl-C).

| File (in `~/.zoe-voice/`) | Created by | Removed by | What confirms the session is gone |
|---|---|---|---|
| `.panel-care.lock/` | `_lock` (`mkdir`) | `_unlock`, only after `stop_jobs` confirms, and only while `gen` is still this run's; kept on any unverified outcome | `stop_jobs` (below) |
| `.panel-care.lock/gen` | `_lock`; rewritten by `stop_jobs` under `gen.lock` | with the lock dir | n/a (the fence: a job of an older generation refuses to start) |
| `.panel-care.lock/gen.lock` | the job wrapper / `stop_jobs` (`flock`) | with the lock dir | n/a |
| `.panel-care.lock/job-<id>.pid` (session id) | the job wrapper, under `gen.lock`, before the job runs | the waiter only when `pgrep -s` exits 1 (whole session gone, not just the leader); else `stop_jobs` after every session is gone and the user manager has no job for the unit; else with the lock dir after that confirmation | `pgrep -s <id>` exit 1 (an error is "alive"), then `systemctl --user list-jobs` exit 0 with no job for the unit |
| `.panel-care.lock/job-<id>.log` | the waiter's redirect | the waiter; else with the lock dir | n/a |
| `.panel-care.lock/new.<gen>/` (deploy staging) | `_deploy_locked` (plain `mkdir`, `cat >` over stdin) | the swap (renamed live), `unstage`, the recovery, the unlock | not a job: a late write fails, its directory is gone |
| `.panel-care-backups/<ts>/` | the backup job | the prune job (beyond `--keep`) | as for any job |
| `<path>.panel-care.new.<gen>` (restore staging, beside the target) | `_stage_settings` (plain, stdin, umask 077) | the rename job; the recovery's sweep | not a job: see the known limit above |

## Roll back by hand

First make sure no panel_care job is alive: for each `~/.zoe-voice/.panel-care.lock/job-*.pid`,
`pgrep -s <that number>` must print nothing (`kill -KILL -- -<number>` if it does). Then, for the backup the
deploy printed (`ls ~/.zoe-voice/.panel-care-backups/`):

    cp -p ~/.zoe-voice/.panel-care-backups/<ts>/<file> ~/.zoe-voice/<file>   # each file in that folder
    rm -f ~/.zoe-voice/<name>                                                # each name listed in its ABSENT
    systemctl --user restart zoe-voice
    tail -n 40 ~/.zoe-voice/voice.log                    # a "Listening on panel=" line, no traceback
    rm -r ~/.zoe-voice/.panel-care.lock

then `panel_care.py check` from the box. Backups from the old script (`<file>.bak-<ts>` beside the files) are
left alone and no longer pruned.

## Settings: back up, compare, restore

    python3 scripts/setup/panel_care.py backup [--sudo]
    python3 scripts/setup/panel_care.py env-diff [--backup <dir>]
    python3 scripts/setup/panel_care.py restore <dir> [--only <panel path>]... [--dry-run]

`backup` copies `~/.zoe-voice/.env.voice`, `/etc/zoe-voice.env`, the `zoe-voice` user unit and its
drop-ins, the kiosk's `/opt/TouchKio/config.json` and `start-kiosk.sh`, `/etc/systemd/system/zoe-kiosk.service`,
`~/.config/openbox/autostart` and `~/.config/autostart/*.desktop` (whichever exist) to
`~/.zoe/panel-backups/<YYYYmmdd-HHMMSS>/` (directories 0700, files 0600, `manifest.json` with path, mode,
md5 and size; no values; a symlinked file's mode is its target's, and restore writes a regular file). It refuses a destination inside ANY git work tree (a `.git` file starting `gitdir:` or a `.git` folder with `HEAD`, in it or above it) and prints no value. A file the
panel user cannot read is listed; `--sudo` reads it with `sudo -n` (fails cleanly if a password is asked).

`env-diff` reads the env files in a backup (default the newest) and prints NAMES only: set on the panel and
read by the code but not in `scripts/setup/zoe-voice.env.example` (document it), set on the panel and read
by nothing (dead), active in the example but unset on the panel, and set in both env files (the user file
wins). The example is the one documented list; `tests/unit/test_panel_as_code.py` already fails when the
daemon reads a name the example does not list. For values (non-secret only) use
`scripts/maintenance/panel_env_drift.py --show-values`.

`restore` checks each backup copy against its manifest md5, skips files already identical in content AND mode (an env file must be owner-only; a mode-only fix is listed as `mode only: <now> -> <wanted>` and goes through the same verify-or-revert), and lists files
the panel user cannot write (`/etc`, `/opt`) with what to copy by hand with sudo. It takes the lock, re-reads
each file it will write (a change since the plan = exit 3, nothing written), then takes a fresh `-pre-restore`
backup under the lock, and refuses (exit 3) if a file it would overwrite could not be saved. A changed
env or unit file restarts `zoe-voice` and is verified as in deploy. Each file is staged beside its target
(`<path>.panel-care.new`, md5-checked, with its mode), then ONE remote job renames them all in (atomic per
file, not as a set). From the first staged write on, every way out (a failed check, a dropped connection
part-way through the files, a failed `daemon-reload`, a hung restart, Ctrl-C) first stops and confirms the
rename job gone, then puts the pre-restore copies back the same way, removes files the restore created,
reloads, restarts and verifies (exit 4), or exits 5 naming the pre-restore copy (lock kept if a job could not
be confirmed stopped). Kiosk files apply at the next kiosk start; nothing restarts the kiosk.

## Ship a reflex sound bank

    python3 scripts/setup/panel_care.py reflex-bank --dry-run <bank-root>
    python3 scripts/setup/panel_care.py reflex-bank <bank-root>

The reflex bank (`<voice>/<sha8>/{manifest.json,mm_NN.wav}`, rendered by the owner, never committed) is not a
shipped file: this sends it to `<daemon-dir>/reflex/` on its own. Before anything is sent the panel's own
loader (`zoe_voice_reflex.load_bank_dir`, from this repo) must pass every bank, and each bank directory's
entries must be exactly the manifest plus its takes; anything else is refused (exit 3, counts and kinds only).
Each file is sha256-checked on the panel before its rename, the manifest last (a cut run leaves a bank the
loader never uses; re-run to finish). Nothing is deleted and nothing restarts: the daemon loads the bank at its
next start. Record and switch-on steps: [voice-reflex.md](voice-reflex.md).

## Read panel health

`panel_care.py check` prints the daemon's `/health`: `status`, `uptime_s`, `build` (from `BUILD.json`),
`code_sha256`, `speaker_model`. By hand: `ssh <alias> curl -fsS http://127.0.0.1:7777/health`. The panel
does not yet push its health to Zoe; that is the next change set (design: heartbeat on the existing
announcement poll, stored per panel in zoe-data memory, one flag default off).

## Not verified

Nothing here has run against the real panel: no ssh, no deploy, no backup was made. Verified only against
the fake panel in the tests. Unverified until the first real run: the real `md5sum`/`stat`/`systemctl --user`
behaviour over a non-interactive ssh session (the user unit needs the user's systemd instance, normally
lingering); that the real daemon writes the listening line within 90 s; the real paths of the kiosk files
and whether `/etc/zoe-voice.env` exists on the panel and is readable by its user; how long `/health` stays
`degraded` with ResNet34 acting. First real use: `check`, then `deploy --dry-run`, then `backup`, then
`env-diff`, before any real deploy.
