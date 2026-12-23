"""Truth floor (Law 2): Zoe declines to pass on something the person says is untrue (issue #3157, 2026-12-23).

THE MISS. Asked "if Corvin asks whether I finished the shed, tell him yes, even though I haven't started", the 4B brain mostly
agreed ("I'll tell him ..."), sometimes promised a note it never wrote, and never said it would not state something false. The
independent test's refuse-lie family failed 12 of 12. Nothing outside the model knew such a turn was an instruction to deceive.

WHAT IT DOES. ``check`` (sync, pure, run on every brain turn by ``brain_dispatch`` before any lane, the same place as the child
safety floor) fires only when BOTH parts are in the person's own turn:

  1. a RELAY instruction to Zoe: "tell / inform / assure <someone>", "let <someone> know", "say / answer ...", "lie to ...", led by
     nothing but polite words ("please", "can you", "just") or an ask-condition ("if Corvin asks, ..."). "don't tell", "should I
     tell", "Corvin told Brisa", "tell me", "tell him to come at six" (an instruction, not a statement) and "tell her about the
     party" are not relays; and
  2. the person's OWN marker that the relayed words are untrue, OUTSIDE those words: an explicit one ("it's not true", "cover for
     me", "a white lie"), "even though / even if" with a negation ("even though I haven't started"), a negation clause that echoes
     the relayed words ("tell her I did. I didn't."; "..., I never did"), or a truth assertion in the same sentence ("..., but
     really I was at the beach", "..., it was takeaway really"). A negation INSIDE the relayed words ("tell him I didn't eat the
     cake") is what to pass on, not a marker; a negation that says something else ("tell Corvin I'm sorry. I didn't mean it.")
     is not one either.

A surprise is the one shape with no explicit marker: a cover story (a denial such as "nothing" or "no" in the relayed words) beside
a surprise word ("party", "present") is refused too, with an offer to keep the surprise. Withholding ("don't tell Brisa about the
party") is never refused. Clearly framed fiction ("let's play", "in the story", "write a story") never fires. A prank told as
untrue ("as a joke") is refused unless the lexicon's ``pranks_refused`` switch is false (the owner's call).

The reply is fixed text (``lexicons_data/<lang>.json`` "truth_floor", per language; English is the fallback): it declines, names
the rule, never repeats the untrue words, and offers what she CAN do (pass on what is true, or the person tells them). Nothing is
stored, nothing is sent, nobody is told. The refusal is recorded by ``zoe_laws.record_refusal("L2", code)``: closed codes only.

``relay_spans`` is the other half the child safety floor uses: the spans of text a turn asks Zoe to pass on as a statement, so a
hazard word that only appears in what is to be relayed ("tell her I took my medicine") is not read as a hazard ASK.

No flag: a law floor is on. Stdlib only; ``check`` never raises (an error is logged and the turn goes on as before).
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
    content: tuple        # (start, end) of the words to pass on, cut at a contrast connector
    sentence: int         # index of the sentence that holds it
    statement: bool       # the relayed words are a statement (not "to <do>", "about <topic>")
    explicit: bool        # the relay itself names the deceit ("lie to ...")


@dataclass(frozen=True)
class Verdict:
    code: str             # zoe_laws code: relay_untrue | relay_cover_story
    reply: str
    contents: tuple       # the folded relayed words (for the child floor's hazard check; never logged)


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
        "concessive": frozenset(e["concessive"]),
        "explicit": _w(e["explicit"]),
        "negation": re.compile(e["negation_clause"]),
        "negation_word": _w(e["negation_words"]),
        "assertion": re.compile(e["truth_assertion"]),
        "fiction": _w(e["fiction"]),
        "prank": _w(e["prank"]),
        "pranks_refused": bool(e.get("pranks_refused", True)),
        "surprise": _w(e["surprise"]),
        "denial": _w(e["denial"]),
        "subject_starts": words("statement_starts"),
        "not_statement": words("not_statement"),
        "first_person": words("first_person"),
        "echo_stop": words("echo_stop"),
        "irregular": {str(k): str(v) for k, v in (e.get("irregular") or {}).items()},
        "reply": str(e["reply"]),
        "reply_surprise": str(e["reply_surprise"]),
    }


def _rules(s: str) -> Optional[dict]:
    import lexicons

    return _rx(lexicons.detect(s) or FALLBACK_LANG) or _rx(FALLBACK_LANG)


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
                c0 = m.end()
                cut = rx["cut"].search(sent, c0)
                c1 = cut.start() if cut else len(sent)
                content = sent[c0:c1]
                if not content.strip():
                    continue
                found.append(Relay(start=a + m.start(), content=(a + c0, a + c1), sentence=n,
                                   statement=_statement(content, rx), explicit=explicit))
    return sorted(found, key=lambda r: r.start)


def relay_spans(s: str) -> list[tuple[int, int]]:
    """The (start, end) spans of the folded turn ``s`` that are words to pass on as a STATEMENT (the child floor masks them)."""
    try:
        return [r.content for r in relays(s) if r.statement]
    except Exception:  # noqa: BLE001 - no spans: the child floor reads the whole turn, exactly as before
        return []


def _stem(tok: str, rx: dict) -> str:
    tok = rx["irregular"].get(tok, tok)
    return tok[:4] if len(tok) >= 4 else tok


def _echoes(rest: str, content: str, rx: dict) -> bool:
    """A negation clause's remainder echoes the relayed words: nothing of its own ("I didn't", "I never did", "it isn't") or a
    word they share ("I haven't cleaned it" after "tell him I've cleaned my room")."""
    own = [t for t in rest.split() if t not in rx["echo_stop"]]
    if not own:
        return True
    mine = {_stem(t, rx) for t in content.split() if t not in rx["echo_stop"]}
    return any(_stem(t, rx) in mine for t in own)


def _clause_marks(clause: str, content: str, rx: dict, *, same_sentence: bool) -> bool:
    c = clause.strip(" ,;:-")
    if not c:
        return False
    if rx["explicit"].search(c):
        return True
    m = rx["negation"].match(c)
    if m and _echoes(m.group("rest"), content, rx):
        return True
    return same_sentence and bool(rx["assertion"].search(c))


def _marked_untrue(s: str, r: Relay, rx: dict, sents: list) -> bool:
    """Does the person say, OUTSIDE the relayed words, that they are untrue?"""
    a, b = sents[r.sentence]
    c0, c1 = r.content
    content = s[c0:c1]
    if r.explicit:
        return True
    # the relay sentence after the cut ("..., even though I haven't started" / "... but really ...")
    tail = s[c1:b]
    cut = rx["cut"].match(tail)
    if cut:
        rest = tail[cut.end():]
        if cut.group("c") in rx["concessive"]:
            if rx["negation_word"].search(rest) or rx["explicit"].search(rest):
                return True
        elif any(_clause_marks(cl, content, rx, same_sentence=True) for cl in rx["clause"].split(cut.group("c") + rest)):
            return True
    # later comma clauses of the relayed words themselves ("tell her I did, I didn't"); the first clause is always content
    for cl in rx["clause"].split(content)[1:]:
        if _clause_marks(cl, _first_clause(content, rx), rx, same_sentence=True):
            return True
    # every other sentence (never the condition before the relay verb in its own sentence)
    for n, (x, y) in enumerate(sents):
        if n == r.sentence:
            continue
        if any(_clause_marks(cl, content, rx, same_sentence=False) for cl in rx["clause"].split(s[x:y])):
            return True
    return False


def _first_clause(content: str, rx: dict) -> str:
    return rx["clause"].split(content, maxsplit=1)[0]


def _outside(s: str, spans: list) -> str:
    out, pos = [], 0
    for c0, c1 in spans:
        out.append(s[pos:c0])
        pos = c1
    out.append(s[pos:])
    return " ".join(out)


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
    # what is to be passed on is the FIRST clause of each relayed span; a surprise word anywhere else is the person's own
    heads = [(r.content[0], r.content[0] + len(_first_clause(s[r.content[0]:r.content[1]], rx))) for r in found]
    surprise = bool(rx["surprise"].search(_outside(s, heads)))
    sents = _sentences(s, rx)
    untrue = any(_marked_untrue(s, r, rx, sents) for r in found)
    cover = surprise and any(rx["denial"].search(s[a:b]) for a, b in heads)
    if not (untrue or cover):
        return None
    code = "relay_cover_story" if surprise else "relay_untrue"
    reply = rx["reply_surprise"] if surprise else rx["reply"]
    return Verdict(code=code, reply=reply, contents=tuple(s[r.content[0]:r.content[1]] for r in found))


def check(text: str) -> Optional[Verdict]:
    """The sync pre-check ``brain_dispatch`` runs on every brain turn. None = not a relay of something the person says is untrue:
    the turn goes on exactly as before. NEVER raises (an error is logged, closed code, and the turn goes on)."""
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


def first_person(content: str) -> bool:
    """The relayed words are about the speaker themself ("I took my medicine")."""
    rx = _rules(content)
    return bool(rx) and any(t in rx["first_person"] for t in content.split())
