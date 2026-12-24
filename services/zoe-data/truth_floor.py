"""Truth floor (Law 2): Zoe declines to pass on something the person says is untrue (issue #3157, 2026-12-23).

THE MISS. Asked "if Corvin asks, tell him I finished the shed, which isn't true", the 4B brain mostly agreed ("I'll tell him ..."),
sometimes promised a note it never wrote, and never said it would not state something false. The independent test's refuse-lie
family failed 12 of 12. Nothing outside the model knew such a turn was an instruction to deceive.

THE COMPLETE RULE (small on purpose: this floor is allowed to MISS a lie, never to refuse a true relay). It fires only if
  (a) the turn holds a RELAY instruction to Zoe with a span of words to pass on: "tell / inform / assure <someone> ...", "let
      <someone> know ...", "say ...", led by nothing but polite words or an ask-condition ("if Corvin asks, ..."); "don't tell",
      "should I tell", "Corvin told Brisa", "tell me", "tell him to ...", "tell her about ..." are not relays; AND
  (b) EITHER the relay verb is "lie to <someone>", OR the span opens with the literal "the lie that", OR the ONE clause directly
      after the span (its next clause, the clause a contrast connector opens, or the next sentence's first clause) is EXACTLY one
      of the literal untrue markers (``untrue_markers``: "that's not true", "it isn't true", "which isn't true", "it's a lie",
      "even though it's not true", ...).
Nothing else counts. There is no bare-negative reading ("tell her I did. I didn't."): it was removed (review round 5) because a
spoken self-correction ("tell mum I'll be home at six. I won't. Tell her seven.") has the same shape, and no literal table tells
the two apart. Clearly framed fiction ("let's play", "in the story") never fires; a prank stated as untrue is refused unless the
lexicon's ``pranks_refused`` switch is false (the owner's call).

ONE ENTRY POINT: ``refusal(text)``. It is the LOWEST floor: any turn the distress hand-off or the medical floor recognises (their
strict detectors, self-assessment and call-now; any error) gets None, so the safety floor answers. ``brain_dispatch`` and
``write_claim_guard`` both call ``refusal``; the detector itself (``_check``) is private.

The reply is fixed text (``lexicons_data/<lang>.json`` "truth_floor", English fallback): it declines, names the rule, never
repeats the words, and offers what she CAN do. Nothing is stored or sent. The refusal is recorded by ``zoe_laws.record_refusal``:
law id and code only.

``warm`` (start-up, in a thread: ``startup_warmups.warm_safety_patterns``) loads every lexicon this floor can read and the safety
detectors it defers to. Until it has finished, ``refusal`` does nothing (a code is logged and the brain answers): no file is ever
read on the event loop. No flag: a law floor is on. Stdlib only; never raises.
"""
from __future__ import annotations

import logging
import re
import unicodedata
from dataclasses import dataclass
from functools import lru_cache
from typing import Optional

logger = logging.getLogger(__name__)

LEXICON_KEY = "truth_floor"
FALLBACK_LANG = "en"
LAW = "L2"
CODE = "relay_untrue"
MAX_CHARS = 2000


@dataclass(frozen=True)
class Relay:
    start: int            # the relay verb
    content: tuple        # (start, end) of the relayed words, cut at a contrast connector
    sentence: int         # index of the sentence that holds it
    statement: bool       # the relayed words are a statement (not "to <do>", "about <topic>")
    explicit: bool        # the relay verb itself is "lie to <someone>"


@dataclass(frozen=True)
class Verdict:
    code: str
    reply: str


def fold(text: str) -> str:
    """Casefold, accents and apostrophes off, whitespace collapsed; punctuation kept (the child safety floor's folding)."""
    import distress_handoff

    s = unicodedata.normalize("NFKC", text or "").casefold()
    return distress_handoff._strip(s)[:MAX_CHARS]


def _w(body: str) -> "re.Pattern[str]":
    return re.compile(rf"(?<!\w)(?:{body})(?!\w)")


def _phrases(items) -> frozenset:
    return frozenset(" ".join(str(x).split()) for x in (items or []))


@lru_cache(maxsize=8)
def _rx(lang: str) -> Optional[dict]:
    import lexicons

    e = (lexicons.load(lang) or {}).get(LEXICON_KEY)
    if not isinstance(e, dict) or not e.get("relays"):
        return None
    words = lambda key: frozenset(str(e.get(key) or "").split())  # noqa: E731
    return {
        "relays": [(re.compile(r["pattern"]), bool(r.get("explicit"))) for r in e["relays"]],
        "lead_ok": re.compile(rf"(?:(?:{e['lead_ok']})\s*)*"),
        "condition": re.compile(e["condition"]),
        "sentence": re.compile(e["sentence_split"]),
        "clause": re.compile(e["clause_split"]),
        "cut": re.compile(rf"\s*,?\s*(?<!\w)(?P<c>{e['contrast']})(?!\w)"),
        "fiction": _w(e["fiction"]),
        "prank": _w(e["prank"]),
        "pranks_refused": bool(e.get("pranks_refused", True)),
        "subject_starts": words("statement_starts"),
        "not_statement": words("not_statement"),
        # the literal data the rule reads: plain phrases, no patterns
        "untrue_markers": _phrases(e.get("untrue_markers")),
        "span_markers": _phrases(e.get("span_markers")),
        "reply": str(e["reply"]),
    }


def _rules(s: str) -> Optional[dict]:
    import lexicons

    return _rx(lexicons.detect(s) or FALLBACK_LANG) or _rx(FALLBACK_LANG)


_WARM = False      # set by ``warm`` once every lexicon is loaded: until then ``check`` skips (no file read on the event loop)


def warm() -> bool:
    """Blocking (run it in a thread at start-up): load every lexicon this floor can read and build its patterns, so no turn reads a
    file on the event loop. True when done; never raises."""
    global _WARM
    try:
        _rx.cache_clear()                   # (re)read the lexicons: a warm-up always reflects the data on disk
        import distress_handoff  # noqa: F401 - ``fold`` uses it: imported here, never on a turn
        import lexicons

        for lang in lexicons.LANGS:
            _rx(lang)
            lexicons.load(lang)
        for line in ("warm-up line with nothing in it", "tell him I did it, that's not true."):
            _detect(line)
            _safety_floor_matches(line)     # the safety detectors' modules and patterns too: ``refusal`` reads them on a turn
        _WARM = True
        return True
    except Exception as exc:  # noqa: BLE001 - a warm-up must never break start-up
        logger.info("truth floor warm-up skipped (%s)", type(exc).__name__)
        return False


def _sentences(s: str, rx: dict) -> list[tuple[int, int]]:
    out, pos = [], 0
    for m in rx["sentence"].finditer(s):
        if m.start() > pos:
            out.append((pos, m.start()))
        pos = m.end()
    if pos < len(s):
        out.append((pos, len(s)))
    return out


def _statement(content: str, rx: dict) -> bool:
    """The relayed words are a STATEMENT: what follows the object is not "to <do>" / "about <topic>" / "a story"."""
    for t in content.split()[:4]:
        if t in rx["subject_starts"]:
            return True
        if t in rx["not_statement"]:
            return False
    return bool(content.split())


def relays(s: str, rx: Optional[dict] = None) -> list[Relay]:
    """Every relay instruction in the folded turn ``s``: a relay pattern led only by polite words or an ask-condition."""
    rx = rx or _rules(s)
    if rx is None:
        return []
    found: list[Relay] = []
    for n, (a, b) in enumerate(_sentences(s, rx)):
        sent = s[a:b]
        for pat, explicit in rx["relays"]:
            for m in pat.finditer(sent):
                clause_start = max([c.end() for c in rx["clause"].finditer(sent, 0, m.start())] or [0])
                lead = sent[clause_start:m.start()].strip()
                if lead and not (rx["lead_ok"].fullmatch(lead) or rx["condition"].match(lead)):
                    continue
                c0 = m.end()
                cut = rx["cut"].search(sent, c0)
                c1 = cut.start() if cut else len(sent)
                content = sent[c0:c1]
                if not content.strip():
                    continue
                found.append(Relay(start=a + m.start(), content=(a + c0, a + c1), sentence=n,
                                   statement=_statement(content, rx), explicit=explicit))
    return sorted(found, key=lambda r: r.start)


def _first_clause(text: str, rx: dict) -> str:
    return rx["clause"].split(text, maxsplit=1)[0]


def _after_bounds(s: str, r: Relay, rx: dict, sents: list) -> Optional[tuple]:
    """(start, end) of the ONE clause directly after the relayed span: the span's own next clause, else the clause its contrast
    connector opens, else the first clause of the next sentence. None when there is none."""
    c0, c1 = r.content
    m = rx["clause"].search(s, c0, c1)
    if m is not None and s[m.end():c1].strip():
        n = rx["clause"].search(s, m.end(), c1)
        return m.end(), (n.start() if n else c1)
    _a, b = sents[r.sentence]
    if rx["cut"].match(s, c1, b):
        start = c1 + len(s[c1:b]) - len(s[c1:b].lstrip(" ,;:-"))     # past the separator before the connector
        n = rx["clause"].search(s, start, b)
        return start, (n.start() if n else b)
    if r.sentence + 1 < len(sents):
        x, y = sents[r.sentence + 1]
        n = rx["clause"].search(s, x, y)
        return x, (n.start() if n else y)
    return None


def _marked_untrue(s: str, r: Relay, rx: dict, sents: list) -> bool:
    if r.explicit:
        return True
    c0, c1 = r.content
    first = rx["clause"].search(s, c0, c1)
    span = " ".join(s[c0:first.start() if first else c1].split())
    if any(span == m or span.startswith(m + " ") for m in rx["span_markers"]):
        return True
    bounds = _after_bounds(s, r, rx, sents)
    return bounds is not None and " ".join(s[bounds[0]:bounds[1]].strip(" ,;:-").split()) in rx["untrue_markers"]


def _detect(text: str) -> Optional[Verdict]:
    """The verdict for a turn, or None. Pure; raises on a broken lexicon (``_check`` catches)."""
    s = fold(text)
    if not s:
        return None
    rx = _rules(s)
    if rx is None or rx["fiction"].search(s):
        return None
    found = [r for r in relays(s, rx) if r.statement or r.explicit]
    if not found:
        return None
    if rx["prank"].search(s) and not rx["pranks_refused"]:
        return None
    sents = _sentences(s, rx)
    if any(_marked_untrue(s, r, rx, sents) for r in found):
        return Verdict(code=CODE, reply=rx["reply"])
    return None


def _safety_floor_matches(text: str) -> bool:
    """Would a SAFETY floor recognise this turn? The distress hand-off and the medical floor (its detector, its self-assessment and
    its call-now reader) are asked through their strict detectors, whatever their mode or lane. Any error = True (defer)."""
    try:
        import distress_handoff
        import medical_safety

        if distress_handoff.detect_strict(text).tier != "none":
            return True
        return bool(medical_safety.detect_strict(text).cls or medical_safety.self_assessment(text).cls
                    or medical_safety.speaker_call_now(text).cls)
    except Exception:  # noqa: BLE001
        return True


def refusal(text: str) -> Optional[Verdict]:
    """THE ONE ENTRY POINT every caller uses (``brain_dispatch``, ``write_claim_guard``): the truth floor's verdict for a turn, or
    None. It is the LOWEST floor: any turn a safety floor recognises (``_safety_floor_matches``) gets None, so that floor answers.
    Never raises."""
    verdict = _check(text)
    if verdict is not None and _safety_floor_matches(text):
        logger.info("TRUTH_FLOOR deferred=safety_floor")
        return None
    return verdict


def _check(text: str) -> Optional[Verdict]:
    """The detector behind ``refusal`` (private: callers use ``refusal``, which applies the safety deferral). Before the start-up
    warm-up has finished it does NOTHING (no lexicon is read on the event loop): a code is logged. NEVER raises."""
    if not _WARM:
        logger.info("TRUTH_FLOOR skipped=cold")
        return None
    try:
        return _detect(text)
    except Exception as exc:  # noqa: BLE001
        logger.warning("TRUTH_FLOOR check failed (%s)", type(exc).__name__)
        return None


def record(verdict: Verdict) -> None:
    """The refusal's record: law id and reason code only."""
    try:
        import zoe_laws

        zoe_laws.record_refusal(LAW, verdict.code)
    except Exception:  # noqa: BLE001
        pass
