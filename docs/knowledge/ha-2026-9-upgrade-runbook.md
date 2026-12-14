---
type: Runbook
title: Home Assistant 2026.5.2 → 2026.9 upgrade runbook (B0.12)
description: Step-by-step, one monthly release at a time, container upgrade of the Zoe-hosted Home Assistant from 2026.5.2 to 2026.9.x — preconditions, the 2026.9 LLM tool-name prefix change and how Zoe's bridge tolerates both schemes, the pending `config_entry_only_mcp_server` repair, the 2026.10 MCP `require_admin` default and `device_id` meta (follow-up), verification and rollback.
tags: [home-assistant, upgrade, runbook, mcp, llm-tools, b0.12]
timestamp: 2026-09-26T00:00:00Z
---

# Home Assistant 2026.5.2 → 2026.9 upgrade runbook (B0.12)

Program item **B0.12** in [beat-the-bar-2026-program.md](../architecture/beat-the-bar-2026-program.md).
Background: [state-of-zoe-review-2026-09-25.md §5.7](state-of-zoe-review-2026-09-25.md).

## What changed upstream (verified 2026-09-26)

| fact | source |
|---|---|
| **2026.9 prefixes every LLM / Assist-API / MCP tool name with the offering domain**, separator `__`: `GetLiveContext` → `homeassistant__GetLiveContext`, `HassTurnOn` → `intent__HassTurnOn`, `GetDateTime` → `llm__GetDateTime`, scripts → `script__<name>`. Intents are prefixed by the integration that **registers** them, not `intent__` across the board: `light__HassLightSet`, `climate__HassClimateSetTemperature`, `media_player__HassMediaPause`, `assist_satellite__HassBroadcast`, `todo__HassListAddItem`. Two tools were renamed outright: `calendar_get_events` → `calendar__get_events`, `todo_get_items` → `todo__get_items`. | core PR [#179938](https://github.com/home-assistant/core/pull/179938) (merged 2026-08-24); [2026.9 release notes](https://www.home-assistant.io/blog/2026/09/02/release-20269/) |
| Unprefixed names are reported via `frame.report_usage` (error for core, warning for custom integrations) from 2026.9 and **stop working in 2027.3** (`TOOL_PREFIX_BREAKS_IN_HA_VERSION = "2027.3"`). | `homeassistant/components/llm/__init__.py` in #179938 |
| **MCP server `require_admin`** (core PR [#180713](https://github.com/home-assistant/core/pull/180713), merged 2026-08-30 → ships in 2026.10): restricts `/api/mcp`, `/mcp_server/sse`, `/mcp_server/messages` to admin users. **New config entries enable it; a minor-version migration adds it *disabled* to existing entries**, so upgrading does not change behaviour — but any entry Zoe creates after the upgrade will require an admin token. Even before this, non-`assist` LLM APIs on the MCP server are admin-only. | PR body; `mcp_server/http.py` on `dev` |
| **MCP `device_id` meta** (core PR [#182057](https://github.com/home-assistant/core/pull/182057), merged 2026-09-13 → 2026.10): a client sends `params._meta["io.home-assistant/device_id"]` and HA uses it as `LLMContext.device_id`, so area-aware tools ("turn on the lights") resolve to that device's area. An HTTP-header variant (`Home-Assistant-Device-Id`, PR #182625) is still open. | PR bodies |
| Breaking changes in the intermediate releases (2026.6, 2026.7, 2026.8) touch none of Zoe's surface (conversation/Assist, wyoming, auth, http, recorder, custom-component API). 2026.9's other breaking items: Update install/skip and Z-Wave lock credential actions now need an admin account; vacuum `battery_level` removed; persistent-notification update type renamed; KNX/UniFi Protect/Flexit changes. | release notes 2026.6 / .7 / .8 / .9 |

## Where Zoe names HA LLM tools — the sweep result

The sweep (2026-09-26, this repo at `main`) found **no live call site** that sends an HA LLM tool name to HA:

- `services/homeassistant-mcp-bridge/main.py` is a pure REST bridge (`/api/states`, `/api/services/<domain>/<service>`, `/api/config`); it never speaks the Assist LLM API or HA's MCP server.
- `services/zoe-data` talks to HA only through that bridge (`ZOE_HA_BRIDGE_URL`, port 8007): `routers/ha_control.py`, `smart_home_service.py`, `zoe_agent.py`, `intent_router.py`, `mcp_server.py`. No `HassTurnOn`/`GetLiveContext` strings; `intent_router.py` only *mentions* `HassGetCurrentTime/Date` in comments (its own clock intent mirrors them).
- The router corpus (`labs/router-90-campaign`, `services/zoe-data/models`) and the `labs/flue-zoe-brain-2x` tools use Zoe's own tool names, not HA's.
- `homeassistant/custom_components/zoe_conversation` runs *inside* HA and routes Assist text **to** Zoe; it does not consume the LLM API.
- `tests/intent_system/test_classification.py` asserts `intent.name == "HassTurnOn"` on a Zoe-internal classifier (`intent_system.classifiers`) that no longer exists in the tree — a dead legacy test, not an HA call site.
- HA's own `mcp_server` integration is **not loaded** on the live 2026.5.2 (`/mcp_server/sse` → 404; not in `/api/config` `components`). Zoe does not consume it today.

So the upgrade cannot break a tool-name call site today. The exposure is forward-looking — the moment Zoe consumes HA's MCP server or Assist LLM API (the B0.12 `device_id` follow-up does exactly that), names must be spelled per the connected HA's scheme. That is now centralised:

- **`services/homeassistant-mcp-bridge/ha_tool_names.py`** — base-name → domain table, `ha_tool_name(base, scheme)`, `script_tool_name(id, scheme)`, `normalize_tool_name(inbound, scheme=…)` (accepts either scheme, **rejects unknown names**; the detected scheme is what lets a legacy HA's bare script names — `morning`, `_3am_check` — resolve, since those are otherwise indistinguishable from unknown bare names), and `HaToolNameSchemeDetector` (reads `/api/config` `version` once, caches, logs the chosen scheme once; `HA_TOOL_NAME_SCHEME=legacy|prefixed` pins it).
- **`GET /tools/names`** on the bridge (port 8007) returns `{scheme, ha_version, tools: {base: spelling}}`; **`GET /tools/names/<name>`** normalises a name in either scheme (404 for unknown). `GET /` reports `tool_name_scheme` once detected.
- Tests: `services/homeassistant-mcp-bridge/tests/test_ha_tool_names.py` (ci_safe; enumerated in `validate.yml`).

## Preconditions

1. **This PR merged and the bridge container rebuilt** (`docker compose build homeassistant-mcp-bridge && docker compose up -d homeassistant-mcp-bridge`; `/app` is volume-mounted, so a restart alone also picks the code up). `curl -s localhost:8007/tools/names | python3 -c 'import json,sys; print(json.load(sys.stdin)["scheme"])'` → `legacy` against 2026.5.2 (no `jq` on the box).
2. **Backup the config dir** (bind-mounted `./homeassistant:/config` in `docker-compose.yml`, i.e. `/home/zoe/assistant/homeassistant/` — `.storage/` holds the registries, config entries and auth, `home-assistant_v2.db` is the recorder history; neither is in git). The upgrade block below takes it **with HA stopped** (a hot copy of the SQLite recorder can be inconsistent) and **verifies the archive lists both `.storage/` and the recorder db before anything else runs**. Take a fresh one before EACH monthly step — `.storage` migrations AND recorder schema bumps are forward-only, and the backup from immediately before a step is that step's only rollback point.
3. **Pin the image tag.** `docker-compose.yml` used `ghcr.io/home-assistant/home-assistant:stable` until 2026-10-28 (the `# pinned: sha256:…` comment was documentation, not a pin); it is now a real `tag@sha256:` pin (currently 2026.12.2, see the last section) guarded by `tests/unit/test_ha_image_pin.py`. A bare `docker compose pull` would jump 2026.5.2 → 2026.9.3 in one hop. For the stepped upgrade, edit the tag per step (`:2026.6.4`, `:2026.7.x`, `:2026.8.x`, `:2026.9.3` — use the latest patch of each month from `gh api repos/home-assistant/core/releases`) and only return to `:stable` at the end if that policy is kept.
4. **Custom components on the box** (`/home/zoe/assistant/homeassistant/custom_components/`): `auth_oidc` (Zoe SSO — the login path), `hacs`, `localtuya`, `zoe_conversation`. These are the likeliest breakers; check each one's release page for the target HA version before every step, and keep the local `homeassistant` auth provider (it is configured — see `configuration.yaml`) as the fallback login if `auth_oidc` fails.
5. Quiet window: HA Assist → `zoe_conversation` → bridge `/voice/*` is part of the panel's voice path; do this while nobody needs the panel. Do **not** touch the brain/STT/TTS services.
6. Free disk for four image pulls (~1.5 GB each; 127 dangling images were noted in the review — `docker image prune` first if tight).

## Upgrade — one monthly release at a time

For each of `2026.6.x`, `2026.7.x`, `2026.8.x`, `2026.9.3`. **Run the block as a script, never pasted line by line**: save it as `~/ha-upgrade-step.sh` and run `bash ~/ha-upgrade-step.sh 2026.6.4` from `/home/zoe/assistant` (the live checkout, **not** a worktree — compose reads the live tree). It is `set -euo pipefail` with an `EXIT` trap that knows which phase failed: the target image is pulled **before** HA is stopped (a registry failure never costs downtime), and any failure between `stop` and `up -d` restores the previous tag and restarts HA on it — HA is never left stopped. A failure after HA has started on the new tag leaves it running for inspection and prints the exact rollback command, because a plain retag over forward-migrated `.storage` is precisely what the rollback script exists to avoid. In an interactive paste none of that fires and the shell would carry on into the retag.

```bash
#!/usr/bin/env bash
# usage: bash ~/ha-upgrade-step.sh <TAG>     (from /home/zoe/assistant)
set -euo pipefail
TAG=${1:?usage: ha-upgrade-step.sh <TAG>}   # 2026.6.4, then 2026.7.x, 2026.8.x, 2026.9.3
cd /home/zoe/assistant
# HA_ACCESS_TOKEN lives in the repo .env; compose passes it to containers but never exports it into
# this shell, so read it here — otherwise every curl below sends an empty bearer and gets 401.
HA_ACCESS_TOKEN=$(grep -E '^HA_ACCESS_TOKEN=' .env | cut -d= -f2-)
[ -n "$HA_ACCESS_TOKEN" ] || { echo "HA_ACCESS_TOKEN not found in .env — STOP"; exit 1; }
PREV=$(sed -nE 's#.*home-assistant/home-assistant:([^ ]+).*#\1#p' docker-compose.yml | head -1)
[ -n "$PREV" ] || { echo "cannot read the current image tag from docker-compose.yml — STOP"; exit 1; }
mkdir -p ~/backups
BK=~/backups/homeassistant-$(date +%F)-pre-$TAG.tgz

# Failure handler. set -e makes every failing command land here with its status; PHASE says what
# has already happened so the handler undoes exactly that and never leaves HA stopped.
PHASE=pulling
on_exit() {
  rc=$?; [ "$rc" -eq 0 ] && return 0
  trap - EXIT
  case "$PHASE" in
    pulling)  echo "STEP FAILED (rc=$rc) before HA was touched — HA still running on $PREV; nothing to undo" ;;
    stopped)  echo "STEP FAILED (rc=$rc) with HA stopped — restoring tag $PREV and restarting HA"
              sed -i "s#home-assistant/home-assistant:[^ ]*#home-assistant/home-assistant:$PREV#" docker-compose.yml
              docker compose up -d homeassistant
              echo "HA restarted on $PREV; step NOT applied; backup $BK left in place" ;;
    started)  echo "STEP FAILED (rc=$rc) after HA started on $TAG — left RUNNING on $TAG for inspection (docker logs homeassistant)."
              echo "Do NOT just retag: .storage may already be migrated forward. If $TAG is not recoverable, run:"
              echo "  bash ~/ha-rollback.sh $BK $PREV" ;;
  esac
  exit "$rc"
}
trap on_exit EXIT

# 1. Pull the target image FIRST — needs no downtime, and a registry failure stops here with HA untouched.
docker pull "ghcr.io/home-assistant/home-assistant:$TAG"

# 2. Backup with HA stopped (consistent .storage + recorder db, no open WAL), then PROVE the archive
#    lists both before the tag changes. From here every failure goes through on_exit → HA restarted on $PREV.
PHASE=stopped
docker compose stop homeassistant
tar -C /home/zoe/assistant -czf "$BK" homeassistant/
tar -tzf "$BK" > "$BK.list"
grep -q '^homeassistant/\.storage/' "$BK.list" || { echo "backup lacks .storage/ — BACKUP INCOMPLETE ($BK)"; exit 1; }
grep -q '^homeassistant/home-assistant_v2\.db$' "$BK.list" || { echo "backup lacks the recorder db — BACKUP INCOMPLETE ($BK)"; exit 1; }

# 3. Retag and start on the already-pulled image.
sed -i "s#home-assistant/home-assistant:[^ ]*#home-assistant/home-assistant:$TAG#" docker-compose.yml
docker compose up -d homeassistant
PHASE=started

# 4. Wait for startup (registries migrate on first boot; 1–3 min on the Orin). Bounded: a bad token or
#    a boot loop must not spin forever — 10 min, then exit 1 with the rollback command printed.
for _ in $(seq 1 120); do
  curl -sf -H "Authorization: Bearer $HA_ACCESS_TOKEN" localhost:8123/api/config >/dev/null && break
  sleep 5
done
curl -sf -H "Authorization: Bearer $HA_ACCESS_TOKEN" localhost:8123/api/config >/dev/null \
  || { echo "HA not answering /api/config with this token after 10 min"; exit 1; }
# (jq is not installed on the box — python3 is)
curl -s -H "Authorization: Bearer $HA_ACCESS_TOKEN" localhost:8123/api/config \
  | python3 -c 'import json,sys; c=json.load(sys.stdin); print("version", c["version"], "components", len(c["components"]))'
docker logs homeassistant --since 10m 2>&1 | { grep -iE "error|migrat|deprecat|custom integration" || true; } | head -40
echo "STEP OK: HA up on $TAG (was $PREV); backup $BK"
```

Per-step verification (all read-only; for the manual `curl`s below, export the token into your shell first — `export HA_ACCESS_TOKEN=$(grep -E '^HA_ACCESS_TOKEN=' /home/zoe/assistant/.env | cut -d= -f2-)` — compose does not do it for you):

- `version` matches `$TAG`; component count roughly unchanged (166 on 2026.5.2).
- Settings → Repairs: no NEW repair beyond the pre-existing `config_entry_only_mcp_server` (see below).
- Login via Zoe SSO (`auth_oidc`) still works; local login also works.
- `curl -s -X POST -H "Authorization: Bearer $HA_ACCESS_TOKEN" -H 'Content-Type: application/json' localhost:8123/api/conversation/process -d '{"text":"what time is it","language":"en"}'` returns speech.
- Bridge: `curl -s localhost:8007/ | python3 -m json.tool | grep -E '"(status|ha_connected|tool_name_scheme)"'` is healthy; `docker restart homeassistant-mcp-bridge` then `curl -s localhost:8007/tools/names | python3 -m json.tool | grep -E '"(scheme|ha_version)"'` (no `jq` on the box) — `legacy` for 2026.6–2026.8, **`prefixed` from 2026.9** (the detector caches per process; the restart is what re-reads the version).
- Panel: one wake + one "turn on <light>" through HA Assist → `zoe_conversation` → bridge, and one Zoe chat command through the bridge (`routers/ha_control.py`).
- `wyoming` (faster-whisper / piper) config entries still load — they are registered but not on Zoe's voice path (Moonshine/Kokoro are), so a failure here is a repair to note, not a rollback trigger.

Do not skip a month on the first pass. HA supports multi-version jumps, but stepping keeps each `.storage` migration and each custom-component check attributable to one release; if a step fails, the backup taken immediately before it is the rollback point.

## The pending repair: `config_entry_only_mcp_server`

Live repair registry: `homeassistant config_entry_only_mcp_server`, created 2025-11-10. HA raises it when a config-entry-only integration is configured in YAML. **There is no `mcp_server:` key in any tracked `homeassistant/*.yaml` today**, so the YAML that caused it is already gone and the issue is a leftover. After the first restart, check Settings → Repairs: if it is still listed, dismiss it (it is informational). Do **not** re-add `mcp_server:` to YAML — when Zoe adopts HA's MCP server it is set up as a config entry (Settings → Integrations → Model Context Protocol Server).

## `require_admin` — the bridge's HA user (2026.10+)

`HA_ACCESS_TOKEN` is a long-lived token for a specific HA user. Today the bridge only uses REST, which is unaffected. When the MCP server config entry is created on 2026.10+ it will default to `require_admin: true`, so **either the token's user is an administrator or the option is switched off in that entry's options flow**. Prefer keeping `require_admin` on and giving the bridge an admin token scoped to that purpose; record the choice in `config/AGENTS.md`'s key-material notes (locations only, never values).

## `device_id` — follow-up (B0.12 part 2)

Once on 2026.10, Zoe can pass the panel's HA device id in `params._meta["io.home-assistant/device_id"]` on each MCP `tools/call`, and area-aware intents resolve "the lights" to that room. Prerequisites: the panel exists as an HA device (register `zoe-touch-pi` as an `assist_satellite`/device so it has an id and an area), the bridge (or zoe-data) speaks the MCP server with names via `ha_tool_names.tool_table("prefixed")`, and `require_admin` is handled as above. Track as its own PR; do not fold it into the upgrade window.

## Rollback

- **Same-month patch rollback** (e.g. 2026.9.3 → 2026.9.1): change the tag, `docker compose up -d homeassistant`. Safe.
- **Cross-month rollback**: `.storage` migrations and recorder schema bumps are forward-only, so restore the backup from immediately before that step. **Validate the archive before touching live state, and set the newer state aside rather than deleting it** — a mistyped date/tag, a backup that failed, or a damaged archive must fail *before* the registries, config entries, auth state and history are gone, not after:

  Same rule as the upgrade step: **run it as a script** (`bash ~/ha-rollback.sh <archive> <previous-tag>`), not pasted — the preflight is only connected to the destructive block by `set -e` + `exit 1`, and the `EXIT` trap that puts the newer state back and restarts HA if anything fails after the stop only exists inside the script. Each attempt gets its own `mktemp -d` set-aside directory (printed at the start), so two same-day rollbacks cannot collide.

  ```bash
  #!/usr/bin/env bash
  # usage: bash ~/ha-rollback.sh ~/backups/homeassistant-<date>-pre-<TAG>.tgz <previous-tag>
  #        (archive = the backup taken immediately before the failed step; previous-tag e.g. 2026.8.9)
  set -euo pipefail
  BK=${1:?usage: ha-rollback.sh <archive.tgz> <previous-tag>}
  PREV=${2:?usage: ha-rollback.sh <archive.tgz> <previous-tag>}
  cd /home/zoe/assistant
  # 1. Prove the archive is readable and holds what we are about to replace. exit 1 here means live
  #    state was never touched.
  tar -tzf "$BK" > /tmp/ha-rollback.list || { echo "ARCHIVE UNREADABLE ($BK) — STOP; live state untouched"; exit 1; }
  grep -q '^homeassistant/\.storage/' /tmp/ha-rollback.list || { echo "ARCHIVE LACKS .storage/ ($BK) — STOP; live state untouched"; exit 1; }
  grep -q '^homeassistant/home-assistant_v2\.db$' /tmp/ha-rollback.list || { echo "ARCHIVE LACKS the recorder db ($BK) — STOP; live state untouched"; exit 1; }
  # A fresh set-aside dir per attempt (two same-day rollbacks must not collide on the mv).
  ASIDE=$(mktemp -d "$HOME/backups/homeassistant-rolled-back-$(date +%F)-XXXXXX")
  echo "newer state will be set aside in $ASIDE"

  # 2. Failure handler for everything after HA is stopped: put the set-aside state back (discarding any
  #    partial extraction), restart HA on whatever state is now consistent, and say so. HA is never left stopped.
  PHASE=stopped
  EXTRACT_STARTED=0
  on_exit() {
    rc=$?; [ "$rc" -eq 0 ] && return 0
    trap - EXIT
    echo "ROLLBACK FAILED (rc=$rc) with HA stopped (phase=$PHASE)"
    if [ "$PHASE" = aside ]; then
      # .storage is ALWAYS put back first (registries, config entries, auth) — whatever failed after it moved.
      rm -rf homeassistant/.storage
      [ -d "$ASIDE/.storage" ] && mv "$ASIDE/.storage" homeassistant/
      # Once extraction has started, any db file in the live tree is (partial) archive output — the newer
      # db, if there was one, is in $ASIDE. Before that (e.g. the db mv itself failed) the live db IS the
      # newer one and must be kept. Then put the set-aside files back.
      [ "$EXTRACT_STARTED" = 1 ] && rm -f homeassistant/home-assistant_v2.db*
      for f in "$ASIDE"/home-assistant_v2.db*; do [ -e "$f" ] && { rm -f "homeassistant/$(basename "$f")"; mv "$f" homeassistant/; }; done
      echo "partial extraction (if any) removed; newer .storage (and recorder db, if any) put back from $ASIDE; tag unchanged"
    elif [ "$PHASE" = restored ]; then
      sed -i "s#home-assistant/home-assistant:[^ ]*#home-assistant/home-assistant:$PREV#" docker-compose.yml
      echo "backup state is restored and the tag is $PREV; newer state kept in $ASIDE"
    fi
    docker compose up -d homeassistant
    echo "HA restarted; inspect and re-run"
    exit "$rc"
  }
  trap on_exit EXIT

  # 3. Stop HA, move (not rm) the newer state aside, restore .storage AND the recorder db (an older core
  #    can refuse a newer recorder schema), then downgrade the tag.
  docker compose stop homeassistant
  mv homeassistant/.storage "$ASIDE"/
  PHASE=aside   # from here the handler puts .storage back before restarting HA, whatever fails next
  # The recorder db may be absent after a failed step — not an error on rollback (the archive's copy is restored).
  if compgen -G "homeassistant/home-assistant_v2.db*" >/dev/null; then
    mv homeassistant/home-assistant_v2.db* "$ASIDE"/
  else
    echo "no recorder db in the live tree — nothing to set aside; the archive's copy will be restored"
  fi
  EXTRACT_STARTED=1
  tar -C /home/zoe/assistant -xzf "$BK" --wildcards homeassistant/.storage 'homeassistant/home-assistant_v2.db*'
  PHASE=restored
  sed -i "s#home-assistant/home-assistant:[^ ]*#home-assistant/home-assistant:$PREV#" docker-compose.yml
  docker compose up -d homeassistant
  echo "ROLLBACK OK: HA up on $PREV from $BK; newer state kept in $ASIDE"
  ```

  Rolling back the recorder db means **history recorded after that backup is lost** (energy/statistics included); that is the price of a consistent older-schema database, and it is why the backup is taken with HA stopped immediately before each step. The set-aside copy (the `$ASIDE` path the script prints) keeps the newer state for forensics; delete it once the rollback is confirmed good.
- The bridge needs nothing on rollback: the scheme is re-detected on its next restart (or pin `HA_TOOL_NAME_SCHEME=legacy` in `.env` for the window and remove it afterwards).
- Panel voice path is untouched by any of this; if it misbehaves after a step, the suspect is `zoe_conversation` or `auth_oidc` under the new core, not Zoe's services.

## 2026.10.2 → 2026.10.4 (routine patch bump, prepared 2026-10-28)

Pin: `ghcr.io/home-assistant/home-assistant:2026.10.4@sha256:23f4dfbb69ce76315dbc4de7915504f1c2dcecd7ca2648113a493a385972e133` (multi-arch index; arm64 child `5881590fca10`). Released 2026-10-24. Previous (running) pin: `2026.10.2@sha256:33afb0659d786213264c2211f8d91c5fe87461c56eba6a3a546eb05fc71e89f4`.
Delta is two patch releases (.3: about 25 integration fixes, Python 3.14.8, base image, frontend .5; .4: aiohttp header limit 64 KiB, pylutron-caseta). Nothing touches the installed integrations (wyoming, esphome, go2rtc, backup, shopping_list, google_translate, radio_browser, sun, analytics) or the custom ones (auth_oidc 1.1.1, hacs 2.0.5, localtuya 2026.07.0, zoe_conversation 0.1.0).

Apply (operator, outside the night window; `.env` supplies `HA_ACCESS_TOKEN`; paste as one block, it stops on the first failure):

```bash
set -euo pipefail
cd /home/zoe/assistant && git fetch -q origin && git merge --ff-only origin/main   # compose now carries the new pin
set -a; . ./.env; set +a
curl -sf -H "Authorization: Bearer $HA_ACCESS_TOKEN" localhost:8123/api/states | python3 -c 'import sys,json;print(sum(1 for s in json.load(sys.stdin) if s["entity_id"].split(".")[0] in ("light","switch")))' | tee /tmp/ha-ls-before
docker pull ghcr.io/home-assistant/home-assistant:2026.10.4@sha256:23f4dfbb69ce76315dbc4de7915504f1c2dcecd7ca2648113a493a385972e133
# A container named homeassistant that compose did not create (no com.docker.compose.project label) is invisible to
# `docker compose stop` and blocks `compose up` ("name already in use"). Stop it FIRST, so the backup below is taken
# with nothing writing, then keep it under another name for an instant rollback.
if docker inspect homeassistant >/dev/null 2>&1 && \
   [ -z "$(docker inspect homeassistant --format '{{index .Config.Labels "com.docker.compose.project"}}')" ]; then
  docker stop homeassistant || { echo "could not stop the hand-started container - nothing changed"; exit 1; }
  [ "$(docker inspect homeassistant --format '{{.State.Running}}')" = false ] || { echo "still running - aborting"; exit 1; }
  docker rename homeassistant homeassistant-pre-2026104 || { echo "rename failed - restart it with: docker start homeassistant"; exit 1; }
fi
docker compose stop homeassistant
mkdir -p ~/.zoe-backups && BK=~/.zoe-backups/ha-pre-2026.10.4-$(date +%Y%m%d-%H%M%S).tar.gz && echo "BACKUP=$BK"
# A unique name per attempt, never an overwrite: a retry after 2026.10.4 has run must not replace the pre-upgrade rollback point.
[ ! -e "$BK" ] || { echo "BACKUP EXISTS: $BK — refusing to overwrite"; exit 1; }
# .storage/ is written by the container as root (mode 0600): a host-side tar fails with "Permission denied".
# Archive from a throwaway container on the already-pulled image (read-only mount), then hand the file back.
IMG=ghcr.io/home-assistant/home-assistant:2026.10.4@sha256:23f4dfbb69ce76315dbc4de7915504f1c2dcecd7ca2648113a493a385972e133
docker run --rm --pull=never --entrypoint tar -v /home/zoe/assistant/homeassistant:/src/homeassistant:ro -v "$HOME/.zoe-backups":/out "$IMG" -C /src -czf "/out/$(basename "$BK")" homeassistant
docker run --rm --pull=never --entrypoint chown -v "$HOME/.zoe-backups":/out "$IMG" "$(id -u):$(id -g)" "/out/$(basename "$BK")"
tar -tzf "$BK" > "$BK.list"
grep -q '^homeassistant/\.storage/' "$BK.list" || { echo "BACKUP BAD: no .storage/ — HA left stopped, nothing changed"; exit 1; }
grep -q '^homeassistant/home-assistant_v2\.db$' "$BK.list" || { echo "BACKUP BAD: no recorder db — HA left stopped, nothing changed"; exit 1; }
echo "backup ok"
docker compose up -d --no-deps homeassistant
until curl -sf -H "Authorization: Bearer $HA_ACCESS_TOKEN" localhost:8123/api/config >/dev/null; do sleep 5; done   # 1-3 min
```

Verify: `/api/config` reports `"version": "2026.10.4"`; the light+switch count equals `/tmp/ha-ls-before`; Zoe's bridge reaches HA (`curl -s localhost:8007/` reports `ha_connected: true`, and `curl -s localhost:8007/switches` lists the same entities); `docker logs homeassistant --since 5m` shows no auth_oidc errors; the "Zoe SSO" button on the HA login page completes a login via zoe-auth (the local-account login stays the fallback).

Rollback (set `BK` to the explicit archive path printed as `BACKUP=` above; it does not survive a new shell):

```bash
set -euo pipefail
BK=/home/zoe/.zoe-backups/ha-pre-2026.10.4-<YYYYmmdd-HHMMSS>.tar.gz   # the FIRST attempt's archive        # explicit path
cd /home/zoe/assistant
docker compose stop homeassistant
tar -tzf "$BK" > "$BK.list"
# Re-prove the archive BEFORE deleting anything; each check aborts on its own (a failed command inside an && list does not trip set -e).
grep -q '^homeassistant/\.storage/' "$BK.list" || { echo "ARCHIVE BAD: no .storage/ — nothing deleted"; exit 1; }
grep -q '^homeassistant/home-assistant_v2\.db$' "$BK.list" || { echo "ARCHIVE BAD: no recorder db — nothing deleted"; exit 1; }
# Put the previous release back explicitly. Reverting the pin commit is NOT equivalent: it restores the old floating :stable tag, not 2026.10.2.
PREV='2026.10.2@sha256:33afb0659d786213264c2211f8d91c5fe87461c56eba6a3a546eb05fc71e89f4'
sed -i "s#home-assistant/home-assistant:[^ ]*#home-assistant/home-assistant:$PREV#" docker-compose.yml
grep -q "home-assistant/home-assistant:$PREV" docker-compose.yml || { echo "compose pin not rewritten — nothing deleted"; exit 1; }
rm -rf /home/zoe/assistant/homeassistant
tar -C /home/zoe/assistant -xzf "$BK"
docker compose up -d --no-deps homeassistant
```

Then re-run the verify checks against 2026.10.2. The compose edit is a live-checkout change: re-pin through a PR (or `git checkout -- docker-compose.yml` once main carries the fix) so the next deploy does not bring 2026.10.4 back. A patch bump rarely migrates `.storage`, but restore regardless if HA logged a migration.

Applied 2026-10-29: version 2026.10.4, 5/5 light+switch entities present, bridge connected, no errors, both auth providers listed. Two things the block above now handles: the backup must be taken from a container (root-owned `.storage/`), and the old container had been started by hand (privileged, no compose labels), so it was renamed `homeassistant-pre-2026104` and the compose definition (not privileged) took over. Four ESPHome switches read `unavailable` before and after: they belong to a retired panel voice service whose API port no longer listens, not to the upgrade. Rollback from that point: `docker stop homeassistant && docker rename homeassistant homeassistant-2026104 && docker rename homeassistant-pre-2026104 homeassistant && docker start homeassistant`, plus the state restore above if HA logged a migration. Remove `homeassistant-pre-2026104` once 2026.10.4 has run cleanly for a week.

## 2026.10.4 to 2026.12.2 (2026-12-14)

Pin: `ghcr.io/home-assistant/home-assistant:2026.12.2@sha256:03c0f60f78b6957be16883a996aca11ba3b8bb9cdde4110e6f926a85cdcb2c6d` (multi-arch index). Reached via 2026.11.3 because of a vendor security alert (orjson, fixed in 2026.12.2). Stable operating facts:

- **auth_oidc first.** Update `auth_oidc` to 1.3.0 or later BEFORE 2026.11 (1.4.0 was used). From 1.4.0 the provider is deliberately hidden from `/auth/providers` until its login is ready, so check `/auth/oidc/welcome` instead.
- **HACS becomes the built-in Marketplace** on the first 2026.11 start, one-way. The pre-step backup is the only way back.
- **Take the backup as root** and `chmod 600` it: HA keeps sign-in storage root-only, and a plain `tar` as the normal user fails on `.storage/auth`.
- **Host network is in the tracked compose file (2026-12-14).** Home Assistant runs with `network_mode: host` (device discovery and device callbacks need it; a restart that lost it dropped the Sonos speakers). It was trialled from 2026-11-30 through an override file outside the repo, which every compose command had to repeat; a restore that forgot it, and Zoe's Update screen, would both have started Home Assistant bridged. Now a plain `docker compose -f docker-compose.yml up -d --no-deps --no-build homeassistant` is correct, and `tests/unit/test_compose_loopback_binds.py` pins the mode, the two names Home Assistant's own config calls, and the bridge's route back. Still true for any OTHER override in use (an image override during an upgrade step): pass the same `-f` files on every command, and a restore path must never start an older image on storage a newer version has migrated: it fails with "Storage file ... newer than the max supported version". Recovery is restoring the pre-step backup and starting the matching image.
- **Removing a custom component folder needs root**, because HA leaves root-owned `__pycache__` behind.
- **After 2026.11, test a sign-in from outside the local network** (stricter client-id check for non-local addresses).
- **Sonos speakers can take about four minutes to be rediscovered** after a restart.
