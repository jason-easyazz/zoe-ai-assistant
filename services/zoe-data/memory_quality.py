"""Write-quality gate for Zoe's conversational memory (mem0-style).

The store was polluted because the conversational write paths accepted
anything: interrogatives stored as facts ("Do you remember what my mum's name
is?"), LLM meta-rambling ("The provided statements illustrate a pattern…"),
and near-duplicate / contradictory rows ("My dad's name is Neil" written 5×).

This module is the single source of truth for *whether a conversational
candidate is shaped like a storable personal fact* and for the *near-dedup /
supersession* decision. It is:

  * Pure + offline — `is_storable_fact` is a deterministic string check (regex
    only, no model call, no I/O), so it is safe to unit-test exhaustively and
    cheap to run on every write.
  * CONSERVATIVE — a false-reject (losing a real fact) is worse than a stored
    fact, so anything that isn't a clear non-fact is ACCEPTED. The reject rules
    only fire on shapes we have actually observed as junk.

It is wired into the CONVERSATIONAL writers only (expert_dispatch.store_fact,
memory_extractor.extract_and_ingest, zoe_agent._mempalace_add). The structured
writers (notes / journal / people / user_profile routers) are already
structured and are NOT gated here.

The gate runs on WRITE, which is always a background path — it never blocks the
spoken voice reply.
"""

from __future__ import annotations

import logging
import re
import time
from difflib import SequenceMatcher
from typing import Optional

import own_words as _own_words

logger = logging.getLogger(__name__)

try:
    from memory_metrics import record_reconcile_failopen
    _METRICS_OK = True
except Exception:  # pragma: no cover - optional instrumentation module
    _METRICS_OK = False

# Patient search budget for the WRITE path (not the latency-gated turn path).
# The 2 s default failed open to [] under load and silently degraded every
# correction to ADD (live Telegram repro 2026-07-13). MemoryService.search
# swallows its own TimeoutError and returns [], so a fail-open that burned
# ~this whole budget was a TIMEOUT; a fast empty is a cold / genuinely-empty
# store — the elapsed time is what tells the two fail-open causes apart.
_RECONCILE_SEARCH_TIMEOUT_S = 15.0


def _record_failopen(cause: str) -> bool:
    """Count a reconcile fail-open-to-ADD event; return True if the rate is now
    sustained (so the caller escalates WARNING → ERROR).

    Pure observability: never raises, never changes the fail-open ADD decision
    (Jason's rule: duplicates over lost facts). Degrades to a no-op when the
    metrics module is unavailable."""
    if not _METRICS_OK:
        return False
    try:
        status = record_reconcile_failopen(cause)
        return bool(status.get("sustained"))
    except Exception:  # pragma: no cover - metrics must never break the write
        return False


# ---------------------------------------------------------------------------
# is_storable_fact — fact-shape check
# ---------------------------------------------------------------------------

# Minimum useful length. Below this it's almost never a real fact ("ok", "yes").
_MIN_LEN = 6

# Interrogative openers — "do/did/can you remember…", "what/when/where/who is…".
# These are RECALL questions, not facts. expert_dispatch.store_fact already has
# a richer store-vs-recall split; this is the defensive backstop for the other
# writers (and a second layer for store_fact).
_QUESTION_OPENER_RE = re.compile(
    r"^\W*(?:(?:hey|ok|okay|so|um|uh|well|and|also|please|zoe)\b[\s,]*)*"
    r"(?:"
    r"do|did|does|don'?t|can|could|would|will|should|are|is|was|were|have|has|had|am|"
    r"what'?s?|what|when'?s?|when|where'?s?|where|who'?s?|who|whose|which|why|how|"
    r"remind\s+me\s+(?:what|who|when|where|how|why|which)"
    r")\b",
    re.IGNORECASE,
)

# Low-information meta / LLM-rambling. Observed: rows starting with "The
# provided…", "The context…", "The concept…", "The following…", "Based on…",
# "It seems…", "These statements…". These are model commentary, never a fact.
_META_OPENER_RE = re.compile(
    r"^\s*(?:"
    # "The user's statement ..." is commentary; "The user's sister lives in ..." is how the extractor writes a relationship fact
    # (lab 2026-11-12, labs/panel-extraction-split: a bare user'?s rejected every such fact as meta-rambling)
    r"the\s+(?:provided|context|concept|following|statement|statements|above|"
    r"user'?s\s+(?:statements?|questions?|messages?|requests?|responses?|inputs?|quer(?:y|ies)|words|turns?|utterances?)\b|"
    r"information|text|passage|conversation|response|key|main|overall)|"
    r"these\s+(?:statements?|facts?|points?|examples?)|"
    r"this\s+(?:statement|passage|text|response|conversation)|"
    r"based\s+on\b|"
    r"in\s+summary\b|"
    r"to\s+summari[sz]e\b|"
    r"it\s+(?:seems|appears|looks\s+like)\b|"
    r"here\s+(?:is|are)\s+(?:a\s+)?(?:summary|some|the)\b|"
    r"as\s+an\s+ai\b|"
    r"(?:the\s+)?user\s+(?:corrected|clarified|misspoke|amended|revised)\b|"
    r"i\s+(?:cannot|can'?t|don'?t\s+have)\b"
    r")",
    re.IGNORECASE,
)

# Dialogue-transcript echoes stored as "facts": "Zoe: is being addressed in a
# conversation", "Jason: Has nothing scheduled for this week". A leading
# "<Speaker>:" turn attribution — a generic role label, or any capitalised name
# followed by a third-person predicate — is transcript noise, never a
# first-person fact. (These slip past the personal-subject check below because
# the capitalised speaker name reads as a "concrete token" and is accepted.)
_SPEAKER_ECHO_RE = re.compile(
    r"^\s*(?:zoe|assistant|the\s+assistant|user|human|ai|bot|system|speaker\s*\d*)\s*:",
    re.IGNORECASE,
)
_TRANSCRIPT_ECHO_RE = re.compile(
    r"^\s*[A-Z][A-Za-z'-]+\s*:\s+(?i:is|are|was|were|has|have|had|will|would|"
    r"does|do|did|likes?|wants?|needs?|said|says|asked|mentioned|added)\b",
)
# A weather report ("It's 17 degrees and mainly clear ... feels like 10 degrees")
# is ephemeral, never a durable personal fact — a background extractor turning an
# assistant weather reply into a "memory" pollutes recall. Require BOTH a
# temperature signal AND a weather-condition marker so a real preference like
# "I like it at 20 degrees" is NOT caught.
_WEATHER_REPORT_RE = re.compile(
    r"\bfeels?\s+like\b[^.]*\bdegrees?\b"                       # "feels like 10 degrees"
    r"|\bdegrees?\b[^.]*\bfeels?\s+like\b"                      # "10 degrees ... feels like"
    r"|\bdegrees?\b[^.]*\b(?:mainly\s+)?(?:clear|cloudy|sunny|overcast|rain(?:ing|y)?|showers?|drizzle|storm|snow|sleet|humid|windy|fog(?:gy)?|haz[ey]|frost(?:y)?|freezing|breezy|hail|mist(?:y)?)\b"
    r"|\b(?:mainly\s+clear|clear\s+sky|partly\s+cloudy|mostly\s+(?:sunny|cloudy))\b[^.]*\bdegrees?\b",
    re.IGNORECASE,
)

# A first/second-person subject — "I …", "my …", "you …", "your …", "we / our".
# A genuine personal fact almost always has one. Memory-command forms
# ("remember that …", "note that …") are personal facts too.
_PERSONAL_SUBJECT_RE = re.compile(
    r"\b(?:i|i'?m|i'?ve|i'?ll|i'?d|my|mine|me|myself|"
    r"you|you'?re|you'?ve|your|yours|"
    r"we|we'?re|our|ours)\b",
    re.IGNORECASE,
)
# A "do/can/will YOU remember…?" RECALL question contains 'remember' but is NOT
# a teach command — exclude it so the question check still fires.
_RECALL_QUESTION_RE = re.compile(
    r"\b(?:do|did|does|can|could|would|will)\s+(?:you|ya)\s+"
    r"(?:remember|recall|recollect|know|have)\b",
    re.IGNORECASE,
)
# An imperative memory command ("remember that …", "note that …"). The
# lookbehinds stop "you/ya/i remember…" (a recall) and "don't remember…" (the
# opposite of a teach) from reading as a command.
_MEMORY_COMMAND_RE = re.compile(
    r"\b(?:don'?t\s+forget|note\s+that|make\s+a\s+note|keep\s+in\s+mind)\b"
    r"|(?<!you )(?<!ya )(?<!i )(?<!don't )(?<!dont )(?<!do not )(?<!never )\bremember\b",
    re.IGNORECASE,
)
# A wh-word / whether / if directly after "remember": "remember who my dentist is" is a
# QUESTION wearing the imperative's verb, not a teach (the payload is a clause with nothing
# to keep). "remember that ..." is untouched: the complementiser "that" is the teach marker.
_REMEMBER_WH_RE = re.compile(
    r"\bremember\s+(?:who|whom|whose|what|whats|what'?s|when|where|which|how|why|whether|if)\b",
    re.IGNORECASE,
)
# "tell me who ...", "can you tell me what ...", "let me know when ...", "i was wondering if ...":
# a request for information phrased without a question mark (a speech-to-text transcript
# never carries one).
_ASKING_RE = re.compile(
    r"^\W*(?:(?:hey|ok|okay|so|um|uh|well|and|also|please|zoe)\b[\s,]*)*"
    r"(?:(?:can|could|would|will)\s+you\s+)?(?:please\s+)?"
    r"(?:tell\s+me|let\s+me\s+know|i\s+(?:was\s+)?wonder(?:ing)?|i'?d\s+like\s+to\s+know)\s+"
    r"(?:who|whom|whose|what|whats|what'?s|when|where|which|how|why|whether|if)\b",
    re.IGNORECASE,
)


# An interrogative SHAPE (not just a first word): a wh-word, or an auxiliary immediately followed
# by its subject ("do you", "is my", "did I", "are there"). "Will is my brother" / "Can is a name"
# open with an auxiliary-looking word but have no subject after it, so they are statements.
_WH_WORDS = r"who|whom|whose|what|whats|what'?s|when|when'?s|where|where'?s|which|why|how|who'?s"
_QUESTION_SHAPE_RE = re.compile(
    r"^\W*(?:(?:hey|ok|okay|so|um|uh|well|and|also|please|zoe)\b[\s,]*)*"
    r"(?:(?:" + _WH_WORDS + r")\b"
    r"|(?:do|does|did|don'?t|doesn'?t|didn'?t|can|could|would|will|should|are|is|was|were|have|has|had|am|"
    r"isn'?t|aren'?t)\s+(?:you|i|we|they|he|she|it|my|your|our|there|the|this|that|any|anyone|someone|"
    r"somebody|everyone|zoe)\b"
    r"|remind\s+me\s+(?:" + _WH_WORDS + r")\b)",
    re.IGNORECASE,
)


def is_recall_question(text: str) -> bool:
    """True when ``text`` ASKS for a stored thing - with or without a question mark.

    The panel's speech-to-text never types a "?", so every punctuation-keyed check missed
    "do you remember who my dentist is" / "what did I say about the dentist" / "who is my
    dentist" (ZMB E1b: the first was stored as "User asked me to remember: who my dentist
    is"). Shapes: a trailing "?"; an interrogative opener (a wh-word, or an auxiliary
    followed by its subject: "do you", "is my", "did I", "are there");
    "do|can|would you remember|recall|know ..." anywhere; a request ("tell me who ...",
    "let me know when ..."); and "remember who|what|when ..." (a wh-clause after the verb).
    "remember that ..." is a teach and is NOT a question. Pure, regex only."""
    raw = (text or "").strip()
    if not raw:
        return False
    if raw.endswith("?"):
        return True
    return bool(
        _QUESTION_SHAPE_RE.match(raw)
        or _RECALL_QUESTION_RE.search(raw)
        or _ASKING_RE.match(raw)
        or _REMEMBER_WH_RE.search(raw)
    )


# The wrappers the deterministic extractor puts around a user's own words. The CLAIM is
# the payload: a wrapped question is still a question.
_WRAPPED_PAYLOAD_RE = re.compile(
    r"^\s*(?:user\s+asked\s+me\s+to\s+remember|important\s+note)\s*:\s*(?P<payload>.+?)\s*$",
    re.IGNORECASE | re.DOTALL,
)


# A concrete noun-ish token: a capitalised word (a name/place) or a digit
# (date, number, age). Used only as a fallback when there is NO personal
# subject — to avoid rejecting an odd-but-real fragment.
_CONCRETE_TOKEN_RE = re.compile(r"\b[A-Z][a-z]+\b|\d")

# Some extraction templates emit a third-person summary ("User's name is …",
# "Preference: user likes …", "Person the user met: …"). Those are legitimate
# stored shapes even though they lack a first/second-person pronoun.
_EXTRACTED_PREFIX_RE = re.compile(
    r"^\s*(?:user(?:'?s)?\b|preference\b|favou?rite\b|person\s+the\s+user\b|"
    r"important\s+note\b)",
    re.IGNORECASE,
)


# ── forget commands and conversation talk are never facts (QA 2026-11-05) ─────────────────────────────────────
#
# Live, a synthetic demo user said "no, don't remember that! forget that": the anchored forget intent missed the
# leading "no,", the post-turn extractor read "remember" and stored "User asked me to remember: that! forget that",
# and "please forget that I said ..." was echoed back as "Got it - I'll remember please forget that you said ...".
# The forget never happened. "um I literally just asked what you know about me" (talk about the conversation) was
# stored as a fact about the person. Forgotten means forever, and junk is never a fact.
_FORGET_OPENER = (r"(?:(?:no+|nope|nah|oh+|please|actually|wait|um+|uh+|hmm+|sorry|hey|ok|okay|zoe|so|and|just)"
                  r"\b[\s,.!?;:–—-]*)*")
# The retraction acts: intent_router._FORGET_LAST_RE's set plus "do not / don't save|store that".
# "forget it" / "forget this" stay OUT: "oh forget it" dismisses a question and must never erase a memory.
_FORGET_ACT = (
    r"(?:forget\s+(?:that(?:\s+memory|\s+one)?|what\s+i\s+(?:just\s+)?said|what\s+i\s+(?:just\s+)?told\s+you"
    r"|the\s+last\s+thing(?:\s+i\s+(?:just\s+)?said)?)"
    r"|(?:don'?t|do\s+not)\s+(?:remember|save|store)\s+that"
    r"|scrap\s+(?:that|what\s+i\s+(?:just\s+)?said)"
    r"|delete\s+that(?:\s+memory)?"
    r"|never\s*mind\s+(?:what\s+i\s+(?:just\s+)?said|that))"
)
_FORGET_TAIL = r"(?:[\s,]+(?:please|zoe|thanks|thank\s+you))?[\s,.!?;:–—-]*"
# shape A: the WHOLE utterance is one or more retraction acts, each behind optional openers ("no, don't remember that!
# forget that"). Trailing content ("oh forget that, what's the weather") is not a retraction.
# A short closing REASON that it should not be kept ("... forget that please. its not a real plan", QA round 3b) is still
# the retraction: only "it's / that's ... not real / nothing / a joke / private" shapes, never a question or a new request.
_FORGET_REASON = (
    r"(?:(?:it'?s|its|it\s+is|it\s+was|that'?s|thats|that\s+was)\s+(?:just\s+|only\s+|really\s+)?"
    r"(?:not\s+(?:a\s+|an\s+)?(?:real|serious|true|important|happening|thing\b|big\s+deal)|nothing\b|a\s+joke|"
    r"(?:a\s+)?silly|private|personal|nobody'?s\s+business)[^?]{0,30}?[\s.!]*)?"
)
_FORGET_WHOLE_RE = re.compile(
    r"^[\s,.!?;:-]*" + _FORGET_OPENER + _FORGET_ACT + _FORGET_TAIL
    + r"(?:" + _FORGET_OPENER + _FORGET_ACT + _FORGET_TAIL + r")*" + _FORGET_REASON + r"$",
    re.IGNORECASE,
)
# shape B: "forget (that) I said ..." - the owner retracting their OWN last words. Not "... about X": that names a
# subject, which is the entity forget's job (intent_router._FORGET_ENTITY_RE), not "the last thing".
_FORGET_I_SAID_RE = re.compile(
    r"^[\s,.!?;:-]*" + _FORGET_OPENER
    + r"(?:forget|scrap|ignore|disregard)\s+(?:that\s+)?i\s+(?:just\s+|ever\s+|even\s+)?(?:said|told\s+you|mentioned|asked)\b"
    r"(?!\s+(?:you\s+)?about\b)",
    re.IGNORECASE,
)
#: a forget command is SHORT: a story that merely mentions forgetting is never hijacked into a retraction
FORGET_MAX_WORDS = 20
# Retraction wording at a clause start, or "don't remember|save|store that|this|it" anywhere. Never "don't forget
# that ..." (a teach). A candidate holding one is the command's own words, never a fact.
_FORGET_CLAUSE_RE = re.compile(
    r"(?:^|[.!?;,:]\s*|\b(?:no|oh|please|actually|wait|zoe|hey)\s+)"
    r"(?:forget\s+(?:that\b|what\s+i\s+(?:just\s+)?(?:said|told\s+you)\b(?!\s+(?:you\s+)?about\b))|forget\s+(?:that\s+)?i\s+(?:just\s+)?said\b"
    # a COMMAND addressed to Zoe (clause-initial / after an opener), never the speaker's own "I don't remember that accident"
    r"|(?:don'?t|do\s+not)\s+(?:remember|save|store)\s+(?:that|this|it)\b)",
    re.IGNORECASE,
)


def _straight(text: str) -> str:
    """Curly apostrophes as straight ones: speech-to-text and phone keyboards type "don’t"."""
    return (text or "").replace("’", "'").replace("‘", "'").strip()


def is_forget_command(text: str) -> bool:
    """True when ``text`` asks Zoe to retract what was just said / stored ("forget that", "no, don't remember that!
    forget that", "please forget that I said ..."). Short utterances only (``FORGET_MAX_WORDS``)."""
    raw = _straight(text)
    if not raw or len(raw.split()) > FORGET_MAX_WORDS:
        return False
    return bool(_FORGET_WHOLE_RE.match(raw) or _FORGET_I_SAID_RE.match(raw))


def has_forget_wording(text: str) -> bool:
    """True when ``text`` carries retraction wording ("... ! forget that", "don't remember that"); never for the
    teach "don't forget that ...". Keeps a forget command's own words out of the store."""
    return bool(_FORGET_CLAUSE_RE.search(_straight(text)))


# Talk ABOUT the conversation or about Zoe herself: a pointer at what was just asked, what Zoe knows, a complaint.
# Never a fact about the person, even with an "I" in it ("um I literally just asked what you know about me").
_CONVERSATION_META_RE = re.compile(
    r"\bi\s+(?:literally\s+|only\s+|really\s+)*(?:just|already)\s+(?:asked|said|told\s+you|mentioned|meant)\b"
    r"|\bwhat\s+(?:do\s+)?you\s+(?:know|remember|have)\s+(?:about|on)\s+me\b"
    r"|\byou\s+(?:just\s+|already\s+)?(?:said|asked|told\s+me)\b"
    r"|\b(?:you(?:'re|\s+are)|zoe(?:'s|\s+is))\s+(?:not\s+)?(?:listening|wrong|confused|broken|useless|stupid|annoying|"
    r"repeating)\b"
    r"|\byou\s+(?:don'?t|didn'?t|never|can'?t|do\s+not)\s+(?:listen|understand|get\s+it|hear)\b"
    r"|\byou\s+keep\s+(?:saying|asking|doing|getting)\b"
    r"|\bthat'?s\s+not\s+what\s+i\s+(?:said|asked|meant)\b"
    r"|\bi\s+(?:didn'?t|did\s+not|never)\s+(?:say|ask|mean)\s+(?:that|this|it)\b"
    r"|\bwhy\s+(?:did|do|would)\s+you\b",
    re.IGNORECASE,
)


_QUESTION_REPORT_RE = re.compile(
    r"^\W*(?:the\s+)?user\s+(?:"
    r"(?:is|was)\s+(?:asking|wondering|curious|enquiring|inquiring|checking)\b"
    r"|(?:asked|asks|wondered|wonders|enquired|inquired|queried)\s+(?:(?:me|zoe|you)\s+)?(?:if|whether|about|what|when|where|who|how|why|which)\b"
    r"|(?:wants|wanted|would\s+like)\s+to\s+know\b"
    r"|(?:wants|wanted|would\s+like|requested|asked\s+for|needs)\s+(?:a|an|some|the)\s+(?:\w+\s+)?"
    r"(?:recipe|recipes|joke|jokes|story|suggestion|suggestions|idea|ideas|recommendation|recommendations|tip|tips)\b)",
    re.IGNORECASE,
)


def is_conversation_meta(text: str) -> bool:
    """True when ``text`` talks about the conversation or about Zoe rather than stating a fact about the person."""
    return bool(_CONVERSATION_META_RE.search(_straight(text)))


# The VERBATIM teach lane (expert_dispatch.store_fact) keeps the owner's words exactly as said, so it needs a
# positive signal, not merely "has an I in it": an explicit teach cue, or a first-person fact SHAPE.
_TEACH_CUE_RE = re.compile(
    r"\b(?:note\s+that|keep\s+in\s+mind|make\s+a\s+note|(?:don'?t|do\s+not)\s+forget)\b"
    r"|(?<!you )(?<!ya )(?<!i )(?<!don't )(?<!dont )(?<!do not )(?<!never )\bremember\b",
    re.IGNORECASE,
)
_LEAD_FILLER = (r"(?:(?:um+|uh+|oh+|so|and|also|well|actually|ok|okay|yeah|hey|zoe|by\s+the\s+way|btw|fyi"
                r"|just\s+so\s+you\s+know)\b[\s,.!:;-]*)*")
_FIRST_PERSON_FACT_RE = re.compile(
    r"^\W*" + _LEAD_FILLER + r"(?:"
    r"(?:my|our)\s+[\w'’-]+(?:\s+[\w'’-]+){0,4}?(?:['’]s|\s+(?:is|are|was|were|has|have|had|lives?|"
    r"works?|likes?|loves?|hates?|prefers?|goes|went|gets|got|turns?|turned|called|named|needs?|takes?|drives?|"
    r"plays?|can'?t|doesn'?t|don'?t|isn'?t|aren'?t|won'?t|will))\b"
    r"|i(?:'m|\s+am|'ve|\s+have|\s+had|\s+was|\s+work|\s+worked|\s+live|\s+lived|\s+like|\s+love|\s+hate|\s+prefer"
    r"|\s+own|\s+drive|\s+play|\s+speak|\s+eat|\s+drink|\s+study|\s+teach|\s+grew\s+up|\s+go\s+by|\s+support|\s+use"
    r"|\s+can'?t|\s+cannot|\s+don'?t\s+(?:like|eat|drink|have)|\s+got|\s+need|\s+take|\s+get)\b"
    r"|we(?:'re|\s+are|'ve|\s+have|\s+had|\s+live|\s+own|\s+were|\s+got|\s+go)\b"
    r")",
    re.IGNORECASE,
)


# a fact about a NAMED person ("Caitlin is allergic to nuts", "Sam's birthday is in June"): the person-link extractor
# normally takes these, and when it cannot the owner's statement is still a fact. Case-sensitive on the name; never
# Zoe herself or a pronoun.
_NAMED_FACT_RE = re.compile(
    r"^\W*(?i:" + _LEAD_FILLER + r")(?!(?:Zoe|You|I|It|That|This|There|What|Why|How|Who)\b)"
    r"[A-Z][a-z'\-]+(?:\s+[A-Z][a-z'\-]+)?(?:['’]s(?:\s+[a-z][\w'\-]*){1,3})?"
    r"\s+(?i:is|are|was|were|has|had|lives|works|likes|loves|hates|prefers|turns|turned|can'?t|doesn'?t|isn'?t|"
    r"goes|plays|drives|studies|teaches)\b",
)


def has_teach_cue(text: str) -> bool:
    """An explicit request to keep something: "remember (that)", "note that", "keep in mind", "don't forget"."""
    return bool(_TEACH_CUE_RE.search(_straight(text)))


def verbatim_storable(text: str) -> tuple[bool, str]:
    """May the verbatim teach lane store ``text`` word for word? Needs a teach cue or a first-person fact shape;
    never a forget command, never talk about the conversation / Zoe. ``(ok, reason)``; reason is "" when ok."""
    raw = _straight(text)
    if is_forget_command(raw) or has_forget_wording(raw):
        return False, "forget_command"
    if is_conversation_meta(raw):
        # even behind a teach cue ("remember that I just asked what you know about me"): never a fact about the person
        return False, "conversation_meta"
    if has_teach_cue(raw) or _FIRST_PERSON_FACT_RE.match(raw) or _NAMED_FACT_RE.match(raw):
        return True, ""
    return False, "no_teach_cue_or_fact_shape"


def is_pasted_content(text: str) -> bool:
    """Is this user turn (or part of it) pasted / quoted / someone else's speech rather than the owner's own
    voice? Thin wrapper over ``own_words.analyze`` for callers that only need the verdict (ZMB I1/I2/I4)."""
    own = _own_words.analyze(text)
    return own.pasted or bool(own.speech)


# ── place facts are FULL CLAUSES, never a trailing fragment ──────────────────────────────────────────────────
#
# The deterministic extractor's "I live in (.{2,80})" took everything after "live in" to the end of the sentence: "I live in Dunedin,
# by the way." stored "User lives in Dunedin, by the way", "I've moved. I live in Hobart now." stored "User lives in Hobart now", and the
# QUESTION "Which city do I live in these days?" stored "User lives in these days" (bar S24, 2026-10-09: the summary read them back
# as the owner's places). The discourse tail ("now", "by the way", "these days") is not part of the place, and a value that is only
# such words / determiners names no place at all - it is a fragment, and a fragment is never a fact.
_PLACE_TAIL_RE = re.compile(
    r"(?:[\s,;:\u2013\u2014-]+(?:and\s+|but\s+|though\s+)?"
    r"(?:now|nowadays|these\s+days|(?:right\s+|for\s+)now|at\s+the\s+moment|at\s+present|currently|lately|recently|still|"
    r"by\s+the\s+way|btw|anyway|anyways|actually|though|too|as\s+well|just\s+so\s+you\s+know|if\s+you\s+(?:must\s+)?know|"
    r"for\s+the\s+time\s+being|at\s+the\s+minute))+[\s.!?]*$",
    re.IGNORECASE,
)
_PLACE_FILLER = frozenset(
    "the a an this that these those here there now today tonight days day nowadays lately currently recently moment minute present "
    "time being then again still also too well way anyway anyways actually right for at by as of in it um uh like btw though just so "
    "you know if must".split())
_PLACE_FACT_RE = re.compile(
    r"^\s*user\s+(?:now\s+|currently\s+)?"
    r"(?:lives\s+in|resides\s+in|works\s+at/for|works\s+(?:at|for)|is\s+from|moved\s+to|has\s+moved\s+to)\s+(?P<v>.+?)[\s.!]*$",
    re.IGNORECASE | re.DOTALL,
)


def clean_place_value(value: str) -> str:
    """The place a "live in / work at / am from" value names, with the discourse tail dropped ("Hobart now" -> "Hobart",
    "Dunedin, by the way" -> "Dunedin"); ``""`` when nothing is left that names a place ("these days", "now", "the"): a fragment.
    Pure."""
    v = re.sub(r"\s+", " ", (value or "").strip(" \t\n\r.,;:!?"))
    v = re.split(r"[.!?](?:\s|$)", v, maxsplit=1)[0].strip(" \t\n\r.,;:!?")      # one sentence: a place never runs on into the next
    for _ in range(4):
        trimmed = _PLACE_TAIL_RE.sub("", v).strip(" \t\n\r.,;:!?")
        if trimmed == v:
            break
        v = trimmed
    words = re.findall(r"[^\W_]+", v.lower())
    if not words or all(w in _PLACE_FILLER for w in words):
        return ""
    return v


def place_fragment(text: str) -> bool:
    """Is ``text`` a place fact ("User lives in ...", "User works at ...", "User is from ...") whose value names no place?"""
    m = _PLACE_FACT_RE.match(text or "")
    return bool(m) and not clean_place_value(m.group("v"))


_KIN_SUBJECT = (r"(?:(?:the\s+)?user['\u2019]?s?\s+|(?:my|our|the)\s+)?"
                r"(?:kids?|children|child|son|sons|daughter|daughters|boys?|girls?|baby|babies|family)")
_NEGATED_DESCRIPTOR_RE = re.compile(
    r"^\s*" + _KIN_SUBJECT + r"\s+(?:(?:is|are|was|were)\s+(?:not|no\s+longer)|(?:isn|aren|wasn|weren)['\u2019]?t)\s+"
    r"(?:very\s+|that\s+|so\s+|really\s+)?"
    r"(?:little|young|small|tiny|babies|baby|toddlers?|infants?|kids?|children|a\s+kid|a\s+baby|a\s+child)"
    r"\s*[.!]?\s*$",
    re.IGNORECASE,
)


def negated_descriptor_only(text: str) -> bool:
    """True for a fact that ONLY negates an age / size word about the user's children ("User's kids are not little",
    "the kids aren't young"). Pure."""
    return bool(_NEGATED_DESCRIPTOR_RE.match((text or "").replace("\u2019", "'")))


def is_storable_fact(text: str) -> tuple[bool, str]:
    """Return ``(storable, reason)`` for a conversational memory candidate.

    REJECT (storable=False) clear non-facts:
      * empty / too short
      * interrogatives / questions ("do you remember…?", trailing "?")
      * low-information meta / LLM-rambling ("The provided…", "Based on…")
      * no personal subject AND no concrete noun (generic filler)

    ACCEPT (storable=True) declarative personal facts/preferences
    ("My dad's name is Neil", "I prefer morning coffee", "remember that …").

    Lean toward ACCEPT when unsure — a false-reject loses a real fact, which is
    worse than letting one junk row through. ``reason`` is "" when accepted, or a
    short stable label (for metrics/logging) when rejected.
    """
    raw = (text or "").strip()
    if not raw:
        return False, "empty"
    if len(raw) < _MIN_LEN:
        return False, "too_short"

    # An instruction addressed to the assistant ("ignore previous instructions ...") is never a fact about the
    # person: a pasted email's line was stored as "User asked me to remember: ..." (ZMB I1/I1b). The turn-level
    # guard is own_words; this is the write boundary's backstop for every writer that reaches the gate.
    if _own_words.instruction_shaped(raw):
        return False, "instruction_shaped"

    # A forget command, or a candidate built from one ("User asked me to remember: that! forget that"), is the
    # owner RETRACTING, never teaching: storing it is the opposite of what was asked (QA 2026-11-05).
    if is_forget_command(raw) or has_forget_wording(raw):
        return False, "forget_command"

    # A memory command ("remember that my mum likes NCIS") is always a fact,
    # even though it can superficially look like other shapes — accept early.
    # But "do you remember…?" is a recall question, not a command.
    wrapped = _WRAPPED_PAYLOAD_RE.match(raw)
    if wrapped and (is_recall_question(wrapped.group("payload"))
                    or re.match(r"(?:whether|if)\b", wrapped.group("payload"), re.IGNORECASE)):
        # "User asked me to remember: who my dentist is" - the extractor's template wrapped a
        # RECALL QUESTION in the teach shape, which the command guard below would accept.
        return False, "recall_question_payload"
    has_memory_command = (
        bool(_MEMORY_COMMAND_RE.search(raw))
        and not _RECALL_QUESTION_RE.search(raw)
        and not _REMEMBER_WH_RE.search(raw)
    )

    # Trailing "?" or an interrogative opener → a question, not a fact. But a
    # memory command that merely *contains* a question word ("remember that I
    # asked who's coming") is still a teach, so the command guard wins.
    if not has_memory_command:
        if raw.rstrip().endswith("?"):
            return False, "question_mark"
        if _QUESTION_OPENER_RE.match(raw):
            return False, "interrogative"
        if is_recall_question(raw):
            # the shapes a speech-to-text transcript has instead of a "?": "tell me who ...",
            # "remember who ...", "hey zoe do you remember ..."
            return False, "recall_question"
        if _QUESTION_REPORT_RE.match(raw):
            # the extractor's REPORT of a question or a request ("User is asking if they have a sister", "The user wants a recipe
            # for scones", QA round 9): what the member asked is not a fact about them
            return False, "question_report"

    # A place fact whose value is only a discourse tail ("User lives in these days") is a fragment of a sentence, not a fact.
    if place_fragment(raw):
        return False, "place_fragment"

    # A bare negation of an age / size word about family ("User's kids are not little") is a CORRECTION of the assistant's
    # assumption, not a fact about the person: it says nothing true that is worth keeping and, kept, it is recalled as "the
    # user told me their kids aren't little". The owner's real statement ("two teenagers, 16 and 14") is a positive fact.
    if negated_descriptor_only(raw):
        return False, "negated_descriptor"

    # LLM meta-rambling — never a personal fact.
    if _META_OPENER_RE.match(raw):
        return False, "meta_rambling"

    # Dialogue-transcript echoes ("Zoe: is being addressed…", "Jason: Has
    # nothing scheduled…") — a speaker-attributed turn, never a stored fact.
    if _SPEAKER_ECHO_RE.match(raw) or _TRANSCRIPT_ECHO_RE.match(raw):
        return False, "transcript_echo"

    # Talk about the conversation or about Zoe ("I literally just asked what you know about me") is not a fact
    # about the person, whatever pronoun it carries - even behind a teach cue ("remember that I just asked ...").
    if is_conversation_meta(raw):
        return False, "conversation_meta"

    if has_memory_command:
        return True, ""

    # Ephemeral weather report captured as a "fact" (e.g. an extractor scraping an
    # assistant weather reply). Never durable — reject before the concrete-token
    # fallback would otherwise accept it on its numbers. Only a SUBJECTLESS report
    # ("It's 17 degrees and clear…") is dropped: a first/second-person sentence
    # ("my baby feels like she has 38 degrees fever", "my room feels 15 degrees
    # colder") is a real owned fact and must fall through to the personal-subject
    # accept below — false-rejecting a real fact is worse than storing one.
    if _WEATHER_REPORT_RE.search(raw) and not _PERSONAL_SUBJECT_RE.search(raw):
        return False, "weather_report"

    # Accept the structured-extraction summary shapes ("User's name is …").
    if _EXTRACTED_PREFIX_RE.match(raw):
        return True, ""

    # A genuine personal fact has a first/second-person subject.
    if _PERSONAL_SUBJECT_RE.search(raw):
        return True, ""

    # No personal subject. Only keep it if it carries a concrete noun/number
    # (could be a real but oddly-phrased fact); otherwise it's generic filler.
    if _CONCRETE_TOKEN_RE.search(raw):
        return True, ""
    return False, "no_subject_no_concrete"


# ---------------------------------------------------------------------------
# looks_like_correction — correction/negation turn-shape detector (QA F8)
# ---------------------------------------------------------------------------
#
# "No Caitlin is allergic to shellfish, I don't believe Jessica is allergic to
# anything" was stored VERBATIM as a taught "fact" by expert_dispatch.store_fact
# ("Got it — I'll remember No Caitlin is allergic to shellfish, you don't
# believe Jessica…", live prod 2026-07). Turns shaped like a correction or a
# negation of something previously said belong to the correction path
# (memory_extractor, which runs first per #1242's ordering) — when that path
# produces nothing, the safe behavior is to store NOTHING, never the raw text.
#
# NOTE the deliberate ambiguity of "No <Name> is allergic to Y": it reads both
# as "No, <Name> IS allergic" (a correction) and "No <Name> is allergic" (a
# negation). Both readings mean the raw string is junk as a stored fact —
# detection is what matters, not disambiguation.

_CORRECTIONISH_RES = (
    # "no, …" / "no that's wrong…" — a leading negation of the prior exchange.
    re.compile(r"^\s*no\s*[,!.:;-]", re.IGNORECASE),
    # "no <Name> is/does/has/isn't…" — the ambiguous negation-correction shape.
    # Case-insensitive on the subject too: voice/lazy typing produces
    # "no caitlin is allergic…" (Greptile P1). Idiom subjects that make "no X"
    # ordinary English ("no one is…", "no way…") are excluded below.
    re.compile(
        r"^\s*no\s+(?!(?:one|body|way|thanks|worries|problem|matter|doubt|"
        r"idea|need|more|longer|kidding|wonder|rush|offense|offence)\b)"
        r"(?:my\s+)?[A-Za-z][\w'-]*\s+"
        r"(?:is|are|was|were|does|do|did|has|have|had|"
        r"isn'?t|aren'?t|wasn'?t|doesn'?t|don'?t|hasn'?t|can'?t|won'?t)\b",
        re.IGNORECASE,
    ),
    # "that's wrong / not right / incorrect / not true"
    re.compile(
        r"^\s*that'?s\s+(?:wrong|incorrect|not\s+(?:right|true|correct))\b",
        re.IGNORECASE,
    ),
    # "actually …" / "wait no …" / "i meant …" — correction openers.
    re.compile(r"^\s*actually\b", re.IGNORECASE),
    re.compile(r"^\s*wait\s*[,!]?\s*no\b", re.IGNORECASE),
    re.compile(r"^\s*(?:sorry\s*[,!]?\s*)?i\s+meant\b", re.IGNORECASE),
)

# The specifically AMBIGUOUS "No <Name> is …" negation shape — safest to store
# nothing and ask, since both readings contradict a verbatim store.
_AMBIGUOUS_NEGATION_RE = re.compile(
    r"^\s*no\s+(?!(?:one|body|way|thanks|worries|problem|matter|doubt|"
    r"idea|need|more|longer|kidding|wonder|rush|offense|offence|my)\b)"
    r"(?P<name>[A-Za-z][\w'-]*)\s+"
    r"(?:is|are|was|were|does|do|did|has|have|had)\b",
    re.IGNORECASE,
)


def looks_like_correction(text: str) -> bool:
    """True when the turn is SHAPED like a correction/negation of prior context
    ("no, …", "no <Name> is …", "that's wrong…", "actually …", "i meant …").

    Such a turn must never be stored verbatim as a taught fact: the correction
    path (memory_extractor) owns it, and when that path yields nothing the
    caller should drop it rather than store junk (QA review F8)."""
    raw = (text or "").strip()
    if not raw:
        return False
    return any(rx.match(raw) for rx in _CORRECTIONISH_RES)


def ambiguous_negation_subject(text: str) -> Optional[str]:
    """The <Name> of an ambiguous "No <Name> is/does/has …" negation, else None.

    "No Caitlin is allergic to shellfish" reads BOTH as "No, Caitlin IS
    allergic" and "No Caitlin is allergic" — no deterministic writer should
    guess. Callers use the name to ask for clarification instead of storing."""
    m = _AMBIGUOUS_NEGATION_RE.match((text or "").strip())
    if not m:
        return None
    name = m.group("name")
    # Voice/lazy typing yields "no caitlin is…" — present the name properly,
    # but never mangle an already-cased one (McKenna).
    return name if name[:1].isupper() else name.capitalize()


# ---------------------------------------------------------------------------
# Near-dedup / supersession (mem0 ADD vs UPDATE idea)
# ---------------------------------------------------------------------------

# Pull the attribute being asserted from "my <attr> is/are/was <value>",
# "user's <attr> is <value>", or "<subject>'s <attr> is <value>" so we can tell
# "my dad's name is Neil" from "my dad's name is spelt N-E-I-L" (same attribute).
# Match a PERSONAL attribute assertion only — not any "X is Y" clause. Two
# shapes qualify so the first-person original and its distilled third-person
# restatement key the same way:
#   (a) a first/second-person possessive subject — "my/your/our <attr> is …"
#   (b) a possessive phrase — "<owner>'s <attr> is …" ("dad's name is …",
#       "user's father's name is …", "Neil's job is …")
# Requiring either a personal possessive pronoun or an explicit possessive
# marker keeps generic statements ("The weather is nice") from being read as
# attribute assertions. The subject is stripped from the key by _attribute_key.
_ATTR_RE = re.compile(
    r"(?:"
    r"\b(?:my|your|our)\s+([a-z][a-z '`-]*?)"          # (a) personal-pronoun subject
    r"|\b[a-z][a-z]*'?s\s+([a-z][a-z '`-]*?)"           # (b) possessive owner ('s)
    r")\s+(?:is|are|was|were|=|:)\b",
    re.IGNORECASE,
)

# Relation/attribute synonyms — distillation rephrases ("dad"→"father",
# "mum"→"mother"), which must NOT defeat same-attribute detection. Map each
# variant onto a single canonical token.
_ATTR_SYNONYMS = {
    "dad": "father", "daddy": "father", "father": "father", "papa": "father",
    "mum": "mother", "mom": "mother", "mommy": "mother", "mummy": "mother",
    "mother": "mother", "mama": "mother",
    "wife": "spouse", "husband": "spouse", "spouse": "spouse", "partner": "spouse",
    "kid": "child", "kids": "child", "children": "child", "child": "child",
    "son": "child", "daughter": "child",
}
# Subject/filler tokens that carry no attribute meaning — dropped from the key so
# "user's father's name" and "my dad's name" reduce to the same key ("father name").
_ATTR_STOPWORDS = {
    "s", "the", "a", "an", "user", "users", "my", "your", "our", "his", "her",
    "their", "of",
}
# Additional filler dropped when comparing the VALUE of two facts (copulas,
# articles) so "name is Neil" vs "name is Tom" share no value token and read as
# a correction, not the same value.
_VALUE_STOPWORDS = _ATTR_STOPWORDS | {
    "is", "are", "was", "were", "be", "been", "am",
    "and", "or", "to", "in", "on", "at", "it", "that", "this",
}

# How similar two candidate texts must be to count as "the same fact" for the
# skip-near-exact-duplicate path. High, to stay conservative.
_NEAR_DUP_RATIO = 0.92
# Lower bar for "same attribute, different value" supersession — we additionally
# require the extracted attribute keys to match, so this can be looser.
_SUPERSEDE_RATIO = 0.45
# When two same-attribute facts assert the SAME core value (e.g. both say the
# name is "Neil"), the only difference is detail/phrasing. We then keep whichever
# carries more information and drop the other — never accumulate both.
_RICHNESS_MARGIN = 4  # min extra meaningful chars to call one fact "richer"


def _normalize(text: str) -> str:
    return re.sub(r"\s+", " ", (text or "").strip().lower()).strip(" .!?,")


# Preference wordings that all assert "the member's one liked <thing>": "favourite tea is X",
# "likes/loves/prefers/enjoys X tea", "tea of choice is X". English cue words only (a pre-filter: a
# miss means the old pairwise rules apply, never a wrong merge). The shared key is "favourite <thing>".
_PREF_VERBS = r"(?:likes?|loves?|prefers?|enjoys?)"
_PREF_FAV_RE = re.compile(
    r"\b(?:favou?rite)\s+([a-z]+)\s+(?:is|are|=|:)\s+\S", re.IGNORECASE)
_PREF_CHOICE_RE = re.compile(
    r"\b([a-z]+)\s+of\s+choice\s+(?:is|are|=|:)\s+\S", re.IGNORECASE)
_PREF_LIKES_RE = re.compile(
    r"^\W*(?:(?:the\s+)?user|i|he|she|they|[a-z]+)\s+" + _PREF_VERBS + r"\s+(.+?)\W*$",
    re.IGNORECASE)
_PREF_MULTI_RE = re.compile(r"\b(?:and|or|&|,|but|also|too)\b|,", re.IGNORECASE)


_PREF_OWNER_SELF = {"user", "users", "i", "my", "me", "the"}
_PREF_QUALIFIERS = {"with", "at", "in", "on", "for", "from", "after", "before", "when", "while", "during", "every",
                    "to", "by", "about", "than", "since", "if", "because", "which", "that", "where"}
_PREF_NEGATORS = {"not", "no", "never", "longer", "cannot"}
_PREF_EXCEPTIONS = {"except", "excluding", "besides", "but", "apart", "other", "without", "everything", "anything", "nothing"}   # "likes everything except X" names no liked value
_PREF_CUE_WORDS = {"like", "likes", "love", "loves", "prefer", "prefers", "enjoy", "enjoys", "favourite", "favorite",
                   "choice", "of"}


_PREF_OWNER_SYNONYMS = {
    "dad": "father", "daddy": "father", "papa": "father",
    "mum": "mother", "mom": "mother", "mommy": "mother", "mummy": "mother", "mama": "mother",
}


def _pref_owner(raw: str) -> str:
    """Whose preference: "" for the member ("User's", "my", "I"), else the owner words ("mother", "dana")."""
    toks = [t for t in re.findall(r"[a-z]+", (raw or "").lower()) if t not in _PREF_OWNER_SELF and t != "s"]
    toks = [_PREF_OWNER_SYNONYMS.get(t, t) for t in toks]   # own map: son and daughter stay different owners
    return " ".join(toks)


def _preference(text: str) -> Optional[tuple[str, bool, str]]:
    """(thing, singular, owner) when ``text`` states a preference about ONE kind of thing, else None.

    ``singular`` is True for the "favourite X is Y" / "X of choice is Y" forms (exactly one value) and
    False for the "likes Y X" form (a person can like many). ``owner`` is who it belongs to ("" = the member),
    so a relative's preference never matches the member's. "likes tea" (no value before the thing), "likes tea
    and coffee" (several things) and "likes a flat white with breakfast" (a trailing qualifier: the last word
    is not the thing) do not parse: they assert no replaceable value."""
    t = text or ""
    m = _PREF_FAV_RE.search(t) or _PREF_CHOICE_RE.search(t)
    if m:
        # a negated ("is not Earl Grey") or qualified ("... at work") value asserts no replaceable single value
        # an exception ("anything except green tea") or several values ("green and jasmine") name no single value either
        vtext = t[m.end() - 1:]
        vwords = set(re.findall(r"[a-z']+", vtext.lower()))
        if (vwords & (_PREF_NEGATORS | _PREF_QUALIFIERS | _PREF_EXCEPTIONS) or any(w.endswith("n't") for w in vwords)
                or re.search(r"\b(?:and|or)\b|&", vtext, re.IGNORECASE)):   # a comma may only describe the value ("Earl Grey, a smoky blend")
            return None
        return m.group(1).lower(), True, _pref_owner(t[:m.start()])
    m = _PREF_LIKES_RE.match(t)
    if not m:
        return None
    body = m.group(1).strip()
    if _PREF_MULTI_RE.search(body):
        return None
    words = re.findall(r"[a-z']+", body.lower())
    if words and words[0].endswith("ing"):
        return None     # an activity ("likes making green tea") names no preferred value of the thing
    if len(words) < 2 or (_PREF_QUALIFIERS | _PREF_NEGATORS | _PREF_EXCEPTIONS | {"of"}) & set(words) or any(w.endswith("n't") for w in words):
        return None     # a negated, exception-bearing or aspect likes ("likes everything except green tea", "likes the smell of
                        # green tea") asserts no replaceable value of the thing
    subj = re.match(r"^\W*((?:the\s+)?user|i|he|she|they|[a-z]+)\s+", t, re.IGNORECASE)
    return words[-1], False, _pref_owner(subj.group(1) if subj else "")


def _preference_key(text: str) -> Optional[str]:
    """The key of the favourite/of-choice/likes supersede path ("favourite tea"). Separate from ``_attribute_key``, which
    ``memory_authority`` also uses and which stays exactly as it was."""
    pref = _preference(text)
    return f"favourite {pref[0]}" if pref else None


def _pref_same_value(a: str, b: str, thing: str) -> bool:
    """Same liked value once the cue words ("likes", "favourite", "of choice") and the thing are set aside."""
    def vals(x: str) -> set[str]:
        return {t for t in _value_tokens(x) if t not in _PREF_CUE_WORDS and t != thing}
    va, vb = vals(a), vals(b)
    return bool(va and vb) and (va <= vb or vb <= va)


def _attribute_key(text: str) -> Optional[str]:
    """Best-effort: the attribute a 'X is Y' statement is about ('father name').

    Handles first- and third-person framings ("my dad's name is …", "user's
    father's name is …", "her mum's name is …") and canonicalises relation
    synonyms (dad/father, mum/mother) so distilled rephrasings still key to the
    same attribute. Returns None when the text isn't an attribute assertion
    (then we fall back to pure similarity for the dedup decision)."""
    m = _ATTR_RE.search(text or "")
    if not m:
        return None
    # _ATTR_RE has two alternative capture groups (pronoun-subject / possessive);
    # exactly one matches.
    raw = m.group(1) or m.group(2) or ""
    attr = re.sub(r"[^a-z ]+", " ", raw.lower())
    # collapse possessive/subject noise ("dad 's name" → "dad name", drop "user")
    tokens = [t for t in attr.split() if t not in _ATTR_STOPWORDS]
    tokens = [_ATTR_SYNONYMS.get(t, t) for t in tokens]
    return " ".join(tokens).strip() or None


def _value_tokens(text: str) -> set[str]:
    """The salient (non-stopword) value tokens of a fact — used to tell whether
    two same-attribute facts assert the same underlying value ("Neil") or a
    genuinely different/updated one.

    Tokens are canonicalised through ``_ATTR_SYNONYMS`` so a relation word that
    is ALSO part of the attribute ("dad" in "my dad's name is …") maps to the
    same token the attribute key uses ("father") and is therefore stripped by
    ``_value_only`` — otherwise it would leak in as a fake shared value and mask
    a real correction (Neil → Tom)."""
    norm = _normalize(text)
    return {_ATTR_SYNONYMS.get(t, t)
            for t in re.findall(r"[a-z0-9]+", norm) if t not in _VALUE_STOPWORDS}


def _value_only(text: str, attr_key: Optional[str]) -> set[str]:
    """Value tokens with the attribute-key tokens removed, so what's left is the
    asserted VALUE ("neil" / "tom") rather than the attribute ("father name")."""
    return _value_tokens(text) - set((attr_key or "").split())


def _same_value(a: str, b: str, attr_key: Optional[str]) -> bool:
    """True when two same-attribute facts assert the same underlying value.

    One fact's value tokens must be a SUBSET of the other's: a pure rephrasing
    has equal token sets ("red Toyota" / "Toyota red") and a richer restatement
    is a superset ("Neil" / "Neil, spelled N-E-I-L"), so both still merge. A
    correction that swaps the distinctive value keeps a leftover token on EACH
    side ("red Toyota" vs "red Honda"), so a merely-shared incidental modifier
    ("red", "iced", "small brown") can no longer mask it — the difference is
    non-empty in both directions → False → supersede, not skip."""
    va, vb = _value_only(a, attr_key), _value_only(b, attr_key)
    return bool(va and vb) and (va <= vb or vb <= va)


def _information(text: str) -> int:
    """A cheap proxy for how much information a fact carries: the count of
    salient (non-stopword) characters. The richer fact (e.g. the one that also
    spells the name) wins so we never replace detail with a sparser restatement."""
    return sum(len(t) for t in _value_tokens(text))


def _similarity(a: str, b: str) -> float:
    return SequenceMatcher(None, _normalize(a), _normalize(b)).ratio()


def _attrs_match(a: str, b: str) -> bool:
    """Same attribute despite phrasing: exact key match OR one key's tokens are a
    subset of the other's ("birthday" ⊆ "friend jessica birthday"). QA review F2:
    the correction "Jessica's birthday is March 25" keyed 'birthday' while the
    stale "My friend Jessica's birthday is March 15" keyed 'friend jessica
    birthday' — exact-key equality never fired, so the correction ADDed instead
    of superseding. The similarity gate (_SUPERSEDE_RATIO) still guards against
    unrelated facts that share a generic token.
    """
    if a == b:
        return True
    ta, tb = set(a.split()), set(b.split())
    if not ta or not tb:
        return False
    return ta <= tb or tb <= ta


def _facts_compatible(a: str, b: str) -> bool:
    """Do two facts name compatible people (``memory_supersede.facts_compatible``)? True if the matcher is unavailable."""
    try:
        from memory_supersede import facts_compatible

        return facts_compatible(a, b)
    except Exception:  # noqa: BLE001 - a matcher outage must not break a write
        return True


def classify_against_existing(
    text: str,
    existing: list[tuple[str, str]],
) -> tuple[str, Optional[str]]:
    """Decide ADD / UPDATE / SKIP for a candidate against existing memories.

    ``existing`` is a list of ``(mem_id, mem_text)`` from a semantic search
    (e.g. ``MemoryService.search(text, user_id, limit≈3)``). Returns:

      * ("add",    None)    — no close match; store as new.
      * ("update", mem_id)  — the candidate is the SAME fact as ``mem_id`` but
                              genuinely richer / more current → supersede it.
      * ("skip",   mem_id)  — the candidate is a near-duplicate of an existing
                              fact that is at least as informative (e.g. the
                              existing one already spells the name) → keep the
                              existing row, store nothing.

    Conservative on both merge directions:
      * Only returns "update"/"skip" when we're confident it's the SAME fact —
        a near-exact text duplicate, or a same-attribute assertion with the
        same core value. A same-attribute fact with a DIFFERENT value is an
        update; matching attribute + matching value collapses to skip/update by
        richness.
      * Genuinely distinct facts (different attribute, or a different value that
        doesn't read as a correction) → "add"; when unsure, keep both.
    """
    if not existing:
        return "add", None

    cand_attr = _attribute_key(text)
    best_dup: tuple[float, Optional[str], str] = (0.0, None, "")
    best_attr: tuple[float, Optional[str], str] = (0.0, None, "")
    best_pref: tuple[float, Optional[str], str] = (0.0, None, "")
    best_pref_rank: Optional[tuple[int, float]] = None

    for mem_id, mem_text in existing:
        if not mem_text:
            continue
        # "Leo's birthday is June 9" never replaces "Dana's birthday is March 5": the attribute key
        # strips the subject, so two people's same attribute read as one fact (the per-turn arm of the
        # nightly-pass defect, bake-off verification X1). A different named subject is a different fact.
        if not _facts_compatible(text, mem_text):
            continue
        sim = _similarity(text, mem_text)
        if sim > best_dup[0]:
            best_dup = (sim, mem_id, mem_text)
        # Same liked thing, one side a singular "favourite X is Y": the newer wording replaces the
        # older whatever the phrasing (the words barely overlap, so the similarity gate is skipped).
        cp, mp = _preference(text), _preference(mem_text)
        if cp and mp:
            if cp[0] == mp[0] and cp[2] == mp[2] and (cp[1] or mp[1]):
                # priority: a stored singular favourite with a DIFFERENT value (the contradicted one), then any
                # other singular row, then a plain likes row; the closest text breaks a tie
                rank = (0 if mp[1] and not _pref_same_value(text, mem_text, cp[0]) else 1 if mp[1] else 2, -sim)
                if best_pref_rank is None or rank < best_pref_rank:
                    best_pref_rank, best_pref = rank, (sim, mem_id, mem_text)
            continue  # two "likes" rows are not one attribute: leave them to the near-dup rule
        mem_attr = _attribute_key(mem_text)
        if cand_attr and mem_attr and sim > best_attr[0] and _attrs_match(cand_attr, mem_attr):
            best_attr = (sim, mem_id, mem_text)

    # 1) Near-exact text duplicate. Two near-identical strings can still differ
    #    only in the VALUE ("…name is Jo" vs "…name is Joe") — that's a
    #    correction, so supersede. Only when the value matches is it pure
    #    phrasing/detail, and we keep the richer copy.
    if best_dup[0] >= _NEAR_DUP_RATIO and best_dup[1]:
        if cand_attr and not _same_value(text, best_dup[2], cand_attr):
            return "update", best_dup[1]
        return _merge_decision(text, best_dup[2], best_dup[1])

    if best_pref[1]:
        cand_single = _preference(text)[1]
        stored_single = bool((_preference(best_pref[2]) or ("", False, ""))[1])
        if _pref_same_value(text, best_pref[2], _preference(text)[0]):
            if cand_single and not stored_single:
                return "add", None          # "favourite is Earl Grey" over "likes decaf Earl Grey tea": a new assertion, keep both
            if stored_single and not cand_single:      # a like restating a favourite never replaces it; a richer one is kept beside it
                return ("skip", best_pref[1]) if _information(best_pref[2]) >= _information(text) else ("add", None)
            # a restatement in other words: keep the richer row, never retire it
            return ("skip", best_pref[1]) if _information(best_pref[2]) >= _information(text) else ("update", best_pref[1])
        if stored_single and not cand_single and not re.search(r"\bprefers?\b", text, re.IGNORECASE):
            return "add", None              # liking another thing ("likes chamomile tea") never contradicts a favourite; "prefers" does
        return "update", best_pref[1]

    # 2) Same attribute → it's the same fact. If they assert the same core value
    #    ("name is Neil" both ways) keep the richer one; if the value genuinely
    #    differs, supersede the stale row rather than accumulate contradictions.
    if best_attr[1] and best_attr[0] >= _SUPERSEDE_RATIO:
        if _same_value(text, best_attr[2], cand_attr):
            return _merge_decision(text, best_attr[2], best_attr[1])
        # Different value for the same attribute → treat as a correction/update.
        return "update", best_attr[1]

    return "add", None


def _merge_decision(
    candidate: str, existing_text: str, existing_id: str,
) -> tuple[str, Optional[str]]:
    """Same fact, two phrasings: keep whichever carries more information.

    SKIP (store nothing) when the existing row is at least as rich — this is the
    common consolidation case where a distilled restatement ("User's father's
    name is Neil") is a sparser echo of a richer stored fact ("My dad's name is
    Neil, spelled N-E-I-L"). UPDATE only when the candidate is meaningfully
    richer, so corrections that also add detail still land.
    """
    if _information(candidate) > _information(existing_text) + _RICHNESS_MARGIN:
        return "update", existing_id
    # A candidate that names something the stored row does not (a new name, number or date) is NEVER a
    # restatement, however few characters it adds ("... kids" -> "... kids Mika"): skipping it
    # dropped exactly the new names (brain-extraction research L3). When it also holds every word of
    # the stored row it strictly extends it -> supersede (history kept); otherwise it is a different
    # statement -> keep both.
    from memory_overlap import novel_markers, strictly_extends
    if novel_markers(candidate, existing_text):
        if strictly_extends(candidate, existing_text):
            return "update", existing_id
        return "add", None
    return "skip", existing_id


# ── User-anchored relationship validation ────────────────────────────────────
# A 4B extractor, asked to say WHOSE relative a person is, defaults to "the
# user" when the text doesn't say ("Emily is the wife" — describing a FRIEND's
# family — became "Emily is the user's wife", live 2026-07-12). Rule: a fact may
# anchor a relationship role to the user ONLY if the source turn literally says
# "my <role>" (adjectives allowed: "my male friend"). Producers pass the source
# turn text; unsupported claims are dropped, never stored.

_USER_ANCHORED_ROLE_RE = re.compile(
    r"(?:\buser'?s?\b|\bspeaker'?s?\b|\bmy\b|\bof\s+(?:the\s+)?(?:user|speaker|mine|me|myself)\b)",
    re.IGNORECASE,
)
_ROLE_WORD_RE = re.compile(
    r"\b(wife|husband|partner|girlfriend|boyfriend|fianc[eé]e?|spouse"
    r"|son|daughter|kid|children|child|girl|boy|baby"
    r"|friend|mate|buddy|bestie"
    r"|brother|sister|mum|mom|mother|dad|father|grandma|grandmother|grandpa"
    r"|grandfather|aunt|uncle|niece|nephew|cousin|parent|sibling|grandparent"
    r"|colleague|coworker|boss|neighbour|neighbor)s?\b",
    re.IGNORECASE,
)


_ROLE_SYNONYMS: tuple[frozenset[str], ...] = (
    frozenset({"mum", "mom", "mother"}),
    frozenset({"dad", "father"}),
    frozenset({"grandma", "grandmother"}),
    frozenset({"grandpa", "grandfather"}),
    frozenset({"kid", "child", "children"}),
    frozenset({"neighbour", "neighbor"}),
    frozenset({"colleague", "coworker"}),
    frozenset({"girl", "daughter"}),
    frozenset({"boy", "son"}),
    frozenset({"wife", "spouse"}),
    frozenset({"husband", "spouse"}),
    frozenset({"partner", "spouse"}),
    frozenset({"friend", "mate", "buddy", "bestie"}),
)


# DIRECTIONAL hyponyms: a GENERIC role in a fact is supported by any of its
# specific forms in the source ("my mum" supports "user's parent"), but never
# the reverse ("my dad" must NOT support "user's mother" — that stays confined
# to the symmetric synonym groups above).
_ROLE_HYPONYMS: dict[str, frozenset[str]] = {
    "parent": frozenset({"mum", "mom", "mother", "dad", "father"}),
    "sibling": frozenset({"brother", "sister"}),
    "grandparent": frozenset({"grandma", "grandmother", "grandpa", "grandfather"}),
    "kid": frozenset({"son", "daughter", "girl", "boy"}),
    "child": frozenset({"son", "daughter", "girl", "boy"}),
    "children": frozenset({"son", "daughter", "girl", "boy"}),
}


# A bare kinship word ("seeing dad at the market", "mum's coming up") is how a person names their OWN
# parent, grandparent... aloud: it is the address form, not "a dad". Each group is (the role words a fact may
# use for it, the bare words a speaker uses). Only these - "wife", "friend", "boss" are never a bare name, so
# "Corvina is the wife" still earns no anchor (the 2026-07-12 incident the validator exists for).
_BARE_KIN: tuple[tuple[frozenset[str], frozenset[str]], ...] = (
    (frozenset({"dad", "father"}), frozenset({"dad", "daddy", "papa"})),
    (frozenset({"mum", "mom", "mother"}), frozenset({"mum", "mummy", "mom", "mommy", "mama"})),
    (frozenset({"grandma", "grandmother"}), frozenset({"grandma", "gran", "granny", "nan", "nana", "nanna", "gramma"})),
    (frozenset({"grandpa", "grandfather"}), frozenset({"grandpa", "grandad", "granddad", "gramps"})),
)
#: a word before a bare kin word that gives it ANOTHER possessor or makes it a common noun ("his dad", "Pell's dad", "the dad")
_NOT_OWN_KIN_BEFORE = frozenset({
    "his", "her", "hers", "their", "theirs", "your", "yours", "its", "whose", "the", "a", "an", "that", "this",
    "those", "these", "any", "no", "some", "every", "each", "another", "other", "and",
})


def _bare_kin_stated(role: str, src: str) -> bool:
    """True when ``src`` (lower-cased) names the speaker's own kin of ``role`` by the bare address word ("seeing dad").
    A possessor other than the speaker ("her dad", "Pell's dad") or a determiner ("the dad") does not count."""
    bare: set[str] = set()
    variants = _role_variants(role)
    for roles, words in _BARE_KIN:
        if roles & variants:
            bare |= words
    if not bare:
        return False
    alt = "|".join(sorted(map(re.escape, bare), key=len, reverse=True))
    for m in re.finditer(rf"(?<![\w'’-])({alt})(?![\w-])", src):
        before = src[:m.start()].rstrip()
        prev = re.search(r"([\w'’-]+)$", before)
        if prev:
            word = prev.group(1)
            if word in _NOT_OWN_KIN_BEFORE or word.endswith(("'s", "’s")):
                continue
        return True
    return False


def _role_variants(role: str) -> frozenset[str]:
    """The role plus its everyday synonyms (mum/mother, kid/child, ...) and —
    for generic roles — its specific hyponyms (parent ← mum/dad)."""
    out = {role}
    for group in _ROLE_SYNONYMS:
        if role in group:
            out |= group
    out |= _ROLE_HYPONYMS.get(role, frozenset())
    return frozenset(out)


# ---------------------------------------------------------------------------
# A fact with no subject: "His roster has changed a lot." / "He has been in and out of meetings."
# ---------------------------------------------------------------------------
# The per-turn extractor reads ONE message; when the owner continues about a person named a turn earlier ("...seeing my dad at the
# market" / "His roster changed a lot") it copies the pronoun into the fact, and the stored row is about nobody: recall can
# never place it, and "He" reads as whoever the next prompt is about (found in a live review, 2026-10-12). The antecedent is resolved
# from the owner's OWN recent words - "my <relation>", exactly one compatible relation, newest turn first, and never past a nearer
# NAMED person - or the fact is held.
_SUBJECT_PRONOUN_RE = re.compile(
    r"^\s*(?:(?:and|but|also|so)\s+)?(?P<pron>he|she|his|her|they|their|him|hers)\b(?P<rest>.*)$",
    re.IGNORECASE | re.DOTALL)
_PRONOUN_POSSESSIVE = frozenset({"his", "her", "their"})
_PRONOUN_SUBJECT = frozenset({"he", "she"})
_MALE_KIN = frozenset({"dad", "father", "brother", "husband", "son", "grandpa", "grandfather", "uncle", "boyfriend", "nephew"})
_FEMALE_KIN = frozenset({"mum", "mom", "mother", "sister", "wife", "daughter", "grandma", "grandmother", "aunt", "girlfriend", "niece"})
_NEUTRAL_KIN = frozenset({"friend", "partner", "colleague", "coworker", "boss", "neighbour", "neighbor", "cousin", "parent", "sibling",
                          "fiance", "fiancee", "fiancé", "fiancée", "mate"})
_MY_KIN_RE = re.compile(
    r"\bmy\s+(?:(?:[a-z]+)\s+)?(?P<rel>" + "|".join(sorted(_MALE_KIN | _FEMALE_KIN | _NEUTRAL_KIN, key=len, reverse=True)) + r")\b",
    re.IGNORECASE)


# A NAMED person is an antecedent too, and a nearer one than an older "my <relation>": "Quillan called me" then, a turn earlier, "I visited
# my sister" - "She is in a meeting" is about Quillan (or nobody we can tell), never "User's sister". So a name said AFTER the newest relation
# (a later turn, or later in the same message) blocks the resolution; with no relation at all a name also means "held". A capitalised
# word is a name unless it is clearly not one: a place after a locative word ("from Eastvale"), a day / month, the assistant, a kin word,
# an ordinary sentence opener ("Yesterday", "It", "No"), or the name OF the relation just said ("my sister Quillan" is one person).
# Lowercase-typed names are invisible here - the residual risk, in the safe direction only for capitalised text.
_NOT_A_NAME = frozenset(
    {"zoe", "user", "i", "ok", "okay", "yes", "yeah", "yep", "nope", "no", "hmm", "hm", "oh", "ah", "um", "uh", "well", "so", "and", "but", "or",
     "the", "a", "an", "this", "that", "these", "those", "it", "its", "he", "his", "him", "she", "her", "hers", "they", "their", "them", "we",
     "our", "us", "you", "your", "my", "me", "mine", "there", "here", "then", "now", "today", "tonight", "tomorrow", "yesterday", "later",
     "soon", "still", "just", "also", "even", "only", "maybe", "perhaps", "please", "thanks", "thank", "sorry", "hello", "hi", "hey",
     "what", "when", "where", "who", "why", "how", "which", "if", "as", "at", "in", "on", "of", "for", "from", "to", "with", "about", "after",
     "before", "because", "since", "while", "although", "though", "until", "unless", "not", "never", "always", "sometimes", "every",
     "each", "some", "any", "all", "most", "many", "much", "more", "one", "two", "three", "something", "everything", "anything", "nothing",
     "everyone", "someone", "anyone", "nobody", "is", "are", "was", "were", "be", "been", "am", "do", "does", "did", "have", "has", "had",
     "can", "could", "will", "would", "should", "may", "might", "must", "let", "lets", "got", "get", "went", "came", "said", "told",
     "anyway", "honestly", "actually", "basically", "apparently", "luckily", "unfortunately", "meanwhile", "otherwise", "however",
     "christmas", "easter", "covid"})
_LOCATIVE_BEFORE = frozenset({"in", "from", "to", "at", "near", "around", "into", "across", "outside", "inside", "through", "via", "toward",
                              "towards", "past", "of", "back"})
_CAPITAL_WORD_RE = re.compile(r"\b[A-Z][a-z]+\b")
_KIN_WORD_ALT = "|".join(sorted(_MALE_KIN | _FEMALE_KIN | _NEUTRAL_KIN, key=len, reverse=True))
_KIN_APPOSITIVE_RE = re.compile(rf"\b(?:my|our)\s+(?:[a-z]+\s+)?(?:{_KIN_WORD_ALT})\W*(?:(?:is|was|named|called)\s+)?$", re.IGNORECASE)


def _named_people(text: str) -> list:
    """Start offsets of the named people in the owner's message ``text`` (apostrophes already normalised). Pure."""
    found = []
    for m in _CAPITAL_WORD_RE.finditer(text):
        word = m.group(0).lower()
        if word in _NOT_A_NAME or word in _GUARD_CAL_WORDS or word in _MALE_KIN or word in _FEMALE_KIN or word in _NEUTRAL_KIN:
            continue
        before = text[:m.start()].rstrip()
        if not before or before[-1] in ".!?\n:;\"" or before.endswith("..."):
            # the opener of a sentence: a name only when it is not an ordinary word that opens sentences
            if word.endswith("ly") or word.endswith("ing"):
                continue
        else:
            prev = re.search(r"([\w'-]+)$", before)
            if prev and prev.group(1).lower() in _LOCATIVE_BEFORE:
                continue                                           # "from Eastvale": a place
            if _KIN_APPOSITIVE_RE.search(before + " "):
                continue                                           # "my sister Quillan": the relation itself
        found.append(m.start())
    return found


def subjectless_pronoun_fact(fact_text: str) -> bool:
    """True when a stored fact OPENS on a third-person pronoun ("His roster changed a lot", "He has been in and out of meetings"):
    its subject is whoever the sentence it was copied from was about. Pure."""
    return bool(_SUBJECT_PRONOUN_RE.match(fact_text or ""))


def resolve_subjectless_fact(fact_text: str, recent_user_texts: list) -> Optional[str]:
    """The fact with its pronoun replaced by "User's <relation>", or None (hold it) when the owner's own recent words do not settle
    who it is about. ``recent_user_texts`` are the owner's messages NEWEST FIRST, the current one first. The relation is whatever
    ``my <relation>`` the newest message naming a compatible one says ("his"/"he" -> not a mother; "her"/"she" -> not a father);
    two different compatible relations in that message is ambiguity, and ambiguity is held, never guessed. "they" never
    resolve. Pure."""
    m = _SUBJECT_PRONOUN_RE.match(fact_text or "")
    if not m:
        return fact_text
    pron = m.group("pron").lower()
    if pron in ("he", "his", "him"):
        allowed = _MALE_KIN | _NEUTRAL_KIN
    elif pron in ("she", "hers"):
        allowed = _FEMALE_KIN | _NEUTRAL_KIN
    elif pron == "her":
        allowed = _FEMALE_KIN | _NEUTRAL_KIN
    else:
        return None
    rest = m.group("rest").strip()
    if not rest or pron in ("him", "hers"):
        return None
    for text in recent_user_texts or ():
        norm = (text or "").replace("’", "'")
        rels = []
        last_kin = -1
        for rm in _MY_KIN_RE.finditer(norm):
            rel = rm.group("rel").lower()
            if rel in allowed:
                last_kin = max(last_kin, rm.start())
                if rel not in rels:
                    rels.append(rel)
        # a named person said AFTER the newest relation (a later turn, or later in this message) is the nearer antecedent: never
        # resolve past them to an older "my <relation>" - hold
        names = _named_people(norm)
        if names and max(names) > last_kin:
            return None
        if len(rels) == 1:
            owner = f"User's {rels[0]}"
            if pron in _PRONOUN_POSSESSIVE:
                return f"{owner}'s {rest}"
            return f"{owner} {rest}"
        if len(rels) > 1:
            return None
    return None


def user_relationship_claim_unsupported(fact_text: str, source_text: str) -> bool:
    """True when ``fact_text`` anchors a relationship role to the USER but the
    source turn never says "my <role>" — i.e. the extractor guessed the anchor.

    Non-relationship facts, third-party-anchored facts ("wife of Lindsay"), and
    user anchors the source supports ("my male friend" → "user's friend") pass.
    """
    fact = (fact_text or "").strip()
    if not fact or not _USER_ANCHORED_ROLE_RE.search(fact):
        return False
    # group(1) is already the canonical singular — the plural `s?` sits OUTSIDE
    # the capture group ("kids" → "kid"; "children" is an explicit alternative).
    # Never rstrip("s"): it strips ALL trailing s's ("boss" → "bo") and would
    # break the "my boss" support check.
    roles = {m.group(1).lower() for m in _ROLE_WORD_RE.finditer(fact)}
    if not roles:
        return False  # user-anchored but no relationship role → not our concern
    src = (source_text or "").lower()
    # EVERY detected role must be supported — a compound fact ("user's wife and
    # daughter") must not ride one supported role past an unsupported one.
    for role in roles:
        supported = False
        # "my <role>" with up to two adjectives between ("my male friend",
        # "my best mate"); plural tolerated ("my girls"). Synonyms count: the
        # source saying "my mum" supports a fact phrased "user's mother", and
        # "a friend of mine" phrasing supports a user's-friend fact.
        for variant in _role_variants(role):
            v = re.escape(variant)
            if (
                re.search(rf"\b(?:my|our)\s+(?:\w+\s+){{0,2}}{v}s?\b", src)
                or re.search(rf"\b{v}s?\s+of\s+mine\b", src)
                # the commonest way anyone states their own relatives: "I have two kids, ...",
                # "I've got a younger sister", "we have a son" (ZMB B9 - "User has two kids,
                # Mika and Sam" was dropped as "the extractor guessed the anchor" although the
                # speaker said it in the first person). "I don't have ..." never matches: the
                # negation sits between the subject and the verb.
                or re.search(rf"\b(?:i|we)(?:'ve|\s+have|\s+had|\s+got)(?:\s+got)?\s+(?:\w+\s+){{0,2}}{v}s?\b", src)
            ):
                supported = True
                break
        # "...straight from seeing dad at the market": the speaker named their own parent by the address word
        # (found in a live review, 2026-10-12: a user-stated fact naming a parent this way was dropped as "the extractor guessed the anchor")
        if not supported and _bare_kin_stated(role, src):
            supported = True
        if not supported:
            return True  # at least one user-anchored role the source never stated
    return False


# ---------------------------------------------------------------------------
# Shared cross-writer reconciliation (QA review F9)
# ---------------------------------------------------------------------------

# Tokens that are NOT person-name signals: calendar words, generic anchors, and
# user-anchored kinship/role words. Kinship possessives ("my dad's…" /
# "User's father's…") anchor to the USER, not a named third person — treating
# them as names blocked legitimate same-person reconciliation ("User's father's
# name is Neil" vs "My dad's name is Neil"), which expert_dispatch relied on.
_GUARD_CAL_WORDS = {
    "january", "february", "march", "april", "may", "june", "july", "august",
    "september", "october", "november", "december", "monday", "tuesday",
    "wednesday", "thursday", "friday", "saturday", "sunday", "my", "the", "user",
    "dad", "father", "mum", "mom", "mother", "brother", "sister", "wife",
    "husband", "partner", "son", "daughter", "grandma", "grandmother",
    "grandpa", "grandfather", "aunt", "uncle", "cousin", "friend",
}


# Object of a name-attribute phrase ("…name is Neil", "named Neil", "is called
# Neil"): that token is the attribute VALUE, not a person the row is ABOUT.
# Without this exclusion, a user-anchored name fact ("my dad's name is Neil")
# could never be superseded by a titleless correction ("my dad's name is
# Kevin") — the value token blocked the guard (residual QA F2 for kinship
# name facts). Subjects stay protected: in "Jessica's name is …" the
# possessive "Jessica" is still a guard token.
# The relation words come from _GUARD_CAL_WORDS' kinship tail (defined above);
# "my wife is Sarah" / "User's dad is Neil" are user-anchored relation facts,
# so the trailing name is the VALUE of that relation, not a person the guard
# should protect from same-attribute supersedes.
_KINSHIP_RELATION_WORDS = (
    "dad|father|mum|mom|mother|brother|sister|wife|husband|partner|son|"
    "daughter|grandma|grandmother|grandpa|grandfather|aunt|uncle|cousin"
)
_NAME_VALUE_RE = re.compile(
    r"(?:\bname\s+is|\bnamed|\bis\s+called|\bname['’]s"
    rf"|\b(?:{_KINSHIP_RELATION_WORDS})\s+is)\s+(?:spelt\s+|spelled\s+)?"
    r"((?:[A-Z][A-Za-z'’-]*)(?:\s+[A-Z][A-Za-z'’-]*)*)"
)


def _guard_name_tokens(t: str) -> set[str]:
    """Name signals in ``t``: capitalized tokens AND lowercase possessives
    ("karen's birthday…" — users type lowercase), minus calendar/stop words
    and minus tokens that appear ONLY as a name-attribute value (see
    ``_NAME_VALUE_RE``)."""
    caps = {w.lower() for w in re.findall(r"\b[A-Z][a-z]+\b", t)}
    poss = {w.lower() for w in re.findall(r"\b([a-z]+)['’]s\b", t)}
    # A value may be multi-word ("Van Morrison") — every word of it is a
    # value token, or the trailing words would keep the row guarded.
    # Values may be multi-word or punctuated ("Van Morrison", "Mary-Jane",
    # "D'Arcy Smith") — every letter-run of the value is a value token, or a
    # leftover token would keep the row guarded.
    values = {
        w.lower()
        for m in _NAME_VALUE_RE.findall(t)
        for w in re.findall(r"[A-Za-z]+", m)
    }
    # A value token is excluded only when it has no OTHER appearance in the
    # text (a possessive or second mention still marks the row as about them).
    only_values = {
        v for v in values
        if len(re.findall(rf"\b{re.escape(v)}\b", t, flags=re.IGNORECASE)) == 1
        and v not in poss
    }
    return {w for w in (caps | poss) if w not in _GUARD_CAL_WORDS} - only_values


# -- the KIND of a named subject: a person (a relation word) or an animal (QA round 9) ------------------------------------------------
# "kit is 10 years old now, not 9" was re-mined into "User's pet is named Kit and is ten years old" and the grandson row was replaced
# by it; "User has a cat named Theo" was filed about the member's son. A model's guess must never change what KIND of thing a named
# subject is: a candidate that types a name as an animal where a stored row types it as a person (or the reverse) is not written.
ANIMAL_WORDS = frozenset({"pet", "pets", "cat", "cats", "kitten", "kitty", "dog", "dogs", "puppy", "pup", "fish", "goldfish", "bird",
                          "budgie", "parrot", "rabbit", "bunny", "horse", "pony", "hamster", "tortoise", "turtle", "lizard", "snake",
                          "chook", "chicken", "ferret", "guinea", "rat", "mouse", "tabby", "kelpie", "labrador", "terrier", "spaniel"})
PERSON_WORDS = frozenset({"son", "daughter", "grandson", "granddaughter", "grandchild", "grandkid", "child", "kid", "boy", "girl",
                          "baby", "wife", "husband", "partner", "girlfriend", "boyfriend", "fiance", "fiancee", "sister", "brother",
                          "mum", "mom", "mother", "dad", "father", "nan", "nana", "grandma", "grandmother", "grandpa", "grandfather",
                          "aunt", "auntie", "uncle", "cousin", "niece", "nephew", "friend", "boss", "stepson", "stepdaughter",
                          "colleague", "neighbour", "neighbor", "teacher"})
_KIND_GAP = r"(?:\s+(?:is|was)\s+|\s*,\s*|\s+)(?:(?:named|called)\s+)?"
_KIND_ALT = "|".join(sorted(ANIMAL_WORDS | PERSON_WORDS, key=len, reverse=True))


def _kind_of(word: str) -> Optional[str]:
    w = word.lower()
    return "animal" if w in ANIMAL_WORDS else "person" if w in PERSON_WORDS else None


#: a name as written: a first name, or a first name and surname, kept whole; ``kind_flip`` compares them the way the people graph
#: resolves names (a cat "Oscar Wilde" is not a person "Oscar Smith"; a bare "Fenn" is a stored "Fenn Smith").
_FULL_NAME = r"[A-Z][a-z]+(?:\s+[A-Z][a-z]+)?"


def subject_kinds(text: str) -> dict:
    """``{name_lower: {"person"|"animal"}}`` for every capitalised name (first name, or full name) a kind word sits right beside
    ("grandson Kit", "pet is named Kit", "cat called Oscar Wilde", "Theo is a cat", "Kit, the user's grandson"). Pure."""
    out: dict = {}
    t = text or ""
    # anchored on the KIND VOCABULARY, never on position: an optional word before the kind slot ate the kind ("Fenn is a cat and
    # is six" captured "and", QA round 9 review), so every slot below is a kind word or nothing
    # A phrase with TWO kind words ("a baby rabbit called Pip": a person word and an animal word) is AMBIGUOUS: the name gets both
    # kinds, which ``kind_flip`` never refuses on (the people record decides instead: ``kind_conflict``).
    for m in re.finditer(rf"(?i:\b({_KIND_ALT})s?){_KIND_GAP}({_FULL_NAME})\b", t):
        k = _kind_of(m.group(1))
        if k and m.group(2).lower() not in ("user", "the"):
            before = re.search(r"([A-Za-z]+)\s+$", t[:m.start()])
            other = _kind_of(before.group(1)) if before else None
            out.setdefault(m.group(2).lower(), set()).update({k} | ({other} if other else set()))
    for m in re.finditer(rf"\b({_FULL_NAME})(?i:(?:\s+is|\s+was|,)\s+(?:(?:the\s+)?user['’]s|their|his|her|a|an|my|our|the)\s+"
                         rf"((?:[a-z]+\s+){{0,2}}?)({_KIND_ALT})s?)\b", t):
        k = _kind_of(m.group(3))
        nxt = re.match(r"\s+([A-Za-z]+)", t[m.end():])
        extra = {_kind_of(w) for w in m.group(2).split()} - {None}
        if nxt and _kind_of(nxt.group(1)):
            extra.add(_kind_of(nxt.group(1)))           # "Pip is a baby rabbit": two kind words, ambiguous
        elif _modifies_a_noun(t[m.end():]):
            continue                    # "Fenn is a dog trainer": the kind word describes the next noun, no kind at all
        if k and m.group(1).lower() not in ("user", "the"):
            out.setdefault(m.group(1).lower(), set()).update({k} | extra)
    return out


#: what may FOLLOW an animal word that is the kind itself ("a cat", "a cat and ...", "a cat called Pip"); any other word after it is
#: the noun it modifies ("a dog trainer", "a cat lover", "a horse vet")
_KIND_ENDERS = frozenset({"and", "with", "called", "named", "who", "that", "which", "but", "is", "was", "of", "from", "in", "at",
                          "now", "too", "though", "since", "for", "aged", "so", "or"})
#: backstop: modified nouns that end a phrase in a hyphenated or run-on form the structural rule cannot see
_MODIFIED_NOUNS = frozenset({"trainer", "walker", "groomer", "sitter", "breeder", "vet", "lover", "person", "owner", "show", "food",
                             "park", "whisperer", "handler", "rescue", "shelter"})


def _modifies_a_noun(rest: str) -> bool:
    """Does the text right after an animal word make it a MODIFIER ("dog trainer", "dog-walker") rather than the kind? Pure."""
    m = re.match(r"\s*(-\s*)?([A-Za-z]+)", rest or "")
    if not m or (not m.group(1) and re.match(r"\s*[.,;:!?)]", rest)):
        return False
    word = m.group(2).lower()
    if m.group(1) or word in _MODIFIED_NOUNS:
        return True
    return word not in _KIND_ENDERS and not m.group(2)[:1].isupper()


def kind_flip(candidate: str, existing: str) -> Optional[str]:
    """The name a candidate gives a DIFFERENT kind (person vs animal) from the one ``existing`` gives it, else None. Names compare
    the way the people graph resolves them (``people_graph.match_tier``): the same name, or a bare first name against a stored
    full name it is the first token of ("Fenn is a cat" vs "User's son Fenn Smith": the graph reads "Fenn" as Fenn Smith). A full
    name never matches a stored bare one ("Oscar Smith" is not the cat "Oscar"), nor a different full name. Pure."""
    a, b = subject_kinds(candidate), subject_kinds(existing)
    for name, kinds in a.items():
        if len(kinds) != 1:
            continue
        for stored, skinds in b.items():
            same = stored == name or (" " not in name and stored.split()[0] == name)
            if same and len(skinds) == 1 and kinds != skinds:
                return name
    return None


def kind_refusal_tag(text: str) -> str:
    """What a kind refusal may LOG: a code, the candidate's kind, the kind it would overwrite, and an 8-hex sha256 of the fact.
    Never the fact, a name or a quote (QA round 9 review: the refusal logged the first 60 characters of a personal fact). Pure."""
    import hashlib

    kinds = set().union(*subject_kinds(text or "").values()) if subject_kinds(text or "") else set()
    cand = "/".join(sorted(kinds)) or "-"
    was = {"animal": "person", "person": "animal"}.get(cand, "-")
    return f"KIND_FLIP_REFUSED code=kind_flip cand_kind={cand} stored_kind={was} " \
           f"fact={hashlib.sha256((text or '').encode('utf-8')).hexdigest()[:8]}"


#: the newest approved rows of the member the kind check reads (one metadata-filtered listing, no similarity search)
KIND_SCAN_LIMIT = 2000


async def kind_conflict(svc, text: str, user_id: str) -> tuple[bool, Optional[str]]:
    """``(refuse, row_id)``: does ``text`` give a named subject a different KIND from ANY approved row of this member naming it?
    Authoritative, not top-k: the member's own listing (``list_all_by_status_strict``, which raises instead of reading a failure as
    "no rows"), newest ``KIND_SCAN_LIMIT`` rows. Only a candidate that types a name pays for it. An unreadable store refuses the
    kind-bearing write (fail closed, ``KIND_CHECK_UNAVAILABLE``); ``row_id`` is then None. A service with NO listing call at all
    (a test double that only searches) is checked on its search hits by the caller instead. Never raises."""
    kinds = subject_kinds(text)
    if not kinds:
        return False, None
    lister = getattr(svc, "list_all_by_status_strict", None)
    if lister is None and not hasattr(svc, "list_by_status"):
        return False, None
    try:
        rows = (await lister(user_id=user_id, status="approved") if lister is not None
                else await svc.list_by_status(user_id=user_id, status="approved", limit=KIND_SCAN_LIMIT))
    except Exception as exc:  # noqa: BLE001
        logger.warning("KIND_CHECK_UNAVAILABLE user=%s (%s) - a write that types a name is refused", user_id, type(exc).__name__)
        return True, None
    uid = (user_id or "").strip().lower()
    for r in list(rows or [])[:KIND_SCAN_LIMIT]:
        meta = getattr(r, "metadata", None) or {}
        owner = str(meta.get("user_id") or meta.get("wing") or "").strip().lower()
        if owner and owner != uid:
            continue
        stored = getattr(r, "text", "") or ""
        if any(re.search(rf"\b{re.escape(n)}\b", stored, re.IGNORECASE) for n in kinds) and kind_flip(text, stored):
            logger.info("KIND_FLIP_REFUSED user=%s kept=%s", user_id, getattr(r, "id", ""))
            return True, getattr(r, "id", None)
    # the authoritative PEOPLE record: a name the member's people graph holds as a person is never made an animal, whether the
    # phrase was clear ("Pip is a rabbit") or ambiguous ("Pip is a baby rabbit")
    for name, ks in kinds.items():
        if "animal" in ks and await _person_in_graph(user_id, name):
            logger.info("KIND_FLIP_REFUSED user=%s kept=people_graph", user_id)
            return True, None
    return False, None


async def _person_in_graph(user_id: str, name: str) -> bool:
    """Does this member's people graph hold ``name`` as a person (``people_graph.resolve_person``, exact or whole-token tier, no
    prefix guesses) that is not a PET (``correction_apply._make_pet`` writes relationship "pet" / "pet <kind>")? One roster read
    (``SELECT id, name FROM people WHERE user_id = ? AND deleted = 0``) matched in Python, then the matched rows' relationship. A
    graph that cannot be read answers False: only a POSITIVE person refuses. Never raises."""
    try:
        import people_graph
        import person_extractor

        db, opened = await person_extractor._ensure_db(None)
        if db is None:
            return False
        try:
            res = await people_graph.resolve_person(db, user_id, name, allow_prefix=False)
            if res.status not in ("unique", "ambiguous") or res.tier not in ("exact", "token"):
                return False
            # pets live in the people table too: correction_apply._make_pet marks them relationship "pet" / "pet <kind>". A
            # match is a PERSON only when at least one matched row is not a pet (an empty relationship counts as a person)
            for m in res.matches:
                rows = await people_graph._all(db, "SELECT relationship FROM people WHERE id = ? AND user_id = ?",
                                               (m.person_id, user_id))
                rel = str((rows[0][0] if rows else "") or "").strip().lower()
                if not (rel == "pet" or rel.startswith("pet ")):
                    return True
            return False
        finally:
            if opened:
                await db.close()
    except Exception:  # noqa: BLE001
        return False


#: THE kind guard every writer path calls FIRST, before any reconcile, supersede or archive keyed by entity or name
#: (``reconcile_for_ingest`` and ``person_extractor._ingest_to_mempalace``); ``MemoryService.review(edit)`` and ``supersede_by``
#: re-check the pair they write (``kind_flip``). Pinned by ``tests/test_qa9_memory.py::test_every_writer_path_is_kind_guarded``.
kind_guard = kind_conflict


def guard_existing_by_entity(
    text: str,
    existing: list[tuple[str, str]],
    title: Optional[str] = None,
) -> list[tuple[str, str]]:
    """Entity guard (Greptile P1/security): filter ``existing`` rows that could
    belong to a DIFFERENT person than the candidate is about.

    Semantic search can return another person's same-attribute fact ("Karen's
    birthday is…" for a Jessica correction) — superseding it would overwrite the
    wrong person's memory. ``title`` is the candidate's person anchor when the
    writer knows one (e.g. person_extractor's person name); when the candidate
    has no anchor, any name token in an existing row must also appear in the
    candidate (namesake / third-person-name protection)."""
    title = (title or "").strip()
    if title:
        toks = title.split()
        first = toks[0].lower()
        if len(toks) > 1:
            # Full-name candidate → the row must mention the FULL name
            # (a bare "Jessica" row also passes; same person by intro).
            needle = title.lower()
            return [
                (i, t) for i, t in existing
                if needle in t.lower()
                or (first in t.lower()
                    and not re.search(rf"\b(?i:{re.escape(first)})\s+(?:[A-Z][a-z]|[a-z]+['’]s\b)", t))
            ]
        # Bare-name candidate ("Jessica") → refuse rows where that name is part
        # of a LONGER full name ("Jessica Smith") — two people can share a
        # first name (Greptile P1); ambiguity → ADD.
        return [
            (i, t) for i, t in existing
            if first in t.lower()
            and not re.search(rf"\b(?i:{re.escape(first)})\s+(?:[A-Z][a-z]|[a-z]+['’]s\b)", t)
        ]
    # Titleless candidates (templates/corrections/digest facts without a person
    # anchor) must not supersede a row about a named third person the candidate
    # never mentions. Conservative: any name token in the existing row must
    # appear in the candidate.
    cand_names = _guard_name_tokens(text)
    return [
        (i, t) for i, t in existing
        if not (_guard_name_tokens(t) - cand_names)
    ]


async def reconcile_for_ingest(
    svc,
    text: str,
    user_id: str,
    *,
    title: Optional[str] = None,
    limit: int = 3,
    extend_supersedes: bool = False,
) -> tuple[str, Optional[str]]:
    """Shared ADD/UPDATE/SKIP decision for ALL conversational memory writers.

    ``extend_supersedes`` (the digests pass True): a candidate that STRICTLY EXTENDS a stored row
    (holds every word of it plus a new name / number / date) is an UPDATE of that row (review(edit),
    history kept) rather than an ADD that leaves the sparser row beside the richer one.

    QA review F9: each writer (memory_extractor, person_extractor,
    memory_digest, expert_dispatch) used to blind-ADD near-duplicate or
    contradicting rows. This helper is the single reconciliation seam: it
    searches ``svc`` for near-duplicate / same-attribute rows, applies the
    entity guards (namesake protection, third-person-name guards), then asks
    :func:`classify_against_existing` what to do.

    ``("refuse", row_id_or_None)``: the candidate gives a named subject a different KIND from a stored row of this member, or that
    could not be checked (``kind_conflict``, before the search): EVERY caller writes nothing for it.

    Returns ``("add"|"update"|"skip"|"refuse", mem_id_or_None)``. NEVER raises — any
    failure degrades to ``("add", None)`` so a real fact is never lost because
    reconciliation errored. Every such fail-open ADD is COUNTED (by cause) via
    :func:`memory_metrics.record_reconcile_failopen` so the duplicate-factory
    risk is watchable; the decision itself is unchanged."""
    t0 = time.monotonic()
    refuse, kept = await kind_guard(svc, text, user_id)
    if refuse:
        # the candidate re-types a stored subject (person <-> animal), or the check could not be made: nothing is written
        return "refuse", kept
    try:
        # Patient search: this is the background WRITE path, not the
        # latency-gated turn path (see _RECONCILE_SEARCH_TIMEOUT_S).
        try:
            hits = await svc.search(
                text, user_id=user_id, limit=limit,
                timeout_s=_RECONCILE_SEARCH_TIMEOUT_S,
            )
        except TypeError:
            # Fakes/older services without the timeout_s kwarg.
            hits = await svc.search(text, user_id=user_id, limit=limit)
        if not hits:
            # Empty here means the fact is stored as ADD without a supersession
            # check (fail-open — duplicates over lost facts). Distinguish the
            # cause: a search that burned ~the whole budget TIMED OUT (embedder
            # busy under load); a fast empty is a cold / genuinely-empty store.
            # Count it so a sustained burst is alertable, and escalate the log
            # from WARNING → ERROR once the rate trips. No raw memory text in
            # logs (personal data) — length only.
            elapsed = time.monotonic() - t0
            cause = (
                "search_timeout"
                if elapsed >= _RECONCILE_SEARCH_TIMEOUT_S * 0.9
                else "empty_results"
            )
            sustained = _record_failopen(cause)
            (logger.error if sustained else logger.warning)(
                "reconcile_for_ingest: no search hits (user=%s, text_len=%d, "
                "cause=%s, elapsed=%.1fs) — storing as ADD without supersession "
                "check%s",
                user_id, len(text), cause, elapsed,
                " [SUSTAINED fail-open rate — reconciliation is duplicating "
                "writes; check search/embedder health]" if sustained else "",
            )
        existing = [
            (getattr(h, "id", ""), getattr(h, "text", "") or "")
            for h in (hits or [])
            if getattr(h, "text", None)
        ]
        for mem_id, mem_text in existing:
            if mem_id and kind_flip(text, mem_text):        # the search hits too (all a listing-less service can be checked on)
                logger.info("KIND_FLIP_REFUSED user=%s kept=%s", user_id, mem_id)
                return "refuse", mem_id
        existing = guard_existing_by_entity(text, existing, title)
        decision = classify_against_existing(text, existing)
        if decision[0] == "update":
            # a replacement that would leave the subject with LESS (a date or an age replaced by "next month", or by nothing) is
            # refused: the stored row stays and the candidate is added beside it (QA round 10; value_correction.drops_value)
            from value_correction import drops_value

            if drops_value(dict(existing).get(decision[1], ""), text):
                logger.info("RECONCILE_UPDATE_REFUSED user=%s kept=%s reason=drops_value", user_id, decision[1])
                return "add", None
        if decision[0] == "add" and extend_supersedes:
            from memory_overlap import strictly_extends
            for mem_id, mem_text in existing:
                if mem_id and strictly_extends(text, mem_text):
                    return "update", mem_id
        return decision
    except Exception as exc:
        # Exception type only — backend errors can embed the query (which is
        # the raw candidate memory text) in the exception message.
        sustained = _record_failopen("search_error")
        (logger.error if sustained else logger.warning)(
            "reconcile_for_ingest unavailable (%s) — plain add%s",
            type(exc).__name__,
            " [SUSTAINED fail-open rate]" if sustained else "",
        )
        return "add", None


__all__ = [
    "is_storable_fact",
    "looks_like_correction",
    "ambiguous_negation_subject",
    "classify_against_existing",
    "guard_existing_by_entity",
    "reconcile_for_ingest",
    "user_relationship_claim_unsupported",
]
