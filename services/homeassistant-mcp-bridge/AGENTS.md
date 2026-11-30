# services/homeassistant-mcp-bridge/ — Home Assistant MCP bridge

## Purpose

Small containerized bridge exposing Home Assistant control to Zoe over MCP. Runtime code lives in `main.py`; service-local regression tests live under `tests/`.

## Local Contracts

- Smart-home concepts stay in skills and scopes; this bridge exposes tools, it must not push household assumptions into kernel code.
- HA credentials come from environment configuration, never hardcoded.
- **Loopback-only publish (`127.0.0.1:8007:8007`).** The bridge has no inbound auth; never publish it on `0.0.0.0`. zoe-data reaches it at `127.0.0.1:8007`, Home Assistant over `zoe-network` at `homeassistant-mcp-bridge:8007`.
- **Exact dependency pins + digest-pinned base.** `requirements.txt` is `==` for every package (transitive included; each ≥14 days old, OSV-clean when pinned) and the Dockerfile `FROM` is a patch tag + `@sha256`. The code is volume-mounted but the deps are baked in, so a requirements/Dockerfile change needs `docker compose build homeassistant-mcp-bridge` + `up -d` to take effect. **deploy.yml does not rebuild it** — the operator does, after merge. Verify with `docker exec homeassistant-mcp-bridge pip list` against `requirements.txt`: a green pin test and closed Dependabot alerts say nothing about the running image.
- The live Home Assistant runtime tree at `homeassistant/` (repo root) is data, not code — do not edit it from here.
- **HA LLM tool names are spelled ONLY through `ha_tool_names.py`.** HA 2026.9 domain-prefixes every LLM/Assist/MCP tool name (`HassTurnOn` → `intent__HassTurnOn`, `GetLiveContext` → `homeassistant__GetLiveContext`; intents take the REGISTERING domain — `light__HassLightSet`, `assist_satellite__HassBroadcast`) and 2027.3 rejects unprefixed names. Callers use base names + `ha_tool_name()` / `script_tool_name()`; inbound names in either scheme go through `normalize_tool_name(name, scheme=<detected>)`, which rejects unknown names rather than passing them through — the scheme argument is what lets a legacy HA's bare script names (`morning`, `_3am_check`) resolve, so always pass the detected one. The scheme is detected once from HA `/api/config` `version` (cached, logged once, lock-serialised so racing cold requests share one read) and served at `GET /tools/names`; `HA_TOOL_NAME_SCHEME=legacy|prefixed` pins it for an upgrade window. Never hard-code either spelling elsewhere. Runbook: `docs/knowledge/ha-2026-9-upgrade-runbook.md`.

- **`GET /definitions/{entity_id}` is READ-ONLY and says what a `scene.*` or `script.*` does**, for zoe-data's adult-only rule (`services/zoe-data/home_runnables.py`). It returns `{"readable": true, "actions": [{"entity_id", "service", "state"}]}`: entity ids, service names and target states only, never a name or free text. A scene's members come from its state's `entity_id` attribute and its target states from Home Assistant's `config/scene/config/<id>`; a scene whose state carries no `id` (written in YAML) is unreadable, never judged from its member list. A target state is repeated only when it is one of a fixed vocabulary (`on`, `off`, `open`, `closed`, `locked`, `unlocked` ...), otherwise it is returned empty; a script's calls from `config/script/config/<object_id>`. Anything it cannot fetch or does not recognise is unreadable: an area / device / label / floor selector ANYWHERE in a call (`target`, `data` or `service_data`, at any depth, templated or not), a templated value or whole block, `service_template` / `data_template`, a call carrying both `action` and `service`, a scene or event step, an unknown step, a blueprint script, and ANY failed, timed-out or non-200 request, including the scene's `config/scene/config/<id>` read (a failed config read is never "members with unknown states"; a config without an `entities` mapping is unreadable too). Entity ids are read from `target`, the step, `data` AND `service_data`. A scene member given a position that is not 0 is reported with an unknown state whatever its `state` says. A scene member whose stored attributes carry `media_content_id`, `activity`, `command`, `payload`, `url` or `code` at any depth makes the whole scene unreadable (reason `payload`): applying the scene makes Home Assistant SEND that (a player fetches the address, a remote runs the activity), and zoe-data is given states only. A script call's `data` is never returned either, so zoe-data decides a script call by its (domain, service) pair alone (`home_opening.OWN_STATE_SERVICES`): do not start returning data fields to "help" it. Known limit: a script is read by its entity's object id, which is its config key unless the entity was renamed in Home Assistant's registry (the REST API offers no way to check). Unreadable is `{"readable": false, "reason": <closed code>}` with HTTP 200, and zoe-data treats that as adult-only: when adding a step kind, recognise it exactly or leave it unreadable. It adds no ability to act; `/devices/control` still has no lock / unlock / open mapping. A change here needs a container restart to take effect. Pinned by zoe-data `tests/test_home_runnables.py` (the real endpoint over a faked Home Assistant).

- **The bridge answers HA failures with HTTP 200 + an `error` body** (e.g. `/entities`), so the access log cannot show them. `_make_request` is the single choke point that WARNs (rate-limited, one line per method/endpoint/status per minute), and a `uvicorn.access` filter drops only successful `GET /` and `GET /entities` polls. Consumers must treat an `error` key as "unknown", never as "empty" (zoe-data `panel_config._entity_index` does). Don't add a log-silencing change that hides a non-2xx.

- **`POST /devices/control` climate actions are climate-only and carry one named field each**: `set_temperature`, `set_hvac_mode` (`hvac_mode`), `set_fan_mode` (`fan_mode`), `set_swing_mode` (`swing_mode`), `set_preset_mode` (`preset_mode`). Another domain, or a missing field, is a 400 with nothing sent. Before the call the bridge reads the unit's own state and refuses (400, plain reason, nothing sent) a temperature outside its `min_temp`/`max_temp` or a mode its list does not hold; a unit that cannot be read gets no setting. The bridge keeps no list of its own.

## Work Guidance

(empty)

## Verification

- `python3 -m pytest services/homeassistant-mcp-bridge/tests/test_ha_bridge.py -q`
- `python3 -m pytest services/homeassistant-mcp-bridge/tests/test_ha_tool_names.py -q` (ci_safe; both files are enumerated in `validate.yml`'s bridge lane — a new test file here needs a YAML entry, unlike the marker-based lanes)
- `tests/unit/test_ha_bridge_requirements_pinned.py` + `tests/unit/test_compose_loopback_binds.py` (ci_safe, marker lane) pin the exact-pin/security floors, the base-image digest and the loopback publish.
- Rebuild the container and exercise one HA tool call through Zoe chat for deployed changes.

## Child DOX Index

No child AGENTS.md files.
