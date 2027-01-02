"""The write-claim guard: a reply that says it SAVED something is spoken only if something was saved.

Live 2026-10-12 (the trust problem): Zoe told the owner "I've added a work meeting to your calendar for tomorrow at 9 a.m."
There was no calendar row and not one tool call in the turn - the 4B brain narrated a write it never made. Another reply,
"I've added i don't know where you got that from…", sat over a list form nobody had confirmed. A spoken "done" that is not
true is worse than "I couldn't" - the owner stops trusting the whole assistant.

The rule, enforced at the ONE place every brain turn ends (``brain_dispatch.brain_streaming`` / ``brain_oneshot`` - voice,
chat, Telegram, LiveKit): a sentence that CLAIMS a write is let through only when ``write_receipts`` holds a receipt of that
kind for this user since the turn began (a list item / calendar event / reminder / note / timer that really landed - recorded
by the writers themselves, so a brain tool call that reached ``/api/system/intent-dispatch`` and succeeded counts, and one that
failed does not). Otherwise the sentence is replaced with an honest line and ``WRITE_CLAIM_BLOCKED`` is logged.

What counts as a claim is DATA, per language (``lexicons_data/write_claims.json``): claim verbs, target nouns, openers,
blockers (negation / irrealis / future). A new language or phrasing is a new row there, never a new regex here. A language
with no row simply claims nothing. Questions, offers ("want me to add it?"), refusals ("I couldn't add it") and promises
("I'll add it") are never claims.

Units: a reply is judged in UNITS - a sentence, or (once a sentence has run ``LEAD_TOKENS`` words) the part of it up to its next
comma / semicolon / colon / dash. A word that can claim must sit within the first ``LEAD_TOKENS`` words of its unit (``_may_claim``; a unit that goes on from a claim is always held;
then ALL of the unit is held and read), so streaming can decide, from the first ``LEAD_TOKENS`` words alone, whether a unit can EVER become a claim: it holds a unit back until then (or
until the unit ends) and releases everything else at once. That bound is what makes streaming and one-shot output identical at
every delta cut - however the text is cut, the same units are judged on the same words. A claim verb counts in the active
("I've added …") and the completed passive ("… was added", "… has been added"); "is scheduled for Friday" describes the calendar
and is not a claim (only "is added" is, ``state_claim`` in the lexicon). Flag ``ZOE_WRITE_CLAIM_GUARD`` = ``enforce`` (default) | ``shadow`` (log only) |
``off``. The replay harness (``replay_isolation``) is never guarded - its writes are deliberately not committed.

Statements: a unit is split ONCE (``_parts``) into statements, each with at most one claim verb behind the subject it has or goes on
with, and ONE reader (``_read_part``) judges each of them, completed or promised, for every kind. "I've added X and also deleted Y"
is read exactly like "I've added X." and "I've also deleted Y.": no claim is looked for by its place beside another one.

In-progress claims (live 2026-11-04: typed "add balloons, blue streamers and goldfish crackers to the shopping list" was answered
"Adding balloons, blue streamers, and goldfish crackers to your shopping list now." and nothing was written): "Adding X to your
list now", "I'm setting a reminder", "I'll put that on your calendar right away" say the write is happening THIS turn. The brain
may say that just before its tool call, so such a unit is judged at the END of the turn (``guard_stream`` holds it until a
receipt lands or the turn ends). When the fast path DEFERRED a write to the brain (``write_receipts.take_deferred_write``, the
chat lane's ``EXPERT_DEFER_WRITE``), the request already named the target, so an in-progress claim with none of its own ("Adding
those now.") claims that kind.

QA 2026-11-05: STANDING promises with no immediacy word ("I'll remind you to call the plumber at 2:30"), REMOVALS ("I've taken that
off your calendar" - a removal receipt kind, never the create's), memory / forget claims and whole-phrase claims ("got that
noted") joined the lexicon. A REPLACED claim is noted for its session (``session_id``; ``claim_correction``,
``ZOE_WRITE_CLAIM_CORRECTION``) so the brain's next turn learns the write did not happen - its own history still holds the claim.

Stdlib only; never raises into a turn.
"""
from __future__ import annotations

import asyncio
import json
import logging
import os
import re
import unicodedata
from dataclasses import dataclass, replace
from functools import cached_property, lru_cache
from pathlib import Path
from typing import AsyncIterator, Optional

import write_receipts

logger = logging.getLogger(__name__)

DATA_PATH = Path(__file__).with_name("lexicons_data") / "write_claims.json"
ENV_FLAG = "ZOE_WRITE_CLAIM_GUARD"
# "did you add it?" is answered from what happened EARLIER: a recap may stand on a write from this recent a past.
RECAP_WINDOW_S = 1800.0
_SENTINEL_PREFIXES = ("__TOOL__:", "__THINKING__:")
# A claim verb must sit within this many words of the start of its unit (see the module docstring). 12 words is ~65 characters:
# the point at which the voice path's own first-unit clause break (``voice_tts._FIRST_UNIT_CLAUSE_MIN``) starts to apply anyway.
LEAD_TOKENS = 12


def mode() -> str:
    raw = (os.environ.get(ENV_FLAG) or "enforce").strip().lower()
    if raw in {"0", "false", "off", "no", "disabled"}:
        return "off"
    return "shadow" if raw == "shadow" else "enforce"


# ── text folding / tokenising ──────────────────────────────────────────────────────────────────────────────────────────

def _fold(text: str) -> str:
    text = (text or "").replace("&", " and ")
    if text.isascii():          # the common case on the hot path: NFKC / NFD / accent-stripping are the identity on ASCII
        return text.casefold()
    s =unicodedata.normalize("NFKC", text or "").replace("’", "'").replace("‘", "'").casefold()
    return "".join(ch for ch in unicodedata.normalize("NFD", s) if unicodedata.category(ch) != "Mn")


def tokenize(text: str) -> list[str]:
    return [t.strip("'") for t in re.findall(r"[a-z0-9']+", _fold(text)) if t.strip("'")]


def _phrase(text: str) -> str:
    return " ".join(tokenize(text))


# ── the lexicon ────────────────────────────────────────────────────────────────────────────────────────────────────────

@dataclass(frozen=True)
class _Lang:
    code: str
    subjects: frozenset
    second_person: frozenset
    openers: frozenset
    adverbs: frozenset
    verbs: dict           # token -> (kind, needs_target, state_claim, progressive, action, particles, unless_next)
    targets: dict         # kind -> tuple of phrases
    other_targets: tuple
    blockers: tuple
    recap_cues: tuple
    honest: str
    passive_done: frozenset = frozenset()     # "has been added": a perfect passive - a claim even with no target noun
    passive_past: frozenset = frozenset()     # "was added": a past passive - a claim when it names a target ("The restaurant was booked" does not)
    passive_state: frozenset = frozenset()    # "is added": a present-tense passive - a claim only for a ``state_claim`` verb
    clause_starts: frozenset = frozenset()    # words that open a new clause after a comma ("it", "that", …)
    joiners: tuple = ()                       # clause joiners as token tuples, longest first ("but", "so", "because")
    conditionals: frozenset = frozenset()     # "if" / "unless": a TRAILING one opens its own (blocked) clause, it never reaches back
    temporals: tuple = ()                     # "after" / "when" / "once" / "before" as token tuples, longest first: a TRAILING one likewise
    temporal_firsts: frozenset = frozenset()  # the first word of each, for the per-word fast check in ``_temporal_at``
    temporal_clause_starts: tuple = ()        # what follows a temporal word when it opens a CLAUSE ("after YOU asked"), not a time phrase ("after lunch")
    discourse: frozenset = frozenset()        # "okay" / "so" / "well": skipped before judging whether a tagged unit opens a question
    tag_questions: tuple = ()                 # a trailing "okay" / "right" / "vale": a TAG on a statement, not a question about the write
    question_openers: frozenset = frozenset() # words that open a genuine question ("did", "have", "should"): "Have I added it, okay?"
    ellipsis_objects: frozenset = frozenset() # ... and what else may follow a sentence-opening claim verb in a completion ellipsis ("Added SOME milk")
    modifiers: frozenset = frozenset()        # ordinary adverbs that may sit before a claim verb ("definitely", "again")
    modifier_suffixes: tuple = ()             # a word ending in one is an adverb too ("-ly", "-mente"), once a subject stands before it
    # IN-PROGRESS claims, judged at the END of the turn (``Claim.in_progress``): "I'm adding …" / "Adding … now" (a ``progressive``
    # claim verb, whose extra subjects are these) and "I'll add that to your list right now" (a promise verb: counts ONLY after a
    # promise subject AND with an immediacy word in its clause - a bare "I'll add it" stays a promise, "Shall I add it?" an offer).
    progressive_subjects: frozenset = frozenset()
    promise_verbs: dict = None                # base form -> (kind, needs_target, action, particles, unless_next)
    promise_subjects: frozenset = frozenset()
    promise_fillers: frozenset = frozenset()  # words a promise subject may stand behind ("I'll MAKE SURE I remember")
    immediacy: tuple = ()
    implied_cues: tuple = ()                  # "now" / "for you": an untargeted in-progress claim stands for a DEFERRED write's kind
    progressive_aux: frozenset = frozenset()  # "am" / "are" between a subject and a progressive verb ("I am adding")
    promise_blockers: frozenset = frozenset() # blockers that are a promise's own auxiliary ("will" in "I will add … now")
    # ASSURANCE claims: "I can certainly set that reminder for you" answers a write request as if it were being done. A promise
    # verb led by an assurance subject ("I can") counts as an IN-PROGRESS claim only with an assurance word in its unit
    # ("certainly", "absolutely") AND either a write the fast path deferred to this turn or an immediacy word - so "I can add it"
    # and "Can you do reminders?" -> "I can certainly set reminders for you!" stay offers / descriptions.
    assurance_subjects: frozenset = frozenset()
    assurance_words: tuple = ()
    # STANDING promises (QA 2026-11-05: "I'll remind you to call the plumber at 2:30 pm tomorrow." with no tool call): a promise
    # subject + a promise verb with no immediacy word is an in-progress claim too, unless a deferral word ("later") or a trailing
    # temporal / conditional clause is in its clause, or the user's own turn opened with a describe-question ("what …").
    standing_promises: bool = False
    promise_deferrals: tuple = ()
    standing_skip_openers: tuple = ()
    # Whole-phrase claims ("got that noted", "consider it forgotten"): (token tuple, kind) - "any" = any receipt.
    claim_phrases: tuple = ()
    phrase_firsts: frozenset = frozenset()    # their first words: a unit holding one early may become a claim (streaming hold)
    # The NOTE promise ("I'll make a note"): its own words, read by ``_note_promise`` only.
    note_promise: dict = None                 # field -> token tuples (``_NOTE_FIELDS``); None = the language has no row
    # A REMOVAL verb ("removed", "taken … off") claims the removal kind of its target ("list" -> "list_removed").
    removal_kinds: dict = None
    honest_by_kind: dict = None               # receipt kind -> the honest line for a claim of that kind
    # A kind whose verbs name it THEMSELVES ("turned ... on" is a device switch, 2026-11-07): such a verb keeps its own kind (the
    # nouns around it never re-file it) and claims only with one of the kind's objects in its clause ("the light", "it").
    kind_objects: dict = None                 # kind -> frozenset of object phrases
    emotional_quiet: str = ""                 # said on an emotional turn when dropping a memory claim left nothing else
    # Targets that only a REMOVAL verb claims ("deleted Tom from your contacts", QA round 5). A contact ADD stays an untracked
    # ``other_targets`` mention; a contact DELETE has no tool at all, so its claim can never have a receipt and is always replaced.
    removal_only_targets: dict = None         # kind -> phrases
    removal_alone_targets: dict = None        # kind -> phrases that name it only with nothing after them ("the song", "the scene")
    # A CHANGE verb ("moved", "rescheduled", "changed") claims the change kind of its target ("calendar" -> "calendar_changed"):
    # a create never vouches for a move (live 2026-12-06: "I've moved it to Friday" with no tool call and the event unchanged).
    change_kinds: dict = None
    # Kinds whose nouns name a kind only when no OTHER kind is named in the clause ("the aircon", "a text"): "I've set a reminder
    # to check the heater" is a reminder claim, never a reminder AND a device switch.
    fallback_kinds: frozenset = frozenset()
    # "updated" claims a CHANGE of a thing that has a date or time ("updated the dentist appointment"); "I've updated my notes" /
    # "updated your list" is Zoe saving to it, the plain kind
    update_change_kinds: frozenset = frozenset()
    cant_by_kind: dict = None                 # receipt kind -> the honest line when NO tool can do that act at all (``_kind_tools``)
    log_only_kinds: frozenset = frozenset()   # kinds judged and logged, never replaced (their recognition is not proven yet)
    affirmatives: frozenset = frozenset()     # a short "yes" / "try again": the answer to a retry offer, never an unrelated turn
    # "moved" / "shifted" claim a calendar change only with something of the calendar's in the clause (an event noun, a day or a
    # time) or in a turn that asked about one: "I've moved to the next topic." is no claim (review 2026-12-06).
    when_verbs: frozenset = frozenset()
    when_words: frozenset = frozenset()
    # "opened" / "closed" / "locked" are everyday words ("I've closed that chapter"): a device claim only with a thing of the
    # house's in the clause (door, gate, blind ...), or a pronoun in a turn that asked for something at home (review 2026-12-06).
    # A target noun of these kinds counts only behind one of the kind's own verbs: "I've SET the heater" / "I've SENT a message"
    # are claims; "I've made a light version" and "I've created a message for you to copy" are not (review 2026-12-06).
    quoting: dict = None                      # ``verbs`` that report what another says, ``own``: words that make the speaker Zoe
    target_verbs: dict = None                 # kind -> frozenset of verb tokens
    # A generic verb limited to the kinds it can claim ("started" -> a timer, a device, music; "sent" -> a message): a target
    # noun of any other kind in its clause is what the sentence is ABOUT, not what was written
    verb_kinds: dict = None                   # verb token -> frozenset of kinds
    forget_turn_only_targets: frozenset = frozenset()   # removal-only kinds whose generic nouns count only when the user asked to forget
    change_blockers: tuple = ()               # "changed my mind": a change verb with one of these is no change of a stored thing
    coordinators: frozenset = frozenset()     # "and": joins two claimed objects
    determiners: frozenset = frozenset()
    carrying_joiners: tuple = ()              # "but" / "then": the clause behind one goes on with the subject before it ("..., but deleted ...")
    request_verbs: frozenset = frozenset()    # "SAY it again and I'll ...": the person is asked to act first
    adding_verbs: frozenset = frozenset()     # "added milk" goes on whatever list is spoken of; "SET it aside", "MADE sure" do not
    perfect_auxiliaries: frozenset = frozenset()     # what a joined participle shares ("I HAVEN'T added X and deleted Y"; not "I couldn't find X and deleted Y")
    long_coordinators: tuple = ()             # "as well as"
    accompanying: frozenset = frozenset()     # "ALONG WITH a reminder" behind what a note says; a bare "with" is part of it ("busy WITH the meeting")
    placing: frozenset = frozenset()          # "... TO your calendar": where the writing verb put the note
    placing_verbs: frozenset = frozenset()    # "that Sam ADDED milk to the list": inside what a note says, the verb the place belongs to
    affirming_negations: tuple = ()           # "NOT ONLY added X but ...": no denial
    # What may stand behind a removed thing and add nothing to it (``_unaccounted``): an ALLOW-list. Anything else there is one more thing.
    attaching: frozenset = frozenset()        # "the reminder FOR five", "the milk FROM your list": opens a phrase OF the thing
    harmless_endings: frozenset = frozenset() # "the reminder ALTOGETHER"
    time_openers: frozenset = frozenset()     # "for NEXT Tuesday": harmless only before a time
    time_units: frozenset = frozenset()       # "a MOMENT ago"
    counts: frozenset = frozenset()           # "for FIVE"
    exceptions: frozenset = frozenset()       # "WITHOUT touching the others": what stands behind it was not removed
    store_tails: frozenset = frozenset()      # "the calendar ENTRY": still the store's own thing
    store_names: frozenset = frozenset()      # "from your LIST": a store things are kept in, not a thing
    relative_subjects: frozenset = frozenset()        # "everything ROBIN and THEY were told"
    describing: frozenset = frozenset()       # "the note ABOUT ...", "the meeting WITH ...": what follows says which one it is
    joined_denials: tuple = ()                # "... WITHOUT deleting", "but NO LONGER ...": a denial, beside the ``negations``
    plural_pointers: frozenset = frozenset()  # "THOSE meetings": the word behind one, in the plural, is a noun
    owners: frozenset = frozenset()           # "HER notes": opens a thing, like a determiner
    act_suffixes: tuple = ()                  # "about Robin COMING over"
    reporting_verbs: frozenset = frozenset()  # "I THINK Robin looked and added it": what follows is not Zoe's own act
    home_request_tail: frozenset = frozenset()   # what may follow open / close / lock when the request names no thing ("close it please")
    # Phrases that hold a target word but name something this guard does not own ("your people list" is the contacts, not a
    # list): taken out of the clause before its kinds are named (live 2026-12-06: a saved contact was answered "didn't manage").
    compound_other_targets: tuple = ()
    concrete_verbs: frozenset = frozenset()
    concrete_objects: frozenset = frozenset()
    home_request_verbs: frozenset = frozenset()
    # Where a blocker sits decides what it blocks (``_blocked_at``, 2026-12-27): "I've made a note that X, NOT Y" is still a note claim.
    negations: frozenset = frozenset()        # the blockers that NEGATE (the rest hedge, defer or condition)
    contrast_words: frozenset = frozenset()   # a negation that may stand alone in front of a contrast ("milk, NOT bread")
    auxiliaries: frozenset = frozenset()      # right before one, it is the finite verb's own negation ("saved notes DO not sync")
    negated_objects: frozenset = frozenset()  # straight after the claim verb they negate the claim ("I've added NOTHING")
    content_openers: frozenset = frozenset()  # "a note THAT <clause>": what follows is what the note says
    content_kinds: frozenset = frozenset()
    claim_deferrals: tuple = ()               # token tuples, longest first: closing a completed claim they make it a promise (``_deferred``)
    deferral_objects: frozenset = frozenset() # "a note FOR later": the time is the thing's, not the writing's
    detail_openers: frozenset = frozenset()   # "a note TO call her later"
    # What Zoe KNOWS as the object of a removal ("removed all the information I HAD ABOUT Quillon"), read by ``_tied_to_memory``.
    knowing_verbs: frozenset = frozenset()    # "all I KNOW", "what I'd NOTED"
    holding_verbs: frozenset = frozenset()    # "all I HAD": knowledge only with nothing else done to it ("the salt I had added")
    telling_verbs: frozenset = frozenset()    # "everything you TOLD me"
    knowledge_nouns: frozenset = frozenset()  # what "on" / "of" may follow ("the INFORMATION on Quillon", "every TRACE of Quillon")
    own_things: frozenset = frozenset()       # a piece of a text or a state of talk: "the PARAGRAPH about cats", "the CONFUSION about Friday"
    title_leads: frozenset = frozenset()      # what the NAME of a thing follows ("the note CALLED Water the Ferns")
    object_ends: frozenset = frozenset()      # where the words after a head noun begin ("the typo IN the message", "the reminder TO call")
    settling: frozenset = frozenset()         # "I've cleared that UP" settles something, it removes nothing
    not_memory_verbs: frozenset = frozenset() # a removal nobody says of a memory ("cancelled the class about pottery")
    universals: frozenset = frozenset()
    abouts: frozenset = frozenset()
    pointers: frozenset = frozenset()
    pronouns: frozenset = frozenset()         # the pointers that stand for a thing, never in front of one ("it", "them")
    free_relatives: frozenset = frozenset()   # the universals that open a clause ("WHAT you told me")
    containers: frozenset = frozenset()       # "... FROM the draft": something else's content, not Zoe's memory
    honest_pending: str = ""                  # a completed save claimed while its capture is only queued: true whatever the capture then does
    honest_recap: dict = None                 # receipt kind -> the line for an unbacked claim about an EARLIER turn

    @cached_property
    def determining(self) -> frozenset:
        """THE words that stand in front of a named thing ("the", "his", "all", "this"): the one set every reader of a thing uses."""
        return self.determiners | self.universals | self.owners | self.pointers

    @cached_property
    def singling(self) -> frozenset:
        """... and those that do so only in front of a noun that is already known to name a kind ("some alarms", "three alarms", "the last alarm")."""
        return self.determining | self.ellipsis_objects | self.counts | self.time_openers

    @cached_property
    def has_ellipsis(self) -> bool:
        """A claim verb may open a sentence with no subject ("Added the milk")."""
        return bool(self.ellipsis_objects)

    def is_modifier(self, tok: str, *, by_suffix: bool = False) -> bool:
        if tok in self.adverbs or tok in self.modifiers:
            return True
        return by_suffix and any(len(tok) >= len(suf) + 3 and tok.endswith(suf) for suf in self.modifier_suffixes)

    @property
    def joiner_firsts(self) -> frozenset:
        return frozenset(j[0] for j in self.joiners)

    @property
    def hold_words(self) -> frozenset:
        return self.subjects | self.openers | self.adverbs | frozenset(self.verbs)


@lru_cache(maxsize=1)
def _langs() -> tuple:
    global _KIND_TABLE
    try:
        raw = json.loads(DATA_PATH.read_text(encoding="utf-8"))
    except Exception:  # noqa: BLE001 - a missing / broken data file means NO claims are recognised, never a crash
        logger.warning("write_claim_guard: lexicon unreadable at %s - guard inactive", DATA_PATH)
        return ()
    # the kind -> tools table rides on this ONE read of the lexicon (main's read): no second read of the file
    _KIND_TABLE = {str(k): tuple(v or ()) for k, v in (raw.get("_kind_tools") or {}).items() if not str(k).startswith("_")}
    out = []
    for code, lex in raw.items():
        if code.startswith("_") or not isinstance(lex, dict) or not lex.get("enabled"):
            continue

        def words(key: str) -> frozenset:
            return frozenset(w for w in (_phrase(x) for x in lex.get(key) or []) if w)

        def phrases(key: str) -> tuple:
            return tuple(p for p in (_phrase(x) for x in lex.get(key) or []) if p)

        def particles(spec: dict) -> frozenset:
            return frozenset(w for w in (_phrase(x) for x in (spec.get("particles") or [])) if w)

        verbs = {}
        for verb, spec in (lex.get("claim_verbs") or {}).items():
            tok, spec = _phrase(verb), spec or {}
            if tok:
                verbs[tok] = (str(spec.get("kind") or "any"), bool(spec.get("needs_target")),
                              bool(spec.get("state_claim")), spec.get("form") == "progressive",
                              str(spec.get("action") or ""), particles(spec),
                              frozenset(_phrase(x) for x in (spec.get("unless_next") or [])))
        promise_verbs = {}
        for verb, spec in (lex.get("promise_verbs") or {}).items():
            tok, spec = _phrase(verb), spec or {}
            if tok:
                promise_verbs[tok] = (str(spec.get("kind") or "any"), bool(spec.get("needs_target")),
                                      str(spec.get("action") or ""), particles(spec),
                                      frozenset(_phrase(x) for x in (spec.get("unless_next") or [])))
        claim_phrases = tuple(sorted(
            ((tuple(p.split()), str((spec or {}).get("kind") or "any"))
             for p, spec in ((_phrase(k), v) for k, v in (lex.get("claim_phrases") or {}).items()) if p),
            key=lambda x: len(x[0]), reverse=True))
        targets = {kind: phrases_ for kind, phrases_ in ((k, tuple(p for p in (_phrase(x) for x in v) if p))
                                                          for k, v in (lex.get("targets") or {}).items())}
        temporals = tuple(sorted((tuple(p.split()) for p in phrases("clause_temporals")), key=len, reverse=True))
        out.append(_Lang(
            code=code, subjects=words("subjects"), second_person=words("second_person"), openers=words("openers"),
            adverbs=words("adverbs"), verbs=verbs, targets=targets, other_targets=phrases("other_targets"),
            blockers=phrases("blockers"), recap_cues=phrases("recap_cues"), honest=str(lex.get("honest") or "").strip(),
            passive_done=words("passive_done"), passive_past=words("passive_past"), passive_state=words("passive_state"), clause_starts=words("clause_starts"),
            tag_questions=phrases("tag_questions"), question_openers=words("question_openers"),
            ellipsis_objects=words("ellipsis_objects"),
            modifiers=words("modifiers"), modifier_suffixes=tuple(sorted(phrases("modifier_suffixes"), key=len, reverse=True)),
            joiners=tuple(sorted((tuple(p.split()) for p in phrases("clause_joiners")), key=len, reverse=True)),
            conditionals=words("clause_conditionals"),
            temporals=temporals, temporal_firsts=frozenset(t[0] for t in temporals),
            temporal_clause_starts=tuple(sorted((tuple(p.split()) for p in phrases("temporal_clause_starts")), key=len, reverse=True)),
            discourse=words("discourse_openers"),
            progressive_subjects=words("progressive_subjects"), promise_verbs=promise_verbs,
            promise_subjects=words("promise_subjects"), promise_fillers=words("promise_fillers"),
            immediacy=phrases("immediacy"),
            implied_cues=phrases("implied_cues"), progressive_aux=words("progressive_aux"),
            promise_blockers=words("promise_blockers"),
            assurance_subjects=words("assurance_subjects"), assurance_words=phrases("assurance_words"),
            standing_promises=bool(lex.get("standing_promises")), promise_deferrals=phrases("promise_deferrals"),
            standing_skip_openers=tuple(tuple(p.split()) for p in phrases("standing_skip_openers")),
            claim_phrases=claim_phrases, phrase_firsts=frozenset(p[0] for p, _ in claim_phrases),
            note_promise={f: tuple(tuple(_phrase(x).split()) for x in lex["note_promise"].get(f) or []) for f in _NOTE_FIELDS}
            if lex.get("note_promise") else None,
            removal_kinds={str(k): str(v) for k, v in (lex.get("removal_kinds") or {}).items()},
            honest_by_kind={str(k): str(v).strip() for k, v in (lex.get("honest_by_kind") or {}).items() if str(v).strip()},
            kind_objects={str(k): frozenset(p for p in (_phrase(x) for x in (v or [])) if p)
                          for k, v in (lex.get("kind_objects") or {}).items() if not str(k).startswith("_")},
            emotional_quiet=str(lex.get("emotional_quiet") or "").strip(),
            removal_only_targets={str(k): tuple(p for p in (_phrase(x) for x in (v or [])) if p)
                                  for k, v in (lex.get("removal_only_targets") or {}).items() if not str(k).startswith("_")},
            removal_alone_targets={str(k): tuple(p for p in (_phrase(x) for x in (v or [])) if p)
                                  for k, v in (lex.get("removal_alone_targets") or {}).items() if not str(k).startswith("_")},
            change_kinds={str(k): str(v) for k, v in (lex.get("change_kinds") or {}).items()},
            fallback_kinds=frozenset(str(k) for k in (lex.get("fallback_kinds") or [])),
            update_change_kinds=frozenset(str(k) for k in (lex.get("update_change_kinds") or [])),
            cant_by_kind={str(k): str(v).strip() for k, v in (lex.get("cant_by_kind") or {}).items() if str(v).strip()},
            log_only_kinds=frozenset(str(k) for k in (lex.get("log_only_kinds") or [])),
            affirmatives=words("affirmatives"),
            when_verbs=words("when_verbs"), when_words=words("when_words"),
            target_verbs={str(k): frozenset(_phrase(x) for x in (v or [])) for k, v in (lex.get("target_verbs") or {}).items()},
            verb_kinds={_phrase(k): frozenset(str(x) for x in (v or [])) for k, v in (lex.get("verb_kinds") or {}).items()
                        if not str(k).startswith("_")},
            forget_turn_only_targets=frozenset(str(k) for k in (lex.get("forget_turn_only_targets") or [])),
            change_blockers=phrases("change_blockers"), coordinators=words("coordinators"), determiners=words("determiners"),
            carrying_joiners=tuple(tuple(p.split()) for p in phrases("carrying_joiners")), reporting_verbs=words("reporting_verbs"), request_verbs=words("request_verbs"),
            attaching=words("attaching"), harmless_endings=words("harmless_endings"), exceptions=words("exceptions"), store_tails=words("store_tails"),
            time_openers=words("time_openers"), counts=words("counts"), time_units=words("time_units"), store_names=words("store_names"), owners=words("owners"), relative_subjects=words("relative_subjects"), plural_pointers=words("plural_pointers"),
            quoting={k: frozenset(tokenize(" ".join(v))) for k, v in (lex.get("quoting") or {}).items()},
            describing=words("describing"), title_leads=words("title_leads"),
            joined_denials=tuple(tuple(p.split()) for p in phrases("joined_denials")),
            act_suffixes=tuple(phrases("act_suffixes")),
            adding_verbs=words("adding_verbs"), perfect_auxiliaries=words("perfect_auxiliaries"), accompanying=frozenset(phrases("accompanying")), placing=words("placing"), placing_verbs=words("placing_verbs"), long_coordinators=tuple(tuple(p.split()) for p in phrases("long_coordinators")), affirming_negations=tuple(tuple(p.split()) for p in phrases("affirming_negations")),
            home_request_tail=words("home_request_tail"),
            compound_other_targets=phrases("compound_other_targets"),
            concrete_verbs=words("concrete_verbs"), concrete_objects=words("concrete_objects"),
            home_request_verbs=words("home_request_verbs"),
            negations=words("negations"), contrast_words=words("contrast_words"), auxiliaries=words("auxiliaries"),
            negated_objects=words("negated_objects"), content_openers=words("content_openers"),
            claim_deferrals=tuple(sorted((tuple(p.split()) for p in phrases("claim_deferrals")), key=len, reverse=True)),
            deferral_objects=words("deferral_objects"), detail_openers=words("detail_openers"),
            content_kinds=frozenset(str(k) for k in (lex.get("content_kinds") or [])),
            universals=words("universals"), pronouns=words("pronouns"), free_relatives=words("free_relatives"), knowing_verbs=words("knowing_verbs"), telling_verbs=words("telling_verbs"),
            holding_verbs=words("holding_verbs"),
            knowledge_nouns=words("knowledge_nouns"), own_things=words("own_things"), settling=words("settling"), object_ends=words("object_ends"),
            not_memory_verbs=words("not_memory_verbs"), abouts=words("abouts"), pointers=words("pointers"), containers=words("containers"),
            honest_pending=str(lex.get("honest_pending") or "").strip(),
            honest_recap={str(k): str(v).strip() for k, v in (lex.get("honest_recap") or {}).items() if str(v).strip()},
        ))
    return tuple(out)


def _has_phrase(padded: str, phrase: str) -> bool:
    return f" {phrase} " in padded


@dataclass(frozen=True)
class Claim:
    kinds: tuple          # known target kinds the sentence names; () = a generic "I've added it"
    lang: str
    honest: str
    # Every claim in the unit says the write is happening NOW ("Adding milk to your list now", "I'll put it on your calendar right
    # away"): the brain may say that just BEFORE its tool call, so it is judged at the end of the turn, not when it is spoken.
    in_progress: bool = False
    # The sentence makes a NOTE promise ("I'll make a note"): that note must be saved in THIS turn, whatever the user's words were.
    note_promise: bool = False
    # The kinds a COMPLETED clause claims ("I've made a note"): a capture that is only queued never backs these (``supported``).
    done_kinds: tuple = ()
    # Set by ``_settled``: the honest line is the pending one, so nothing is known to have failed.
    pending: bool = False
    # The sentence also claims a write it does not name ("I've ADDED IT and deleted the reminder"): that needs a receipt of its own.
    # How many it does, with the units before this one in the same sentence.
    unnamed: int = 0
    # What the units before this one, in the same sentence, claimed, as (kind, completed): their receipts are spent on them (``_own_receipts``).
    said: frozenset = frozenset()


# What may stand between a statement and its tag: , ; : and the dashes (em, en, and a SPACED hyphen or double hyphen -
# "to-do" is one word and never a separator).
_TAG_SEP_RE = re.compile(r"[,;:\u2014\u2013]|(?<=\s)-{1,2}(?=\s)")


def _declarative_part(text: str) -> Optional[str]:
    """The statement a ``?``-ending unit really makes, or None when it is a genuine question. A TAG ("…, okay?", "… - right?",
    "… \u2014 okay?", "…: okay?", es "…, ¿vale?") questions only the tag: the clause before it is still an affirmative claim, so it is
    returned for judging. A question that opens with an interrogative word ("Have I added it, okay?") or "¿" is genuine and exempt."""
    if text.lstrip().startswith("¿"):
        return None
    body = text.rstrip().rstrip("?!. ").rstrip()
    seps = list(_TAG_SEP_RE.finditer(body))
    if not seps or seps[-1].start() <= 0:
        return None
    cut = seps[-1]
    tag, rest = _phrase(body[cut.end():]), body[:cut.start()]
    if "\u00bf" in rest:
        return None                 # a question opened inside the unit ("Bueno, ¿he añadido …")
    langs = _langs()
    discourse = frozenset().union(*(lang.discourse for lang in langs))
    first = next((t for t in tokenize(rest) if t not in discourse), "")      # "Okay, have I added it — right?" is a question
    if any(first in lang.question_openers for lang in langs):
        return None
    return rest if any(tag in lang.tag_questions for lang in langs) else None


def _completion_ellipsis(rest: list, has_target: bool, lang: "_Lang") -> bool:
    """A claim verb that OPENS its clause with nothing before it is Zoe's completion ("Added the milk.", "Added it.", "Added milk
    to the shopping list.") only when what follows reads as the thing written: nothing, a determiner / pronoun, or a target noun with
    no copula after it. "Scheduled maintenance starts at 2 PM" and "Added sugar is unhealthy" use the participle as an adjective."""
    if not lang.has_ellipsis:
        return True                 # a language whose verbs conjugate ("añadí") has no bare-participle ambiguity
    if not rest or rest[0] in lang.singling:
        return True
    copulas = lang.passive_state | lang.passive_past | lang.passive_done
    return has_target and not any(t in copulas for t in rest)


#: Words naming a household / media action Zoe can take that records no tracked write receipt (smart home, media): a generic completion
#: phrase beside one of them is not a claim to have written to the store.
_ACTION_DEVICE_WORDS = frozenset({"light", "lights", "lamp", "lamps", "fan", "fans", "heater", "heaters", "thermostat", "tv", "speaker",
                                  "speakers", "music", "volume", "door", "doors", "blind", "blinds", "plug", "plugs", "switch", "aircon"})


def _names_when(toks: list, padded: str, lang: "_Lang") -> bool:
    """Something of the calendar's is named: an event noun ("the meeting"), a day / time word, or a number ("the 11th", "3pm")."""
    return (any(_has_phrase(padded, p) for p in lang.targets.get("calendar", ()))
            or any(t in lang.when_words or any(c.isdigit() for c in t) for t in toks))


def calendar_turn(user_text: str) -> bool:
    """The user's own turn is about the calendar (it names an event noun, a day, a time or a date)."""
    toks = tokenize(user_text or "")
    padded = " " + " ".join(toks) + " "
    return any(_names_when(toks, padded, lang) for lang in _langs())


def _names_house_thing(padded: str, lang: "_Lang") -> bool:
    return any(_has_phrase(padded, o) for o in lang.concrete_objects)


def home_turn(user_text: str) -> bool:
    """The user's own turn asks for something at home: it names a thing of the house's or a device, or opens with open / close /
    lock / unlock / shut and names nothing else ("close it please")."""
    toks = tokenize(user_text or "")
    padded = " " + " ".join(toks) + " "
    for lang in _langs():
        t = list(toks)
        while t and t[0] in lang.discourse:
            t = t[1:]
        if _names_house_thing(padded, lang) or any(_has_phrase(padded, p) for p in lang.targets.get("device", ())):
            return True
        # "close it", "lock up please": the request names no thing at all. "open that topic for discussion" names one, and
        # it is not the house's.
        if t and t[0] in lang.home_request_verbs and all(w in lang.home_request_tail for w in t[1:]):
            return True
    return False


def _lazy(fn):
    """A memoised thunk: ``fn`` runs at most once, the first time :func:`_truth` asks."""
    box: list = []

    def get() -> bool:
        if not box:
            box.append(bool(fn()))
        return box[0]
    return get


def _truth(value) -> bool:
    return bool(value()) if callable(value) else bool(value)


def find_claim(sentence: str, *, implied_kind: Optional[str] = None, standing: bool = True, forget_turn: bool = False,
               calendar_turn: bool = False, home_turn: bool = False, carried: Optional[dict] = None, raw: Optional[str] = None) -> Optional[Claim]:
    """The write this sentence CLAIMS to have made, or None. Pure. The unit is split ONCE into statements (``_parts``) and one
    reader (``_read_part``) judges each of them on its own: the Claim names the kinds of ALL of them, so a receipt for one cannot
    vouch for another, and no statement is found (or missed) because of the one beside it.

    ``carried``: what the unit before this one, in the SAME sentence, was about (``carry_over``): "I'll add ... at nine, | and
    also delete ...".

    ``raw``: the sentence as it was written, when ``sentence`` is what ``own_words`` left of it (else that is done here).

    ``implied_kind``: this turn is a write the fast path DEFERRED to the brain (``write_receipts.take_deferred_write``), so the
    request already named its target - an in-progress claim with no target noun of its own ("Adding those now.") claims THAT kind.
    ``standing``: a promise with no immediacy word ("I'll remind you at 2:30") counts as an in-progress claim (``standing_allowed``
    turns it off for a turn whose user asked a describe-question, "what reminders have I got?").
    ``forget_turn``: the user asked to forget something, so a bare "I've forgotten." is a forget claim (elsewhere it is an apology:
    "Sorry, I've forgotten")."""
    if raw is None:
        raw, sentence = sentence or "", own_words(sentence or "")
    text = sentence.strip()
    if not text:
        return None
    if text.endswith("?"):
        text = _declarative_part(text)
        if text is None:
            return None
    if not tokenize(text):
        return None
    if not _may_claim(tokenize(raw if raw != sentence else text), carried=carried):
        return None                 # the stream has let this unit go already
    for lang in _langs():
        ctx = _unit(text, lang, (carried or {}).get(lang.code), standing=standing, implied_kind=implied_kind,
                    forget_turn=forget_turn, calendar_turn=calendar_turn, home_turn=home_turn)
        noted = _note_promise(text, lang)
        found: list = [(("note",), True)] if noted else []      # (kinds, in_progress) of each claim ("I'll make a note": on EVERY turn)
        read: list = []
        bare: dict = {}         # the statements that say only "saved it"
        before = carried[lang.code].kinds if carried and lang.code in carried else frozenset()

        def judged(n: int, beside: frozenset = frozenset()) -> list:
            """One statement by its own words; only a thing they name no store of ("..., and the milk") is judged by what the units before removed."""
            out = _read_part(ctx, n, bool(n and read[n - 1]), beside=beside)
            bare[n] = any(kinds is _BARE for kinds, _ in out)
            out = [c for c in out if c[0] is not _BARE]
            if before and ctx.parts[n].removal and not {k for kinds, _ in out for k in kinds} - {UNTARGETED}:
                out = _read_part(ctx, n, bool(n and read[n - 1]), beside=beside | before)
            return [c for c in out if c[0] is not _BARE]

        for n in range(len(ctx.parts)):
            read.append(judged(n))
        removed = [frozenset(k for kinds, _ in r for k in kinds if k == "forget" or k.endswith("_removed")) for r in read]
        if sum(1 for r in removed if r) and sum(1 for p in ctx.parts if p.removal) > 1:
            # the removals of one sentence are ``beside`` each other: what a bare thing is ("the milk") depends on them, on either side
            for n, p in enumerate(ctx.parts):
                if p.removal:
                    read[n] = judged(n, frozenset().union(*(r for m, r in enumerate(removed) if m != n)))
        noted = noted or any(kinds is _NOTE_KINDS for r in read for kinds, _ in r)
        found += [c for r in read for c in r]
        front = (carried or {}).get(lang.code) or _NO_MOOD
        if found or (front.unnamed and any(bare.values())):
            specific = {k for kinds, _ in found for k in kinds}
            unnamed = front.unnamed + sum(1 for kinds, _ in found if not kinds and kinds is not _ACKNOWLEDGED)
            ordered = tuple(k for k in lang.targets if k in specific) + tuple(sorted(specific - set(lang.targets)))
            honest = _honest_line(ordered, lang)
            # ANY in-progress clause defers the whole unit to the end of the turn (a reminder "I'm setting now" may land after the
            # sentence); judged then, every kind still needs its own receipt.
            return Claim(kinds=ordered, lang=lang.code, honest=honest, in_progress=any(p for _, p in found), note_promise=noted,
                         done_kinds=tuple(k for k in ordered if any(k in kinds for kinds, p in found if not p)),
                         unnamed=unnamed + (sum(bare.values()) if unnamed else 0), said=front.said)
    return None


@dataclass(frozen=True)
class _Unit:
    """One unit of a reply and what is true of ALL of it, for ``_read_part``."""
    lang: "_Lang"
    text: str
    parts: list
    padded: str
    names: frozenset            # the capitalised words, folded
    titles: frozenset           # the words in quotes or behind a colon
    capitals: frozenset         # the indexes of the capitalised words
    breaks: frozenset
    assured: bool
    standing: bool
    implied_kind: Optional[str]
    forget_turn: object
    calendar_turn: bool
    home_turn: bool


def _unit(text: str, lang: "_Lang", carried, *, standing, **turn) -> _Unit:
    toks = tokenize(text)
    padded = " " + " ".join(toks) + " "
    while toks and toks[0] in lang.discourse:
        toks = toks[1:]
    return _Unit(lang=lang, text=text, parts=_parts(text, lang, carried, turn["forget_turn"])[0], padded=padded, names=_names(text), titles=_titles(text), capitals=frozenset(_capitals(text)), breaks=_breaks(text),
                 assured=any(_has_phrase(padded, w) for w in lang.assurance_words),
                 # a leading temporal clause makes the whole unit a plan ("After I've added milk, I'll set a reminder")
                 standing=bool(standing and lang.standing_promises and not (toks and toks[0] in lang.temporal_firsts)), **turn)


def _put_off(ctx: _Unit, n: int) -> bool:
    """A deferral word ("later", "as soon as you say") puts off the statement it stands in - or, standing in one that claims nothing
    ("just say so later"), every promise of the unit."""
    words = ctx.padded.split()
    for d in ctx.lang.promise_deferrals:
        want = d.split()
        for k in range(len(words) - len(want) + 1):
            if words[k:k + len(want)] == want:
                own = max((m for m, p in enumerate(ctx.parts) if p.start <= k), default=0)
                if own == n or not ctx.parts[own].verb:
                    return True
    return False


def _conditional(ctx: _Unit, n: int) -> bool:
    """An "if" in the unit makes its promises an offer ("I'll add it now if you like") - but "... AND if you like I'll ..." opens
    what follows and says nothing of the promise in front of it."""
    return ctx.parts[n].offered or any(p.opens_condition <= n if p.opens_condition is not None else bool(set(p.toks) & ctx.lang.conditionals)
               for p in ctx.parts)


def _instructs(p: "_Part", lang: "_Lang") -> bool:
    """A step for the person: a base-form verb with no subject ("preheat the oven, ADD the milk")."""
    return not p.verb and not set(p.toks) & (lang.subjects | lang.second_person) and any(
        t in (lang.promise_verbs or {}) and t not in lang.verbs and not (k and p.toks[k - 1] in lang.determining) for k, t in enumerate(p.toks))


def _neighbour_kinds(ctx: _Unit, n: int, verb: str) -> tuple:
    """The store of a statement that names none ("added milk") from the one it is joined to: whatever a statement that claims
    nothing names ("I've opened your shopping list AND added milk"), but only the LIST of one that claims something of its own
    ("added milk AND removed the eggs from your list"): a bare thing goes on a list, never into the calendar. Only for ``adding_verbs``: "... and MADE sure it's right" stores nothing."""
    out: list = []
    for m in (n - 1, n + 1):
        if 0 <= m < len(ctx.parts) and ctx.parts[max(m, n)].joined:
            p = ctx.parts[m]
            named = _named_kinds(" " + " ".join(p.toks) + " ", ctx.lang, verb)
            out += [k for k in named if (k == "list" or not p.verb) and k not in out]
    return tuple(out)


def _read_part(ctx: _Unit, n: int, prev_claimed: bool, *, beside: frozenset = frozenset()) -> list:
    """THE reader of one statement: ``[(receipt kinds, in_progress), ...]``, [] when it claims nothing. It sees the statement's own
    words behind the subject it goes on with (``_parts``), for every kind, completed or promised. ``prev_claimed`` only tells a
    trailing "after I've scheduled the physio" that it reports a second write. Blockers (negation, irrealis, future) and target nouns are judged in the statement
    of the claim verb only, a blocker by where it stands (``_blocked_at``)."""
    lang, part = ctx.lang, ctx.parts[n]
    implied_kind, forget_turn, breaks = ctx.implied_kind, ctx.forget_turn, ctx.breaks if ctx.lang.claim_deferrals else frozenset()
    offset, toks, temporal_tail, after = part.offset, part.toks, part.temporal_tail, part.after
    found: list = []
    bare = False
    if part.head and prev_claimed:
        # A temporal tail that FOLLOWS a claim ("… after I've scheduled the physio") reports a second, completed write: its
        # leading temporal word only orders the two, so it is not a blocker here and the tail's claim needs its own receipt.
        # After a promise or denial the word stays ("I'll tell you after I've added it" is no claim).
        toks, offset = toks[part.head:], offset + part.head
    padded = " " + " ".join(toks) + " "
    spots = _blocker_spots(toks, lang)
    local = frozenset(b - offset for b in breaks if b >= part.start)
    phrase_at, phrase_kind = _phrase_claim(toks, lang)
    if phrase_kind is not None and _blocked_at(toks, phrase_at, spots, lang):
        phrase_kind = None
    if phrase_kind == "any" and (any(_has_phrase(ctx.padded, o) for o in lang.other_targets)
                                 or any(w in _ACTION_DEVICE_WORDS for w in ctx.padded.split())):
        phrase_kind = None      # "Consider it done - the lights are off.": a callable action with no tracked receipt, not a write claim
    if phrase_kind is not None:
        # "…, got that noted." / "Consider it forgotten.": a whole phrase that says the write is done.
        found.append(((_ACKNOWLEDGED if phrase_kind == "any" else (phrase_kind,)), _deferred(toks, phrase_at, offset, breaks, after, lang)))
        if phrase_kind != "any":
            return found
        # a GENERIC phrase ("got that noted") adds no kind of its own: the clause's specific claim ("I've added milk to your
        # list, got that noted") still needs ITS receipt, so the verb scan below runs too instead of being skipped
    if part.joined and not temporal_tail and not _conditional(ctx, n) and not _put_off(ctx, n) and _joined_note(ctx, part):
        found.append((_NOTE_KINDS, True))
        return found
    for i, tok in enumerate(toks):
        promise = (lang.promise_verbs or {}).get(tok)
        spec = lang.verbs.get(tok)
        if promise is None and spec is None:
            continue
        blocked = _blocked_at(toks, i, spots, lang)
        # "I will add that to your list right now": the future word that blocks every other claim is the promise's own
        # auxiliary, so such a clause may still hold a PROMISE claim (and only that).
        promise_only = bool(blocked) and blocked <= lang.promise_blockers
        if (blocked and not promise_only) or _negates_object(toks, i, lang):
            continue
        if promise is not None and not _conditional(ctx, n):
            p_kind, p_needs, p_action, p_particles, p_unless = promise
            now_ = _promised_now(toks, i, padded, lang)
            sure = bool(ctx.assured and _assured_now(toks, i, padded, lang, implied_kind))
            # A STANDING promise ("I'll remind you to call the plumber at 2:30"): no immediacy word, but nothing that
            # defers it ("later", a trailing "once you confirm") either. Never with an "if" anywhere in the unit.
            standing_ = bool(ctx.standing and not now_ and not sure and not temporal_tail and not _put_off(ctx, n)
                             and _promise_led(toks, i, lang))
            if (now_ or sure or standing_) and _particle_after(toks, i, p_particles) \
                    and not (p_unless and i + 1 < len(toks) and toks[i + 1] in p_unless) \
                    and not (tok in lang.when_verbs and not ctx.calendar_turn and not _names_when(toks, padded, lang)) \
                    and not (p_action in ("change", "update") and _changes_no_stored_thing(toks, i, lang)) \
                    and not (tok in lang.concrete_verbs and not ctx.home_turn and not _names_house_thing(padded, lang)) \
                    and _own_object(p_kind, padded, lang) is not False:
                # "I'll add that to your list right now": a write promised for THIS turn. Never with an "if" anywhere in
                # the unit ("I'll add it now if you like" is an offer).
                # A verb that names its OWN kind (remind / remember / forget) keeps it: the nouns of its CONTENT ("I'll remind you to
                # add milk to your shopping list at 3pm", "I'll remember your appointment is on Friday") do not turn the
                # promise into a list / calendar write that needs a different receipt.
                removal = p_action == "remove" or p_kind == "forget"
                kinds = _removal_kinds(toks, i, lang, breaks=local, forget_turn=forget_turn, beside=beside, names=ctx.names,
                                    titles=frozenset(k - offset for k in ctx.titles), capitals=frozenset(k - offset for k in ctx.capitals)) if removal \
                    else (p_kind,) if ((p_kind != "any" and not p_needs) or _own_object(p_kind, padded, lang)) \
                    else _named_kinds(_own_words(toks, i, local, lang, after), lang, tok)
                if not kinds:
                    if any(_has_phrase(padded, o) for o in lang.other_targets):
                        continue
                    near = _neighbour_kinds(ctx, n, tok) if tok in lang.adding_verbs else ()
                    if near:
                        kinds = near
                    elif p_kind != "any" and not p_needs:
                        kinds = (p_kind,)       # the verb names its own kind ("I'll remind you", "I'll forget that")
                    elif implied_kind:
                        kinds = _action_kinds((implied_kind,), p_action, lang)
                    elif p_needs:
                        bare = bare or _only_a_pointer(toks, i, lang)
                        continue
                    else:
                        kinds = ()
                found.append((kinds if removal else _action_kinds(kinds, p_action, lang), True))
                break
        if spec is None or promise_only:
            continue
        verb_kind, needs_target, state_claim, progressive, action, parts, unless_next = spec
        removal = action == "remove" or verb_kind == "forget"
        pre = toks[max(0, i - 4):i]
        if tok in (lang.promise_verbs or {}) and not part.joined and not set(toks[:i]) & lang.subjects and any(
                _instructs(p, lang) for p in ctx.parts[:n]):
            continue            # "Add the milk, then SET a timer for ten minutes": a step of the recipe, in a word that is its own base form
        aux = "" if progressive else _passive_aux(pre, lang)       # "I was adding …" is no passive
        passive = aux in lang.passive_done or aux in lang.passive_past or (state_claim and aux in lang.passive_state)
        if temporal_tail and aux in lang.passive_state:
            continue            # "Milk is added once you tap Done": a pending form described, not a write reported
        if not passive and any(p in lang.second_person for p in pre):
            continue            # "you added it" - the user did it ("The milk you mentioned has been added": you is not the writer)
        extra = lang.progressive_subjects if progressive else frozenset()
        aux_ok = lang.progressive_aux if progressive else frozenset()
        active = (all(p in lang.hold_words or p in lang.modifiers or p in extra for p in pre)
                  or _subject_then_modifiers(toks, i, lang, extra, aux_ok))
        if not (active or passive):
            continue
        if not _particle_after(toks, i, parts) and not (verb_kind == "forget" and _truth(forget_turn)):
            continue            # "I've taken note of it" is no removal; "I've taken it OFF your calendar" is
        if unless_next and i + 1 < len(toks) and toks[i + 1] in unless_next:
            continue            # "I've moved on to the next bit" is no calendar move
        if action in ("change", "update") and _changes_no_stored_thing(toks, i, lang):
            continue            # "I've changed my mind about that reminder" changes no reminder
        if tok in lang.when_verbs and not ctx.calendar_turn and not _names_when(toks, padded, lang):
            continue            # "I've moved to the next topic." names nothing of the calendar's
        if tok in lang.concrete_verbs and not ctx.home_turn and not _names_house_thing(padded, lang):
            continue            # "I've closed that chapter." names nothing of the house's
        own = _own_object(verb_kind, padded, lang)
        if own is False:
            continue            # "I turned it over in my mind" / "switched on to the idea": no device object, no switch claim
        cued = any(_has_phrase(padded, c) for c in lang.implied_cues)
        if progressive and not cued and not _has_subject_before(toks, i, lang, extra, aux_ok):
            # A bare "Adding milk to your shopping list by tapping +" / "Setting a timer helps you focus" is an instruction or a
            # description; only "now" / "for you" (or a first-person subject: "I'm adding") makes it Zoe's own write.
            continue
        kinds = _removal_kinds(toks, i, lang, breaks=local, passive=not active, forget_turn=forget_turn, beside=beside, names=ctx.names,
                                    titles=frozenset(k - offset for k in ctx.titles), capitals=frozenset(k - offset for k in ctx.capitals)) if removal \
            else (verb_kind,) if own else _named_kinds(_own_words(toks, i, local, lang, after), lang, tok)
        # (a completed FORGET keeps its explicit kind: "I've forgotten that memory" is a deletion claim, not a memory write)
        implied = bool(progressive and implied_kind and cued)
        if not pre and not part.joined and not _completion_ellipsis(toks[i + 1:], bool(set(kinds) - {UNTARGETED}) or implied, lang):
            continue
        if not kinds:
            if any(_has_phrase(padded, o) for o in lang.other_targets):
                continue
            near = _neighbour_kinds(ctx, n, tok) if tok in lang.adding_verbs else ()
            if near:
                kinds = near
            elif implied:
                kinds = _action_kinds((implied_kind,), action, lang) if removal else (implied_kind,)
            elif needs_target:
                bare = bare or _only_a_pointer(toks, i, lang)
                continue
            elif not active and aux not in lang.passive_done and verb_kind != "any":
                continue        # "The restaurant was booked solid": a past passive with no target noun claims no write
            else:
                kinds = () if verb_kind == "any" else (verb_kind,)
        found.append((kinds if removal else _action_kinds(kinds, action, lang),
                      progressive or _deferred(toks, i, offset, breaks, after, lang)))
        break                   # a statement has ONE verb of its own (``_parts``); any other here is in a relative or content clause
    return found or ([(_BARE, False)] if bare else [])


def _only_a_pointer(toks: list, i: int, lang: "_Lang") -> bool:
    """The statement says the act at ``toks[i]`` and nothing but a pronoun ("SAVED IT", "it has been SAVED"): not "set it FOR FIVE"."""
    rest = {t for k, t in enumerate(toks) if k != i and (t in lang.pointers or not (t in lang.hold_words or t in lang.passive_done | lang.passive_past
                                                             or t in lang.promise_blockers or lang.is_modifier(t, by_suffix=True)
                                                             or any(t in p.split() for p in lang.promise_subjects)))}
    return bool(rest) and rest <= lang.pointers


class _Acknowledged(tuple):
    """No kinds, and no write of its own beside another claim: "got that noted", "consider it done" speak of what was just claimed."""


_ACKNOWLEDGED = _Acknowledged()
#: "I've SAVED IT": alone it names nothing and claims nothing, as ever; beside a claim that names nothing either ("I've added it and saved it")
#: it is one more unnamed write
_BARE = _Acknowledged()

#: the kinds of a joined note promise (compared by identity: only it makes ``Claim.note_promise``)
_NOTE_KINDS = tuple(["note"])


def _joined_note(ctx: _Unit, part: "_Part") -> bool:
    """"I'll add it AND MAKE A NOTE": the note promise of a statement that goes on with the subject before it, by the one note rule. What
    stood in front of that subject in the unit's own text still counts: a condition ("ONCE YOU CONFIRM, I'll ...")."""
    return bool(part.lead and ctx.lang.note_promise and not _note_offered(ctx.text, part.start, ctx.lang)
                and _note_promise(" ".join(part.toks), ctx.lang))


def _breaks(text: str) -> frozenset:
    """The word indexes that stand straight after a comma, semicolon, colon or dash, or open what Zoe says she said ('... and told you "I've')."""
    out, i = set(), 0
    for m in re.finditer("(?<!\\w)[\"\u201c'\u2018](?=\\w)", text):
        toks = tokenize(_last_chunk(text[:m.start()])[0])
        for lang in _langs():
            at = next((k for k, t in enumerate(toks) if t in lang.quoting.get("verbs", ())), None)
            if at is not None and not set(_speaker(toks[:at], lang)) - lang.subjects:
                out.add(len(tokenize(text[:m.start()])))
    for part in re.split(r"[,;:\u2014\u2013]|(?<=\s)-{1,2}(?=\s)", text)[:-1]:
        i += len(tokenize(part))
        out.add(i)
    return frozenset(out)


def _titles(text: str) -> frozenset:
    """The word indexes of what stands in quotes, and behind a colon."""
    out: set = set()
    for m in re.finditer("[\"\u201c]([^\"\u201d]+)[\"\u201d]|(?<!\\w)['\u2018]([^'\u2019]+)['\u2019](?!\\w)|:\\s(.+)", text):
        at = len(tokenize(text[:m.start()]))
        out |= set(range(at, at + len(tokenize(m.group(1) or m.group(2) or m.group(3)))))
    return frozenset(out)


def _blocker_spots(toks: list, lang: "_Lang") -> list:
    """``(index, phrase)`` of every blocker in the clause."""
    out = []
    for b in lang.blockers:
        words = b.split()
        if words[0] in toks:
            out += [(k, b) for k in range(len(toks) - len(words) + 1) if toks[k:k + len(words)] == words]
    return out


def _blocked_at(toks: list, i: int, spots: list, lang: "_Lang") -> frozenset:
    """The blockers that cancel a claim made by the verb at ``toks[i]``. BEFORE the verb every blocker cancels it ("I haven't made a
    note", "I did not save that, not yet"). AFTER the verb a NEGATION belongs to what was written, not to the writing ("I've made
    a note that Quillon lives in Perth, not Adelaide", "... can't eat nuts"), and so does every blocker inside the note's own words
    (``_content_from``); a hedge or a condition after the verb still cancels. A participle with no subject before it is an adjective
    when the clause has a finite verb of its own ("Saved notes can't be shared"), so there only a contrast is passed over: a
    negation standing alone, with no auxiliary in front of it ("Added oat milk to your list, not bread")."""
    if not spots:
        return frozenset()
    bare = i == 0 and lang.has_ellipsis
    content = _content_from(toks, i, lang)
    out = set()
    for k, b in spots:
        if k > i and (k > content or _inside_a_thing(toks, i, k, lang) or (b in lang.negations and (
                not bare or (b in lang.contrast_words and toks[k - 1] not in lang.auxiliaries)))):
            continue
        out.add(b)
    return frozenset(out)


def _inside_a_thing(toks: list, i: int, k: int, lang: "_Lang") -> bool:
    """Is the hedge at ``toks[k]`` the verb of a clause about the thing ("the milk you WANTED", "the alarm that you no longer NEED")?
    It says nothing of the act. A condition ("if you want") does."""
    if toks[k] in lang.conditionals | lang.attaching or (toks[k],) in lang.temporal_clause_starts or toks[k] in lang.when_verbs:
        return False
    who = next((m for m in range(k - 1, max(i + 1, k - 4), -1) if toks[m] in lang.subjects | lang.second_person), 0)
    return bool(who) and toks[who - 1] not in {*lang.blockers} | lang.coordinators and not set(toks[who:k]) & (lang.determining | lang.coordinators)


def _content_from(toks: list, i: int, lang: "_Lang") -> int:
    """Where the words OF the note begin, for the verb at ``toks[i]``: the "that" (or "saying", "to say") straight after a note noun behind it, when a
    clause follows ("a note THAT you want tea" - not the relative "a note that could help"); or one further on, or straight behind a verb
    of keeping in mind, when only a clause can follow ("a note for Robin THAT you ...", "noted THAT the ..." - not "added THAT the kids want").
    Past the end when there is none. THE one boundary: what cancels a claim (``_blocked_at``), what it writes to (``_own_words``) and what
    defers it (``_deferred``) all use it."""
    nouns = {p.split()[-1] for t in (lang.targets, lang.removal_only_targets or {}) for kind in lang.content_kinds for p in t.get(kind, ())}
    openers = lang.content_openers | lang.quoting.get("verbs", frozenset())
    opens = lang.determining | lang.subjects | lang.second_person | lang.relative_subjects
    things = nouns | {p.split()[-1] for ps in lang.targets.values() for p in ps}

    def clause(k: int) -> bool:                                 # "THE meeting is ...", "ROBIN AND SAM CAN'T ..."; not "that recipe", "that note, NOT yet"
        after = k + 1 + 2 * (toks[k + 1:k + 2] != [] and toks[k + 1] in lang.coordinators)
        return toks[k] in opens or (toks[k] not in things and after < len(toks) and toks[after] in (lang.auxiliaries | lang.negations) - lang.contrast_words)
    for k in range(i + 1, len(toks) - 1):
        if toks[k] in lang.coordinators:
            break
        if toks[k] in openers and ((k > i + 1 and toks[k - 1] in nouns and toks[k + 1] not in lang.auxiliaries and toks[k + 1] not in lang.blockers) or (
                clause(k + 1) and (set(toks[:k]) & nouns or toks[i] in lang.knowing_verbs and all(lang.is_modifier(t, by_suffix=True) or t in lang.attaching for t in toks[i + 1:k])))):
            return k
    return len(toks)


def _own_words(toks: list, i: int, breaks: frozenset, lang: "_Lang", after: list = ()) -> str:
    """The statement without what its note SAYS (``_content_from``): "a note that you can't attend THE MEETING" writes no meeting. Something new
    joined behind it is named again ("a note that you like tea AND A REMINDER for five", "along WITH A REMINDER"), and so is what a further
    act names that ``_parts`` did not split off ("Made a note that you like tea and DELETED the reminder"). A store it DENIES is not written to
    (``_denied_places``), and the one a next clause sets against that is ("not to your list BUT TO YOUR DIARY": ``after``)."""
    denied = _denied_places(toks, i, lang)
    other = next((m for m, t in enumerate(after) if not (t in lang.joiner_firsts | lang.placing or lang.is_modifier(t))), len(after)) if denied else 0
    instead = list(after[other:]) if denied and other < len(after) and _names_a_store(after, other, toks[i], lang) and not _own_statement(after[other:], lang) else []
    toks, breaks = [t for k, t in enumerate(toks) if k not in denied], frozenset(b - sum(d < b for d in denied) for b in breaks)

    def new(k: int) -> bool:
        beside = " ".join(toks[k - 2:k]) in lang.accompanying
        if not (beside or toks[k - 1] in lang.coordinators or k in breaks):
            return False
        act = next((m for m in range(k, len(toks)) if not lang.is_modifier(toks[m], by_suffix=True)), k)
        return toks[act] in lang.verbs or (_names_a_store(toks, k, toks[i], lang) and not _own_statement(toks[k:], lang))
    start = _content_from(toks, i, lang)
    end = next((k for k in range(start + 2, len(toks)) if new(k)), len(toks))
    return " " + " ".join(toks[:start] + _own_places(toks, start, end, lang) + toks[end:] + instead) + " "


def _denied_places(toks: list, i: int, lang: "_Lang") -> frozenset:
    """The indexes of each store the statement says the verb at ``toks[i]`` did NOT write to, with the denial in front: "to your list, NOT YOUR
    CALENDAR", "RATHER THAN TO YOUR DIARY". Only adverbs and a place word stand between, and the denial ends with that store ("not your list
    BUT YOUR DIARY")."""
    named = tuple(tuple(p.split()) for phrases_ in lang.targets.values() for p in phrases_)

    def run(r: int) -> int:
        return max([_store_run(toks, r, "", lang), *(r + len(p) for p in named if _at(toks, r, (p,)))])
    out: set = set()
    for k in range(i + 1, len(toks)):
        n = next((len(d) for d in lang.joined_denials if _at(toks, k, (d,))), 0) or int(toks[k] in lang.negations)
        m = k + n
        while n and m < len(toks) and (lang.is_modifier(toks[m]) or toks[m] in lang.placing):
            m += 1
        if not n or m >= len(toks):
            continue
        at = next((r for r in range(m, min(m + 4, len(toks))) if run(r) > r), -1)
        if at == m or (at > m and _singled_out(toks[m:m + 1], lang) and not set(toks[m:at]) & (lang.attaching | lang.coordinators)):
            out |= set(range(k, run(at)))
    return frozenset(out)


def _own_places(toks: list, start: int, end: int, lang: "_Lang") -> list:
    """The words of a note (``toks[start:end]``) that say where the WRITING verb put it, wherever they stand in them: "I've added a note that the
    dentist is at three TO YOUR CALENDAR for reference". A place the note's own verb takes is not one (``_takes_place``)."""
    out: list = []
    for k in range(start + 2, end - 2):
        if toks[k] not in lang.placing or not _singled_out(toks[k + 1:k + 2], lang):
            continue
        at = next((m for m in range(k + 2, min(k + 5, end)) if _store_run(toks, m, "", lang) > m), end)
        stop = min(end, _store_run(toks, at, "", lang)) if at < end else end
        if set(toks[at:stop]) & lang.store_names and not set(toks[k + 1:at]) & lang.attaching and not _takes_place(toks, start, k, lang):
            out += toks[k:stop]
    return out


def _takes_place(toks: list, start: int, k: int, lang: "_Lang") -> bool:
    """The place at ``toks[k]`` belongs to what the note says: it starts exactly where the object of the note's own verb ends ("that Sam ADDED
    MILK to the list", "that the milk WAS ADDED to the list"), or the thing IS there ("that milk IS on the list"). Anything in between ("that
    Sam put the bins OUT to your calendar") leaves it to the verb that wrote the note. Nothing is, or is booked, TO a calendar."""
    before = next((t for t in reversed(toks[start + 1:k]) if not lang.is_modifier(t) and t not in lang.determining), "")
    if toks[k] != "to" and (before in lang.auxiliaries | lang.passive_state | lang.negations
                            or re.sub(r"'(?:s|re)$", "", before) in (lang.subjects | lang.relative_subjects | lang.second_person) - {before}):
        return True
    return any(toks[m] in lang.placing_verbs and not _opens_thing(toks, m - 1, lang)
               and not (toks[k] == "to" and (lang.verbs.get(toks[m]) or ("",))[0] == "calendar")
               and _object_end(toks, m, lang) == k for m in range(start + 1, k))


def _object_end(toks: list, m: int, lang: "_Lang") -> int:
    """Where the object of the verb at ``toks[m]`` ends: ONE plain thing ("milk", "the milk", "Robin's milk", "the shopping list", "it"), none for
    a passive ("was ADDED"). Strict: no word is known to be a second noun, so in "the oat milk" as in "the bins out" it ends at the first."""
    if toks[m - 1] in lang.passive_state | lang.passive_past | lang.passive_done:
        return m + 1
    alone = lang.pointers | lang.universals | (lang.singling - lang.determining)       # "IT", "THOSE", "EVERYTHING", "TWO": a thing with no noun
    n = m + 1
    if n < len(toks) and toks[n] in alone:
        return n + 1
    if n < len(toks) and _singled_out(toks[n:n + 1], lang):
        n += 1
    if n >= len(toks) or toks[n] in lang.attaching | lang.singling | lang.harmless_endings | lang.auxiliaries or lang.is_modifier(toks[n]) or _is_time(toks, n, lang):
        return -1
    return max(n + 1, _store_run(toks, n, "", lang))


def _negates_object(toks: list, i: int, lang: "_Lang") -> bool:
    """The verb's own object is a negative ("I've added nothing", "I've made absolutely no note of it"): no write is claimed."""
    k = i + 1
    while k < len(toks) and (lang.is_modifier(toks[k], by_suffix=True) or toks[k] == "of"):
        k += 1                                          # "I've got rid OF nothing"
    return k < len(toks) and toks[k] in lang.negated_objects


def _removal_kinds(toks: list, i: int, lang: "_Lang", *, breaks=frozenset(), passive: bool = False, forget_turn=False,
                   beside: frozenset = frozenset(), names: frozenset = frozenset(), titles: frozenset = frozenset(), capitals: frozenset = frozenset()) -> tuple:
    """THE classifier of a removal: the RECEIPT kinds the removal verb at ``toks[i]`` claims, () when it claims none of Zoe's. Every
    removal judgement calls this one and none reads the object itself. The object (or passive subject) is split on "and" / commas;
    each conjunct is read by its OWN head noun (``_conjunct_kind``) and every kind needs its own receipt. ``breaks``: the indexes in
    ``toks`` that follow a comma. ``forget_turn`` (the person ordered a forget) is the ONLY thing read from the person's words. An "and"
    inside an item's own description stays in it: "the note about tea and the weather", "the meeting with Robin and Sam" are one thing
    (``_description``); what names a store of its own opens the next one ("... about tea and the shopping list"). A conjunct that names
    no store ("the milk") takes the store of the container behind it ("... and the eggs from your list"); beside a conjunct of another
    kind it is a list item, the only bare thing the brain can remove, so the
    other's receipt cannot vouch for it. When no conjunct claims anything of Zoe's, a bare one claims nothing either, unless a forget
    was ordered. No verb skips a conjunct. "Forgotten" only names the store of what it takes itself and of what names none
    (``own``: "I've forgotten that reminder"); a thing joined to it is read as after "removed" ("everything about Quillon and
    the milk" needs a list removal too). Another verb is another statement (``_parts``); the
    kinds the sentence's other statements remove are ``beside`` this one's bare things."""
    own = "forget" if (lang.verbs.get(toks[i]) or (lang.promise_verbs or {}).get(toks[i]) or ("",))[0] == "forget" else ""
    region = [(t, k) for k, t in enumerate(toks) if k > i]
    if passive:
        aux = next((k for k in range(i - 1, -1, -1) if toks[k] in lang.passive_done | lang.passive_past | lang.passive_state), i)
        aux -= bool(aux and toks[aux - 1] in lang.auxiliaries | {"have", "has"})
        region = [(t, k) for k, t in enumerate(toks) if k < aux] + region
    for k in sorted(titles):                                # 'the reminder "WATER THE FERNS"', "the reminder: WATER THE FERNS": what it says
        called = i + 1 < k <= len(toks) and toks[k - 1] in lang.title_leads
        if k - 1 not in titles and k > i + 1 and (called or any(_store_run(toks, m, toks[i], lang) == k for m in range(i + 1, k))):
            end = next((m for m in range(k, len(toks)) if m not in titles), len(toks))
            if not (set(toks[k:end]) & lang.universals and _has_topic(toks[k:end], lang)):
                region = [(t, m) for t, m in region if not k - called <= m < end]       # (the name, and the "called" in front of it)
    behind = _behind_a_name(toks, titles, capitals, lang)
    joining = {m for k in behind if " ".join(toks[k - 2:k]) in lang.accompanying for m in (k - 2, k - 1)}
    region = [(min(lang.coordinators) if k in joining else t, k) for t, k in region]         # "called Ferns ALONG WITH the milk": one more "and"
    parts, joins, commas, fresh = [[]], [""], [False], {0: False}
    for t, k in region:
        if t in lang.coordinators or (k in breaks | behind and parts[-1]):
            if parts[-1]:
                parts.append([])
                joins.append("")
                commas.append(False)
            commas[-1] = commas[-1] or k in breaks
            joins[-1] = "and" if t in lang.coordinators or k in behind else (joins[-1] or ",")
            if t in lang.coordinators:
                continue
        fresh[len(parts) - 1] = k in behind if not parts[-1] else fresh[len(parts) - 1]
        parts[-1].append(t)
    for n, part in enumerate(parts):
        if n and joins[n] == ",":
            parts[n] = _from_its_thing(part, lang)
            joins[n] = "and" if len(parts[n]) < len(part) else ","      # some word joined it, whichever
    whole = [_things_in(part, toks[i], lang, names) if part else [part] for part in parts]        # "the reminder ALONG WITH everything about ..."
    straight = [n and joins[n] == "and" and not m for n, things in enumerate(whole) for m in range(len(things))]      # the "and" itself, not "along with"
    commas = [c for c, things in zip(commas, whole) for _ in things]
    renewed = [fresh.get(n, False) and not m for n, things in enumerate(whole) for m in range(len(things))]
    joins = [j if not m else "and" for j, things in zip(joins, whole) for m in range(len(things))]
    parts = [thing for things in whole for thing in things]
    copulas = lang.passive_state | lang.passive_past | lang.passive_done
    read = []                                              # [(kind, named by its container, determined)]
    item: list = []                                        # the last thing read, when a description closes it ("the note about tea")
    listing = False                                        # "about tea, COFFEE and the weather"
    for n, part in enumerate(parts):
        if not part:
            continue
        if n and (part[0] in lang.subjects | lang.progressive_subjects | lang.second_person | {*lang.blockers, *lang.promise_blockers}
                  or (set(part) & copulas and _own_statement(part, lang))):
            break                                          # a new statement, or a contrast ("not the other one")
        kind, contained = _conjunct_kind(part, toks[i], lang, forget_turn)
        determined = part[0] in lang.determining
        if item and not contained and not renewed[n] and not (kind not in (BARE, None, "") and _singled_out(part, lang)):
            more = n + 1 < len(parts) and parts[n + 1] and straight[n + 1]
            if straight[n] and (listing or not commas[n]) and _same_sort(item, part, lang):
                listing = False
                continue                                   # "... about tea AND THE WEATHER", "with Robin AND SAM": still what it is about
            if joins[n] == "," and more and len(part) < 4 and not _opens_thing(part, 0, lang) and _same_sort(item, part, lang):
                listing = True
                continue
        first, told = _description(part, lang) if kind not in (BARE, None, "") and not contained else (0, [])
        if told and set(part[:first]) & lang.universals and _conjunct_kind(part[:first], toks[i], lang, forget_turn)[0] in (BARE, None, ""):
            told = []                                      # "everything about X": no item, but all there is of X
        item, listing = told, False
        if n and kind in (BARE, None):
            listed = joins[n] == "and" or (determined and "and" in joins[n + 1:])
            if not listed or all(lang.is_modifier(t, by_suffix=True) or t in lang.when_words for t in part):
                continue                                   # an aside (", as you asked", "and now")
        read.append((kind, contained, determined or renewed[n]))
    for n in range(len(read) - 2, -1, -1):
        if read[n][0] == BARE and read[n + 1][1]:
            read[n] = (read[n + 1][0], True, read[n][2])
    ordered = _truth(forget_turn)
    if own and read and read[0][0] not in (BARE, None, ""):
        read[0] = (own, *read[0][1:])                      # "I've forgotten that reminder": gone from memory, says the verb
    others = {k for k, *_ in read if k not in (BARE, None, "")} | beside
    out: list = [own] if own else []
    for n, (kind, _contained, determined) in enumerate(read):
        if kind == BARE:
            if others == {"forget"} and not determined:
                kind = "forget"                            # "Quillon and everything about her"
            elif others and not (own and not n):
                kind = "forget" if ordered and not determined else "list_removed"
            elif own:                                      # nothing beside it says memory: only the order, or the verb's own object
                kind = own if ordered or not n or not determined else "list_removed"
            else:                                          # "I've wiped the table.": ordinary talk, unless the person ordered a forget
                kind = UNTARGETED if ordered else ""
        elif kind is None:                                 # "it", "that": names nothing, so only a forget order says what it is
            kind = own or (UNTARGETED if ordered and not others else "")
        if kind and kind not in out:
            out.append(kind)
    return tuple(out)


def _behind_a_name(toks: list, titles: frozenset, capitals: frozenset, lang: "_Lang") -> frozenset:
    """The indexes where the name a thing is CALLED has ended: behind any joiner with a determiner or a word in lower case next ("called Ferns
    along with THE MILK", "... and MILK"), and in a name that opens with a capital at a determiner with a word in lower case next, whatever joins
    it ("called Ferns alongside THE MILK"). "Salt and PEPPER" goes on, so does "Water THE FERNS"; a name in quotes ends with them. What was left
    alone ("without the milk"), a time ("this morning") and a clause about the thing ("that you made") name nothing more."""
    def time_(k: int) -> bool:
        k += toks[k] in lang.time_openers
        return k < len(toks) and toks[k] in lang.when_words | lang.time_units and (
            k + 1 == len(toks) or toks[k + 1] in lang.attaching | lang.coordinators | lang.auxiliaries)
    out, lead, quoted = set(), -1, False                    # ``lead``: where the "called" of the name being read stands
    for k, t in enumerate(toks):
        if lead >= 0 and k not in titles and k > lead + 1:
            lower = k not in capitals
            if toks[k - 1] in lang.coordinators or " ".join(toks[k - 2:k]) in lang.accompanying:
                ends = (quoted or t in lang.determining or lower) and not (_is_time(toks, k, lang) and _is_time(toks, k - 2, lang))      # "for five AND SIX"
            else:
                ends = (quoted or lead + 1 in capitals) and t in lang.determining - lang.pronouns and k + 1 < len(toks) and (quoted or k + 1 not in capitals) \
                    and not (toks[k + 1] in lang.subjects | lang.second_person | lang.auxiliaries or time_(k + 1) or set(toks[max(lead + 1, k - 2):k]) & lang.exceptions)
            if ends:
                out.add(k)
                lead = -1
        if t in lang.title_leads:
            lead, quoted = k, k + 1 in titles
    return frozenset(out)


def _description(part: list, lang: "_Lang") -> tuple:
    """``(where the description of the removed ITEM ``part`` begins, its last words)``: what it is about, with, for ... ("the note about TEA").
    No words when nothing describes it, or when they name the store it came out of ("the meeting from YOUR CALENDAR")."""
    at = [k for k, t in enumerate(part) if k and t in lang.describing | lang.title_leads]
    if not at or (part[at[-1]] in lang.containers and _named_kinds(" " + " ".join(part[at[-1] + 1:]) + " ", lang)):
        return 0, []
    return at[0], part[at[-1] + 1:]


def _same_sort(told: list, more: list, lang: "_Lang") -> bool:
    """``more`` can go on with the description ``told``: a time only with a time ("for five AND SIX", not "for five AND THE MILK")."""
    def when(words: list) -> bool:
        return all(_is_time(words, k, lang) or t in lang.determining for k, t in enumerate(words))
    return bool(told) and when(told) == when(more)


def _things_in(part: list, verb: str, lang: "_Lang", names: frozenset) -> list:
    """The removed things ``part`` names: the first with all that belongs to it, and each thing left over behind it (``_unaccounted``)."""
    out, kept = [], False
    while part:
        k = max(1, _unaccounted(part, verb, lang, names))
        if kept:                                            # "everything except the milk FROM YOUR LIST": what all of it came out of
            out[-1] = out[-1] + part[next((m for m in range(k) if part[m] in lang.containers), k):k]
        else:
            out.append(part[:k])
        rest = part[k:]
        kept = rest and (rest[0] in lang.exceptions or (len(rest) > 1 and (rest[0],) in lang.carrying_joiners
                                                    and not (_opens_thing(rest, 1, lang) or lang.is_modifier(rest[1], by_suffix=True))))
        # (``kept``: "WITHOUT touching the others", "INSTEAD of the other one", "BUT left the meeting alone": the next thing was not removed)
        opens = next((m for m, t in enumerate(rest) if _opens_thing(rest, m, lang) or t in names or _store_run(rest, m, verb, lang) > m), 0)
        part = rest[opens:]
    return out or [part]


def _from_its_thing(part: list, lang: "_Lang") -> list:
    """What a comma sets off, from the thing it names on (", NEXT TO your alarm"). One that starts with its own phrase (", for your
    trip", ", ready for your trip") or tells the person what to do (", SAY keep the reminder") names no further thing."""
    if not part or part[0] in lang.attaching | lang.object_ends or (part[0] in lang.negations | lang.contrast_words and part[1:2] != ["to"]) or part[0] in lang.request_verbs | lang.exceptions:
        return [] if part and part[0] in lang.request_verbs | lang.exceptions else part
    k = next((k for k in range(len(part)) if _opens_thing(part, k, lang)), 0)
    return part if k and part[k - 1] in lang.abouts | lang.detail_openers - {"to"} else part[k:]


def _opens_thing(toks: list, k: int, lang: "_Lang") -> bool:
    """A thing of its own opens at ``toks[k]``. A pointer ("this", "that") does so only right before a store's noun ("that alarm", not "that you made")."""
    if toks[k] in lang.pointers:
        return _store_run(toks, k + 1, "", lang) > k + 1
    return toks[k] in lang.determining or (toks[k].endswith("'s") and toks[k] not in lang.clause_starts)


def _names_a_store(toks: list, k: int, verb: str, lang: "_Lang") -> bool:
    """A determined thing of a store opens at ``toks[k]``: "YOUR reminder", "THE LAST quick reminder", "TWO dentist appointments"."""
    if toks[k] not in lang.singling:
        return False
    end = next((m for m in range(k + 1, len(toks)) if toks[m] in lang.attaching | lang.coordinators | lang.auxiliaries), len(toks))
    return any(_store_run(toks, m, verb, lang) > m for m in range(k + 1, min(k + 4, end))) or bool(
        _named_kinds(" " + " ".join(toks[k + 1:min(k + 4, end)]) + " ", lang, verb))


def _singled_out(part: list, lang: "_Lang") -> bool:
    """``part``, which names a kind, does so with a determiner ("this alarm", "Robin's list", "three reminders"), not in passing ("tea and reminders")."""
    return any(t in lang.singling or _opens_thing(part, k, lang) for k, t in enumerate(part))


def _store_run(toks: list, k: int, verb: str, lang: "_Lang") -> int:
    """Where the run of store nouns starting at ``toks[k]`` ends ("calendar entry", "appointment reminder"); ``k`` when there is none."""
    phrases_ = [p.split() for t in (lang.targets, lang.removal_only_targets or {}) for kind, ps in t.items()
                if kind not in lang.fallback_kinds and kind not in lang.forget_turn_only_targets for p in ps]
    end = k
    while end < len(toks):
        n = max((len(p) for p in phrases_ if toks[end:end + len(p)] == p), default=0) or int(end > k and toks[end] in lang.store_tails)
        if not n:
            break
        end += n
    return end


def _unaccounted(part: list, verb: str, lang: "_Lang", names: frozenset) -> int:
    """Where the words of ``part`` stop belonging to its first thing (its length: they all do). FAILS SAFE: what may follow a thing is
    an allow-list - its own phrases (``attaching``: "for five", "about the ferns", "from your list"; "to water the ferns"; "you set"),
    a time, an ending that adds nothing - and whatever else stands there is something more, whether or not anybody ever listed the
    word that joins it ("along with", "alongside", "on top of")."""
    rel = lang.subjects | lang.second_person | lang.content_openers | (lang.object_ends - lang.attaching - {"with"})
    if len(part) > 1 and part[0] in lang.content_openers and part[1] in lang.subjects | lang.second_person:      # "forgotten THAT YOU like your tea black"
        return next((m for m in range(2, len(part)) if part[m] in lang.universals - lang.adverbs - lang.object_ends
                     or (_opens_thing(part, m, lang) and _store_run(part, m + 1, verb, lang) > m + 1)), len(part))
    phrase, strict, opened, odd, told, last, act = "object", False, True, None, None, -1, 0
    k = titled = 0
    while k < len(part):
        t, after = part[k], part[k + 1] if k + 1 < len(part) else ""
        run = _store_run(part, k, verb, lang)
        time_ = _is_time(part, k, lang) or (                       # "A MOMENT ago", "for THE NEXT DAY"; not "THE MORNING ALARM"
            k and t in lang.determining and (any(_is_time(part, m, lang) for m in range(k + 1, min(k + 3, len(part)))))
            and not any(_store_run(part, m, verb, lang) > m for m in range(k + 1, min(k + 4, len(part)))))
        if _opens_thing(part, k, lang) and not time_:
            if odd is not None:
                return odd
            owned = t.endswith("'s") and k and (_opens_thing(part, k - 1, lang) or (k > 1 and _opens_thing(part, k - 2, lang)))
            # "to give THE DOG HER tablet", "you WROTE THE code": nothing stands between the two that could join them
            twice = (phrase == "told" and last == k - 2) or (phrase == "rel" and k > 1 and part[k - 2] in lang.subjects | lang.second_person)
            if act and (t in lang.universals or any(_store_run(part, m, verb, lang) > m for m in range(k + 1, min(k + 4, len(part))))):
                return act                                  # "about the ferns INCLUDING your alarm"
            if not (opened or owned or twice):
                if phrase != "told" or told is None or k - told > 3:
                    return k
                told = None                                 # "to water THE FERNS": the one object of what it is to do
            opened, strict, last = True, False, k
            if k and t in lang.universals - lang.free_relatives and part[k - 1] not in lang.abouts | {"for"} and (
                    phrase in ("place", "topic") and (t not in lang.adverbs or _has_topic(part[k:], lang))):
                return k - 1 if part[k - 1] in lang.attaching else k     # "aside FROM EVERYTHING about ...": no place at all
        elif t in lang.title_leads and k and k >= titled:
            # "called WATER THE FERNS": all of it is the thing's name, up to a store's noun with a determiner of its own ("called Ferns
            # ALONGSIDE YOUR ALARM"; not the one object of its first word, "called MOVE THE MEETING"); how that is joined is judged below
            phrase, strict, opened, last = "topic", False, False, k
            titled = next((m for m in range(k + 3, len(part)) if _names_a_store(part, m, verb, lang)
                           or (part[m] in lang.universals - lang.free_relatives and _has_topic(part[m:], lang))), len(part))
            if titled < len(part):
                if titled > k + 3 and part[titled - 2] in lang.exceptions:
                    titled -= 1                             # "INSTEAD of your alarm"
                elif part[titled - 1] in {"to", "of", "by"}:
                    return titled                           # "ON TOP OF your alarm", "NEXT TO ..."
                titled -= 1
            k = titled
            continue
        elif k and t in lang.exceptions and phrase != "told":
            return k
        elif t in lang.pointers and opened:
            strict, opened = after not in rel and not (after and t not in lang.pronouns), t not in lang.pronouns
        elif t == "~" or (k and t in lang.verbs and not lang.verbs[t][3] and after in lang.attaching):
            phrase, strict, opened, last = "place", False, t == "~", k      # "before THE TRIP"; "the reminder SET for noon"
        elif t == "with":
            near = part[k + 1:]
            party = strict and bool(set(part[:k]) & set(lang.targets.get("calendar", ())))      # "the meeting with the team"
            if not party and (strict or (k - last > 2 and any(_opens_thing(near, m, lang) for m in range(len(near))))):
                return k
            if set(near[:1]) & lang.universals or any(_store_run(near, m, verb, lang) > m for m in range(len(near))):
                return k
            phrase, strict, opened = "topic", False, True
        elif t in rel and k and not (t in lang.pointers and opened) and part[k - 1] not in lang.abouts:
            phrase, strict, opened = "rel", False, False
        elif t in lang.contrast_words and after in lang.attaching:
            return k                                        # "NOT TO mention the milk"
        elif t in lang.attaching and k:
            if odd is not None:
                return odd
            if phrase in ("topic", "told", "rel") and k - last > 2 and t in lang.containers | {"to", "of", "by"} and any(
                    _store_run(part, m, verb, lang) > m and part[m] not in lang.store_names for m in range(k + 1, min(k + 5, len(part)))):
                return k                                    # "about the ferns NEXT TO your alarm": an alarm is no place
            if phrase in ("topic", "told", "rel") and k - last > 2 and t in {"to", "of", "from", "by"} and any(
                    part[m] in lang.containers and set(part[m + 1:]) & lang.store_names for m in range(k + 2, len(part))):
                return k                                    # "... NEXT TO the milk FROM YOUR LIST"
            topic = t in lang.abouts | lang.detail_openers | {"of"}
            known = not after or after in lang.attaching or _opens_thing(part, k + 1, lang) or after in names | lang.pointers | lang.harmless_endings \
                or _is_time(part, k + 1, lang) or _store_run(part, k + 1, verb, lang) > k + 1
            if t == "to" and not known:
                phrase, told = "told", k
            else:
                odd = None if known or topic else k         # "ON TOP of ...", "IN ADDITION to ...": not yet known to be a place
                phrase = "topic" if topic else "place"
            strict, opened, last = False, True, k
        elif run > k and phrase in ("object", "place"):
            k, strict, opened = run, True, False
            continue
        elif time_ or t in lang.harmless_endings or lang.is_modifier(t, by_suffix=True) or t in lang.subjects | lang.second_person | {"of"}:
            opened = (opened and not time_) or t == "of"
            counted = after.endswith("s") and k + 1 < len(part)             # "for ten minutes"
            strict = t != "of" and (strict or (time_ and not counted and (phrase == "place" or part[k - 1] in lang.attaching - lang.abouts)))
        elif strict or (run > k and phrase != "told" and not opened and part[k - 1] not in lang.determining and _after_name(part, k, lang, names)):
            return k
        elif t.endswith(lang.act_suffixes) and phrase == "topic":
            opened, phrase, told, act = False, "told", k, k if part[k - 1] not in lang.attaching else 0         # "about you BEING a teacher": what it is about does something, to one object
        elif k and part[k - 1] in names and not part[k - 1].endswith("'s") and t not in names and not t.endswith(lang.act_suffixes) and phrase != "told" and phrase != "rel":
            return k                                        # "about Quillon ALONGSIDE milk"
        else:
            opened = False
        k += 1
    return len(part)


def _has_topic(words: list, lang: "_Lang") -> bool:
    """"all the information ABOUT Quillon", "all I KNOW": where a thing starts, not what it is (``_conjunct_kind`` says that)."""
    return bool(set(words) & (lang.abouts | lang.knowing_verbs))


def _is_time(toks: list, k: int, lang: "_Lang") -> bool:
    t = toks[k]
    if t in lang.time_openers:                              # "NEXT week", "HALF past five"; not "NEXT to your alarm"
        return k + 1 < len(toks) and _is_time(toks, k + 1, lang)
    return t in lang.when_words | lang.counts | lang.time_units or any(c.isdigit() for c in t) or t == "~"


def _after_name(part: list, k: int, lang: "_Lang", names: frozenset) -> bool:
    return any(t in names and not t.endswith("'s") for t in part[:k])


def _conjunct_kind(part: list, verb: str, lang: "_Lang", forget_turn) -> tuple:
    """``(kind, named by its container)`` of one removed thing, by its head noun (the words before its first preposition or
    relative), in this order: a store's own noun -> that store only; a piece of text or talk, or a matter settled ("cleared UP") -> ""
    (no store claim); the container it came out of; a noun that is a store's only when it stands alone ("the song", "the scene", not
    "the scene where they meet"); a thing this guard does not own -> ""; then Zoe's memory: "forget" when it is tied to a topic or to
    what she held, ``UNTARGETED`` for what the person told her, ``BARE`` for a thing with no such mark, None for a pronoun."""
    if part[0] in lang.hold_words and len(part) > 1 and part[1] in lang.determining:
        part = part[1:]
    cut = next((k for k, t in enumerate(part) if t in lang.abouts | lang.containers
                or (t in lang.object_ends | (lang.attaching - lang.settling - {"of", "out"}) and not (t in lang.pointers and (not k or part[k - 1] in lang.universals)))    # "THAT reminder"
                or (k and (t in lang.subjects | lang.second_person | {"i'd", "we'd"}))
                or (t == "of" and k and (part[k - 1] in lang.knowledge_nouns or part[k - 1] == "out"))), len(part))
    head, tail = part[:cut], part[cut:]
    named = _store_of(head, verb, lang)
    if named:
        return named, False
    if set(head) & (lang.own_things | lang.settling):
        return "", False
    for k, t in enumerate(tail):                           # what it was taken out of
        if t in lang.containers | {"on", "in"} or (t == "of" and k and tail[k - 1] == "out") or (t == "of" and head[-1:] == ["out"]):
            inside = tail[k + 1:]
            store = _store_of(inside, verb, lang)
            if store and not (store == "forget" and t in ("on", "in")):
                return store, True
            words = " " + " ".join(inside) + " "
            if t in lang.containers | {"of"} and inside and (inside[0] in lang.determining or set(inside) & lang.own_things
                                                             or any(_has_phrase(words, o) for o in lang.other_targets)):
                return "", False                           # "... from the draft"
    padded = " " + " ".join(head) + " "
    alone = next((k for k, ps in (lang.removal_alone_targets or {}).items() if any(_has_phrase(padded, p) for p in ps)), "")
    if alone and (not tail or (tail[0] in ("in", "on", "at") and not set(tail) & lang.own_things)):    # "... in the kitchen"
        return _action_kinds((alone,), "remove", lang)[0], False
    if alone or any(_has_phrase(padded, o) for o in lang.other_targets):
        return "", False
    known = "" if verb in lang.not_memory_verbs else _tied_to_memory(part, lang)     # "cancelled everything about the party"
    if known:
        return known, False
    if any(_has_phrase(padded, b) for k in lang.forget_turn_only_targets for b in (lang.removal_only_targets or {}).get(k, ())):
        return ("forget" if _truth(forget_turn) else ""), False          # "a few details" are Zoe's only on a forget order
    if all(t in (lang.determining - lang.universals) | lang.adverbs | lang.hold_words or lang.is_modifier(t, by_suffix=True) for t in head) and not (head and _all_that(part, len(head) - 1, lang)):
        return None, False
    return BARE, False


def _store_of(words: list, verb: str, lang: "_Lang") -> str:
    """The removal kind of the store the words name: the LAST one, the head of a compound ("the calendar note" is a note); ""."""
    padded = " " + " ".join(words) + " "
    table = {**{k: lang.targets[k] for k in _named_kinds(padded, lang, verb) if k in lang.targets},
             **{k: ps for k, ps in (lang.removal_only_targets or {}).items() if k not in lang.forget_turn_only_targets}}
    best, kind = -1, ""
    for k, ps in table.items():
        for p in ps:
            at = padded.rfind(" " + p + " ")
            if at >= 0 and at + len(p) > best:
                best, kind = at + len(p), k
    return _action_kinds((kind,), "remove", lang)[0] if kind else ""


def _tied_to_memory(r: list, lang: "_Lang") -> str:
    """"forget" when a quantifier or a noun of knowing is tied to a topic ("the information about Quillon", "everything on Quillon";
    not "the sticker about recycling") or to what Zoe held ("all I know",
    "what I'd noted"); ``UNTARGETED`` when it is only what the person said ("everything you told me": which store held it is not
    said); "" when it is neither."""
    held = lang.universals | lang.knowledge_nouns | {p for k in ("note", "memory") for p in lang.targets.get(k, ())}
    about = next((k for k, t in enumerate(r[:-1]) if k and (
        (t in lang.abouts and set(r[:k]) & held and (set(r[:k]) & lang.universals or not (r[k + 1] in lang.when_words or r[k + 1].isdigit())))
        or (t in ("on", "of") and (r[k - 1] in lang.knowledge_nouns | lang.universals or r[k - 1] in lang.knowing_verbs)
            and r[k + 1] not in lang.determining))), None)
    knew = any(k and t in lang.subjects | lang.progressive_subjects | {"i'd", "we'd"} and _held(r[k + 1:], lang) for k, t in enumerate(r))
    head = r[:about] if about is not None else r
    if (knew or about is not None) and not all(t in lang.determining - lang.universals for t in head):
        return "forget"
    told = any(k and t in lang.second_person and set(r[k + 1:k + 3]) & lang.telling_verbs and set(r[:k]) & lang.universals
               for k, t in enumerate(r))
    return UNTARGETED if told else ""


def _held(said: list, lang: "_Lang") -> bool:
    """What follows "I": it knew or kept something ("I'd noted", "I have saved", "I had" and no more). "The salt I had ADDED" is not that."""
    while said and lang.is_modifier(said[0], by_suffix=True):
        said = said[1:]
    if not said or said[0] in lang.knowing_verbs:
        return bool(said)
    if said[0] in lang.passive_past and set(said[1:2]) & lang.telling_verbs:
        return True                                         # "what I was told"
    return said[0] in lang.holding_verbs and (len(said) < 2 or said[1] in lang.knowing_verbs | lang.abouts | {"on", "of", "for", "in"})


#: the claim kind of a removal that names no target; what backs it is its row in ``write_receipts.BACKED_BY``
UNTARGETED = "removed"
#: a conjunct that names a thing and nothing else ("the milk", "Quillon"): ``_removal_kinds`` says what it means in its sentence
BARE = "bare"


def _takes_away(spec: tuple) -> bool:
    return spec[4] == "remove" or spec[0] == "forget"


def _deferred(toks: list, i: int, offset: int, breaks: frozenset, after: list, lang: "_Lang") -> bool:
    """A deferral closes the clause of the completed verb at ``toks[i]`` ("I've made a note of that, not yet", "... later", "... when I
    can"): the write is put off, so it is a PROMISE. ``after``: the clause behind it ("when I can" is split off as one). Not a
    deferral of the write: the end of a content clause ("a note that you'll call later"), a time the thing is FOR ("a note for
    later"), and, with no break in front of it, the end of what a note is to say ("a note to call her later") - unless it says NOT."""
    if tuple(after) in lang.claim_deferrals:
        return _content_from(toks, i, lang) == len(toks)
    k = next((len(toks) - len(d) for d in lang.claim_deferrals if len(d) < len(toks) - i and tuple(toks[-len(d):]) == d), 0)
    if not k or k > _content_from(toks, i, lang) or toks[k - 1] in lang.deferral_objects:
        return False
    if offset + k in breaks or toks[k] in lang.contrast_words:
        return True
    nouns = {p.split()[-1] for kind in lang.content_kinds for p in lang.targets.get(kind, ())}
    return not any(toks[j - 1] in nouns and toks[j] in lang.detail_openers for j in range(i + 2, k))


def _action_kinds(kinds: tuple, action: str, lang: "_Lang") -> tuple:
    """The receipt kinds a claim needs: its target kinds, or - for a REMOVAL verb - their removal kinds ("list" -> "list_removed",
    a note / memory -> "forget"; ``removal_kinds`` data), or for a CHANGE verb their change kinds ("calendar" -> "calendar_changed";
    ``change_kinds``)."""
    if not action:
        return kinds
    if action == "update":
        return tuple((lang.change_kinds or {}).get(k, k) if k in lang.update_change_kinds else k for k in kinds)
    table, suffix = ((lang.removal_kinds, "_removed") if action == "remove" else (lang.change_kinds, "_changed"))
    out: list = []
    for k in kinds:
        r = (table or {}).get(k) or f"{k}{suffix}"
        if r not in out:
            out.append(r)
    return tuple(out)


def _own_object(kind: str, padded: str, lang: "_Lang") -> Optional[bool]:
    """For a kind with its own objects (``kind_objects``: "device"): True when the clause names one ("the light", "it"), False
    when it names none (the verb is then no claim at all). None for every other kind."""
    objects = (lang.kind_objects or {}).get(kind)
    if objects is None:
        return None
    return any(_has_phrase(padded, o) for o in objects)


def _changes_no_stored_thing(toks: list, i: int, lang: "_Lang") -> bool:
    """The change verb at ``i`` has one of ``change_blockers`` as its OWN object - "changed my mind (about that reminder)",
    "changed course", "changed the subject": no stored thing is changed. Only the words straight after the verb count: a
    blocker word later in the clause is content ("I've updated your notes about the course" is still a note-change claim)."""
    rest = toks[i + 1:]
    return any(rest[:len(b.split())] == b.split() for b in lang.change_blockers)


def _particle_after(toks: list, i: int, particles: frozenset) -> bool:
    """A verb that needs a particle ("taken … OFF", "forgotten THAT") has one later in its clause; True when it needs none."""
    return not particles or any(t in particles for t in toks[i + 1:])


def _phrase_claim(toks: list, lang: "_Lang") -> tuple:
    """``(index, kind)`` of a whole-phrase claim ("got that noted"), else ``(0, None)``."""
    if not lang.claim_phrases:
        return 0, None
    for k in range(len(toks)):
        for ptoks, kind in lang.claim_phrases:
            if tuple(toks[k:k + len(ptoks)]) == ptoks:
                return k, kind
    return 0, None


# ── the note promise ("I'll make a note") ──────────────────────────────────────────────────────────────────────────────
# One rule for the whole SENTENCE (``note_promise`` in the lexicon holds its words), apart from the older kinds' per-clause rules.
_NOTE_FIELDS = ("phrases", "subjects", "adverbs", "joiners", "denials", "offers", "deferrals", "counted_deferrals", "numbers", "objects")
_NOTE_CLAUSE_SPLIT = re.compile(r"[,;:\u2014\u2013]|\s-+\s")
def _at(toks: list, i: int, phrases_: tuple) -> bool:
    """Does one of ``phrases_`` start at ``toks[i]``?"""
    return any(tuple(toks[i:i + len(p)]) == p for p in phrases_)


def _within(toks: list, phrases_: tuple) -> bool:
    return any(_at(toks, i, phrases_) for i in range(len(toks)))


def _note_subject(toks: list, k: int, lang: "_Lang") -> int:
    """Where the first-person promise subject ("I'll", "let me") standing directly in front of the note phrase at ``toks[k]`` starts, or
    -1. Only an adverb of the closed list may stand between ("I'll just make a note"). "I'll add it and make a note" has no subject of
    its own there: that statement is read behind the subject it goes on with (``_joined_note``)."""
    n = lang.note_promise
    while k and (toks[k - 1],) in n["adverbs"]:
        k -= 1
    # each subject at its FULL length ("i am going to" is four words)
    return next((k - len(p) for p in n["subjects"] if k >= len(p) and tuple(toks[k - len(p):k]) == p), -1)


def _note_clauses(text: str, lang: "_Lang") -> list:
    """The sentence's clause starts (word indexes): after a comma-like break, and after and / or / but / so / then."""
    starts, i = {0}, 0
    for part in _NOTE_CLAUSE_SPLIT.split(text):
        starts.add(i)
        for tok in tokenize(part):
            i += 1
            if (tok,) in lang.note_promise["joiners"]:
                starts.add(i)
    return sorted(starts)


def _note_offered(text: str, start: int, lang: "_Lang") -> bool:
    """A clause of ``text`` up to word ``start`` opens with a condition ("ONCE YOU CONFIRM, I'll open it and make a note")."""
    toks = tokenize(text)
    for c in (c for c in _note_clauses(text, lang) if c <= start):
        while c < start and toks[c] in lang.discourse:
            c += 1
        if c < start and _at(toks, c, lang.note_promise["offers"]):
            return True
    return False


def _note_mood(text: str, start: int, end: int, lang: "_Lang") -> str:
    """The SENTENCE's mood, decided once: ``offer`` when a clause up to the promise's subject (``start``) opens with a condition ("If
    you want, ..."), ``deferred`` when the words straight after the phrase (past "of that") put the note itself off ("make a note of
    that later", "make a note once you confirm") with no punctuation before them, else ``promise``. Anything further on belongs to what the note says ("a note to
    tell Corvin and remind him WHEN he asks") or to another verb ("a note and then LATER explain it"), and defers nothing."""
    n, toks = lang.note_promise, tokenize(text)
    if _note_offered(text, start, lang):
        return "offer"
    after = end + next((len(p) for p in n["objects"] if _at(toks, end, (p,))), 0)
    i = 0
    for part in _NOTE_CLAUSE_SPLIT.split(text)[:-1]:
        i += len(tokenize(part))
        if end <= i <= after:
            return "promise"        # punctuation ends the note's own clause: "I'll make a note, later we can discuss it"
    end = after
    # "in twenty minutes" (``counted_deferrals``): "number" stands for up to three digits or one of the ``numbers`` words
    counted = ["number" if (t.isdigit() and len(t) <= 3) or (t,) in n["numbers"] else t for t in toks[end:]]
    return "deferred" if _at(toks, end, n["deferrals"]) or _at(counted, 0, n["counted_deferrals"]) else "promise"


def _note_promise(text: str, lang: "_Lang") -> bool:
    """Does this sentence promise a note? The phrase may sit anywhere in it, right
    behind a subject of its own (``_note_subject``); the sentence's mood must be ``promise``; and no negation stands before it in its subject's own
    clause ("I don't think I'll make a note"). A negation in another clause changes nothing."""
    if not lang.note_promise:
        return False
    toks = tokenize(text)
    for k in range(len(toks)):
        size = next((len(p) for p in lang.note_promise["phrases"] if tuple(toks[k:k + len(p)]) == p), 0)
        s = _note_subject(toks, k, lang) if size else -1
        if s < 0:
            continue
        before = toks[max(c for c in _note_clauses(text, lang) if c <= s):s]
        negations = tuple(tuple(b.split()) for b in lang.blockers if b not in lang.promise_blockers) + lang.note_promise["denials"]
        if not _within(before, negations) and _note_mood(text, s, k + size, lang) == "promise":
            return True
    return False


def _note_hold(toks: list, *, partial_tail: bool) -> bool:
    """Do these words hold the note phrase with its first-person subject (``_note_subject``) - in full, or (``partial_tail``: more may
    arrive) as a start the words END in? The hold so begins at "I'll make"; a "make" with no such subject never holds."""
    for lang in _langs():
        for p in (lang.note_promise or {}).get("phrases", ()):
            for k in range(min(len(toks), LEAD_TOKENS)):
                got = tuple(toks[k:k + len(p)])
                if (got == p or (partial_tail and got == p[:len(got)])) and _note_subject(toks, k, lang) >= 0:
                    return True
    return False


def standing_allowed(user_text: str) -> bool:
    """False when the user's own turn opens with a describe-question ("what reminders have I got?", ``standing_skip_openers``):
    a future-tense reply then describes what exists ("I'll remind you at 2:30") rather than promising a write."""
    toks = tokenize(user_text or "")
    langs = _langs()
    discourse = frozenset().union(*(lang.discourse for lang in langs)) if langs else frozenset()
    while toks and toks[0] in discourse:
        toks = toks[1:]
    return not any(toks[:len(p)] == list(p) for lang in langs for p in lang.standing_skip_openers)


def _named_kinds(padded: str, lang: "_Lang", verb: Optional[str] = None) -> tuple:
    """The known target kinds a clause names ("… to your shopping list" -> ("list",)). A ``fallback_kinds`` noun ("the heater")
    counts only when no other kind is named ("I've set a reminder to check the heater" is a reminder claim)."""
    for other in lang.compound_other_targets:
        if _has_phrase(padded, other):
            padded = padded.replace(" " + other + " ", " ")
    named = tuple(kind for kind, phrases_ in lang.targets.items() if any(_has_phrase(padded, p) for p in phrases_))
    if verb is not None and lang.target_verbs:
        # ``verb``: the claim verb of the clause (None = a user's request, where any naming counts)
        named = tuple(k for k in named if k not in lang.target_verbs or verb in lang.target_verbs[k])
    if verb is not None and lang.verb_kinds and verb in lang.verb_kinds:
        # "started reviewing your calendar" names no write
        named = tuple(k for k in named if k in lang.verb_kinds[verb])
    primary = tuple(k for k in named if k not in lang.fallback_kinds)
    if not primary:
        return named
    # A fallback noun beside a primary kind is usually part of what the primary thing is ABOUT ("a reminder to check the
    # heater", "... the fan and the oven"). It is its own claimed action only when it is DIRECTLY joined to a primary target
    # ("set the reminder AND the heater to 21"): then both kinds are kept and each needs its own receipt.
    prim = tuple(p for k in primary for p in lang.targets[k])
    return tuple(k for k in named if k not in lang.fallback_kinds or _coordinated(padded, lang.targets[k], prim, lang))


def _coordinated(padded: str, phrases_: tuple, primary_phrases: tuple, lang: "_Lang") -> bool:
    """One of ``phrases_`` is joined by a coordinator ("and") straight to a primary target noun. All the words are the lexicon's
    (``coordinators``, ``determiners``)."""
    toks = padded.split()

    def spans(phrase: str):
        w = phrase.split()
        return [(i, i + len(w)) for i in range(len(toks) - len(w) + 1) if toks[i:i + len(w)] == w]

    prim = [sp for p in primary_phrases for sp in spans(p)]
    for p in phrases_:
        for a, b in spans(p):
            # "<fallback> and [the] <primary>"
            if b < len(toks) and toks[b] in lang.coordinators:
                k = b + 1
                while k < len(toks) and toks[k] in lang.determining:
                    k += 1
                if k < len(toks) and any(s == k for s, _e in prim):
                    return True
            # "<primary> and [the] <fallback>"
            k = a - 1
            while k >= 0 and toks[k] in lang.determining:
                k -= 1
            if k >= 1 and toks[k] in lang.coordinators and any(e == k for _s, e in prim):
                return True
    return False


#: kind -> the brain tools that can make that act (from the lexicon's ``_kind_tools``, filled by :func:`_langs`)
_KIND_TABLE: dict = {}
#: the brain's tool names now (``self_model_registry.json``), or None until :func:`warm` has read it. It is read ONLY by the
#: start-up warm-up: a guarded turn never opens it, so a cold turn reads exactly the one file main reads (the lexicon).
_TOOLS: Optional[frozenset] = None


def _load_tools() -> None:
    """Read the registry snapshot the self-model reads (mirrored from the sidecar's tool groups). Blocking: warm-up only."""
    global _TOOLS
    try:
        reg = json.loads((DATA_PATH.parent / "self_model_registry.json").read_text(encoding="utf-8"))
        _TOOLS = frozenset(set(reg.get("core") or ()) | {t for _, names in (reg.get("groups") or ()) for t in names})
    except Exception:  # noqa: BLE001 - unknown capability = the "didn't manage" line, never a crash
        _TOOLS = None


def _kind_tools() -> tuple:
    """``(kind -> tool names, the tools that exist)``. Before the warm-up the tool set is unknown (empty): every kind then
    counts as doable and an unbacked claim gets the "didn't manage" line, as on main."""
    _langs()
    return _KIND_TABLE, _TOOLS


def can_do(kind: str) -> bool:
    """False only when the table names the kind and none of its tools exists: the act is a capability gap ("can't yet")."""
    table, tools = _kind_tools()
    return tools is None or kind not in table or any(t in tools for t in table[kind])


def _honest_line(kinds: tuple, lang: "_Lang") -> str:
    """The honest line for a claim of ``kinds``: the first kind no tool can do says "can't yet" (``cant_by_kind``); else the
    first kind's "didn't manage" line (``honest_by_kind``), else the generic one."""
    for k in kinds:
        if not can_do(k) and (lang.cant_by_kind or {}).get(k):
            return lang.cant_by_kind[k]
    return (lang.honest_by_kind or {}).get(kinds[0], lang.honest) if kinds else lang.honest


def _promised_now(toks: list, i: int, padded: str, lang: "_Lang") -> bool:
    """The promise verb at ``toks[i]`` is led by a promise subject ("I'll", "we'll") through nothing but openers and modifiers, and
    its clause says NOW ("now", "right away"): "I'll add that to your list right now" - not "I'll add it later", "I can add it"."""
    if not any(_has_phrase(padded, w) for w in lang.immediacy):
        return False
    return _promise_led(toks, i, lang)


def _promise_led(toks: list, i: int, lang: "_Lang") -> bool:
    """The promise verb at ``toks[i]`` is led by a promise subject ("I'll", "we'll", "let me") through nothing but openers and
    modifiers."""
    if not lang.promise_subjects:
        return False
    for j in range(i - 1, max(-1, i - 1 - _SUBJECT_REACH), -1):
        tok = toks[j]
        # a subject of up to three words ending here: "I'll", "I will", "I'm going to"
        if any(" ".join(toks[j - n:j + 1]) in lang.promise_subjects for n in range(0, min(3, j + 1))):
            return True
        if not (tok in lang.openers or tok in lang.promise_fillers or lang.is_modifier(tok, by_suffix=True)):
            return False
    return False


def _assured_now(toks: list, i: int, padded: str, lang: "_Lang", implied_kind: Optional[str]) -> bool:
    """The promise verb at ``toks[i]`` is led by an assurance subject ("I can") through nothing but openers and modifiers, in a turn
    whose write was deferred to the brain or with an immediacy word in its clause (the caller has already found an assurance word in
    the unit): "I can certainly set that reminder for you" said in answer to "remind me …" - QA 2026-11-05, where the tool then
    failed and the reply read as done before its apology."""
    if not lang.assurance_subjects:
        return False
    if not implied_kind and not any(_has_phrase(padded, w) for w in lang.immediacy):
        return False
    for j in range(i - 1, max(-1, i - 1 - _SUBJECT_REACH), -1):
        tok = toks[j]
        if j > 0 and f"{toks[j - 1]} {tok}" in lang.assurance_subjects:
            return True
        if not (tok in lang.openers or lang.is_modifier(tok, by_suffix=True)):
            return False
    return False


def _passive_aux(pre: list, lang: "_Lang") -> str:
    """The passive auxiliary just before a claim verb, looking back over adverbs ("was just added", "has been successfully
    added"); "" when there is none. A subject of any length may stand before it ("The appointment on Friday was added")."""
    for tok in reversed(pre):
        if tok in lang.passive_done or tok in lang.passive_past or tok in lang.passive_state:
            return tok
        if not lang.is_modifier(tok, by_suffix=True):
            return ""
    return ""


_SUBJECT_REACH = 6      # how far back from the claim verb a first-person subject may stand ("I have now definitely gone ahead and added")


def _has_subject_before(toks: list, i: int, lang: "_Lang", extra_subjects: frozenset, aux: frozenset) -> bool:
    """A first-person subject leads the verb at ``toks[i]`` ("I'm adding", "I am now adding")."""
    return _subject_then_modifiers(toks, i, lang, extra_subjects, aux)


def _subject_then_modifiers(toks: list, i: int, lang: "_Lang", extra_subjects: frozenset = frozenset(),
                            aux: frozenset = frozenset()) -> bool:
    """True when the claim verb at ``toks[i]`` is led by a first-person subject through nothing but openers, claim words and
    modifiers - listed ones or any adverb by suffix ("I've definitely added", "we have quietly set"). The subject is what makes a
    suffix word safe to trust: "Emily added the milk" has none and stays someone else's write; "I think Mum added" is cut by
    "think", which is neither a hold word nor a modifier."""
    for j in range(i - 1, max(-1, i - 1 - _SUBJECT_REACH), -1):
        tok = toks[j]
        if tok in lang.subjects or tok in extra_subjects:
            return True
        if tok in aux and j > 0 and toks[j - 1] in lang.subjects:
            return True                 # "I am adding", "we are setting": the progressive's own auxiliary after its subject
        if not (tok in lang.hold_words or lang.is_modifier(tok, by_suffix=True)):
            return False
    return False


_BREAK_RE = re.compile(r"[a-z0-9']+|[,;:—–]|(?<=\s)-{1,2}(?=\s)")     # (a SPACED hyphen is a dash; "to-do" is not)
_BREAKS = frozenset({",", ";", ":", "—", "–", "-", "--"})


def _clauses(text: str, lang: "_Lang") -> list:
    """``(offset, tokens, temporal_tail, head, carries)`` for each clause of ``text`` - ``offset`` is how many words precede the clause in
    the unit; ``temporal_tail`` is True when a trailing temporal clause ("… after you asked me to") was split off right after it;
    ``head`` is how many leading words of THIS clause are the temporal phrase that split it off (0 for any other clause);
    ``carries``: the clause may go on with the subject before it (behind a comma, ";", a dash, "but", "then" - not behind "so", "because", "if"). The
    word tokens split into clauses: at ``; : -`` always, at a comma that is followed by a new subject
    (``clause_starts`` / subjects / second person) or a joiner, and at every joiner word (``clause_joiners`` - "but", "so",
    "as", "because"… per language DATA; the joiner itself belongs to neither clause). A comma inside a list of items does
    not split ("I've added milk, eggs and bread to your list")."""
    items = [t.strip("'") if t[0] == "'" or t[-1] == "'" else t for t in _BREAK_RE.findall(_fold(text))]
    items = [t for t in items if t]
    for p in lang.long_coordinators:                    # "as well as" is one more "and"
        for k in range(len(items) - len(p) + 1):
            if tuple(items[k:k + len(p)]) == p:
                items[k:k + len(p)] = [min(lang.modifiers)] * (len(p) - 1) + [min(lang.coordinators)]
    for p in lang.affirming_negations:
        for k in range(len(items) - len(p) + 1):
            if tuple(items[k:k + len(p)]) == p and not any(d[0] == p[0] and items[k + len(p):k + len(p) + 1] == [d[-1]] for d in lang.claim_deferrals):
                items[k:k + len(p)] = [min(lang.modifiers)] * len(p)       # an adverb in its place, so word positions do not shift ("not just YET" is a deferral)
    starts = lang.clause_starts | lang.subjects | lang.second_person
    clauses: list = []
    cur: list = []
    seen = 0            # words consumed so far (joiners included) = the offset of the clause being built
    cur_off = 0
    cur_head = 0        # words of the clause being built that are the temporal phrase which split it off
    i = 0

    cur_carries = True
    cur_soft = False    # a prepositional time phrase ("after lunch") was passed over inside the clause being built

    def close(temporal_tail: bool = False) -> None:
        nonlocal cur, cur_off, cur_head, cur_soft, cur_carries
        if cur:
            clauses.append((cur_off, cur, temporal_tail or cur_soft, cur_head, cur_carries))
            cur_carries = True
        cur = []
        cur_off = seen
        cur_head = 0
        cur_soft = False

    while i < len(items):
        tok = items[i]
        if tok in _BREAKS and tok != ",":
            close()
        elif tok == ",":
            j = next((k for k in range(i + 1, len(items)) if items[k] not in _BREAKS), len(items))
            nxt = items[j] if j < len(items) else ""
            if nxt in starts or _comma_joiner(items, j, lang, starts):
                close()
        else:
            if tok in lang.conditionals and cur:
                # "I've added milk to your list, if that's okay": the hedge is a clause of its own and blocks only itself. A LEADING
                # "if" stays in its clause (and blocks it), so "If it's added, great" is still not a claim (review, #2004).
                close()
                cur_carries = False
            temporal = _temporal_at(items, i, lang)
            if temporal and cur and _word_follows(items, i + temporal, lang):
                if _clause_starts_at(items, i + temporal, lang):
                    # "I've added milk to your list, after you asked me to": the trailing temporal clause is a clause of its own
                    # (its own leading "after" blocks only IT), so it never disables the completed claim before it. A LEADING
                    # "When I've added it, I'll tell you" stays one clause and stays blocked.
                    close(temporal_tail=True)
                    cur_head, cur_carries = temporal, False
                else:
                    # "I've put the dentist after lunch in your calendar": a time PHRASE, not a clause. It is neither a split nor a
                    # blocker, but each of its words keeps its place as a placeholder so word positions (the 12-word bound
                    # streaming depends on) do not shift.
                    cur_soft = True
                    cur.extend(["~"] * temporal)
                    seen += temporal
                    i += temporal
                    continue
            joiner = next((len(j) for j in lang.joiners if items[i:i + len(j)] == list(j)), 0)
            if joiner:
                close()
                cur_carries = tuple(items[i:i + joiner]) in lang.carrying_joiners
                seen += joiner
                cur_off = seen
                i += joiner
                continue
            cur.append(tok)
            seen += 1
        i += 1
    close()
    return clauses


@dataclass(frozen=True)
class _Part:
    """One statement: at most one claim verb of its own, in front of it the subject it has or goes on with."""
    offset: int                 # ``toks[k]`` is word ``offset + k`` of the unit (for the words behind the subject it goes on with)
    start: int                  # the unit word its own words begin at
    toks: list
    lead: int                   # how many leading words are the subject taken over from the statement before
    joined: bool                # opened by its own verb: it goes on with the subject before it
    verb: str                   # the claim verb it can make a claim with, "" when it has none
    removal: bool
    temporal_tail: bool
    head: int
    after: list                 # the words of the clause behind it ("when I can")
    offered: bool               # "Tell me the day AND I'll add it": a promise on a condition
    opens_condition: Optional[int]      # "... AND if you like": the first statement this condition is about


@dataclass(frozen=True)
class _Mood:
    """Who the statement is about and how it speaks, for a next one with no subject of its own."""
    mode: str                   # "done" / "doing" / "promise" / "passive"; "" = not Zoe's act, nothing goes on with it
    subject: tuple              # "i"
    lead: tuple                 # "i've already"
    verb: str = ""              # its claim verb
    denied: tuple = ()          # ("not",) when that verb was denied behind a join: its next OBJECT is denied too, a next verb is not
    said: frozenset = frozenset()       # every (kind, completed) the units before claimed, and how many writes they did not name
    unnamed: int = 0
    kinds: frozenset = frozenset()      # what the units before removed: a bare thing in the next one ("..., and the milk") stands beside it


_NO_MOOD = _Mood("", (), ())


def _parts(text: str, lang: "_Lang", carried: Optional[_Mood] = None, forget_turn=False) -> tuple:
    """THE splitter: ``(statements, what a next one goes on with)``. The unit is cut into clauses (``_clauses``) and each clause, at every "and"
    and every comma, into statements: what stands behind one is a new statement when it has a subject or a predicate of its OWN
    (``_opens``), and otherwise more of the statement in front ("... and the eggs"). A statement with no subject goes on with the one before it
    ("I've added ... and also deleted ..." is read as "I've added ..." and "I've also deleted ..."), so ``_read_part`` never
    sees that it was joined to anything."""
    clauses = _clauses(text, lang)
    breaks, titles, names_of = _breaks(text), _titles(text), _names(text)
    capitals = _capitals(text)
    out: list = []
    mood = main = carried or _NO_MOOD       # ``main``: the last statement of Zoe's own, which goes on behind an aside (", as you asked, and ...")
    for c, (offset, toks, temporal_tail, head, carries) in enumerate(clauses):
        after = clauses[c + 1][1] if c + 1 < len(clauses) else []
        mood = _past_denial(mood if mood.mode else main, lang) if carries and c else mood if carries else _NO_MOOD
        condition = len(out) if (out and toks[0] in lang.conditionals and _ends_joined(clauses[c - 1][1], lang)) else None
        names = frozenset(k - offset for k in capitals)
        spans: list = []                    # (first own word, first word to read, subject taken over, joined)
        ends = [k - (toks[k - 1] in lang.coordinators) for k in range(1, len(toks)) if toks[k - 1] in lang.coordinators or offset + k in breaks]
        first = _opens(toks, 0, next((e for e in ends if e), len(toks)), [], mood, lang, comma=bool(c), before=out[-1].toks if out else [], names=names, forget_turn=forget_turn) if mood.mode else None
        led = not c and all(lang.is_modifier(t) for t in tokenize(text)[:offset])       # "THEN the milk", not "BUT the milk stays"
        if first and first[1] is not None:
            spans.append((0, *first, True))
        elif mood.mode and mood.verb and (c or carried) and not first and (thing := _goes_on(
                toks, mood, lang, broken=(offset in breaks or led) and offset not in titles, names=names_of, forget_turn=forget_turn,
                breaks=frozenset(b - offset for b in breaks), titles=frozenset(t - offset for t in titles),
                joined=bool(led and offset))) is not None:
            spans.append((0, thing, mood.lead + mood.denied + (mood.verb,), False))       # "..., and everything about her": more of that verb's object
        else:
            spans.append((0, 0, (), False))
        for k in range(1, len(toks)):
            joined = toks[k - 1] in lang.coordinators
            if not joined and not (offset + k in breaks):
                _begin, read, lead, _joined = spans[-1]
                now = _mood_of(list(lead) + toks[read:k], lang)
                if _another_act(toks, k, read, now, lang, names) or (now.verb and (
                        toks[k] in lang.verbs or toks[k] in (lang.promise_verbs or {}) or _at(toks, k, (lang.note_promise or {}).get("phrases", ()))) and _denied(
                        toks, k, k, lang, broken=False)):       # "I'll add X RATHER THAN DELETE Y"
                    spans.append((k, k, now.subject if now.subject and now.mode != "passive" else (min(lang.subjects),), True))
                continue
            _begin, read, lead, _joined = spans[-1]
            aside = offset + k - joined in breaks
            left = list(lead) + toks[read:k - joined]
            end = next((m for m in range(k + 1, len(toks)) if toks[m] in lang.coordinators or offset + m in breaks), len(toks))
            now = _mood_of(left, lang)
            if aside and not now.mode:
                now, left = main, []
            opened = _opens(toks, k, end, left, now, lang, comma=aside, names=names, forget_turn=forget_turn)
            if not opened and now.mode in ("done", "promise") and not _contained(left, now, lang, lambda: False) and _another_act(toks, k, read, now, lang, names):
                opened = (k, now.subject)                       # "... AS WELL AS REMOVING the ..."
            if opened:
                spans.append((k, opened[0], opened[1] or (), opened[1] is not None))
                main = now if now.mode else main
            elif aside and now is main and main.verb and _goes_on(toks[k - joined:], main, lang, names=names_of, forget_turn=forget_turn, bare=False,
                                                                  breaks=frozenset(b - offset - k + joined for b in breaks)) is not None:
                spans.append((k, k, main.lead + main.denied + (main.verb,), False))       # "..., AS YOU ASKED, and everything I know about Quillon"
        for n, (begin, read, lead, joined) in enumerate(spans):
            stop = spans[n + 1][0] if n + 1 < len(spans) else len(toks)
            denied = _denied(toks, begin, read, lang, broken=offset + begin in breaks)
            words = list(lead) + toks[read:stop]
            if n + 1 < len(spans) and spans[n + 1][3] and toks[stop - 1] not in lang.coordinators and offset + stop not in breaks:
                words = _without_joiner(words, lang)
            while words and words[-1] in lang.coordinators:
                words = words[:-1]
            last = n + 1 == len(spans)
            mood = _mood_of(words, lang)
            if denied and mood.mode:
                mood, words, lead = replace(mood, denied=denied), [*lead, *denied, *words[len(lead):]], (*lead, *denied)
            main = mood if mood.mode else main
            out.append(_Part(offset=offset + read - len(lead), start=offset + read, toks=words, lead=len(lead), joined=joined,
                             verb=mood.verb, removal=any(_removes(t, lang) for t in words),
                             temporal_tail=temporal_tail, offered=bool(n) and not joined and _asked_first(out[-1].toks, words, lang),
                             head=head if not n else 0, after=after if last else [], opens_condition=condition if not n else None))
    return out, mood if mood.mode else main


def _capitals(text: str) -> list:
    """The word indexes of ``text`` written with a capital, its first word aside; [] when the words cannot be matched one to one."""
    written = re.findall(r"[A-Za-z0-9']+", text.replace("\u2019", "'").replace("&", " and "))
    return [k for k, t in enumerate(written) if k and t[0].isupper()] if len(written) == len(tokenize(text)) else []


def _names(text: str) -> frozenset:
    toks = tokenize(text)
    return frozenset(toks[k] for k in _capitals(text))


def carry_over(unit: str, carried: Optional[dict] = None, raw: Optional[str] = None) -> Optional[dict]:
    """What the next unit goes on with, per language, when ``unit`` was cut in the middle of its sentence (at a comma, not a full
    stop): "I'll add the dentist to your calendar for Tuesday at nine, | and also delete ...". ``raw``: as in ``find_claim``."""
    if raw is None:
        raw, unit = unit, own_words(unit)
    if not unit.rstrip().endswith((",", ";", ":", "\u2014", "\u2013")):
        return None
    out = {lang.code: _parts(unit, lang, (carried or {}).get(lang.code))[1] for lang in _langs()}
    for lang in _langs():
        front, mood = (carried or {}).get(lang.code) or _NO_MOOD, out[lang.code]
        claim = find_claim(unit, carried=carried, raw=raw)
        claim = claim if claim and claim.lang == lang.code else None
        mood = out[lang.code] = replace(mood, said=front.said | frozenset((k, k in claim.done_kinds) for k in (claim.kinds if claim else ())), unnamed=claim.unnamed if claim else front.unnamed)
        if mood.verb and _removes(mood.verb, lang):
            kinds = {k for k in (claim.kinds if claim else ()) if k == "forget" or k.endswith("_removed")} | (
                carried[lang.code].kinds if carried and lang.code in carried else frozenset())
            out[lang.code] = replace(mood, kinds=frozenset(kinds))
    return out


def _asked_first(asked: list, words: list, lang: "_Lang") -> bool:
    """"Say it again AND I'll ...", "Let me know AND I'll ...", "You should confirm AND I'll ...": the person has to act first, so the
    promise behind it is an offer. Not so behind a statement ("I couldn't find it and I'll add it now")."""
    if not any(tuple(words[k:k + len(p.split())]) == tuple(p.split()) for p in lang.promise_subjects for k in range(2)):
        return False
    while asked and (asked[0] in lang.discourse or lang.is_modifier(asked[0], by_suffix=True)):
        asked = asked[1:]
    return bool(asked) and (asked[0] in lang.request_verbs or asked[:3] == ["let", "me", "know"]
                            or bool(set(asked) & (frozenset(lang.blockers) - lang.negations - lang.promise_blockers)))


def _ends_joined(toks: list, lang: "_Lang") -> bool:
    return bool(toks) and toks[-1] in lang.coordinators


def _removes(tok: str, lang: "_Lang") -> bool:
    spec, promise = lang.verbs.get(tok), (lang.promise_verbs or {}).get(tok)
    return bool((spec and _takes_away(spec)) or (promise and (promise[2] == "remove" or promise[0] == "forget")))


def _past_denial(mood: _Mood, lang: "_Lang") -> _Mood:
    """"I haven't added X, BUT deleted Y": the denial stays with its own clause."""
    kept = tuple(t for t in mood.lead if t not in lang.negations)
    return mood if kept == mood.lead else _Mood(mood.mode, mood.subject, kept or mood.subject, mood.verb)


def _speaks(tok: str, mode: str, lang: "_Lang", *, doing: bool = False) -> bool:
    """Is ``tok`` a claim verb in the form a statement of this ``mode`` goes on with ("I've ... and DELETED", "I'll ... and DELETE")?"""
    if mode == "promise":
        return tok in (lang.promise_verbs or {})
    spec = lang.verbs.get(tok)
    return bool(spec) and (not spec[3] if mode in ("done", "passive") and not doing else bool(spec[3]))


def _subject_at(toks: list, k: int, lang: "_Lang") -> bool:
    """A new subject stands at ``toks[k]``: Zoe's, the person's, or a pronoun that must be one ("he", "there"; "it" / "that" only with
    its verb behind it: "the milk and it")."""
    t = toks[k]
    if t in lang.subjects | lang.progressive_subjects | lang.second_person:
        return t not in lang.adverbs
    if any(tuple(toks[k:k + len(p.split())]) == tuple(p.split()) for p in lang.promise_subjects):
        return True
    if t in lang.pointers:
        return k + 1 < len(toks) and toks[k + 1] in lang.auxiliaries
    return t in lang.clause_starts and t not in lang.negated_objects


def _another_act(toks: list, k: int, read: int, mood: _Mood, lang: "_Lang", names: frozenset) -> bool:
    """A claim verb in the middle of a statement that already has its own ("... along with DELETING everything about ...", "... having
    DELETED the ..."), whatever joins it: one more act of the same subject. Not one inside what a thing is about or for ("a reminder about
    ADDING milk", "to stop ADDING it"), nor somebody's ("the note you ADDED", "Robin ADDED")."""
    spec, before = lang.verbs.get(toks[k]), toks[k - 1]
    if not spec or not mood.verb or mood.verb not in toks[read:k] or k + 1 >= len(toks) or toks[k + 1] in lang.attaching | {"~"} \
            or set(toks[:toks.index(mood.verb, read)]) & {*lang.blockers, *lang.promise_blockers} - {"will", "going", "gonna", "let"}:
        return False
    since = next((m + 1 for m in range(k - 1, read, -1) if toks[m] in lang.coordinators), None)
    if since is not None and _only_meant(toks, since, k, mood.mode, lang):
        return False                                            # "I'm adding milk and WANT TO set a timer"
    if not spec[3] and toks[k + 1] not in lang.determining:
        return False                                            # "the milk ADDED yesterday"
    if before in lang.coordinators:
        return k > 1 and toks[k - 2] == min(lang.modifiers)     # a folded "as well as"
    if before in lang.determining | lang.abouts | (lang.detail_openers - {"to"}) | lang.content_openers | lang.subjects | lang.second_person \
            | lang.auxiliaries | frozenset(lang.blockers) | {"~"} or before in lang.verbs or before in (lang.promise_verbs or {}) or k - 1 in names \
            or lang.is_modifier(before, by_suffix=True) or before in lang.openers - lang.coordinators - lang.attaching or before.endswith("'s"):
        return False
    return not (k > 1 and toks[k - 2] == "to" and before not in lang.object_ends and not (k > 2 and toks[k - 3] in lang.contrast_words))


def _denied(toks: list, begin: int, read: int, lang: "_Lang", *, broken: bool) -> tuple:
    """The denial a joined predicate at ``toks[read]`` loses when it is given the subject in front ("I've added X, NOT deleted Y",
    "but NEVER ...", "WITHOUT deleting ..."), as the one word that says it; () when there is none. Only adverbs stand between: "in NO
    time deleted" and "NOTHING else, deleted" deny nothing. ("NOT ONLY" is an adverb by now, see ``_clauses``.)"""
    word = min(lang.contrast_words or lang.negations, key=lambda w: (len(w), w), default="")
    governs = True                                              # "NOT deleted", "not yet deleted"; not "not SURPRISINGLY deleted"
    for k in range(read - 1, max(-1, begin - 1 if broken else begin - 3), -1):
        said = next((len(p) for p in lang.joined_denials if k + 1 >= len(p) and tuple(toks[k + 1 - len(p):k + 1]) == p), 0)
        if said and k >= said and toks[k - said] in lang.negations:
            return ()                                           # "NOT WITHOUT deleting ..."
        if said or (k >= begin and governs and toks[k] in lang.negations):
            return (word,)
        if not lang.is_modifier(toks[k], by_suffix=True):
            break
        governs = governs and lang.is_modifier(toks[k])
    return ()


def _without_joiner(words: list, lang: "_Lang") -> list:
    """``words`` without the words that only join the next act ("... your list | in addition to"), three at most."""
    stores = {w for t in (lang.targets, lang.removal_only_targets or {}) for ps in t.values() for p in ps for w in p.split()} - lang.attaching
    stores |= {p for w in words for spec in [lang.verbs.get(w) or (lang.promise_verbs or {}).get(w)] if spec
               for part in spec if isinstance(part, frozenset) for p in part}       # "turned the lamp OFF"
    for _ in range(3):
        if len(words) < 3 or words[-1] in stores | lang.when_words | lang.pointers or words[-1][0].isdigit() \
                or words[-2] in lang.determining | lang.abouts or words[-1] in lang.verbs:
            break
        words = words[:-1]
    return words


def _opens(toks: list, k: int, end: int, left: list, mood: _Mood, lang: "_Lang", *, comma: bool,
           before: list = (), names: frozenset = frozenset(), forget_turn=False) -> Optional[tuple]:
    """Do the words at ``toks[k:end]`` (up to the next "and" / comma) open a statement of their own? ``before``: the statement it
    would go on from when ``left`` is empty; ``names``: the capitalised words. None = no; ``(k, None)`` = yes,
    with a subject of its own; ``(first word to read, the subject it goes on with)`` = yes, with only a predicate."""
    j, things = k, lang.determining
    while j < end and (lang.is_modifier(toks[j], by_suffix=True) or toks[j] in lang.coordinators) and not _subject_at(toks, j, lang) \
            and not _all_that(toks, j, lang):
        j += 1
    if j >= end:
        return None
    t = toks[j]
    if _subject_at(toks, j, lang):
        return k, None
    if any(tuple(toks[j:j + len(p)]) == p for p, _ in lang.claim_phrases):
        return k, None                                          # "... and consider it forgotten"
    if mood.mode and (t in lang.auxiliaries or (t in lang.negations and t not in lang.contrast_words | lang.negated_objects)):
        return k, mood.subject                                  # "... and will also delete", "... and haven't deleted"
    if left and any(x in lang.auxiliaries or ((x in lang.verbs or x in (lang.promise_verbs or {})) and not (m and left[m - 1] in lang.determining))      # not "the NOTE"
                    or _subject_at(left, m, lang) for m, x in enumerate(left)):               # else ``left`` is only a list: "the milk and the eggs were added"
        for m in range(j + 1, end):
            if toks[m] in lang.verbs and (_passive_aux(toks[j:m], lang) or _passive_denied(toks[j:m + 1], lang)) and not set(toks[j:m]) & (
                    lang.content_openers | lang.subjects | lang.second_person):
                return k, None                                  # "... and the reminder was deleted", "... was NOT deleted"
            if mood.mode == "passive" and t in lang.determining and _speaks(toks[m], "done", lang) and (m + 1 == end or toks[m + 1] in lang.object_ends | lang.containers):
                return m, tuple(toks[j:m]) + mood.lead[len(mood.subject):]      # "... was added and the reminder deleted"
        if j + 1 < end - 1 and toks[j + 1] in lang.verbs and toks[j + 2] in things and (j in names or (t,) in lang.temporal_clause_starts):
            return k, None                                      # "... and Robin deleted the reminder": somebody else's act
    if not mood.mode or _contained(left or before, mood, lang, lambda: _removes(t, lang) and _truth(forget_turn)):
        return None
    to = next((m for m in range(j + 1, min(end - 1, j + 3)) if toks[m] == "to" and toks[m + 1] not in lang.determining and (
        toks[m - 1] in lang.blockers or toks[m + 1] in lang.verbs or toks[m + 1] in (lang.promise_verbs or {}))), None)         # not "bread TO YOUR list"
    if to is not None and mood.subject and not set(toks[j:to]) & lang.determining and _only_meant(toks, k, to + 1, mood.mode, lang):
        return k, (mood.lead if mood.mode == "doing" else mood.subject)      # "... and WANT TO set a timer": read with the words that say it is not done
    noted = (lang.note_promise or {}).get("phrases", ()) if mood.mode == "promise" else ()
    while j + 1 < end and not _at(toks, j, noted) and t in (lang.openers | lang.promise_fillers) - lang.pointers and not _speaks(t, mood.mode, lang):
        j += 1                                                  # "... and GOT rid of", "... and WENT ahead and"
        t = toks[j]
    if _at(toks, j, noted):
        return k, mood.lead                                     # "... and make a note"
    doing = mood.mode == "done" and (comma or bool(lang.verbs.get(mood.verb, (0,) * 4)[3]))
    if _speaks(t, mood.mode, lang) or (doing and _speaks(t, mood.mode, lang, doing=True)):
        return None if _is_thing(toks, j, left, lang) else (k, mood.lead)
    m = next((m for m in range(j + 1, min(end - 1, j + 3)) if (_speaks(toks[m], mood.mode, lang) or _at(toks, m, noted)) and (
        toks[m + 1] in things or _denied(toks, k, m, lang, broken=True))), None)         # "... and NOT ADDED kite string to ..."
    if m is not None and mood.subject and _only_meant(toks, k, m, mood.mode, lang):
        return k, mood.subject                                  # "... and MAYBE set a timer"
    if m is not None and not set(toks[j:m]) & (lang.determining | set(lang.verbs) | set(lang.promise_verbs or {})) and j not in names:
        return m, mood.lead                                     # "... and afterwards deleted the reminder" (not "eggs added yesterday")
    if t in lang.object_ends | lang.detail_openers:             # "... and for good measure deleted ...", "... and at the same time ..."
        m = next((m for m in range(j + 1, end - 1) if _speaks(toks[m], mood.mode, lang) or _at(toks, m, noted)), None)
        if m is not None and mood.subject and _only_meant(toks, k, m, mood.mode, lang):
            return k, mood.subject
        if m is not None and toks[m + 1] not in (lang.object_ends - lang.pointers) | lang.when_words and (toks[m + 1] in things or not set(toks[j:m]) & lang.determining):
            return m, mood.lead
    return None


def _only_meant(toks: list, k: int, m: int, mode: str, lang: "_Lang") -> bool:
    """The words ``toks[k:m]`` before a claim verb say that it is wished, tried or due and not done: a blocker that is no denial (those stay with
    the verb, ``_denied``), or an infinitive behind a present verb ("plan TO set"). A promise's own words ("going to") leave a promise one."""
    words, own = set(toks[k:m]), set(lang.promise_blockers) if mode == "promise" else set()
    if words & ({*lang.blockers} - lang.negations - own):
        return True
    if any(_store_run(toks, n, "", lang) > n for n in range(k, m)):
        return False                                            # "... and REMINDERS to set the alarm": a thing, and what it is for
    done = toks[m - 2].endswith("ed") or toks[m - 2] in lang.attaching              # "MANAGED to set", "went ON to set": that it was done
    return m - 1 > k and toks[m - 1] == "to" and not done and not words & (own | lang.negations)       # ("NOT TO mention" says nothing is due)


def _passive_denied(words: list, lang: "_Lang") -> bool:
    """``words``, up to a claim verb, are a subject and a DENIED passive ("the reminder was not / wasn't / will never be / is no longer deleted").
    An auxiliary must say so: "the reminder not set for five" and "the reminder without deleting ..." are things."""
    k, said, spoken = len(words) - 1, False, False
    while k > 0:
        n = next((len(p) for p in lang.joined_denials if tuple(words[max(0, k - len(p)):k]) == p), 0)
        t = words[k - 1]
        if not n and not (t in lang.negations | lang.auxiliaries | lang.promise_fillers or lang.is_modifier(t, by_suffix=True)):
            break
        said = said or bool(n) or t in lang.negations
        spoken = spoken or any(t == a or (t in lang.negations and t.startswith(a)) for a in lang.auxiliaries)
        k -= n or 1
    return k > 0 and said and spoken


def _is_thing(toks: list, j: int, left: list, lang: "_Lang") -> bool:
    """The verb word at ``toks[j]`` is really the next THING of a list whose store is still to come: "I'll add pens and NOTE paper to
    your list". Only for a word no store is written with ("add ... to your list" is), and only while the statement in front names none."""
    spec = lang.verbs.get(toks[j]) or (lang.promise_verbs or {}).get(toks[j])
    action = spec[4] if len(spec) > 5 else spec[2]
    if (spec[0] == "any" and not action) or j + 1 >= len(toks) or toks[j + 1] in lang.singling:
        return False
    if _named_kinds(" " + " ".join(left) + " ", lang):
        return False
    to = next((m for m in range(j + 1, len(toks) - 2) if toks[m] == "to" and toks[m + 1] in lang.determining), None)
    return to is not None and bool(_named_kinds(" " + " ".join(toks[to:]) + " ", lang)) \
        and not any((toks[m] in lang.verbs or toks[m] in (lang.promise_verbs or {})) and toks[m + 1] in lang.determining
                    for m in range(j + 1, to))


def _contained(left: list, mood: _Mood, lang: "_Lang", ordered) -> bool:
    """The statement in front is telling somebody to do things ("I'll remind you TO BUY milk", "a note TO CALL her", "I'll show you HOW to open
    it"): a base verb joined to that ("... and delete the old emails") is one more of those things, not Zoe's promise. Grammar cannot tell the two readings of "I'll remind you to X and delete Y" apart;
    ``ordered()`` - the person ordered that forget - can."""
    if mood.mode != "promise":
        return False
    def told(k: int) -> bool:                                   # an infinitive or a that-clause, not "to your list" / "to Friday" / "that."
        n = left[k + 1] if k + 1 < len(left) else ""
        return bool(n) and left[k] in lang.detail_openers | lang.content_openers and left[k] not in ("about", "for") and not (
            n in lang.determining | lang.when_words | lang.second_person or n[0].isdigit()) or (
            bool(n) and left[k] in lang.content_openers)
    size = len(mood.lead)
    own = next((k for k in range(len(left) - size + 1) if tuple(left[k:k + size]) == mood.lead), 0) + size      # "Sure I'll ..."
    verb = own if left[own:own + 1] == [mood.verb] else -1
    if verb < 0:                                                # not a claim verb: "I'll ask Corvin TO MOVE it and ..."
        return any(t in lang.second_person for t in left[own:]) or any(told(k) for k in range(own, len(left)))
    kind = (lang.promise_verbs or {}).get(mood.verb, ("",))[0]
    nouns = {p.split()[-1] for c in lang.content_kinds for p in lang.targets.get(c, ())}
    written = kind == "any" and not (lang.promise_verbs or {})[mood.verb][2]
    return any(told(k) and (kind in lang.content_kinds or (written and left[k - 1] in nouns)) for k in range(verb + 1, len(left))) \
        and not ordered()


def _goes_on(toks: list, mood: _Mood, lang: "_Lang", *, broken: bool = True, names: frozenset = frozenset(), forget_turn=False,
             breaks: frozenset = frozenset(), titles: frozenset = frozenset(), bare: bool = True, joined: bool = False) -> Optional[int]:
    """Do the words of this clause (or of the next unit of the sentence) give the verb before them one more object ("..., and everything I
    know about Quillon"; "..., and the dentist to your calendar")? The word its object begins at, None when they are a statement of their
    own (``_own_statement``). WHAT the object is, is not read here: the caller puts the verb in front of it and the one reader reads "I've
    deleted <object>", so where a thing stands cannot change its kind. ``bare``: a thing of no kind ("the milk") counts too; ``joined``: a joining
    word the clause was cut at ("THEN the milk") stood in front of it."""
    size = next((k for k, t in enumerate(toks) if t not in lang.coordinators and (
        not lang.is_modifier(t) or t in lang.auxiliaries | lang.universals)), len(toks))
    rest = toks[size:]
    if len(toks) < 2 or not rest or rest[0] in lang.auxiliaries | lang.conditionals or _own_statement(
            rest, lang, names, frozenset(b - size for b in breaks)):
        return None
    if not _removes(mood.verb, lang):
        new = _names_a_store(rest, 0, mood.verb, lang)
        placed = any(toks[k] in lang.object_ends and toks[k + 1] in lang.determining and _named_kinds(" " + " ".join(toks[k:]) + " ", lang, mood.verb)
                     for k in range(len(toks) - 1))
        return 0 if size and (new or placed) else None          # "I've set a timer ..., and A REMINDER for five"
    if not size:                                                # no joining word: ", the note you made," is a thing; ", the meeting STAYS" is not
        ends = lang.object_ends | lang.containers

        def starts(k: int) -> bool:                             # "the ...", "records of ...", "THAT reminder", "THAT from your list"
            return _opens_thing(toks, k, lang) or toks[k] in lang.knowledge_nouns or _store_run(toks, k, mood.verb, lang) > k \
                or (toks[k] in lang.pointers and k + 1 < len(toks) and (
                    starts(k + 1) or toks[k + 1] in ends | lang.coordinators or (toks[k] in lang.plural_pointers and toks[k + 1].endswith("s"))))
        if not starts(0) and not (joined and toks[0] not in lang.pointers):
            if toks[0] in lang.pointers | lang.openers - lang.coordinators | lang.request_verbs | lang.exceptions or not broken:
                return None                                     # "but LEFT the meeting alone", "- SAY 'keep the contact' to undo"
            # behind any other word ("along with", "alongside") the first thing or store's name
            least = 3 if toks[1] == "to" else 1                 # "NOT TO MENTION the ..."
            size = next((k for k in range(least, len(toks)) if starts(k)), 0)
            if any(k in breaks for k in range(1, size + 1)):
                return None                                     # "not to worry, the meeting stays"
            bare, size = bare and size, size or least
            rest = toks[size:]
        else:
            k = _unaccounted(rest, mood.verb, lang, names)
            while k > 1 and lang.is_modifier(rest[k - 1]):
                k -= 1
            if k < len(rest) and not (k in breaks | titles or {rest[k - 1], rest[k]} & lang.coordinators or rest[k] in ends | lang.attaching or rest[k - 1] in lang.counts
                                      or any(t in lang.detail_openers or (t in lang.attaching and t.endswith(tuple(lang.act_suffixes))) for t in rest[:k])
                                      or any(_opens_thing(rest, m, lang) for m in range(k, len(rest)))):
                return None
            bare = bare and rest[1:2] and rest[1] not in lang.store_tails       # ", the ONE you made on Friday": the thing before it, once more
    bare = bare or any(t in lang.verbs and rest[k] in lang.coordinators for k, t in enumerate(rest[1:]))        # "the milk AND FORGOTTEN everything ..."
    named = _removal_kinds([mood.verb, *rest], 0, lang, forget_turn=forget_turn, names=names)
    return size if set(named) - {UNTARGETED} or (named and not _truth(forget_turn)) or (bare and _only_a_thing(rest, lang, names)) else None


def _all_that(toks: list, k: int, lang: "_Lang") -> bool:
    """"ALL I know": a thing, where "all" is an adverb elsewhere ("all done")."""
    return toks[k] in lang.universals and k + 1 < len(toks) and toks[k + 1] in lang.subjects | lang.second_person


def _only_a_thing(words: list, lang: "_Lang", names: frozenset) -> bool:
    """Of words the reader gives no kind, alone or here: "the oat milk", "the milk YOU WANTED", "Quillon" are no more than a thing. "The
    garden centre OPENS at nine" and "ENJOY your weekend" have a verb this guard does not know, told from a noun only by how much stands
    before what may follow a thing."""
    if words[0] in names:
        return all(t in names for t in words)
    start = next((k for k in range(min(2, len(words))) if _opens_thing(words, k, lang)), None)
    if start is None or (start and not lang.is_modifier(words[0]) and words[0] not in lang.attaching | {"with"}):
        return False
    after = lang.attaching | lang.object_ends | lang.content_openers | lang.subjects | lang.second_person | lang.relative_subjects | lang.when_words | {"with"}
    end = next((k for k in range(start + 1, len(words)) if (words[k] in after and (k > start + 1 or words[k] not in lang.when_words)) or lang.is_modifier(words[k])), len(words))
    if end + 1 < len(words) and words[end] not in after | lang.coordinators and words[end + 1] not in after and not lang.is_modifier(words[end + 1]):
        return False                                            # "the plumber STILL COMES at six"
    return end - start - 1 <= (1 if words[start] in lang.universals else 2)


def _own_statement(words: list, lang: "_Lang", names: frozenset = frozenset(), breaks: frozenset = frozenset()) -> bool:
    """Do these words make a statement: a subject of their own in front ("I'VE added", "YOU'RE all set", "IT IS gone"), or a predicate
    ("the meeting IS still there")? An auxiliary behind a pronoun or a relative word belongs to the thing: "everything I HAD on her", "all I
    WAS told", "the note that IS about her", "the concert that Marlo IS singing in". What a next statement says ("... and MADE sure nothing
    else changed") and what a comma sets apart (", NOT the one about the car") are not this one's."""
    words = words[:next((k for k in range(1, len(words)) if words[k - 1] in lang.coordinators and (
        words[k] in lang.verbs or _subject_at(words, k, lang))), len(words))]
    who = lang.subjects | lang.second_person | lang.pointers | lang.relative_subjects
    opens = lang.content_openers | (lang.object_ends - lang.attaching - {"with"}) | lang.auxiliaries | lang.negations | lang.free_relatives

    def inside(k: int) -> bool:                                 # "everything I had", "the note that is"; not "everything about HER is"
        subject = k - 1 if words[k] in names else k - 2         # "that MARLO is", "that THE PLUMBER is"
        if subject >= 1 and words[subject] in lang.content_openers | lang.relative_subjects and (words[k] in names or words[k - 1] in lang.determining):
            return True
        return words[k] in opens or (words[k] in who and not (k and words[k - 1] in lang.attaching)) or lang.is_modifier(words[k], by_suffix=True)
    if (words[0] in lang.negations | lang.contrast_words and words[1:2] != ["to"]) or _subject_at(words, 0, lang):
        return True
    return any(t in lang.auxiliaries | lang.passive_state | lang.negations and not inside(k - 1)
               and not (t in lang.negations and k in breaks) for k, t in enumerate(words) if k)


def _mood_of(toks: list, lang: "_Lang") -> _Mood:
    """The mood of the statement ``toks``: its first subject, the words that belong to it, and its claim verb."""
    at, size, mode = None, 0, ""
    for k, t in enumerate(toks):
        n = next((len(p.split()) for p in sorted(lang.promise_subjects | lang.assurance_subjects, key=len, reverse=True)
                  if toks[k:k + len(p.split())] == p.split()), 0)
        if n:
            at, size, mode = k, n, "promise"
        elif t in lang.progressive_subjects or (t in lang.subjects and toks[k + 1:k + 2] and toks[k + 1] in lang.progressive_aux):
            at, size, mode = k, 1 + (t not in lang.progressive_subjects), "doing"
        elif t in lang.subjects:
            at, size, mode = k, 1, "done"
        elif _subject_at(toks, k, lang):
            at, size, mode = k, 1, ""
        elif t in lang.verbs and _passive_aux(toks[:k], lang):
            return _passive_mood(toks, k, lang)
        else:
            continue
        break
    if at is None:
        k = next((k for k, t in enumerate(toks) if not (t in lang.discourse or lang.is_modifier(t))), None)
        if k is not None and toks[k] in lang.verbs:             # "Added milk to your list and deleted ...": Zoe's completion
            doing = lang.verbs[toks[k]][3]
            if not doing or any(_has_phrase(" " + " ".join(toks) + " ", c) for c in lang.implied_cues):
                return _Mood("doing" if doing else "done", (), (), toks[k])
        return _NO_MOOD
    if not mode:
        # "The milk you asked for has been added": the subject inside a noun phrase is not the statement's
        k = next((k for k in range(at + 1, len(toks)) if at and toks[k] in lang.verbs and _passive_aux(toks[:k], lang)), None)
        return _passive_mood(toks, k, lang) if k else _NO_MOOD
    end = at + size
    while end < len(toks) and (toks[end] in lang.auxiliaries | lang.negations or toks[end] in lang.promise_fillers
                               or lang.is_modifier(toks[end], by_suffix=True)) and toks[end] not in lang.coordinators:
        end += 1
    if mode == "done" and end < len(toks) and toks[end] in lang.reporting_verbs:
        return _NO_MOOD                                # "I think Robin ..."
    if mode == "done" and set(toks[at:end]) & ((lang.auxiliaries | lang.negations) - lang.perfect_auxiliaries) and toks[end:end + 1] \
            and toks[end] not in lang.verbs:
        end = at + size                                         # "I couldn't find it and deleted ...": what follows is a new past
    verb = next((t for t in toks[end:] if _speaks(t, mode, lang)), "")
    return _Mood(mode, (toks[at].split("'")[0],), tuple(toks[at:end]), verb)


def _passive_mood(toks: list, i: int, lang: "_Lang") -> _Mood:
    """"The milk has been added": what was written is the subject, the words up to the verb at ``toks[i]`` lead the next one."""
    k = i
    while k and (toks[k - 1] in lang.auxiliaries | lang.negations or lang.is_modifier(toks[k - 1], by_suffix=True)):
        k -= 1
    return _Mood("passive", tuple(toks[:k]), tuple(toks[:i]), toks[i])


def _comma_joiner(items: list, j: int, lang: "_Lang", starts: frozenset) -> bool:
    """A comma followed by a joiner opens a new clause - "…, but I'm not sure about eggs", "…, and then …", "…, and I've set a
    reminder". An Oxford-comma "and" before the LAST ITEM of a list ("balloons, streamers, and crackers to your list") is only the
    first word of a longer joiner ("and then"), with no new subject after it: the items stay in the clause of their verb."""
    if j >= len(items) or items[j] not in lang.joiner_firsts:
        return False
    if any(items[j:j + len(jn)] == list(jn) for jn in lang.joiners):
        return True
    return j + 1 < len(items) and items[j + 1] in starts


def _temporal_at(items: list, i: int, lang: "_Lang") -> int:
    """Length in words of the temporal phrase ("after", "una vez") starting at ``items[i]``, else 0."""
    if items[i] not in lang.temporal_firsts:      # the hot path: almost every word of a reply stops here
        return 0
    return next((len(t) for t in lang.temporals if items[i:i + len(t)] == list(t)), 0)


def _word_follows(items: list, i: int, lang: "_Lang") -> bool:
    """True when a real word follows at ``items[i]`` that is not itself temporal: "after YOU asked" / "after LUNCH" lead on, but
    "once before" / "once." / "before," are adverbs and leave the sentence as it was."""
    return i < len(items) and items[i] not in _BREAKS and not _temporal_at(items, i, lang)


def _clause_starts_at(items: list, i: int, lang: "_Lang") -> bool:
    """True when ``items[i:]`` opens a clause (a subject: "you", "I've", es "de que" / "lo"), not a time phrase ("lunch")."""
    return any(items[i:i + len(t)] == list(t) for t in lang.temporal_clause_starts)


def is_recap_question(user_text: str) -> bool:
    """The user is asking about something done EARLIER ("did you add milk?"): a claim may stand on a recent past write."""
    if not (user_text or "").strip():
        return False
    padded = " " + " ".join(tokenize(user_text)) + " "
    return any(_has_phrase(padded, c) for lang in _langs() for c in lang.recap_cues)


# ── the verdict ────────────────────────────────────────────────────────────────────────────────────────────────────────

def supported(claim: Claim, user_id: Optional[str], started: float, *, user_text: str = "") -> bool:
    """True when a real write backs the claim: a receipt of every kind it names since ``started`` (a recap question reaches
    back ``RECAP_WINDOW_S``). A receipt is the ONLY evidence - not a tool's name: the ``phase=start`` sentinel arrives before the
    tool has finished, and a tool that failed leaves no receipt (review, #2004). A receipt made inside ANOTHER concurrent turn
    of the same user does not count (``write_receipts``)."""
    return _backed(claim, user_id, started, user_text, queued=False)


def _backed(claim: Claim, user_id: Optional[str], started: float, user_text: str, *, queued: bool) -> bool:
    """``supported``; with ``queued`` a capture that is only queued counts for a COMPLETED claim too (``_settled``: is that all that
    is missing?). It always counts for a promise ("I'll remember that"): that is what the capture then tries to keep."""
    kinds = _judged_kinds(claim)
    if claim.note_promise:
        # a promise is about NOW: a note saved earlier, which a recap question ("did you save that?") may lean on, never backs it
        if not write_receipts.has(user_id, started, "note", turn=getattr(started, "turn", None)):
            return False
        kinds = tuple(k for k in kinds if k != "note" or k in claim.done_kinds)
        if not kinds and not claim.unnamed:
            return True
    if is_recap_question(user_text):
        # "did you add milk?" asks about EARLIER turns: any of the user's recent writes, whichever turn made them.
        since = float(min(started, write_receipts.now() - RECAP_WINDOW_S))      # a plain float: no turn filter
        turn = None
    else:
        since, turn = started, getattr(started, "turn", None)
    if claim.unnamed and not _own_receipts(claim, user_id, since, turn):
        return False
    if is_recap_question(user_text):
        # a retrospective "did you save that?" asks about COMMITTED writes: a capture merely queued for a turn (pending_capture) is a
        # promise about the future, never evidence of an earlier save
        def _has(kind=None):
            rs = write_receipts.since(user_id, since, (kind or "any",), turn=turn)
            return any(r.source != "pending_capture" for r in rs)

        return _has() if not kinds else all(_has(kind) for kind in kinds)
    if not kinds:
        return write_receipts.has(user_id, since, turn=turn)
    return all(any(queued or kind not in claim.done_kinds or r.source != "pending_capture"
                   for r in write_receipts.since(user_id, since, (kind,), turn=turn)) for kind in kinds)


def _own_receipts(claim: Claim, user_id: Optional[str], since: float, turn: Optional[str]) -> bool:
    """Is there one write for EACH the sentence does not name ("I've added it and saved it"), beside those its named claims need? Each named kind
    takes a receipt first, one of its own while there are enough; what is left counts, and any write will do, as when "I've added it"
    stands alone. A named kind with no receipt at all fails by itself (``_backed``); the same kind claimed twice needs one receipt, as on main."""
    lang = _lang_of(claim)
    log_only = (lang.log_only_kinds if lang else None) or frozenset()
    writes = [r for r in write_receipts.since(user_id, since, ("any",), turn=turn) if r.source != "pending_capture"]
    completed = {k for k, done in claim.said if done} | set(claim.done_kinds)
    taken: dict = {}            # the place of a write -> the named kind that takes it

    def takes(kind: str, seen: set) -> bool:
        """``kind`` gets a write, if need be by moving another kind to a second one of its own (a maximum matching)."""
        for n in options[kind]:
            if n not in seen:
                seen.add(n)
                if n not in taken or takes(taken[n], seen):
                    taken[n] = kind
                    return True
        return False

    options = {}
    for kind in sorted((set(claim.kinds) | {k for k, _ in claim.said}) - log_only):
        backing = [r for r in write_receipts.since(user_id, since, (kind,), turn=turn) if kind not in completed or r.source != "pending_capture"]
        options[kind] = [n for n, w in enumerate(writes) if any(r is w for r in backing)]
        if len(options[kind]) == len(backing):              # (a device switch or a queued capture backs it and spends no write)
            takes(kind, set())
    return len(writes) - len(taken) >= claim.unnamed


def _capture_queued(user_id: Optional[str], started: float) -> bool:
    return any(r.source == "pending_capture" for r in write_receipts.since(user_id, started, ("memory",),
                                                                            turn=getattr(started, "turn", None)))


def _asks_another_write(user_text: str) -> bool:
    """The person's words may ask for a write that is not a note ("add oat milk", "put the vet on Friday"): the queued capture then
    says nothing about an "I've added it"."""
    toks = set(tokenize(user_text or ""))
    return bool(requested_kinds(user_text) - {"memory", "note"}
                or any(spec[0] not in ("memory", "note") for lang in _langs() for v, spec in (lang.promise_verbs or {}).items() if v in toks))


def _settled(claim: Claim, user_id: Optional[str], started: float, user_text: str, implied_kind: Optional[str]) -> Claim:
    """An unsupported claim with the honest line THIS turn needs. A forget the person ordered: the forget line (``_as_forget_claim``).
    An unbacked forget claimed about an earlier turn: the line that says Zoe cannot tell (receipts only reach back
    ``RECAP_WINDOW_S``). A completed note / memory claim that lacks nothing but a capture still QUEUED (it runs after the reply and
    may store something or nothing): the pending line, true either way - neither "I've saved it" nor "I didn't manage to"."""
    claim = _as_forget_claim(claim, user_text)
    lang = _lang_of(claim)
    if lang is None:
        return claim
    if set(claim.kinds) <= {"forget", UNTARGETED} and claim.kinds:
        line = (lang.honest_recap or {}).get("forget") if is_recap_question(user_text) else ""
        return replace(claim, honest=line) if line else claim
    if not lang.honest_pending or is_recap_question(user_text) or not _capture_queued(user_id, started):
        return claim
    if claim.kinds:
        waiting = _backed(claim, user_id, started, user_text, queued=True)
    else:
        waiting = not implied_kind and not _asks_another_write(user_text)
    return replace(claim, honest=lang.honest_pending, pending=True) if waiting else claim


def _judged_kinds(claim: Claim) -> tuple:
    """The kinds a claim needs a receipt for: a log-only kind (music) beside a real one never demands its own ("I've added milk
    to your list, and I'm playing some jazz" is backed by the list receipt). A claim of ONLY log-only kinds keeps them (it is
    then logged, never replaced: ``_log_only``)."""
    lang = _lang_of(claim)
    if not lang or not lang.log_only_kinds:
        return claim.kinds
    real = tuple(k for k in claim.kinds if k not in lang.log_only_kinds)
    return real if real or claim.unnamed else claim.kinds


PENDING_CAPTURE_MIN_WORDS = 4      # the turn digest reads nothing shorter (memory_digest.run_turn_digest)


def note_pending_capture(user_id: Optional[str], user_text: str) -> bool:
    """A turn the post-turn memory capture (regex extractor, turn digest, person extractors) WILL read is, for the guard, a turn
    that has a memory write queued: "I'll remember that" on it is a promise the capture keeps seconds later, not a lie (QA round
    6a: the first self-introduction and "will you remember me?" were answered "I didn't manage to save that" while the rows
    landed ~70 s on). Records a ``memory`` receipt (source ``pending_capture``) for the current turn. Nothing is recorded for a
    guest / unrecognised voice (no durable memory pass runs), an off-the-record turn, a forget turn, or words too short to digest.
    The receipt backs a PROMISE of the memory and note kinds only: the capture may still store nothing, so "I've made a note" needs a
    written row and otherwise becomes the pending line (``_settled``); a list, calendar or forget claim needs its own writer's receipt.
    Never raises; True when a receipt was recorded."""
    try:
        if mode() == "off" or len((user_text or "").split()) < PENDING_CAPTURE_MIN_WORDS or is_recap_question(user_text):
            return False        # (a recap question asks about EARLIER writes: this turn's queued capture vouches for none)
        from user_filters import is_unidentified

        if is_unidentified(user_id):
            return False
        import memory_provenance

        if memory_provenance.is_off_record(user_id or "", user_text) or _is_forget_request(user_text):
            return False        # a forget queues no capture
        import user_prefs

        opted_out = user_prefs.cached_memory_opt_out(user_id or "")
        if opted_out:
            return False        # the capture drops an opted-out member's candidates: nothing is queued, so nothing is promised
        if opted_out is None:
            try:               # unknown now: warm the cache so the NEXT turn is exact (the extractor reads it post-turn anyway)
                import asyncio

                asyncio.get_running_loop().create_task(user_prefs.is_memory_opted_out(user_id or ""))
            except Exception:  # noqa: BLE001 - no running loop (a sync caller): the next turn's read warms it
                pass
        write_receipts.record(user_id, "memory", "", "pending_capture")
        return True
    except Exception:  # noqa: BLE001 - bookkeeping must never stop a turn
        return False


def _log_blocked(claim: Claim, user_id: Optional[str], lane: str, action: str) -> None:
    # Counts and kinds only: the sentence is household conversation and stays out of the log. A claim whose capture is still queued
    # is no failed write (capability_gap and self_review count these lines): its WRITE_CLAIM_DECISION line says ``action=pending``.
    if claim.pending:
        return
    logger.warning("WRITE_CLAIM_BLOCKED action=%s lane=%s user=%s lang=%s kinds=%s reason=no_receipt",
                   action, lane, (user_id or "guest"), claim.lang, ",".join(claim.kinds) or "any")


def _log_decision(claim: Claim, evidence: bool, action: str) -> None:
    """One line per judged claim, no words of the turn: kind, done|promise, evidence, kept|replaced|logged|dropped."""
    logger.info("WRITE_CLAIM_DECISION kind=%s claim=%s evidence=%s action=%s", ",".join(claim.kinds) or "any",
                "promise" if claim.in_progress else "done", "yes" if evidence else "no",
                "pending" if claim.pending and action == "replaced" else action)


def _lang_of(claim: Claim) -> Optional[_Lang]:
    return next((lang for lang in _langs() if lang.code == claim.lang), None)


def _log_only(claim: Claim) -> bool:
    """Every kind of the claim is ``log_only_kinds``: judged and logged, never replaced."""
    lang = _lang_of(claim)
    return bool(lang and claim.kinds and not claim.unnamed and set(claim.kinds) <= lang.log_only_kinds)


def _bases(kinds) -> frozenset:
    """The AREA of each receipt kind ("calendar_changed" -> "calendar", "forget" -> "memory")."""
    return frozenset("memory" if k in ("forget", UNTARGETED) else k.split("_")[0] for k in kinds)


def requested_kinds(user_text: str) -> frozenset:
    """The areas the user's own turn names: target nouns ("the shopping list") and verbs that name their own kind ("remind",
    "forget", "reschedule")."""
    padded = " " + " ".join(tokenize(user_text or "")) + " "
    out: set = set()
    for lang in _langs():
        out.update(kind for kind, phrases_ in lang.targets.items() if any(_has_phrase(padded, p) for p in phrases_))
        out.update(spec[0] for verb, spec in (lang.promise_verbs or {}).items() if spec[0] != "any" and _has_phrase(padded, verb))
    return _bases(out)


def request_kind(user_text: str) -> Optional[str]:
    """The one kind an IMPERATIVE write request names ("set the aircon to 23" -> "device"): its first word (after discourse) is a
    promise verb and it names exactly one kind. Lets "I'll set it." be judged as the write it promises."""
    toks = tokenize(user_text or "")
    for lang in _langs():
        t = list(toks)
        while t and t[0] in lang.discourse:
            t = t[1:]
        if t and t[0] in (lang.promise_verbs or {}):
            kinds = _named_kinds(" " + " ".join(t) + " ", lang, t[0])     # the same verb limits as a reply's own clause
            if len(kinds) == 1:
                return kinds[0]
    return None


# The claim each session last had REPLACED (its areas and a HASHED fingerprint of its content words - no words are kept): a
# later turn that does not ask about that area and repeats the same claim is the brain re-narrating its earlier lie (live
# 2026-12-06: "it's a bit warm in here isn't it" was answered with the previous turn's reminder claim, replaced by "I didn't
# manage to add that"). That sentence is dropped, not answered with a failure.
_LAST_REPLACED: dict = {}
_RECLAIM_WINDOW_S = 1800.0
_RECLAIM_OVERLAP = 0.6
_MAX_SESSIONS = 256
_FILLER = frozenset({"to", "for", "on", "in", "of", "at", "with", "and"})


def _content(sentence: str) -> frozenset:
    """Hashes of the words that are not claim machinery (subjects, verbs, targets, fillers): what the claim is ABOUT."""
    lex = set(_FILLER)
    for lang in _langs():
        lex |= lang.determining | lang.hold_words | frozenset(lang.promise_verbs or ()) | lang.promise_subjects | lang.progressive_subjects
        lex |= {w for ps in lang.targets.values() for p in ps for w in p.split()}
    return frozenset(hash(t) for t in tokenize(sentence) if t not in lex)


def _note_replaced(session_id: str, claim: Claim, sentence: str) -> None:
    if not session_id or claim.pending:
        return
    _LAST_REPLACED.pop(session_id, None)
    _LAST_REPLACED[session_id] = (_bases(claim.kinds), _content(sentence), write_receipts.now())
    while len(_LAST_REPLACED) > _MAX_SESSIONS:
        _LAST_REPLACED.pop(next(iter(_LAST_REPLACED)))


def _is_reclaim(claim: Claim, session_id: str, user_text: str, sentence: str) -> bool:
    """The claim repeats the one this session had replaced (same areas, mostly the same content words), in a turn whose words
    name none of its areas and that is not a short "yes" (a retry answer is a real request: its false claim is replaced as usual).
    "and bread" after a replaced milk claim is a NEW claim (different content) and is replaced."""
    last = _LAST_REPLACED.get(session_id) if session_id else None
    if not last or not claim.kinds or not (user_text or "").strip() or write_receipts.now() - last[2] > _RECLAIM_WINDOW_S:
        return False
    bases = _bases(claim.kinds)
    if not bases <= last[0] or bases & requested_kinds(user_text):
        return False
    new = _content(sentence)
    if not new or len(new & last[1]) / len(new) < _RECLAIM_OVERLAP:
        return False
    toks = tokenize(user_text or "")
    if not toks:
        return False                # "👍" / "?" / "...": no words, so no sign the turn moved on; judged as an ordinary claim
    return not (len(toks) <= 4 and any(toks[0] in lang.affirmatives for lang in _langs()))


def _is_forget_request(user_text: str) -> bool:
    """Is the person's turn a forget? The guard reads no words for it: the answer is the forget route's own (``turn_forget.claimed`` asks
    ``forget_route.decide``, the one place that says so), or a retraction as every other caller reads one (``turn_forget.is_forget_turn``)."""
    try:
        import turn_forget

        return turn_forget.claimed(user_text or "") or turn_forget.is_forget_turn(user_text or "")
    except Exception:  # noqa: BLE001
        return False


# ── quoted speech ──────────────────────────────────────────────────────────────────────────────────────────────────────
# THE one rule for quotes, for every kind and mood, applied before a word is read: what somebody else is quoted as saying is not Zoe's statement.

_CLOSER = {'"': '"', "\u201c": "\u201d", "'": "'\u2019", "\u2018": "'\u2019"}
_CHUNK_RE = re.compile(r"[.!?\u2026,;:\u2014\u2013\n]|(?<=\s)-{1,2}(?=\s)")


def _own_statement_in(quoted: str) -> bool:
    """The quoted words hold a claim word and a subject of their own ("I'll set a reminder", "Milk has been added"): speech, not the name of a
    thing ("milk", "dentist")."""
    toks = tokenize(quoted)
    return (has_claim_token(quoted) or any(_within(toks, (lang.note_promise or {}).get("phrases", ())) for lang in _langs())) and any(
        set(toks) & (lang.subjects | lang.progressive_subjects | {p.split()[0] for p in lang.promise_subjects})
        or any(t in lang.verbs and k and _passive_aux(toks[max(0, k - 4):k], lang) for k, t in enumerate(toks)) for lang in _langs())


def _reports(chunk: str, *, before: str = "", after: bool = False) -> bool:
    """The words beside a quotation say who else says it: "The message SAYS", "... is what Robin WROTE". Not "I said", "my note says", "Zoe says".
    A saying verb with no subject in its own words goes on with the one the sentence had (``before``): "I've added milk AND SAID ..." is Zoe."""
    toks = tokenize(chunk)
    for lang in _langs():
        verbs, own = lang.quoting.get("verbs", frozenset()), lang.quoting.get("own", frozenset())
        own = own | lang.subjects | {p.split()[0] for p in lang.promise_subjects}
        if verbs & (set(toks) if not after else {*toks[:1], *toks[-1:]}):
            at = next(k for k, t in enumerate(toks) if t in verbs)
            who = _speaker(toks if after else toks[:at], lang)
            opens = lang.determining | lang.relative_subjects | {t for w in chunk.split() if w[0].isupper() for t in tokenize(w)}
            named = any(k and t in opens and who[k - 1] not in lang.attaching | (lang.determining - lang.pointers) for k, t in enumerate(who))      # "on the card IT says", "at five ROBIN wrote"
            if not after and not named and (not who or who[0] in lang.object_ends | lang.attaching | lang.detail_openers):
                toks, who = toks + tokenize(before), [t for t in tokenize(before) if t not in lang.coordinators | lang.openers]
            return bool(who) and not (set(toks) | set(who)) & own
    return False


def _speaker(toks: list, lang: "_Lang") -> list:
    """The words beside a saying verb that can name who says it ("ROBIN has just said"); [] = the one the sentence already had."""
    return [t for t in toks if t not in lang.quoting.get("verbs", frozenset()) | lang.auxiliaries and not lang.is_modifier(t, by_suffix=True)]


def _last_chunk(text: str) -> tuple:
    """``(the words straight before a quotation, back to a break or an "and"; the words of its sentence in front of them)``."""
    text = text.rstrip().rstrip(",:")
    joins = frozenset().union(*(lang.coordinators for lang in _langs()))
    words = _CHUNK_RE.split(text)[-1].split()
    at = max((k for k, w in enumerate(words) if w.lower() in joins), default=-1)
    chunk, sentence = words[at + 1:], re.split(r"[.!?;\u2026\n]", text)[-1].split()
    return " ".join(chunk), " ".join(sentence[:len(sentence) - len(chunk)])


def _quotations(text: str, final: bool) -> tuple:
    """``([(start, end) of each quotation of somebody else's statement], where the first one still undecided begins or None)``. Undecided: more
    text may close it, or say behind it who said it; with ``final`` there is no more, and a quotation that never closed is none."""
    spans, at = [], 0
    joins = frozenset().union(*(lang.coordinators for lang in _langs()))
    while m := re.search("(?<!\\w)[\"\u201c'\u2018](?=\\S|$)", text[at:]):
        a, mark = at + m.start(), m.group()
        at = a + 1
        rest = text[a + 1:]
        if not rest:
            return spans, None if final else a
        single = mark in "'\u2018"
        if single and not rest[0].isupper():
            continue                        # "'til Friday"
        end = None
        for c in re.finditer("[" + _CLOSER[mark] + "]", rest):
            k = c.start()
            nxt, last = rest[k + 1:k + 2], rest[k - 1:k]
            if last.isspace() or not last:
                if mark == '"' and last and nxt and not nxt.isspace():
                    break                   # the next quotation opens: this one never closed
                continue
            if not nxt and not final:
                return spans, a
            if nxt.isalnum() or (single and last == "s" and rest[k + 2:k + 3].isalnum()):
                continue                    # "I'll", "the boys' list"
            end = a + 1 + k
            break
        else:
            if not final:
                return spans, a
        if end is None:
            continue
        at = end + 1
        if not _own_statement_in(text[a + 1:end]):
            continue
        chunk, front = _last_chunk(text[:a])
        framed = _reports(chunk, before=front)
        if not framed and text[end - 1] not in ".!?\u2026":
            tail = text[end + 1:].lstrip(",")
            stop = _CHUNK_RE.search(tail)
            words, whole = (tail[:stop.start()] if stop else tail).split(), bool(stop) or final
            cut = next((k for k, w in enumerate(words) if w.lower() in joins and (k + 1 < len(words) or whole)), None)
            if cut is None and not whole:
                return spans, a
            framed = _reports(" ".join(words[:cut]), after=True)
        if framed:
            spans.append((a, end + 1))
    return spans, None


def _without(text: str, spans: list) -> str:
    """``text`` with each quotation read as one word, "that"; every character keeps its place, so the text is cut where it was."""
    for a, b in spans:
        text = text[:a] + "that" + re.sub(r"[^\s.!?\u2026,;:\u2014\u2013]", " ", text[a + 4:b]) + text[b:]
    return text


def own_words(text: str) -> str:
    """What Zoe herself says in ``text``: without what she quotes others as saying ('The message says "I'll set a reminder."'). Quotation marks
    around a thing ('added "milk" to your list') or around her own words change nothing."""
    if not re.search("[\"\u201c'\u2018]", text):
        return text
    return _without(text, _quotations(text, True)[0])


# ── sentence splitting ─────────────────────────────────────────────────────────────────────────────────────────────────

_ABBREV_TAIL_RE = re.compile(r"(?:\b[a-z]\.[a-z]\.|\b(?:mr|mrs|ms|dr|st|vs|etc|no)\.)$", re.IGNORECASE)


_MERIDIEM_TAIL_RE = re.compile(r"\b[ap]\.m\.$", re.IGNORECASE)
_TERMINATOR_RE = re.compile(r"[.!?…]+[\"')\]]*\s|\n|[,;:—–]\s")
_TAIL_PUNCT_RE = re.compile(r"[.!?…,;:—–]+[\"')\]]*$")


def _sentence_end(buf: str, start: int = 0, unit_start: Optional[int] = None) -> Optional[int]:
    """Index just past the first COMPLETE unit at or after ``start`` in ``buf`` (terminator + the whitespace after it), else
    None. A unit ends at a sentence terminator, or at a comma / semicolon / colon / dash once the unit has run ``LEAD_TOKENS``
    words (so a long chatty run-up to a claim is cut where the claim's own clause begins). ``unit_start`` is where the unit
    began when that is before ``start`` (the streaming guard has already released the first part of it)."""
    for m in _TERMINATOR_RE.finditer(buf, start):
        end = m.end()
        if m.group()[0] in ",;:—–":
            if len(tokenize(buf[start if unit_start is None else unit_start:m.start()])) < LEAD_TOKENS:
                continue
            return end
        if _ABBREV_TAIL_RE.search(buf[:m.start() + 1]):
            # "at 9 a.m. tomorrow" goes on; "at 9 a.m. Anything else?" ends there (a capital starts the next sentence).
            ahead = buf[end:end + 1]
            if not (_MERIDIEM_TAIL_RE.search(buf[:m.start() + 1]) and ahead.isalpha() and ahead.isupper()):
                continue
        return end
    return None


def split_sentences(text: str) -> list[str]:
    """``text`` cut into the units the guard judges (see ``_sentence_end``); concatenated they give ``text`` back."""
    out, rest = [], text or ""
    while True:
        end = _sentence_end(rest)
        if end is None:
            break
        out.append(rest[:end])
        rest = rest[end:]
    if rest:
        out.append(rest)
    return out


def units(reply: str) -> list:
    """``(the unit as written, Zoe's own words in it)`` for each unit of a whole reply."""
    own, at, out = own_words(reply), 0, []
    for raw in split_sentences(reply):
        out.append((raw, own[at:at + len(raw)]))
        at += len(raw)
    return out


def _could_become_claim(unit_so_far: str, carried: Optional[dict] = None) -> bool:
    """Hold an unfinished unit until it is KNOWN it can never be a claim: it has fewer than ``LEAD_TOKENS`` complete words, or a
    claim verb sits among its first ``LEAD_TOKENS``, or it ends in punctuation (the boundary may be completing). The last word
    may be half-arrived ("I'v", "añ") and so is not counted."""
    toks = tokenize(unit_so_far)
    if unit_so_far and (unit_so_far[-1].isalnum() or unit_so_far[-1] in "'’"):      # any script: "añ" is half of "añadido"
        if toks:
            toks.pop()
    return bool(_TAIL_PUNCT_RE.search(unit_so_far)) or _may_claim(toks, partial_tail=True, carried=carried)


def _may_claim(toks: list, *, partial_tail: bool = False, carried: Optional[dict] = None) -> bool:
    """The ONE streaming bound, shared by the hold and the reader: a unit whose first ``LEAD_TOKENS`` words hold no word that could
    claim is released as it arrives, so nothing later in it is judged; any other unit is held to its end and read whole."""
    if len(toks) < LEAD_TOKENS or any(mood.verb for mood in (carried or {}).values()):
        return True                     # (the rest of a sentence that is making a claim: its words need no claim verb of their own)
    head = toks[:LEAD_TOKENS]
    return any(t in lang.verbs or t in (lang.promise_verbs or {}) or t in lang.phrase_firsts
               for lang in _langs() for t in head) or _note_hold(toks, partial_tail=partial_tail)


def has_claim_token(text: str) -> bool:
    """Does ``text`` hold a word that could make a claim in ANY language row (a claim verb, a promise verb, the first word of a
    claim phrase)? Used to decide that a reply's first clause may leave early (``first_clause``): such a clause never does. Pure."""
    toks = tokenize(text or "")
    return any(t in lang.verbs or t in (lang.promise_verbs or {}) or t in lang.phrase_firsts
               for lang in _langs() for t in toks) or _note_hold(toks, partial_tail=False)


def _first_clause_head(unit: str) -> str:
    """The reply's first clause, when ``ZOE_FIRST_CLAUSE_RELEASE`` lets it go out ahead of the rest of its unit; else ''. The
    caller passes the reply's FIRST unit only. Shared by ``guard_text`` and ``guard_stream`` so both cut the same head."""
    try:
        import first_clause

        if not first_clause.enabled():
            return ""
        end = first_clause.clause_end(unit)
        return unit[:end] if end > 0 else ""
    except Exception:  # noqa: BLE001 - no head = the unit is judged and released whole, as before
        return ""


# ── the guard ──────────────────────────────────────────────────────────────────────────────────────────────────────────

def _replacement(sentence: str, claim: Claim) -> str:
    """The honest line in the claiming sentence's place, keeping the whitespace around it (a sentence cut across deltas can
    carry the boundary space as its LEADING whitespace)."""
    lead = sentence[:len(sentence) - len(sentence.lstrip())]
    trail = sentence[len(sentence.rstrip()):]
    return lead + claim.honest + trail


_QUIET_KINDS = frozenset({"memory", "note"})


def _emotional(user_text: str) -> bool:
    """The user's turn carries feeling (``memory_gate.is_emotional_turn``, the same cue data the brain's tool disclosure reads)."""
    try:
        from memory_gate import is_emotional_turn

        return is_emotional_turn(user_text)
    except Exception:  # noqa: BLE001
        return False


def _drops_quietly(claim: Claim, emotional: bool) -> bool:
    """On an emotional turn a false "I'll remember that" is DROPPED, not replaced: "I didn't manage to add that; want me to try
    again?" in the middle of someone telling Zoe about a hard week is worse than the lie it corrects (QA round 3b). Only a claim
    of memory / note kinds: a list or calendar claim keeps its honest line on any turn."""
    return emotional and bool(claim.kinds) and set(claim.kinds) <= _QUIET_KINDS


def _quiet_line(claim: Claim) -> str:
    """What is said when the dropped claim was ALL of the reply (``emotional_quiet``)."""
    for lang in _langs():
        if lang.code == claim.lang and lang.emotional_quiet:
            return lang.emotional_quiet
    return ""


_FORGET_CLAIM_KINDS = frozenset({"memory", "note", "forget"})


def _as_forget_claim(claim: Claim, user_text: str) -> Claim:
    """The user ASKED to forget something and the reply claimed a memory write ("Done, I've noted that"): the honest line is the FORGET
    one ("I can't confirm that anything was forgotten": a forget can remove rows and leave no receipt), never "I didn't manage to save that" - which describes a save nobody asked for and
    contradicts the next turn (QA round 4). Only a claim of memory / note / forget kinds, only on a forget request."""
    try:
        if not claim.kinds or not set(claim.kinds) <= _FORGET_CLAIM_KINDS or claim.kinds == ("forget",):
            return claim
        if not _is_forget_request(user_text):
            return claim
        for lang in _langs():
            if lang.code == claim.lang and (lang.honest_by_kind or {}).get("forget"):
                return Claim(kinds=("forget",), lang=claim.lang, honest=lang.honest_by_kind["forget"], in_progress=claim.in_progress)
    except Exception:  # noqa: BLE001 - never break a turn over wording
        pass
    return claim


def _offers_retry(claim: Claim, quiet: bool) -> bool:
    """The user HEARD a question in the claim's place: its honest line ends in one ("...; want me to try again?"). A claim dropped
    quietly on an emotional turn asked nothing; a removal / forget line states, it does not ask."""
    return not quiet and str(claim.honest or "").rstrip().endswith(("?", "\uff1f"))


def _note_correction(session_id: str, claim: Claim, quiet: bool = False) -> None:
    """A claim was REPLACED: the brain's own session history still holds the claim it made, so its next turn is told the truth
    (``claim_correction``, ``ZOE_WRITE_CLAIM_CORRECTION``), and - when the line the user heard asked to try again - that a yes
    now means redo it (the sidecar never saw that question). Never raises."""
    if not session_id or claim.pending:
        return              # ("nothing was saved" would be false if the queued capture then saves it)
    try:
        import claim_correction

        claim_correction.note(session_id, claim.lang, claim.kinds, offered_retry=_offers_retry(claim, quiet))
    except Exception:  # noqa: BLE001 - bookkeeping must never break a turn
        logger.debug("write_claim_guard: correction note failed", exc_info=True)


def guard_text(reply: str, user_id: Optional[str], started: float, *, user_text: str = "", lane: str = "brain",
               implied_kind: Optional[str] = None, session_id: str = "") -> str:
    """The reply with every unsupported write claim replaced by the honest line (once). Unchanged when off / no claims. The
    reply is whole, so the turn is over: an in-progress claim is judged like any other. ``session_id``: the brain session whose
    next turn is told about a replaced claim (``claim_correction``)."""
    m = mode()
    if m == "off" or not (reply or "").strip():
        return reply
    try:
        out, replaced, quiet, dropped = [], False, None, None
        standing = standing_allowed(user_text)
        emotional = _emotional(user_text)
        implied_kind = implied_kind or request_kind(user_text)
        # asked only when a clause needs it, and only once warm: the check imports two modules, and before the warm-up a
        # one-shot turn judges exactly as main does (main has no bare-"forgotten" recognition)
        forget_turn = _lazy(lambda: _WARMED and _is_forget_request(user_text))
        cal_turn = calendar_turn(user_text)
        hm_turn = home_turn(user_text)
        carried = None
        for i, (sentence, own) in enumerate(units(reply)):
            claim = find_claim(own, raw=sentence, implied_kind=implied_kind, standing=standing, forget_turn=forget_turn, calendar_turn=cal_turn,
                               home_turn=hm_turn, carried=carried)
            carried = carry_over(own, carried, sentence)
            if claim is None:
                out.append(sentence)
                continue
            if supported(claim, user_id, started, user_text=user_text):
                _log_decision(claim, True, "kept")
                out.append(sentence)
                continue
            claim = _settled(claim, user_id, started, user_text, implied_kind)
            if _log_only(claim):
                _log_decision(claim, False, "logged")
                out.append(sentence)
                continue
            if m != "shadow" and _is_reclaim(claim, session_id, user_text, sentence):
                _log_decision(claim, False, "dropped")
                dropped = dropped or claim
                continue
            _log_blocked(claim, user_id, lane, "shadow" if m == "shadow" else "replaced")
            _log_decision(claim, False, "logged" if m == "shadow" else "replaced")
            if m == "shadow":
                out.append(sentence)
                continue
            # ZOE_FIRST_CLAUSE_RELEASE: the stream already let the reply's first clause go (it holds no claim word); only the rest
            # of the unit is replaced, exactly as guard_stream does.
            head = _first_clause_head(sentence) if i == 0 else ""
            if head:
                out.append(head)
            if not replaced and claim.honest:
                replaced = True
                _note_replaced(session_id, claim, sentence)
                _note_correction(session_id, claim, quiet=_drops_quietly(claim, emotional))
                if _drops_quietly(claim, emotional):
                    quiet = claim
                else:
                    out.append(_replacement(sentence[len(head):], claim))
        if quiet is not None:
            text = "".join(out).strip()
            return text if any(c.isalnum() for c in text) else _quiet_line(quiet)
        if dropped is not None and not any(c.isalnum() for c in "".join(out)):
            return dropped.honest      # the re-claim was ALL of the reply: the honest line beats silence
        return "".join(out) if out else reply
    except Exception as exc:  # noqa: BLE001 - never break a turn over bookkeeping
        logger.warning("write_claim_guard.guard_text failed (reply passed through): %s", exc)
        return reply


async def guard_stream(inner: AsyncIterator[str], user_id: Optional[str], started: float, *, user_text: str = "",
                       lane: str = "brain", implied_kind: Optional[str] = None, session_id: str = "",
                       note_capture: bool = False) -> AsyncIterator[str]:
    """Pass ``inner`` through, replacing an unsupported write-claim sentence. Sentinels pass untouched; text is held back only
    while a unit could still become a claim (``_could_become_claim``). The output equals ``guard_text`` of the whole reply however
    the deltas are cut.

    An IN-PROGRESS claim ("Adding milk to your list now.") is often spoken just BEFORE the tool call that makes it true, so it is
    not judged when it ends: it - and everything after it - is held until a receipt backs it (re-checked on every delta and
    sentinel, so a tool that lands releases it at once) or the turn ends, when it is judged like ``guard_text`` judges it."""
    m = mode()
    if m == "off":
        async for delta in inner:
            yield delta
        return
    await ensure_warm()     # a turn ahead of the start-up warm-up waits for it in a thread: no read or import on the loop
    if note_capture:
        note_pending_capture(user_id, user_text)    # (``brain_dispatch._claim_guarded``: after the warm-up, before any delta)
    held: list = []     # the deltas not yet released, as they arrived (an unchanged sentence goes out in the SAME pieces)
    head = ""           # the part of the CURRENT unit already released (it holds >= LEAD_TOKENS claim-free words)
    replaced = False
    unit_clear = False  # the current unit is already known claim-free (its first LEAD_TOKENS words held no claim verb)
    cleared = 0         # leading characters of ``held`` already judged clean (released once a whole piece is clean)
    pending = None      # (claim, end): an unsupported in-progress claim unit ending at ``held`` offset ``end``, awaiting a receipt
    finishing = False   # the turn is over: nothing is pending any more
    full = ""           # the reply so far, for what it quotes (``_quotations``); ``held`` is always the end of it
    standing = standing_allowed(user_text)
    emotional = _emotional(user_text)
    implied_kind = implied_kind or request_kind(user_text)
    forget_turn = _lazy(lambda: _WARMED and _is_forget_request(user_text))   # (the stream is always warm by here)
    cal_turn = calendar_turn(user_text)
    hm_turn = home_turn(user_text)
    quiet = None        # the claim dropped silently on an emotional turn (guard_text does the same)
    dropped = None      # a re-claim of an earlier replaced claim, dropped (guard_text does the same)
    spoke = False       # any word of the reply has gone out
    first_unit = True   # no unit of the reply has been judged yet (ZOE_FIRST_CLAUSE_RELEASE applies to this one only)
    carried = None      # what the unit before was about, when the sentence goes on (``carry_over``)
    pending_head = ""   # the first clause kept in front of a pending in-progress claim's honest line (guard_text does the same)

    def block(sentence: str, claim: Claim) -> Optional[str]:
        """An unsupported claim: None = release the sentence untouched (shadow); else the text to release instead."""
        nonlocal replaced, quiet, dropped
        claim = _settled(claim, user_id, started, user_text, implied_kind)
        if _log_only(claim):
            _log_decision(claim, False, "logged")
            return None
        if m != "shadow" and _is_reclaim(claim, session_id, user_text, sentence):
            _log_decision(claim, False, "dropped")
            dropped = dropped or claim
            return ""
        _log_blocked(claim, user_id, lane, "shadow" if m == "shadow" else "replaced")
        _log_decision(claim, False, "logged" if m == "shadow" else "replaced")
        if m == "shadow":
            return None
        if replaced or not claim.honest:
            return ""                      # a second claim in the same reply is dropped (guard_text does the same)
        replaced = True
        _note_replaced(session_id, claim, sentence)
        _note_correction(session_id, claim, quiet=_drops_quietly(claim, emotional))
        if _drops_quietly(claim, emotional):
            quiet = claim
            return ""
        return _replacement(sentence, claim)

    def said(pieces: list) -> list:
        nonlocal spoke
        if not spoke and any(any(c.isalnum() for c in p) for p in pieces):
            spoke = True
        return pieces

    def in_open_quote(unit: str, end: int) -> bool:
        """The unit up to ``held`` offset ``end`` stands in a quotation whose end, or speaker, is still to come, and it matters: it could claim,
        or the next one goes on with it. It is held, and judged as Zoe's own if that never comes."""
        since = _quotations(full, finishing)[1]
        return since is not None and since < len(full) - len("".join(held)) + end and (
            has_claim_token(unit) or carried is not None or unit.rstrip().endswith((",", ";", ":", "\u2014", "\u2013")))

    def judge(sentence: str, at: int):
        """None = release the sentence untouched; a string = release that instead (may be empty); a Claim = an in-progress
        claim to hold until a receipt or the end of the turn."""
        nonlocal head, unit_clear, first_unit, pending_head, carried
        whole = head + sentence
        begin = len(full) - len("".join(held)) + at - len(head)
        own = _without(full, _quotations(full, finishing)[0])[begin:begin + len(whole)]
        # The reply's first clause stays in front of an honest line (ZOE_FIRST_CLAUSE_RELEASE), whether or not it already left.
        h = _first_clause_head(sentence) if (first_unit and not head) else ""
        head = ""
        unit_clear = False
        first_unit = False
        claim = find_claim(own, raw=whole, implied_kind=implied_kind, standing=standing, forget_turn=forget_turn, calendar_turn=cal_turn,
                           home_turn=hm_turn, carried=carried)
        carried = carry_over(own, carried, whole)
        if claim is None:
            return None
        if supported(claim, user_id, started, user_text=user_text):
            _log_decision(claim, True, "kept")
            return None
        if _log_only(claim):
            _log_decision(claim, False, "logged")   # judged and logged only: never held for a receipt, never altered
            return None
        if claim.in_progress and not finishing:
            pending_head = h
            return claim
        verdict = block(sentence[len(h):], claim)
        return None if verdict is None else h + verdict

    def advance() -> list:
        """Judge every unit that is complete, and return the pieces that may go out now."""
        nonlocal head, unit_clear, cleared, pending
        out: list = []
        if pending is not None:
            claim, end = pending
            if supported(claim, user_id, started, user_text=user_text):
                _log_decision(claim, True, "kept")
                pending, cleared = None, end
            elif finishing:
                pending = None
                buf = "".join(held)
                ph = pending_head if buf[cleared:end].startswith(pending_head) else ""
                verdict = block(buf[cleared:end][len(ph):], claim)
                if verdict is not None:
                    verdict = ph + verdict
                if verdict is None:
                    cleared = end
                else:
                    text = buf[:cleared] + verdict
                    held[:] = [buf[end:]] if buf[end:] else []
                    cleared = 0
                    if text:
                        out.append(text)
            else:
                return out                  # still waiting for the write it promised
        waiting = False
        while True:
            buf = "".join(held)
            # The released head of the unit counts too: where a unit ends (its word count) is then the same however the text
            # is cut.
            end = _sentence_end(head + buf, len(head) + cleared, 0 if head else cleared)
            if end is None:
                break
            end -= len(head)
            waiting = in_open_quote(head + buf[cleared:end], end)
            if waiting:
                break
            verdict = judge(buf[cleared:end], cleared)
            if verdict is None:
                cleared = end            # clean: stays in its ORIGINAL pieces
                continue
            if isinstance(verdict, Claim):
                pending = (verdict, end)
                break
            # An unsupported claim: release what was already clean, then the honest line in the sentence's place.
            text = buf[:cleared] + verdict
            held[:] = [buf[end:]] if buf[end:] else []
            cleared = 0
            if text:
                out.append(text)
        while held and len(held[0]) <= cleared:     # whole clean pieces go out exactly as they arrived
            piece = held.pop(0)
            cleared -= len(piece)
            if pending is not None:
                pending = (pending[0], pending[1] - len(piece))      # its end is an offset into ``held``
            out.append(piece)
        if pending is not None or finishing or waiting:
            return out
        if first_unit and not head and not unit_clear:
            # ZOE_FIRST_CLAUSE_RELEASE: the reply's first clause (no claim word in it) goes out now; the unit is still judged whole
            # when it ends, and only what follows the clause is replaced if it claims.
            tail = "".join(held)[cleared:]
            h = _first_clause_head(tail)
            if h:
                out.append(tail[:len(h)])
                held[:] = [tail[len(h):]] if tail[len(h):] else []
                cleared = 0
                head = h
        tail = "".join(held)[cleared:]
        if tail and not (_TAIL_PUNCT_RE.search(tail) or (not unit_clear and _could_become_claim(head + tail, carried))):
            # Known claim-free: the unit's first LEAD_TOKENS words hold no claim verb, so nothing later in it can be a
            # claim. (A tail that ends in punctuation is held: the boundary's whitespace may be one delta away.)
            unit_clear = True
            head += tail
            out.extend(held)
            held.clear()
            cleared = 0
        return out

    def flush() -> list:
        """The turn is over: settle a pending claim, then judge what is still held as the final (possibly unfinished) unit."""
        nonlocal finishing, cleared
        finishing = True
        pieces = advance()
        buf = "".join(held)
        if not buf:
            return pieces
        verdict = judge(buf[cleared:], cleared) if cleared < len(buf) else None
        pieces.extend(list(held) if verdict is None else [buf[:cleared] + verdict])
        held.clear()
        cleared = 0
        return pieces

    try:
        async for delta in inner:
            if delta.startswith(_SENTINEL_PREFIXES):
                yield delta
                if pending is not None:         # a tool may just have landed the write the held claim promised
                    for piece in said(advance()):
                        yield piece
                continue
            held.append(delta)
            full += delta
            for piece in said(advance()):
                yield piece
        for piece in said(flush()):
            yield piece
        if quiet is not None and not spoke:
            line = _quiet_line(quiet)      # the dropped claim was the whole reply: never leave the person with silence
            if line:
                yield line
        elif dropped is not None and not spoke and dropped.honest:
            yield dropped.honest           # (guard_text does the same)
    except Exception:
        # The lane failed mid-stream (a failover / transport error): what was held back is real, already-generated text -
        # release it (judged like the end of a stream) before the error propagates, as the unguarded stream would have.
        for piece in flush():
            yield piece
        raise
    finally:
        aclose = getattr(inner, "aclose", None)
        if aclose is not None:
            try:
                await aclose()
            except Exception:  # noqa: BLE001
                pass


#: True once ``warm`` has run (successfully or not): from then on the guard's lazy loads are already done, or were tried once
_WARMED = False


def warmed() -> bool:
    return _WARMED


async def ensure_warm() -> None:
    """A turn that arrives before the start-up warm-up has finished waits for the load in a worker thread (the event loop keeps
    running); nothing is read or imported on the loop. Once warmed, this is one boolean test."""
    if not _WARMED:
        await asyncio.to_thread(warm)


def warm() -> bool:
    """Blocking (run it in a thread at start-up): read and parse the lexicon and the tool table now, so the first judged claim of
    a voice reply reads no file inside the streaming guard. With the guard off nothing is read. Never raises."""
    global _WARMED
    try:
        if mode() == "off":
            return False
        _langs()
        _load_tools()
        _emotional("warm-up line with nothing in it")     # memory_gate's cue file, read lazily by the first judged turn
        standing_allowed("warm-up line with nothing in it")
        for line in ("warm-up line with nothing in it", "forget everything I told you about the garden"):
            _is_forget_request(line)    # the modules the forget route decides a plain turn and a claimed one with: never imported on a turn
        request_kind("warm-up line with nothing in it")
        _first_clause_head("Warm-up line, with nothing in it.")   # imports first_clause (and its flag reader)
        import claim_correction  # noqa: F401 - imported by the first REPLACED claim of a session otherwise
        _WARMED = True
        return True
    except Exception as exc:  # noqa: BLE001 - a warm-up must never break start-up; the guard then loads lazily, as before
        logger.warning("write_claim_guard.warm failed (%s): lazy loads stay inline", type(exc).__name__)
        _WARMED = True                  # tried once: a failing load is not retried on every turn
        return False
