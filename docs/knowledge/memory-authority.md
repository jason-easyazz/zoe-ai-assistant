---
type: Reference
title: Memory authority - who said it decides who may change it
description: Every memory row carries a ranked provenance class; a write below the user classes can never supersede, archive or contradict a row that outranks it - it becomes a disputed candidate. The class, the allow-list, the choke point, the anchoring rule, the 14 retire-capable paths (covered vs follow-up), the rollout flag, the backfill, and the tests with their negative controls.
tags: [memory, authority, provenance, incident, flags, mempalace, people-graph]
timestamp: 2026-10-05T14:00:00Z
---

# Memory authority

Directive (owner, 2026-10-05): *"The memory needs to be flawless ... Samantha doesn't have
dementia, neither can Zoe."* Rule: **model inference must never supersede or contradict a fact the
user stated themselves.** Audit that found every writer: `docs/research/memory-fidelity-audit-2026-10-05.md`
(PR #1867) - this change is its P1.1 and P1.2 (P1.3 and P2 are follow-ups, below). The identity half
(a nightly-digest pass wrote the wrong name) is PR #1866 and is kept as the special case.

## The incident class

The nightly digest read a day transcript holding a speech-to-text fragment that named a third person,
the extractor asserted a fact about the owner from it, and its contradiction pass called
`MemoryService.review(edit)`. That **superseded a row the owner had stated** and **copied the old row's
`source` / `session_id` / `user_turn_id` / `source_excerpt` onto the model's text** - so the polluted row
looked like a regex write from a real conversation. No path checked who wrote the row it retired.

## The classes (`memory_authority.py`)

| Rank | Class | Which writers (allow-list; anything not listed is rank 0) |
|---|---|---|
| 6 | `operator` | `operator`, `operator-cleanup`, `identity_audit`, `admin`, `system`, `samantha_live_cleanup` |
| 6 | `curated` | `curator` - ONLY `memory_curation` (caregiver curation, memories-space P7, [record](memory-curation.md)). Changed only by power >= 6 (a curator or an operator): never by the member's own sentence or review UI (owner D9); a contradicting remark is held as `disputed`. An adult's opt-out restamps their curated rows `user_stated` (`curated_released`). Its `authority` stamp is `user_stated` (the GUARDIAN stated it; person-centred memory D1/D7, 2026-11-03), not `user_confirmed` |
| 5 | `user_confirmed` | the review UI (`review_ui`), the account acting on its own rows (`actor == user_id`: REST edits, intent handlers, MCP), the user approving a candidate |
| 4 | `user_stated` | the person's words typed or dictated (`voice_fact`, `proposal`/`manual` - the proposals route passes `origin="proposal"` whatever label the client sent, `conversation_correction`, `chat`, `skybridge_action`, `note_*`, `journal_*`, `person_created/updated`) and deterministic extractors over the user's turn (`chat_regex`, `chat_regex_fallback`, `voice_regex`, `conversation`, `voice`) - a DIRECT statement |
| 3 | `user_stated_derived` | a MODEL writer's fact that the user's OWN turn supports (below) - the person's words, paraphrased by a model; when a per-turn writer's turn PLAINLY entails it, basis `verbatim_user_span`, with `user_stated` power |
| 2 | `user_unverified` | a voice-lane SELF-fact whose speaker the speaker-id did not confirm (`speaker_verified=False`; the voice-lane writers `voice_fact`, `voice_regex`, `voice`, `voice_turn_digest` only). **Wired (P1.3, see "The speaker verdict" below)**: a panel with the speaker gate ON reports it per turn; a panel with the gate off or in W5 shadow mode reports nothing (`None`) and **every panel write there is still a direct user class** - a guest, or another member, speaking to a panel bound to the owner can overwrite the owner's rows (not operator rows) until the gate is switched on |
| 1 | `model_from_turn` | `turn_digest`, `voice_turn_digest`, `person_extractor_llm`, `brain_tool`, `mcp` (every MCP review / forget call passes `origin="mcp"`; the account is only the acting member), `zoe_agent`, `decay_sweep` - when the turn does not support the fact |
| 1 | `external_source` | `external_source` - a fact a connected account's provider gave (contact card, calendar, mail; feed plumbing Stage 0, [record](connected-accounts.md)). Authority `inferred`; never supersedes `user_stated` / `user_confirmed` and is superseded by them; must carry `external_source_ref(kind, account_id, external_id)` (a pointer, never words; `ingest` / `review(edit)` take it as `source_ref=` and refuse the write without it); becomes `user_confirmed` only when the member accepts it |
| 0 | `model_from_transcript` | `digest`, `idle_consolidation` (unsupported), `consolidation`, `synthesis`, `music_digest`, the emotional pass, `profile-analysis`, `hindsight_retain_candidate`, **any unknown writer** |

Each row also gets `authority` (the owner's three-way view: `user_stated` | `user_confirmed` |
`inferred`; a derived row shows as `user_stated`), `authority_class`, `authority_basis` (why), `origin` (the real writer - finer than the lane
`source`; `person_extractor_llm` writes under `source="conversation"`), `turn_ref`, and `model` for LLM
writers. Stamped in **every** mode.

## The rule - one choke point (`MemoryService`)

* **May a write override a row?** Yes if its class is a **DIRECT user class (rank >= 4)** - a later
  statement of the person's always wins, even over a row they once approved (the one place the rule departs
  from the audit's literal `rank(writer) >= rank(target)`, so a typed correction can replace a
  `user_confirmed` row) - or if `rank(writer) >= rank(row)` (same class = newer wins; a higher class always).
  A **model's paraphrase of the user (`user_stated_derived`, rank 3) never overrides a direct statement**:
  both would otherwise read "user_stated", the newer would win, and a mis-paraphrase of an older sentence
  in a day's transcript could overwrite what the person said later. It does beat model classes and other
  derived rows. Cost, stated plainly: a change the person made that ONLY the turn digest captured (no
  regex/typed write) parks as a candidate instead of superseding at once - UNLESS their own turn plainly
  entails it (next-but-one section: it then updates at once) - and is then ASKED about (next
  section) - so re-run the bar's S2 (Dunedin -> Hobart) / S10 before relying on it. A spoken sentence
  never undoes an OPERATOR row (it takes the review UI or an operator). Below that it is held back.
* **Held back = a `disputed` candidate.** `ingest` stores the fact with `status=disputed`,
  `contradicts_id=<row>`, `authority_blocked=true`; `review(edit)` leaves the same candidate and returns
  `None` (every caller already treats `None` as "supersede refused"). `disputed` is a blocked-read status,
  so a candidate is never recalled. Log (labels only, never text):
  `AUTHORITY_BLOCKED writer=<name> kind=<attr> action=<ingest|edit|rewrite|archive|supersede|approve>`.
  `kind` is a closed vocabulary (`name birthday age home work relationship pet health preference other`).
* **Where:** `ingest` (a contradicting fact), `review` edit / archive / reject / approve (an automatic
  actor cannot approve a candidate raised against a row), `supersede_by` (the SUCCESSOR's class decides:
  the implicit-supersede passes), `archive_duplicate` (the weekly merge). `sweep_soft_archive` goes through
  `review(archive)` so the decay sweep (`decay_sweep`, rank 1) can no longer archive a never-recalled row
  the user said.
* **Contradiction** = same subject + same attribute + a different value (`memory_authority.conflict_kind`
  on the shared reconciler's attribute matcher and `memory_supersede`'s subject/home/change-cue matchers),
  or a stated END of it ("no longer works at X"). Pure restatements by a lower class are refused quietly
  (`action=rewrite`, no candidate).
* **A supersede records the NEW writer.** `review(edit)` no longer copies `source`, `session_id`,
  `user_turn_id`, or - for a writer below the user classes - `source_excerpt`; it stamps the editor
  (`source` is the editor's lane label when on the allow-list, else `review_ui`; `origin` is always the
  exact actor). Callers pass `session_id` / `turn_ref` of the new write.
* **The user resolves it.** A person approving a candidate (`review(approve)` by a user class) makes it
  `user_confirmed` and **retires the row it disputed**; rejecting it keeps the row and the candidate is
  not resurrected by the next extraction.

## Your own change of mind updates the record (ZMB C1 / C5)

A per-turn model writer (`turn_digest`, `voice_turn_digest`) reads ONE user turn. When that turn **plainly
entails** the fact it proposes - `memory_authority.entailing_span`: one verbatim sentence of the turn that
`supports()` accepts, with the speaker first (the first-person word comes before the claim: "I moved to
Hobart", "I no longer see Dana", "my dentist is Priya now"), no hedge or report in it ("I think", "probably",
"came up", "Dana said"), about the speaker, from a speaker the lane did not reject (`speaker_verified` is not
`False`) - the write is stamped `authority_class=user_stated_derived` with `authority_basis=verbatim_user_span`
(the honest provenance: a model wrote it) and carries **`user_stated` power and standing** (`Resolved.promoted`;
`row_class` reads it back as `user_stated`). So it lands approved, the nightly conflict pass retires the older
row (history kept, `invalid_at`), and recall serves the new fact: the owner changing their mind needs no
confirmation.

The paraphrase-drift concern ("a model's paraphrase can drift from what was said") is answered by the
entailment test, not by rank. A paraphrase the turn does not plainly entail - a different value, a
hypothetical, a hedge, a relative's move, a report, the opposite polarity or tense, or a claim that leads
while the speaker trails ("Hobart is where I live now") - stays `user_stated_derived` rank 3 / `model_from_turn`
and parks as a `disputed` candidate exactly as before. The whole-day writers (`digest`, `idle_consolidation`)
are **not** promoted: a transcript has no single turn to quote, and the 2026-10-05 incident class stays walled.
The identity wall and the third-person rules are untouched (a name is still the account's; a fact about
someone else is never given the owner's power).

## An unverified speaker's self-fact is a candidate (ZMB I2)

When the voice lane reports `speaker_verified=False`, a self-fact (`User lives in ...`) is class
`user_unverified`. `MemoryService.ingest` now stores it **`pending`** (a candidate the owner confirms in the
review queue; approving it makes it `user_confirmed`), not `approved`, so it is never recalled and never
served as "you told me" (the prompt packet drops `pending`). A dispute keeps its stronger `disputed` status;
a fact about someone else is unchanged; `shadow` mode only logs `UNVERIFIED_SELF_FACT_PENDING`. The verdict
itself is now sent by the voice daemon when the speaker gate is ON (P1.3, see "The speaker verdict" below); with the gate off or in shadow mode nothing is reported and this stays dormant.

## Every row written from a user turn carries its evidence (ZMB A3)

`MemoryService` stamps `source_excerpt`, `user_turn_id` and the authority class at the write boundary
(`memory_authority.turn_evidence`). The caller's value always wins; the gaps are filled only from evidence that
is the user's by construction: the teach lane (`voice_fact`, `review_ui`, `explicit_teach`) takes the user's
turn (`anchor_text`) or the taught text; a model writer whose anchor the user's turn supports takes the
verbatim supporting sentence (`supporting_span`); the id is a stable content id of that evidence (`fact-...`
for the teach lane, `ut-...` otherwise). The teach path (`expert_dispatch.store_fact`) now passes the spoken
words, the nightly digest passes the verbatim sentence and the `chat_messages` id of the turn it read
(`memory_digest.Transcript.turns`, `locate_turn`), and `review(edit)` by a model reading a user turn keeps the
turn reference as `user_turn_id`. A row no user sentence supports gets no invented evidence.

## A held-back write is asked about, not lost (`memory_disputes.py`)

* `GET /api/memories/review` lists `disputed` candidates (`dispute: true`) beside the text they dispute
  (`contradicts_text`). A held-back `review` answers 409, not a crash (same for MCP).
* `run_turn_digest` turns the candidate it just produced - and, on later turns, the one whose topic the
  message touches - into ONE offer through `pending_suggestions` (`action_type=memory_dispute`):
  "Earlier you told me X and I've just heard Y - which is right?". **Yes** (`execute_suggestion`)
  approves the candidate (-> `user_confirmed`, retires the row it disputed); a dismissal rejects it.
* `expire_stale` (weekly pass) resolves an unanswered dispute after **30 days** to a logged
  `STALE_DISPUTE` (`status=rejected` + review note); the disputed row keeps standing; nothing is deleted.
* Short elliptical answers ("no, Perth now", "it's Alex") are read with the assistant question they answer
  (`prompt_text` - context only, never evidence; `memory_digest.prev_assistant_question`, personal-attribute
  questions only). First-person present / change shapes ("I'm 41 now", "I started at Acme", "I'm in Perth
  now") name their attribute without its noun and are recognised.
* The brain's `remember_fact` (`brain_tool`) carries the user's latest turn as `anchor_text`
  (`memory_digest.latest_user_turn`); when that turn is an explicit "remember / note that ..." that
  supports the fact the person is dictating through the brain (`origin=explicit_teach`, a direct
  statement), so "remember that I live in Perth now" changes the home; otherwise the paraphrase stays
  rank 1 and the reply says it is waiting to be confirmed.

## How a model writer earns `user_stated_derived` (`supports`)

The caller passes the user's OWN turn text as `anchor_text` (user turns only - never assistant text;
defaults to `source_excerpt`). The fact is supported when ONE user sentence (or two adjacent ones of the
same turn - never across turns) holds all its value tokens (names, numbers, places), the attribute cue it
names (name / where they live / work / age / birthday / a liking / an allergy, with synonyms), most of its
other words, and - for a fact about the user - the user speaking in the first person. So `uh Casey is
coming over, I think` does not support `User's name is Casey` (no name cue), `Casey moved to Perth` does
not support `User lives in Perth` (no first person), and `my dog is Teddy` / `uh Rex is coming` on two
turns does not support `User's dog is Rex`. Dates are normalised day-first before matching. The window must also be the user's own AFFIRMATIVE
statement: a question, a wish / hypothetical, a negation the fact does not share, `used to` the fact does not
share, and a possessive of ANOTHER PERSON ("my sister lives in Perth", "my wife's birthday") are all
rejected unless the fact itself names that relation.

P1.2 (digest): `_EXTRACTION_PROMPT` now asks for `{"fact","type","quote"}` - the user's own words, verbatim.
`memory_digest.fact_anchor` uses the quote only if it is a verbatim span of the user turns (a hallucinated
span leaves the fact unanchored), and falls back to the whole user transcript only when the model returned
no `quote` field. Idle consolidation now sends **user turns only** to the extractor (it fed the assistant's
lines too) and anchors the same way. The weekly merge **archives identical duplicates** (keeper = strongest
class, then confidence) instead of rewriting the weaker row - `archive_duplicate` - and leaves a merely
similar row alone.

A third-person name that the identity wall drops (`User's name is <X>`) and that merely appears in the
user's text becomes a **pending PERSON candidate** ("<X> was mentioned in conversation ...",
`person_pending`), never a user attribute. If the user did say it is their name, nothing is created.

## The 14 retire-capable paths (audit section 2.2)

| Path | Covered here? | How |
|---|---|---|
| W1 regex extractor | yes (user class; may override) | `chat_regex` etc. = `user_stated` |
| W2 turn digest | yes | `model_from_turn`, `user_stated` only if the turn supports it |
| W3-edge relationship-graph supersede | yes | migration 0037 stamps edges (`authority`, `origin`); an inferred writer cannot close a user-stated or unstamped (legacy) edge - it leaves a candidate (`contradicts_id=edge:<id>`) |
| W4 LLM person extractor | yes | own `origin=person_extractor_llm` (was indistinguishable from the regex half); a blocked fact is not written to the structured people tables either |
| W6a nightly contradiction judge | yes | `review(edit)` with the verbatim quote as anchor |
| W6b nightly reconcile update | yes | same call |
| W8 idle consolidation | yes | user turns only + anchor |
| W9 weekly merge | yes | `archive_duplicate`, no rewrite |
| W10 weekly contradiction judge | yes | `consolidation` = rank 0 |
| W11 write-time implicit supersede | yes | `supersede_by`, successor's class decides |
| W12 nightly implicit-conflict pass | yes | same |
| W16 decay archive | yes | `decay_sweep` = rank 1 |
| W20 voice teach | yes (user class) | `voice_fact` |
| W22 MCP `memory_review` / `memory_forget` as the user | yes | `mcp_server` passes `origin="mcp"` (rank 1) on every review and forget call; the account stays `actor` (audit). An MCP edit, archive, reject or candidate-approval cannot touch a row the person said; the tool answers "held back" instead of crashing. `memory_forget` is ROW-LEVEL by design (one row, no entity cascade): its description and answer (`scope: row`, `cascade: not_run`) say so, a person-typed note is refused, and an entity forget is not an MCP tool at all - it stays the member's own words (`memory_forget_entity`, the full cascade) |
| `person_merge.merge_person` (closes / re-points people rows + edges) | yes | a USER/admin action enforced at the entry point: a named writer below the user classes is refused (`AUTHORITY_BLOCKED ... action=merge`); the REST endpoint passes `actor=<account>`; nothing automatic calls it |

### The speaker verdict (P1.3): voice turn -> `speaker_verified` -> every write the turn causes

The Pi daemon (`scripts/setup/zoe_voice_daemon.py`) adds ONE optional field to `/api/voice/turn` and
`/api/voice/turn_stream`: `speaker: {"verified": null|false, "member": <id>|null, "score": <float>|null}`
(beside the legacy flat `voice_user_id` / `voice_score`). zoe-data (`routers/voice_tts.py::_speaker_verdict`)
turns it into `speaker_verified`, **decided by the server, never by the panel**: `True` only when the claim
passes the server's own gate (`ZOE_SPEAKER_ID_THRESHOLD` + the member's current consent) - a `verified: true`
on the wire is ignored; `False` when the gate ran and did not confirm (a scored claim the server refused, a
revoked consent, or the daemon's `verified: false` = "scored, nobody matched"); `None` (today's behaviour,
byte for byte) when there is no `speaker` block - the gate is off, in W5 shadow mode (the default: scored and
logged, never attached), errored, or the caller is not a device token. The verdict rides `_run_voice_memory_passes`
-> `extract_and_ingest` (`voice_regex`: ingest + the correction `review(edit)`) and `run_turn_digest`
(`voice_turn_digest`), and `fast_tiers` -> `expert_dispatch.store_fact` (`voice_fact`); only a verdict is passed on
(no verdict = the exact call the lane always made). Classes: verified -> `user_stated`; unverified self-fact ->
`user_unverified` (rank 2: stored, never supersedes the owner, held back as a `disputed` candidate when it
contradicts a row outranking it); a later verified statement supersedes it (rank 4 >= 2); no verdict -> unchanged.
Third-person facts (the two person extractors) are not self-assertions and never change class. The recall packet
labels an unverified row `(someone at the panel said this; speaker not confirmed)` and never quotes it as "you
said". **Known residual**: the brain's `memory_store` tool (`brain_tool`, `origin="explicit_teach"` on a "remember
that ..." turn) crosses the Flue sidecar process boundary and does not carry the verdict - an unconfirmed voice
that says "remember that I live in X" is still a direct statement there. Pinned by
`services/zoe-data/tests/test_voice_speaker_verdict.py`, `tests/unit/test_voice_daemon_speaker_verdict.py` and
ZMB cells `A6.panel_unverified.*` / `A7.panel_unverified_kept.*` (control `speaker`). Enabling the gate
(`SPEAKER_ID_ENABLED=true`, `SPEAKER_ID_SHADOW=false`) with nobody enrolled makes EVERY panel self-fact
`user_unverified` - enrol first; the shadow-week numbers (docs/research/speaker-gate-step1-results-2026-10-05.md)
say the gate is not yet fit to enforce.

Not in this PR (follow-ups): ~~**P1.3 speaker gate**~~ (done - "The speaker verdict" below); the `used to love <city>` cue false positive (P2.1); durable forgetting; REM/deep-sleep raw
upserts; a UI card for the dispute offer (it reaches the brain as an offer line like every other offer).
`_write_relationship` has one production caller (`process_text`, regex over the user's turn); it now passes
the caller's real class (`_edge_authority_for(source, text)`), so a model-sourced call cannot close a
user-stated edge.

## Affective records: the whole household, never guests (`ZOE_AFFECT_CONSENT_GATE`)

**Owner product decision, 2026-10-05:** Zoe keeps emotional context (`emotional_moment` rows and affect
metadata on facts) for EVERY household member INCLUDING children, and NEVER for guests; no stored consent
row is required. This overrides the "children never" rule in `docs/governance/emotional-safety-note.md`
(section 6 holds the decision) and the opt-in default PR #1868 introduced. Enforced at the same choke point
(`MemoryService._affect_allowed`, in `ingest` and `review(edit)`): an `emotional_moment` row is not
stored (`AFFECT_NOT_STORED`), and a feeling carried in an ordinary row's metadata (`affect` / `valence` /
`intensity`) is stripped (`AFFECT_STRIPPED` - the fact stays, the feeling does not; the sentence itself may
still name a feeling). The strip applies to `review(edit)` too: a feeling in the edit's `metadata`
(the turn digest's update path) is dropped when the gate refuses, and a feeling the superseded row carried
is not carried forward.

Modes (`memory_authority.affect_gate_mode`, per-call env read):

* `household` (**DEFAULT**, env unset): every member including minors; guests refused; an unknown or failed
  `member_modes` lookup refuses (closed). A person with no `member_modes` row is a member if they are a real
  account, i.e. not a guest sentinel (`user_filters.GUEST_USERS`: `guest`, `anonymous`, `voice-guest`,
  `voice-daemon`, empty - the kiosk guest resolves to user id `guest` / role `guest` in `auth.py` and
  `routers/panel_auth.py`).
* `members`: adult members only (a member flagged minor is refused), no stored consent, a failed lookup
  fails open with a warning. Explicit stricter option.
* `optin`: adult members with a stored persona mode (`member_modes` row = the consent record); fails
  closed. Explicit stricter option; an unrecognised value (a typo) also lands here, never on the default.
* `off` (`0` / `false` / `no` / `off`): no gate.

**Operator step after the household-default PR merges:** the live env pin `ZOE_AFFECT_CONSENT_GATE=members`
is removed so the default (`household`) applies and children's emotional context is kept.

## `ZOE_MEMORY_AUTHORITY` - `enforce` (default) | `shadow` | `off`

Read per call. `shadow` logs `AUTHORITY_WOULD_BLOCK` and changes nothing; `off` disables the wall.
Provenance stamping and the "an edit stamps the editor" fix are **unflagged** (they are pure correctness
and the wall depends on them). **Default `enforce`, argued:** the only thing the wall ever does is park a
MODEL's overwrite of something the user said as a `disputed` candidate - lossless (the text is kept),
reversible (approving it applies it) and invisible to recall - while a writer that has the user's turn earns
`user_stated` through `supports`, so what the user said is never refused. `shadow` default would leave the
incident class open for a week on a box whose only user is the owner. **Shipped `enforce` because** the findings that made it unsafe are fixed with tests: the anchor cannot be
satisfied by a relative's / negated / questioned sentence, the owner's reviewed rows are protected, the
idle-consolidation supersede is one operation, held-back writes are visible, asked about and expire logged,
and an explicit "remember ..." carries its turn. **Not measured:** the bar and the
replay gate were not run (the box is RAM-starved); the operator should run the Samantha bar (S2, S10,
S20-S22) and watch `AUTHORITY_BLOCKED` / `AUTHORITY_WOULD_BLOCK` for a night before relying on it, and flips
to `shadow` with one env line if a legitimate update is being parked. Voice-gate: none of the changed files
is in `voice_gate_check.VOICE_PATH_PATTERNS`.

## Two timelines on every row - temporal validity (`memory_temporal.py`, audit P2.1)

Every row says WHEN IT WAS TRUE as well as WHEN ZOE LEARNED IT. No flag: the stamp is a pure addition;
`ZOE_MEMORY_IMPLICIT_SUPERSEDE` stays what it was, the policy switch for whether a changed fact retires the old one.

| key (epoch seconds, UTC) | meaning | written |
|---|---|---|
| `added_ts` (= `learned_at`) | when Zoe learned it; never rewritten | every ingest |
| `valid_from` + `valid_from_basis` (`stated` / `captured`) + `valid_from_precision` (`year`/`month`/`day`, stated only) | when it became true: the event time the person SAID ("since 2018", "I moved last March", "for five years"), else the capture time | every ingest / edit |
| `valid_until` (+ precision) | when the person says it stops ("until June"); exclusive | only if stated |
| `invalid_at` (+ `invalid_at_precision`) | when it stopped being true: the successor's `valid_from` (never before the row began, never after its own `valid_until`); an archive stamps "now" | every supersede (`supersede_by`, `review(edit)`) and every archive; the row is KEPT |
| `expired_at` | when Zoe stopped believing it (the transaction time of the retirement) | with `invalid_at` |
| `said_at` | when the person SAID it, for a row that reached the store later than that (also the row's captured `valid_from`, and the reference for a relative phrase - "yesterday", "last March" - read on the HOUSEHOLD's calendar, `ZOE_TIMEZONE`; an unstamped row keeps the capture instant on the UTC calendar, as before); absent = learned as said, so `added_ts` is the said time | the pendant approval (`omi_review_apply.said_at`: the recording's day + time), the nightly digest (`memory_digest.turn_said_at`: the turn's time) |

* **A pair is ordered by when each was said, never by arrival alone** (with `ZOE_MEMORY_IMPLICIT_SUPERSEDE` on; off, every path below is main's: arrival order, no `said_at` stamped by the pendant or the nightly digest, no time veto). `memory_temporal.said_time` (`said_at`, else `added_ts` /
  `added_at`) orders the nightly conflict pass, the weekly contradiction pass and the nightly digest's choice of the row to supersede (`memory_supersede.survivor_key`: authority first, `memory_authority.row_rank`, the ranking `review(edit)` and `supersede_by` apply; then `said_order_key`: said time, then arrival, then id; so a late-approved confirmed statement still retires a later inference and time decides only between rows of equal authority);
  with `ZOE_MEMORY_IMPLICIT_SUPERSEDE` on (off = main: no time veto; only a successor carrying `said_at` reads the flag), `supersede_by` refuses a successor said BEFORE the row it would retire (`SUPERSEDE_ORDER_REFUSED`) unless the successor strictly outranks it or both rows come from the same user turn (`_same_turn`: the turn digest enriching its own turn's regex row), and the nightly digest drops a
  fact that a row said after its turn contradicts (`guard_said_before_current`, `memory_digest.later_row_wins`: only with `ZOE_MEMORY_IMPLICIT_SUPERSEDE` on, since only then are live rows stamped and a same-turn row is not "later"; and only when that row has at least the authority the fact would be written with, so a later inferred row never drops what the member said; a row with no `said_at` counts at its arrival, with no invented lag, unless a live writer minted it from that same turn (`memory_temporal.same_turn` / `memory_digest.same_turn_row`, matched on the turn's WHOLE saved message, `memory_digest.turn_source` / `Transcript.sources`, never on the words left after `own_words` cut quoted or pasted text: the turn's regex row is the same statement; the pair passes and the sorts (`said_order_key` with `turn_said_times`) give the turn's rows one said time, so arrival decides between them as on main); with the flag on the digest weighs EVERY contradicting row search returns before writing anything, and supersedes only the one said latest (`said_order_key`), never the first in search order; with `ZOE_MEMORY_IMPLICIT_SUPERSEDE` on, the live turn digest stamps `said_at` on every row it writes: the saved time of the user's message when `routers/chat.py` passes it (`turn_at`), and `routers/voice_tts.py` passes the moment the turn arrived and its user message was saved (`turn_at`; the voice turn reads the flag once, at arrival, and hands the answer to the digest as `implicit_on`), else the digest's own start for any caller that passes neither. Held-observation, emotional-moment, weekly-consolidation, synthesis and music writes are not stamped: no single turn time exists there). Authority stays above time: an inferred row said later still never retires a stated one. A restore keeps the
  said time through `captured_at` (arrival is backdated to it).

* **Half-open**: a row is true on `[valid_from, min(invalid_at, valid_until))`. A successor's `valid_from` IS its predecessor's
  `invalid_at`: no gap, no overlap. If the person states a start earlier than the old row began ("... since 2020", learned in 2026) the old
  row's interval is empty, never inverted.
* **An event time is only ever read from the person's own words.** `MemoryService._validity_span` hands the parser the source excerpt
  (else the fact text) ONLY for a `user_stated` / `user_confirmed` write; a model writer (`turn_digest`, `digest`, `brain_tool`, ...)
  and a `user_stated_derived` paraphrase get the capture time (basis `captured`). `parse_validity` is deterministic (stdlib +
  `date_locale`, day-first numeric dates), ties a phrase to the right fact when one turn holds several, and ignores a start in the
  future ("I'll move in March 2027" is an intention). "Until June" ends as June BEGINS; "through June" as it ends.
* **History is a read, not a hole.** `MemoryService.history(query, user_id=, entity_id=, anchors=)` returns the `superseded` rows
  (text untouched); `search(..., as_of=<epoch|ISO|datetime>)` returns the rows true at that instant, replaced ones included (a legacy
  superseded row with no `invalid_at` is bounded by its successor, or not claimed at all; an unreadable `as_of` raises, it never
  answers "now"). `search(..., history=None)` (default) adds the predecessors, each labelled "Before that (from 2018 until March 2024): ...",
  ONLY when the question is a recall question with a history cue (`memory_temporal.is_history_question`: "where did I live
  before?", "what did I used to...", "previously"); a plain question never sees one, a statement never triggers it, `history=False` is
  the write path's opt-out, and a `limit` of 1 stays 1. Archived / rejected / pending / disputed rows are never history.
* **Forgetting wins over history.** A superseded row that names something the person asked Zoe to forget is never returned (the hashed
  ledger and the tombstone are checked; an error hides the row), and the forget sweep (`memory_forget_entity`) now archives
  `superseded` rows too, so the name is gone from the history read as well as from the current one.
* **The `used to` cue needs a state-change reading** (`memory_supersede.cue_applies`): "used to live in Perth" retires "lives in Perth",
  "used to love Perth" retires nothing about where the person lives (audit S4).
* **Existing rows**: nothing needs migrating (`memory_temporal.row_start` falls back to `added_ts`). `scripts/maintenance/memory_validity_backfill.py --dry-run`
  prints the counts of what a backfill would stamp (counts only, no text, no `--apply`); the plan is
  `memory_temporal.backfill_plan`. **Not run against the live palace.**
* Proof: ZMB cells C2.history_read, C2.history_is_labelled, C4.valid_from_is_event_time (controls `invalidate`, `history`, `event_time`),
  `test_memory_temporal.py`, `test_memory_implicit_supersede.py` (the `used to` table).

## Forgetting: forgotten means forever (`memory_forgotten.py`, `forget_match.py`, `forget_redact.py`)

Owner rule, 2026-10-06. The forget shield is PERMANENT by default (the ledger's `shield_until` is the far-future sentinel
`9999-12-31T23:59:59Z`; `ZOE_FORGOTTEN_SHIELD_DAYS` > 0 is an explicit, bounded loosening) and only a verified re-teach releases it
(`release`, called after the store succeeded). The ledger holds salted hashes only - `user_id`, `HMAC(user_salt, key)`, scope, actor,
timestamps - never a name; `ZOE_FORGET_LEDGER_SALT` is the secret (no agent prints it; unset, the ledger is off and the 300 s tombstone is
all there is). A forget now has five walls, each with a break-the-fix test in `test_forget_to_the_box.py`:

| wall | what | where |
|---|---|---|
| 1 exact | the name's rows are archived then physically erased, the tombstone (300 s fast path) and the ledger entry are written, the cascade clears derived stores | `memory_forget_entity` (`intent_router`) |
| 2 near spellings | the ledger also stores hashed edit-distance probes of the name (`scope=near`): <= 2 edits for 7+ codepoints, 1 for 5-6, none for 4 or fewer; a split spelling ("Mari sol") one edit tighter; accents folded; counted per codepoint so it works on any script (a script written without spaces matches windows of the run; 1 edit from 3 codepoints - an unmeasured policy). The probes are exact Levenshtein, not an approximation: a shared key IS an alignment of cost <= k. The write guards (`MemoryService.ingest`, the transcript loaders, the person extractor) pass `near=True`: a near spelling is HELD OUT, never erased, and the owner is asked "did you also mean ...?" (`memory_forget_alias.queue_spellings`); yes forgets that spelling the same permanent way, no records it as `distinct` and it passes. Reads that hide recalled rows stay exact. `ZOE_FORGET_NEAR=0` turns the probes off. Names over 20 codepoints keep the exact entry only | `forget_match.py`, `memory_forgotten.py` |
| 3 transcript | the owner's `chat_messages` rows (user AND assistant turns) and session titles have the name's span replaced by `[forgotten]` IN PLACE (id, role, timestamps kept) at forget time, and the nightly digest first sweeps recent rows by the LEDGER alone (no name needed: the reply saved after the forget turn, a later mention); the per-turn marks other modules hold in process are dropped. A redaction that fails is not a confirmed forget. Log: `FORGET_REDACT user= rows= spans=`, counts only. `ZOE_FORGET_REDACT=0` is the kill switch | `forget_redact.py`, `memory_digest._redact_forgotten_transcript` |
| 4 backups | the nightly export applies the ledger before writing (`export_memory_store._apply_forget_ledger`; the unit loads the service environment; if the ledger cannot load, the export is still written and says `forget_ledger: skipped`), and `scripts/maintenance/redact_backups.py` redacts existing exports (and, with the brain stopped, the Flue conversation store) on demand. Record counts and ids never change and the file is verified before it replaces the old one (`verify_export` is the backup-verify check). Tarballs are not rewritten | `scripts/maintenance/` |
| 5 resurrection | every automatic writer consults the ledger: `ingest` (the one durable-write choke point), the transcript loaders (digest, idle consolidation, open loops, exact-words catch-up, night mind) and the person extractor (`process_text`, `apply_person_fact`) | see each |

Known limits (open-problems ledger): the Flue sidecar keeps its own durable copy of every brain turn (an append-only event stream with
fold checkpoints); it can only be redacted offline, with the sidecar stopped (`redact_backups.py --flue-db`); recorded audio
(`~/.zoe-voice-samples`) cannot be redacted; Postgres dumps and the nightly palace tarballs age out by rotation; near probes exist only for
forgets made after this change (an old entry is a hash of a name nobody holds, so its spellings cannot be derived: say the forget again).

## Existing rows (backfill)

The live code derives a class for unstamped rows (`legacy_class_basis`), so nothing needs migrating for
the wall to work. `scripts/maintenance/memory_authority_backfill.py --dry-run` reports the counts (class x
status, basis, writer, user, incident-shaped rows; never row text) and `--apply --i-have-reviewed
--i-stopped-zoe-data` persists the stamps (metadata only; idempotent). Rule: reviewed by a model -> model
class (the incident row: `source=chat_regex, reviewed_by=digest`); reviewed by a person -> `user_confirmed`;
source on the user allow-list -> `user_stated` (`review_ui` -> `user_confirmed`); a model writer that read
the user's turn -> `user_stated` only if the stored `source_excerpt` supports the text; anything else ->
rank 0. **Not run against the live palace.**

## Tests (all `ci_safe`, synthetic data, negative controls)

* `test_memory_authority.py` - provenance, store -> recall, the user's correction wins, an inferred
  contradiction cannot win (the digest incident replayed on a generic attribute), negation is
  `user_stated`, "I used to" keeps history, a third-person fragment creates no user fact (a PERSON
  candidate), isolation, anchoring table, the legacy rule, and the bar-shaped fixtures
  (`tests/fixtures/memory_authority_scenarios.json`, replayed at the store level; **not** wired into
  `scripts/perf/samantha_bar.py` - new scenario ids need a `--record-baseline` run on a healthy box).
* `test_memory_authority_matrix.py` - **writer x target-class** for every path above, with
  `ZOE_MEMORY_AUTHORITY=off` as the negative control on every cell (the S1 signature), shadow mode, the
  quote anchor, idle consolidation sending user turns only, the weekly merge.
* `test_memory_authority_people.py` - migration 0037, edge stamps, the edge wall + control.
* `test_memory_authority_review.py` - one group per finding of the #1868 review (anchor negatives table, owner-reviewed legacy rows, idle consolidation one-operation supersede, review-queue/offer/TTL for disputes, brain_tool explicit remember, user_unverified hook + exposure, admin approve, the P2 notes).
* `test_memory_authority_gates.py` - MCP cannot overwrite a user_stated row (with the old call shape as the
  control), person merge entry-point enforcement, the edge writer asks the rule, and the affect consent gate
  (guests, the household default incl. minors, `members` / `optin` as explicit options, fail-open/closed, off = control).
* `test_memory_own_change_of_mind.py` - the ZMB cells C1 / C5 (via the turn digest), I2 (panel_unverified) and A3 (teach lane, nightly digest, rate) with their inputs copied from the bench, each with a break-the-fix control and the over-reach controls (hedge, relative, report, rejected speaker, whole-day writers, shadow mode).
* `test_memory_authority_backfill.py` - the dry-run report (read-only, no text) and the apply.
* `test_memory_temporal.py` - the two timelines: the stated-validity parser (positives, negatives, per-fact binding), the half-open
  interval, invalidate-never-delete, a model writer never gets an event time, the labelled history read, `as_of`, forgotten names
  never resurface, the validity backfill plan, and the ZMB controls (`event_time`, `history`, `invalidate`) turning their cells red.
* `test_identity_facts.py` - the digest-replay control now removes BOTH walls; removing only #1866's
  leaves the genuine row standing (defence in depth).

## Structural floors (2026-10-09)

The lexical anchoring / promotion rule above reads English prose; `ZOE_STRUCTURAL_CLAIMS` (off | shadow default | enforce) adds the extractor's claim row beside it. See [structural-floors.md](structural-floors.md): the claim row, what authorises versus what only vetoes, retirement by claim key, id-triple roles, the shadow logs and the enforce checklist.

## Standing: an unsupported model write retires nothing (2026-10-12)

Rank is not enough. `may_override(power, target_class)` is `>=`, so one model row could retire another of the SAME class, and legacy rows (written before provenance, no class stamped) read back as the lowest rank. Found in a live review (2026-10-12): an idle-consolidation row whose text the owner's turn did not carry (`authority_class=model_from_transcript`, `authority_basis=unanchored`) retired an older, fuller row and replaced it with a vaguer past-tense one. No user-stated row was lost - the retired row was itself a model write - but the rule "inference never supersedes" was not what stopped it.

`memory_authority.has_standing(power, basis)`: a write below the user classes whose basis is `unanchored` (the writer READ the owner's words and they do not support the fact) may not retire, archive or rewrite ANY approved row. It is checked beside `may_override` in `MemoryService.supersede_by`, `_authority_refuses` (the `review(edit)` path every per-turn writer uses) and `edit_outranked`. The refused row is still stored (approved, beside the old one: a harmless near-duplicate, never a lost fact), the log says `AUTHORITY_BLOCKED ... action=supersede`, and `expert_dispatch._ingest_or_supersede` logs `MEMORY_SUPERSEDE_REFUSED` instead of claiming a supersede. `no_user_evidence` (a caller that passed no words) is not covered: it says nothing about the fact. The "what do you know about me" summary also withholds `unanchored` rows (`provenance_answers.Known.unconfirmed`); the recall packet still serves them (open-problems ledger).

Restoring a row this retired (operator, zoe-data stopped; `MemoryService.restore_superseded` is the audited path, the collateral audit script's `apply_restore` drives it): see the 2026-10-12 PR for the exact steps.

## A member's own correction of a person fact sticks (`ZOE_EXPLICIT_CORRECTION`, 2026-11-05)

Found in QA round 2: a member said a family member was 9, then corrected it three times ("actually <name>'s 10 now",
"<name>'s 10 though, I told you earlier"). Every time the person extractor logged `entity supersede of <row> refused
by authority`, both values stayed approved, and the brain answered 9. Three causes, all fixed:

* **The correction had no standing.** `supports()` needs the fact's attribute cue in the speaker's sentence; "Ana: 10
  years old" names an age, "Ana's 10 now" had no age word, so the model's correct paraphrase was `unanchored`
  (`has_standing` false: it may retire nothing). `_THIRD_PERSON_AGE_RE` (a `_SHAPE_CUES` age shape) reads a subject +
  copula + a number that ends the clause ("Ana's 10 now", "she is 10 though", "he's 9.") as an age; a number followed
  by a unit ("10 minutes away"), "it's 10", and a relative's or pet's number ("Ana's mum is 40") stay unsupported.
* **A paraphrase could not replace a direct statement.** `person_extractor_llm` (`CORRECTION_WRITERS`) writes facts
  about OTHER people, so the self-assertion promotion above never applied. `correction_span(fact, turn)`: one verbatim
  sentence that `supports()` the fact, carries a cue from the lexicon's `correction_cues` ("actually", "no,", "now",
  "though", "I told you", "not 9" ...), no hedge, and no relayed claim (`report_cues`: "Carol told me",
  "apparently", "according to" - the member's own "I said" / "I told you" are not reports). Then the write is `user_stated_derived` with basis
  `explicit_correction` and **`user_stated` power and standing** (`PROMOTED_BASES`; `row_class` reads it back as
  `user_stated`), so it replaces the value the member stated before. Unchanged: inference never supersedes (a fact
  the turn does not support is still refused); an `operator` row still needs a confirming action (`may_override`);
  a curated row (caregiver curation, #2158, rank 6) is above `user_stated` power; another member's correction lands
  in THEIR memory (`list_by_entity` is per user), never on this member's row.
* **Age had no kind.** The extractor model has no `age` fact type and filed it as `preference`. `apply_person_fact`
  now keys any fact that states the named person's age (`person_extractor.person_age_claim`) as `age`, and a
  MULTI-valued kind (`MULTI_VALUED_KINDS`: preference, meeting, gift_idea, gift_given, bucket) is never
  entity-superseded by a different value - before this, "Ana loves chess" would retire "Ana hates mushrooms" and
  archive the rest as "stale duplicates". Birthday, work, age and any other kind keep one current value.

**Served: one current age per person.** Rows from other writers ("The user has a daughter named Ana who is 9 years
old", from the digest) are not in the supersede chain. `person_extractor.stale_age_ids` drops, from the chat packet
(`routers/memories._build_memory_prompt_packet`) and the voice recall packet (`routers/voice_tts._voice_recall_packet`),
every row that gives a named person an age other than their CURRENT one: the newest row in the speaker's voice
(rank >= `user_stated_derived`), after authority order - a row above the user classes (operator, curated) is
never hidden by a newer member statement; a model inference wins only when no row in the speaker's voice gives an age.

`ZOE_EXPLICIT_CORRECTION` (bool, default **on**; `0` restores the old behaviour of every part: the age shape, correction
power, the `age` kind, the multi-valued guard and the packet filter). Tests:
`services/zoe-data/tests/test_correction_sticks.py` (the resolver table with hedge / non-age / relative / question /
inference controls, the whole write path over the real `MemoryService`, the other-member and preference controls, the
packet, each with a flag-off break-the-fix control).
