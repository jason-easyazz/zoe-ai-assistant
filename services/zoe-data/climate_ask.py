"""What a person's own words ASK of a climate unit: which power-affecting commands their turn backs.

The brain's home tool sometimes adds ``mode: cool`` (or ``off``, or a fan speed) to a plain "set the temperature to 23". A mode
sent to a unit that is off turns it on, so a mode / fan slot is sent only when the person's words asked for it (live 2026-12-06:
every temperature request started the unit). This module reads a turn's text ONCE, when the turn is noted, and keeps only the
ask tokens below - never the words.

Tokens: ``power_on`` ("turn it on", "switch on the aircon", "start the aircon"), ``off`` ("turn it off"), a mode by name
(``cool`` / ``heat`` / ``dry`` / ``fan_only`` / ``auto``: "put it on cool", "heat mode", "set it to dry") and ``fan_speed:<speed>``
("fan on low", "low fan"). Every ask is about the CLIMATE unit ("it", "the aircon", "my heater"), never another device: "set the lights to cool" and
"put the fan on low" (which fan?) back nothing; "put it on cool", "set the aircon fan to low" do. A word merely mentioned is no ask: "it's cold, set it to 22" and "the fan is noisy" give nothing.

Fail closed: a turn that holds ANY negation ("don't", "not", "never", "without", "no need") backs nothing at all - "do not, under
any circumstances, turn it on; set it to 22" must never read as an ask to turn it on, and no scope rule for negation is safe
enough to send a command on. The temperature still goes; the person can ask again in plain words.

Which turns have a say: a turn that is about the climate but asks for no command ("set it to 22", "make it warmer", or any
negated turn about it) carries the one marker ``about``: it backs nothing and VETOES, because its own set-point call may be the
one that arrives. A turn about something else ("what time is it", "stop") carries nothing and is ignored - answered,
interrupted or still in flight, it can produce no climate call.

Pure: no I/O, no state. English only (a turn in another language backs nothing, so nothing is added to its set point).
"""
from __future__ import annotations

import re

_NEGATION_RX = re.compile(
    r"\b(?:no|nope|nah|not|never|neither|nor|none|nothing|nobody|cannot|cant|wont|dont|doesnt|didnt|shouldnt|wouldnt|couldnt|mustnt|isnt"
    r"|arent|wasnt|without|instead of|rather than|stop|avoid|refuse)\b|n't\b", re.IGNORECASE)
# "it" / "that", or a CLIMATE thing by name ("the den aircon", "my heater"): "turn on the lights and set the aircon to 22" asks
# for the lights, not for the unit to run
_CLIMATE_NOUN = r"(?:air ?con(?:ditioner|ditioning)?|a ?c|unit|heater|heating|cooling|climate|heat pump|split system)"
_THING = rf"(?:it|that|(?:the|my|our)\s+(?:[a-z']+\s+){{0,3}}?{_CLIMATE_NOUN})"
_POWER_ON_RX = re.compile(
    rf"\b(?:turn|switch|power|pop)\s+{_THING}\s+on\b(?!\s+(?:the|my|our|a|an|in|at(?!\s+\d)|to(?!\s+\d)|cool|heat|dry|fan|auto|low|medium|high)\b)"
    rf"|\b(?:turn|switch|power)\s+on\s+{_THING}\b"
    rf"|\b(?:enable|activate)\s+{_THING}\b"
    rf"|\b(?:start|run|fire up)\s+(?:the |my |our )?(?:[a-z']+ )?{_CLIMATE_NOUN}\b",
    re.IGNORECASE)
_OFF_RX = re.compile(rf"\b(?:turn|switch|power|shut)\s+{_THING}\s+off\b|\b(?:turn|switch|power)\s+off\s+{_THING}\b", re.IGNORECASE)
# A mode or a fan speed is ASKED only inside a COMMAND ABOUT THE CLIMATE UNIT: a command verb, then the unit ("it" / "that" /
# a climate thing by name), then - within the same clause, with no "is" / "was" / "because" / "but" ... in between - "on | to |
# into | in <mode>" ending the clause. A description is not a command ("the aircon is in cool mode; set it to 22"), and a
# command about another device is not about the unit ("set the lights to cool and set the aircon to 22").
_VERB = r"\b(?:put|set|switch|turn|change|make|run|keep|pop)\b"
_SAME_CLAUSE = r"(?:(?!\b(?:is|are|was|were|been|it's|its|that's|because|since|but|when|while|if|though|as)\b)[^.?!;,]){0,40}?"
_END = r"(?=\s*(?:mode\b|at\b|and\b|please\b|with\b|then\b|[.,;!?]|$))"
_MODE_WORDS = {"cool": r"cool(?:ing)?", "heat": r"heat(?:ing)?", "dry": r"dry", "fan_only": r"fan(?: only)?", "auto": r"auto(?:matic)?"}
_MODE_RX = {
    mode: re.compile(rf"{_VERB}\s+{_THING}\b{_SAME_CLAUSE}\b(?:on|to|into|in)\s+{words}{_END}", re.IGNORECASE)
    for mode, words in _MODE_WORDS.items()
}
_MODE_RX["fan_only"] = re.compile(
    rf"{_VERB}\s+{_THING}\b{_SAME_CLAUSE}\b(?:on|to|into|in)\s+fan(?: only)?(?=\s*(?:mode\b|please\b|[.,;!?]|$))", re.IGNORECASE)
#: the fan speeds a person can ask for by name; the token carries the speed ("fan_speed:low"), so "low" never backs "high"
FAN_SPEEDS = ("low", "medium", "high", "auto", "quiet")
_SPEED = "(" + "|".join(FAN_SPEEDS) + ")"
# the UNIT's fan: "its fan", "the aircon fan", "the fan on it" - a bare "the fan" may be a ceiling fan and backs nothing
_UNIT_FAN = rf"(?:its\s+fan|{_THING}(?:'s)?\s+fan|the\s+fan\s+on\s+{_THING})"
_FAN_SPEED_RX = re.compile(rf"{_VERB}\s+{_UNIT_FAN}(?: speed)?\s+(?:on|to|at|up to|down to)\s+{_SPEED}\b", re.IGNORECASE)

#: A turn that is ABOUT the climate (or could be: it names a climate thing, a temperature word, a two-digit number, a fan, or
#: tells "it" / "that" to do something) but asks for no power-affecting command carries this one marker. Such a turn can still
#: produce a climate tool call (its set point), so it must not be spoken for by another turn's "turn it on": it VETOES. A turn
#: about something else entirely ("what time is it", interrupted or not) carries nothing and is ignored - it can produce no
#: climate call, so it has no say (review on #2829: an unrelated interrupted turn used to veto the next explicit ask).
ABOUT = "about"
_ABOUT_RX = re.compile(
    rf"\b{_CLIMATE_NOUN}\b|\b(?:temperature|temp|degrees?|thermostat|fan|warm(?:er)?|cool(?:er)?|hot(?:ter)?|cold(?:er)?|heat|chilly|freezing|stuffy|humid)\b"
    r"|°|\b\d{2}\b|\b(?:put|set|switch|turn|change|make|run|keep|pop|bump|crank|drop|raise|lower)\b[^.?!;]{0,30}?\b(?:it|that)\b", re.IGNORECASE)
#: every token a turn can back
TOKENS = frozenset({"power_on", "off", *_MODE_WORDS, *(f"fan_speed:{s}" for s in FAN_SPEEDS)})
#: the tool's mode slot -> the token that backs it
MODE_TOKEN = {"cool": "cool", "heat": "heat", "dry": "dry", "fan": "fan_only", "fan_only": "fan_only", "auto": "auto",
              "heat_cool": "auto", "off": "off"}


def asks(text: str) -> frozenset:
    """The ask tokens of one turn's words. A turn that holds any negation, or that is about the climate but asks for no command,
    is ``{ABOUT}`` alone (it backs nothing and vetoes); a turn about something else is empty (it has no say)."""
    said = (text or "").replace("’", "'").replace("‘", "'")
    if not said.strip():
        return frozenset()
    if _NEGATION_RX.search(said):
        # fail closed: no scope rule for negation is safe enough, so a negated turn about the climate backs nothing and vetoes.
        # A negation about nothing of the climate's ("stop", "no thanks", "not now") can produce no climate call: no say.
        return frozenset({ABOUT}) if _ABOUT_RX.search(said) else frozenset()
    out = {mode for mode, rx in _MODE_RX.items() if rx.search(said)}
    if _POWER_ON_RX.search(said):
        out.add("power_on")
    if _OFF_RX.search(said):
        out.add("off")
    for m in _FAN_SPEED_RX.finditer(said):
        out.add("fan_speed:" + next(g for g in m.groups() if g).lower())
    if not out and _ABOUT_RX.search(said):
        out.add(ABOUT)
    return frozenset(out)


def _with_a_say(turns: list) -> list:
    """The noted turns that can have produced a climate call: every one but the turns about something else (empty)."""
    return [t for t in (turns or []) if t]


def backs_mode(mode: str, turns: list) -> bool:
    """Do ALL the noted turns back this mode slot? Each must ask for the mode by name, or (for a mode that runs the unit) ask
    for it to be turned on without naming a different mode. No noted turn = nothing is backed."""
    token = MODE_TOKEN.get(mode)
    turns = _with_a_say(turns)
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
    turns = _with_a_say(turns)
    return token in TOKENS and bool(turns) and all(token in t for t in turns)
