---
type: Reference
title: Zoe Runtime Topology
description: The live runtime — host, services, ports, where each thing is served from and logs to, the touch panel, and the memory-tight envelope. Orientation for any agent before touching the running system.
tags: [topology, runtime, services, deployment, orientation]
timestamp: 2026-07-16T00:00:00Z
---

# Zoe Runtime Topology

Where Zoe actually runs, verified live 2026-07-16. For the *locked* model/voice choices see
[CANONICAL.md](../CANONICAL.md) (the rocks); for the tool layer see [zoe-tool-stack.md](zoe-tool-stack.md).
Point-in-time facts (ports, paths) — verify with `docker ps` / `ss -ltnp` / `systemctl --user` before relying on them.

## The host

A **Jetson Orin NX 16 GB** at **192.168.1.218** (LAN). Memory is **unified** (CPU + GPU share
the 16 GB) and the box runs **memory-tight** — only a few hundred MB free steady-state, and the
brain alone `mlock`s ~5.2 GB. **Do not load large models speculatively**; startup warmups already
skip themselves under memory pressure.

## Live services (host-native, NOT containers)

These run as **user systemd** units (`systemctl --user`), straight on the host:

| Service | Unit | Port | Serves | Logs |
|---|---|---|---|---|
| API | `zoe-data.service` | `0.0.0.0:8000` | FastAPI/uvicorn (`main:app`) — voice + chat path, memory router, Skybridge; Prometheus at `/metrics` | **App records:** `~/.zoe-logs/zoe-data.app.log` (rotating, timestamped — `logging_setup`, configured in the lifespan). **Access lines only:** `zoe-data.{stdout,stderr}.log` (append, unrotated; **not** journald). Before the app log existed the root logger had no handler, so every `logger.info()` was discarded and WARNING+ arrived unformatted and undatable — if you are reading logs from before 2026-07-20, that absence is the tooling, not the system. |
| Brain | `llama-server.service` | `0.0.0.0:11434` | host-native llama.cpp serving the Gemma 4 E4B-QAT + MTP rock (~5.2 GB mlock) | journald |
| TTS | `kokoro-tts.service` | `127.0.0.1:10201` | Kokoro voice sidecar (localhost-only, `device=cuda`, RTF ~0.08) | journald |
| Router (stage-2) | `functiongemma-router.service` | `127.0.0.1:11436` | FunctionGemma-270M decoder for the **two-stage router** (SetFit MLP shortlist → GBNF decode); zoe-data selects it via `ZOE_ROUTER_HEAD=active` (#1322, live) | journald |
| Brain sidecar | `flue-zoe-brain-2x.service` | `127.0.0.1:3579` | Flue 2.x Pi-Agent brain sidecar; **LIVE** on this deployment via `ZOE_BRAIN_BACKEND=flue` + `ZOE_FLUE_WIRE=2` (shares the Gemma rock on `:11434`). The 1.x `:3578` lane was retired 2026-08-10 | journald |
| Telegram | `flue-zoe-telegram.service` | — | Flue Telegram front door (re-slotted through `/api/chat`) | journald |

- `zoe-data` runs from the **live checkout** `WorkingDirectory=/home/zoe/assistant/services/zoe-data`,
  with `MALLOC_ARENA_MAX=2` set in the unit (caps glibc arena bloat — see [zoe-tool-stack.md] note;
  without it RSS ballooned to ~3.2 GB). An `ExecStartPre` runs `scripts/maintenance/sync_zoe_self.sh`.
- **Moonshine v2 Medium (STT)** runs **in-process inside zoe-data on CPU** (onnxruntime GPU discovery
  fails on Tegra); no separate port. See [voice-pipeline.md](voice-pipeline.md).

## Docker containers (everything else)

`zoe-auth`, `zoe-database` (Postgres), `zoe-ui` (+nginx), `zoe-music-assistant`,
`zoe-multica-{backend,web}`, `zoe-omnigent` (`:6767`, remote-coding meta-harness), `homeassistant`
(+`homeassistant-mcp-bridge`), `zoe-cloudflared` (edge tunnel), `zoe-smb-drop`, `zoe-ytmusic-potoken`.
The brain, TTS, router/flue sidecars, and zoe-data are **host-native, not containers** — don't look
for them in `docker ps`.

**Published ports are loopback-only unless they are on the LAN ledger.** `zoe-database` publishes
`127.0.0.1:5432` and `homeassistant-mcp-bridge` (no inbound auth) `127.0.0.1:8007` — host-native
clients use `localhost`/`127.0.0.1`, containers use the `zoe-network` service name
(`zoe-database:5432`, `homeassistant-mcp-bridge:8007`). A container must **not** reach a
loopback-bound port through `host.docker.internal` (that is the docker0 gateway, not loopback).
The deliberate LAN-facing ports (UI 80/443, HA 8123, LiveKit, zoe-auth 8002, …)
are listed with their reason in `tests/unit/test_compose_loopback_binds.py` (`LAN_LEDGER`); adding one
is a reviewed edit there. The Multica BOARD (nginx `/multica/`, `/multica-api/`, `/_next/`) is behind Zoe's sign-in
(an nginx `auth_request` admitting adult household members only, [multica-zoe-signin.md](multica-zoe-signin.md));
zoe-data, Cursor MCP and the executor reach Multica on loopback or through its database, never through nginx. Postgres image/port changes are an **operator** step (pg_dumpall first,
then recreate `zoe-database`, then `multica-backend`): CD's zoe-auth reconcile is `--no-deps` so a
deploy never recreates the database as a side effect.

Multica (`zoe-multica-backend` 8080, `zoe-multica-web` 3000) publishes on `127.0.0.1` only with
`ALLOW_SIGNUP=false` (2026-10-19). Host processes (zoe-data `MULTICA_BASE_URL`, the executor, Cursor MCP)
use `127.0.0.1:8080`; the LAN reaches the board only through nginx (`/multica/`, `/multica-api/`,
`/_next/`), which proxies to the containers BY NAME on zoe-network. Owner steps for a Multica recreate
and the `MULTICA_DEV_CODE` requirement: `docs/knowledge/multica-loopback.md`.

## The touch panel

A **separate Raspberry Pi**, hostname `zoe-touch` at **<panel-address>**, user `pi`. `zoe-kiosk.service`
→ `/opt/TouchKio/start-kiosk.sh` (chromium kiosk) → loads
`https://192.168.1.218/touch/home.html?panel_id=zoe-touch-pi&kiosk=1` — the **estate** UI, the panel
chrome. (The old `skybridge.html` front-end was **retired** in #1345; only a compat redirect stub →
`home.html` remains. `dashboard.html` was superseded too.) Tracked config under
`scripts/setup/touchscreen/` (SSH access to the panel needs operator OK).

## Deploy (important)

There is **no deploy pipeline.** The live uvicorn runs from the `/home/zoe/assistant` checkout, which
is usually on a **feature branch, not `main`** — so **landing a PR on `main` does NOT make it live.**
Deploying = get the change into that checkout + `systemctl --user restart zoe-data.service`. Full
detail and merge discipline in [merge-and-deploy.md](merge-and-deploy.md).
