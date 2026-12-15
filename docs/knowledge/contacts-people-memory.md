---
type: reference
title: Contacts / people-memory — operational reference
description: How the contacts-from-known-people loop works end to end, the live flag state, the write-path FK bug class that bit three times, and the E2E test-harness traps. Read before touching a people/suggestion write path.
---

# Contacts / people-memory — operational reference

Operational SSOT for the **contacts-from-known-people** loop: turning people Zoe
already knows about into full, private, editable contacts. Design records:
[ADR-contacts-from-known-people](../adr/ADR-contacts-from-known-people.md) (original)
and [ADR-contacts-production-hardening](../adr/ADR-contacts-production-hardening.md)
(researched hardening, P1–P5). This doc is the *how it behaves live + how not to
re-break it* companion.

## The loop (verified live, 2026-07-09)

```
mention "my brother Daniel"
  → detect_and_store: _deterministic_person_proposals (regex) ∪ person_extractor_llm
  → person_create pending suggestion (deduped, user-scoped)
  → surfaces:
       • flue brain: /api/memories/for-prompt folds the offer in (P1) ✅ live
       • touch panel (Skybridge): NOT wired yet — see the panel gap below
  → user says "yes" / taps Add
  → execute_suggestion → intent_router._execute_people_create_direct
  → full private contact (is_partial=0, visibility=personal, circle=circle)
  → zoe_memory_compose dossier renders it
```

Two halves, kept complementary: **this = create/surface** people as structured,
confirmable contacts; **recall-quality** (graph adjacency, linkage — #1197/#1198/#1199,
`docs/architecture/memory-system-audit-2026.md`) = make recall of them sharper.

## Live flag state (services/zoe-data/.env, 2026-07-09)

| Flag | State | Effect |
|---|---|---|
| `ZOE_MEMORY_COMPOSE_ENABLED` | **ON** | recall packet composes structured sections |
| `ZOE_PERSON_DOSSIER_ENABLED` | **ON** | compact per-person dossier line in the packet |
| `ZOE_PERSON_SUGGEST_ENABLED` | **ON** | propose-on-mention + person_create tool + P1 surfacing |
| `ZOE_CONTACT_BACKFILL_ENABLED` | **ON** | backfill known people → proposals + `/pending-contacts` |
| `ZOE_PERSON_LLM_CONFIDENCE_GATE` | **OFF (dark)** | P2 confidence gate; replay-gate before flipping |
| `ZOE_PERSON_LLM_CONFIDENCE_MIN` | 0.4 | discard threshold when the gate is on |

Every flag is byte-for-byte a no-op when OFF. Enable/rollback procedure (incl. the
recall-dossier flags): [relationship-memory-flag-enable runbook](relationship-memory-flag-enable.md).

## ⚠️ The write-path FK bug class (bit 3× — read before adding any people/suggestion write)

`people.user_id` and `pending_suggestions.user_id` both **FK → `users(id)`**. The
**chat** path ensures the acting user exists (`_ensure_user_and_chat_session`); the
**voice / tool / intent-dispatch** paths do **not**. So a write for an authed identity
that only has *memories* (no `users` row — e.g. a fresh flue/voice user, or `jason`
before he'd ever chatted) **silently FK-fails**.

Rule: **any code that INSERTs a row keyed on `user_id` from a non-chat path must
upsert the users row first** —
`INSERT INTO users (id, name, role) VALUES ($1,$1,'member') ON CONFLICT DO NOTHING`.

Instances found + fixed this session:
- **#1200** — `_execute_people_create_direct` INSERTed `people` with no users row →
  FK reject → handler swallowed it, returned None, fell back to mcporter (persists
  nothing). The live *"I tried to add her, nothing happened"* bug.
- **#1215** — `store_suggestions` had the identical FK gap and **swallowed the error
  silently**; propose-on-mention stored 0 rows. Fix = same upsert + the swallowed
  `except` elevated to **WARNING** (a silent DB except hid this for a long time).
- **#1216** — `people.circle` is **`TEXT NOT NULL DEFAULT 'acquaintance'`**, and
  `'circle'` is a **valid tier** (`inner | circle | public`), *not* a bogus literal.
  A well-meaning `circle = ... or None` broke the NOT NULL constraint on accept
  (*"null value in column circle"*). Default to `'circle'`, never NULL. Test schemas
  now declare the column NOT NULL so a regression fails in CI, not in prod.

Meta-lesson: two of the three were **swallowed exceptions**. A `try/except` around a
DB write on a capture path must log at WARNING+ or the failure is invisible.

`AsyncpgCompat.commit()` is a **no-op** (asyncpg autocommits outside an explicit
transaction) and `_release_safely` does **not** rollback — don't rely on either for
atomicity.

## E2E test-harness traps (for anyone testing this live)

- **Chat/voice identity override is token-gated.** `X-Zoe-User-Id` is honoured **only**
  with a valid `X-Internal-Token` (from `.env`); loopback alone is denied (#1054/#1090).
  Omit the token and your turn silently runs as **guest** → false negatives.
- **The accept endpoint needs a real session.** `POST /api/proactive/suggestions/{id}/accept`
  uses full `get_current_user` session auth — the internal-token override does **not**
  satisfy it. The **touch panel** provides real auth; a synthetic script can't. To test
  the accept path from a script, call `execute_suggestion` / `_execute_action` directly.
- **Standalone scripts must `await db_pool.init_pool()`** or every DB op fails and (per
  the class above) may be swallowed → looks like "stored 0", is actually "never connected".
- **Background capture is async + LLM.** `person_extractor_llm` + `detect_and_store` run
  post-turn via `asyncio.ensure_future`; wait **~30s**, not 20s, before asserting a
  proposal exists. E2E false negatives here cost real debugging time.
- **Deploy ≠ merge.** A merged PR is live only after `systemctl --user restart
  zoe-data.service` (operator-run; the classifier blocks agents from the restart). The
  driver's checkout-sync does not reliably restart.

## Skybridge person_confirm card (panel v1 — #1227)

**The panel's kiosk home is Skybridge, not `chat.html`.** #1227 surfaces pending `person_create`
offers as tappable **"Add {name} as your {relationship}?"** cards on the panel:

```
"any contacts to add?" / "show contact suggestions"
  → classify_skybridge_intent → people/pending_offers   ("show my contacts" still → directory)
  → _resolve_people_pending_offers → list_pending_contacts (user-scoped)
  → _person_confirm_card {component:"person_confirm", props:{name, relationship, actions:[Add, Not now]}}
  → skybridge-renderer.js renderPersonConfirm (cardFrame renders props.actions as buttons)
  → tap "Add {name}" → data-sky-action="query" → /api/skybridge/resolve → people_create (server-side)
```

The **Add** action re-issues a natural-language `people_create` command re-validated + dispatched
**server-side under the authenticated panel user** — the client never performs the write. **Not now**
is a client-only `dismiss`. Surfacing is **user-initiated via the resolve path** (no voice-path
change → no replay gate).

**Remaining follow-up (not done):** the *proactive mid-turn auto-surface* — pushing the card the
instant Zoe hears "my brother Daniel" — is inherently a **voice-path change** (replay-gated), because
`/ws/voice/` is a per-session request/response loop that only paints cards *during* a turn (it does
not subscribe to the `push.py` broadcaster, and skybridge has no ledger-poll render loop). On voice,
P1 already makes the brain *speak* the offer. Live-kiosk render verification (@<panel-address>) is the
operator step.

### Mechanism reference (why chat.html was the wrong file)

`chat.html`'s `renderChatComponent`/`action_card` path is a *secondary* chat surface — #1222's
`ui_components_for_suggestions` card targets it (fine for chat), but it is **not** the panel. The
Skybridge card system is:

- **`card_contract.py`** — schema-versioned card contract: `schema_version` (semver) +
  `card_type` (a `CardType` enum) + `content` (required fields per type; `content.actions`
  carries buttons).
- **`card_service.py`** — `SkybridgeCardService.build_card(card_type, content)` + per-domain
  `build_*_content` builders (already has `people_directory`, `person_profile`).
- **Push lane** — `ui_orchestrator.enqueue_ui_action` + `broadcaster.broadcast("all",
  "ui_action", …)` (see `routers/chat.py:274-347`, e.g. the PIN prompt); the panel polls
  `GET /api/ui/actions/pending` and `POST /api/ui/actions/{id}/ack`.
- **Client** — `skybridge-renderer.js` `normalizeCard()` renders `card_type`+`content`+
  `schema_version` (gated by `renderer_accepts`) or `props.source`; action buttons carry
  `data-sky-action`, and `skybridge.js` routes them (`auth`→`/api/skybridge/resolve` with an
  identity-bound challenge; `query`→re-issue a voice command).

**How #1227 built it (design notes):**
1. `skybridge_service.py` gained the `pending_offers` people action + `_resolve_people_pending_offers`
   (reads the user-scoped `list_pending_contacts`, incl. the backfill session) + `_person_confirm_card`.
2. Used the simple `{component, props}` card shape (like `_status_card`), **not** a schema-versioned
   `CardType` — so no `card_contract.py` change; `renderPersonConfirm` is a plain registry entry.
3. Avoided the `normalizeCard` trap: the card's component is `person_confirm` (its own renderer),
   **not** the generic `type:'confirmation'` that gets downgraded to an action-less status card
   (`skybridge-renderer.js:1835`).
4. Actions wired via `data-sky-action`: **Add** = `query` (→ `/api/skybridge/resolve` → server-side
   `people_create`, never trusted from the client); **Not now** = a new client-only `dismiss`.

## Dates, corrections and roles (2026-10-04 — three conversation-quality classes)

Three classes: a numeric date such as `7/8/1991` must read as 7 August in an Australian
household; a correction such as "that date is wrong" or "X is their dog" must update the stored
record; a list of names with no stated roles must not be assigned roles.

- **Day-first dates, one helper** — `services/zoe-data/date_locale.py` decides what a numeric date
  means (household order from `ZOE_TIMEZONE`; `ZOE_DATE_ORDER=dmy|mdy` overrides). Every reader goes
  through it: `person_extractor._parse_birthday`/`process_text`, `person_extractor_llm`,
  `memory_extractor.extract_candidates`, `memory_digest` (turn + nightly prompts, so idle consolidation
  too), the reminder grammar (`intent_router._parse_explicit_date`), `nlu_extractor`, and the brain's
  turn (`zoe_flue_client._day_first_hint`, only on a turn that carries a numeric date). Unflagged.
  A year-less `a/b` is rewritten only after a date cue (`born`, `due`, `on`, a weekday/month word) and never
  for idioms (`24/7`, `16/9`, `4/3`) or fractions; a 2-digit year is a past year for birthdays and the nearest
  future year for reminders; `US date: 7/8/1991` / `(US)` marks one month-first token; the brain hint is
  switchable with `ZOE_DATE_HINT` (default ON, numeric-date turns only). ISO and written months are untouched.
- **Roles are stated, never guessed** — `people_roles.py`: a fact giving NAME a role is kept only when the
  user's own line ties that name to that role (`named_role_claim_unsupported`, applied in
  `person_extractor_llm`, `memory_digest.run_turn_digest`, and the contact-offer detector); every
  extraction prompt carries the rule (and "a pet is never a child"). Unflagged precision fix.
  `ZOE_ROSTER_NEUTRAL_ASK` (flag-dark) answers a pasted `Name - date` list with no roles by restating names
  and dates and asking one question ("which one is your friend?"). A list needs person-like evidence (a date of birth on 2+ lines, or family words) —
  shopping lists, recipes and chores are not rosters.
- **Corrections reach the record** — `correction_apply.py`, flag-dark `ZOE_CORRECTION_APPLY`, reached from
  `fast_tiers.resolve` (web chat, Telegram, LiveKit; not the panel voice turn). "The date is wrong"
  re-reads the user's latest message carrying an ambiguous numeric date day-first and supersedes every
  stored row that holds the raw digits or the month-first rendering (`MemoryService.review(edit)`), plus
  `person_important_dates`; "X is their dog" sets `people.relationship = "pet dog"`, turns X's
  parent/sibling edges into the new `pet` edge type (`RELATIONSHIP_TYPES["pet"]`), rewrites stored facts that
  call X a child and stores "X is a pet dog, not a child." It acts only when it finds a stored row to
  fix, and the reply states the change ("Fixed: … is 7 August 1991.").
- Bar scenarios S20 (dates, a real gate), S21 and S22 (flag-dark targets) in [samantha-bar.md](samantha-bar.md).

## Person profiles and the birthday fix (person-centred memory phase 1, slice 1; 2026-11-03)

Design: `docs/architecture/person-centred-memory.md` (PR #2248; owner accepted D1-D12 on 2026-11-03). This slice is the
READ half of phase 1 plus the birthday fix (D12). No schema change.

- **`services/zoe-data/person_profile.py`** - the per-person profile read-model, composed (never copied) from the `people`
  row, `person_important_dates` (+ legacy `people.birthday` read-through, D9), `person_gift_ideas`, current
  `person_relationships` edges and the memory rows linked by `entity_id` (`people.id` or the stub's `slug:<name>`). Each
  fact line carries its authority (`user_stated` / `user_confirmed` / `inferred`), writer and day, and a deterministic
  facet (`likes` / `life_now` / none). Rules: approved rows only (D1: a pending row is never served; an unanchored inferred
  row is counted "to check", never said; an approved inferred row is labelled "I think"); private classes counted, never
  read (D6); a child's profile keeps only what the owner said or confirmed - no inference, no health or mood row (not
  even counted), no model-proposed gift (D7); a forgotten name answers nothing.
- **The answer** - `provenance_answers.person_answer`, flag **`ZOE_PERSON_PROFILE_ANSWERS`** (bool, default OFF): "what
  do you know about <name>?" and "tell me about <name>" for one of the asker's OWN contacts (exact / whole-token match,
  never a prefix) answer from the profile - voice: who they are to you, one life-now item, the next date, "Want more?";
  chat: the grouped card with authority chips. Unknown name = the brain, as before (the named-person recall floor still
  applies); two people by that name = one question; a guest / another member's account / an unverified speaker get the
  existing refusals. Flag off = byte-identical to before. Pinned by `services/zoe-data/tests/test_person_profile.py`.
- **The birthday fix** (`proactive/triggers/people_birthday.py`, unflagged - it never had data to fire on): 8am local,
  ONCE per person per day (in-process memo + a `proactive_pending` read; before, the 5-minute slow loop could fire it
  twelve times in the hour), on the lead days of D3 - default 7 days before and the day itself; `inner` / `family`
  circle 14, 3 and the day; a per-date `reminder_days_before` other than the column default 7 overrides - reading both
  `person_important_dates` and the legacy `people.birthday`. Pinned by `tests/test_people_birthday_trigger.py`.
- **Owner steps** - turn the answer on: set `ZOE_PERSON_PROFILE_ANSWERS=1` in `services/zoe-data/.env` and restart
  zoe-data. Turn birthday capture on after this lands (D2): `ZOE_PERSON_BIRTHDAY_CAPTURE_ENABLED=1`, same file, restart.
- **Not in this slice (phase 1 remainder)**: write-time subject resolution at `MemoryService.ingest` (`subject_basis`,
  persisted `facet` metadata), the night backfill of unlinked rows (unique whole-name only), the re-shaped "about me"
  sections, "tell me more" paging; phase 2 (date-lead + gift candidates into the pull queue) and later phases.

## Cleanup

Test contacts accumulate in the live `people` table under synthetic `zoe-*` user_ids.
Soft-delete them (reversible) — a bulk prod `UPDATE people SET deleted=1 …` is a
classifier-gated action the operator runs outside auto mode; only ever match
synthetic test identities, never a real user.

## PR ledger (this workstream)

| PR | What |
|---|---|
| #1200 | people_create ensure-user FK fix (the "nothing happened" bug) |
| #1203 | people_create private-by-default (was leaking `visibility=family`) |
| #1205 | P1 — fold pending offers into `/api/memories/for-prompt` (flue surfacing) |
| #1208 | P2 — confidence gate on LLM person extraction (dark) |
| #1214 | P5 — deterministic regex propose-on-mention (belt-and-suspenders) |
| #1215 | store_suggestions ensure-user FK fix + swallowed-except → WARNING |
| #1216 | circle NOT NULL regression fix (`'circle'` is a valid tier) |
| #1222 | P4 — person_create confirm card on the *chat.html* surface (`ui_components_for_suggestions`) |
| #1227 | P4 — person_create confirm card on the **Skybridge panel** (v1, resolve-path surfacing); proactive auto-surface is the remaining voice-path follow-up |
