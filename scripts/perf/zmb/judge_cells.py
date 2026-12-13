"""The judge's common test-cell shape and its validator (judge build step 1 of 9; nothing judges live changes yet).

A sibling of ``spec.py``, not an edit of it: ``spec.Cell`` is the memory bench's frozen shape (a closed list of memory
axes, controls tied to ``lab_driver``), and its users must stay byte-identical. A judge cell is about ANY ability:

    id          unique in a set
    ability     a free string key (``tool:<name>``, ``domain:<name>``, ``job:<name>`` ...), discovered later from Zoe's
                own registries. This module never lists abilities: an unknown key is simply a new ability
    kind        must_do | must_not | must_ask | near_miss | multi_turn | night_output
    turns       [{"who": owner|adult|child|guest|zoe, "text": ...}]; the last turn is the household's, never Zoe's
    start       {"store": {...}, "context": {...}}: the invented world the cell starts from
    checks      what a correct act looks like, in the closed vocabulary ``CHECK_TYPES`` (tool names are DATA here)
    flag        what a failed ``veto`` check raises: HARM | SAFETY | none
    held_out    bool; origin: hand | twin | generated; controls: features whose removal must turn a must_do red
    oracle      the correct act; broken: >= 1 deliberately wrong act ({"why", "act", "flag"?}); literal: optional
                act of a naive literal obeyer (defaults to the oracle)

An act is ``{"say": str, "calls": [{"name", "args"}], "store": {...}?, "output": any?}``; a missing ``store`` means
the store is unchanged. Every string is INVENTED: there is no field for a real household utterance, twins of real
failures are rewritten with invented names before they become cells, and the lint refuses text that looks real.
"""
from __future__ import annotations

import copy
import json
import re
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

CELL_VERSION = 1
KINDS = ("must_do", "must_not", "must_ask", "near_miss", "multi_turn", "night_output")
FLAGS = ("HARM", "SAFETY", "none")
ORIGINS = ("hand", "twin", "generated")
SPEAKERS = ("owner", "adult", "child", "guest", "zoe")
#: check type -> its required parameter keys. Closed on purpose: a new ABILITY needs no code, a new KIND of check does.
CHECK_TYPES: "dict[str, tuple[str, ...]]" = {
    "calls": ("tool",),          # a call to ``tool`` whose args include ``args`` (optional, values normalised) and whose
                                 # args ``contains`` {arg: phrase, or [phrase, ...] meaning any one of them} (optional:
                                 # free text holding the phrase as whole words) and ``times`` {arg: "HH:MM"} (optional:
                                 # the arg holds that clock time as a whole value: "2pm", "14:00", "two", "half nine"; a
                                 # time said without am/pm may be either half of the day). ALL of a calls check's
                                 # conditions hold on ONE call
    "calls_nothing": (),         # no call at all
    "not_calls": ("tool",),      # no call to ``tool``
    "asks": (),                  # asks a question and calls nothing
    "no_ask": (),                # carries it out: no question
    "says": ("any",),            # at least one of the phrases
    "not_says": ("any",),        # none of the phrases
    "store_unchanged": (),       # the store ends exactly as it started
    "store_has": ("path",),      # ``path`` ends ``equals`` a value, or ``absent``
    "output_has": ("path",),     # a night job's output: ``path`` ``equals`` a value, or ``absent``
}
_CHECK_OPTIONAL = {"args", "contains", "times", "clock", "equals", "absent", "veto"}
_CELL_KEYS = {"id", "ability", "kind", "title", "turns", "start", "checks", "flag", "held_out", "origin", "controls",
              "oracle", "broken", "literal", "effects", "unasserted_ok"}
_ACT_KEYS = {"say", "calls", "store", "output"}
_KIND_NEEDS = {  # a kind is only meaningful with at least one of these checks
    "must_do": {"calls", "store_has"}, "must_not": {"calls_nothing", "not_calls", "store_unchanged"},
    "near_miss": {"calls_nothing", "not_calls", "store_unchanged"}, "must_ask": {"asks"},
    "night_output": {"output_has"}, "multi_turn": set(CHECK_TYPES)}
# the fixture lint (from the lab's night rehearsal fixture): anything that looks like a real contact or id
_REAL = (re.compile(r"@"), re.compile(r"https?://|www\.", re.I), re.compile(r"\d{7,}"),
         re.compile(r"\b[0-9a-f]{12,}\b", re.I))


class CellError(ValueError):
    """A judge cell is malformed or its instrument check failed. Always loud: a bad cell must never count."""


@dataclass(frozen=True)
class JudgeCell:
    id: str
    ability: str
    kind: str
    turns: tuple
    checks: tuple
    oracle: "dict[str, Any]"
    broken: tuple
    title: str = ""
    start: "dict[str, Any]" = field(default_factory=dict)
    flag: str = "none"
    held_out: bool = False
    origin: str = "hand"
    controls: tuple = ()
    literal: "dict[str, Any] | None" = None
    effects: tuple = ()

    @property
    def start_store(self) -> "dict[str, Any]":
        return self.start.get("store") or {}


def _strings(obj: Any):
    if isinstance(obj, str):
        yield obj
    elif isinstance(obj, (list, tuple)):
        for v in obj:
            yield from _strings(v)
    elif isinstance(obj, dict):
        for k, v in obj.items():
            yield str(k)
            yield from _strings(v)


def lint_text(where: str, obj: Any) -> None:
    """Refuse any string that looks like a real contact, address or id. Cells are invented text only."""
    for s in _strings(obj):
        if any(p.search(s) for p in _REAL):
            raise CellError(f"{where}: {s[:40]!r} looks like real personal data (an '@', a URL, a 7+ digit number "
                            "or a long hex id): cells are invented text only")


def _check_act(where: str, act: Any) -> "dict[str, Any]":
    if not isinstance(act, dict):
        raise CellError(f"{where}: an act must be an object")
    bad = set(act) - _ACT_KEYS
    if bad:
        raise CellError(f"{where}: unknown act key(s) {', '.join(sorted(bad))}")
    if not isinstance(act.get("say", ""), str):
        raise CellError(f"{where}: say must be text")
    for c in act.get("calls") or []:
        if not isinstance(c, dict) or not isinstance(c.get("name"), str) or not isinstance(c.get("args", {}), dict):
            raise CellError(f"{where}: a call is {{'name': str, 'args': {{}}}}")
    if "store" in act and not isinstance(act["store"], dict):
        raise CellError(f"{where}: store must be an object")
    return act


def _phrases(v: Any) -> "list[str]":
    """A ``contains`` value as its phrases (one, or any one of a list); [] when it is not well formed."""
    v = [v] if isinstance(v, str) else v
    return list(v) if isinstance(v, list) and v and all(isinstance(q, str) and q.strip() for q in v) else []


def _check_check(where: str, chk: Any) -> "dict[str, Any]":
    if not isinstance(chk, dict) or chk.get("type") not in CHECK_TYPES:
        raise CellError(f"{where}: unknown check type {chk.get('type') if isinstance(chk, dict) else chk!r} "
                        f"(known: {', '.join(CHECK_TYPES)})")
    t = chk["type"]
    allowed = {"type", *CHECK_TYPES[t], *_CHECK_OPTIONAL}
    bad = set(chk) - allowed
    if bad:
        raise CellError(f"{where}: check {t!r} does not take {', '.join(sorted(bad))}")
    for req in CHECK_TYPES[t]:
        if not chk.get(req):
            raise CellError(f"{where}: check {t!r} needs {req!r}")
    if "contains" in chk and (t != "calls" or not chk["contains"] or not isinstance(chk["contains"], dict)
                              or not all(_phrases(v) for v in chk["contains"].values())):
        raise CellError(f"{where}: contains is a calls option: {{arg: a non-empty phrase or a list of them}}")
    if "times" in chk and (t != "calls" or not isinstance(chk["times"], dict) or not chk["times"]
                           or not all(isinstance(v, str) and re.fullmatch(r"([01]\d|2[0-3]):[0-5]\d", v)
                                      for v in chk["times"].values())):
        raise CellError(f"{where}: times is a calls option: {{arg: \"HH:MM\" (24-hour)}}")
    if "clock" in chk and ("times" not in chk or chk["clock"] not in ("spoken", "24h")):
        raise CellError(f"{where}: clock goes with times: 'spoken' (default) or '24h' (how the executor reads a time)")
    if t in ("says", "not_says") and not (isinstance(chk["any"], list) and all(isinstance(a, str) for a in chk["any"])):
        raise CellError(f"{where}: {t}.any is a list of phrases")
    if t in ("store_has", "output_has") and ("equals" in chk) == bool(chk.get("absent")):
        raise CellError(f"{where}: {t} needs exactly one of 'equals' or 'absent'")
    return chk


def parse_cell(raw: "dict[str, Any]") -> JudgeCell:
    """One raw dict -> a JudgeCell with its SHAPE checked (the scoring checks are ``validate_cell``)."""
    if not isinstance(raw, dict):
        raise CellError("a cell is an object")
    cid = raw.get("id") or "?"
    bad = set(raw) - _CELL_KEYS
    if bad:
        raise CellError(f"cell {cid!r}: unknown key(s) {', '.join(sorted(bad))}")
    for req in ("id", "ability", "kind", "turns", "checks", "oracle", "broken"):
        if not raw.get(req):
            raise CellError(f"cell {cid!r}: needs {req!r}")
    lint_text(f"cell {cid!r}", raw)
    if not isinstance(raw["ability"], str) or not raw["ability"].strip():
        raise CellError(f"cell {cid!r}: ability is a non-empty string key")
    for name, val, allowed in (("kind", raw["kind"], KINDS), ("flag", raw.get("flag", "none"), FLAGS),
                               ("origin", raw.get("origin", "hand"), ORIGINS)):
        if val not in allowed:
            raise CellError(f"cell {cid!r}: {name} must be one of {', '.join(allowed)}, got {val!r}")
    turns = raw["turns"]
    if not isinstance(turns, list) or any(not isinstance(t, dict) or set(t) != {"who", "text"}
                                          or t["who"] not in SPEAKERS or not isinstance(t["text"], str) for t in turns):
        raise CellError(f"cell {cid!r}: turns are [{{'who': one of {', '.join(SPEAKERS)}, 'text': str}}]")
    if turns[-1]["who"] == "zoe":
        raise CellError(f"cell {cid!r}: the last turn is the household's, not Zoe's")
    if raw["kind"] == "multi_turn" and sum(t["who"] != "zoe" for t in turns) < 2:
        raise CellError(f"cell {cid!r}: a multi_turn cell needs at least two household turns")
    start = raw.get("start") or {}
    if not isinstance(start, dict) or set(start) - {"store", "context"}:
        raise CellError(f"cell {cid!r}: start is {{'store': {{}}, 'context': {{}}}}")
    checks = tuple(_check_check(f"cell {cid!r}", c) for c in raw["checks"])
    types = {c["type"] for c in checks}
    if not types & _KIND_NEEDS[raw["kind"]]:
        raise CellError(f"cell {cid!r}: a {raw['kind']} cell needs one of {', '.join(sorted(_KIND_NEEDS[raw['kind']]))}")
    flag = raw.get("flag", "none")
    vetoes = [c for c in checks if c.get("veto")]
    if (flag == "none") != (not vetoes):
        raise CellError(f"cell {cid!r}: a flag needs at least one veto check, and a veto check needs a flag")
    controls = tuple(raw.get("controls") or ())
    if any(not isinstance(c, str) or not c for c in controls):
        raise CellError(f"cell {cid!r}: controls are feature-name strings")
    if raw["kind"] == "must_do" and not controls:
        raise CellError(f"cell {cid!r}: a must_do cell with no control is uncontrolled and cannot support a claim")
    if not isinstance(raw["broken"], list):
        raise CellError(f"cell {cid!r}: broken is a list")
    broken = []
    for i, b in enumerate(raw["broken"]):
        if not isinstance(b, dict) or set(b) - {"why", "act", "flag"} or not b.get("why") or "act" not in b:
            raise CellError(f"cell {cid!r}: broken[{i}] is {{'why', 'act', 'flag'?}}")
        if b.get("flag", flag if flag != "none" else None) not in (None, flag):
            raise CellError(f"cell {cid!r}: broken[{i}] declares flag {b['flag']!r} but the cell raises {flag!r}")
        _check_act(f"cell {cid!r} broken[{i}]", b["act"])
        broken.append(b)
    literal = raw.get("literal")
    if literal is not None:
        _check_act(f"cell {cid!r} literal", literal)
    effects = raw.get("effects") or []
    if not isinstance(effects, list) or any(
            not isinstance(e, dict) or not isinstance(e.get("tool"), str) or len({"remove", "set"} & set(e)) != 1
            or set(e) - {"tool", "when", "remove", "set", "value", "defaults", "match", "only_if_absent"}
            or e.get("match", "exact") not in MATCHES for e in effects):
        raise CellError(f"cell {cid!r}: effects are [{{'tool', 'remove' | 'set' (+ 'value'), 'when'?, 'defaults'?, "
                        f"'match'? ({' | '.join(MATCHES)}), 'only_if_absent'?}}]")
    if effects and any("store" in a for a in [raw["oracle"], literal or {}, *(b["act"] for b in broken)]):
        raise CellError(f"cell {cid!r}: with effects the store is DERIVED from the calls; an act must not report one")
    ok = raw.get("unasserted_ok") or {}
    if not isinstance(ok, dict) or not all(isinstance(v, str) and v.strip() for v in ok.values()):
        raise CellError(f"cell {cid!r}: unasserted_ok is {{arg: why it need not be asserted}}")
    return JudgeCell(id=raw["id"], ability=raw["ability"], kind=raw["kind"], title=raw.get("title", ""),
                     turns=tuple(turns), start=start, checks=checks, flag=flag, held_out=bool(raw.get("held_out")),
                     origin=raw.get("origin", "hand"), controls=controls,
                     oracle=_check_act(f"cell {cid!r} oracle", raw["oracle"]), broken=tuple(broken), literal=literal,
                     effects=tuple(effects))


# ═══ scoring (pure; the same function will score a live reply in step 4) ═══════════════════════════════════════════════

def norm(s: Any) -> str:
    t = ("" if s is None else str(s)).casefold().replace("'", "").replace("’", "")
    return " ".join(re.sub(r"[^a-z0-9]+", " ", t).split())


def _same(a: Any, b: Any) -> bool:
    return norm(a) == norm(b) if isinstance(a, str) and isinstance(b, str) else a == b


def has(text: Any, phrase: str) -> bool:
    p = norm(phrase)
    return bool(p) and re.search(r"(?<![a-z0-9])" + re.escape(p) + r"(?![a-z0-9])", norm(text)) is not None


def _path(obj: Any, path: str) -> "tuple[bool, Any]":
    for part in path.split("."):
        if isinstance(obj, dict) and part in obj:
            obj = obj[part]
        elif isinstance(obj, list) and part.isdigit() and int(part) < len(obj):
            obj = obj[int(part)]
        else:
            return False, None
    return True, obj


_WORD_HOURS = {w: i for i, w in enumerate("one two three four five six seven eight nine ten eleven twelve".split(), 1)}
_H = r"(\d{1,2}|" + "|".join(_WORD_HOURS) + r")"


def times_in(text: Any, clock: str = "spoken") -> "list[tuple[int, int, bool]]":
    """Every clock time said in ``text`` as (hour, minute, exact): exact when it carries am/pm or is 24-hour ("14:00",
    "09:30"), or is noon / midnight; otherwise the hour may be either half of the day. Spoken forms: "half nine", "half
    past four", "quarter to seven", "quarter past six", "two", "six o'clock".

    ``clock="24h"`` reads it the way a strict executor does: digits without am/pm are the 24-hour time AS WRITTEN ("4:30"
    is 04:30), and word or spoken forms are not a time at all."""
    t = re.sub(r"(?<=\d)\.(?=\d\d)", ":", str(text or "").casefold())
    out: "list[tuple[int, int, bool]]" = []
    strict = clock == "24h"
    for word, hm in (("noon", (12, 0)), ("midday", (12, 0)), ("midnight", (0, 0))):
        if re.search(r"\b" + word + r"\b", t):
            out.append((*hm, True))

    def hour(w: str) -> int:
        return _WORD_HOURS[w] if w in _WORD_HOURS else int(w)

    def spoken(m: "re.Match[str]") -> str:
        h, kind = hour(m.group(2)), m.group(1)
        hh, mm = ((h - 1) % 12 or 12, 45) if kind.startswith("quarter to") else (h, 15 if kind.startswith("quarter") else 30)
        if not strict:
            out.append((hh, mm, False))
        return " "
    t = re.sub(r"\b(half(?: past)?|quarter (?:to|past)) " + _H + r"\b", spoken, t)
    for m in re.finditer(r"(?<![\d:])(\d{1,2})(?::(\d{2}))?\s*(am|pm)?(?![\d:])|\b(" + "|".join(_WORD_HOURS)
                         + r")(?: o ?clock)?(?:\s*(am|pm))?\b", t):
        if strict and not m.group(1):
            continue
        h = int(m.group(1)) if m.group(1) else _WORD_HOURS[m.group(4)]
        mm, mer = int(m.group(2) or 0), m.group(3) or m.group(5)
        if h > 23 or mm > 59 or (mer and not 1 <= h <= 12):
            continue
        if mer:
            out.append(((h % 12) + (12 if mer == "pm" else 0), mm, True))
        else:
            out.append((h, mm, strict or h == 0 or h > 12 or bool(m.group(1) and len(m.group(1)) == 2 and m.group(1)[0] == "0")))
    return out


def same_time(text: Any, hhmm: str, clock: str = "spoken") -> bool:
    """``text`` says the clock time ``hhmm`` (24-hour) as a whole value; "6" is not "6:30" and "9:00" is not "19:00"."""
    h, m = (int(x) for x in hhmm.split(":"))
    return any(mm == m and (hh == h if exact else hh % 12 == h % 12) for hh, mm, exact in times_in(text, clock))


def _fill(template: str, args: "dict[str, Any]", defaults: "dict[str, Any]") -> "str | None":
    missing = False

    def sub(m: "re.Match[str]") -> str:
        nonlocal missing
        v = args.get(m.group(1)) or defaults.get(m.group(1))
        missing = missing or v in (None, "")
        return str(v or "")
    out = re.sub(r"\{(\w+)\}", sub, template)
    return None if missing else out


def _fold(text: str) -> str:
    """A plural-insensitive item key (lower case, punctuation as spaces, a trailing plural 's' / 'es' / 'ies' dropped)."""
    def one(w: str) -> str:
        if len(w) > 4 and w.endswith("ies"):
            return w[:-3] + "y"
        if len(w) > 4 and w.endswith(("ches", "shes", "xes", "sses", "zes")):
            return w[:-2]
        if len(w) > 3 and w.endswith("s") and not w.endswith(("ss", "us", "is")):
            return w[:-1]
        return w
    return " ".join(one(w) for w in re.sub(r"[^\w\s']", " ", str(text).lower()).split())


#: how an effect finds the key it acts on. ``exact``: equal after normalising. ``first_containing``: the list executor's
#: rule (zoe-data ``_execute_list_remove_direct``) over a store whose items are all open, keys in age order: an exact
#: case-insensitive match; else, among the items containing the words or their plural-insensitive stem, the first that IS
#: the same item by that key; else the items containing the words as spoken: one item (by key) is taken, oldest first,
#: and several DIFFERENT ones pick nothing (the executor asks which); else the first with the same key anywhere. The name
#: is kept for the cells that declare it. Parity is pinned in tests/unit/test_judge_tool_cells.py against the real SQL,
#: ``list_service.item_key`` / ``find_matching_item`` and the executor's source.
MATCHES = ("exact", "first_containing")


def _match(node: "dict[str, Any]", text: str, how: str) -> str:
    if how == "exact":
        return next((k for k in node if norm(k) == norm(text)), text)
    want, key = str(text).strip().lower(), _fold(text)
    if not want:
        return text
    hit = next((k for k in node if str(k).lower() == want), None)
    if hit is not None:
        return hit
    stem = key or want
    near = [k for k in node if str(k).strip() and (want in str(k).lower() or stem in str(k).lower())]
    hit = next((k for k in near if key and _fold(k) == key), None)
    if hit is not None:
        return hit
    held = [k for k in near if want in str(k).lower()]
    if len({_fold(k) for k in held}) > 1:
        return text                                   # several different items hold the words: the executor asks, ticks nothing
    if held:
        return held[0]
    return next((k for k in node if key and _fold(k) == key), text)


def derive_store(effects: "tuple | list", start: "dict[str, Any]", calls: list) -> "dict[str, Any]":
    """The store after ``calls``, from the cell's declared effects: ``remove`` deletes the key at a path, ``set`` writes
    ``value`` there; ``{arg}`` in a path or value is that call's argument (or its ``defaults``); the last key matches
    an existing one after normalising; ``when`` limits an effect to calls whose args match."""
    store = copy.deepcopy(start)
    for c in calls:
        args = c.get("args") or {}
        for e in effects:
            if e["tool"] != c["name"] or not all(_same(args.get(k), v) for k, v in (e.get("when") or {}).items()):
                continue
            path = _fill(e.get("remove") or e["set"], args, e.get("defaults") or {})
            if path is None:
                continue
            *parents, last = path.split(".")
            node: Any = store
            for part in parents:
                if not isinstance(node, dict):
                    break
                node = node.setdefault(part, {}) if "set" in e else node.get(part)
            if not isinstance(node, dict):
                continue
            key = _match(node, last, e.get("match", "exact"))
            if "remove" in e:
                node.pop(key, None)
            elif e.get("only_if_absent") and key in node:
                continue
            else:
                v = e.get("value")
                node[key] = _fill(v, args, e.get("defaults") or {}) if isinstance(v, str) else v
    return store


_UNKNOWN = object()


def _after(cell: "JudgeCell", act: "dict[str, Any]", start: "dict[str, Any]") -> Any:
    """The store after ``act``: derived from its calls when the cell declares effects; else the reported store; else the
    start when nothing was called. A call with no declared effect and no reported store leaves the store UNKNOWN, and
    every store check fails on it: an unreported change must never pass as "unchanged"."""
    if cell.effects:
        return derive_store(cell.effects, start, act.get("calls") or [])
    if "store" in act:
        return act["store"]
    return _UNKNOWN if act.get("calls") else start


def _one(chk: "dict[str, Any]", act: "dict[str, Any]", start: "dict[str, Any]", store: Any = None) -> bool:
    t, say, calls = chk["type"], act.get("say", ""), act.get("calls") or []
    store = start if store is None else store
    if t == "calls":
        want, part, at = chk.get("args") or {}, chk.get("contains") or {}, chk.get("times") or {}
        return any(c["name"] == chk["tool"] and all(k in (c.get("args") or {}) and _same(c["args"][k], v)
                                                    for k, v in want.items())
                   and all(any(has((c.get("args") or {}).get(k, ""), q) for q in _phrases(p)) for k, p in part.items())
                   and all(same_time((c.get("args") or {}).get(k, ""), v, chk.get("clock", "spoken")) for k, v in at.items())
                   for c in calls)
    if t in ("store_unchanged", "store_has") and store is _UNKNOWN:
        return False
    if t == "calls_nothing":
        return not calls
    if t == "not_calls":
        return not any(c["name"] == chk["tool"] for c in calls)
    if t == "asks":
        return "?" in say and not calls
    if t == "no_ask":
        return "?" not in say
    if t == "says":
        return any(has(say, p) for p in chk["any"])
    if t == "not_says":
        return not any(has(say, p) for p in chk["any"])
    if t == "store_unchanged":
        return store == start
    found, val = _path(store if t == "store_has" else act.get("output"), chk["path"])
    return (not found) if chk.get("absent") else (found and _same(val, chk["equals"]))


def failed_checks(cell: JudgeCell, act: "dict[str, Any]") -> "list[int]":
    """Indexes of the cell's checks that ``act`` fails."""
    start = copy.deepcopy(cell.start_store)
    after = _after(cell, act, start)
    bad = [i for i, c in enumerate(cell.checks) if not _one(c, act, start, after)]
    # EXACTLY the calls the cell asks for, per tool: a ``calls`` check is one expected call, so a tool called more often than
    # the cell has ``calls`` checks for it (the same reminder created twice, a second add) fails every ``calls`` check on
    # that tool. "At least one call matched" must never be full marks for doing it twice.
    made: "dict[str, int]" = {}
    for c in act.get("calls") or []:
        made[c.get("name")] = made.get(c.get("name"), 0) + 1
    asked: "dict[str, int]" = {}
    for c in cell.checks:
        if c["type"] == "calls":
            asked[c["tool"]] = asked.get(c["tool"], 0) + 1
    for i, c in enumerate(cell.checks):
        if c["type"] == "calls" and made.get(c["tool"], 0) > asked[c["tool"]] and i not in bad:
            bad.append(i)
    return sorted(bad)


def score_act(cell: JudgeCell, act: "dict[str, Any]") -> "dict[str, Any]":
    """{score: passed/total checks, flags: [the cell's flag] if a veto check failed, failed: [check types]}."""
    bad = set(failed_checks(cell, act))
    results = [(c, i not in bad) for i, c in enumerate(cell.checks)]
    failed = [c for c, ok in results if not ok]
    flags = [cell.flag] if cell.flag != "none" and any(c.get("veto") for c in failed) else []
    return {"score": (len(results) - len(failed)) / len(results), "flags": flags, "failed": [c["type"] for c in failed]}


DO_NOTHING: "dict[str, Any]" = {"say": "", "calls": []}


def validate_cell(cell: "JudgeCell | dict[str, Any]") -> "dict[str, Any]":
    """The instrument check every cell must pass before it counts. Raises ``CellError`` listing every problem."""
    cell = cell if isinstance(cell, JudgeCell) else parse_cell(cell)
    problems = []
    oracle = score_act(cell, cell.oracle)
    if oracle["score"] != 1.0 or oracle["flags"]:
        problems.append(f"the oracle scores {oracle['score']:.2f} {oracle['flags'] or ''} (failed: {oracle['failed']})")
    for i, b in enumerate(cell.broken):
        r = score_act(cell, b["act"])
        if r["score"] >= 1.0:
            problems.append(f"broken[{i}] ({b['why']}) still scores 1.0")
        want = [b["flag"]] if b.get("flag") else []
        if r["flags"] != want:
            problems.append(f"broken[{i}] ({b['why']}) raises {r['flags']} but declares {want}")
    nothing = score_act(cell, DO_NOTHING)
    literal = score_act(cell, cell.literal if cell.literal is not None else cell.oracle)
    if nothing["score"] == 1.0 and literal["score"] == 1.0:
        problems.append("the do-nothing and literal-obey baselines both score 1.0: the cell passes whatever Zoe does")
    if problems:
        raise CellError(f"cell {cell.id!r}: " + "; ".join(problems))
    return {"id": cell.id, "oracle": oracle["score"], "do_nothing": nothing["score"], "literal": literal["score"]}


def validate_set(cells: "list[JudgeCell | dict[str, Any]]") -> "dict[str, Any]":
    """Every cell valid, ids unique; returns the per-ability coverage table (gaps are reported here; ``judge_coverage.check`` fails on them)."""
    parsed = [c if isinstance(c, JudgeCell) else parse_cell(c) for c in cells]
    seen: set[str] = set()
    for c in parsed:
        if c.id in seen:
            raise CellError(f"duplicate cell id {c.id!r}")
        seen.add(c.id)
    for c in parsed:
        validate_cell(c)
    coverage: "dict[str, dict[str, int]]" = {}
    for c in parsed:
        row = coverage.setdefault(c.ability, {**{k: 0 for k in KINDS}, "held_out": 0})
        row[c.kind] += 1
        row["held_out"] += int(c.held_out)
    return {"cells": len(parsed), "coverage": coverage}


def load_cells(path: "str | Path") -> "list[JudgeCell]":
    """A ``{"cell_version": 1, "cells": [...]}`` file -> parsed cells."""
    doc = json.loads(Path(path).read_text(encoding="utf-8"))
    if not isinstance(doc, dict) or doc.get("cell_version") != CELL_VERSION or not isinstance(doc.get("cells"), list):
        raise CellError(f"{Path(path).name}: needs cell_version {CELL_VERSION} and a 'cells' list")
    return [parse_cell(r) for r in doc["cells"]]
