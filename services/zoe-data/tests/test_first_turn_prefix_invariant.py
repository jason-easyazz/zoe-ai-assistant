"""LOCK: the wake KV warm and the first real turn must send the SAME system-prompt prefix.

The first voice turn regressed three times (6 s cold vs ~1.2 s warm) because something was added to the brain's
system prompt per member and the wake warm did not render it. This builds the REAL warm request
(``zoe_flue_client._kv_warm_outbound``) and the REAL first-turn request (``run_flue_brain_streaming``) through
production code and requires every system-prompt-affecting envelope line to be byte-identical, for a member, a
guest and a non-English member. A new envelope provider (python or sidecar) that is not classified below fails
until the warm renders it too. Rule: services/zoe-data/AGENTS.md "First-turn prefix lock".
"""
from __future__ import annotations

import asyncio
import json
import re
from pathlib import Path

import pytest

import zoe_flue_client as zfc

pytestmark = pytest.mark.ci_safe

SPANISH = "¿Cómo estás esta noche? Estoy muy cansado después de trabajar todo el día."
ENGLISH = "How are you going tonight?"

# Envelope lines the sidecar folds into the SYSTEM PROMPT (they decide the cached prefix): warm must equal turn.
SYSTEM_PROMPT_LINES = {"uid", "manner", "persona", "register", "nowcard", "locale"}   # locale: the household conventions line - the wake warm renders it too
# Lines the sidecar strips without touching the prompt text (transport / harness markers).
TRANSPORT_ONLY_LINES = {"replay", "spec"}

_LINE = re.compile(r"^ zoe-([a-z][a-z-]*):[^\n]*\n")   # same grammar as _TOKEN and the client


def _leading(wire: str) -> "list[tuple[str, str]]":
    out, rest = [], wire
    while True:
        m = _LINE.match(rest)
        if not m:
            return out
        out.append((m.group(1), m.group(0)))
        rest = rest[len(m.group(0)):]


def _prompt_prefix(wire: str) -> "list[tuple[str, str]]":
    """The leading envelope lines that can reach the system prompt, in wire order."""
    return [(n, ln) for n, ln in _leading(wire) if n not in TRANSPORT_ONLY_LINES]


def assert_prefix_identical(warm: str, turn: str) -> None:
    w, t = _prompt_prefix(warm), _prompt_prefix(turn)
    assert [n for n, _ in w] == [n for n, _ in t], f"warm/turn envelope lines differ: {w!r} vs {t!r}"
    assert w == t, f"warm/turn envelope bytes differ: {w!r} vs {t!r}"
    unknown = {n for n, _ in t} - SYSTEM_PROMPT_LINES
    assert not unknown, f"unclassified envelope line(s) {unknown}: add to SYSTEM_PROMPT_LINES/TRANSPORT_ONLY_LINES"


@pytest.fixture
def prod(monkeypatch):
    import manner_block

    monkeypatch.setattr(manner_block, "enabled", lambda: True)

    async def _eligible(uid, db=None):
        return uid == "zed_uid"

    monkeypatch.setattr(manner_block, "eligible", _eligible)

    async def _persona(uid):
        return "PERSONA-FOR-" + uid if uid == "zed_uid" else ""

    async def _card(uid):
        zfc._CARD_SEEN[uid] = "cardv1"
        return "cardv1"

    monkeypatch.setattr(zfc, "_CARD_SEEN", {"zed_uid": "cardv1"})
    monkeypatch.setattr(zfc, "_persona_context_block", _persona)
    monkeypatch.setattr(zfc, "_card_version", _card)
    monkeypatch.setattr(zfc, "_LAST_TURN", {})
    monkeypatch.setattr(zfc, "_SESSION_UID", {})
    monkeypatch.setenv("ZOE_SEAM_CONTINUITY_INJECT", "0")
    monkeypatch.setenv("ZOE_IDENTITY_BLOCK", "0")
    for k in ("ZOE_FLUE_WIRE", "ZOE_FLUE_STREAM_ENABLED", "ZOE_SEAM_RECALL_INJECT", "ZOE_VERIFY_ON_CHALLENGE",
              "ZOE_TRIVIA_HEDGE"):
        monkeypatch.delenv(k, raising=False)

    def turn(message, uid):
        cap = []

        async def fake_wire2(session_id, payload, **kw):
            cap.append(json.loads(payload)["body"])
            yield "ok"

        monkeypatch.setattr(zfc, "_run_turn_aggregated_wire2", fake_wire2)

        async def go():
            return [c async for c in zfc.run_flue_brain_streaming(message, "voice-panel-t-1", uid)]

        asyncio.run(go())
        return cap[0]

    return turn


def _warm(member: str) -> str:
    return asyncio.run(zfc._kv_warm_outbound(member))[0]


# (id, uid, the words of the member's PREVIOUS real turn or None for a fresh process, the words of the first turn).
# Production order is: [previous turn] -> wake warm -> first turn. The warm learns the manner (language-dependent)
# only from a previous turn of that member; with none it renders the English one, so a fresh process is only
# comparable for an English first turn.
CASES = [
    ("member_after_a_turn", "zed_uid", ENGLISH, ENGLISH),
    ("member_fresh_process", "zed_uid", None, ENGLISH),
    ("guest", "guest", None, ENGLISH),
    ("non_english_member_after_a_turn", "zed_uid", SPANISH, SPANISH),
]


@pytest.mark.parametrize("name,uid,previous,words", CASES, ids=[c[0] for c in CASES])
def test_warm_and_first_turn_share_the_system_prompt_prefix(prod, name, uid, previous, words):
    if previous is not None:
        prod(previous, uid)                       # the member's last real turn (seeds what the warm replays)
    if name.startswith("non_english"):
        assert _manner_of(prod(ENGLISH, "zed_uid")) != _manner_of(prod(SPANISH, "zed_uid")), "fixture: Spanish block differs"
        prod(previous, uid)
    warm = _warm(uid)                             # the wake warm, BEFORE the first turn, as on the panel
    turn = prod(words, uid)
    if uid == "zed_uid":
        assert {"manner", "persona", "uid"} <= {n for n, _ in _prompt_prefix(turn)}, "fixture must exercise every block"
    assert_prefix_identical(warm, turn)
    assert zfc.prefix_key(warm, "cardv1") == zfc.prefix_key(turn, "cardv1")


@pytest.fixture
def now_card_on(monkeypatch):
    """ZOE_MEMORY_NOW_CARD=on with a stored card for the member (now_card.card_for stubbed: the store is now_card's own tests')."""
    import now_card

    async def card(uid, **_k):
        return ("Now card (Wed 4 Nov).\n- Speaking with: Zed", ["user"], "") if uid == "zed_uid" else ("", [], "no_card")

    monkeypatch.setattr(now_card, "card_for", card)
    monkeypatch.setenv("ZOE_MEMORY_NOW_CARD", "on")
    return now_card


def test_warm_and_first_turn_share_the_now_card(prod, now_card_on):
    warm = _warm("zed_uid")
    turn = prod(ENGLISH, "zed_uid")
    assert "nowcard" in {n for n, _ in _prompt_prefix(turn)}, "fixture must exercise the now card"
    assert_prefix_identical(warm, turn)
    assert zfc.prefix_key(warm, "cardv1") == zfc.prefix_key(turn, "cardv1")
    assert_prefix_identical(_warm("guest"), prod(ENGLISH, "guest"))          # a guest: no card on either side


def test_negative_control_a_warm_without_the_now_card_goes_red(prod, now_card_on, monkeypatch):
    turn = prod(ENGLISH, "zed_uid")

    async def none(_uid):
        return ""

    monkeypatch.setattr(now_card_on, "warm_block", none)
    with pytest.raises(AssertionError):
        assert_prefix_identical(_warm("zed_uid"), turn)


def _manner_of(wire: str) -> str:
    return next((ln for n, ln in _leading(wire) if n == "manner"), "")


# `zoe-<name>:` tokens that are NOT prompt envelope lines (a render mark and a request header).
NOT_ENVELOPE_TOKENS = {"harness-render", "abort-on-cancel"}
_TOKEN = re.compile(r"zoe-([a-z][a-z-]*):")
SIDECAR = Path(__file__).resolve().parents[3] / "labs" / "flue-zoe-brain-2x" / "src"


def _tokens(text: str) -> "set[str]":
    return set(_TOKEN.findall(text)) - NOT_ENVELOPE_TOKENS


def test_generic_every_python_envelope_token_is_classified():
    """ANY `zoe-<name>:` literal in the client source (constant, f-string, inline, any quoting or wrapper name) must
    be classified: a new envelope line fails here until the warm renders it and it is listed in SYSTEM_PROMPT_LINES."""
    src = (Path(zfc.__file__)).read_text(encoding="utf-8")
    assert _tokens(src) == SYSTEM_PROMPT_LINES | TRANSPORT_ONLY_LINES, (
        f"unclassified envelope token(s): {_tokens(src) ^ (SYSTEM_PROMPT_LINES | TRANSPORT_ONLY_LINES)} -- if it "
        "reaches the system prompt, _kv_warm_outbound must render it for the likely speaker, then list it above")


def test_generic_every_sidecar_envelope_token_is_classified():
    """Same for the sidecar's parsers, whatever the quoting/concatenation. The directory is load-bearing: absent = red."""
    assert SIDECAR.is_dir(), "labs/flue-zoe-brain-2x/src missing: the sidecar side of the lock cannot be checked"
    found: "set[str]" = set()
    for f in SIDECAR.rglob("*.ts"):
        found |= _tokens(f.read_text(encoding="utf-8"))
    assert found == SYSTEM_PROMPT_LINES | TRANSPORT_ONLY_LINES, f"sidecar envelope tokens changed: {found}"


_FRAGMENT = re.compile(r"[\"'`]\s?zoe-[\"'`]|zoe-\$\{|\"zoe-\"\s*\+|\+\s*[\"']zoe-[\"']")


def test_no_envelope_name_is_assembled_dynamically():
    """A static scan cannot see `" zoe-" + name + ":"` / `zoe-${name}:`: forbid the fragments, so a dynamically built
    envelope line cannot hide from the token scans above (build it from a literal `zoe-<name>:` instead)."""
    texts = [Path(zfc.__file__).read_text(encoding="utf-8")]
    texts += [f.read_text(encoding="utf-8") for f in SIDECAR.rglob("*.ts")]
    assert not any(_FRAGMENT.search(t) for t in texts)
    assert _FRAGMENT.search('x = " zoe-" + name') and _FRAGMENT.search("`zoe-${name}:`")   # the guard itself works


def _applypolicies_inputs_ok(ts: str) -> bool:
    m = re.search(r"export function applyPolicies\(([^)]*)\)", ts)
    if not m:
        return False
    params = [p.split(":")[0].split("=")[0].strip().rstrip("?") for p in m.group(1).split(",") if p.strip()]
    body = ts[m.end():ts.index("\n}\n", m.end())]
    # capabilitySuffix (2026-12-05): the "about me" block is HOUSEHOLD-WIDE and fetched by the sidecar itself (never a client
    # envelope), so the wake warm - a request through the same applyPolicies - renders the very same bytes as a turn
    return (params == ["context", "userModelSuffix", "turnHarness", "capabilitySuffix"]
            and sorted(set(re.findall(r"\bwith(\w+Block)\(", body))) == ["CapabilityBlock", "LocaleBlock", "MannerBlock", "NowCardBlock", "PersonaBlock", "RegisterBlock", "UserModelBlock"])


def test_sidecar_prompt_construction_seam_is_pinned():
    """The inputs of the sidecar's system prompt are exactly (persona, manner, household locale, register, user-model suffix); a NEW
    per-member input to `applyPolicies` (a parameter or another with*Block) is not seen by the client-wire comparison,
    so it fails here until the warm provably reproduces it."""
    ts = (SIDECAR / "providers" / "capped-completions.ts").read_text(encoding="utf-8")
    assert _applypolicies_inputs_ok(ts), "applyPolicies gained/lost a per-member input: re-pin after proving the warm renders it"


def test_generic_every_wrap_provider_is_known():
    """Every ``_wrap_message_with_*`` provider in the client is a classified one."""
    wrappers = {k[len("_wrap_message_with_"):] for k in vars(zfc) if k.startswith("_wrap_message_with_")}
    assert wrappers == {"identity", "persona", "manner", "register", "locale", "now_card", "replay", "speculative_turn"}, (
        f"new message wrapper(s) {wrappers}: make _kv_warm_outbound render it, then extend this set")


def test_negative_control_turn_only_member_block_goes_red(prod, monkeypatch):
    """A per-member line added only on the turn path (what shipped three times) must fail the invariant."""
    orig = zfc._wrap_message_with_persona

    def persona_plus_flavor(message, block):
        out = orig(message, block)
        return f" zoe-flavor:{json.dumps('per-member')}\n{out}" if block else out

    monkeypatch.setattr(zfc, "_wrap_message_with_persona", persona_plus_flavor)
    turn = prod(ENGLISH, "zed_uid")
    assert "zoe-flavor" in turn
    with pytest.raises(AssertionError):
        assert_prefix_identical(_warm("zed_uid"), turn)


def test_negative_control_stale_manner_memo_goes_red(prod):
    """The warm that ignores the member's last real turn (the 2026-10-27 regression) renders English for a Spanish turn."""
    turn = prod(SPANISH, "zed_uid")
    zfc._LAST_TURN.clear()
    with pytest.raises(AssertionError):
        assert_prefix_identical(_warm("zed_uid"), turn)


def test_negative_control_the_scans_see_an_inline_unnamed_provider():
    """The scans are literal-based: an inline f-string line in a function with any name still changes the token set."""
    src = Path(zfc.__file__).read_text(encoding="utf-8") + '\nasync def _sneaky(m, v):\n    return f" zoe-flavor:{v}\\n{m}"\n'
    assert _tokens(src) == SYSTEM_PROMPT_LINES | TRANSPORT_ONLY_LINES | {"flavor"}
    ts = (SIDECAR / "providers" / "capped-completions.ts").read_text(encoding="utf-8")
    mutated = ts.replace("userModelSuffix = '',", "userModelSuffix = '', moodSuffix = '',")
    assert mutated != ts and not _applypolicies_inputs_ok(mutated)    # the seam pin itself goes red
    assert not _applypolicies_inputs_ok(ts.replace("withMannerBlock(", "withMannerBlock(withMoodBlock(x), "))


def test_negative_control_hyphenated_turn_only_line_goes_red(prod, monkeypatch):
    """A hyphenated per-member line (zoe-user-model:) must be compared too, not silently end the leading-line scan."""
    orig = zfc._wrap_message_with_persona

    def persona_plus(message, block):
        out = orig(message, block)
        return f" zoe-user-model:{json.dumps('card')}\n{out}" if block else out

    monkeypatch.setattr(zfc, "_wrap_message_with_persona", persona_plus)
    turn = prod(ENGLISH, "zed_uid")
    assert any(n == "user-model" for n, _ in _leading(turn))
    with pytest.raises(AssertionError):
        assert_prefix_identical(_warm("zed_uid"), turn)


# ── The member roster on the EXPIRED-memo path (ZOE_PREFIX_PREWARM_MEMBERS, 2026-12-05) ─────────────────────────────────────────
# The likely-speaker memo (warm_speaker) caps at 12 h; past it the wake warm renders a guest. The prefix keeper's roster then warms
# each enrolled adult on its own. This drives the keeper's REAL roster pass through the REAL warm (only the sidecar HTTP turn is faked)
# and requires every warm it sends to equal that member's real first turn, byte for byte, with no likely speaker known at all.

ROSTER_CASES = [
    ("fresh_process_english", None, ENGLISH),
    ("after_a_spanish_turn", SPANISH, SPANISH),
]


def _roster_pass(monkeypatch, members):
    import brain_prefix_keeper as k

    sent: "list[str]" = []

    async def fake_turn(session_id, state, message=""):
        sent.append(message)
        state["settled"] = True
        return "warmed", 40, 4500

    async def _members():
        return list(members)

    async def _spill():
        sent.append("<spill>")
        return True

    monkeypatch.setattr(zfc, "_kv_warm_turn", fake_turn)
    async def _eligible(_uid):
        return True

    monkeypatch.setattr(k, "roster_members", _members)
    monkeypatch.setattr(k, "_eligible", _eligible)
    monkeypatch.setattr(k, "_spill", _spill)
    monkeypatch.setenv(k.ROSTER_ENV, "1")
    import brain_slot_guard

    brain_slot_guard.reset()   # the seeding turn left the conversation 'hot'; on the panel the keeper runs once it is quiet
    k.reset()
    label = asyncio.run(k._roster_tick({"tokens": 0, "processing": False, "id_task": None}, "", zfc))
    k.reset()
    assert label.startswith("roster:")
    return sent


@pytest.mark.parametrize("name,previous,words", ROSTER_CASES, ids=[c[0] for c in ROSTER_CASES])
def test_roster_warm_on_the_expired_memo_path_equals_the_members_first_turn(prod, monkeypatch, name, previous, words):
    import time

    import warm_speaker

    warm_speaker.note("panel-t", "zed_uid", now=time.time() - 13 * 3600, sync=True)
    assert warm_speaker.get("panel-t") == "" and warm_speaker.latest() == "", "fixture: the likely-speaker memo has expired"
    if previous is not None:
        prod(previous, "zed_uid")                          # the member's last real turn, as on the panel
    sent = _roster_pass(monkeypatch, ["zed_uid"])
    member_warms = [m for m in sent if m != "<spill>" and "zed_uid" in m]
    assert member_warms, "the roster must warm the member although no speaker was noted in 12 h"
    last = max(i for i, m in enumerate(sent) if m == member_warms[-1])
    assert sent[last + 1] == "<spill>", "a member warm must be followed by the spill (llama-server saves it)"
    turn = prod(words, "zed_uid")
    for warm in member_warms:
        assert_prefix_identical(warm, turn)
    guest_final = sent[-1]
    assert_prefix_identical(guest_final, prod(ENGLISH, "guest"))   # the final occupant (no likely speaker): the guest's prefix


def test_negative_control_the_expired_memo_wake_warm_is_a_guest_and_does_not_match_the_member(prod):
    """What the roster fixes: on the expired-memo path the wake warm renders the guest envelope, which the member's turn cannot reuse."""
    turn = prod(ENGLISH, "zed_uid")
    with pytest.raises(AssertionError):
        assert_prefix_identical(_warm(""), turn)


# ── Tool-block equality ───────────────────────────────────────────────────────────────────────────────────────────────────────
# The envelope lines above decide the system prompt; the TOOL block (rendered inside the system turn, ahead of history) is decided by
# the sidecar from the session's user messages (tools/tool-groups.ts). The warm's words must disclose no group, so the warm renders
# exactly what a group-free first turn renders; with ZOE_BRAIN_VOICE_TOOLSET on, a first turn for any common voice domain renders the
# same block as the warm too. Evaluated with the sidecar's own code (node type-stripping), not a Python copy of its regexes.

_NODE_SCRIPT = r"""
const { groupActivationOrder } = await import(process.argv[1]);
const texts = JSON.parse(process.argv[2]);
console.log(JSON.stringify(texts.map((t) => groupActivationOrder([{ role: 'user', content: t, timestamp: 0 }]))));
"""


def _groups(texts, *, voice_toolset=False):
    import os
    import shutil
    import subprocess

    node = shutil.which("node") or os.path.expanduser("~/.nvm/current/bin/node")
    if not node or not os.path.exists(node):
        pytest.skip("node is not installed: the sidecar's disclosure code cannot be evaluated here")
    env = dict(os.environ, ZOE_BRAIN_VOICE_TOOLSET="true" if voice_toolset else "false")
    out = subprocess.run([node, "--experimental-strip-types", "--input-type=module", "-e", _NODE_SCRIPT,
                          str(SIDECAR / "tools" / "tool-groups.ts"), json.dumps(texts)],
                         capture_output=True, text=True, timeout=60, env=env)
    assert out.returncode == 0, out.stderr[-2000:]
    return json.loads(out.stdout.strip().splitlines()[-1])


COMMON_FIRST_TURNS = ["set a timer for ten minutes", "add milk to the shopping list", "remind me to call the plumber at five",
                      "turn off the kitchen lights", "play some jazz"]


def test_the_warm_words_disclose_no_tool_group_so_the_warm_tool_block_equals_a_plain_first_turns():
    warm, plain = _groups([zfc._KV_WARM_MESSAGE, ENGLISH])
    assert warm == [] and plain == [], (warm, plain)


def test_with_the_voice_toolset_a_common_first_turn_renders_the_warms_tool_block():
    got = _groups([zfc._KV_WARM_MESSAGE] + COMMON_FIRST_TURNS, voice_toolset=True)
    assert got[0], "the fixed voice set must be disclosed for the warm"
    assert all(g == got[0] for g in got[1:]), got


def test_negative_control_without_the_voice_toolset_a_timer_first_turn_changes_the_tool_block():
    warm, timer = _groups([zfc._KV_WARM_MESSAGE, COMMON_FIRST_TURNS[0]])
    assert warm != timer
