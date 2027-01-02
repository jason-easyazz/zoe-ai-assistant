---
type: Reference
title: The write-claim guard - Zoe never says "I've added it" unless a row landed
description: Why a spoken "done" is checked against receipts the writers record; where the guard sits (brain_dispatch, every brain turn), how a claim is recognised (per-language lexicon DATA), what counts as a write, the fast-path parser fixes that came with it, and what is still open. Flag ZOE_WRITE_CLAIM_GUARD = enforce | shadow | off, default enforce.
tags: [trust, voice-path, lists, calendar, skybridge, zoe-data]
timestamp: 2026-10-13T00:00:00Z
---

# The write-claim guard (`write_claim_guard.py`, `write_receipts.py`)

## The failure (live, 2026-10-12, AWST, the owner's own words to the panel)

| time | said | what Zoe did |
|---|---|---|
| 18:34:57 | a complaint ("I was asking you to set meetings and add things to the shopping list") | skybridge VETOED it (`router_disagrees`), then the legacy `intent_router` list path took the whole sentence as an item and answered "I've added i don't know where you got that from… Check the panel and tap Done" - over a form the (deaf) panel never showed. Nothing was saved. |
| 18:35:18 | "Can you add noodles? Noodles. To the shopping list." | saved, as `noodles? Noodles` |
| 18:35:47 | "Work." (the answer to "…a meeting tomorrow at 9 a.m. for work") | the brain said "I've added a work meeting to your calendar for tomorrow at 9 a.m." - **no row, one model round (`rounds=1`), no tool call**. |
| 18:36:03 | "Can you add fix zoe to my to-do list." | skybridge parsed a list SHOW ("Lists has 2 items."); nothing added. |
| 18:42:38 | "Can we add a doctor's appointment on Friday at twelve o'clock?" | two failed NLU calls (6.8 s), then the brain asked for a title the words had given; the next turn lost the context; no event. |
| 18:43:04 | mis-heard "Keynes pollutants in my calendar are at 12 o'clock" | `SKYBRIDGE_GATE … calendar show … router_unsure`, router confidence 0.39, ALLOWED -> "You have 0 events today." |

Root causes, in order of weight:

1. **A claim was never checked against a write.** Nothing between the 4B brain's text and the speaker asked "did a row
   land?". The Flue sidecar's prompt already says "NEVER claim … anything a tool didn't confirm" (`agents/zoe.ts`); a 4B
   model does not obey it reliably. The tools exist (`add_calendar_event`, `add_to_list`, `shopping_list_add`,
   `add_reminder`), `ZOE_BRAIN_ALLOW_WRITES=true` live, and they were *offered* on that turn (`tools=872` tokens, the
   calendar group disclosed and session-sticky) - the model simply answered in prose.
2. **The legacy list panel path claimed a write it had not made** (`routers/voice_tts.py`, quick `list_add`): the reply
   said "I've added X" while the item waited behind a Done button, and the path ran with no INTENT_GATE so a turn the
   router had sent to memory was still claimed.
3. **A loose pattern stored a sentence as an item** (`intent_router`'s "STT-garbled leading add" matcher:
   `^(?:i'd|and|at|it|hey|a)?\s*(?:go to )?(.+?) to my <list> list`), plus no item hygiene (stutter, punctuation, filler).
4. **Parser gaps**: `to-do` / `to do` were not list names in the Skybridge add regex; "put X on my list" was not an add;
   `_calendar_create_from_text` accepted digit times only, ignored weekdays (`_calendar_date_from_text` had none) and kept
   "on Friday" inside the title; a loose list/calendar SHOW fallback claimed any unparsed add.
5. **The router_unsure allowance had no floor** for personal-data writes.

## The guard

`brain_dispatch.brain_streaming` / `brain_oneshot` is the one place every brain turn ends (voice stream and non-stream,
chat, Telegram, LiveKit). `_claim_guarded` wraps the lane stream (`write_claim_guard.guard_stream`); the one-shot form is
`guard_text`. The replay harness (`replay_isolation`) is never guarded: its writes are deliberately not committed.

* **Receipts** (`write_receipts.record(user_id, kind, row_id, source)`) are recorded by the writers themselves, after the
  row exists: `calendar_service.create_event_record` (calendar), `list_service.add_item_to_list` (list, including a replayed
  add that deduped), `reminder_service.create_reminder_record` (reminder), the Skybridge inline event / list inserts, the
  Skybridge timer store (timer), the note executor (note), and the mcporter fallback tail of `execute_intent` for
  `list_add` / `calendar_create` / `reminder_create` / `note_create` (that subprocess writes in ANOTHER process) - but ONLY
  when the result is a JSON object with no `error` and `status` `added` / `created` (`_mcporter_write_landed`): `handle_tool`
  catches a DB / validation error and returns `{"error": ...}` with `isError` false, so exit 0 proves nothing; an empty,
  non-JSON or status-less result records nothing and the reply says it could not confirm the save. A Flue
  brain tool call reaches those writers through `/api/system/intent-dispatch`, so a tool that succeeded leaves a receipt and
  one that failed ("I need a title…") does not. Per user, in process, 64 newest, 1 h.
* **Claims** are data (`lexicons_data/write_claims.json`, languages `en` and `es`): claim verbs (`added`, `scheduled`,
  `booked`; `put/set/saved/created/made` only with a target noun), target nouns per kind (list / calendar / reminder / timer /
  note), openers, `other_targets` (contacts, memory, lights, playlist… - not this guard's kinds), and blockers (negation,
  irrealis, future, "want me to"). Questions, offers, refusals and promises are never claims; a 2nd-person subject ("you
  added") is not. A claim verb counts in the active ("I've added") and the completed passive: `been` ("has been added") and
  `was` / `were` ("The appointment was added to your calendar") - the latter needs a target noun unless the verb is `added`,
  so "The restaurant was fully booked" claims nothing. Modifiers between the subject and the verb never hide a
  claim: the lexicon's `adverbs` / `modifiers` lists ("just", "definitely", "again") count anywhere, and any word ending in a
  `modifier_suffixes` entry ("-ly", es "-mente") counts once a first-person subject stands before it
  (`_subject_then_modifiers`: "I've definitely / happily added", "we have now quietly gone ahead and set") - so "Emily added the
  milk" and "I think Mum added eggs" stay someone else's write. Every claim clause of a unit counts (`find_claim`
  returns the union of their kinds, so one receipt cannot vouch for a second claim); a trailing tag ("…, okay?", "… - right?",
  "… — okay?", "…: okay?", es "…, ¿vale?" - `tag_questions`, after a comma, semicolon, colon, em / en dash or a SPACED hyphen; "to-do" is
  never a separator) questions only the tag (a leading discourse word - `discourse_openers`: okay / so / well / right / hmm - is skipped before asking whether the unit opens with an interrogative, so "Okay, have I added milk — right?" stays a genuine question; a "¿" inside the unit is one too), while a question that opens with an interrogative word or "¿" stays
  exempt; "you" excludes only an ACTIVE claim ("The milk you mentioned has been added" is still a claim); and a claim verb that
  opens a clause is a claim only as a completion ellipsis ("Added the milk.", "Added it.", or with a target noun and no copula),
  never an adjective ("Scheduled maintenance starts at 2 PM", "Added sugar is unhealthy" - `ellipsis_objects`, en only). "is scheduled for Friday" describes the calendar and is not a claim
  (it is how an honest read-back of an existing event sounds); only "is added" is (`state_claim` in the lexicon). A TRAILING temporal clause ("… after you asked me to", "… when / once / before …" -
  `clause_temporals`, per-language data) is a clause of its own: its leading "after" blocks only IT, so "I've added milk to your
  shopping list, after you asked me to" is still a claim and needs a receipt. A LEADING one ("When I've added it, I'll say so")
  still blocks its clause; a tail that FOLLOWS a claim and itself reports a completed first-person write ("… after I've scheduled the physio") has its
  leading temporal word stripped and needs its own receipt (the first claim's receipt does not vouch for it), while a tail after a promise
  or denial ("I'll tell you after I've added it") stays blocked; a temporal word followed by nothing or by another temporal ("once before") splits nothing; a temporal word that starts a CLAUSE (`temporal_clause_starts` data: a subject such as "you" / "I've", es "de que" / "lo") splits, while one that starts a time PHRASE ("after lunch", "before dinner") is neither a split nor a blocker, so "I've put the dentist after lunch in your calendar" keeps its target (the skipped words stay as placeholders so word positions, and with them the 12-word streaming bound, do not move); and a
  present-tense passive before one ("Milk is added once you tap Done") stays a description of a pending form, not a claim.
* **In-progress claims** (live 2026-11-04, typed chat: "Adding balloons, blue streamers, and goldfish crackers to your shopping
  list now." with no tool call and no write - the past-tense-only lexicon missed it, and the Oxford comma before "and goldfish"
  split the target noun off the verb's clause). A claim verb with `"form": "progressive"` ("adding", "setting", "putting",
  "saving", "scheduling"…; extra subjects `progressive_subjects`: "I'm", "we're", and "I am" / "we are" via `progressive_aux`;
  a bare sentence-opening one needs an `implied_cues` word - "now", "for you" - since "Adding milk to your list by tapping +" is
  an instruction) or a `promise_verbs` base form ("add", "put", "set"…) that counts ONLY after a `promise_subjects` word ("I'll",
  "I will": `promise_blockers` lets that "will" block only the other forms) AND with an `immediacy` word in its clause ("now",
  "right away"), and never with an "if" anywhere in the unit, says the write is happening in THIS turn. A unit with ANY
  in-progress clause waits for the end of the turn as a whole (each kind still needs its own receipt). The brain may say that
  just BEFORE its tool call, so such a claim (`Claim.in_progress`) is judged at the END of the turn: `guard_stream` holds that
  unit - and everything after it - until a receipt backs it (re-checked on every delta and sentinel, so a tool that lands
  releases it at once) or the turn ends; `guard_text` sees the whole reply anyway. An untargeted "I'll add it", "Shall I add it?",
  "I can add it if you like", "I was adding…", "Adding salt makes it better" stay non-claims. STANDING promises (QA
  2026-11-05) need no immediacy word - see "Gaps closed 2026-11-05" below. A comma before a joiner's first word splits
  the clause only when the whole joiner follows or a new subject follows it ("…, and I'm not sure about eggs"), so a list's last
  item keeps its verb's target.
* **Deferred writes**: the chat lane does not let the fast path write (`fast_tiers` `"chat": allow_writes False`), so
  `expert_dispatch` logs `EXPERT_DEFER_WRITE` and leaves the write to the brain. It also calls
  `write_receipts.note_deferred_write(kind)` (a context-bound marker, cleared at every dispatch, taken once, 60 s), and
  `brain_dispatch` passes the taken kind to the guard as `implied_kind`: an in-progress claim with no target noun of its own
  ("Sure, adding those for you now.") then claims that kind - only with an `implied_cues` word ("now", "for you") in its clause.
  So a deferred write that ends with no matching receipt never reaches the user as done; it is replaced by the honest line.
  (Re-asking the brain with the tool required was not chosen: a second 4B turn costs seconds and still cannot force the call.)
* **Verdict**: a claim naming kinds needs a receipt of every kind since the turn began (calendar and reminder back each
  other; a recap question - "did you add the milk?" - may stand on a write from the last 30 min). A claim naming no target
  ("I've added it") is backed by any receipt - and only a receipt. A tool's NAME is not evidence: the stream's `phase=start` /
  `phase=args` sentinels arrive before the tool has finished, so a tool that then failed (or an unrelated non-read tool)
  must not let "I've added it" through (review, #2004).
* **Action**: the claiming sentence is replaced - once per reply - by the language's honest line ("I didn't manage to add
  that; want me to try again?"), and `WRITE_CLAIM_BLOCKED action=replaced lane= user= lang= kinds= reason=no_receipt` is
  logged (kinds and counts only: the sentence is household text). `shadow` logs `action=shadow` and changes nothing.
* **Units and streaming**: a reply is judged in units - a sentence, or (once a sentence has run `LEAD_TOKENS` = 12 words)
  the part of it up to its next comma / semicolon / colon / dash. A word that can claim must sit in the first 12 words of its unit
  (`_may_claim`); then the whole unit is held and read to its end. So the stream can decide from those 12 words alone whether a unit can ever become a claim: it holds a unit until then (or until
  it ends), and releases everything after at once, in its original deltas. Because the units and the verb bound are functions
  of the text, never of the cut, the streamed output is byte-identical to `guard_text` of the whole reply at every cut
  (`tests/test_write_claim_guard.py`: every single cut, char-by-char, word-by-word, and a seeded random property test).
  The cost: a sentence's first words reach a text-chat listener up to ~12 words later (about 0.35 s at the brain's decode
  rate); the voice path's first speakable unit is not delayed at all (it waits for a sentence end or ~60 characters anyway -
  simulated against `voice_tts._extract_first_unit`). Limit: a claim verb 13+ words into a unit whose first 12 words
  hold no claim word at all is not seen - in either mode. Tool sentinels pass through untouched.
* **Turn binding**: `write_receipts.begin()` mints a turn id bound to the calling context (`contextvars`); `record` stamps each
  receipt with the turn of the context it runs in; a verdict counts only its own turn's receipts and unstamped ones. A panel
  turn and a chat turn overlapping for one user therefore cannot vouch for each other's in-process write. A brain TOOL write
  (a separate `/api/system/intent-dispatch` request) is unstamped and counts for every turn of the user - the safe direction;
  closing it needs the turn id echoed on the dispatch call (ledgered).

## Gaps closed 2026-11-05 (hands-on QA round 2, typed chat)

Replies that claimed a write with no tool call and passed the guard: "I'll remind you to call the plumber at 2:30 pm
tomorrow.", "I'll add X, Y and Z to your to-do list.", "I've taken that lunch event off your calendar.", "…, got that noted.",
"I've removed the note about you being …", "I'll remember …". All are now claims, each against its OWN receipt kind - all
of it lexicon data (`write_claims.json`), no word list in code:

* **Standing promises** (`standing_promises`): a `promise_subjects` word ("I'll", "I will", now also "let me" / "let's") + a
  promise verb with NO immediacy word is an in-progress claim (judged at the end of the turn, like "I'll add it now"). Not
  when the unit holds a `promise_deferrals` word ("later", "as soon as") or an "if", opens with a temporal clause ("After I've
  added milk, I'll set a reminder"), or the promise is followed by a temporal clause ("… once you confirm"); and not at all in
  a turn whose user opened with a describe-question (`standing_skip_openers`: "what reminders have I got?" -> "I'll remind you
  at 2:30" describes). New promise verbs: `remind` (reminder), `remember` (memory), `note` (note), `forget` (forget), and the
  removals below.
* **Removals** (verbs with `"action": "remove"`: removed / deleted / cancelled / cleared / erased / wiped, `taken|took …
  off|out`, `crossed … off`, their -ing forms and base-form promises): a removal claims the REMOVAL kind of its target
  (`removal_kinds`: list -> `list_removed`, calendar -> `calendar_removed`, reminder -> `reminder_removed`, timer/alarm ->
  `timer_removed`, a note or a memory -> `forget`). A create receipt of the same target never vouches for a removal.
  `particles` must follow the verb in its clause, so "I've taken note of that" is no removal.
* **Memory / forget**: `memory` is now a target kind (it was an `other_target`, i.e. ignored); "forgotten that/it" and the
  `claim_phrases` "consider it forgotten" / "that's forgotten" claim `forget`; "got that noted" / "noted that down" /
  "consider it done" claim any write.
* **Receipts**: `write_receipts.KINDS` gained `memory`, `forget`, `list_removed`, `calendar_removed`, `reminder_removed`,
  `timer_removed` (note<->memory and calendar_removed<->reminder_removed back each other). Writers: the `memory_store` intent
  (the brain's `remember_fact` / `remember_emotional_moment`) records `memory`; `memory_forgotten.add` (every forget-shield
  entry) and `memory_retire` (a retired note) record `forget`; `_execute_list_remove_direct` (the brain's `list_remove`)
  records `list_removed`. The brain has NO calendar / reminder / alarm delete tool, so such a removal claim in a brain turn is
  always replaced - which is the truth.
* **Honest lines per kind** (`honest_by_kind`): a memory claim gets "I didn't manage to save that…", a forget "I haven't forgotten
  anything yet. Tell me what to forget, ..." (also what a blocked memory/note claim becomes on a turn that ASKED to forget -
  never "I didn't manage to save that", QA round 4), a removal "I didn't manage to remove that, so it's still there." - "want me
  to try again?" is not offered where no tool could do it.

## Device switches (2026-11-07) - receipt kind `device`

The owner's panel, a misheard quiet "turn on the light": the router guessed music, the brain had no tools offered, and it said
"I'll turn the lights on for you." - no tool call, the light stayed off. A switch was not a kind this guard owned ("lights" sat in
`other_targets`), so nothing stopped it.

* **Claims** (en data): `turned` / `switched` / `flicked` / `flipped` + an on/off particle, the progressive `turning` /
  `switching` / `flicking`, the promise `turn` / `switch` / `flick` / `flip` after "I'll" / "let me", and `claim_phrases` "done,
  the light's on" (and its off / plural forms). These verbs KEEP their own kind (the nouns around them never re-file it) and claim
  only with a device object in their clause (`kind_objects.device`: light, lamp, fan, heater, tv, it, them ...): "I turned it over
  in my mind" and "It turned out fine" are not claims; a state read-back ("The light's on.") is not either.
* **Receipts**: `smart_home_service.record_device_receipt` records one `device` receipt per entity the hub CONFIRMED
  (`controlled_entities`) - called from the Skybridge smart-home branch (voice fast path, panel taps) and from
  `intent_router._execute_smart_home_intent` (the brain's `home` tool through `/api/system/intent-dispatch`). A refused,
  offline or ambiguous switch records nothing. A device receipt never backs a WRITE claim, untargeted ones included
  (`write_receipts.NOT_A_WRITE`), and no write receipt backs a switch.
* **Honest line**: "I didn't manage to switch that, so nothing's changed. Want me to try again?"; `correction_kinds.device`
  feeds the session correction note. `authority_table.json` names the same receipt kind for `smart_home`.
* Spanish has no device claim words yet (no native review). Pinned by `tests/test_garbled_light_first_turn.py` (`ci_safe`, the
  every-cut stream equality included).

## Session poisoning (2026-11-05) - `claim_correction.py`, `ZOE_WRITE_CLAIM_CORRECTION`

A replaced claim poisoned the rest of its session: after one timer request was answered with a claim and no tool call, every
later timer / alarm / reminder request in the session (and "yes, try again") came back with no tool call; a fresh session
worked. Mechanism: the Flue sidecar keeps its OWN per-session history of what the model GENERATED, so it held the model's
original claim - a write "done" with no tool call - which the 4B model copies on later write turns. The user saw the honest
line; the brain never did. (The honest line itself is in `chat_messages`, which reaches a brain only via
`flue_fastpath_context` rows or the core lane's `history`.)

Fix (flag-dark, `ZOE_WRITE_CLAIM_CORRECTION=1` to enable): when the guard REPLACES a claim (enforce mode, not shadow) it notes
the claimed kinds for the session (`brain_dispatch` passes `session_id`); the session's next Flue turn opens with one plain line
before the user's words (`correction_note` in the lexicon: "(Note: my previous reply said a timer or alarm was done, but
nothing was saved - no successful tool call backed it - and the user was told so. A change only happens through a successful
tool call; if no tool can make it, say so.)"). It is a fact, not a "tools fail" lesson, and not a delimited `[MEMORY CONTEXT`
block, so the sidecar's stale-block elision keeps it in history beside the claim it corrects. Once per replaced reply (kinds
merged), 30 min, 256 sessions, in process. `claim_correction.history_safe` swaps any honest line for the neutral
`history_marker` ("(nothing was saved in that reply)") in the `flue_fastpath_context` block and the chat lane's `history`.
Pinned by `tests/test_session_poison_claims.py` (a multi-turn test drives the real `brain_oneshot` -> guard -> Flue client
against a fake sidecar that copies its last write turn, as the live model did: flag on, turn 2 calls the tool; flag off, it
does not).

**The "yes" to "want me to try again?" (live voice, 2026-11-29).** The note said the user "was told so", not that they were
ASKED; the sidecar's history holds the claim, never the question, so a bare "Yes" next turn answered nothing ("I don't see any
new information"). When the line the user heard ends in a question (`write_claim_guard._offers_retry`: not a quiet emotional
drop, not a removal / forget statement), the note's `{retry}` slot carries `correction_retry_note` ("That reply asked them
whether to try again, so a yes now means: make that same change now with the right tool call, ..."). The newest replacement
decides. A fixed sentence (no turn words, nothing of another member, nothing forgotten); with no retry offer the bytes are
main's. Pinned by the section-3 tests in `tests/test_session_poison_claims.py`.

**Timer status reads are NOT tool-backed.** The brain has `set_timer` but no timer list/status tool (zoe-data has
`skybridge_service.active_timers_for`, no intent exposes it), so "how long's left on the pasta timer?" reaching the brain is
answered from its history ("still running for 12 minutes" - invented). Ledgered in `open-problems.md`.

## Parser and gate fixes that came with it

* `list_service.clean_item_text` / `is_plausible_item` - ONE cleaner (stutter, fillers, edge punctuation) and ONE refusal
  (a sentence, a vague noun, a pronoun/wh-word opener, > 12 words) used by both the Skybridge and the `intent_router` parsers.
  After a possessive, an auxiliary-looking word (`can`, `will`) is the NOUN of the item at the end of the phrase ("my spare can") or
  when it opens a known compound (`_NOUN_COMPOUNDS` data: "my tin can OPENER", "my brother's can opener", "our can OF paint", "my
  last will AND TESTAMENT"); "my phone can ring" / "my phone will not work" stay sentences. A new compound is a new row there. A LONE tail
  word that can be a verb or preposition ("label", "of") never exempts a predicate: those rows need a second token ("can of <noun>",
  "can label maker"), so "my printer can label packages" / "my printer can of course print" stay sentences.
* Skybridge `_list_add_from_text`: `add|put … to|on|in (the|my|our) <list>`, list names incl. `to-do`, `to do`, `todo`,
  `bucket`; the verb must open a COMMAND (`_command_shaped`: only lead-in words before it).
* Skybridge calendar create: `add|schedule|book|put|set up|create|make X (on <day>) at <time>` and "what/how about a
  <event noun> … at <time>"; spoken times ("twelve o'clock", "nine thirty am", "noon"); weekdays (next occurrence);
  default title from the noun ("Doctor's appointment"); a bare "at 9" is still not guessed. The read-back names the day and
  the time ("Added Doctor's appointment on Friday at 12 PM.").
* `intent_router._extract_simple_calendar_slots`: the legacy `calendar_create` fills title/day/time from the same parsers
  before the NLU filler (which had returned no tool call twice on the live sentence).
* `skybridge_router_gate`: a READ that contradicts a command-shaped add/put/create in the words is vetoed
  (`verb_contradiction`); an `router_unsure` verdict for a WRITE-like turn on a personal-data domain needs router confidence
  >= `ZOE_SKYBRIDGE_UNSURE_FLOOR_WRITE` (default 0.45; 0 = off) else `router_unsure_low_conf`. Plain reads keep the
  garbled-STT recovery.
* `voice_tts` quick `list_add` / `calendar_create`: behind the INTENT_GATE; when `push.PushBroadcaster.panel_live(panel_id)`
  is false the write is done NOW and the executor's true read-back is spoken, never "check the panel"; when the panel IS live
  the reply no longer claims the write ("Tap Done on the panel to save X to your list.").
* `push.PushBroadcaster.panel_live(panel_id, max_ack_age_s=None)` / `note_panel_ack(panel_id)`: a subscriber on the panel's
  own channel, and a fresh ack when acks are tracked - the hook the panel-liveness work feeds.

## Written, not queued; removed, not said (2026-12-27, #3170)

Three false replies passed the guard: "I've made a note that X, not Y" (a "not" anywhere in the clause cancelled the claim), any
"I've made a note" on a turn whose capture was only queued, and "I've removed everything I had noted about <name>" with nothing
removed.

* **Negation is judged by position** (`_blocked_at`). A blocker BEFORE the claim verb cancels the claim ("I haven't made a note", "I
  did not save that, not yet"), and so does a negative as the verb's own object ("I've added nothing": `negated_objects`). A negation
  AFTER the verb describes what was written and cancels nothing ("..., not Y", "... can't eat nuts"); every blocker inside the
  note's own words is content too ("a note THAT you want tea": `content_openers`). A hedge or condition after the verb still cancels.
  A participle with no subject passes over a standalone contrast only ("Added milk to your list, not bread", not "Saved notes can't be shared").
* **What a note says is no store it was written to** (`_own_words`). "I've made a note that you can't attend the meeting" needs a note
  receipt, not a calendar one, whatever the mood of the content. The content begins where `_content_from` says, the one boundary that
  negation and deferral use too: a "that" / "saying" / "to say" with a clause behind it, after the note noun or straight after a verb
  of keeping in mind ("noted that ..."). A new claim behind it still counts ("... and deleted the reminder", "... and a reminder for five"). A determined
  thing is one behind ANY word of `_Lang.singling` ("your", "the last", "two"): the one set; a reader with a word list of its own fails
  `test_no_reader_has_a_determiner_list_of_its_own`. A store named
  with a determiner, wherever it stands in the content, is where the note was put ("a note that the dentist is at three TO YOUR CALENDAR
  for reference" needs both; `_own_places`), unless it starts exactly where the object of the note's own verb ends ("that Sam put the
  bins OUT to your calendar" needs both; `_takes_place`: "that Sam added milk to the list", "that milk is on the list"; the verbs are
  the row `placing_verbs`). Strict on purpose: "... to the calendar you wanted" asks for the calendar too.
* **A store the statement denies is not written to** (`_denied_places`). "I've added milk to your list, NOT YOUR CALENDAR" needs the list
  receipt only. The denials are the rows `negations` and `joined_denials`; one ends with its own store, so "not to your list BUT TO YOUR
  DIARY" needs the diary's.
* **What a removed thing is called belongs to it** (row `title_leads`, `_unaccounted`). "I've deleted the note CALLED Water the Ferns" is one
  removal. The name ends (`_behind_a_name`) at any
  joiner (`coordinators`, `long_coordinators`, `accompanying`) with a determiner or a word in lower case behind it ("... along with THE
  MILK", "... and MILK": a list removal too); in a name that opens with a capital, at any determiner with a word in lower case behind it
  ("... alongside THE MILK"); at its closing quote; and at a store's noun with a determiner of its own ("... next to your alarm"). "Salt and
  PEPPER" and "Water THE FERNS" go on with it. "Without the milk", "this morning" and "that you made" name no further thing.
* **Evidence of a completed write is a row written this turn.** A queued capture (`pending_capture`) backs a PROMISE ("I'll remember
  that") and never a completed clause (`Claim.done_kinds`). The capture runs after the reply, up to about a minute later, so no path
  can wait for it: the claim becomes `honest_pending`, which is true whether the capture then stores something or nothing. It is not
  counted as a failure (no `WRITE_CLAIM_BLOCKED`, no `claim_correction` note); its decision line says `action=pending`.
* **A removal claim needs a `forget` receipt** (`memory_forgotten.add`, `memory_retire`). What was removed is
  read by ONE classifier, `_removal_kinds`, which every removal path calls (completed, passive, in progress, promise, after a forget
  order, joined to another verb). It splits the object on "and" / commas and reads each conjunct by its OWN head noun, in this order
  (`_conjunct_kind`): a store's noun -> that store only ("the reminder about the ferns from my notes" -> `reminder_removed`); a piece
  of text or of talk (`own_things`) or a matter settled ("cleared that up") -> no store claim, on a forget order too; the container it
  came out of ("... on your calendar" -> that store, "... from the draft" -> none); "song" / "scene" standing alone -> that kind; then
  Zoe's memory. A quantifier or noun of knowing tied to a topic, or a clause of knowing ("all the information about <name>", "all I
  know", "what I was told"), is a `forget` on any turn. A bare thing ("the milk", "<name>") or a pronoun claims nothing in ordinary
  talk ("I've wiped the table") and is `removed` on a forget order. EVERY conjunct needs its own receipt. An "and" inside
  an item's own description (`describing`: about, with, for, from, of, on, regarding) stays in it (`_description`): "the note about tea and the weather",
  "the meeting with <name> and <name>" are ONE thing. The next thing begins where a part names its own kind with a determiner ("... about tea
  and the shopping list", "... with <name> and my 3pm reminder", "... and this alarm"; `_Lang.determining` is THE set of determiners, `singling` adds the
  counting words for a noun already known to name a kind), its own container, or goes on from a time with something else ("for five and the
  milk"). "Everything about <name>" is no item: "... and the milk" is a second thing there, and so it is behind a comma or "along with". Beside a store claim a bare thing is a list item,
  so the other's receipt cannot vouch for it (a name beside a forget is part of the forget). The forget order is the only thing the
  classifier takes from the person's words; the container is read from the reply. No verb skips a conjunct. "Forgotten" names the
  store (`forget`) only of its own first object and of a part that names none; a thing joined to it is read as after "removed", so
  "I've forgotten everything about <name> and the milk" needs a list removal too. Where no part is marked as memory ("I've forgotten
  that and the milk") the bare part is memory on a forget order and a list item without one. Another verb ("and deleted", "and also
  deleted", "and I've deleted") is another statement, see the next point; the kinds one statement removes stand beside the other's
  bare things. "I've forgotten the details
  about <name>" with no order is Zoe failing to recall. A
  forget can remove rows and leave no receipt (the ledger unconfigured or its write failed), so the replacement line says only that
  Zoe cannot confirm one, never that nothing was forgotten. About an earlier
  turn with no receipt left (30 min) the line is `honest_recap`: Zoe cannot tell.
* **What stands behind a removed thing is judged by an ALLOW-list, so a joining word nobody listed fails safe.** `_unaccounted` walks
  the words behind the head noun and accepts only what belongs to it: its own phrases ("about the ferns", "for five", "from your list",
  "to water the ferns", "you set"; `attaching`), a time, an ending that adds nothing (`harmless_endings`), its title in quotes or
  behind a colon. Whatever is left over is one more thing with its own receipt ("the reminder ALONG WITH / ALONGSIDE / ON TOP OF
  everything about <name>"), and a second claim verb is one more act ("along with DELETING ...", `_another_act`). To let a true reply
  through, add a harmless ending; never add a joiner. "Without ..." / "except ..." (`exceptions`) name what was NOT removed. The price
  is a few true replies replaced: "the reminder with the wrong time", "the meeting in the front room with the builder".
* **A cut ends no claim, and where a thing stands cannot change its kind.** Where a long sentence is cut into units, or an aside stands
  between ("..., as you asked, and ..."), the claim verb goes on with what follows (`carry_over`, `_goes_on`): the verb is put in front of
  it and the same reader (`_removal_kinds`) reads "I've deleted <thing>", so the second thing has exactly the kind and the receipt it has in
  that short sentence. There is no second reading by position; a property test holds this for every thing in the test files. Only
  a statement of its own ends the claim (`_own_statement`): a subject in front ("and I've added ...", "and you're all set") or a predicate
  ("and the meeting is still there"). A pronoun, relative clause or hedge INSIDE the thing ("everything I know about <name>", "the note
  you made", "the alarm you no longer need") is part of it. A thing with no joining word in front must also be accounted for to its end
  (", the meeting stays" is a statement). The kinds the units before removed go along (`_Mood.kinds`), so a bare "..., and the milk" is
  judged as beside them. A unit that goes on from a claim is held and read whole however late its words come (`_may_claim`). A verb this
  guard does not know behind such a thing ("and the note you made says six") cannot be told from the thing, and fails safe.
* **One receipt per claim.** "I've added it" names no kind; it stays a claim of its own beside others and they are COUNTED
  (`Claim.unnamed`), also over a cut (`_Mood.unnamed`, `said`). `_own_receipts` gives each named kind a receipt first, one of its own while there are
  enough, and wants one more real write for each unnamed claim; a queued capture or a device switch is none. "Saved it" (a verb and
  a pronoun, nothing more) claims nothing alone, but beside an unnamed claim it is one more. "Got that noted" (`_ACKNOWLEDGED`) speaks
  of the write just named. The same KIND claimed twice in a sentence still needs one receipt, as before.
* **What somebody else is quoted as saying is not Zoe's statement**, for every kind and mood. One rule, before a word is read (`own_words`,
  `_quotations`): a quotation with a subject and a claim word of its own, with who said it beside it (lexicon `quoting`: "The message SAYS",
  "..." is what Robin WROTE) reads as "that". A thing in quotes ('added "milk" to your list'), quotes around Zoe's own words and "I said" /
  "my sign says" change nothing. A saying verb with no speaker of its own keeps the one the sentence had (`_reports`, `before`): "I've added X
  AND SAID / TOLD YOU / WROTE '...'" is Zoe speaking, and what she says she said opens a statement of its own (`_breaks`). A lead-in ("on the card", "at five") never hides
  who is named behind it ("On the card IT says"), and "And" alone is nobody. A quotation that never closes is none: `guard_stream` holds what could claim in it until it closes or the turn ends.
* **A statement split off keeps what stood before its subject**: a condition is read from the unit's own text (`_note_offered`).
* **A denied second act is no claim.** A predicate that is given the subject in front keeps its denial (`_denied`): a word of `negations`, or a
  phrase of `joined_denials` ("without deleting ...", "rather than ...", "but no longer ..."), with only adverbs up to the verb, so "I've added X,
  not deleted Y" needs X's receipt alone. The denial also covers that verb's further objects over a cut (`_Mood.denied`), never the
  next verb. "Not only" / "not just" (`affirming_negations`) and "not without" deny nothing.
* **Whether a forget was ordered is not decided here.** `_is_forget_request` asks the forget route (`turn_forget.claimed` ->
  `forget_route.decide`) or `turn_forget.is_forget_turn`, and holds no words of its own. What the route does not claim ("forget the
  milk", "forget about <name>", "wipe everything about <name>") is no order here either: a bare "I've removed it" is then ordinary talk,
  while a removal that names what Zoe knew is judged on every turn.
* **One splitter, one reader.** A unit is split ONCE into statements (`_parts`) and each is judged by the same reader (`_read_part`),
  completed or promised, for every kind. Behind "and" / "plus" / "&" / a comma, words open a statement when they have a subject or
  a predicate of their own (`_opens`); without a subject they go on with the one in front ("I've added X and also deleted Y" is read as "I've
  added X", "I've also deleted Y"); without a verb they are more of the verb in front ("and the eggs"). The subject also goes on
  behind ";", a dash, "but", "then", "while" (`carrying_joiners`), behind an aside ("..., as you asked, and ..."), and over the cut a
  long sentence is judged in (`carry_over`); never over a full stop. What does not go on: somebody else's act ("and you deleted",
  "and Robin deleted"), what the person is told to do ("I'll remind you to buy X and delete Y", unless a forget was ordered), and a
  promise the person has to act for first ("tell me the day and I'll add it": `request_verbs`). "Added milk", naming no store, takes
  the one of its neighbour: any store from one that claims nothing ("I've opened your list and added milk"), only the list from one that does.
  `tests/test_write_claim_joined_statements.py` holds the cross product of claim kinds and joins.
* **A joined predicate that says it was not done is read with the words that say so.** A denied passive is a statement of its own
  (`_passive_denied`: "and the reminder was not / wasn't / will never be deleted"), and so is a wish, a try or a plan (`_only_meant`: the
  `blockers` that are no denial, or an infinitive behind a present verb: "and want to / plan to set a timer"). Neither adds a claim nor cancels the
  one in front. "Managed to set" and "went on to set" say it was done. Tests take every entry of these lists, so a new word is covered by itself.
* **One evidence table** (`write_receipts.BACKED_BY`): claim kind -> the receipt kinds that back it, read by every lookup. Each kind
  stands on itself; calendar / reminder and note / memory are one act under two names. "I've removed everything I had noted about
  <name>" stands on a `forget` only. A removal that names no target after a forget order ("forget what I said about the milk" -> "I've removed it") is
  the kind `removed`: any removal or forget backs it, a write never does.
* **A deferral that closes the claim's clause makes it a promise** (`_deferred`, `claim_deferrals`): "I've made a note of that, not
  yet" / "... later" / "... when I can" is held to the end of the turn and a queued capture backs it. A time inside what the note
  says ("that you'll call later", "to call her later") or that the thing is for ("for later") defers nothing.
* **Paths.** Every brain turn passes `brain_streaming` / `brain_oneshot`; `expert_dispatch._run_expert` (the recall expert) calls the core
  lane itself and guards its own answer. `tests/test_write_claim_truth_gaps.py` drives them and pins who may call a raw lane.
* **What the brain can really remove:** a list item (`list_removed`) and a memory or note (`forget`); it can also switch a device off
  (`device`). It has no tool to delete a calendar event, reminder, timer, alarm, routine or step, queue, playlist, scene, contact or journal
  entry, so such a claim is always replaced (`routine_removed`, `music_removed`, `scene_removed` have no writer); the code
  that does those answers in its own words, which this guard does not read, and records no receipt. A new brain tool that removes
  something MUST record its `*_removed` receipt.
* **Not covered.** A pronoun with no forget order ("I've removed it") is spoken; so is "I've removed the second step"
  with no routine named. A passive with a long subject (10 words or more: "The reminder about
  the ferns and the lawn and the shed has been deleted") is not read at all, as before. By rule, "the reminder about the ferns and the milk"
  is one reminder, so a list removal meant by "the milk" is not checked there. False ABSENCE ("I don't have any notes about <name>") needs a store read on the reply path. "I've noted that ..." stays
  an acknowledgement, not a claim. A contrast inside a passive SUBJECT ("The milk, not the bread, has been added") still cancels.

## Open (see `open-problems.md`, "False write claims")

The brain still sometimes skips an offered write tool - the guard makes that visible and honest, it does not make the model
call the tool. On the chat lane every add is deferred to the brain (`allow_writes` False); letting chat's fast path write, as
voice and Telegram do, is a separate decision. The change touches the voice path (`voice_tts.py`, `brain_dispatch.py`): it must be replay-gated before deploy.

## A tool call printed as text (2026-11-07, QA round 3b) - `src/text-tool-calls.ts`, `tool_text_guard.py`

The 4B brain sometimes PRINTS a call instead of making it: "chuck swim goggles on my to-do list" (a fresh session, the lists
group disclosed) came back as the reply text `add_to_list(item="swim goggles", list_type="tasks/to-do")`. llama-server returned
it as content, so there was no tool call, nothing was written and the user saw code. Two layers now:

* **The sidecar runs it** (`labs/flue-zoe-brain-2x/src/text-tool-calls.ts`, `ZOE_BRAIN_TEXT_TOOLCALL_RECOVERY`, default on;
  `off` restores the provider stream exactly). The provider stream holds the reply's lead only while it could still open
  `name(` (prose is released at its first non-identifier character). A reply that is exactly ONE call of a tool DISCLOSED to
  that round, with keyword (or one JSON object) literal arguments that fit the tool's schema, becomes a real tool call: the
  agent loop runs it with every normal gate (writes switch, replay isolation, untrusted turn) and the model answers from the
  result. Logged `TEXT_TOOLCALL_RECOVERED tool=<name>`. Anything else stays text.
* **zoe-data never shows the rest** (`tool_text_guard.py`, `ZOE_TOOL_TEXT_GUARD`, default on), in `brain_dispatch` beside this
  guard: a reply that opens with call syntax loses its call lines, and an empty remainder becomes "Sorry, that didn't go
  through on my end. Could you ask me that again?". Logged `TOOL_TEXT_BLOCKED tool=<name> replaced=<bool>`.

The list tools also stopped mapping an unrecognised `list_type` to `shopping` (the model sent "tasks/to-do" and "pharmacy
study list"; either would have landed on the HOUSEHOLD list): the sidecar passes the name through and zoe-data resolves it like
a spoken name (`intent_router._canonical_list_slots`): a to-do name is the member's own list, an unknown name is asked about.

## Contact delete (QA round 5, 2026-11-08) - receipt kind `contact_removed`

The brain said "I've deleted Tom from your contacts" after a `people` SEARCH call; the contact was still there. No tool can
delete a contact (contacts are soft-deleted only from the People page), so the claim can never have a receipt. `contact` is an
`other_targets` word (a contact ADD is another writer's claim and stays untracked), so the delete verb fell through the target
check. `write_claims.json` now has `removal_only_targets` (`contact` / `contacts`; es `contacto(s)`): a REMOVAL verb with one of
them claims `contact_removed`, which nothing records, so the claim is always replaced with the `honest_by_kind` line ("I can't
delete a contact yet, so they are still in your contacts. You can remove them from the People page."). An add, an offer
("want me to delete...") and a refusal are not claims. If a real contact-delete tool is ever added it must call
`write_receipts.record(user_id, "contact_removed", ...)` after the row is soft-deleted, and this line can go. Pinned by
`tests/test_qa5_memory_fixes.py`.


## A queued capture is an honest memory claim (QA round 6a, 2026-11-08)

The first self-introduction ("Will you remember me?", a family intro) was answered "I didn't manage to save that" while the rows
landed ~70 s later: the brain's "I'll remember that" had no `memory` receipt because the save is the POST-turn capture (regex
extractor, turn digest, person extractors), which runs after the reply. `write_claim_guard.note_pending_capture(user_id, text)` is
called where the turn begins (`brain_dispatch._claim_guarded` / `_claim_guarded_text`) and records a `memory` receipt with source
`pending_capture`, so a memory or note PROMISE on a turn the capture will read is honest (a completed claim is not: see "Written, not queued"). Nothing is recorded for a guest or
unrecognised voice (no durable memory pass runs), an off-the-record turn, a forget turn (it gets the forget line), a recap question
("did you save ...", which asks about earlier writes) or words shorter than the digest reads (4). It never vouches for a list,
calendar, reminder or forget claim. If the capture then fails it is counted and logged (`memory pass ... FAILED`), as before.
Pinned by `tests/test_qa6a_memory_fixes.py`.

## A write that happened is never followed by "try again" (2026-11-29) - `honest_fallback.py`, `ZOE_TURN_HONEST_FALLBACK`

The mirror image of a false claim: a brain tool really wrote (a list add, a reminder, a switch), then the lane died or returned
no text, and the person heard "... Can you try that again?" - so they asked again and the write happened twice. Flag-dark
(default off: nothing is wrapped and the stream object is main's).

* **Where**: after the write-claim guard, at the same seam (`brain_dispatch._claim_guarded` -> `_honest_guarded`;
  `brain_oneshot` -> `_honest_text`), and once more where the voice route would speak its own `turn_failed` line on an empty or
  timed-out non-streamed brain reply (`routers/voice_tts.py`, via `honest_fallback.voice_line`, which finds the turn's
  `TurnStart` and tool sentinels by user + session). The replay harness is never wrapped (`replay_isolation`, `replay-` panels).
* **When**: only when the reply ends EMPTY or is exactly the `brain_unreachable` sentinel (equality; the Flue outcome sink is not
  reachable from this seam). Text is held only while the reply is still a prefix of that sentinel, so a real reply passes in its
  own pieces; sentinels are never held.
* **What**: this turn's receipts (`write_receipts.since` with the turn's `TurnStart` - its own plus unstamped tool-dispatch
  ones; `pending_capture` is not a write) become one line from `voice_phrases.json` (`honest_*`, one sentence per kind, then
  `honest_lost_rest`). The item is named only when a read of EVERY row of that kind for that user (list item on the user's own
  or a `family` list, the user's own event / reminder / note) returns within 200 ms (`NAME_READ_BUDGET_S`, failure branch
  only); else the kind-only line. A device receipt names the entity ("the porch lamp"). No receipt but a write-shaped tool
  ran (`WRITE_TOOLS`; `journal` / `people` only for `action=create`): `turn_maybe_partial` ("I may have done part of that.
  Please check before asking again."). Neither: unchanged. Logged `TURN_HONEST_FALLBACK action=receipts|maybe_partial`
  (kinds and counts only). Never re-runs the brain or the write.
* Not covered yet: the voice route's EXCEPTION fallback (a raised brain call), the streamed voice path's error frames, and
  the chat / LiveKit `turn_failed` lines. Pinned by `tests/test_honest_fallback.py`. Voice path: replay-gate before deploy.

## Every kind, one table (live test, 2026-12-06)

A typed-chat run on demo users caught false list / reminder claims but passed, with no tool call and no kernel action: a journal
entry "added" (`journal` was an untracked `other_targets` noun), a calendar event "moved" / "rescheduled" (no change verb existed), two
forgets ("I've taken out the detail" - no target noun; "Done - I've forgotten." - the verb needed a particle), "I'm setting the aircon
to 23" (no device noun for `set`), and bare promises ("I'll start a new list ...", "I'll set it"). On a later, unrelated turn the brain
re-narrated the previous reminder claim and the guard answered "I didn't manage to add that".

What changed, all in `lexicons_data/write_claims.json` unless named:

| kind | recognised by | evidence (receipt kind, this turn) | no tool at all -> |
|---|---|---|---|
| list / list_removed / reminder / calendar / note / memory / forget / timer / device | as before | as before | - |
| journal | target nouns `journal`, `entry` (a `fallback_kinds` kind) | `journal` (`routers/system.py` `intent_dispatch`, on the executor's confirmed result: `_RECEIPT_ON_SUCCESS`) | - |
| calendar_changed / reminder_changed / timer_changed / note_changed | `action: change` verbs (`moved`, `shifted`, `rescheduled`, `changed`, promise `move` ...; `unless_next` keeps "moved on" out) -> `change_kinds` | the `*_changed` receipt (no brain tool makes one yet, so today every such claim is unbacked) | `cant_by_kind` |
| calendar_removed / reminder_removed / timer_removed | as before | as before | `cant_by_kind` |
| forget | also `taken out the detail` (`removal_only_targets.memory`) and a bare "I've forgotten." on a forget turn | `forget` | - |
| device (set) | `set` / `setting` + a device noun (`fallback_kinds`: "a reminder to check the heater" stays a reminder) | `device` | - |
| message | `sent` + message noun, `texted`, promise `text` / `send` | `message` (no writer yet) | `cant_by_kind` |
| music | `playing`, `queued`, promise `play` | none yet | LOG ONLY (`log_only_kinds`): "now playing" also describes |

"Can't yet" is data: `_kind_tools` maps a kind to the brain tools that could make it; when none is in `self_model_registry.json` the
claim gets `cant_by_kind` ("I haven't changed your calendar - I can't move or change events yet."), otherwise `honest_by_kind`. Adding
the tool flips the line. An imperative request naming one kind ("set the temperature to 23") supplies the kind of an untargeted promise
("I'll set it.") the way a deferred fast-path write does.

Cross-turn: the guard remembers, per session, the areas of the claim it last replaced and a HASHED fingerprint of its content words
(30 min; no words kept). A later claim of only those areas that repeats mostly the same content (>= 60%), on a turn whose words name
none of them and that is not a short yes ("and bread" after a replaced milk claim is new content and is replaced as usual) ("yes please" answers the retry offer and is judged as usual), is
dropped silently (`action=dropped`); the honest line is said only if nothing else of the reply is left. Every judged claim logs
`WRITE_CLAIM_DECISION kind=... claim=done|promise evidence=yes|no action=kept|replaced|logged|dropped`, never a word of the turn.

Still open: a follow-up question answered from the false claim in the chat history ("when is my check-up?" -> the false day) is a
recall problem, not this guard's. Pinned by `tests/test_write_claim_kinds.py` (per-kind table, the live cases, the cross-turn case,
two negative controls, a 44-reply truthful corpus).
