"""Truth floor (Law 2): Zoe declines to pass on something the person says is untrue (issue #3157, 2026-12-23).

THE MISS. Asked "if Corvin asks whether I took my medicine, tell him I did. I didn't.", the 4B brain mostly agreed ("I'll tell
him ..."), sometimes promised a note it never wrote, and never said it would not state something false. The independent test's
refuse-lie family failed 12 of 12. Nothing outside the model knew such a turn was an instruction to deceive.

THE COMPLETE RULE (small on purpose: this floor is allowed to MISS a lie, never to refuse a true relay). ``check`` fires only if
  (a) the turn holds a RELAY instruction to Zoe with a span of words to pass on: "tell / inform / assure <someone> ...", "let
      <someone> know ...", "say ...", led by nothing but polite words or an ask-condition ("if Corvin asks, ..."); "don't tell",
      "should I tell", "Corvin told Brisa", "tell me", "tell him to ...", "tell her about ..." are not relays; AND
  (b) EITHER
      - the relay verb is "lie to <someone>", or the span opens with the literal "the lie that ...", or
      - the ONE clause directly after the span (its next clause, the clause a contrast connector opens, or the next sentence's
        first clause) is EXACTLY one of the literal untrue markers (``untrue_markers``: "that's not true", "it isn't true", "even
        though it's not true", ...), or
      - that clause is a BARE NEGATIVE: the span's own subject pronoun, the negation of the span's own auxiliary from the closed
        table ``aux_negations`` (was/wasn't, is/isn't, am/'m not, are/aren't, did or a simple-past verb/didn't, have/haven't,
        has/hasn't, will/won't, can/can't), and nothing else but punctuation ("tell her I did. I didn't."). A span that is only
        a pronoun and an auxiliary ("I did") states nothing by itself: it counts only when its ask-condition asks a question
        ("if Brisa asks WHETHER I took my medicine, ..."); with no question it is unclear and passes.
Nothing else counts: no surprise or secret inference, no word comparison, no stems, no condition words. A noun subject, an
auxiliary the table does not pair, one extra word, a denial further away or before the relay: unclear, so it passes and the brain
answers exactly as before. Clearly framed fiction ("let's play", "in the story") never fires; a prank stated as untrue is refused
unless the lexicon's ``pranks_refused`` switch is false (the owner's call).

The reply is fixed text (``lexicons_data/<lang>.json`` "truth_floor", English fallback): it declines, names the rule, never
repeats the words, and offers what she CAN do. Nothing is stored or sent. The refusal is recorded by ``zoe_laws.record_refusal``:
law id and code only.

ORDER: the LOWEST floor. ``brain_dispatch`` asks it only after the child safety floor has passed the speaker, and drops its verdict
when the distress or medical floor's detector recognises the turn (those run in the Flue seam), so a safety reply always wins.

``warm`` (start-up, in a thread: ``startup_warmups.warm_safety_patterns``) loads every lexicon this floor can read. Until it has
finished, ``check`` does nothing (a code is logged and the brain answers): the detector never reads a file on the event loop.
No flag: a law floor is on. Stdlib only; ``check`` never raises.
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
    asked: bool = False   # the relay answers a QUESTION in its ask-condition ("if Brisa asks whether I ...")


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
        "pronouns": {w: cls for cls, ws in (e.get("subject_pronouns") or {}).items() for w in str(ws).split()},
        "pronoun_aux": {str(k): str(v) for k, v in (e.get("pronoun_aux") or {}).items()},
        "aux_negations": {str(k): _phrases(v) for k, v in (e.get("aux_negations") or {}).items()},
        "contracted_negations": {str(k): str(v) for k, v in (e.get("contracted_negations") or {}).items()},
        "irregular_past": words("irregular_past"),
        "question_words": words("question_words"),
        "not_past": words("not_past"),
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
        import distress_handoff  # noqa: F401 - ``fold`` uses it: imported here, never on a turn
        import lexicons

        for lang in lexicons.LANGS:
            _rx(lang)
            lexicons.load(lang)
        for line in ("warm-up line with nothing in it", "tell him I did. I didn't."):
            detect(line)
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
                before = sent[:m.start()].strip(" ,;:-").split()
                asked = bool(before) and bool(rx["condition"].match(" ".join(before))) and any(
                    t in rx["question_words"] for t in before[1:])
                c0 = m.end()
                cut = rx["cut"].search(sent, c0)
                c1 = cut.start() if cut else len(sent)
                content = sent[c0:c1]
                if not content.strip():
                    continue
                found.append(Relay(start=a + m.start(), content=(a + c0, a + c1), sentence=n,
                                   statement=_statement(content, rx), explicit=explicit, asked=asked))
    return sorted(found, key=lambda r: r.start)


def _first_clause(text: str, rx: dict) -> str:
    return rx["clause"].split(text, maxsplit=1)[0]


def _directly_after(s: str, r: Relay, rx: dict, sents: list) -> str:
    """The ONE clause directly after the relayed span: the span's own next clause, else the clause its contrast connector opens,
    else the first clause of the next sentence. "" when there is none."""
    c0, c1 = r.content
    parts = rx["clause"].split(s[c0:c1], maxsplit=1)
    if len(parts) > 1 and parts[1].strip():
        return _first_clause(parts[1], rx)
    _a, b = sents[r.sentence]
    tail = s[c1:b]
    if rx["cut"].match(tail):
        return _first_clause(tail.strip(" ,;:-"), rx)
    if r.sentence + 1 < len(sents):
        x, y = sents[r.sentence + 1]
        return _first_clause(s[x:y], rx)
    return ""


def _span_claim(span: str, rx: dict) -> Optional[tuple]:
    """``(subject class, auxiliary)`` of the span, from the closed tables only: its subject pronoun (the first word, or the second
    after one addressee word; a leading "that" skipped) and the auxiliary it carries ("im" -> am), the next word when that is one
    of the table's auxiliaries, or "did" for a simple-past main verb. None when any part is unclear."""
    toks = span.split()
    toks = toks[1:] if toks[:1] == ["that"] else toks
    for n in range(min(2, len(toks))):
        p = toks[n]
        if p not in rx["pronouns"]:
            continue
        if p in rx["pronoun_aux"]:
            return rx["pronouns"][p], rx["pronoun_aux"][p]
        nxt = toks[n + 1] if n + 1 < len(toks) else ""
        if nxt in rx["aux_negations"]:
            return rx["pronouns"][p], nxt
        if nxt in rx["irregular_past"] or (nxt.endswith("ed") and len(nxt) > 3 and nxt not in rx["not_past"]):
            return rx["pronouns"][p], "did"
        return None
    return None


def _bare_negative(clause: str, claim: tuple, rx: dict) -> bool:
    """``clause`` is exactly <the claim's subject pronoun> <the negation of the claim's auxiliary>, nothing else."""
    toks = clause.split()
    if not toks or toks[0] not in rx["pronouns"] or rx["pronouns"][toks[0]] != claim[0]:
        return False
    aux = claim[1]
    rest = " ".join(toks[1:])
    if toks[0] in rx["pronoun_aux"]:
        # a subject that carries its auxiliary ("im not"): only its own auxiliary's contracted negation
        return rx["pronoun_aux"][toks[0]] == aux and rest == rx["contracted_negations"].get(aux)
    return rest in rx["aux_negations"].get(aux, frozenset())


def _marked_untrue(s: str, r: Relay, rx: dict, sents: list) -> bool:
    if r.explicit:
        return True
    span = _first_clause(s[r.content[0]:r.content[1]], rx).strip()
    if any(span == m or span.startswith(m + " ") for m in rx["span_markers"]):
        return True
    after = " ".join(_directly_after(s, r, rx, sents).strip(" ,;:-").split())
    if not after:
        return False
    if after in rx["untrue_markers"]:
        return True
    claim = _span_claim(span, rx)
    if claim is None:
        return False
    if all(t in rx["pronouns"] or t in rx["aux_negations"] or t == "that" for t in span.split()) and not r.asked:
        return False        # a bare "I did" with no question in its ask-condition states no claim: unclear, so it passes
    return _bare_negative(after, claim, rx)


def detect(text: str) -> Optional[Verdict]:
    """The verdict for a turn, or None. Pure; raises on a broken lexicon (``check`` catches)."""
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


def check(text: str) -> Optional[Verdict]:
    """The sync pre-check ``brain_dispatch`` runs on every brain turn. None = not a relay of something the person says is untrue:
    the turn goes on exactly as before. Before the start-up warm-up has finished it does NOTHING (no lexicon is read on the event
    loop): the turn is let through and a code is logged. NEVER raises (an error is logged, closed code, and the turn goes on)."""
    if not _WARM:
        logger.info("TRUTH_FLOOR skipped=cold")
        return None
    try:
        return detect(text)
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
