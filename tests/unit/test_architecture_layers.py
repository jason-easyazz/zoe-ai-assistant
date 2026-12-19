"""Layering rules for services/zoe-data, pinned by AST (pure source reading: imports no product module).

Four rules, each "true today with an explicit, exact-set allowlist of today's exceptions", so a NEW exception
fails while an existing one is documented:

1. UPWARD IMPORTS: a module outside ``routers/`` does not import from ``routers/``, and nothing but ``main.py`` imports
   ``main``. Routers are the top of the stack; a service importing one drags the web layer (and its import-time
   side effects) into the domain code and makes cycles likely.
2. WEB FRAMEWORK: ``fastapi`` / ``starlette`` are imported only in ``routers/``, ``middleware/``, ``main.py`` and the
   named modules below (mostly auth/guard helpers that raise ``HTTPException``).
3. OUTBOUND NETWORK: ``httpx`` / ``requests`` / ``aiohttp`` / ``urllib3`` / ``urllib.request`` / ``http.client`` /
   ``websockets`` are imported (any ``import`` / ``from`` form, aliased or not) only in the named modules, so a new
   outbound HTTP client is a deliberate, reviewed addition. It does NOT claim raw sockets (out of scope), dynamic
   access (``importlib.import_module``, ``__import__``) or a bare ``import urllib`` / ``import http`` followed by
   attribute access to the submodule.
4. SETTINGS: direct ``os.environ`` / ``os.environb`` / ``os.getenv`` / ``os.getenvb`` reads whose key is NOT a literal ``ZOE_*`` name (a literal ``ZOE_*``
   key is already ratcheted by ``tests/unit/test_flag_registry.py``; this covers the rest and computed keys).
   New settings go through ``services/zoe-data/typed_env.py``.

Allowlists are module -> the exact sorted symbols (imported module name, or env key expression) of each matching
site, compared as a set: a new exception fails, swapping one exception for a different one fails, and so does
removing one without deleting its pin (so the list cannot rot into slack). When a rule is red, the failure names
the module and line and says what to do.

Rejected on measurement (kept out on purpose): "nothing outside the door modules imports ``os_shadow``" (16 modules
import it, mostly as the sanctioned door hook; the real invariant, no import from ``labs/``, is pinned elsewhere) and
a raw-socket rule (``socket`` is imported by a handful of unrelated infra modules).

NEGATIVE CONTROLS (run 2026-11-28; also on the real tree by deleting one allowlist entry, and by raising one: each fails with the offending module:line, then passes when restored):
the ``test_control_*`` tests feed the SAME checker functions a synthetic tree that plants (1) a service importing
``routers.x`` and a non-main module importing ``main``, (2) a service importing ``fastapi``, (3) a module importing
``httpx``, (4) a module reading ``os.environ["DB_URL"]``; plus a tree that stays inside the rules and passes.
"""
from __future__ import annotations

import ast
from collections import Counter
from pathlib import Path

import pytest

pytestmark = pytest.mark.ci_safe

_ROOT = Path(__file__).resolve().parents[2] / "services" / "zoe-data"
_SKIP_DIRS = {"tests", "alembic", "__pycache__"}
_HTTP_ROOTS = {"httpx", "requests", "aiohttp", "urllib3", "websockets"}
_FW_ROOTS = {"fastapi", "starlette"}

# --- pinned exceptions: module (relative to services/zoe-data) -> the EXACT sorted symbols (imported module name, or the
# env key expression) of each matching site. A repeated symbol means that many sites. Line numbers are not pinned. ---

UPWARD_IMPORTS = {
    'auth.py': ('routers.panel_auth',),
    'biometric_scope.py': ('routers.voice_tts',),
    'contacts_conversation.py': ('routers.people',),
    'contacts_store.py': ('routers.people',),
    'conversation_opener.py': ('routers.voice_livekit',),
    'correction_marker.py': ('routers.chat',),
    'first_boot_probe.py': ('routers.panel_auth',),
    'intent_router.py': ('routers.journal', 'routers.notes', 'routers.people', 'routers.weather', 'routers.weather'),
    'intercom.py': ('routers.panel_auth',),
    'mcp_server.py': ('routers.journal', 'routers.notes', 'routers.panel_auth', 'routers.people'),
    'memory_digest.py': ('routers.journal',),
    'omi_recordings.py': ('routers.voice_tts',),
    'omi_voices.py': ('routers.voice_tts',),
    'panel_kiosk_credential.py': ('routers.panel_auth',),
    'panel_review_cards.py': ('routers.omi_day_review', 'routers.omi_voices'),
    'person_extractor.py': ('routers.people', 'routers.people'),
    'proactive/engine.py': ('routers.push',),
    'relay_ingress.py': ('routers.panel_auth', 'routers.panel_auth', 'routers.voice_tts'),
    'reminder_delivery.py': ('routers.push',),
    'routers/system.py': ('main', 'main'),
    'skybridge_service.py': ('routers.rooms', 'routers.weather', 'routers.weather', 'routers.weather', 'routers.weather', 'routers.weather'),
    'traffic_class.py': ('routers.panel_auth',),
    'voice_enrollment.py': ('routers.voice_tts',),
    'zoe_core_client.py': ('routers.memories',),
    'zoe_flue_client.py': ('routers.memories', 'routers.memories', 'routers.memories'),
}

FRAMEWORK_IMPORTS = {
    'alarm_voice.py': ('fastapi',),
    'auth.py': ('fastapi',),
    'biometric_scope.py': ('fastapi',),
    'guest_policy.py': ('fastapi',),
    'intent_router.py': ('fastapi',),
    'kernel_door.py': ('fastapi.responses',),
    'mcp_server.py': ('fastapi', 'fastapi'),
    'memories_voice.py': ('fastapi',),
    'music_jukebox.py': ('fastapi',),
    'panel_principal.py': ('fastapi',),
    'panel_review_cards.py': ('fastapi',),
    'pending_suggestions.py': ('fastapi', 'fastapi'),
    'push.py': ('fastapi',),
    'relay_ingress.py': ('fastapi', 'starlette.requests', 'starlette.responses', 'starlette.responses', 'starlette.websockets', 'starlette.websockets'),
    'reminder_correction.py': ('fastapi',),
    'reminder_service.py': ('fastapi',),
}

HTTP_IMPORTS = {
    'action_doors.py': ('httpx',),
    'agent_safety.py': ('http.client', 'urllib.request'),
    'agent_sync.py': ('httpx',),
    'auth.py': ('httpx',),
    'auth_handoff.py': ('httpx', 'httpx', 'httpx'),
    'brain_gate.py': ('httpx',),
    'brain_prefix_keeper.py': ('httpx',),
    'brain_scheduler.py': ('httpx', 'httpx', 'httpx'),
    'contact_backfill.py': ('httpx',),
    'conversation_notes.py': ('httpx',),
    'digest_pack.py': ('httpx',),
    'greploop_guard.py': ('httpx',),
    'greptile_client.py': ('httpx',),
    'home_control.py': ('httpx',),
    'home_runnables.py': ('httpx',),
    'intent_classifier_llm.py': ('httpx',),
    'intent_router.py': ('httpx', 'httpx', 'httpx', 'httpx'),
    'latent_intent_detector.py': ('httpx',),
    'livekit_aiortc.py': ('websockets',),
    'log_throttle.py': ('httpx',),
    'ma_ondemand.py': ('httpx',),
    'main.py': ('httpx',),
    'mcp_server.py': ('httpx',),
    'memory_digest.py': ('httpx',),
    'memory_retire.py': ('httpx',),
    'multica_autopilot_sync.py': ('httpx',),
    'multica_client.py': ('httpx',),
    'multica_webhook_emitter.py': ('httpx',),
    'music_oauth.py': ('websockets', 'websockets'),
    'music_service.py': ('httpx',),
    'night_mind.py': ('httpx', 'httpx'),
    'nlu_extractor.py': ('httpx',),
    'omi_day_review.py': ('httpx', 'httpx'),
    'omi_repass_clean.py': ('httpx',),
    'omnigent_issue_executor.py': ('urllib.request',),
    'person_extractor_llm.py': ('httpx',),
    'plan_loop_planner.py': ('httpx',),
    'presence/ha_presence.py': ('httpx',),
    'proactive/composer.py': ('httpx',),
    'router_two_stage.py': ('urllib.request',),
    'routers/auth.py': ('httpx',),
    'routers/chat.py': ('httpx',),
    'routers/ha_control.py': ('httpx',),
    'routers/music.py': ('httpx',),
    'routers/panel_auth.py': ('httpx',),
    'routers/panel_config.py': ('httpx',),
    'routers/system.py': ('httpx',),
    'routers/voice_tts.py': ('httpx',),
    'routers/weather.py': ('httpx',),
    'smart_home_service.py': ('httpx',),
    'startup_warmups.py': ('httpx',),
    'structural_reader.py': ('httpx',),
    'structural_verifier.py': ('httpx',),
    'system_stats.py': ('httpx',),
    'system_updates.py': ('httpx',),
    'telegram_notify.py': ('httpx',),
    'tts_waterfall.py': ('httpx',),
    'ui_compose.py': ('httpx',),
    'user_portrait.py': ('httpx',),
    'web_search_provider.py': ('httpx',),
    'ytmusic_signin.py': ('httpx',),
    'zoe_agent.py': ('httpx', 'urllib.request'),
    'zoe_flue_client.py': ('httpx', 'httpx', 'httpx', 'httpx', 'httpx', 'httpx'),
    'zoe_ui_components.py': ('httpx',),
}

# non-ZOE_ / computed-key / whole-environment uses (typed_env.py itself is exempt)
ENV_READS = {
    'agent_sync.py': ('name',),
    'async_subprocess.py': ('name',),
    'auth_handoff.py': ('self.secret_env',),
    'check_zoe.py': ("'NIGHT_REPORT_DIR'",),
    'contact_backfill.py': ("'MEMORY_DIGEST_MODEL'",),
    'conversation_notes.py': ("'MEMORY_DIGEST_MODEL'",),
    'conversation_opener.py': ('os.environ (whole environment)', 'os.environ (whole environment)'),
    'database.py': ("'POSTGRES_URL'",),
    'db_pool.py': ("'POSTGRES_URL'",),
    'exact_words.py': ('ENV',),
    'executors/executor_queue_backend.py': ("'MULTICA_DATABASE_URL'", "'MULTICA_DB_NAME'", "'POSTGRES_URL'"),
    'executors/kanban_adapter.py': ("'GREPTILE_MCP_BIN'",),
    'expert_dispatch.py': ('key',),
    'forget_session.py': ("'PYTEST_CURRENT_TEST'",),
    'gemma_endpoint.py': ("'GEMMA_SERVER_URL'",),
    'greploop_guard.py': ('name',),
    'greptile_client.py': ("'GREPTILE_API_KEY'", "'GREPTILE_ENV_FILE'", "'GREPTILE_MCP_URL'"),
    'intent_classifier_llm.py': ("'LLAMA_SERVER_URL'",),
    'intent_router.py': ("'MUSIC_ASSISTANT_TOKEN'", "'MUSIC_ASSISTANT_URL'", 'name'),
    'kanban_phase_budget.py': ("'HERMES_HOME'", "f'ZOE_KANBAN_IMPLEMENT_{suffix}'", "f'ZOE_KANBAN_{phase.upper()}_{suffix}'"),
    'kv_miss_alert.py': ("'PYTEST_CURRENT_TEST'", "'PYTEST_CURRENT_TEST'", "'PYTEST_CURRENT_TEST'", "'PYTEST_CURRENT_TEST'"),
    'latent_intent_detector.py': ("'MEMORY_DIGEST_MODEL'",),
    'live_store_guard.py': ("'MEMPALACE_DATA_DIR'", "'PYTEST_CURRENT_TEST'"),
    'live_voice_gate.py': ('os.environ (whole environment)',),
    'logging_setup.py': ('name',),
    'ma_ondemand.py': ("'MUSIC_ASSISTANT_URL'",),
    'main.py': ("'HA_BASE_URL'",),
    'mcp_server.py': ("'MEMPALACE_DATA_DIR'", "'OPENWEATHERMAP_API_KEY'"),
    'memory_authority.py': ("'MEMORY_DIGEST_MODEL'", 'OBSERVATION_GATE_ENV'),
    'memory_digest.py': ("'GEMMA_SERVER_URL'", "'MEMORY_DIGEST_MODEL'", "'MEMORY_DIGEST_MODEL'", "'MEMORY_DIGEST_MODEL'", "'MEMORY_DIGEST_MODEL'", "'MEMORY_DIGEST_MODEL'", "'NIGHT_REPORT_DIR'"),
    'memory_idle_consolidation.py': ('key',),
    'memory_residue.py': ("'MALLOC_PERTURB_'", 'os.environ (whole environment)'),
    'memory_retire.py': ("'MEMORY_DIGEST_MODEL'",),
    'memory_service.py': ("'MEMPALACE_DATA_DIR'", '_NO_DECAY_ENV'),
    'multi_hop_recall.py': ('ENV',),
    'multica_autopilot_sync.py': ("'MULTICA_API_TOKEN'", "'MULTICA_BASE_URL'", "'MULTICA_WORKSPACE_ID'"),
    'multica_board_runner.py': ("'MULTICA_DATABASE_URL'", "'POSTGRES_URL'", "'POSTGRES_URL'"),
    'multica_client.py': ("'HERMES_MULTICA_AGENT_ID'", "'MULTICA_API_TOKEN'", "'MULTICA_BASE_URL'", "'MULTICA_WORKSPACE_ID'"),
    'multica_webhook_emitter.py': ("'MULTICA_WEBHOOK_SECRET'", "'MULTICA_WEBHOOK_TARGET_URL'"),
    'music_oauth.py': ("'MUSIC_ASSISTANT_TOKEN'", "'MUSIC_ASSISTANT_TOKEN'", "'MUSIC_ASSISTANT_URL'"),
    'music_service.py': ("'MUSIC_ASSISTANT_TOKEN'", "'MUSIC_ASSISTANT_URL'"),
    'night_extract.py': ('os.environ (whole environment)',),
    'night_mind.py': ("'GEMMA_SERVER_URL'", "'MEMORY_DIGEST_MODEL'", 'ENV', 'MODEL_ENV', 'SCHEMA_ENV', 'URL_ENV', 'name', 'name'),
    'omi_day_review.py': ("'GEMMA_SERVER_URL'", "'MEMORY_DIGEST_MODEL'", 'name'),
    'omi_repass.py': ('os.environ (whole environment)',),
    'panel_kiosk_credential.py': ('name',),
    'person_extractor_llm.py': ("'MEMORY_DIGEST_MODEL'",),
    'pi_executor.py': ('os.environ.copy (whole environment)',),
    'pi_hybrid_buffer.py': ('os.environ (whole environment)',),
    'pi_hybrid_production.py': ('os.environ (whole environment)',),
    'pi_intent_classifier.py': ('os.environ (whole environment)', 'os.environ (whole environment)', 'os.environ (whole environment)'),
    'pi_intent_evidence.py': ('os.environ (whole environment)', 'os.environ (whole environment)'),
    'pi_intent_lab.py': ('key', 'key', 'key', 'key', 'key', 'os.environ (whole environment)'),
    'pi_intent_shadow.py': ('os.environ (whole environment)', 'os.environ (whole environment)', 'os.environ (whole environment)'),
    'pi_readiness_report.py': ('os.environ (whole environment)',),
    'pi_runtime_probe.py': ('os.environ (whole environment)', 'os.environ (whole environment)', 'os.environ (whole environment)', 'os.environ (whole environment)'),
    'pipeline_focused_tests.py': ('os.environ (whole environment)',),
    'proactive/scheduler.py': ("'POSTGRES_APSCHEDULER_URL'",),
    'restraint.py': ('ENV',),
    'router_retrain_ledger.py': ("'PYTEST_CURRENT_TEST'",),
    'routers/chat.py': ("'MEMORY_AUTO_INGEST'", "'WHATSAPP_FLOW_ENABLED'"),
    'routers/music.py': ("'MUSIC_ASSISTANT_TOKEN'", "'MUSIC_ASSISTANT_URL'"),
    'routers/pi_intent_lab.py': ('name', 'name'),
    'routers/skybridge.py': ("'LIVEKIT_API_KEY'", "'LIVEKIT_API_SECRET'", "'LIVEKIT_URL'"),
    'routers/system.py': ("'MEMORY_CONSOLIDATION_ENABLED'", "'MEMORY_DIGEST_ENABLED'", "'MULTICA_WEBHOOK_SECRET'"),
    'routers/voice_livekit.py': ("'LIVEKIT_API_KEY'", "'LIVEKIT_API_KEY'", "'LIVEKIT_API_KEY'", "'LIVEKIT_API_SECRET'"),
    'routers/voice_tts.py': ("'LIVEKIT_TURN_URL'",),
    'routers/weather.py': ("'OPENWEATHERMAP_API_KEY'",),
    'runtime_env.py': ('key', 'key'),
    'self_model.py': ("'NIGHT_DIR'", 'flag', "spec['url_env']"),
    'skybridge_service.py': ("'TZ'",),
    'structural_reader.py': ("'MEMORY_DIGEST_MODEL'",),
    'structural_verifier.py': ("'MEMORY_DIGEST_MODEL'",),
    'ui_compose.py': ("'GEMMA_SERVER_URL'",),
    'user_portrait.py': ("'MEMORY_DIGEST_MODEL'", "'PORTRAIT_MAX_INJECT_CHARS'", "'PORTRAIT_MIN_MEMORIES'", "'PORTRAIT_PROMPT_BUDGET_TOKENS'"),
    'voice_presence.py': ('os.environ (whole environment)', 'os.environ (whole environment)', 'os.environ (whole environment)', 'os.environ (whole environment)', 'os.environ (whole environment)', 'os.environ (whole environment)'),
    'voice_settings.py': ("'KOKORO_VOICE'",),
    'voice_turn.py': ('_MODEL_PATH_ENV',),
    'warm_speaker.py': ("'PYTEST_CURRENT_TEST'",),
    'write_claim_guard.py': ('ENV_FLAG',),
    'ytmusic_signin.py': ("'CLOAKBROWSER_AUTO_UPDATE'", "'DISPLAY'"),
    'zoe_agent.py': ("'FORCE_FULL_CONTEXT'", "'GEMMA_SERVER_URL'", "'JETSON_AGENT_MODE'", "'MEMPALACE_DATA_DIR'", "'MEMPALACE_DATA_DIR'", "'ORT_DISABLE_GPU'", "'OTEL_EXPORTER_OTLP_ENDPOINT'", "'PI_USER_FACTS_CACHE_TTL_S'"),
    'zoe_core_client.py': ('os.environ (whole environment)',),
    'zoe_flue_client.py': ('_OFFER_INJECT_ENV', '_RECALL_INJECT_ENV'),
    'zoe_memory_router_runtime.py': ('os.environ (whole environment)', 'os.environ (whole environment)'),
}


# --- the checkers (pure functions of a source tree; the negative controls reuse them) ---------------------------------

def _py_files(root: Path):
    for p in sorted(root.rglob("*.py")):
        rel = p.relative_to(root)
        if _SKIP_DIRS & set(rel.parts[:-1]):
            continue
        yield rel.as_posix(), p


def _parse(p: Path) -> ast.AST:
    return ast.parse(p.read_text(encoding="utf-8"))


def _absolute_module(rel: str, level: int, module: str | None) -> str:
    """The dotted module a ``from <dots><module> import`` names, resolved against the importing file's own package.

    ``rel`` is the importer's path under services/zoe-data: ``proactive/engine.py`` lives in package ``proactive``, so
    ``from ..routers import x`` is ``routers`` and ``from . import y`` is ``proactive``; one level up from a top-level
    module (or past the root) is the root itself, which is spelled ``''``.
    """
    if level == 0:
        return module or ""
    package = rel.split("/")[:-1]
    base = package[: max(len(package) - (level - 1), 0)]
    return ".".join([*base, *([module] if module else [])])


def _import_sites(root: Path, matcher, *, per_name: bool = False):
    """-> list of (module, lineno, dotted-name): one entry per imported MODULE that matches, not per statement.

    ``import requests, httpx`` is two modules (two sites). ``from m import x, y`` is one module ``m`` (one site if ``m``
    matches); only when ``m`` itself does not match are the submodule names ``m.x`` / ``m.y`` tried, one site each
    (``from urllib import request`` -> urllib.request; ``from routers import x`` -> routers.x).

    ``per_name=True`` (the upward-import rule) pins what is imported when the source is a bare package: ``from routers
    import x, y`` is the two sites ``routers.x`` and ``routers.y`` (so adding ``y`` to a pinned ``from routers import x``
    is a NEW site, and so is ``from . import main`` / ``from .. import main``). Every import there is first resolved
    against the importing file's own package, so a relative import (``from ..routers import x``) is judged like the
    absolute one; ``from routers.people import a, b`` stays one site, ``routers.people``.
    """
    out = []
    for rel, p in _py_files(root):
        for n in ast.walk(_parse(p)):
            if isinstance(n, ast.Import):
                names = [a.name for a in n.names]
            elif isinstance(n, ast.ImportFrom) and per_name:
                mod = _absolute_module(rel, n.level, n.module)
                # a bare package (``routers``, or the root): the imported names ARE modules, so each is its own site
                names = [f"{mod}.{a.name}" if mod else a.name for a in n.names] if mod in ("", "routers") else [mod]
            elif isinstance(n, ast.ImportFrom) and n.level == 0 and n.module:
                names = [n.module] if matcher(rel, n.module) else [f"{n.module}.{a.name}" for a in n.names]
            else:
                continue
            for name in names:
                if matcher(rel, name):
                    out.append((rel, n.lineno, name))
    return out


def find_upward_imports(root: Path):
    def m(rel, name):
        top = name.split(".")[0]
        if top == "routers":
            return not rel.startswith("routers/") and rel != "main.py"  # main.py mounts the routers
        return top == "main" and rel != "main.py"
    return _import_sites(root, m, per_name=True)


def find_framework_imports(root: Path):
    def m(rel, name):
        return name.split(".")[0] in _FW_ROOTS and not rel.startswith(("routers/", "middleware/")) and rel != "main.py"
    return _import_sites(root, m)


def _is_http_module(name: str) -> bool:
    return (name.split(".")[0] in _HTTP_ROOTS or name == "urllib.request" or name.startswith("urllib.request.")
            or name == "http.client" or name.startswith("http.client."))


def find_http_imports(root: Path):
    """Outbound HTTP/websocket client import sites: httpx, requests, aiohttp, urllib3, urllib.request, http.client, websockets
    (every ``import`` / ``from`` form, aliased or not; one entry per import site).
    NOT covered, by design: raw sockets (out of scope), dynamic access (``importlib.import_module``, ``__import__``) and a bare ``import urllib`` /
    ``import http`` followed by attribute access to the submodule."""
    return _import_sites(root, lambda rel, name: _is_http_module(name))


def _os_bindings(tree: ast.AST):
    """Names this module binds to the os module, to os.environ, and to os.getenv (aliases and from-imports)."""
    os_names, environ_names, getenv_names = set(), set(), set()
    for n in ast.walk(tree):
        if isinstance(n, ast.Import):
            for a in n.names:
                if a.name == "os":
                    os_names.add(a.asname or "os")
                elif a.name.startswith("os.") and not a.asname:
                    os_names.add("os")  # ``import os.path`` binds the name ``os``
        elif isinstance(n, ast.ImportFrom) and n.level == 0 and n.module == "os":
            for a in n.names:
                if a.name in ("environ", "environb"):
                    environ_names.add(a.asname or a.name)
                elif a.name in ("getenv", "getenvb"):
                    getenv_names.add(a.asname or a.name)
                elif a.name == "*":  # ``from os import *`` binds all four under their own names
                    environ_names |= {"environ", "environb"}
                    getenv_names |= {"getenv", "getenvb"}
    return os_names, environ_names, getenv_names


_FUNC = (ast.FunctionDef, ast.AsyncFunctionDef)
_COMP = (ast.ListComp, ast.SetComp, ast.GeneratorExp, ast.DictComp)


def _args_names(a: ast.arguments) -> set[str]:
    names = {x.arg for x in [*a.posonlyargs, *a.args, *a.kwonlyargs]}
    names |= {x.arg for x in (a.vararg, a.kwarg) if x}
    return names


def _local_binds(nodes) -> set[str]:
    """Names a scope binds itself (assignment / for / with / except / walrus / match targets, nested def/class names), not
    descending into nested scopes. Import statements are ignored here on purpose (``_os_imports`` removes a re-bound
    os name from the shadow set afterwards). ``global`` / ``nonlocal`` names are not local."""
    names, declared = set(), set()
    stack = list(nodes)
    while stack:
        n = stack.pop()
        if isinstance(n, _FUNC + (ast.ClassDef,)):
            names.add(n.name)
            continue  # its body is its own scope
        if isinstance(n, (ast.Lambda,) + _COMP):
            continue
        if isinstance(n, ast.Name) and isinstance(n.ctx, (ast.Store, ast.Del)):
            names.add(n.id)
        elif isinstance(n, ast.ExceptHandler) and n.name:
            names.add(n.name)
        elif isinstance(n, (ast.Global, ast.Nonlocal)):
            declared |= set(n.names)
        elif isinstance(n, (ast.MatchAs, ast.MatchStar)) and n.name:
            names.add(n.name)
        elif isinstance(n, ast.MatchMapping) and n.rest:
            names.add(n.rest)
        stack.extend(ast.iter_child_nodes(n))
    return names - declared


def _os_imports(nodes) -> set[str]:
    """Names a scope (not its nested scopes) re-binds to the real os module / environ / getenv with an import statement.
    Conservative on purpose: if a scope holds BOTH a shadowing binding and a real import of one name, the name is NOT
    shadowed there (order is ignored), so a read that is really the os one is never hidden; a false positive beats that."""
    names, stack = set(), list(nodes)
    while stack:
        n = stack.pop()
        if isinstance(n, _FUNC + (ast.ClassDef, ast.Lambda) + _COMP):
            continue
        if isinstance(n, ast.Import):
            names |= {a.asname or "os" for a in n.names if a.name == "os" or (a.name.startswith("os.") and not a.asname)}
        elif isinstance(n, ast.ImportFrom) and n.level == 0 and n.module == "os":
            for a in n.names:
                if a.name == "*":
                    names |= {"environ", "environb", "getenv", "getenvb"}
                elif a.name in ("environ", "environb", "getenv", "getenvb"):
                    names.add(a.asname or a.name)
        stack.extend(ast.iter_child_nodes(n))
    return names


def _walk_scoped(node: ast.AST, shadow: frozenset = frozenset(), inherit: frozenset = frozenset()):
    """Yield (node, names shadowed at that node): a parameter, local binding or nested def/class of the same name hides a
    module-level binding inside its scope and every nested function scope (class bodies are not seen by nested functions)."""
    yield node, shadow
    if isinstance(node, _FUNC + (ast.Lambda,)):
        a = node.args
        outer = [*a.defaults, *[d for d in a.kw_defaults if d]]
        if not isinstance(node, ast.Lambda):
            outer += [*node.decorator_list, *([node.returns] if node.returns else [])]
        for c in outer:
            yield from _walk_scoped(c, shadow, inherit)
        body = node.body if isinstance(node.body, list) else [node.body]
        inner = frozenset((inherit | _args_names(a) | _local_binds(body)) - _os_imports(body))
        for c in body:
            yield from _walk_scoped(c, inner, inner)
    elif isinstance(node, ast.ClassDef):
        for c in [*node.bases, *node.keywords, *node.decorator_list]:
            yield from _walk_scoped(c, shadow, inherit)
        inner = frozenset((shadow | _local_binds(node.body)) - _os_imports(node.body))
        for c in node.body:
            yield from _walk_scoped(c, inner, inherit)
    elif isinstance(node, _COMP):
        tg = {t.id for g in node.generators for t in ast.walk(g.target) if isinstance(t, ast.Name)}
        inner = frozenset(shadow | tg)
        for i, g in enumerate(node.generators):
            yield from _walk_scoped(g.iter, shadow if i == 0 else inner, inherit)
            yield from _walk_scoped(g.target, inner, inherit)
            for c in g.ifs:
                yield from _walk_scoped(c, inner, inherit)
        for c in ([node.key, node.value] if isinstance(node, ast.DictComp) else [node.elt]):
            yield from _walk_scoped(c, inner, inherit)
    else:
        for c in ast.iter_child_nodes(node):
            yield from _walk_scoped(c, shadow, inherit)


def _key_arg(call: ast.Call):
    """The key of an env call: the first positional argument, else the ``key=`` keyword (``os.getenv(key="X")``); None only
    when the call truly names no key (then the site is recorded as ``?``)."""
    if call.args:
        return call.args[0]
    return next((k.value for k in call.keywords if k.arg == "key"), None)


def find_env_reads(root: Path):
    """Direct os.environ/os.getenv uses whose key is not a literal ZOE_* string -> list of (module, lineno, symbol).

    Covers ``os.environ[k]``, ``.get/.pop/.setdefault(k)``, ``k in os.environ``, ``os.getenv(k)`` and ANY other use of
    the environ mapping (``os.environ.copy()``, ``dict(os.environ)``, ``**os.environ``, iterating or passing it on).

    Recognises ``import os as x``, ``from os import environ [as y]`` and ``from os import getenv [as z]`` per module.
    Bindings are scoped: a parameter / local / nested def of the same name hides the module-level one inside that scope.
    """
    out = []
    for rel, p in _py_files(root):
        if rel == "typed_env.py":  # the sanctioned reader itself
            continue
        tree = _parse(p)
        os_names, environ_names, getenv_names = _os_bindings(tree)

        def is_environ(v, sh):
            return ((isinstance(v, ast.Name) and v.id in environ_names and v.id not in sh)
                    or (isinstance(v, ast.Attribute) and v.attr in ("environ", "environb")
                        and isinstance(v.value, ast.Name) and v.value.id in os_names and v.value.id not in sh))

        parent = {c: n for n in ast.walk(tree) for c in ast.iter_child_nodes(n)}

        def add(n, key):
            if isinstance(key, ast.Constant) and isinstance(key.value, str) and key.value.startswith("ZOE_"):
                return  # a literal ZOE_ key is ratcheted by tests/unit/test_flag_registry.py
            out.append((rel, n.lineno, ast.unparse(key) if key is not None else "?"))

        for n, sh in _walk_scoped(tree):
            if isinstance(n, ast.Call):  # os.getenv(k) / getenv(k)
                f = n.func
                if ((isinstance(f, ast.Attribute) and f.attr in ("getenv", "getenvb") and isinstance(f.value, ast.Name)
                     and f.value.id in os_names and f.value.id not in sh)
                        or (isinstance(f, ast.Name) and f.id in getenv_names and f.id not in sh)):
                    add(n, _key_arg(n))
            elif is_environ(n, sh):  # EVERY use of the environ mapping itself, classified by how it is used
                up = parent.get(n)
                up2 = parent.get(up)
                if isinstance(up, ast.Subscript) and up.value is n:  # os.environ[k] (read, write or del)
                    add(up, up.slice)
                elif (isinstance(up, ast.Attribute) and up.value is n and up.attr in {"get", "pop", "setdefault"}
                      and isinstance(up2, ast.Call) and up2.func is up):  # os.environ.get(k) / pop / setdefault
                    add(up2, _key_arg(up2))
                elif (isinstance(up, ast.Compare) and n in up.comparators
                      and isinstance(up.ops[up.comparators.index(n)], (ast.In, ast.NotIn))):  # k in os.environ
                    add(up, up.left if up.comparators.index(n) == 0 else up.comparators[up.comparators.index(n) - 1])
                elif isinstance(up, ast.Attribute) and up.value is n:  # os.environ.copy() / .items() / .update(...)
                    out.append((rel, n.lineno, f"{ast.unparse(up)} (whole environment)"))
                else:  # passed on, iterated, dict(os.environ), **os.environ, assigned: the whole environment
                    out.append((rel, n.lineno, f"{ast.unparse(n)} (whole environment)"))
    out.sort(key=lambda site: (site[0], site[1]))
    return out


def judge(sites, allowed: dict[str, tuple[str, ...]], what: str, fix: str) -> list[str]:
    """Compare found (module, symbol) sites against the pinned exact set; return problems (empty = clean).

    Compares the multiset of (module, symbol), not counts, so swapping one exception for a different one fails.
    """
    found = Counter((s[0], s[2]) for s in sites)
    pinned = Counter((mod, sym) for mod, syms in allowed.items() for sym in syms)
    lines = {}
    for mod, line, sym in sites:
        lines.setdefault((mod, sym), []).append(str(line))
    problems = []
    for (mod, sym), n in sorted((found - pinned).items()):
        at = ", ".join(f"{mod}:{ln}" for ln in lines[(mod, sym)])
        problems.append(f"{what}: NEW exception {sym!r} in {mod} (x{n}; at {at}) is not in the pinned set. {fix}")
    for (mod, sym), n in sorted((pinned - found).items()):
        problems.append(
            f"{what}: pinned exception {sym!r} in {mod} (x{n}) is no longer present. Good news: to update the "
            f"pinned set, remove {sym!r} from the {mod!r} entry (delete the entry if it is now empty) so the "
            "exception cannot grow back."
        )
    return problems


_FIX_UP = ("A service module must not import routers/ or main: move the shared helper into a service module "
           "(routers import services, never the reverse).")
_FIX_FW = ("Keep fastapi/starlette in routers/, middleware/ or main.py; raise a plain exception in the service and "
           "let the router map it to HTTP.")
_FIX_HTTP = ("Reuse an existing adapter module that already owns the outbound call (or add one deliberately and "
             "add its (module, import) to HTTP_IMPORTS in this test).")
_FIX_ENV = ("Read settings through services/zoe-data/typed_env.py (env_str/env_int/env_bool); "
            "if a direct read is truly needed, add its (module, key) to ENV_READS here.")


# --- the real tree ------------------------------------------------------------------------------------------------

def test_services_do_not_import_upward_from_routers_or_main():
    assert not judge(find_upward_imports(_ROOT), UPWARD_IMPORTS, "upward import", _FIX_UP)


def test_web_framework_is_imported_only_at_the_edge():
    assert not judge(find_framework_imports(_ROOT), FRAMEWORK_IMPORTS, "fastapi/starlette import", _FIX_FW)


def test_outbound_http_clients_are_imported_only_in_named_modules():
    assert not judge(find_http_imports(_ROOT), HTTP_IMPORTS, "http client import", _FIX_HTTP)


def test_settings_are_read_through_typed_env_not_directly():
    assert not judge(find_env_reads(_ROOT), ENV_READS, "direct env read", _FIX_ENV)


# --- negative controls: the same checkers on a synthetic tree ------------------------------------------------------

def _tree(tmp_path: Path, files: dict[str, str]) -> Path:
    for rel, src in files.items():
        f = tmp_path / rel
        f.parent.mkdir(parents=True, exist_ok=True)
        f.write_text(src, encoding="utf-8")
    return tmp_path


def test_control_clean_tree_passes(tmp_path):
    root = _tree(tmp_path, {
        "svc.py": "import os\nfrom typed_env import env_str\nx = os.environ.get('ZOE_FLAG')\n",
        "routers/a.py": "from fastapi import APIRouter\nimport httpx\nfrom routers import b\n",
        "main.py": "from fastapi import FastAPI\nfrom routers import a\n",
    })
    assert not find_upward_imports(root) and not find_framework_imports(root) and not find_env_reads(root)
    assert [s[0] for s in find_http_imports(root)] == ["routers/a.py"]


def test_control_upward_import_is_detected(tmp_path):
    root = _tree(tmp_path, {
        "svc.py": "from routers.people import x\n",
        "svc2.py": "from routers import people\n",
        "svc3.py": "import main\n",
        "svc4.py": "from routers import people, weather\n",
    })
    sites = find_upward_imports(root)
    assert {s[0] for s in sites} == {"svc.py", "svc2.py", "svc3.py", "svc4.py"}
    problems = judge(sites, {}, "upward import", _FIX_UP)
    assert len(problems) == 5 and "svc.py:1" in problems[0] and "move the shared helper" in problems[0]


def test_control_upward_import_pins_the_names_not_just_the_statement(tmp_path):
    """Negative control (ran for real: with the single-symbol ``routers`` site, ``from routers import people, weather``
    matched a pin made for ``from routers import people`` and passed).

    The statement that grows by one router is a NEW site, naming the router that was added; the pinned one is unchanged."""
    root = _tree(tmp_path, {"svc.py": "from routers import people, weather\n"})
    sites = find_upward_imports(root)
    assert [s[2] for s in sites] == ["routers.people", "routers.weather"]
    problems = judge(sites, {"svc.py": ("routers.people",)}, "upward import", _FIX_UP)
    assert len(problems) == 1 and "NEW exception 'routers.weather' in svc.py" in problems[0]
    assert judge(sites, {"svc.py": ("routers.people", "routers.weather")}, "upward import", _FIX_UP) == []


def test_control_relative_upward_imports_are_detected(tmp_path):
    """Negative control (ran for real: with ``level != 0`` imports skipped, none of these was found).

    Resolved against the importing file's own package: ``..routers`` from a sub-package, ``.routers`` and ``. import main``
    from a top-level module, ``..`` + ``main`` from a sub-package. Relative imports that stay inside the services
    (``from . import helper``, ``from .sibling import x``) are not upward, and a router importing a sibling router is fine."""
    root = _tree(tmp_path, {
        "pkg/__init__.py": "",
        "pkg/a.py": "from ..routers import people\nfrom ..routers.weather import w\nfrom .. import main\nfrom . import helper\n"
                    "from .sibling import x\n",
        "svc.py": "from .routers import notes\nfrom . import main\nfrom .other import y\n",
        "routers/__init__.py": "",
        "routers/r.py": "from . import s\nfrom .s import t\nfrom .. import main\n",
    })
    got = sorted((s[0], s[1], s[2]) for s in find_upward_imports(root))
    assert got == [("pkg/a.py", 1, "routers.people"), ("pkg/a.py", 2, "routers.weather"), ("pkg/a.py", 3, "main"),
                   ("routers/r.py", 3, "main"), ("svc.py", 1, "routers.notes"), ("svc.py", 2, "main")]
    problems = judge(find_upward_imports(root), {}, "upward import", _FIX_UP)
    assert len(problems) == 6 and any("pkg/a.py:1" in p for p in problems)


@pytest.mark.parametrize("src,symbols", [
    ("import http.client\n", ["http.client"]),
    ("import http.client as hc\n", ["http.client"]),
    ("from http import client\n", ["http.client"]),
    ("from http import client as hc\n", ["http.client"]),
    ("from http.client import HTTPSConnection\n", ["http.client"]),
    ("from http.client import *\n", ["http.client"]),
    ("import urllib.request\n", ["urllib.request"]),
    ("import urllib.request as ur\n", ["urllib.request"]),
    ("from urllib import request\n", ["urllib.request"]),
    ("from urllib.request import urlopen\n", ["urllib.request"]),
    ("import urllib3\n", ["urllib3"]),
    ("import urllib3 as u3\n", ["urllib3"]),
    ("from urllib3 import PoolManager\n", ["urllib3"]),
    ("import requests\n", ["requests"]),
    ("import requests as r\n", ["requests"]),
    ("from requests import get\n", ["requests"]),
    ("from requests import *\n", ["requests"]),
    ("import httpx\n", ["httpx"]),
    ("import httpx as hx\n", ["httpx"]),
    ("from httpx import AsyncClient\n", ["httpx"]),
    ("from httpx import *\n", ["httpx"]),
    ("import aiohttp\n", ["aiohttp"]),
    ("import aiohttp.client as ac\n", ["aiohttp.client"]),
    ("from aiohttp import ClientSession\n", ["aiohttp"]),
    ("from aiohttp import *\n", ["aiohttp"]),
    ("import websockets\n", ["websockets"]),
    ("import websockets.client\n", ["websockets.client"]),
    ("import websockets as ws\n", ["websockets"]),
    ("from websockets import connect\n", ["websockets"]),
    ("from websockets.client import connect\n", ["websockets.client"]),
    ("from websockets import *\n", ["websockets"]),
])
def test_control_every_named_outbound_form_is_detected(tmp_path, src, symbols):
    """One synthetic source per form the ratchet claims: the scanner must flag exactly these symbols, and an empty pin fails."""
    root = _tree(tmp_path, {"svc.py": src})
    sites = find_http_imports(root)
    assert sorted(s[2] for s in sites) == sorted(symbols)
    assert judge(sites, {}, "outbound network", "FIX")


def test_control_raw_sockets_and_dynamic_access_are_not_claimed(tmp_path):
    """The stated limits: raw sockets are out of scope and dynamic access is not covered."""
    root = _tree(tmp_path, {"svc.py": "import socket\ns = socket.socket()\nsocket.create_connection(a)\nfrom socket import socket as S\n"
                                       "import importlib\nm = importlib.import_module('httpx')\nn = __import__('requests')\n"})
    assert find_http_imports(root) == []


@pytest.mark.parametrize("src,symbols", [
    ("import os\nos.getenv('DB')\n", ["'DB'"]),
    ("import os\nos.getenvb(b'DB')\n", ["b'DB'"]),
    ("import os as o\no.getenv('DB')\n", ["'DB'"]),
    ("import os as o\no.getenvb(b'DB')\n", ["b'DB'"]),
    ("import os as o\no.environ['DB']\n", ["'DB'"]),
    ("import os as o\no.environb[b'DB']\n", ["b'DB'"]),
    ("import os\nos.environ.get('DB')\n", ["'DB'"]),
    ("import os\nos.environb.get(b'DB')\n", ["b'DB'"]),
    ("import os\nos.environ['DB']\n", ["'DB'"]),
    ("import os\nos.environb[b'DB']\n", ["b'DB'"]),
    ("import os\nx = 'DB' in os.environ\n", ["'DB'"]),
    ("import os\nx = b'DB' in os.environb\n", ["b'DB'"]),
    ("import os\nx = os.environ.copy()\n", ["os.environ.copy (whole environment)"]),
    ("import os\nx = os.environb.copy()\n", ["os.environb.copy (whole environment)"]),
    ("from os import getenv\ngetenv('DB')\n", ["'DB'"]),
    ("from os import getenvb as g\ng(b'DB')\n", ["b'DB'"]),
    ("from os import environ\nenviron['DB']\n", ["'DB'"]),
    ("from os import environb as e\ne[b'DB']\n", ["b'DB'"]),
    ("from os import environ\nx = 'DB' in environ\n", ["'DB'"]),
    ("from os import environ\nx = environ.copy()\n", ["environ.copy (whole environment)"]),
    ("from os import *\ngetenv('DB')\n", ["'DB'"]),
    ("from os import *\ngetenvb(b'DB')\n", ["b'DB'"]),
    ("from os import *\nenviron['DB']\n", ["'DB'"]),
    ("from os import *\nenvironb[b'DB']\n", ["b'DB'"]),
])
def test_control_every_named_env_form_is_detected(tmp_path, src, symbols):
    """One synthetic source per form the ratchet claims (getenv, getenvb, environ, environb, .get, [...], ``in``, .copy(),
    aliases and from-imports): flagged with its key, and an empty pin fails."""
    root = _tree(tmp_path, {"svc.py": src})
    sites = find_env_reads(root)
    assert [s[2] for s in sites] == symbols
    assert judge(sites, {}, "env", "FIX")


@pytest.mark.parametrize("finder,pinned_src,grown_src,pin", [
    # upward imports: a second import of the same router, and a second name in a bare-package import
    (find_upward_imports, "from routers.people import a\n", "from routers.people import a\nfrom routers.people import b\n", ("routers.people",)),
    (find_upward_imports, "from routers import people\n", "from routers import people\nfrom routers import people as p2\n", ("routers.people",)),
    (find_upward_imports, "import main\n", "import main\nimport main as m2\n", ("main",)),
    # framework
    (find_framework_imports, "from fastapi import APIRouter\n", "from fastapi import APIRouter\nfrom fastapi import Depends\n", ("fastapi",)),
    (find_framework_imports, "import starlette.requests\n", "import starlette.requests\nimport starlette.requests as r2\n", ("starlette.requests",)),
    # http
    (find_http_imports, "import httpx\n", "import httpx\nimport httpx as h2\n", ("httpx",)),
    (find_http_imports, "import http.client\n", "import http.client\nfrom http import client\n", ("http.client",)),
    # env: a second read of the same key, and a second whole-environment use
    (find_env_reads, "import os\nos.getenv('DB')\n", "import os\nos.getenv('DB')\nos.getenv('DB')\n", ("'DB'",)),
    (find_env_reads, "import os\nos.environ.copy()\n", "import os\nos.environ.copy()\nos.environ.copy()\n", ("os.environ.copy (whole environment)",)),
])
def test_control_a_second_site_in_a_pinned_module_is_caught(tmp_path, finder, pinned_src, grown_src, pin):
    """Every checker emits one entry per import/call site, compared as a multiset: the pin made from the first source passes
    it and fails the grown source, naming one NEW exception."""
    one = finder(_tree(tmp_path / "a", {"svc.py": pinned_src}))
    assert judge(one, {"svc.py": pin}, "w", "FIX") == []
    two = finder(_tree(tmp_path / "b", {"svc.py": grown_src}))
    problems = judge(two, {"svc.py": pin}, "w", "FIX")
    assert len(problems) == 1 and "NEW exception" in problems[0]


@pytest.mark.parametrize("a_src,b_src,key_a,key_b", [
    ("import os\nos.getenv(key='DB_URL')\n", "import os\nos.getenv(key='OTHER')\n", "'DB_URL'", "'OTHER'"),
    ("import os\nos.getenvb(key=b'DB_URL')\n", "import os\nos.getenvb(key=b'OTHER')\n", "b'DB_URL'", "b'OTHER'"),
    ("from os import getenv\ngetenv(key='DB_URL')\n", "from os import getenv\ngetenv(key='OTHER')\n", "'DB_URL'", "'OTHER'"),
    ("import os\nos.getenv('DB_URL', default='x')\n", "import os\nos.getenv('OTHER', default='x')\n", "'DB_URL'", "'OTHER'"),
])
def test_control_keyword_env_keys_are_read_so_swapping_one_is_caught(tmp_path, a_src, b_src, key_a, key_b):
    """Negative control (ran for real: ``os.getenv(key="DB_URL")`` recorded as ``?``, so a different key passed the pin)."""
    a = find_env_reads(_tree(tmp_path / "a", {"svc.py": a_src}))
    b = find_env_reads(_tree(tmp_path / "b", {"svc.py": b_src}))
    assert [s[2] for s in a] == [key_a] and [s[2] for s in b] == [key_b]
    assert len(judge(b, {"svc.py": (key_a,)}, "env", "FIX")) == 2   # the new key AND the vanished one


def test_control_a_call_that_names_no_key_is_recorded_as_unknown(tmp_path):
    root = _tree(tmp_path, {"svc.py": "import os\nos.getenv()\n"})
    assert [s[2] for s in find_env_reads(root)] == ["?"]


def test_control_init_py_relative_imports_resolve_against_its_own_directory(tmp_path):
    """In ``pkg/__init__.py`` the package IS ``pkg``: ``from . import routers`` is ``pkg.routers`` (not the top-level
    ``routers``, so not upward), while ``from .. import routers`` is the top-level package and is. The same shapes in a plain
    module of ``pkg`` resolve identically; a top-level ``__init__.py`` has the root as its package."""
    root = _tree(tmp_path, {
        "pkg/__init__.py": "from . import routers\nfrom . import main\n",
        "pkg/mod.py": "from . import routers\n",
        "up/__init__.py": "from .. import routers\nfrom .. import main\n",
        "__init__.py": "from . import routers\nfrom .routers import x\n",
    })
    got = sorted((s[0], s[1], s[2]) for s in find_upward_imports(root))
    assert got == [("__init__.py", 1, "routers"), ("__init__.py", 2, "routers.x"),
                   ("up/__init__.py", 1, "routers"), ("up/__init__.py", 2, "main")], got


def test_control_framework_import_is_detected(tmp_path):
    root = _tree(tmp_path, {"svc.py": "from starlette.responses import JSONResponse\n", "middleware/m.py": "import fastapi\n"})
    assert [s[:2] for s in find_framework_imports(root)] == [("svc.py", 1)]


def test_control_http_client_import_is_detected(tmp_path):
    root = _tree(tmp_path, {"svc.py": "import httpx\nimport urllib.request\n", "ok.py": "import urllib.parse\n"})
    assert [(s[0], s[1]) for s in find_http_imports(root)] == [("svc.py", 1), ("svc.py", 2)]


def test_control_direct_env_read_is_detected_but_zoe_literal_is_not(tmp_path):
    root = _tree(tmp_path, {"svc.py": "import os\na = os.environ['DB_URL']\nb = os.getenv('X')\nc = os.environ.get(k)\n"
                                       "d = os.getenv('ZOE_OK')\n"})
    assert [s[1] for s in find_env_reads(root)] == [2, 3, 4]


def test_control_allowlist_is_exact_both_ways(tmp_path):
    root = _tree(tmp_path, {"svc.py": "import httpx\n"})
    sites = find_http_imports(root)
    assert judge(sites, {"svc.py": ("httpx",)}, "w", "f") == []
    assert judge(sites, {}, "w", "f")  # a new exception fails
    assert judge(sites, {"svc.py": ("httpx", "httpx")}, "w", "f")  # a stale/slack entry fails too


def test_control_swapping_one_exception_for_another_fails(tmp_path):
    """Negative control: the old per-module COUNT passed when ``import requests`` replaced a pinned ``import httpx``
    (1 == 1). The pinned set must fail it, naming both the new and the vanished exception and how to update the pin."""
    root = _tree(tmp_path, {"svc.py": "import requests\n"})
    problems = judge(find_http_imports(root), {"svc.py": ("httpx",)}, "http client import", "FIX")
    assert len(problems) == 2
    assert "NEW exception 'requests' in svc.py" in problems[0] and "FIX" in problems[0]
    assert "pinned exception 'httpx' in svc.py" in problems[1] and "remove 'httpx'" in problems[1]
    # same module, same count, different env key
    root2 = _tree(tmp_path / "e", {"svc.py": "import os\nx = os.getenv('B')\n"})
    assert len(judge(find_env_reads(root2), {"svc.py": ("'A'",)}, "env", "FIX")) == 2


def test_control_env_reads_resolve_os_aliases_and_from_imports(tmp_path):
    """Negative control (ran for real: with the old ``os``-name-only matching this finds only line 3 and fails).

    ``import os as _os``, ``from os import environ`` and ``from os import getenv as g`` must all be counted; a
    literal ZOE_ key through an alias and an unrelated object named ``environ`` must not be.
    """
    src = ("import os as _os\nfrom os import environ, getenv as g\n"
           "a = _os.getenv('DB_URL')\nb = environ['X']\nc = environ.get('Y')\nd = g('Z')\n"
           "e = _os.environ['W']\nf = g('ZOE_OK')\nh = other.environ['Q']\n")
    root = _tree(tmp_path, {"svc.py": src})
    assert [s[1] for s in find_env_reads(root)] == [3, 4, 5, 6, 7]


def test_control_environ_membership_copy_and_bare_uses_are_detected(tmp_path):
    """Negative control: each form below was invisible to the old checker (only os.environ[k]/.get/.pop/.setdefault and
    os.getenv were seen), so a new module could read settings through it without appearing in ENV_READS."""
    src = ("import os\nfrom os import environ as E\n"
           "a = 'DB_URL' in os.environ\n"          # 3 membership, non-ZOE
           "b = 'X' not in E\n"                    # 4 negative membership through an alias
           "c = os.environ.copy()\n"               # 5 copy
           "d = dict(os.environ)\n"                # 6 passed on
           "e = {**os.environ, 'A': '1'}\n"        # 7 splat
           "for k in os.environ:\n    pass\n"     # 8 iterated
           "f = os.environ.items()\n"              # 10 other attribute
           "g = 'ZOE_OK' in os.environ\n"          # 11 literal ZOE_ membership: ratcheted elsewhere, NOT counted
           "h = os.environ.get('ZOE_OK')\n"        # 12 not counted
           "i = other.environ.copy()\n")           # 13 unrelated object: not counted
    root = _tree(tmp_path, {"svc.py": src})
    sites = find_env_reads(root)
    assert [s[1] for s in sites] == [3, 4, 5, 6, 7, 8, 10]
    assert [s[2] for s in sites] == ["'DB_URL'", "'X'", "os.environ.copy (whole environment)",
                                     "os.environ (whole environment)", "os.environ (whole environment)",
                                     "os.environ (whole environment)", "os.environ.items (whole environment)"]
    assert judge(sites, {}, "env", "FIX")  # none is allowlisted, so each fails the ratchet


@pytest.mark.parametrize("src,lines", [
    ("from os import environ\ndef f(environ):\n    return environ['DB']\n", []),  # parameter
    ("from os import environ\ndef f():\n    environ = {}\n    return environ['DB']\n", []),  # local assignment
    ("from os import environ\ndef f(xs):\n    for environ in xs:\n        environ['DB']\n", []),  # for target
    ("from os import environ\ndef f(p):\n    with p() as environ:\n        environ['DB']\n", []),  # with target
    ("from os import environ\ndef f(p):\n    try:\n        p()\n    except Exception as environ:\n        environ['DB']\n", []),
    ("from os import environ\ndef f(xs):\n    return [environ['DB'] for environ in xs]\n", []),  # comprehension
    ("from os import environ\ndef f():\n    def environ(k):\n        return k\n    return environ['DB']\n", []),  # nested def
    ("from os import environ\ndef f():\n    environ = 1\n    def g():\n        return environ['DB']\n    return g\n", []),  # nested scope inherits
    ("from os import environ\ndef f(environ):\n    pass\ndef g():\n    return environ['DB']\n", [5]),  # sibling not shadowed
    ("from os import environ\ndef f():\n    return environ['DB']\n", [3]),  # non-shadowing function
    ("from os import environ\ndef f():\n    global environ\n    return environ['DB']\n", [4]),  # global keeps it
    ("from os import getenv\ndef f(getenv):\n    return getenv('DB')\n", []),
    ("import os\ndef f(os):\n    return os.environ['DB']\n", []),
    ("import os as o\ndef f():\n    return o.environ['DB']\n", [3]),
    ("def f(os):\n    import os\n    return os.environ['X']\n", [3]),  # parameter + local import: real read
    ("def f(environ):\n    from os import environ\n    return environ['X']\n", [3]),
    ("def f(os):\n    return os.environ['X']\n", []),  # parameter, no import: not counted
    ("def f(o):\n    import os as o\n    return o.getenv('X')\n", [3]),
    ("def f(os):\n    import os\n    def g():\n        return os.environ['X']\n    return g\n", [4]),  # nested inherits re-bind
    ("def f(environ):\n    def g():\n        from os import environ\n        return environ['X']\n    return g\n", [4]),
    ("def f(os):\n    os = 1\n    import os\n    return os.getenv('X')\n", [4]),  # both: counted (conservative)
    ("from os import environ\nclass C:\n    environ = {}\n    x = environ['DB']\n    def m(self):\n        return environ['K']\n", [6]),
])
def test_control_env_bindings_are_scoped(tmp_path, src, lines):
    """Negative control: a parameter / local / nested def named like an os binding must not count as an env read (it did
    when bindings were collected file-wide); the real module-level bindings must still count."""
    root = _tree(tmp_path, {"svc.py": src})
    assert [s[1] for s in find_env_reads(root)] == lines


def test_control_skipped_dirs_are_excluded_at_any_depth_and_others_are_scanned(tmp_path):
    """tests/, alembic/ and __pycache__/ are skipped at any depth (migrations and tests legitimately use their own
    imports); every other nested directory is scanned."""
    bad = "import httpx\nimport os\nos.environ['DB']\nfrom routers import a\nfrom fastapi import FastAPI\n"
    root = _tree(tmp_path, {"pkg/sub/mod.py": bad, "pkg/alembic/mod.py": bad, "pkg/tests/mod.py": bad,
                            "pkg/__pycache__/mod.py": bad})
    for finder in (find_upward_imports, find_framework_imports, find_http_imports, find_env_reads):
        assert {s[0] for s in finder(root)} == {"pkg/sub/mod.py"}, finder.__name__


def test_control_http_import_counted_per_name_not_per_statement(tmp_path):
    """Negative control (ran for real: with first-match-per-statement counting this finds 1 site and fails).

    Adding ``httpx`` to an allowlisted ``import requests`` line must raise the count to 2, so the allowlist of 1 fails.
    """
    root = _tree(tmp_path, {"svc.py": "import requests, httpx\nfrom urllib import request, parse\n"})
    sites = find_http_imports(root)
    assert [s[2] for s in sites] == ["requests", "httpx", "urllib.request"]
    assert judge(sites, {"svc.py": ("requests",)}, "w", "f")
