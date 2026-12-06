"""ZOE_ROUTER_SELFTRAIN, read the one canonical way - the ONE reader of the router self-train flag.

``router_selftrain.py`` (``scheduled_flag_on``, so ``--armed``, ``--night-train`` and ``--finish-pending``) calls ``selftrain_armed``. The night
window does NOT: the night unit hands it the value as an argument (``--router-selftrain=${ZOE_ROUTER_SELFTRAIN}``, from the same EnvironmentFile),
parsed by ``night_window.parse_router_selftrain`` with typed_env's bool rule (a test pins the two against ``--armed``).

Side-effect free at import: stdlib only, no I/O, no logging setup, no directory creation, no ``sys.path`` change. The zoe-data
directory is appended (END of ``sys.path``, so nothing in it can shadow a caller's own modules) only when the flag is read, for
``typed_env.env_bool`` - the registered flag read the canonical way, visible to the flag inventory. It reads THIS process's
environment: the night unit's EnvironmentFile, exactly what a ``--armed`` child of the window inherited.
"""
from __future__ import annotations

import sys
from pathlib import Path

FLAG = "ZOE_ROUTER_SELFTRAIN"
_ZOE_DATA = Path(__file__).resolve().parents[2] / "services" / "zoe-data"


def selftrain_armed(env=None) -> bool:
    """ZOE_ROUTER_SELFTRAIN (default off). ``env``: a test's / caller's own mapping instead of the process environment."""
    if env is not None:
        return str(env.get(FLAG, "off")).strip().lower() in ("on", "true", "1")
    if str(_ZOE_DATA) not in sys.path:
        sys.path.append(str(_ZOE_DATA))
    from typed_env import env_bool  # noqa: PLC0415 - imported at read time, never at module import
    return env_bool(FLAG, False)
