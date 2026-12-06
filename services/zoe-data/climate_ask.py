"""What a person's own words ASK of a climate unit: which power-affecting commands their turn backs.

The brain's home tool sometimes adds ``mode: cool`` (or ``off``, or a fan speed) to a plain "set the temperature to 23". A mode
sent to a unit that is off turns it on, so a mode / fan slot is sent only when the person's words asked for it (live 2026-12-06:
every temperature request started the unit). This module reads a turn's text ONCE, when the turn is noted, and keeps only the
ask tokens below - never the words.

Tokens: ``power_on`` ("turn it on", "switch on the aircon", "start the aircon"), ``off`` ("turn it off"), a mode by name
(``cool`` / ``heat`` / ``dry`` / ``fan_only`` / ``auto``: "put it on cool", "heat mode", "set it to dry") and ``fan_speed:<speed>``
("fan on low", "low fan"). ``power_on`` / ``off`` are about the CLIMATE unit ("it", "the aircon", "my heater"), never another device. A word merely mentioned is no ask: "it's cold, set it to 22" and "the fan is noisy" give nothing.

Fail closed: a turn that holds ANY negation ("don't", "not", "never", "without", "no need") backs nothing at all - "do not, under
any circumstances, turn it on; set it to 22" must never read as an ask to turn it on, and no scope rule for negation is safe
enough to send a command on. The temperature still goes; the person can ask again in plain words.

Pure: no I/O, no state. English only (a turn in another language backs nothing, so nothing is added to its set point).
"""
from __future__ import annotations

import re

_NEGATION_RX = re.compile(r"\b(?:no|nope|nah|don'?t|dont|do not|doesn'?t|not|never|without|instead of|rather than|stop)\b|n't\b",
                          re.IGNORECASE)
# "it" / "that", or a CLIMATE thing by name ("the den aircon", "my heater"): "turn on the lights and set the aircon to 22" asks
# for the lights, not for the unit to run
_CLIMATE_NOUN = r"(?:air ?con(?:ditioner|ditioning)?|a ?c|unit|heater|heating|cooling|climate|heat pump|split system)"
_THING = rf"(?:it|that|(?:the|my|our)\s+(?:[a-z']+\s+){{0,3}}?{_CLIMATE_NOUN})"
_POWER_ON_RX = re.compile(
    rf"\b(?:turn|switch|power|pop)\s+{_THING}\s+on\b(?!\s+(?:the|my|our|a|an|in|at|to|cool|heat|dry|fan|auto|low|medium|high)\b)"
    rf"|\b(?:turn|switch|power)\s+on\s+{_THING}\b"
    rf"|\b(?:start|run|fire up)\s+(?:the |my |our )?(?:[a-z']+ )?{_CLIMATE_NOUN}\b",
    re.IGNORECASE)
_OFF_RX = re.compile(rf"\b(?:turn|switch|power|shut)\s+{_THING}\s+off\b|\b(?:turn|switch|power)\s+off\s+{_THING}\b", re.IGNORECASE)
# A mode or a fan speed is ASKED only inside a COMMAND: a command verb, then (within the same clause, with no "is" / "was" /
# "because" / "but" ... in between) "on | to | into | in <mode>" ending the clause, or the bare "<mode> mode" as its own clause
# ("cool mode please"). A description is not a command: "the aircon is in cool mode; set it to 22" and "the high fan is noisy;
# set it to 22" ask for a temperature and nothing else.
_VERB = r"\b(?:put|set|switch|turn|change|make|run|keep|pop)\b"
_SAME_CLAUSE = r"(?:(?!\b(?:is|are|was|were|been|it's|its|that's|because|since|but|when|while|if|though|as)\b)[^.?!;,]){0,40}?"
_END = r"(?=\s*(?:mode\b|at\b|and\b|please\b|with\b|then\b|[.,;!?]|$))"
_CLAUSE_START = r"(?:^|[.;!?,]\s*|\band\s+|\bthen\s+)"
_MODE_WORDS = {"cool": r"cool(?:ing)?", "heat": r"heat(?:ing)?", "dry": r"dry", "fan_only": r"fan(?: only)?", "auto": r"auto(?:matic)?"}
_MODE_RX = {
    mode: re.compile(rf"{_VERB}{_SAME_CLAUSE}\b(?:on|to|into|in)\s+{words}{_END}|{_CLAUSE_START}{words}\s+mode\b(?=\s*(?:please\b|[.,;!?]|$))",
                     re.IGNORECASE)
    for mode, words in _MODE_WORDS.items()
}
_MODE_RX["fan_only"] = re.compile(
    rf"{_VERB}{_SAME_CLAUSE}\b(?:on|to|into|in)\s+fan(?: only)?(?=\s*(?:mode\b|please\b|[.,;!?]|$))"
    rf"|{_CLAUSE_START}fan(?: only)? mode\b(?=\s*(?:please\b|[.,;!?]|$))|{_VERB}{_SAME_CLAUSE}\b(?:just|only) the fan\b", re.IGNORECASE)
#: the fan speeds a person can ask for by name; the token carries the speed ("fan_speed:low"), so "low" never backs "high"
FAN_SPEEDS = ("low", "medium", "high", "auto", "quiet")
_SPEED = "(" + "|".join(FAN_SPEEDS) + ")"
_FAN_SPEED_RX = re.compile(rf"{_VERB}{_SAME_CLAUSE}\bfan(?: speed)?\s+(?:on|to|at|up to|down to)\s+{_SPEED}\b"
                           rf"|{_VERB}{_SAME_CLAUSE}\b(?:on|to)\s+(?:a\s+)?{_SPEED}\s+fan\b", re.IGNORECASE)

#: every token a turn can back
TOKENS = frozenset({"power_on", "off", *_MODE_WORDS, *(f"fan_speed:{s}" for s in FAN_SPEEDS)})
#: the tool's mode slot -> the token that backs it
MODE_TOKEN = {"cool": "cool", "heat": "heat", "dry": "dry", "fan": "fan_only", "fan_only": "fan_only", "auto": "auto",
              "heat_cool": "auto", "off": "off"}


def asks(text: str) -> frozenset:
    """The ask tokens of one turn's words. Empty for a turn that asks for none - or that holds any negation."""
    said = (text or "").replace("’", "'").replace("‘", "'")
    if not said.strip() or _NEGATION_RX.search(said):
        return frozenset()
    out = {mode for mode, rx in _MODE_RX.items() if rx.search(said)}
    if _POWER_ON_RX.search(said):
        out.add("power_on")
    if _OFF_RX.search(said):
        out.add("off")
    for m in _FAN_SPEED_RX.finditer(said):
        out.add("fan_speed:" + next(g for g in m.groups() if g).lower())
    return frozenset(out)


def backs_mode(mode: str, turns: list) -> bool:
    """Do ALL the noted turns back this mode slot? Each must ask for the mode by name, or (for a mode that runs the unit) ask
    for it to be turned on without naming a different mode. No noted turn = nothing is backed."""
    token = MODE_TOKEN.get(mode)
    if not token or not turns:
        return False

    def one(t: frozenset) -> bool:
        if token in t:
            return True
        return token != "off" and "power_on" in t and not (t & set(_MODE_WORDS))
    return all(one(t) for t in turns)


def backs_fan(speed: str, turns: list) -> bool:
    """Do ALL the noted turns ask for THIS fan speed? "fan on low" never backs a model's "high"."""
    token = "fan_speed:" + str(speed or "").strip().lower()
    return token in TOKENS and bool(turns) and all(token in t for t in turns)
