"""docs/knowledge/voice-behaviour.md may not drift from the code defaults it describes.

The owner-readable page ends with two "for engineers" tables (panel daemon, home server) naming each setting and its code
default. This test loads the panel daemon with every named setting removed from the environment and compares each row
with the module's resulting value; the server rows are compared with ``services/zoe-data/flag_registry.py`` (the declared
default every reader is pinned to by ``test_flag_registry.py``), or with the reader itself for a flag the registry does not
hold. Every row must also name a file that really reads the flag. It checks DEFAULTS only: live values are not in the repo.

Negative controls run while writing it: (1) the page's ``FOLLOW_UP_LISTEN_S`` row changed to 6.0 -> ``test_daemon_rows``
failed naming that row; (2) ``ZOE_STT_SNAP`` row changed to ``on`` -> ``test_server_rows`` failed; (3) a row for an unknown
setting ``NOT_A_SETTING`` added -> ``test_daemon_rows`` failed ("no mapping"); (4) the daemon's ``CONV_WINDOW_S`` default
edited to 13.0 in the daemon (then restored from a backup) -> ``test_daemon_rows`` failed. Each was restored and the suite was green again.
"""
from __future__ import annotations

import importlib.util
import re
import sys
import types
from pathlib import Path

import pytest

pytestmark = pytest.mark.ci_safe

REPO = Path(__file__).resolve().parents[2]
DOC = REPO / "docs" / "knowledge" / "voice-behaviour.md"
DAEMON = REPO / "scripts" / "setup" / "zoe_voice_daemon.py"
ZOE_DATA = REPO / "services" / "zoe-data"

# setting (the env name a person sets) -> how to read its effective value from the loaded daemon module
DAEMON_VALUE = {
    "WAKEWORD_THRESHOLD": lambda m: m.WAKEWORD_THRESHOLD,
    "WAKE_CONFIRM_COUNT": lambda m: m.WAKE_CONFIRM_COUNT,
    "WAKE_CONFIRM_WINDOW_S": lambda m: m.WAKE_CONFIRM_WINDOW_S,
    "MIN_WAKE_INTERVAL_S": lambda m: m.MIN_WAKE_INTERVAL_S,
    "WAKE_CHIME_ON_WAKE": lambda m: m.WAKE_CHIME_ON_WAKE,
    "WAKE_BEEP_ENABLED": lambda m: m.WAKE_BEEP_ENABLED,
    "PREROLL_CHUNKS": lambda m: m._PREROLL.maxlen,
    "POST_WAKE_NO_SPEECH_S": lambda m: m.POST_WAKE_NO_SPEECH_S,
    "SILENCE_TIMEOUT_S": lambda m: m.SILENCE_TIMEOUT_S,
    "VAD_ENDPOINT_ENABLED": lambda m: m.VAD_ENDPOINT_ENABLED,
    "VAD_ENDPOINT_SILENCE_S": lambda m: m.VAD_ENDPOINT_SILENCE_S,
    "ZOE_VAD_TAIL_MS": lambda m: m.ZOE_VAD_TAIL_MS,
    "ZOE_VAD_CLEAN_TAIL_MS": lambda m: m.ZOE_VAD_CLEAN_TAIL_MS,
    "ZOE_VAD_HESITATION_TAIL_MS": lambda m: m.ZOE_VAD_HESITATION_TAIL_MS,
    "ZOE_CONTINUE_WINDOW_S": lambda m: m.ZOE_CONTINUE_WINDOW_S,
    "RECORD_SECONDS_MAX": lambda m: m.RECORD_SECONDS,
    "RECORD_SECONDS_HARD_MAX": lambda m: m.RECORD_SECONDS_HARD,
    "RECORD_SNAP_S": lambda m: m.RECORD_SNAP_S,
    "ZOE_VOICE_STREAM": lambda m: m.VOICE_STREAM_ENABLED,
    "ZOE_BUFFER_DELAY_S": lambda m: m._BUFFER_DELAY_S,
    "VOICE_TURN_RESTART_RETRY_S": lambda m: m.VOICE_TURN_RESTART_RETRY_S,
    "BARGE_IN_ENABLED": lambda m: m.BARGE_IN_ENABLED,
    "BARGE_GRACE_MS": lambda m: m.BARGE_GRACE_MS,
    "BARGE_IN_THRESHOLD": lambda m: m.BARGE_IN_THRESHOLD,
    "BARGE_DUCK_ENABLED": lambda m: m.BARGE_DUCK_ENABLED,
    "FOLLOW_UP_LISTEN_S": lambda m: m.FOLLOW_UP_LISTEN_S,
    "FOLLOW_UP_MAX_TURNS": lambda m: m.FOLLOW_UP_MAX_TURNS,
    "FOLLOW_UP_VAD_THRESHOLD": lambda m: m.FOLLOW_UP_VAD_THRESHOLD,
    "CONV_WINDOW_S": lambda m: m.CONV_WINDOW_S,
    "CONV_MAX_TURNS": lambda m: m.CONV_MAX_TURNS,
    "CONV_MAX_S": lambda m: m.CONV_MAX_S,
    "CONV_SILENT_WINDOWS": lambda m: m.CONV_SILENT_WINDOWS,
    "CONV_BEEP": lambda m: m.CONV_BEEP,
    "CONV_RECORD_SECONDS_HARD_MAX": lambda m: m.CONV_RECORD_SECONDS_HARD,
    "MEDIA_WATCH_ENABLED": lambda m: m.MEDIA_WATCH_ENABLED,
    "SPEAKER_ID_ENABLED": lambda m: m.SPEAKER_ID_ENABLED,
    "SPEAKER_ID_SHADOW": lambda m: m.SPEAKER_ID_SHADOW,
    "AMBIENT_CAPTURE_ENABLED": lambda m: m.AMBIENT_CAPTURE_ENABLED,
    "POST_PLAY_COOLDOWN_S": lambda m: m.POST_PLAY_COOLDOWN_S,
}
# Alternate env names the daemon also reads for the same setting (cleared too, so the default is what loads).
ALIASES = ("OWW_THRESHOLD", "MIC_DEVICE_INDEX")

ROW = re.compile(r"^\|\s*`([A-Z][A-Z0-9_]*)`\s*\|\s*([^|]+?)\s*\|(.*)$")


def _tables() -> tuple[list[tuple[str, str, str]], list[tuple[str, str, str]]]:
    """(daemon rows, server rows) of the engineers' section, each (setting, default, rest of the row)."""
    text = DOC.read_text(encoding="utf-8")
    section = text.split("## For engineers", 1)
    assert len(section) == 2, "voice-behaviour.md must keep its 'For engineers' section"
    daemon_part, _, server_part = section[1].partition("Home server (zoe-data):")
    assert server_part, "voice-behaviour.md must keep the 'Home server (zoe-data):' table"

    def rows(part: str) -> list[tuple[str, str, str]]:
        return [m.groups() for m in map(ROW.match, part.splitlines()) if m and m.group(1) != "Setting"]

    return rows(daemon_part), rows(server_part)


def _same(doc_value: str, code_value: object) -> bool:
    d = doc_value.strip().strip("`").lower()
    if isinstance(code_value, bool) or code_value in ("", None):
        truth = {"true": True, "on": True, "false": False, "off": False}
        return d in truth and truth[d] == bool(code_value)
    if isinstance(code_value, (int, float)):
        try:
            return float(d) == float(code_value)
        except ValueError:
            return False
    return d == str(code_value).strip().lower()


def _load_daemon(monkeypatch):
    for name in list(DAEMON_VALUE) + list(ALIASES):
        monkeypatch.delenv(name, raising=False)
    fake_pyaudio = types.ModuleType("pyaudio")
    fake_pyaudio.paInt16 = 8
    fake_pyaudio.PyAudio = object
    fake_requests = types.ModuleType("requests")
    fake_requests.exceptions = types.SimpleNamespace(
        SSLError=type("SSLError", (Exception,), {}),
        HTTPError=type("HTTPError", (Exception,), {}),
        RequestException=type("RequestException", (Exception,), {}),
    )
    monkeypatch.setitem(sys.modules, "pyaudio", fake_pyaudio)
    monkeypatch.setitem(sys.modules, "requests", fake_requests)
    spec = importlib.util.spec_from_file_location("zoe_voice_daemon_behaviour_doc", DAEMON)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def _load_path(name: str, path: Path):
    spec = importlib.util.spec_from_file_location(name, path)
    mod = importlib.util.module_from_spec(spec)
    sys.modules[name] = mod  # a dataclass resolves its annotations through sys.modules[cls.__module__]
    spec.loader.exec_module(mod)
    return mod


def test_tables_are_present_and_non_trivial():
    daemon_rows, server_rows = _tables()
    assert len(daemon_rows) >= 30 and len(server_rows) >= 10


def test_daemon_rows(monkeypatch):
    daemon_rows, _ = _tables()
    mod = _load_daemon(monkeypatch)
    source = DAEMON.read_text(encoding="utf-8")
    problems = []
    for name, default, _ in daemon_rows:
        getter = DAEMON_VALUE.get(name)
        if getter is None:
            problems.append(f"{name}: no mapping in this test (add one, or remove the row)")
            continue
        if f'"{name}"' not in source:
            problems.append(f"{name}: the daemon does not read this setting")
            continue
        value = getter(mod)
        if not _same(default, value):
            problems.append(f"{name}: page says {default!r}, code default is {value!r}")
    assert not problems, "\n".join(problems)


def test_server_rows(monkeypatch):
    _, server_rows = _tables()
    registry = _load_path("flag_registry_behaviour_doc", ZOE_DATA / "flag_registry.py")
    problems = []
    for name, default, rest in server_rows:
        where = re.search(r"`([^`]+\.py)`", rest)
        if not where or name not in (ZOE_DATA / where.group(1)).read_text(encoding="utf-8"):
            problems.append(f"{name}: the 'Where read' file does not read it")
            continue
        if registry.is_registered(name):
            value = registry.spec(name).default
        elif name == "ZOE_CONVERSATION_OPENER_ENABLED":
            # Read through a mapping (not os.environ.get), so the registry scanner does not see it: ask the reader itself.
            value = _load_path("conversation_opener_behaviour_doc",
                               ZOE_DATA / "conversation_opener.py").conversation_opener_enabled({})
        else:
            problems.append(f"{name}: not in flag_registry and no reader check here")
            continue
        if not _same(default, value):
            problems.append(f"{name}: page says {default!r}, code default is {value!r}")
    assert not problems, "\n".join(problems)
