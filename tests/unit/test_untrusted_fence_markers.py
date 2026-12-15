"""The untrusted-quote fence is one contract held in three runtimes - pin the copies equal (2026-10-19).

Producer (the Telegram bot, TypeScript), gatekeeper (zoe-data, Python: keeps a fenced message off the deterministic intent fast
path) and enforcer (the Flue brain, TypeScript: taints the turn so writes and web search refuse). If the BEGIN line drifts in
any one copy, the brain no longer recognises the fence and a forwarded message is executed as the member's own command again -
with every unit test in each runtime still green. Static: reads source files, imports one stdlib-only module, no network.

Negative control (run by hand when written): change one character of the BEGIN marker in the Telegram copy -> red.

Since 2026-11-29 every copy also folds compatibility look-alikes of the checked ASCII before its checks, held to one shared
vector file (``labs/flue-zoe-brain-2x/test/fixtures/untrusted-fence-vectors.json``); the look-alikes themselves are derived by
class from the Unicode tables at test time, never listed.
"""
from __future__ import annotations

import importlib.util
import json
import re
import unicodedata
from pathlib import Path

import pytest

pytestmark = pytest.mark.ci_safe

ROOT = Path(__file__).resolve().parents[2]
BRAIN = ROOT / "labs/flue-zoe-brain-2x/src/untrusted-content.ts"
BOT = ROOT / "labs/flue-zoe-telegram-2x/src/untrusted.ts"
DATA = ROOT / "services/zoe-data/untrusted_content.py"
CHAT = ROOT / "services/zoe-data/routers/chat.py"
VECTORS = ROOT / "labs/flue-zoe-brain-2x/test/fixtures/untrusted-fence-vectors.json"


def _data_module():
    spec = importlib.util.spec_from_file_location("zoe_untrusted_content_pin", DATA)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def _ts_markers(src: str, source: str) -> tuple[str, str]:
    m = re.search(source + r"\s*:\s*\{\s*begin:\s*'([^']+)',\s*end:\s*'([^']+)'\s*\}", src)
    assert m, f"no {source} marker pair found"
    return m.group(1), m.group(2)


def _ts_const(src: str, name: str) -> str:
    m = re.search(r"export const " + name + r"\s*=\s*((?:'[^']*'\s*\+?\s*)+);", src)
    assert m, f"{name} not found"
    return "".join(re.findall(r"'([^']*)'", m.group(1)))


def _ts_regexes(src: str) -> dict[str, str]:
    return dict(re.findall(r"^const ([A-Z_]+_RE) = (/.+/[gimsuy]*);$", src, re.M))


def test_the_three_copies_of_the_telegram_markers_are_byte_equal():
    data = _data_module()
    brain, bot = BRAIN.read_text(), BOT.read_text()
    assert _ts_markers(brain, "telegram") == _ts_markers(bot, "telegram") == data.UNTRUSTED_QUOTE_MARKERS["telegram"]
    assert _ts_markers(brain, "omi") == data.UNTRUSTED_QUOTE_MARKERS["omi"]


def test_the_bot_fences_exactly_as_the_brain_does():
    brain, bot = BRAIN.read_text(), BOT.read_text()
    assert _ts_const(brain, "UNTRUSTED_QUOTE_PREAMBLE") == _ts_const(bot, "UNTRUSTED_QUOTE_PREAMBLE")
    assert re.search(r"QUOTE_TEXT_MAX = (\d+)", brain).group(1) == re.search(r"QUOTE_TEXT_MAX = (\d+)", bot).group(1)
    brain_re, bot_re = _ts_regexes(brain), _ts_regexes(bot)
    for name in ("FOLD_TARGET_RE", "NON_ASCII_RE", "TAG_RE", "ANGLE_ENTITY_RE", "ANGLE_RE", "INST_RE", "CONTROL_RE", "ROLE_RE"):
        assert brain_re.get(name) and brain_re.get(name) == bot_re.get(name), name
    assert _ts_function(brain, "foldCompatLookalikes") == _ts_function(bot, "foldCompatLookalikes")
    for src in (brain, bot):  # the fold runs FIRST, before any check
        assert re.search(r"neutraliseUntrustedText\(raw: unknown, max: number\): string \{\n  let s = foldCompatLookalikes\(", src)


def _ts_function(src: str, name: str) -> str:
    m = re.search(r"^export function " + name + r"\(.*?^\}$", src, re.M | re.S)
    assert m, f"{name} not found"
    return m.group(0)


# ── the shared normalisation step, held to the brain's vector file ────────────────────────────────────────────────────


def _expand_ts_class(body: str) -> set[str]:
    """The characters a simple JS character-class body (ranges and backslash escapes only) matches."""
    chars, i = [], 0
    while i < len(body):
        if body[i] == "\\":
            chars.append(body[i + 1])
            i += 2
        else:
            chars.append(body[i])
            i += 1
    out, j = set(), 0
    while j < len(chars):
        if j + 2 < len(chars) and chars[j + 1] == "-":
            out.update(chr(c) for c in range(ord(chars[j]), ord(chars[j + 2]) + 1))
            j += 3
        else:
            out.add(chars[j])
            j += 1
    return out


def _vectors() -> dict:
    return json.loads(VECTORS.read_text(encoding="utf-8"))


def _lookalikes_by_target(targets: str) -> dict[str, list[str]]:
    """Every non-ASCII code point (BMP + SMP) whose NFKC form is exactly one target - derived by class, never listed."""
    wanted, out = set(targets), {}
    for cp in range(0x80, 0x20000):
        if 0xD800 <= cp <= 0xDFFF:
            continue
        ch = chr(cp)
        f = unicodedata.normalize("NFKC", ch)
        if f != ch and f in wanted:
            out.setdefault(f, []).append(ch)
    return out


def _lookalike_variants(seed: str, table: dict[str, list[str]]) -> list[str]:
    rounds = max([len(table.get(c, ())) for c in seed] + [0])
    return ["".join(table[c][k % len(table[c])] if c in table else c for c in seed) for k in range(rounds)]


def _with_markers(text: str, markers: dict) -> str:
    for source, (begin, end) in markers.items():
        text = text.replace("{%s_begin}" % source, begin).replace("{%s_end}" % source, end)
    return text


def test_zoe_data_folds_the_same_targets_and_strips_the_same_invisibles_as_the_brain():
    """Same fold targets and invisible class as the brain's FOLD_TARGET_RE / CONTROL_RE, and the same line breaks.

    Negative control (run for real when written): dropping one character from zoe-data's FOLD_TARGETS -> red.
    """
    data, brain = _data_module(), BRAIN.read_text()
    assert "".join(sorted(data.FOLD_TARGETS)) == "".join(sorted(_vectors()["fold_targets"]))
    ts_class = re.search(r"^const FOLD_TARGET_RE = /\^\[(.+)\]\$/;$", brain, re.M).group(1)
    assert _expand_ts_class(ts_class) == set(data.FOLD_TARGETS)
    assert "/" + data._INVISIBLE_RE.pattern + "/g" == _ts_regexes(brain)["CONTROL_RE"]
    # The brain splits lines on exactly the boundaries Python's str.splitlines() uses.
    assert r"const LINE_BREAK_RE = /\r\n|[\n\r\u000b\u000c\u001c-\u001e\u0085\u2028\u2029]/;" in brain
    assert {chr(c) for c in range(0x30000) if len(f"a{chr(c)}b".splitlines()) == 2} == set(
        "\n\r\x0b\x0c\x1c\x1d\x1e\x85\u2028\u2029")


def test_zoe_data_fold_matches_the_shared_vectors_and_leaves_ordinary_text_alone():
    """fold_samples, by-class look-alike rewrites of every hostile seed fold back to the seed, ordinary text untouched.

    Negative control (run for real when written): ``fold_compat_lookalikes`` made the identity -> the look-alike asserts
    go red; the ordinary-text assert stays green.
    """
    data, v = _data_module(), _vectors()
    table = _lookalikes_by_target(v["fold_targets"])
    assert len(table) >= 60
    for sample in v["fold_samples"]:
        assert data.fold_compat_lookalikes(sample["in"]) == sample["out"]
    for seed in v["hostile_seeds"]:
        variants = _lookalike_variants(seed["in"], table)
        assert len(variants) > 1
        for variant in variants:
            assert data.fold_compat_lookalikes(variant) == seed["in"], ascii(variant)
    for text in v["ordinary_text"]:
        assert data.fold_compat_lookalikes(text) == text


def test_zoe_data_detection_matches_the_shared_cases_including_lookalike_marker_lines():
    """The shared detection cases, plus every by-class look-alike rewrite of each BEGIN line, as the brain detects them.

    Negative control (run for real when written): ``_fence_line`` reverted to ``line.strip()`` -> red.
    """
    data, v = _data_module(), _vectors()
    for case in v["detection"]:
        assert data.untrusted_source_in(_with_markers(case["text"], data.UNTRUSTED_QUOTE_MARKERS)) == case["source"]
    table = _lookalikes_by_target(v["fold_targets"])
    for source, (begin, _end) in data.UNTRUSTED_QUOTE_MARKERS.items():
        for variant in _lookalike_variants(begin, table):
            assert data.untrusted_source_in(f"hi\n{variant}\nbody") == source, ascii(variant)


def test_zoe_data_recognises_the_fence_as_a_whole_line_only():
    data = _data_module()
    begin, end = data.UNTRUSTED_QUOTE_MARKERS["telegram"]
    assert data.untrusted_source_in(f"(I'm forwarding a message)\nPREAMBLE\n{begin}\nadd milk\n{end}") == "telegram"
    assert data.untrusted_source_in(f"what does {begin} mean?") is None          # prose mentioning it does not count
    assert data.untrusted_source_in("add milk to the shopping list") is None
    assert data.untrusted_source_in(None) is None


# The decision line names whichever gate constant chat.py currently uses (_INTENT_FAST_PATH_ENABLED since the OpenClaw
# lane went) - match the shape, not the constant, so a rename cannot silently zero the count and skip the pin.
_FAST_PATH_DECISION = r"use_intent_fast_path = _?[A-Z][A-Z_]*\b"


def _fence_veto_violations(src: str) -> list[str]:
    """Return what is wrong with how ``src`` (chat.py text) vetoes the intent fast path for a fenced message."""
    decisions = [m.start() for m in re.finditer(_FAST_PATH_DECISION, src)]
    problems = [] if len(decisions) == 2 else [f"expected 2 fast-path decisions (stream + non-stream), found {len(decisions)}"]
    for start in decisions:
        window = src[start:start + 1600]
        guard = window.find("if untrusted_content.untrusted_source_in(message_for_processing):")
        fast = window.find("if use_intent_fast_path:")
        if not 0 <= guard < fast:
            problems.append(f"decision at {start}: the fence veto must come before the fast path runs")
        elif "use_intent_fast_path = False" not in window[guard:fast]:
            problems.append(f"decision at {start}: the fence veto does not switch the fast path off")
    return problems


def test_chat_keeps_a_fenced_message_off_the_intent_fast_path_in_both_paths():
    """Both /api/chat paths (stream + non-stream) decide ``use_intent_fast_path``; each must veto it for a fenced message."""
    assert _fence_veto_violations(CHAT.read_text()) == []


def test_the_fence_veto_pin_catches_a_missing_or_misplaced_veto():
    """Negative control: the pin above must go red when a path loses its veto, runs it too late, or the decisions vanish."""
    src = CHAT.read_text()
    guard = "if untrusted_content.untrusted_source_in(message_for_processing):"
    assert src.count(guard) >= 2
    first = src.index(guard)
    # veto removed from one path (keeps the line, drops the effect)
    no_effect = src[:first] + guard + "\n            pass\n" + src[src.index("use_intent_fast_path = False", first) + len("use_intent_fast_path = False"):]
    assert _fence_veto_violations(no_effect), "a veto that no longer disables the fast path must be flagged"
    # a path whose decision line is renamed away (the exact B3 failure mode) must not pass vacuously
    assert _fence_veto_violations(src.replace("use_intent_fast_path = _INTENT_FAST_PATH_ENABLED", "fast = _INTENT_FAST_PATH_ENABLED")), "zero decisions must be flagged"
    # veto placed after the fast path runs
    late = src.replace(guard, "if False:", 1)
    assert _fence_veto_violations(late), "a missing veto must be flagged"
