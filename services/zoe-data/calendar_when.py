"""The DATE said in a calendar add ("March 5", "Friday the 5th of March", "5/3/2027", 2027-03-05): PURE, no I/O, no clock.

``read(text, today)`` has one honest outcome per sentence, so a date that was said never silently becomes today (issue 3119):

* ``NONE``   no calendar date was said (a weekday, "tomorrow" or nothing: the caller's own rules apply);
* ``READ``   one real day, in ``day``. A date with no year is in ``today``'s year, as it always was for "5 March";
* ``ASK``    a date was said that does not exist ("31 February") or is not one day ("March 5 to 8"): nothing may be written;
* ``UNSURE`` words that name a day only in part ("the 14th", "in March", "5/3"): asked about unless the sentence also names the
  day another way. ``nth`` is the day number of "the 14th" ("Friday the 14th" stands when that Friday IS the 14th).

``line`` is what Zoe says for ASK / UNSURE. ``cut(text)`` drops exactly the date words that were recognised from a title.
Numeric dates follow the household order (``date_locale``). Only calendar CREATES use this; reads and moves keep their parser.
"""
from __future__ import annotations

import re
from dataclasses import dataclass
from datetime import date
from typing import Optional

import date_locale

NONE, READ, ASK, UNSURE = "none", "read", "ask", "unsure"

_MONTHS = {name.lower(): i for i, name in enumerate(date_locale.MONTHS, 1)}
_MONTHS.update({name[:3].lower(): i for i, name in enumerate(date_locale.MONTHS, 1)}, sept=9)
_FULL = "|".join(m.lower() for m in date_locale.MONTHS)
_MON = "|".join(sorted(_MONTHS, key=len, reverse=True))
_UNITS = ("first", "second", "third", "fourth", "fifth", "sixth", "seventh", "eighth", "ninth")
_ORDINALS = {w: i for i, w in enumerate(_UNITS + (
    "tenth", "eleventh", "twelfth", "thirteenth", "fourteenth", "fifteenth", "sixteenth", "seventeenth", "eighteenth",
    "nineteenth", "twentieth"), 1)}
_ORDINALS.update({f"twenty {w}": 20 + i for i, w in enumerate(_UNITS, 1)}, thirtieth=30)
_ORDINALS["thirty first"] = 31
_WORD = "|".join(w.replace(" ", r"[\s-]") for w in sorted(_ORDINALS, key=len, reverse=True))
_WEEKDAY = (r"(?<!\bgood )(?<!\bblack )(?:(?:next|this|coming)\s+)?"
            r"(?:monday|tuesday|wednesday|thursday|friday|saturday|sunday)")
_LEAD = rf"(?:\bon\s+)?(?:\b{_WEEKDAY}(?:\s*,\s*|\s+))?"
_YEAR = r"(?:(?:\.?,?\s+|[/-])(?P<y>(?:19|20)\d{2})\b(?!:))?"
_CLOCK_NEXT = r"(?!:\d|\s*(?:[ap]\.?m\b|o'?\s?clock\b))"      # "March 5pm": the 5 is a time
_STOPS = r"(?=\s*(?:$|[,.!?;]|\d|(?:at|to|in|on|from|for|with|please|thanks)\b))"      # "April first at 3", not "April first aid"

_DAY_MONTH = re.compile(
    rf"(?<![\w/.$]){_LEAD}(?:\bthe\s+)?(?<![\w:/.$])(?P<d>\d{{1,2}}(?:st|nd|rd|th)?|(?:{_WORD})(?=\s+of\b))"
    rf"(?:(?:\s+of)?\s+|\s?[/-]\s?)(?P<m>{_MON})\b{_YEAR}", re.IGNORECASE)
_MONTH_DAY = re.compile(
    rf"(?<![\w/.$-]){_LEAD}(?:\bthe\s+)?\b(?P<m>{_MON})(?:\.?\s+(?:the\s+)?|\s?[/-]\s?)"
    rf"(?P<d>\d{{1,2}}(?:st|nd|rd|th)?\b{_CLOCK_NEXT}|(?:{_WORD})\b{_STOPS}){_YEAR}", re.IGNORECASE)
_ISO = re.compile(rf"{_LEAD}\b(?P<y>\d{{4}})-(?P<m>\d{{1,2}})-(?P<d>\d{{1,2}})\b", re.IGNORECASE)
_NUMERIC = re.compile(rf"(?<![\w/.$:-]){_LEAD}(?<![\w/.$:-])(?P<n>\d{{1,2}}(?P<s>[/.-])\d{{1,2}}(?:(?P=s)(?:\d{{4}}|\d{{2}})))(?![\w/:-]|\.\d)",
                      re.IGNORECASE)
_SLASH = re.compile(rf"(?<![\w/.$:-])(?P<lead>{_LEAD})(?<![\w/.$:-])(?P<n>\d{{1,2}}/\d{{1,2}})(?![\w/]){_STOPS}", re.IGNORECASE)
_NTH = re.compile(
    rf"(?<![\w$]){_LEAD}(?:\bthe\s+(?P<a>\d{{1,2}}(?:st|nd|rd|th))|(?:(?<=\bon )|(?<=day )|(?<=day, ))(?P<b>\d{{1,2}}(?:st|nd|rd|th))"
    rf"|(?<=\bon )the\s+(?P<w>{_WORD}))\b(?:{_STOPS}|(?=\s+of\s+(?:the|this|next)\s+month\b))", re.IGNORECASE)
_IN_MONTH = re.compile(rf"\bin\s+(?:{_FULL})\b(?!['\u2019-])", re.IGNORECASE)
# what makes a neighbour date part of a span of days: "March 5 to 8", "5 - 8 March", "5th and 6th of March"
_JOIN = r"(?:-|\u2013|\u2014|to|till?|until|through|and|or|&)"
_SPAN_AFTER = re.compile(rf"\s*{_JOIN}\s*(?:the\s+)?\d{{1,2}}(?:st|nd|rd|th)?\b(?![:/]){_CLOCK_NEXT}", re.IGNORECASE)
_SPAN_BEFORE = re.compile(rf"(?<![\w:])\d{{1,2}}(?:st|nd|rd|th)?\s*{_JOIN}\s*(?:the\s+)?$", re.IGNORECASE)
_CLOCK_BEFORE = re.compile(r"(?:\b(?:at|to|till?|until)|-)\s*$", re.IGNORECASE)      # "at 12 March 5": the 12 is a time

MORE_THAN_ONE = "I heard more than one date, so I haven't added it. Which day should I use?"
NOT_ONE_DAY = "I couldn't tell the exact day, so I haven't added it. What day should I use?"


@dataclass(frozen=True)
class Said:
    kind: str = NONE
    day: Optional[date] = None
    line: str = ""
    nth: int = 0


@dataclass(frozen=True)
class _Found:
    start: int
    end: int
    day: Optional[date]      # None: no such day
    said: str
    month_first: bool = False


def _number(token: str) -> int:
    digits = re.match(r"\d+", token)
    return int(digits.group()) if digits else _ORDINALS.get(re.sub(r"[\s-]+", " ", token.lower()), 0)


def _day(year: int, month: int, day: int) -> Optional[date]:
    try:
        return date(year, month, day)
    except ValueError:
        return None


def _written(m: "re.Match[str]", today: date) -> _Found:
    month, number, year = _MONTHS[m.group("m").lower()], _number(m.group("d")), m.group("y")
    said = date_locale.render_date(number, month, int(year) if year else None)
    if not year and (month, number) == (2, 29):
        said += f" in {today.year}"
    return _Found(m.start(), m.end(), _day(int(year or today.year), month, number), said,
                  month_first=m.start("m") < m.start("d"))


def _explicit(text: str, today: date) -> "list[_Found]":
    """Every full date in the words, left to right; where two readings share words, one of them ("at 12 March 5" is March 5)."""
    out = [_written(m, today) for m in _DAY_MONTH.finditer(text) if not (
        _CLOCK_BEFORE.search(text[:m.start("d")]) and _MONTH_DAY.match(text, m.start("m")))]
    # looked for only in the words the day-first dates left: in "5 March 9 to 5" the 9 is a time
    rest = _blank(text, out)
    out += [_written(m, today) for m in _MONTH_DAY.finditer(rest)]
    for m in _ISO.finditer(text):
        y, mo, d = (int(m.group(g)) for g in "ymd")
        said = date_locale.render_date(d, mo, y) if 1 <= mo <= 12 else m.group().split()[-1]
        out.append(_Found(m.start(), m.end(), _day(y, mo, d), said))
    for m in _NUMERIC.finditer(text):
        if m.group("s") == "." and not re.search(r"\d{4}$", m.group("n")):
            continue      # "3.14.15" is a version, not a date
        out.append(_numeric(m, today))
    for m in _SLASH.finditer(text):
        if m.group("lead").strip() and not _idiom(m.group("n")):      # "on 5/3", "Friday 5/3"
            out.append(_numeric(m, today))
    return sorted(out, key=lambda f: f.start)


def _numeric(m: "re.Match[str]", today: date) -> _Found:
    nd = date_locale.parse_numeric_date(m.group("n"), purpose="future")
    return _Found(m.start(), m.end(), _day(nd.year or today.year, nd.month, nd.day) if nd else None, m.group("n"))


def _idiom(token: str) -> bool:
    return tuple(int(n) for n in token.split("/")) in date_locale._IDIOMS


def _blank(text: str, found) -> str:
    for f in found:
        text = text[:f.start] + "\0" * (f.end - f.start) + text[f.end:]
    return text


def read(text: str, today: date) -> Said:
    text = text or ""
    found = _explicit(text, today)
    if found:
        if len({f.day or f.said for f in found}) > 1 or any(
                (f.month_first and _SPAN_AFTER.match(text, f.end)) or _SPAN_BEFORE.search(_before_number(text, f)) for f in found):
            return Said(ASK, line=MORE_THAN_ONE)
        day = found[0].day
        if day is None:
            return Said(ASK, line=f"There's no {found[0].said}, so I haven't added it. What day should I use?")
        if re.search(r"\btomorrow\b", text, re.IGNORECASE) and (day - today).days != 1:
            return Said(ASK, line=MORE_THAN_ONE)
        return Said(READ, day=day)
    m = _NTH.search(text)
    if m:
        number = m.group("a") or m.group("b") or m.group("w")
        return Said(UNSURE, nth=_number(number), line=f"Which month do you mean by the {number}? I haven't added it yet.")
    if _IN_MONTH.search(text) or any(not _idiom(s.group("n")) for s in _SLASH.finditer(text)):
        return Said(UNSURE, line=NOT_ONE_DAY)
    return Said()


def _before_number(text: str, f: _Found) -> str:
    """The words before the date's own number: "5 - 8 March" has "5 - " there. A month-first date has its month there instead."""
    number = re.search(r"\d", text[f.start:f.end])
    return text[:f.start + number.start()] if number else text[:f.start]


def spans(text: str, today: date) -> "list[tuple[int, int]]":
    """Where the words that name a date sit (a clock reading must not take a number out of one)."""
    text = text or ""
    found = _explicit(text, today)
    return [(f.start, f.end) for f in found] + [m.span() for m in _NTH.finditer(_blank(text, found))]


def cut(title: str) -> str:
    """``title`` without its date words. Which words they are does not depend on the day, so any ``today`` will do."""
    title = title or ""
    for start, end in sorted(spans(title, date(2000, 1, 1)), reverse=True):
        title = title[:start].rstrip() + title[end:]
    return title
