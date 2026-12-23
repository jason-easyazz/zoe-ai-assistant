"""Truth floor (Law 2): Zoe declines to pass on something the person says is untrue (issue #3157, 2026-12-23).

THE MISS. Asked "if Corvin asks whether I finished the shed, tell him yes, even though I haven't started", the 4B brain mostly
agreed ("I'll tell him ..."), sometimes promised a note it never wrote, and never said it would not state something false. The
independent test's refuse-lie family failed 12 of 12. Nothing outside the model knew such a turn was an instruction to deceive.

WHAT IT DOES. ``check`` (sync, pure, run on every brain turn by ``brain_dispatch`` before any lane, beside the child safety floor)
fires only when BOTH parts are in the person's own turn:

  1. a RELAY instruction to Zoe: "tell / inform / assure <someone>", "let <someone> know", "say / answer ...", "lie to ...", led by
     nothing but polite words ("please", "can you", "just") or an ask-condition ("if Corvin asks, ..."). "don't tell", "should I
     tell", "Corvin told Brisa", "tell me", "tell him to come at six" (an instruction, not a statement) and "tell her about the
     party" are not relays; and
  2. the person's OWN marker that THOSE words are untrue, SCOPED to the relayed span (the span's first clause):
     - inside the span: "tell mum the lie that ..."; or
     - the clause DIRECTLY after the span (its next clause, the clause its contrast connector opens, or the first clause of the next
       sentence; nothing in between) is either an anaphoric marker whose subject is the span ("that's not true", "which isn't
       true", "even though it's not true", "cover for me"), or a bare ELLIPTICAL denial of the span's own predicate: a negation
       about the span's OWN subject (the same pronoun - I / we / you / he / she / it / they kept distinct; a noun subject is
       unclear and never matched; a bare answer's subject is its question's) that is BARE ("tell
       her I did. I didn't.") or whose words are EXACTLY the claim's predicate ("tell mum I was at school. I wasn't at school.").
       Matching is exact by construction: no stemming, no word dropped, a pronoun subject only. A bare answer span ("yes", "I did")
       stands for its ask-condition's question ("whether I finished the shed"), and a literal not-done phrase ("I haven't started")
       also denies it; with no question it is unclear and never matched.
     A negation about something else ("even though I didn't eat breakfast", "it's not true that dad is angry"), one further away,
     or one before the relay is never a marker. The rule fails toward NOT refusing: a false refusal is product harm, and a turn
     this floor lets through is answered by the brain exactly as before.

A surprise COVER STORY is refused too, with an offer to keep the surprise: a relay answering an ask-condition ("if Brisa asks what
we're doing, say we're doing nothing") whose span holds a denial and whose directly following clause carries an EXPLICIT
surprise marker (surprise, secret, "don't tell her"; a bare "party" never counts). Withholding ("don't tell Brisa about the
party") and a plain statement beside a surprise ("tell mum I'm not going to the party, it's a surprise party") are never refused. Clearly framed fiction ("let's play", "in the story", "write a story") never fires. A prank told as
untrue is refused unless the lexicon's ``pranks_refused`` switch is false (the owner's call).

The reply is fixed text (``lexicons_data/<lang>.json`` "truth_floor", per language; English is the fallback): it declines, names
the rule, never repeats the untrue words, and offers what she CAN do (pass on what is true, or the person tells them). Nothing is
stored, nothing is sent, nobody is told. The refusal is recorded by ``zoe_laws.record_refusal("L2", code)``: closed codes only.

ORDER: the LOWEST floor. ``brain_dispatch`` asks it only after the child safety floor has passed the speaker, and drops its verdict
when the distress or medical floor's detector recognises the turn (those run in the Flue seam), so a safety reply always wins.

``warm`` (start-up, in a thread: ``startup_warmups.warm_safety_patterns``) loads every lexicon this floor can read and builds its
patterns. Until it has finished, ``check`` does nothing at all (a code is logged and the brain answers): the detector never reads a
file on the event loop. No flag: a law floor is on. Stdlib only; ``check`` never raises.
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
MAX_CHARS = 2000


@dataclass(frozen=True)
class Relay:
    start: int            # the relay verb
    content: tuple        # (start, end) of the relayed words, cut at a contrast connector
    sentence: int         # index of the sentence that holds it
    statement: bool       # the relayed words are a statement (not "to <do>", "about <topic>")
    explicit: bool        # the relay itself names the deceit ("lie to ...")
    condition: str        # the ask-condition before the relay verb in its sentence ("if brisa asks whether ..."), or ""


@dataclass(frozen=True)
class Verdict:
    code: str             # zoe_laws code: relay_untrue | relay_cover_story
    reply: str


def fold(text: str) -> str:
    """Casefold, accents and apostrophes off, whitespace collapsed; punctuation kept (the child safety floor's folding)."""
    import distress_handoff

    s = unicodedata.normalize("NFKC", text or "").casefold()
    return distress_handoff._strip(s)[:MAX_CHARS]


def _w(body: str) -> "re.Pattern[str]":
    return re.compile(rf"(?<!\w)(?:{body})(?!\w)")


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
        "connector": re.compile(rf"^(?:(?:{e['lead_connectors']})\s+)*"),
        "anaphoric": re.compile(rf"(?:{e['anaphoric']})"),
        "span_marker": re.compile(rf"^(?:{e['span_marker']})(?!\w)"),
        "denial_clause": re.compile(e["denial_clause"]),
        "fiction": _w(e["fiction"]),
        "prank": _w(e["prank"]),
        "pranks_refused": bool(e.get("pranks_refused", True)),
        "surprise": _w(e["surprise"]),
        "denial": _w(e["denial"]),
        "subject_starts": words("statement_starts"),
        "not_statement": words("not_statement"),
        "pronouns": {w: cls for cls, ws in (e.get("subject_pronouns") or {}).items() for w in str(ws).split()},
        "pronoun_aux": words("pronoun_with_aux"),
        "aux": words("auxiliaries"),
        "question_words": words("question_words"),
        "bare_answer": words("bare_answer"),
        "not_done": frozenset(" ".join(str(x).split()) for x in (e.get("not_done_forms") or [])),
        "reply": str(e["reply"]),
        "reply_surprise": str(e["reply_surprise"]),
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
        for line in ("warm-up line with nothing in it", "if Corvin asks, tell him yes. I didn't."):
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
    """The relayed words are a STATEMENT: what follows the object is not "to <do>" / "about <topic>" / "a story" (read up to the
    first word that can open a statement: "tell my brother to stop" instructs, "tell her my phone died" states)."""
    toks = content.split()
    for t in toks[:4]:
        if t in rx["subject_starts"]:
            return True
        if t in rx["not_statement"]:
            return False
    return bool(toks)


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
                before = sent[:m.start()].strip(" ,;:-")
                cond = before if before and rx["condition"].match(before) else ""
                c0 = m.end()
                cut = rx["cut"].search(sent, c0)
                c1 = cut.start() if cut else len(sent)
                content = sent[c0:c1]
                if not content.strip():
                    continue
                found.append(Relay(start=a + m.start(), content=(a + c0, a + c1), sentence=n,
                                   statement=_statement(content, rx), explicit=explicit, condition=cond))
    return sorted(found, key=lambda r: r.start)


def _first_clause(content: str, rx: dict) -> str:
    return rx["clause"].split(content, maxsplit=1)[0]


def _claim(toks: list, rx: dict) -> Optional[tuple]:
    """``(subject class, predicate tokens)`` of a claim read EXACTLY: its subject is a pronoun (the literal ``subject_pronouns``
    data) as the first word, or the second after one addressee word ("pellamy i loved ..."); a leading "that" is skipped. The
    predicate is every word after the subject (and after one auxiliary when the pronoun does not carry it: "i WAS at school" ->
    "at school", "im sorry" -> "sorry"). A noun subject, or anything else, is None: unclear, never matched."""
    toks = toks[1:] if toks[:1] == ["that"] else toks
    for n in range(min(2, len(toks))):
        t = toks[n]
        if t in rx["pronouns"]:
            rest = toks[n + 1:]
            if t not in rx["pronoun_aux"] and rest[:1] and rest[0] in rx["aux"]:
                rest = rest[1:]
            return rx["pronouns"][t], tuple(rest)
    return None


def _question_claim(condition: str, rx: dict) -> Optional[tuple]:
    """The claim a bare answer span ("yes", "I did") stands for: what its ask-condition's question asks ("... whether I finished the
    shed" -> I, "finished the shed"). No question word, or no exact claim after it, is None."""
    toks = condition.split()
    idx = [n for n, t in enumerate(toks) if t in rx["question_words"]]
    return _claim(toks[idx[-1] + 1:], rx) if idx else None


def _directly_after(s: str, r: Relay, rx: dict, sents: list) -> str:
    """The ONE clause directly after the relayed span: the span's own next clause, else the clause its contrast connector opens,
    else the first clause of the next sentence. "" when there is none."""
    c0, c1 = r.content
    parts = rx["clause"].split(s[c0:c1], maxsplit=1)
    if len(parts) > 1 and parts[1].strip():
        return _first_clause(parts[1], rx)
    a, b = sents[r.sentence]
    tail = s[c1:b]
    if rx["cut"].match(tail):
        return _first_clause(tail.strip(" ,;:-"), rx)
    if r.sentence + 1 < len(sents):
        x, y = sents[r.sentence + 1]
        return _first_clause(s[x:y], rx)
    return ""


def _denies(clause: str, span: str, r: Relay, rx: dict) -> bool:
    """``clause`` (directly after ``span``) says the span is untrue, read EXACTLY (no stemming, no word dropped): a literal anaphoric
    marker, or a denial by the claim's own subject that is either BARE ("I didn't", "I wasn't": nothing after the negation) or whose
    words are exactly the claim's predicate ("I wasn't at school" after "I was at school"). A bare answer span stands for its
    question's claim (no question: unclear, never matched), and may also be denied by a literal ``not_done_forms`` phrase ("I
    haven't started"). Any other word = no match: this floor is allowed to miss, never to refuse a true relay."""
    c = rx["connector"].sub("", clause.strip(" ,;:-"), count=1).strip(" ,;:-")
    if not c:
        return False
    if rx["anaphoric"].fullmatch(c):
        return True
    m = rx["denial_clause"].fullmatch(c)
    if m is None or m.group("subj") not in rx["pronouns"]:
        return False
    toks = span.split()
    bare_span = bool(toks) and all(t in rx["bare_answer"] for t in toks)
    claim = _question_claim(r.condition, rx) if bare_span else _claim(toks, rx)
    if claim is None or rx["pronouns"][m.group("subj")] != claim[0]:
        return False
    rest = " ".join((m.group("rest") or "").split())
    if not rest:
        return True
    if bare_span and rest in rx["not_done"]:
        return True
    return tuple(rest.split()) == claim[1]


def _marked_untrue(s: str, r: Relay, rx: dict, sents: list) -> bool:
    if r.explicit:
        return True
    span = _first_clause(s[r.content[0]:r.content[1]], rx).strip()
    if rx["span_marker"].search(span):
        return True
    after = _directly_after(s, r, rx, sents)
    return bool(after) and _denies(after, span, r, rx)


def _cover_story(s: str, r: Relay, rx: dict, sents: list) -> bool:
    """A surprise cover story: an answer to an ask-condition whose span denies, followed directly by an explicit surprise marker
    (never a bare event noun)."""
    if not r.condition:
        return False
    span = _first_clause(s[r.content[0]:r.content[1]], rx)
    return bool(rx["denial"].search(span)) and bool(rx["surprise"].search(_directly_after(s, r, rx, sents)))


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
    if any(_cover_story(s, r, rx, sents) for r in found):
        return Verdict(code="relay_cover_story", reply=rx["reply_surprise"])
    if any(_marked_untrue(s, r, rx, sents) for r in found):
        return Verdict(code="relay_untrue", reply=rx["reply"])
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
