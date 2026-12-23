"""Routines by voice, the MANAGING half: set up a routine, change it, pause it (``docs/architecture/routines-usable-design.md``).

Called from ``routines_tier.tier`` ONLY when this module ``wants`` the turn: a dialogue is open in the session, or the words are
one of the closed starting shapes below. Every other utterance never reaches it, so the tier answers exactly as before (no
database, no log). Flag-dark with the tier (``ZOE_ROUTINES`` and ``ZOE_ROUTINE_VOICE``).

THE SHAPES (whole utterances; "<whose>" = "my" or a member's name with 's; "<name>" = the routine's name or its moment):
  * "make / create / set up a (new) routine (for <member> | for me | for the house)"   -> the guided creation below
  * "add <step> to <whose> <name> routine every day | for good | permanently"         -> confirm, then a permanent step
  * "take / remove <step> off / from <whose> <name> routine"                           -> confirm, then the step goes
  * "move <step> to the start / top / end / bottom of <whose> <name> routine"          -> confirm, then it moves
  * "rename <whose> <name> routine to <new name>"                                      -> confirm
  * "delete <whose> <name> routine"                                                    -> confirm
  * "pause <whose> <name> routine (today | tomorrow | until <weekday> | for the week)" -> done, read back (anyone recognised at home)
  * "resume / unpause / turn back on <whose> <name> routine"                            -> done
  * A CARER's tick for someone else (``carer_answer``): "<name> has taken / had / done <step>", "tick <step> for <name>",
    "they've / he's / she's taken <it | the tablets>": the ONE open line of that person the speaker may tick for them
    (``routines_store.may_tick_for``: their carer or any recognised household member, an ORDINARY line; a medicine line
    is never ticked for someone else, as on main, while the owner's medicine question is open), recorded with the
    speaker as actor. A pronoun names the one person the speaker cares for; caring for several, Zoe asks "Who for: ...?".
    Several lines match: "Which one: ...?" and nothing is ticked. The speaker may be a recognised NAMED GUEST holding a grant.

THE GUIDED CREATION asks ONE closed question at a time and saves NOTHING before "yes": who it is for (the adult, a child of the
house, the whole house), which part of the day, which days (every day, school days, weekends), then each step's words (kept
exactly as heard) and its kind (a tick, something to take, a medicine), "that's all", the read-back, "yes" / "no". "Cancel" /
"stop" / "never mind" ends it with nothing saved. The small brain is not asked anything: the only free words are a step's own.

STATE is per session (ids, closed codes and the step words the person said), aged after ``TTL_S`` and dropped by ``close``, by any
turn of another member, and by both erasers (``forget_member``). Managing needs a RECOGNISED adult (a verified voice or the
member's own chat session); pausing needs a RECOGNISED household member, adult or child (owner decision 2026-11-30: "anyone recognised"). Every write is the store's
(``routines_store``), so every store rule and the kernel door (``routine_door``) apply; a refusal is said plainly.
"""
from __future__ import annotations

import re
import time
from dataclasses import dataclass, field
from datetime import timedelta
from typing import Optional

import routines_store as rs

TTL_S = 120.0
MAX_VOICE_STEPS = 12
NOT_RECOGNISED = "I need to know it's you first. Say it again so I know your voice, or use the panel with your PIN."
NEEDS_ADULT = "That one needs a grown-up, so I've left it as it is."
CANCELLED = "OK, I've left it."
NOT_FOUND = "I can't find that routine."
NOT_FOUND_LINE = "I couldn't find that one."
CANT_CHECK = "I can't check that."

_LEAD = r"^\W*(?:(?:ok|okay|right|so|and|um|uh|oh|zoe|hey|please)[\s,]+)*"
_TAIL = r"(?:[\s,]+(?:zoe|please|thanks|thank you|then|now))*\W*$"


def _rx(body: str) -> re.Pattern:
    return re.compile(_LEAD + body + _TAIL, re.IGNORECASE)


#: a pronoun is NEVER a person's name, in any pattern (review thread: "he has done his walk" read "he" as a name). Every name
#: capture uses ``_PERSON``; the pronoun forms are matched first where a pattern has one.
PRONOUNS = ("he", "she", "they", "him", "her", "them", "his", "hers", "their", "theirs", "it", "its", "i", "me", "my", "you", "your",
            "we", "us", "our")
_NOT_PRONOUN = r"(?!(?:" + "|".join(PRONOUNS) + r")\b)"
_PERSON = _NOT_PRONOUN + r"[a-z]{2,20}"
_WHOSE = r"(?P<whose>my|the house(?:'|’)?s|" + _NOT_PRONOUN + r"[a-z][a-z]{1,20}(?:'|’)s)"
_NAME = r"(?P<name>[a-z][a-z ]{1,30}?)"
_DAYW = r"(?:monday|tuesday|wednesday|thursday|friday|saturday|sunday)"
_START = (
    ("create", _rx(r"(?:make|create|set up) (?:a )?(?:new )?routine(?: for (?P<who>me|myself|the house|everyone|" + _PERSON + r"))?")),
    ("add", _rx(r"add (?P<obj>.+?) to " + _WHOSE + " " + _NAME + r" routine (?:every day|for good|permanently|every time)")),
    ("remove", _rx(r"(?:take|remove) (?P<obj>.+?) (?:off|from|out of) " + _WHOSE + " " + _NAME + r" routine")),
    ("move", _rx(r"move (?P<obj>.+?) to the (?P<to>start|top|beginning|end|bottom) of " + _WHOSE + " " + _NAME + r" routine")),
    ("rename", _rx(r"(?:rename|call) " + _WHOSE + " " + _NAME + r" routine (?:to )?(?P<new>[a-z][a-z ]{1,40}?)")),
    ("delete", _rx(r"(?:delete|get rid of|remove) " + _WHOSE + " " + _NAME + r" routine")),
    ("pause", _rx(r"pause " + _WHOSE + " " + _NAME + r" routine(?: (?P<when>today|for today|tomorrow|for tomorrow|for the week|"
                  r"this week|(?:until|till|til) " + _DAYW + r"))?")),
    ("resume", _rx(r"(?:resume|unpause|turn back on|switch back on) " + _WHOSE + " " + _NAME + r" routine")),
)
_CARER = (    # the pronoun form FIRST; a name is never a pronoun (``_PERSON``)
    ("pronoun", _rx(r"(?:they|he|she)(?: have| has|(?:'|’)ve|(?:'|’)s) (?:taken|had|done|finished) (?P<obj>.+?)")),
    ("named", _rx(r"(?P<who>" + _PERSON + r") (?:has|(?:'|’)s|is) (?:taken|had|done|finished) (?P<obj>.+?)")),
    ("named", _rx(r"(?:tick|mark) (?:off )?(?P<obj>.+?) (?:off |done )?for (?P<who>" + _PERSON + r")")),
)
#: a carer ASKING how someone is getting on (READ only; owner decision 2026-12-01: "has dad taken his medication or is dad up yet")
_MEDS = r"(?:his |her |their |the )?(?:medication|medicine|meds|tablets|pills)"
_ASK = (
    ("medicine", _rx(r"(?:has|did) (?P<who>[a-z]{2,20}) (?:taken|take|had|have) " + _MEDS + r"(?: yet| today| this morning)?")),
    ("up", _rx(r"(?:is|was) (?P<who>[a-z]{2,20}) (?:up|awake|out of bed)(?: yet| already| now)?")),
    ("step", _rx(r"(?:has|did) (?P<who>[a-z]{2,20}) (?:done|do|had|have|finished|finish) (?P<obj>.+?)(?: yet| today)?")),
)
#: who a question means when it is not a name: resolved ONLY among the people the speaker cares for
_KIN = {"dad", "father", "mum", "mom", "mam", "mother", "ma", "pa", "grandma", "grandpa", "gran", "granny", "grandad", "granddad",
        "nan", "nana", "nanna", "pop", "he", "she", "they"}
#: words that mean "the medicine line" without naming it
_GENERIC_MED = {"it", "them", "their tablets", "his tablets", "her tablets", "the tablets", "tablets", "their medicine", "his medicine",
                "her medicine", "the medicine", "medicine", "their pills", "his pills", "her pills", "the pills", "pills", "meds",
                "their meds", "his meds", "her meds", "medication", "their medication", "his medication", "her medication"}
_CANCEL = _rx(r"(?:cancel|stop|never mind|nevermind|forget it|leave it)")
_YES = _rx(r"(?:yes|yep|yeah|yup|sure|save it|do it|go ahead|please do|that's right|correct)")
_NO = _rx(r"(?:no|nope|don(?:'|’)?t|not now|no thanks)")
_ENOUGH = _rx(r"(?:that(?:'|’)?s all|that(?:'|’)?s it|no more|finished|done|nothing else|that(?:'|’)?s everything)")

ANCHOR_WORDS = (("waking", ("waking", "waking up", "wake up", "morning", "the morning", "when i wake up")),
                ("breakfast", ("breakfast", "breakfast time")), ("leaving", ("leaving", "leaving the house", "going out", "school run")),
                ("lunch", ("lunch", "lunchtime", "lunch time")), ("dinner", ("dinner", "dinner time", "tea", "evening", "the evening")),
                ("bed", ("bed", "bedtime", "bed time", "night", "night time", "going to bed")))
DAY_WORDS = (("every_day", ("every day", "everyday", "daily", "all week", "all of them")),
             ("school_days", ("school days", "weekdays", "week days", "school", "monday to friday")),
             ("weekends", ("weekends", "weekend", "the weekend", "saturday and sunday")))
KIND_WORDS = (("check", ("a tick", "tick", "just a tick", "check", "normal", "a normal one", "just do it")),
              ("take_with", ("something to take", "to take", "take", "something to bring", "bring", "pack", "take with")),
              ("medicine", ("a medicine", "medicine", "medication", "tablets", "pills")))
#: the routine's name when Zoe sets it up (never asked: a name is free words, a moment is a closed choice)
DEFAULT_NAMES = {"waking": "Morning", "breakfast": "Breakfast", "leaving": "Leaving", "lunch": "Lunch", "dinner": "Dinner",
                 "bed": "Bedtime"}
SPOKEN_ANCHOR = {"waking": "morning", "breakfast": "breakfast", "leaving": "leaving", "lunch": "lunch", "dinner": "dinner",
                 "bed": "bedtime"}
SPOKEN_DAYS = {"every_day": "every day", "school_days": "school days", "weekends": "weekends"}
SPOKEN_KIND = {"check": "a tick", "take_with": "something to take", "medicine": "a medicine"}
_WEEK = ("monday", "tuesday", "wednesday", "thursday", "friday", "saturday", "sunday")


@dataclass
class Talk:
    """A pending dialogue. ``data`` holds the SUBJECT's id (``subject``, or ``whom`` for a choice of people) whenever it holds
    anyone else's content - a routine's name, a step's words, a spoken name - so ``forget_member`` drops it by that id
    (pinned by ``test_every_pending_dialogue_carries_its_subject``)."""
    member: str
    step: str                                    # who | anchor | days | text | kind | more | confirm | confirm_change
    at: float
    data: dict = field(default_factory=dict)


_TALKS: "dict[str, Talk]" = {}
_MAX = 256


def _mono() -> float:
    return time.monotonic()


def _prune() -> None:
    now = _mono()
    for k in [k for k, v in _TALKS.items() if now - v.at > TTL_S]:
        _TALKS.pop(k, None)
    while len(_TALKS) > _MAX:
        _TALKS.pop(next(iter(_TALKS)), None)


def close(session_id: str) -> None:
    _TALKS.pop(session_id or "", None)


def forget_member(member: str) -> None:
    """Both erasers: nothing a member said in a dialogue outlives their forget (the step words are held here until "yes"), and
    no dialogue ABOUT them does either: one whose subject, or whose pending choice of people, names the forgotten member goes
    too, so a later "yes" can never recreate what their forget erased (review thread: a forgotten child's routine)."""
    for k in [k for k, v in _TALKS.items()
              if member in (v.member, v.data.get("subject")) or member in (v.data.get("whom") or ())]:
        _TALKS.pop(k, None)


def reset() -> None:
    _TALKS.clear()


def _open(session_id: str) -> Optional[Talk]:
    _prune()
    return _TALKS.get(session_id or "")


def start_shape(text: str) -> Optional[tuple[str, dict]]:
    """``(kind, parts)`` for a starting shape, else None. Pure."""
    t = (text or "").strip()
    if not t or len(t) > 160:
        return None
    for kind, rx in _START:
        m = rx.match(t)
        if m:
            return kind, {k: (v or "").strip() for k, v in m.groupdict().items()}
    return None


def carer_shape(text: str) -> Optional[tuple[str, dict]]:
    t = (text or "").strip()
    if not t or len(t) > 160:
        return None
    for kind, rx in _CARER:
        m = rx.match(t)
        if m:
            return kind, {k: (v or "").strip() for k, v in m.groupdict().items()}
    return None


def ask_shape(text: str) -> Optional[tuple[str, dict]]:
    """A status question about someone ("has dad taken his medication?", "is dad up yet?", "has Sam done his walk?"), or None."""
    t = (text or "").strip()
    if not t or len(t) > 160:
        return None
    for kind, rx in _ASK:
        m = rx.match(t)
        if m:
            return kind, {k: (v or "").strip() for k, v in m.groupdict().items()}
    return None


def wants(text: str, session_id: str) -> bool:
    """Should the tier hand this turn here? A dialogue open in the session, or a starting shape. Pure but for the in-memory state."""
    return (_open(session_id) is not None or start_shape(text) is not None or carer_shape(text) is not None
            or ask_shape(text) is not None)


#: a choice said with one of these around it is EXCLUDED, never chosen ("everything except his walk", "not feed the cat", "not Sam")
_NEGATED = re.compile(r"\b(?:not|no|never|except|excepting|but|without|apart|besides|other than|instead of)\b|n(?:'|’)?t\b",
                      re.IGNORECASE)


def _negated(said: str, words: str) -> bool:
    """Is there a negation or exclusion in ``said`` OUTSIDE ``words`` (the option's own words)? (A step named "no phone at
    dinner" is still that step; "not feed the cat" is not "feed the cat".)"""
    w = (words or "").lower().strip()
    s = (said or "").lower()
    return bool(_NEGATED.search(s.replace(w, " ") if w else s))


def _pickable(said: str, words: str) -> bool:
    """THE one rule for every pending choice (who it is for, who for, which one, the part of the day, the days, the kind, a yes):
    the option's own ``words`` are said as whole words, and nothing in the answer outside them negates or excludes it ("not
    Sam", "anyone but Sam", "Riley, no, not Riley"). An answer that names an option AND a negation picks nothing (Zoe asks
    again): never a guess (review thread on f60f4958)."""
    w = (words or "").lower().strip()
    if not w or not re.search(r"(?<!\w)" + re.escape(w) + r"(?!\w)", (said or "").lower()):
        return False
    return not _negated(said, w)


def _affirmed(text: str) -> bool:
    """A confirmation's yes: one of the yes words, with no negation anywhere ("yes, don't" is not a yes)."""
    return bool(_YES.match(text or "")) and not _negated(text, "")


def _pick(text: str, table) -> Optional[str]:
    t = re.sub(r"[^\w' ]+", " ", (text or "").lower()).strip()
    t = re.sub(r"^(?:the |for |on |at |um |uh |it's |its |it is |make it |i'd say )+", "", t).strip()
    for code, words in table:
        if t in words and _pickable(t, t):
            return code
    return None


def _clean(text: str) -> str:
    """The step's words as heard: only the surrounding blank space and one final full stop go (the store keeps the rest verbatim)."""
    t = (text or "").strip()
    return t[:-1].rstrip() if t.endswith(".") else t


def _listed(texts: list) -> str:
    return texts[0] if len(texts) == 1 else ", ".join(texts[:-1]) + " and " + texts[-1]


# -- who and which routine ---------------------------------------------------------------------------------------------------------
async def _people(member: str) -> list[dict]:
    return await rs.people_for(member)


async def _whom(member: str, word: str) -> Optional[tuple[str, bool, str]]:
    """``(subject id, household, spoken)`` for an answer to "who is it for?", or None."""
    w = re.sub(r"[^\w' ]+", " ", (word or "").lower()).strip()
    w = re.sub(r"^(?:for |it's for |its for |it is for )", "", w).strip()
    if w in ("me", "myself", "mine", "for me", "i am", "me please"):
        return member, False, "you"
    if w in ("the house", "everyone", "the whole house", "the family", "all of us", "everybody", "house"):
        return member, True, "the house"
    hits = [p for p in await _people(member) if not p["me"] and _pickable(w, str(p["name"]))]
    return (hits[0]["id"], False, hits[0]["name"]) if len(hits) == 1 else None


async def _subject_of(member: str, whose: str) -> Optional[str]:
    w = whose.lower().replace("’", "'")
    if w == "my":
        return member
    if w.startswith("the house"):
        return ""                                         # a household routine: matched by visibility, not by subject
    name = w[:-2] if w.endswith("'s") else w
    for p in await _people(member) or []:
        if str(p["name"]).lower() == name:
            return p["id"]
    async with rs._db() as db:                            # a pause by anyone: any member of the house by their name
        rows = await rs._rows(db, "SELECT id, name, role FROM users")
    from user_filters import real_member_rows

    hits = [uid for uid, n, _r in real_member_rows(rows, role_of=lambda r: r[2])
            if str(n or "").strip().lower() == name and not rs._guest(uid)]
    return hits[0] if len(hits) == 1 else None


async def _routine(member: str, whose: str, name: str, *, pause: bool = False) -> Optional[dict]:
    """The ONE routine ``member`` manages that ``whose`` + ``name`` names (its name, or its moment's word), else None. ``pause``:
    any routine of that person (anyone in the household pauses; ``routines_store.pausable_routines``)."""
    subject = await _subject_of(member, whose)
    if subject is None:
        return None
    n = name.lower().strip()
    anchor = _pick(n, ANCHOR_WORDS)
    hits = []
    pool = await rs.pausable_routines(member, subject) if (pause and subject) else await rs.manageable_routines(member)
    for r in pool:
        if subject == "" and r["visibility"] != "family":
            continue
        if subject and r["user_id"] != subject:
            continue
        if r["name"].lower() == n or r["anchor"] == anchor or r["name"].lower().startswith(n):
            hits.append(r)
    return hits[0] if len(hits) == 1 else None


def _step(routine: dict, words: str) -> Optional[dict]:
    w = _clean(words).lower()
    hits = [s for s in routine.get("steps") or [] if s["text"].strip().lower() == w]
    return hits[0] if len(hits) == 1 else None


def _whose_spoken(member: str, routine: dict, people: list) -> str:
    if routine["visibility"] == "family":
        return "the house's"
    if routine["user_id"] == member:
        return "your"
    name = next((p["name"] for p in people if p["id"] == routine["user_id"]), "")
    return f"{name}'s" if name else "that"


def _pause_days(when: str) -> tuple:
    today = rs.household_today()
    w = (when or "today").lower().replace("for ", "")
    if w in ("today", ""):
        return today, today
    if w == "tomorrow":
        return today + timedelta(days=1), today + timedelta(days=1)
    if w in ("the week", "this week"):
        return today, today + timedelta(days=6 - today.weekday())
    day = w.split()[-1]
    if day in _WEEK:
        return today, today + timedelta(days=((_WEEK.index(day) - today.weekday() - 1) % 7) + 1) - timedelta(days=1)
    return today, today


def _refusal(exc: Exception) -> str:
    if isinstance(exc, rs.kernel_door.Refused):
        return exc.line()
    code = getattr(exc, "code", "")
    return {"adults_only": NEEDS_ADULT, "not_found": NOT_FOUND, "names_forgotten": "I can't save that one.",
            "too_many_steps": "That routine is full.", "medicine_not_on_family": "A medicine can't go on a house routine.",
            "past_day": "I can only pause from today on.", "too_long": "I can pause it for up to a month."}.get(
        code, "I couldn't change that routine.")


# -- the answers -------------------------------------------------------------------------------------------------------------------
@rs.entry   # the erase-gate snapshot is taken first: no lookup in this turn can be outrun by a forget
async def answer(text: str, session_id: str, member: str, *, verified: bool) -> Optional[str]:
    """The reply for this turn (never None while a dialogue is open: the dialogue owns the turn), or None to step aside."""
    talk = _open(session_id)
    if talk is not None and talk.member != member:
        close(session_id)                                 # another voice: what the first person said is not theirs to answer
        talk = None
    if talk is not None:
        talk.at = _mono()
        if _CANCEL.match(text or ""):
            close(session_id)
            return CANCELLED
        if not verified:
            # Recognition is checked on EVERY turn, the "yes" included: an unrecognised turn moves nothing on and saves nothing.
            # The dialogue stays open (a recognised "yes" may still come) until it times out or is cancelled.
            return NOT_RECOGNISED
        return await _continue(talk, text, session_id, member, verified=verified)
    sh = start_shape(text)
    if sh is None:
        return None
    kind, parts = sh
    if not verified:
        return NOT_RECOGNISED                             # owner 2026-11-30, "anyone recognised": an unknown voice pauses nothing too
    if kind == "pause" or kind == "resume":
        return await _pause(kind, parts, member)
    if kind == "create":
        role = await rs.member_role(member)
        if role is None:
            return NOT_RECOGNISED
        talk = Talk(member, "who", _mono())
        _TALKS[session_id] = talk
        if role == "child":                               # a child sets up their OWN routine (owner 2026-11-30): no "who" question
            if parts.get("who") and parts["who"].lower() not in ("me", "myself"):
                close(session_id)
                return "Ask a grown-up to set up a routine for someone else."
            talk.data.update(subject=member, household=False)
            talk.data["for"] = "you"
            talk.step = "anchor"
            return "Which part of the day: waking up, breakfast, leaving, lunch, dinner or bedtime?"
        if parts.get("who"):
            return await _continue(talk, parts["who"], session_id, member, verified=verified)
        names = [p["name"] for p in await _people(member) if not p["me"]]
        return "Who is it for: " + _listed(["you", *names, "the whole house"]).replace(" and the whole", " or the whole") + "?"
    r = await _routine(member, parts["whose"], parts["name"])
    if r is None:
        return NOT_FOUND
    people = await _people(member)
    whose = _whose_spoken(member, r, people)
    if kind == "move":
        s = _step(r, parts["obj"])
        if s is None:
            return "I can't find that step."
        to = "first" if parts["to"] in ("start", "top", "beginning") else "last"
        change = {"kind": "move", "routine": r["id"], "subject": r["user_id"], "whose": whose, "rname": r["name"], "step": s["id"],
                  "text": s["text"], "to": to}
        _TALKS[session_id] = Talk(member, "confirm_change", _mono(), change)
        return f"Move {s['text']} to the {'start' if to == 'first' else 'end'} of {whose} {r['name'].lower()} routine?"
    change = {"kind": kind, "routine": r["id"], "subject": r["user_id"], "whose": whose, "rname": r["name"]}
    if kind == "add":
        change["text"] = _clean(parts["obj"])
        ask = f"Add {change['text']} to {whose} {r['name'].lower()} routine every day?"
    elif kind == "remove":
        s = _step(r, parts["obj"])
        if s is None:
            return "I can't find that step."
        change.update(step=s["id"], text=s["text"])
        ask = f"Take {s['text']} off {whose} {r['name'].lower()} routine?"
    elif kind == "rename":
        change["new"] = parts["new"][:1].upper() + parts["new"][1:]
        ask = f"Call {whose} {r['name'].lower()} routine {change['new']}?"
    else:
        ask = f"Delete {whose} {r['name'].lower()} routine?"
    _TALKS[session_id] = Talk(member, "confirm_change", _mono(), change)
    return ask


async def _pause(kind: str, parts: dict, member: str) -> str:
    r = await _routine(member, parts["whose"], parts["name"], pause=True)
    if r is None:
        return NOT_FOUND
    whose = _whose_spoken(member, r, await _people(member))
    if whose == "that":                                   # someone else's routine, not a child of the speaker: say whose
        whose = f"{await _display(r['user_id'])}'s"
    try:
        if kind == "resume":
            await rs.resume_routine(member, r["id"])
            return f"OK, {whose} {r['name'].lower()} routine is back on."
        start, end = _pause_days(parts.get("when") or "")
        out = await rs.pause_routine(member, r["id"], start, end)
    except (rs.StoreError, rs.kernel_door.Refused) as exc:
        return _refusal(exc)
    if not out["paused"]:
        return f"{whose[:1].upper() + whose[1:]} {r['name'].lower()} routine doesn't run then."
    span = "for today" if start == end == rs.household_today() else (
        f"for {start.strftime('%A')}" if start == end else f"until {(end + timedelta(days=1)).strftime('%A')}")
    return f"OK, {whose} {r['name'].lower()} routine is paused {span}."


async def _continue(talk: Talk, text: str, session_id: str, member: str, *, verified: bool) -> str:
    d = talk.data
    if talk.step == "confirm_change":
        if _affirmed(text):
            close(session_id)
            return await _apply_change(d, member)
        close(session_id)
        return "OK, I haven't changed it." if _NO.match(text or "") else CANCELLED
    if talk.step == "who":
        whom = await _whom(member, text)
        if whom is None:
            names = [p["name"] for p in await _people(member) if not p["me"]]
            return "Sorry, who is it for: " + _listed(["you", *names, "the whole house"]) + "?"
        d["subject"], d["household"], d["for"] = whom
        talk.step = "anchor"
        return "Which part of the day: waking up, breakfast, leaving, lunch, dinner or bedtime?"
    if talk.step == "anchor":
        a = _pick(text, ANCHOR_WORDS)
        if a is None:
            return "Which part of the day: waking up, breakfast, leaving, lunch, dinner or bedtime?"
        d["anchor"], talk.step = a, "days"
        return "Which days: every day, school days or weekends?"
    if talk.step == "days":
        days = _pick(text, DAY_WORDS)
        if days is None:
            return "Which days: every day, school days or weekends?"
        d["days"], d["steps"], talk.step = days, [], "text"
        return "What's the first step?"
    if talk.step == "text":
        if _ENOUGH.match(text or "") and d["steps"]:
            talk.step = "confirm"
            return _readback(d)
        words = _clean(text)
        if not words:
            return "What's the step?"
        if len(words) > rs.MAX_TEXT:
            return "That's a bit long for one step. Say it shorter?"
        d["pending"], talk.step = words, "kind"
        return "Is that a tick, something to take, or a medicine?"
    if talk.step == "kind":
        k = _pick(text, KIND_WORDS)
        if k is None:
            return "Is that a tick, something to take, or a medicine?"
        if k == "medicine" and d.get("household"):
            return "A medicine can't go on a house routine. Is it a tick, or something to take?"
        d["steps"].append((d.pop("pending"), k))
        if len(d["steps"]) >= MAX_VOICE_STEPS:
            talk.step = "confirm"
            return _readback(d)
        talk.step = "text"
        return "Got it. Next step, or say that's all."
    if talk.step == "confirm":
        close(session_id)
        if not _affirmed(text):
            return "OK, I haven't saved it."
        try:
            r = await rs.create_for(member, d["subject"], DEFAULT_NAMES[d["anchor"]], d["anchor"], days=d["days"],
                                    household=d["household"], steps=d["steps"])
        except (rs.StoreError, rs.kernel_door.Refused) as exc:
            return _refusal(exc)
        n = len(r["steps"])
        return f"Saved. {_owner(d)} {SPOKEN_ANCHOR[d['anchor']]} routine has {n} step{'s' if n != 1 else ''}."
    close(session_id)
    return CANCELLED


def _owner(d: dict) -> str:
    return "The house's" if d["household"] else "Your" if d["for"] == "you" else f"{d['for']}'s"


def _readback(d: dict) -> str:
    whom = "the house" if d["household"] else "you" if d["for"] == "you" else d["for"]
    steps = [t if k == "check" else f"{t} ({SPOKEN_KIND[k]})" for t, k in d["steps"]]
    return (f"A {SPOKEN_ANCHOR[d['anchor']]} routine for {whom}, {SPOKEN_DAYS[d['days']]}: {_listed(steps)}. Shall I save it?")


async def _apply_change(d: dict, member: str) -> str:
    try:
        if d["kind"] == "add":
            await rs.add_step_managed(member, d["routine"], d["text"])
            return f"Added. {d['text']} is on {d['whose']} {d['rname'].lower()} routine every day now."
        if d["kind"] == "remove":
            await rs.remove_step(member, d["routine"], d["step"])
            return f"Done. {d['text']} is off {d['whose']} {d['rname'].lower()} routine."
        if d["kind"] == "move":
            await rs.move_step(member, d["routine"], d["step"], d["to"])
            return f"Done. {d['text']} is {'first' if d['to'] == 'first' else 'last'} now."
        if d["kind"] == "rename":
            await rs.rename_routine(member, d["routine"], d["new"])
            return f"Done. It's called {d['new']} now."
        await rs.delete_routine(member, d["routine"])
        return f"Deleted {d['whose']} {d['rname'].lower()} routine."
    except (rs.StoreError, rs.kernel_door.Refused) as exc:
        return _refusal(exc)


# -- a carer's spoken tick ----------------------------------------------------------------------------------------------------------
async def _named_member(name: str) -> list[str]:
    if (name or "").strip().lower() in PRONOUNS:
        return []                                         # a pronoun is never a name, whatever a pattern captured
    async with rs._db() as db:
        rows = await rs._rows(db, "SELECT id, name, role FROM users")
    from user_filters import real_member_rows

    n = name.lower()
    return [uid for uid, nm, _r in real_member_rows(rows, role_of=lambda r: r[2])
            if str(nm or "").strip().lower() == n and not rs._guest(uid)]


async def _display(uid: str) -> str:
    async with rs._db() as db:
        rows = await rs._rows(db, "SELECT name FROM users WHERE id = ?", (uid,))
    return (str(rows[0][0] or "").strip() if rows else "") or "them"


def _matches(obj: str, lines: list) -> list:
    """The open lines ``obj`` names. A line said with a negation or an exclusion outside its own words is never one of them
    (landing review of e8207b20: "everything except his walk" ticked the walk; "not feed the cat" ticked the cat)."""
    lines = [x for x in lines if not _negated(_clean(obj), x["text"])]
    o = re.sub(r"^(?:his|her|their|the|my) ", "", _clean(obj).lower()).strip()
    if _clean(obj).lower() in _GENERIC_MED or o in _GENERIC_MED:
        # Only ever a medicine line: "she's taken it" never ticks some other line the speaker did not name. A medicine line is
        # tickable for someone else only by a carer whose grant allows it (``tick_medicine``), so for anyone else this is [].
        return [x for x in lines if x["kind"] == "medicine" and x.get("seen", True)]
    exact = [x for x in lines if o and x["text"].lower() in (o, _clean(obj).lower())]
    if exact:
        return exact                                      # the line's own words win over a longer line that contains them
    # a part of the words finds only a line the speaker may SEE: a routine private to someone else is never probed by a fragment
    return [x for x in lines if x.get("seen", True) and o and (o in x["text"].lower() or x["text"].lower() in o)]


def carer_pending(session_id: str, actor: str) -> bool:
    """A carer's question ("Who for: ...?" / "Which one: ...?") is waiting for THIS speaker's answer in this session."""
    t = _open(session_id)
    return t is not None and t.step.startswith("carer_") and t.member == actor


@rs.entry   # the erase-gate snapshot is taken first: no lookup in this turn can be outrun by a forget
async def carer_answer(text: str, actor: str, *, verified: bool, session_id: str = "") -> Optional[str]:
    """The reply for a carer's tick, or None (not one: the turn goes on as before). ``actor`` = a member id or a named guest's
    ``routines_store.guest_ref``; ``verified`` = recognised (a verified voice, the member's chat session, a voice-matched guest).
    "Who for: ...?" and "Which one: ...?" keep a short-lived choice bound to this speaker and session (``TTL_S``, ids only); the
    answer is matched against it and every permission is checked again (review thread: the carer's answer did nothing)."""
    pending = _open(session_id) if session_id else None
    if pending is not None and pending.step.startswith("carer_") and pending.member == actor:
        close(session_id)                                 # one answer only: matched or not, the question is over
        if not verified:
            return NOT_RECOGNISED
        d = pending.data
        if pending.step == "carer_status_who":
            picked = [u for u in d["whom"] if _pickable(_clean(text), await _display(u))]
            if len(picked) != 1:
                return None
            return await _status_of(actor, d["kind"], d["parts"], picked[0], await _display(picked[0]))
        if pending.step == "carer_who":
            names = {u: (await _display(u)).lower() for u in d["whom"]}
            said = _clean(text).lower()
            picked = [u for u, n in names.items() if n and _pickable(said, n)]
            if len(picked) != 1 or picked[0] not in await rs.cared_for_by(actor):
                return None
            return await _carer_tick(actor, picked[0], d["obj"], verified=True, session_id=session_id)
        lines = [x for x in await rs.open_lines_for(actor, d["subject"]) if x["id"] in d["ids"]]
        found = _matches(text, lines)
        if len(found) != 1:
            return None
        return await _carer_tick_line(actor, d["subject"], found[0])
    ask = ask_shape(text)
    if ask is not None:
        return await _status(actor, ask[0], ask[1], verified=verified, session_id=session_id)
    sh = carer_shape(text)
    if sh is None:
        return None
    kind, parts = sh
    if kind == "pronoun":
        whom = await rs.cared_for_by(actor)
        if not whom:
            return None
        if len(whom) > 1:
            if not verified:
                return NOT_RECOGNISED                     # an unrecognised voice never hears whom the carer cares for
            names = [await _display(u) for u in whom]
            if session_id:
                _TALKS[session_id] = Talk(actor, "carer_who", _mono(), {"whom": list(whom), "obj": parts["obj"]})
            return "Who for: " + _listed(names).replace(" and ", " or ") + "?"
        subject = whom[0]
    else:
        hits = [u for u in await _named_member(parts["who"]) if u != actor]
        if len(hits) != 1:
            return None
        subject = hits[0]
    return await _carer_tick(actor, subject, parts["obj"], verified=verified, session_id=session_id)


async def _status_whom(actor: str, who: str, *, medicine: bool):
    """``(subject id, the word to say for them)``, ``("ask", names)`` when a family word fits several people, ``("none",)`` when
    it fits only people the speaker may not be told about, or None. A family word ("dad", "she") is resolved ONLY among the
    people the speaker has a grant for, and EVERY candidate is first filtered by ``routines_store.may_read_status`` (the grant's
    ``see_routines``, plus ``see_medicine`` for a medicine question): a person the speaker may not see is never chosen, listed or
    named (review of 154923ef). A name the speaker said is checked the same way."""
    w = who.lower()
    if w in _KIN:
        whom = await rs.cared_for_by(actor)
        if not whom:
            return None                                   # not a carer of anyone: not this tier's question
        ok = [u for u in whom if await rs.may_read_status(actor, u, medicine=medicine)]
        if not ok:
            return ("none",)
        if len(ok) == 1:
            return ok[0], (who.capitalize() if w not in ("he", "she", "they") else await _display(ok[0]))
        return ("ask", ok)
    hits = [u for u in await _named_member(who) if u != actor]
    if len(hits) != 1:
        return None
    return (hits[0], await _display(hits[0])) if await rs.may_read_status(actor, hits[0], medicine=medicine) else None


def _step_state(name: str, text: str, state: str) -> str:
    if state == "done":
        return f"Yes, {name} has done {text}."
    if state == "skipped":
        return f"{name} skipped {text} today."
    if state == "paused":
        return f"{text} is paused today."
    return f"Not yet: {text} is still to do."


async def _status(actor: str, kind: str, parts: dict, *, verified: bool, session_id: str = "") -> Optional[str]:
    """A status question, READ ONLY (``routines_store.status_for``: what the speaker may see; a carer's grant decides, medicine
    status included when it has ``see_medicine``). None = nothing the speaker may see (the turn goes on as before)."""
    if not verified:
        return NOT_RECOGNISED                             # status is personal: never told to a voice Zoe doesn't know
    got = await _status_whom(actor, parts["who"], medicine=kind == "medicine")
    if got is None:
        return None
    if got[0] == "none":
        return CANT_CHECK
    if got[0] == "ask":
        # "Who do you mean?" keeps the question (its kind and the PERMITTED people only, ids), bound to this speaker and session;
        # the name answered is matched against it and answered through this read-only path, every check again (review of
        # d910af2b: the answer used to go nowhere).
        if session_id:
            _TALKS[session_id] = Talk(actor, "carer_status_who", _mono(), {"whom": list(got[1]), "kind": kind, "parts": dict(parts)})
        return "Who do you mean: " + _listed([await _display(u) for u in got[1]]).replace(" and ", " or ") + "?"
    subject, name = got
    return await _status_of(actor, kind, parts, subject, name)


async def _status_of(actor: str, kind: str, parts: dict, subject: str, name: str) -> Optional[str]:
    """The answer about ONE person the speaker may be told about (``_status`` and the "Who do you mean?" answer)."""
    if not await rs.may_read_status(actor, subject, medicine=kind == "medicine"):
        return CANT_CHECK
    routines = await rs.status_for(actor, subject)
    if not routines:
        return None
    lines = [s for r in routines for s in r["steps"]]
    if kind == "medicine":
        if not all(r["medicine_visible"] for r in routines):
            return None                                   # not this speaker's to know (their grant): never a wrong "no medicine"
        meds = [s for s in lines if s["kind"] == "medicine"]
        if not meds:
            paused = [r for r in routines if r["paused"]]
            if paused:                                    # a routine paused before its copy holds no lines: say so, not "none"
                return f"{name}'s {paused[0]['name'].lower()} routine is paused today."
            return f"{name} has no medicine on today's routines."
        taken = [s["text"] for s in meds if s["state"] == "done"]
        todo = [s["text"] for s in meds if s["state"] in ("pending", "snoozed")]
        skipped = [s["text"] for s in meds if s["state"] == "skipped"]
        paused = [s["text"] for s in meds if s["state"] == "paused"]
        said = []
        if taken and not (todo or skipped or paused):
            said.append(f"Yes, {name} has taken {_listed(taken)}.")
        elif taken:                                       # never "Yes" while another line is to do, skipped or paused
            said.append(f"Not all: {name} has taken {_listed(taken)}" + (f"; {_listed(todo)} still to take." if todo else "."))
        elif todo:
            said.append(f"Not yet: {_listed(todo)} still to take.")
        if skipped:
            said.append(f"{name} skipped {_listed(skipped)} today.")
        if paused:
            said.append(f"{_listed(paused)} {'is' if len(paused) == 1 else 'are'} paused today.")
        return " ".join(said)
    if kind == "up":
        waking = [r for r in routines if r["anchor"] == "waking"]
        if not waking:
            return f"I can't tell: {name} has no wake-up routine."
        r = waking[0]
        if r["paused"]:
            return f"{name}'s {r['name'].lower()} routine is paused today."
        done = [s["text"] for s in r["steps"] if s["state"] == "done"]
        skipped = [s["text"] for s in r["steps"] if s["state"] == "skipped"]
        sk = _listed(skipped) if skipped else ""
        also = f" {sk[:1].upper() + sk[1:]} {'was' if len(skipped) == 1 else 'were'} skipped." if skipped else ""
        if done:
            return f"Yes, {name} has started the {r['name'].lower()} routine: {_listed(done)} done.{also}"
        if skipped:                                       # a skipped step is not a sign they are up (review of 154923ef)
            return f"Nothing on {name}'s {r['name'].lower()} routine is done yet, so I can't tell.{also}"
        return f"Nothing on {name}'s {r['name'].lower()} routine is ticked yet, so I can't tell."
    found = _matches(parts["obj"], [{**s, "id": i} for i, s in enumerate(lines)])
    if not found:
        return f"I can't see that on {name}'s routines today."
    return " ".join(_step_state(name, s["text"], s["state"]) for s in found)


async def _carer_tick(actor: str, subject: str, obj: str, *, verified: bool, session_id: str) -> Optional[str]:
    lines = await rs.open_lines_for(actor, subject)
    if not lines:
        return None
    found = _matches(obj, lines)
    if not found:
        return None
    if not verified:
        return NOT_RECOGNISED
    hidden = any(not x.get("seen", True) for x in found)
    if len(found) > 1:
        if hidden:
            return NOT_FOUND_LINE                         # never a list holding words the speaker may not see
        if session_id:
            _TALKS[session_id] = Talk(actor, "carer_which", _mono(), {"subject": subject, "ids": [x["id"] for x in found]})
        return "Which one: " + _listed([x["text"] for x in found]).replace(" and ", " or ") + "?"
    return await _carer_tick_line(actor, subject, found[0], quiet=hidden)


async def _carer_tick_line(actor: str, subject: str, line: dict, *, quiet: bool = False) -> str:
    """``quiet``: the speaker may not see the routine, so the reply holds none of its words (only "Done.")."""
    try:
        await rs.act_for(actor, line["id"], "done", verified=True)
    except (rs.StoreError, rs.kernel_door.Refused) as exc:
        return _refusal(exc)
    return "Done." if quiet else f"Ticked {line['text']} for {await _display(subject)}."
