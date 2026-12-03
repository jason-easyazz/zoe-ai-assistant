---
type: Runbook
title: Panel care - deploy that reverts itself, drift check, settings backup and restore
description: How the operator updates the wall panel's voice daemon with scripts/setup/panel_care.py (stage, parse-check with the panel's own interpreter, backup, swap, restart, verify, automatic revert), checks what the panel runs against the repo, rolls back by hand, backs up and restores the panel's settings outside the repo, compares env NAMES with the example, reads panel health, and the one-time setup. Lists what was not verified on the real panel.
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
(status, uptime, build, code sha, speaker model). Exit 0 = same files and healthy, 1 = drift or unhealthy,
2 = unreachable.

## Deploy

    python3 scripts/setup/panel_care.py deploy --dry-run    # read-only probes + the plan
    python3 scripts/setup/panel_care.py deploy

Order: refuse uncommitted shipped files (`--allow-dirty` ships them, `BUILD.json` then says
`<sha>-dirty`) -> read the panel (md5 per file, the commit each matches) -> refuse a panel file that
matches no commit (`--force-drift` overwrites it) -> nothing changed = "nothing to do", exit 0 ->
`pi-requirements.txt` changed = stop, exit 6 (below) -> take `~/.zoe-voice/.panel-care.lock` -> stage
the changed files as `<file>.new` and check their md5 -> parse-check each with the PANEL's interpreter
(`.py` compiled without writing bytecode, `.json` loaded, `.sh` `bash -n`) -> copy the current files and
`BUILD.json` to `<file>.bak-YYYYmmdd-HHMMSS` -> swap -> write `BUILD.json` -> `systemctl --user restart
zoe-voice` -> verify. Verify = md5 of every shipped file equals the source; the unit is `active` (30 s);
`/health` answers (30 s) and reaches `status: ok` (120 s; the daemon says `degraded` while an acting
ResNet34 model is not ready) and names this build and the daemon's sha256; the log written since the
restart has a `Listening on panel=` line (90 s), and it is still active with no traceback after a short
settle window (`--settle`, 5 s). `/health` MUST report `code_sha256`, and it must equal the shipped daemon's.
Any failure before the swap leaves the panel untouched (exit 4, "nothing was swapped"). From the swap on,
EVERY way out - a failed check, an ssh timeout or dropped connection (`--ssh-timeout`, 60 s), a hung restart
(`--restart-timeout`, 90 s), Ctrl-C, any error - goes through one recovery: put the backups back (a file
that was new is removed), restart, and verify the old version the same way, including its sha256 (read from
the backup on the panel; only demanded when the running daemon reported `code_sha256` before the deploy, since
an older daemon predates the field): exit 4 "back on the previous version ... verified healthy". If the
recovery fails or hangs too: exit 5, a table of which version each file is now, the unit and `/health` state,
and the exact commands. The lock is released on every path. Success prunes backup sets beyond the last 5 (`--keep`);
only the shipped files' `.bak-*` are pruned. Only the exception CLASS of a traceback is printed, never its
text. Shipped set (`SHIPPED_FILES`): the daemon, every sibling module it imports, the ResNet34 embedder +
its public artifacts + fetch helper, the hand-run enrolment flow, `pi-requirements.txt`. The unit file is
never shipped (the Jetson template once killed the panel daemon); it is restored from a settings backup.

**Requirements changed (exit 6).** A pip install cannot be reverted by the tool, so it stops before touching
anything and prints the pin lines added and removed. By hand, on the panel: copy the venv
(`cp -a ~/.zoe-voice/venv ~/.zoe-voice/venv.bak-<date>`), stage the new file from the repo and run
`~/.zoe-voice/venv/bin/pip install -r <that file>`, then re-run `deploy --requirements-installed`. To undo:
stop the unit, move the venv copy back, restart.

## Roll back by hand

On the panel, for the backup suffix the deploy printed (`ls ~/.zoe-voice/*.bak-*`):

    cp -p ~/.zoe-voice/<file>.bak-<ts> ~/.zoe-voice/<file>     # each file the deploy changed, and BUILD.json
    systemctl --user restart zoe-voice
    tail -n 40 ~/.zoe-voice/voice.log                          # a "Listening on panel=" line, no traceback

then `panel_care.py check` from the box. A file the deploy added has no backup: remove it. If
`~/.zoe-voice/.panel-care.lock` was left by a crashed run, `rmdir` it after checking no run is live.

## Settings: back up, compare, restore

    python3 scripts/setup/panel_care.py backup [--sudo]
    python3 scripts/setup/panel_care.py env-diff [--backup <dir>]
    python3 scripts/setup/panel_care.py restore <dir> [--only <panel path>]... [--dry-run]

`backup` copies `~/.zoe-voice/.env.voice`, `/etc/zoe-voice.env`, the `zoe-voice` user unit and its
drop-ins, the kiosk's `/opt/TouchKio/config.json` and `start-kiosk.sh`, `/etc/systemd/system/zoe-kiosk.service`,
`~/.config/openbox/autostart` and `~/.config/autostart/*.desktop` (whichever exist) to
`~/.zoe/panel-backups/<YYYYmmdd-HHMMSS>/` (directories 0700, files 0600, `manifest.json` with path, mode,
md5 and size; no values). It refuses a destination inside the repository and prints no value. A file the
panel user cannot read is listed; `--sudo` reads it with `sudo -n` (fails cleanly if a password is asked).

`env-diff` reads the env files in a backup (default the newest) and prints NAMES only: set on the panel and
read by the code but not in `scripts/setup/zoe-voice.env.example` (document it), set on the panel and read
by nothing (dead), active in the example but unset on the panel, and set in both env files (the user file
wins). The example is the one documented list; `tests/unit/test_panel_as_code.py` already fails when the
daemon reads a name the example does not list. For values (non-secret only) use
`scripts/maintenance/panel_env_drift.py --show-values`.

`restore` checks each backup copy against its manifest md5, skips files already identical, and lists files
the panel user cannot write (`/etc`, `/opt`) with what to copy by hand with sudo. Before writing it takes a
fresh `-pre-restore` backup, and refuses (exit 3) if a file it would overwrite could not be saved. A changed
env or unit file restarts `zoe-voice` and is verified as in deploy. From the first write on, every way out (a
failed check, a dropped connection part-way through the files, a hung restart, Ctrl-C) puts the pre-restore
copies back, removes files the restore created, reloads, restarts and verifies (exit 4), or exits 5 naming the
pre-restore copy. Kiosk files apply at the next
kiosk start; nothing restarts the kiosk.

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
