"""The permission record: what an admin of the house has set, as a table the doors look values up in.

Owner, 2026-11-28: "the system needs flexibility, so an admin can choose everything, not a one size fits all"; set "for each
profile and guests"; from the panel's settings, a phone, or "by an admin's voice". This module is the whole MODEL and holds no
state: the catalogue of cells, the built defaults, the invariants, ``validate`` / ``parse``, the lookup, and the impact line
for a change. Where the record is kept and who may change it is ``policy_store.py``.

IT IS ONLY A TABLE. A CELL is ``<area>.<class>``: one class of household action, taken from that area's own verbs (the
catalogue below; every door verb falls under exactly one cell, ``tests/test_policy.py``). A value is ``allow`` or ``refuse``
(``ask_adult`` is a reserved word, refused ``not_yet``). An ENTRY is one roster member (adult, child or named guest: a
PROFILE), or the one "anyone at the panel" entry: nobody identified, which is all the kernel can tell about an unrecognised
voice, a touch on the bare panel and a guest principal alike. A TEMPLATE is what every member of one role follows unless their
profile says otherwise. Only DIFFERENCES are stored:

    value(person, cell) = profiles[person][cell]  ->  templates[role][cell]  ->  the built default for that role
    value(panel, cell)  = panel[cell]  ->  a REFUSE in templates[guest][cell]  ->  the built default for the panel

Three dictionary lookups. No conditions, no expressions, no ordering between members. Two things only are not a plain
lookup, both tightening: nobody identified never has more than a guest is refused (tightening the guest template tightens
the panel; loosening it does not), and A NAMED GUEST'S GRANT HAS A LIFE (``expires``: a time, or the explicit word
``never``; a grant made with neither gets ``GUEST_LIFE``, 14 days): once it has passed, or if a guest's profile states no
life at all, the guest resolves to the "anyone at the panel" entry. With nothing stored
(``DEFAULT``) every lookup lands on the built default, and the built defaults are what each door's ``decide`` answers today
(pinned against the doors themselves, ``tests/test_policy.py``).

A cell speaks only for the HOUSEHOLD's things and for things with no owner. What belongs to a person is OWNERSHIP and stays
code in each door: a person does everything to their own things, another person's private thing is ``not_owner`` whatever a
cell says, and the adult-for-a-child rows stay where they are.

THE INVARIANTS (``INVARIANTS``) are code, not settings. A body that breaks one is refused at set time (``validate``) and, if a
row was edited by hand, gains nothing at read time (``parse`` and ``Policy.decided`` clamp it):

  1 ``panel_never``     nobody identified can never be granted what opens the house, sets devices up or sends off the
                        panels (``Cell.panel_never``); and a grant of a lock or a cover to a named child or guest counts only
                        when they are identified as strongly as an adult must be (``Cell.proof``, ``decided(strong=)``);
  2 ``forget_fixed``    forgetting is no cell's to block, and forgetting a person deletes every cell that names them;
  3 ``stop_fixed``      stopping and silencing are never refused;
  4 ``admins_only``     only an admin changes the record (``policy_store.Store``): an adult on the current roster whom the
                        roster file names an admin, speaking through a trusted surface; the surface is recorded; there is
                        always an admin while one can be known (``admins_after``);
  5 ``private_fixed``   another person's private things are not grantable: no cell exists for them, and the cells that are
                        purely a person's own (a journal, the note they write) are fixed;
  6 ``not_a_setting``   the kernel's own rules are not settings: the record has three sections and nothing else, and no
                        cell lifts ``not_in_manifest`` or any other refusal a door makes before it looks a value up;
  7 ``unknown_person``  not on the roster is nobody: never a key of the record, and ignored if found in one.

HOME. The home cells are declared here from the verbs ``home_door`` has today and are read by nothing yet; ``home_cell`` is
the ONE reader of which cell a home verb falls under, for the home area to adopt when its table reads this record.
"""
from __future__ import annotations

import json
import time
from dataclasses import dataclass

from .capability import ADULT, CHILD, GUEST, ROLES  # noqa: F401 - the roles a template is keyed by
from .door import ADULTS_ONLY, PANEL

ALLOW, REFUSE = "allow", "refuse"
VALUES = (ALLOW, REFUSE)
ASK_ADULT = "ask_adult"                  # reserved: "ask an adult first" needs a record that does not exist yet
KINDS = (ADULT, CHILD, GUEST, PANEL)     # the order of a cell's built defaults
SCHEMA = 1
MAX_BODY = 64 * 1024
MAX_CHANGES = 64
SECTIONS = ("templates", "profiles", "panel")
#: words the record will grow (per-device and per-room cells, named periods): known, and refused ``not_yet`` until then
RESERVED_SECTIONS = ("devices", "rooms", "periods")
#: cells with no verb behind them in any door today: the first such verb inherits the rule without a design round
RESERVED_CELLS = ("settings.skills", "home.whole_house", "messages.pay")
EVERY = "*"                              # in a change: every cell of that entry (only to clear them)
NEVER = "never"                          # a guest's grant with no end: said on purpose, never the default
GUEST_LIFE = 14 * 86400                  # the life of a named guest's grant when none is stated
#: which lookup decided a value (``Policy.decided``): what an "explain" view shows
PROFILE, TEMPLATE, BUILT, INVARIANT, STRICT, EXPIRED = "profile", "template", "built", "invariant", "strictest", "expired"
#: THE REFUSAL A DOOR ANSWERS, BY THE STEP THAT DECIDED IT: closed codes, so production can say what, why and one next step
#: from a table ("That's switched off for this profile. An adult can change it in Settings."). The built default's own
#: refusal keeps the door's code of today (``adults_only``): with nothing set no answer changes.
OFF_PROFILE, OFF_ROLE, NEVER_ALLOWED, DAMAGED, GUEST_EXPIRED = ("off_for_profile", "off_for_role", "never_allowed",
                                                                "settings_damaged", "guest_expired")
REFUSALS = {PROFILE: OFF_PROFILE, TEMPLATE: OFF_ROLE, BUILT: ADULTS_ONLY, INVARIANT: NEVER_ALLOWED, STRICT: DAMAGED,
            EXPIRED: GUEST_EXPIRED}
NOT_YET, MALFORMED, UNKNOWN_CELL, UNKNOWN_VALUE, TOO_LARGE = "not_yet", "malformed", "unknown_cell", "unknown_value", "too_large"
INVARIANTS = {
    "panel_never": "nobody identified is never granted what opens the house, sets devices up or sends off the panels",
    "forget_fixed": "forgetting cannot be blocked, delayed or undone by a setting",
    "stop_fixed": "stopping and silencing are never refused",
    "admins_only": "only an admin changes permissions",
    "private_fixed": "another person's private things are not grantable",
    "not_a_setting": "the kernel's own rules are not settings",
    "unknown_person": "not on the roster is nobody",
}


class Invalid(ValueError):
    """A body or a change the record does not take. ``code`` is closed: an invariant's, or one of the shape codes."""

    def __init__(self, code: str) -> None:
        super().__init__(code)
        self.code = code


@dataclass(frozen=True)
class Cell:
    """One class of household action. ``built``: the default for an adult, a child, a guest and the panel, in that order.
    ``phrase`` finishes "This lets <entry> ...". ``fixed``: an invariant's code; the cell is shown, never set. ``own``: the
    cell is about the person's OWN thing (ownership decides it; it is in the catalogue so that every verb has a row)."""
    name: str
    verbs: tuple
    built: tuple
    phrase: str
    risky: bool = False
    panel_never: bool = False
    proof: bool = False
    fixed: str | None = None
    own: bool = False

    @property
    def area(self) -> str:
        return self.name.partition(".")[0]


def _cell(name: str, verbs: str, built: str, phrase: str, **flags) -> Cell:
    return Cell(name, tuple(verbs.split()), tuple(ALLOW if c == "A" else REFUSE for c in built), phrase, **flags)


#: THE closed catalogue. Built defaults read: adult, child, guest, the panel (A allow, R refuse).
CATALOGUE = (
    _cell("lists.create", "list.create", "AAAA", "make a household list"),
    _cell("lists.items", "item.add item.remove item.tick item.edit", "AAAA", "add, tick, change and remove items on a household list"),
    _cell("lists.manage", "list.rename list.delete", "ARRR", "rename or delete a household list"),
    _cell("lists.share", "list.share", "ARRR", "change who a household list is shared with"),
    _cell("reminders.change", "reminder.create reminder.edit reminder.delete", "ARRR",
          "set, change or delete a reminder for the whole house"),
    _cell("reminders.answer", "reminder.done reminder.snooze", "AAAA", "answer a reminder for the whole house", fixed="stop_fixed"),
    _cell("alarms.set", "alarm.create alarm.edit alarm.delete", "AAAA", "set, change or delete a household alarm"),
    _cell("alarms.silence", "alarm.snooze alarm.stop", "AAAA", "snooze or stop an alarm that is ringing", fixed="stop_fixed"),
    _cell("timers.set", "timer.create timer.edit timer.cancel", "AAAA", "set, change or cancel a household timer"),
    _cell("timers.silence", "timer.stop", "AAAA", "stop a timer that is ringing", fixed="stop_fixed"),
    _cell("calendar.add", "event.create", "AAAA", "add an event to the household calendar"),
    _cell("calendar.change", "event.edit event.delete", "ARRR", "change or delete a household event someone else added"),
    _cell("notes.write", "note.create", "AAAR", "write a note of their own", fixed="private_fixed", own=True),
    _cell("notes.tidy", "note.edit note.delete", "ARRR", "change or delete a household note someone else wrote"),
    _cell("journal.write", "journal.create journal.edit journal.delete", "AAAR", "write in their own journal",
          fixed="private_fixed", own=True),
    _cell("people.add", "contact.create", "AAAA", "add a household contact"),
    _cell("people.change", "contact.edit contact.delete", "AAAR", "change or delete a household contact"),
    _cell("music.play", "music.play music.louder music.queue", "AAAA", "play music, queue it and turn it up"),
    _cell("music.library", "music.library", "AAAA", "change the music library"),
    _cell("music.quiet", "music.stop music.quieter", "AAAA", "stop the music or turn it down", fixed="stop_fixed"),
    _cell("memory.remember", "memory.remember", "AAAR", "have Zoe remember something for the whole house"),
    _cell("memory.correct", "memory.correct memory.approve", "AAAR", "correct or approve what Zoe remembers for the whole house"),
    _cell("memory.forget", "memory.forget", "AAAR", "have Zoe forget something", fixed="forget_fixed"),
    _cell("lookups.weather", "lookup.weather", "AAAA", "ask for the weather"),
    _cell("lookups.web", "lookup.web_search lookup.web_fetch", "AAAA", "look something up on the web"),
    _cell("messages.panel", "send.panel", "AAAA", "send a message to the house's panels"),
    _cell("messages.members", "send.telegram send.push", "ARRR", "send a message to another member's phone", panel_never=True),
    _cell("messages.outside", "send.external", "ARRR", "send messages to people outside the house as Zoe",
          risky=True, panel_never=True),
    _cell("routines.create", "routine.create", "AAAR", "set up a household routine"),
    _cell("routines.change", "routine.edit routine.delete", "AAAR", "change or delete a household routine that is not their own"),
    _cell("routines.change_given", "routine.edit_given routine.delete_given", "ARAR",
          "change or delete a routine someone else set up for them", own=True),
    _cell("routines.tick", "routine.tick routine.skip routine.snooze routine.undo", "AAAA", "tick the steps of a household routine",
          fixed="stop_fixed"),
    # home: declared from ``home_door``'s verbs of today (``<class>.<act>``); which cell a verb falls under is ``home_cell``
    _cell("home.lights", "", "AAAA", "turn lights on and set them"),
    _cell("home.media", "", "AAAA", "turn media players on and set them"),
    _cell("home.off", "", "AAAA", "turn a light or a media player off", fixed="stop_fixed"),
    _cell("home.switches", "", "ARAA", "use switches, plugs and fans"),
    _cell("home.climate", "", "ARAA", "use the heating and cooling"),
    _cell("home.scenes", "", "ARAA", "run scenes and scripts"),
    _cell("home.other", "", "ARRR", "use devices of any other kind"),
    _cell("home.close", "", "ARAA", "close a cover or lock a lock"),
    _cell("home.covers", "", "ARRR", "open covers, blinds and the garage door", risky=True, panel_never=True, proof=True),
    _cell("home.locks", "", "ARRR", "unlock doors", risky=True, panel_never=True, proof=True),
    _cell("home.setup", "", "ARRR", "change who can use each device", risky=True, panel_never=True),
)
CELLS = {cell.name: cell for cell in CATALOGUE}
_VERB_CELL = {verb: cell.name for cell in CATALOGUE for verb in cell.verbs}
_HOME_CLASS = {"light": "home.lights", "media": "home.media", "switch": "home.switches", "climate": "home.climate",
               "scene": "home.scenes"}


def home_cell(verb: str) -> str:
    """THE one reader of which home cell a home verb falls under (``home_door``'s ``<class>.<act>`` of today). The home area
    adopts this, and replaces its body, when its table reads the record: nothing else may spell the mapping."""
    cls, _, act = verb.partition(".")
    if cls == "level":
        return "home.setup"
    if cls in ("cover", "lock"):
        return "home.close" if act == "close" else f"home.{cls}s"
    if act == "off" and cls in ("light", "media"):
        return "home.off"
    return _HOME_CLASS.get(cls, "home.other")


def cell_of(area: str, verb: str) -> str | None:
    """The cell a door verb falls under; None when the catalogue has no row for it (a test fails first)."""
    return home_cell(verb) if area == "home" else _VERB_CELL.get(verb)


def _kind(who) -> str:
    return PANEL if who is None else who.role


class Policy:
    """One version of the record, read-only. ``who`` is a ``capability.Person`` ON THE CURRENT ROSTER (the door hands only
    those), or None for the panel: a profile kept for someone no longer on the roster is never looked up."""
    __slots__ = ("templates", "profiles", "panel", "expires", "strictest", "clock")

    def __init__(self, templates=None, profiles=None, panel=None, expires=None, *, strictest: bool = False,
                 clock=time.time) -> None:
        self.templates, self.profiles, self.panel, self.strictest = templates or {}, profiles or {}, panel or {}, strictest
        self.expires, self.clock = expires or {}, clock      # the kernel's clock (``policy_store.Store`` installs its own)

    def lapsed(self, who) -> bool:
        """Has this named guest's grant run out? A stated time that has passed; or cells with NO life stated at all (a row
        nothing here wrote: a grant is never open-ended by omission). ``never`` is the only way to have no end."""
        if who is None or who.role != GUEST:
            return False
        life = self.expires.get(who.id)
        if life == NEVER:
            return False
        if life is None:
            return bool(self.profiles.get(who.id))
        return self.clock() >= life

    def decided(self, cell: str, who, *, strong: bool = False) -> tuple:
        """``(value, step)``: the value of one cell for one entry and which lookup decided it. ``strong``: the caller has
        identified ``who`` as strongly as an adult must be to open the house (their own signed-in device, or a verified
        voice or face session); without it a child's or guest's grant of a ``proof`` cell does not count (invariant 1)."""
        spec = CELLS.get(cell)
        if spec is None:                                   # not a cell: there is nothing to allow (invariant 6)
            return REFUSE, INVARIANT
        if self.lapsed(who):                               # a guest whose grant ran out is nobody identified
            value, step = self.decided(cell, None)
            return value, EXPIRED if value == REFUSE else step
        built = spec.built[KINDS.index(_kind(who))]
        if spec.fixed:                                     # invariants 2, 3, 5: shown, never set
            return built, INVARIANT
        if self.strictest:                                 # the record could not be read: nothing is allowed by it
            return REFUSE, STRICT
        if who is None:
            value, step = self.panel.get(cell), PROFILE
            if value is None and self.templates.get(GUEST, {}).get(cell) == REFUSE:
                value, step = REFUSE, TEMPLATE             # nobody identified never has more than a guest is refused
        else:
            value, step = self.profiles.get(who.id, {}).get(cell), PROFILE
            if value is None:
                value, step = self.templates.get(who.role, {}).get(cell), TEMPLATE
        if value is None:
            return built, BUILT
        if value == ALLOW and ((who is None and spec.panel_never) or
                               (spec.proof and who is not None and who.role != ADULT and not strong)):
            return REFUSE, INVARIANT                       # invariant 1, again at read
        return (value if value in VALUES else REFUSE), step

    def value(self, cell: str, who, *, strong: bool = False) -> str:
        return self.decided(cell, who, strong=strong)[0]

    def refusal(self, cell: str, who, *, strong: bool = False) -> str | None:
        """What a door answers for this cell: None (allowed), or the closed reason code of the refusal, which names the step
        that decided it (``REFUSALS``). A refusal the built default makes keeps the door's own code of today."""
        value, step = self.decided(cell, who, strong=strong)
        return None if value == ALLOW else REFUSALS[step]

    def projection(self, who) -> dict:
        """Every cell for one entry: ``{cell: [value, step]}``. What an interface draws and a spoken answer reads."""
        return {cell: list(self.decided(cell, who)) for cell in CELLS}

    def body(self) -> dict:
        """The record as stored: the three sections, differences only (and guests' lives, when any is stated)."""
        out = {"v": SCHEMA, "templates": {r: dict(c) for r, c in sorted(self.templates.items()) if c},
               "profiles": {m: dict(c) for m, c in sorted(self.profiles.items()) if c}, "panel": dict(self.panel)}
        return {**out, "expires": dict(sorted(self.expires.items()))} if self.expires else out


DEFAULT = Policy()                       # nothing stored: every door answers what it answers today
STRICTEST = Policy(strictest=True)       # the record could not be read: every settable cell is refuse, for everyone


def _sections(raw, bad: str) -> dict:
    """The record's shape, or ``Invalid``: an object with ``v`` and the three sections, each a dict of dicts of strings.
    A key that is not a section is ``not_a_setting`` (invariant 6); a reserved one that holds anything is ``not_yet``."""
    if not isinstance(raw, dict) or raw.get("v") != SCHEMA or type(raw["v"]) is not int:
        raise Invalid(bad)
    for key in set(raw) - {"v", "expires", *SECTIONS}:
        if key not in RESERVED_SECTIONS:
            raise Invalid("not_a_setting")
        if raw[key]:
            raise Invalid(NOT_YET)
    templates, profiles, panel = (raw.get(s, {}) for s in SECTIONS)
    for entries in (templates, profiles, {PANEL: panel}):
        if not isinstance(entries, dict) or not all(
                isinstance(k, str) and isinstance(cells, dict) and all(isinstance(c, str) for c in cells)
                for k, cells in entries.items()):
            raise Invalid(bad)
    expires = raw.get("expires", {})
    if set(templates) - set(ROLES) or not isinstance(expires, dict) or not all(isinstance(k, str) for k in expires):
        raise Invalid(bad)
    return {"templates": templates, "profiles": profiles, "panel": panel, "expires": expires}


def _life(value) -> bool:
    """A guest's life as stored: a time (seconds, as the kernel's clock counts them) or the word ``never``."""
    return value == NEVER or (type(value) in (int, float) and 0 < value < 1e12)


def _check(section: str, cell: str, value) -> None:
    """One stored cell against the catalogue and the invariants a body can break."""
    spec = CELLS.get(cell)
    if spec is None:
        raise Invalid(NOT_YET if cell in RESERVED_CELLS else UNKNOWN_CELL)
    if spec.fixed:
        raise Invalid(spec.fixed)
    if value == ASK_ADULT:
        raise Invalid(NOT_YET)
    if value not in VALUES:
        raise Invalid(UNKNOWN_VALUE)
    if section == "panel" and spec.panel_never and value == ALLOW:
        raise Invalid("panel_never")


def validate(raw, people: dict) -> dict:
    """A body an admin may store, in its canonical form, or ``Invalid(code)``. ``people``: the CURRENT roster
    (``{id: Person}``). Nothing that fails here is ever written, so an unreadable row can only come from damage."""
    found = _sections(raw, MALFORMED)
    for section in SECTIONS:
        entries = {PANEL: found["panel"]} if section == "panel" else found[section]
        for key, cells in entries.items():
            if section == "profiles" and key not in people:
                raise Invalid("unknown_person")
            for cell, value in cells.items():
                _check(section, cell, value)
    for member, life in found["expires"].items():          # a life is a named guest's, and is a time or "never"
        if member not in people:
            raise Invalid("unknown_person")
        if people[member].role != GUEST or not _life(life):
            raise Invalid(MALFORMED)
    if any(people[m].role == GUEST and cells and m not in found["expires"] for m, cells in found["profiles"].items()):
        raise Invalid(MALFORMED)                           # a guest's grant always states its life (``apply`` does)
    body = Policy(**found).body()
    if len(json.dumps(body, separators=(",", ":"))) > MAX_BODY:
        raise Invalid(TOO_LARGE)
    return body


def parse(raw) -> Policy:
    """The policy a STORED row states. A row whose shape cannot be read (not JSON, an unknown ``v``, a key that is not a
    section) raises ``Invalid``: the caller answers with ``STRICTEST``. Inside a readable row nothing is trusted: a cell the
    catalogue does not hold or holds as fixed is dropped, a value that is not ``allow`` is ``refuse``, and a grant an
    invariant forbids is ``refuse``. So a row edited by hand gains nothing."""
    if isinstance(raw, (str, bytes)):
        try:
            raw = json.loads(raw)
        except (ValueError, RecursionError):
            raise Invalid(MALFORMED) from None
    found = _sections(raw, MALFORMED)

    def clean(cells: dict, panel: bool = False) -> dict:
        return {cell: ALLOW if value == ALLOW and not (panel and CELLS[cell].panel_never) else REFUSE
                for cell, value in cells.items() if cell in CELLS and not CELLS[cell].fixed}

    return Policy({role: clean(cells) for role, cells in found["templates"].items()},
                  {member: clean(cells) for member, cells in found["profiles"].items()}, clean(found["panel"], panel=True),
                  {member: life for member, life in found["expires"].items() if _life(life)})


def apply(body: dict, changes, people: dict, now: float | None = None) -> dict:
    """``body`` with ``changes`` made, NOT yet validated. A change is ``{"in": section, "of": id or role, "cell": name,
    "value": "allow" | "refuse" | None}``: None clears the cell (the entry follows its template again), ``"cell": "*"`` with
    None clears the whole entry; the panel section takes no ``of``. ``{"in": "expires", "of": guest id, "value": a time |
    "never" | None}`` states a named guest's life. A guest's profile that holds cells and states no life is given
    ``now + GUEST_LIFE``: forever is only ever said on purpose. An EMPTY list of changes changes nothing (it is never
    "everything"). A profile or a life of someone no longer on the roster is dropped here: it is ignored at every lookup,
    and the record must not go on naming them."""
    if not isinstance(changes, (list, tuple)) or len(changes) > MAX_CHANGES:
        raise Invalid(MALFORMED)
    new = {"v": SCHEMA, "templates": {r: dict(c) for r, c in body.get("templates", {}).items()},
           "profiles": {m: dict(c) for m, c in body.get("profiles", {}).items() if m in people}, "panel": dict(body.get("panel", {})),
           "expires": {m: life for m, life in body.get("expires", {}).items() if m in people}}
    for change in changes:
        if not isinstance(change, dict) or set(change) - {"in", "of", "cell", "value"} \
                or change.get("in") not in (*SECTIONS, "expires"):
            raise Invalid(MALFORMED)
        section, of, cell, value = change["in"], change.get("of"), change.get("cell"), change.get("value")
        if section == "expires":
            if not isinstance(of, str) or cell is not None:
                raise Invalid(MALFORMED)
            if value is None:
                new["expires"].pop(of, None)
            else:
                new["expires"][of] = value
            continue
        if not isinstance(cell, str) or (section == "panel") != (of is None) or not isinstance(of, (str, type(None))):
            raise Invalid(MALFORMED)
        if section == "templates" and of not in ROLES:
            raise Invalid(MALFORMED)
        cells = new["panel"] if section == "panel" else new[section].setdefault(of, {})
        if value is None:
            cells.clear() if cell == EVERY else cells.pop(cell, None)
        elif cell == EVERY:
            raise Invalid(MALFORMED)
        else:
            cells[cell] = value
    for member, cells in new["profiles"].items():
        if cells and member in people and people[member].role == GUEST and member not in new["expires"]:
            new["expires"][member] = (time.time() if now is None else now) + GUEST_LIFE
    return new


def impact(old: Policy, new: Policy, people: dict) -> list:
    """What a change DOES, entry by entry: every (entry, cell) whose value differs between two policies, with one plain line
    built from the catalogue. An interface shows these, and a spoken change reads them back, BEFORE anything is stored.
    A line names a member as ``{who}`` (the kernel holds ids, never names: the caller fills it in from ``entry``); the
    panel's reads "anyone at the panel". ``risky`` is a closed rule, not a judgement: a grant of a ``Cell.risky`` cell
    (opens the house, sends outside, decides other people's access), or any refusal on an adult. ``proof``: the grant counts
    only when Zoe has verified it is them."""
    out = []
    for who in (*(people[m] for m in sorted(people)), None):
        for cell, spec in CELLS.items():
            before, after = old.value(cell, who, strong=True), new.value(cell, who, strong=True)
            if before == after:
                continue
            name = "anyone at the panel" if who is None else "{who}"
            line = f"This lets {name} {spec.phrase}." if after == ALLOW else f"This means {name} can no longer {spec.phrase}."
            out.append({"entry": PANEL if who is None else who.id, "kind": _kind(who), "cell": cell, "value": after, "line": line,
                        "risky": (after == ALLOW and spec.risky) or (after == REFUSE and _kind(who) == ADULT),
                        "proof": after == ALLOW and spec.proof and _kind(who) != ADULT})
    return out


def admins_after(stated, people: dict, *, previous=(), recorded=(), by: str | None = None) -> tuple:
    """``(admins, kept)``: who may change the record now. An admin is an ADULT ON THE CURRENT ROSTER whom the roster file
    names (``stated``); anyone else it names is ignored. THE LAST ADMIN CANNOT BE REMOVED: when the file names no such adult,
    the admins in force before (``previous``), or failing those the people the record itself says changed it
    (``recorded``, newest first), stay admins while they are still adults on the roster, and ``kept`` is True. Nobody is
    made an admin who never was one: with nothing stated and nothing before, there is no admin and the record stays as built.
    AN EMPTY LIST IS NOBODY, never everybody. ``by``: the admin making the change, when the caller knows one: a change that
    would leave THE PERSON MAKING IT without admin is not applied either (nobody removes themself by a slip)."""
    adults = {m for m, p in people.items() if p.role == ADULT}
    now = frozenset(m for m in stated if isinstance(m, str)) & adults
    before = frozenset(previous) & adults
    if by is not None and by in before and by not in now:
        return before, True
    if now:
        return now, False
    kept = before or frozenset(next(([m] for m in recorded if m in adults), []))
    return kept, bool(kept)
