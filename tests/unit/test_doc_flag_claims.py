"""Living docs may not contradict ``services/zoe-data/flag_registry.py`` about a ``ZOE_*`` flag.

Extends ``tests/unit/test_roadmap_flag_claims.py`` (which pins the machine-written ``[default ZOE_X=v]`` claims in docs/ROADMAP.md
against code defaults) to the prose in every LIVING doc. Three checks, all offline, comparing docs with CODE only - what is ON in the
running processes cannot be known from the repo (``scripts/maintenance/zoe_ground_truth.sh`` reads that):

(a) every ``ZOE_X`` written in backticks is a registered flag, or a name some tracked non-markdown file mentions (a script, unit, panel
    or lab flag that belongs to another component). A name found NOWHERE in code is a retired, renamed or never-built flag.
(b) a default stated next to a flag ("default off", "off by default", "default `shadow`", "unset = off") agrees with the registry.
    Only bool / str flags are compared: an int/float/list "default off" can mean "0", "empty" or "disabled" and is not decidable.
(c) "not yet registered" / "not registered" beside a flag that IS registered.

Scope. Living docs = docs/ROADMAP.md, PLANS.md, CANONICAL.md, docs/knowledge (not operator-skills), docs/architecture and every
AGENTS.md. EXEMPT by path: docs/research, docs/adr, docs/reviews, docs/post-mortems (dated or point-in-time records: they describe a
moment and are meant to go stale), docs/knowledge/operator-skills (retirement archive), and any file whose name carries a
date (``-YYYY-MM``): dated reviews, handoffs and run records. Exemption is by path so it cannot be argued per claim.

Ambiguous existing violations are pinned in BASELINE_* below as a ratchet: a NEW violation fails, and a listed one that stops being a
violation fails until it is removed from the list. See docs/knowledge/doc-truth-checks.md.
"""
from __future__ import annotations

import importlib.util
from collections import Counter
import re
import subprocess
import sys
from pathlib import Path

import pytest

pytestmark = pytest.mark.ci_safe

_REPO = Path(__file__).resolve().parents[2]
_SELF = "tests/unit/test_doc_flag_claims.py"

_spec = importlib.util.spec_from_file_location("zoe_flag_registry_docs", _REPO / "services" / "zoe-data" / "flag_registry.py")
_reg = importlib.util.module_from_spec(_spec)
sys.modules["zoe_flag_registry_docs"] = _reg
_spec.loader.exec_module(_reg)

# -- scope -------------------------------------------------------------------------------------------------------------------

LIVING_DIRS = ("docs/knowledge", "docs/architecture")
LIVING_FILES = ("docs/ROADMAP.md", "docs/PLANS.md", "docs/CANONICAL.md")
EXEMPT_PREFIXES = ("docs/knowledge/operator-skills/",)
DATED_NAME = re.compile(r"\d{4}-\d{2}")  # 2026-10, 2026-10-09 ... anywhere in the file name


def living_docs(repo: Path = _REPO) -> list[str]:
    out = subprocess.run(["git", "-C", str(repo), "ls-files", "*.md"], capture_output=True, text=True, check=True).stdout.split()
    keep = []
    for rel in out:
        if rel.startswith(EXEMPT_PREFIXES) or DATED_NAME.search(Path(rel).name):
            continue
        if rel in LIVING_FILES or rel.endswith("AGENTS.md") or rel.startswith(tuple(d + "/" for d in LIVING_DIRS)):
            keep.append(rel)
    return sorted(keep)


def code_flag_names(repo: Path = _REPO) -> set[str]:
    """Every ZOE_* name in a tracked non-markdown file (scripts, units, panel, labs, tests): the flags of other components."""
    out = subprocess.run(
        ["git", "-C", str(repo), "grep", "-hoE", "ZOE_[A-Z0-9_]+", "--", ".", ":!*.md", f":!{_SELF}"],
        capture_output=True, text=True, check=False,
    ).stdout
    return set(out.split())


# -- the claim extractor ----------------------------------------------------------------------------------------------------------

FLAG = re.compile(r"`(ZOE_[A-Z0-9_]+)`")
_GROUP_SEP = re.compile(r"^\s*(?:/|,|\+|and|or|&)?\s*$")
_ON = r"(?:on|enabled|true)"
_OFF = r"(?:off|disabled|false)"
_MODE = r"`?(shadow|enforce|active)`?"
DEFAULT_CLAIMS = [
    (re.compile(rf"\bdefault(?:s)?(?:\s+is|\s*[:=])?\s+`?{_OFF}\b`?", re.I), "off"),
    (re.compile(rf"\b{_OFF}\s+by\s+default", re.I), "off"),
    (re.compile(r"\bunset\s*(?:=|->|→|means|is)\s*`?off\b", re.I), "off"),
    (re.compile(rf"\bdefault(?:s)?(?:\s+is|\s*[:=])?\s+`?{_ON}\b`?", re.I), "on"),
    (re.compile(rf"\b{_ON}\s+by\s+default", re.I), "on"),
    (re.compile(rf"\bdefault(?:s)?(?:\s+is|\s*[:=])?\s+{_MODE}", re.I), None),  # value in group 1
    (re.compile(rf"\b{_MODE}\s+by\s+default", re.I), None),
]
NOT_REGISTERED = re.compile(r"\bnot\s+(?:yet\s+)?(?:in the flag registry|registered)\b", re.I)


def _sentences(line: str) -> list[tuple[int, str]]:
    """(offset, text) pieces of a line, split where a sentence or clause list ends. Backticked spans are not split."""
    pieces, start, in_tick = [], 0, False
    for i, ch in enumerate(line):
        if ch == "`":
            in_tick = not in_tick
        if not in_tick and (line.startswith(". ", i) or ch in ";|"):
            pieces.append((start, line[start:i]))
            start = i + 1
    pieces.append((start, line[start:]))
    return pieces


def _groups(sentence: str) -> list[tuple[list[str], str]]:
    """Flags of a sentence grouped when only a separator sits between them, each with the text that follows the group."""
    marks = list(FLAG.finditer(sentence))
    out, i = [], 0
    while i < len(marks):
        names = [marks[i].group(1)]
        j = i
        while j + 1 < len(marks) and _GROUP_SEP.match(sentence[marks[j].end():marks[j + 1].start()]):
            j += 1
            names.append(marks[j].group(1))
        end = marks[j + 1].start() if j + 1 < len(marks) else len(sentence)
        out.append((names, sentence[marks[j].end():end][:90]))
        i = j + 1
    return out


def default_claims(sentence_tail: str) -> set[str]:
    found = set()
    for rx, fixed in DEFAULT_CLAIMS:
        for m in rx.finditer(sentence_tail):
            found.add(fixed or m.group(1).lower())
    return found


def _norm_default(spec) -> str | None:
    """The registry default as a claim word, or None when it is not decidable from prose."""
    if spec.type == "bool":
        return "on" if spec.default else "off"
    if spec.type == "str":
        d = str(spec.default).strip().lower()
        if d == "":
            return None  # a str flag registered with an empty default: the reader decides what unset means (many read unset as ON)
        return "off" if d in ("", "off", "0", "false", "no") else ("on" if d in ("on", "1", "true", "yes") else d)
    return None


def check_text(rel: str, text: str, flags: dict, code_names: set[str]) -> list[tuple[str, str, str]]:
    """Problems as (file, flag, kind), ONE PER OCCURRENCE (a second sentence making an already-baselined claim is a new problem).
    kind: unknown | default | registered."""
    out = []

    def add(flag, kind):
        out.append((rel, flag, kind))

    in_fence = False
    for line in text.splitlines():
        if line.lstrip().startswith("```"):
            in_fence = not in_fence
            continue
        if in_fence:
            continue
        for _, sent in _sentences(line):
            for name in FLAG.findall(sent):
                if name not in flags and name not in code_names:
                    add(name, "unknown")
            groups = _groups(sent)
            for names, tail in groups:
                claims = default_claims(tail)
                for name in names:
                    spec = flags.get(name)
                    if spec is None:
                        continue
                    want = _norm_default(spec)
                    if want is not None and any(c != want for c in claims):  # each claim on its own: a right one must not mask a wrong one
                        add(name, "default")
            m = NOT_REGISTERED.search(sent)
            if m:
                before = [f for f in FLAG.finditer(sent) if f.end() <= m.start()]
                after = [f for f in FLAG.finditer(sent) if f.start() >= m.end()]
                target = before[-1] if before else (after[0] if after else None)
                near = target is not None and (m.start() - target.end() <= 60 if target in before else target.start() - m.end() <= 60)
                if near and target.group(1) in flags:
                    add(target.group(1), "registered")
    return out


# -- the ratchet -------------------------------------------------------------------------------------------------------------------
# (file, flag, kind) -> why it stays. Every entry is a claim a person should look at, not one the check should be taught to ignore.

PLANNED = "named by a design doc for a flag that has not been built (or whose name changed)"
HISTORY = "retired or deleted flag named as history"
OFFREPO = "read by an off-repo or panel-side script, not in this tree"

BASELINE: dict[tuple[str, str, str], str] = {
    ("docs/PLANS.md", "ZOE_CREDENTIAL_BROKER", "unknown"): PLANNED,
    ("docs/PLANS.md", "ZOE_MULTICA_TRIAGE_JUDGE", "unknown"): HISTORY,
    ("docs/architecture/b1-speculative-turn-start.md", "ZOE_MOONSHINE_OPTIONS", "unknown"): PLANNED,
    ("docs/architecture/beat-the-bar-2026-program.md", "ZOE_AMBIENT_OMI_ENABLED", "unknown"): PLANNED,
    ("docs/architecture/communication-preferences.md", "ZOE_CHANGE_NOTICE_MEMBERS", "unknown"): PLANNED,
    ("docs/architecture/communication-preferences.md", "ZOE_CHANGE_NOTICE_STRUGGLE", "unknown"): PLANNED,
    ("docs/architecture/communication-preferences.md", "ZOE_COMM_PREFS", "unknown"): PLANNED,
    ("docs/architecture/communication-preferences.md", "ZOE_NOTIFY_APPRISE", "unknown"): PLANNED,
    ("docs/architecture/communication-preferences.md", "ZOE_TELEGRAM_CALLBACKS", "unknown"): PLANNED,
    ("docs/architecture/identity-presence-engine.md", "ZOE_IDENTITY_EXPLAIN", "unknown"): PLANNED,
    ("docs/architecture/identity-presence-engine.md", "ZOE_IDENTITY_STEPUP_WINDOW_S", "unknown"): PLANNED,
    ("docs/architecture/identity-presence-engine.md", "ZOE_PEOPLE_LAYERS", "unknown"): PLANNED,
    ("docs/architecture/identity-presence-engine.md", "ZOE_PRESENCE_SOURCES", "unknown"): PLANNED,
    ("docs/architecture/identity-presence-engine.md", "ZOE_SECURITY_SETTINGS", "unknown"): PLANNED,
    ("docs/architecture/identity-presence-engine.md", "ZOE_VISITOR_VOICES", "unknown"): PLANNED,
    ("docs/architecture/memories-space.md", "ZOE_OMI_CANDIDATE_RETENTION_DAYS", "unknown"): PLANNED,
    ("docs/architecture/memories-space.md", "ZOE_OMI_REVIEW_UNTAGGED", "unknown"): PLANNED,
    ("docs/architecture/memories-space.md", "ZOE_OMI_TAG_WINDOW_S", "unknown"): PLANNED,
    ("docs/architecture/multica-retirement-gates.md", "ZOE_MULTICA_AUTOPILOTS", "unknown"): PLANNED,
    ("docs/architecture/omi-integration-plan.md", "ZOE_AMBIENT_OMI_ATTRIBUTE", "unknown"): PLANNED,
    ("docs/architecture/omi-integration-plan.md", "ZOE_AMBIENT_OMI_ENABLED", "unknown"): PLANNED,
    ("docs/architecture/omi-integration-plan.md", "ZOE_AMBIENT_OMI_MAX_MIN_PER_DAY", "unknown"): PLANNED,
    ("docs/architecture/panel-identity-plan.md", "ZOE_IDENTITY_DECAY_HALFLIFE_S", "unknown"): PLANNED,
    ("docs/architecture/panel-identity-plan.md", "ZOE_PRESENCE_SOURCES", "unknown"): PLANNED,
    ("docs/architecture/samantha-evolution-packets.md", "ZOE_CROSS_SURFACE_THREAD", "unknown"): PLANNED,
    ("docs/architecture/samantha-evolution-packets.md", "ZOE_SPEAKER_ID_SHADOW", "unknown"): PLANNED,
    ("docs/architecture/samantha-evolution-packets.md", "ZOE_TG_VOICE_NOTES", "unknown"): PLANNED,
    ("docs/architecture/samantha-evolution-plan.md", "ZOE_CROSS_SURFACE_THREAD", "unknown"): PLANNED,
    ("docs/architecture/samantha-evolution-plan.md", "ZOE_PROSODY_EMOTION", "unknown"): PLANNED,
    ("docs/architecture/zoe-abilities.md", "ZOE_ABILITY_CALENDAR_EXT", "unknown"): PLANNED,
    ("docs/architecture/zoe-abilities.md", "ZOE_ABILITY_CHAT_WATCH", "unknown"): PLANNED,
    ("docs/architecture/zoe-abilities.md", "ZOE_ABILITY_SMS", "unknown"): PLANNED,
    ("docs/architecture/zoe-abilities.md", "ZOE_ABILITY_TELEGRAM_WATCH", "unknown"): PLANNED,
    ("docs/architecture/zoe-abilities.md", "ZOE_ABILITY_WHATSAPP", "unknown"): PLANNED,
    ("docs/architecture/zoe-abilities.md", "ZOE_APPROVALS", "unknown"): PLANNED,
    ("docs/architecture/zoe-abilities.md", "ZOE_CHANNELS", "unknown"): PLANNED,
    ("docs/architecture/zoe-abilities.md", "ZOE_CHANNEL_SMS", "unknown"): PLANNED,
    ("docs/architecture/zoe-abilities.md", "ZOE_CHANNEL_WHATSAPP", "unknown"): PLANNED,
    ("docs/architecture/zoe-abilities.md", "ZOE_CONNECTED_ACCOUNTS_UI", "unknown"): PLANNED,
    ("docs/architecture/zoe-abilities.md", "ZOE_EMAIL", "unknown"): PLANNED,
    ("docs/architecture/zoe-abilities.md", "ZOE_ERRANDS", "unknown"): PLANNED,
    ("docs/architecture/zoe-os-clean-house.md", "ZOE_OS_AUTHORITY_VERBS", "unknown"): PLANNED,
    ("docs/architecture/zoe-os-implementation-map.md", "ZOE_OS_AUTHORITY_VERBS", "unknown"): PLANNED,
    ("docs/architecture/zoe-os-implementation-map.md", "ZOE_OS_KERNEL_DB", "unknown"): PLANNED,
    ("docs/architecture/zoe-os-implementation-map.md", "ZOE_OS_LIST_ADD_AUTHORITY", "unknown"): PLANNED,
    ("docs/knowledge/chroma-1-5-migration.md", "ZOE_PALACE_PY", "unknown"): OFFREPO,
    ("docs/knowledge/index.md", "ZOE_VOICE_CLAUSE_FIRST_PROMPT", "unknown"): HISTORY,
    ("docs/knowledge/moonshine-0-1-5-upgrade.md", "ZOE_MOONSHINE_OPTIONS", "unknown"): PLANNED,
    ("docs/knowledge/open-problems.md", "ZOE_HARNESS_BASE_URL", "unknown"): PLANNED,
    ("docs/knowledge/open-problems.md", "ZOE_HARNESS_POSTGRES_URL", "unknown"): PLANNED,
    ("docs/knowledge/open-problems.md", "ZOE_MULTICA_TRIAGE_JUDGE", "unknown"): HISTORY,
    ("docs/knowledge/voice-feel-switch-on.md", "ZOE_ACK_CACHED", "unknown"): PLANNED,
    ("docs/knowledge/voice-feel-switch-on.md", "ZOE_ACK_CHAT", "unknown"): PLANNED,
    ("docs/knowledge/voice-feel-switch-on.md", "ZOE_KOKORO_STYLE_PIN", "unknown"): PLANNED,
    ("docs/knowledge/voice-feel-switch-on.md", "ZOE_KOKORO_STYLE_PIN_LEN", "unknown"): PLANNED,
}


# Occurrences per baselined key when it is not 1 (the same claim made in more than one sentence of one file).
BASELINE_EXTRA_COUNTS: dict[tuple[str, str, str], int] = {
    ("docs/architecture/memories-space.md", "ZOE_OMI_TAG_WINDOW_S", "unknown"): 2,
    ("docs/architecture/memories-space.md", "ZOE_OMI_CANDIDATE_RETENTION_DAYS", "unknown"): 2,
    ("docs/architecture/zoe-os-implementation-map.md", "ZOE_OS_KERNEL_DB", "unknown"): 2,
    ("docs/knowledge/moonshine-0-1-5-upgrade.md", "ZOE_MOONSHINE_OPTIONS", "unknown"): 2,
}


def _load_baseline_counts() -> Counter:
    return Counter({k: BASELINE_EXTRA_COUNTS.get(k, 1) for k in BASELINE})


def _current(repo: Path = _REPO) -> list[tuple[str, str, str]]:
    flags = _reg.FLAGS
    names = code_flag_names(repo)
    found = []
    for rel in living_docs(repo):
        found += check_text(rel, (repo / rel).read_text(errors="replace"), flags, names)
    return found


@pytest.fixture(scope="module")
def current():
    return _current()


def test_the_scope_is_what_the_docstring_says():
    docs = living_docs()
    assert "docs/ROADMAP.md" in docs and "docs/knowledge/index.md" in docs and "AGENTS.md" in docs
    assert any(d.startswith("docs/architecture/") for d in docs)
    assert not any(d.startswith(("docs/research/", "docs/adr/", "docs/knowledge/operator-skills/")) for d in docs)
    assert not any(DATED_NAME.search(Path(d).name) for d in docs)
    assert len(docs) > 150, "the scope collapsed - the check would be vacuous"


def test_baseline_is_counted():
    """Shape of the baseline only. The ratchet itself is per key (test_no_new_doc_flag_violations...): there is deliberately no total ceiling,
because a total lets a new claim take the place of a fixed one."""
    assert set(BASELINE_EXTRA_COUNTS) <= set(BASELINE) and all(v > 1 for v in BASELINE_EXTRA_COUNTS.values())
    assert all(r in (PLANNED, HISTORY, OFFREPO) for r in BASELINE.values())


def ratchet(cur: Counter, base: Counter) -> tuple[list, list]:
    """(new, fixed) by OCCURRENCE: a key seen more often than baselined is new; seen less often is stale."""
    new = sorted(k for k in cur if cur[k] > base[k])
    fixed = sorted(k for k in base if cur[k] < base[k])
    return new, fixed


def test_no_new_doc_flag_violations_and_no_stale_baseline(current):
    new, fixed = ratchet(Counter(current), _load_baseline_counts())
    msg = []
    if new:
        msg.append("NEW doc/flag problems - more occurrences than baselined, or a key not in the baseline (fix the doc, or add to BASELINE with a reason):\n  " + "\n  ".join(map(str, new)))
    if fixed:
        msg.append("FIXED but still in BASELINE - lower the baseline (delete the entry, or reduce its BASELINE_EXTRA_COUNTS count):\n  " + "\n  ".join(map(str, fixed)))
    assert not msg, "\n".join(msg)


# -- negative controls: each check must be able to go red --------------------------------------------------------------------------

_FLAGS = {
    "ZOE_OFFISH": _reg.FlagSpec("ZOE_OFFISH", "bool", False),
    "ZOE_ONISH": _reg.FlagSpec("ZOE_ONISH", "bool", True),
    "ZOE_MODEY": _reg.FlagSpec("ZOE_MODEY", "str", "shadow", allowed=("off", "shadow", "enforce")),
    "ZOE_EMPTYSTR": _reg.FlagSpec("ZOE_EMPTYSTR", "str", ""),
    "ZOE_COUNT": _reg.FlagSpec("ZOE_COUNT", "int", 5),
}


def _p(text, names=frozenset()):
    return check_text("docs/x.md", text, _FLAGS, set(names))


def test_control_a_unknown_name_is_caught_and_a_code_name_is_not():
    assert _p("Set `ZOE_NOPE_XYZ` to on.") == [("docs/x.md", "ZOE_NOPE_XYZ", "unknown")]
    assert _p("Set `ZOE_NOPE_XYZ` to on.", {"ZOE_NOPE_XYZ"}) == []
    assert _p("Set `ZOE_OFFISH` to on.") == []


def test_control_b_wrong_defaults_are_caught():
    assert _p("`ZOE_OFFISH` (default on) does it.") == [("docs/x.md", "ZOE_OFFISH", "default")]
    assert _p("`ZOE_ONISH` is off by default.") == [("docs/x.md", "ZOE_ONISH", "default")]
    assert _p("`ZOE_MODEY` default `enforce`.") == [("docs/x.md", "ZOE_MODEY", "default")]
    assert _p("flag `ZOE_OFFISH` / `ZOE_ONISH` default OFF") == [("docs/x.md", "ZOE_ONISH", "default")]
    assert _p("`ZOE_EMPTYSTR` default on") == [], "a str flag with an empty registered default is not compared"


def test_control_b_right_defaults_pass():
    assert _p("`ZOE_OFFISH` (default off) and `ZOE_ONISH` is on by default.") == []
    assert _p("`ZOE_MODEY` default `shadow`; `ZOE_OFFISH` unset = off.") == []
    assert _p("`ZOE_COUNT` default off") == [], "an int flag's 'off' is not decidable and is not compared"


def test_control_b_a_claim_after_the_next_flag_does_not_bleed_back():
    assert _p("`ZOE_ONISH` and the rest, then `ZOE_OFFISH` default off.") == []


def test_control_c_not_registered_beside_a_registered_flag_is_caught():
    assert _p("`ZOE_ONISH` is not yet registered.") == [("docs/x.md", "ZOE_ONISH", "registered")]
    assert _p("`ZOE_NOPE_XYZ` is not registered.", {"ZOE_NOPE_XYZ"}) == []
    far = "`ZOE_ONISH` gates a thing that checks the account and the household and the person, and that is not registered yet"
    assert _p(far.replace("yet", "")) == [] and _p("`ZOE_ONISH`, not registered") != []


def test_fenced_code_is_not_prose():
    assert _p("```\n`ZOE_NOPE_XYZ` default on\n```") == []


def test_control_a_right_claim_does_not_mask_a_wrong_one():
    assert _p("`ZOE_OFFISH` default off, but default on elsewhere.") == [("docs/x.md", "ZOE_OFFISH", "default")]
    assert _p("`ZOE_OFFISH` default off, also off by default.") == []


def test_control_a_second_occurrence_of_a_baselined_claim_fails():
    key = ("docs/x.md", "ZOE_NOPE_XYZ", "unknown")
    two = Counter(_p("`ZOE_NOPE_XYZ` is here.\nAnd again `ZOE_NOPE_XYZ` there."))
    assert two[key] == 2
    assert ratchet(two, Counter({key: 1})) == ([key], [])
    assert ratchet(two, Counter({key: 2})) == ([], [])
    assert ratchet(Counter({key: 1}), Counter({key: 2})) == ([], [key]), "a fixed occurrence must be removed from the baseline"


def test_control_ratchet_extra_occurrence_new_key_and_swap_all_fail():
    a, b = ("d.md", "ZOE_A", "unknown"), ("d.md", "ZOE_B", "unknown")
    base = Counter({a: 1})
    assert ratchet(Counter({a: 1}), base) == ([], [])
    assert ratchet(Counter({a: 2}), base) == ([a], []), "one extra occurrence of a baselined claim"
    assert ratchet(Counter({a: 1, b: 1}), base) == ([b], []), "a key not in the baseline"
    swap_new, swap_fixed = ratchet(Counter({b: 1}), base)  # same total, a fixed and b added
    assert swap_new == [b] and swap_fixed == [a]
