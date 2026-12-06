# ADR: Relationship / Graph Memory — relational property graph on Postgres, not a graph DB

## Status

Accepted. Supersedes the "graph backend TBD" placeholder left by
[`ADR-graphiti-bakeoff.md`](ADR-graphiti-bakeoff.md) (Graphiti not adopted) and
records the design that is **already live**, plus the roadmap to Samantha-grade.

**Hardened 2026-10-09** (people-graph invariants, migration `0043`, `services/zoe-data/people_graph.py`): name resolution,
atomic edge change, invalidate-never-delete, the temporal read and evidence pointers are now enforced in ONE module and
pinned by tests (see "Invariants" below). Gaps still open are listed there.

## Context

Relationships — who relates to whom, how, and how that changes over time — are the
difference between memory that *recalls facts* and memory that *understands a life*.
This was the original motivation for evaluating **Graphiti** (temporal relationship
truth: entities, typed edges, validity windows, provenance, multi-hop retrieval).

The Hindsight/Graphiti bake-off **concluded and was retired-by-removal on 2026-07-03**
(only stale `.pyc` remain; the measured record lives in `ADR-graphiti-bakeoff.md` and
`docs/architecture/zoe-graphiti-fixtures.md`). Verdict: a temporary FalkorDB sidecar was
reachable, but Zoe's runtime lacks the Graphiti backend packages, Graphiti's library
extractor **failed the local structured-output smoke test**, and — the binding
constraint — a **16 GB Orin NX with ~1.8 GB free after Gemma (~4.9 GB)** cannot host
Neo4j/FalkorDB without breaking the north-star principle (local / private / fast). The
Samantha build plan (`docs/architecture/zoe-memory-samantha-buildplan.md`) therefore
mandates **no heavy graph DB**; derive relationship value from the Postgres + Chroma
already running.

## Decision

Zoe's relationship memory **is a relational property graph in Postgres**, mirrored into
Chroma for semantic recall. No graph database, no new backend service.

**Live today (verified):**
- **Nodes** — `people` (migration `0007_person_relationships.py` adds `is_partial`,
  `how_we_met`, `first_met_date`, `introduced_by_person_id` self-FK).
- **Edges** — `person_relationships`: `person_a_id`/`person_b_id` (FK→`people`, cascade),
  `rel_type`, **`rel_a_to_b` / `rel_b_to_a`** (inverse-role labels), `rel_group`,
  `created_at`/`updated_at`, `UNIQUE(user_id, person_a_id, person_b_id)`.
- **Satellite facts** — `person_important_dates`, `person_activities`,
  `person_gift_ideas`, `person_bucket_list`.
- **Write / extraction** — `person_extractor.process_text` (regex) + `person_extractor_llm`
  (Gemma) run on **every chat and voice turn** (`routers/chat.py:1215`,
  `routers/voice_tts.py:2211`). `_write_relationship` (`person_extractor.py:319`) upserts a
  typed edge, **auto-creates partial `people` stubs** for unknown names, resolves inverse
  labels from `routers.people.RELATIONSHIP_TYPES`, dedups via `ON CONFLICT`, and mirrors a
  fact into MemPalace/Chroma.
- **Read** — `zoe_memory_compose.compose_relational_block` (`zoe_memory_compose.py:184`)
  folds a person's **1-hop** edges + dates + portrait into the `/api/memories/for-prompt`
  packet, each line cited (`[relationship]`/`[date]`/`[portrait]`), router-gated by a
  zero-LLM `needs_relational` classifier. **Enabled in prod 2026-07-03**
  (`ZOE_MEMORY_COMPOSE_ENABLED=1`).

**Explicitly NOT doing:** adding Graphiti/Neo4j/FalkorDB, or a second relationship store.
The relational graph gets typed edges, inverse roles, dated facts, and 1-hop recall at
**zero extra footprint**.

### Corollary: the `people_relate` intent is redundant, not a missing backend

An earlier tech-debt note called `people_relate` a "no storage backend / needs schema
design" gap. That was wrong — it inspected the dead *intent* path (an mcporter command
with no fulfillment) and missed the live extraction path beside it. The backend (edge
table + `_write_relationship` + live extraction) already exists. **Fix = remove
`people_relate` from the advertised brain surface, or make it a thin alias to
`_write_relationship`. No new schema.**

> **Done (2026-07-05):** the redundant `people_relate` intent was removed from every
> advertised surface (intent_router classifier + mcporter/response branches,
> `_DISPATCHABLE_INTENTS`, `expert_dispatch`, the flue `people` tool, and
> `zoe-core/abilities/people.ts`). NL person-to-person capture via `person_extractor`
> is untouched. Roadmap item 1 complete.

## Consequences / roadmap to Samantha-grade

The design is correct for the constraints; making it *understand the evolving thread*
is four bounded increments on top of what's live (none require a graph DB):

1. **Retire/alias `people_relate`** — remove the redundant broken intent (small).
2. **Temporal edges** — add `valid_from`/`valid_to`/`superseded_by` to
   `person_relationships` so relationships change over time without losing history
   ("was married, now divorced"). This is the piece Graphiti promised, done relationally —
   highest Samantha value.
3. **Bounded multi-hop traversal** — a **Postgres recursive CTE** over the user's edges,
   exposed as a `relationship_query` capability ("who are Tom's siblings", "everyone in my
   work circle"). Real graph queries, still no graph DB; keep it explicit-query/async, off
   the chat hot path (per the bake-off guidance).
4. **Precision + identity** — two halves:
   - **person-merge / entity-resolution** for `is_partial` stubs (name collisions, stub →
     real-contact promotion) — ✅ **shipped** (#1036).
   - **admission-gating relationship writes** through `zoe_memory_admission.py` with a
     confidence threshold so low-confidence edges become *pending/confirmable* rather than
     silent facts — ⚠️ **RE-SCOPED / deferred 2026-07-08.** The original premise was "4B LLM
     extraction is noisy". On verification, **edges have no LLM source**: the only two writers
     are the deterministic regex in `person_extractor.process_text` and explicit user creation
     via `POST /people/{id}/relationships` — both high-confidence, neither carries a confidence
     score to threshold. Wiring the `MemoryEvent`/trace-shaped admission gate around
     score-less regex tuples would add hot-path risk to gate a noise source that does not exist
     yet. **Revisit when an LLM edge-extraction path lands** (that path is the confidence
     source the gate needs). The *live* precision problem today is narrower — the name regex
     over-captures pronouns/sentence-openers ("She is Tom's sister" → junk `She` node + edge) —
     fixed directly by `_looks_like_person_name` (this ADR's PR), which satisfies the
     "no silent wrong edges" criterion for the writers that actually exist.

### Delivery status (2026-07-05) — merged but dark

Increments 2–4 are **merged behind env flags, default OFF**, lab-proved end-to-end (all three
flags on, isolated SQLite) in `services/zoe-data/tests/test_relationship_features_integration.py`
(#1044): temporal edges (migration `0015`, #1024), recursive-CTE traversal (`GET /people/{id}/graph`,
#1025/#1029, now current-edge-only), person-merge (#1036). Increment 4's confidence/admission-gating
of *writes* remains open. Turning the flags on in prod is an operator procedure —
[`docs/knowledge/relationship-memory-flag-enable.md`](../knowledge/relationship-memory-flag-enable.md):
migrate `0015` first, flip the three flags incrementally behind the `~/.zoe-voice-samples` replay
gate, verify on a demo user, and roll back with the flags (a `0015` downgrade is intentionally lossy).

## Invariants (enforced in code, `people_graph.py`; tests `test_people_graph*.py`, each with a break-the-fix control)

1. **Resolution.** A name resolves exact (case / accents / punctuation folded, any script) -> whole token -> prefix; the
   first tier with a hit decides and two or more hits in it are `ambiguous`, returned with the candidates (id, name,
   relationship - the shape `ask_when_ambiguous` reads; ordered: people with a current edge, newest evidence, name, id).
   No `LIKE` is built from the user's words. A write attaches only to a `unique` result; an ambiguous name is held as a
   pending candidate, never guessed, never a third stub. Prefix hits report `tier="prefix"` so a caller can be stricter
   (`named_relations._name_clash` is). `routers/voice_tts._handle_introduce_intent` still uses `LIKE '%name%'` (not
   changed here: hook = `people_graph.resolve_person_id`). The 2026-10-09 `provenance_answers.people_entries` keys on
   `name.lower()`; the resolver folds more, so it is the stricter side.
2. **Atomic change.** Close-old + insert-new is one transaction under a per-(user, pair) advisory lock
   (`replace_current_edge`); the decision is re-read under the lock; an insert that does not land rolls the close back.
3. **Invalidate, never delete.** Every edge writer closes (`valid_to` + `close_reason`) instead of deleting or rewriting:
   REST PUT (`user_edited`) / DELETE (`user_removed`), person merge (`merged_self_edge`, `merged_duplicate`), the pet
   correction (`corrected_pet`, `corrected_pet_duplicate`), supersede (`superseded`). With `ZOE_TEMPORAL_RELATIONSHIPS_ENABLED`
   off a changed relationship is kept as a `pending` candidate (`contradicts=edge:<id>`; approving applies it). No runtime
   module contains `DELETE FROM person_relationships` (a test scans). Hard delete belongs only to the forget path.
4. **Temporal read.** `GET /api/people/{id}/relationships` returns current edges; `?as_of=<ISO>` what was true then;
   `?include=history` everything, each with `current` / `valid_from` / `valid_to` / `close_reason`. Writers use one
   timestamp text form (`now_iso`); readers parse both (`parse_ts`); `valid_*_ts` / `recorded_ts` are `timestamptz`
   copies kept by a trigger (0043).
5. **Evidence.** Each edge write stores `turn_id` (the content id memory rows use), `quote_span` (`start:end:hash`, a
   pointer - no words) and `speaker_rank` (`memory_authority.RANK`); the regex extractor, named relations, the pet
   correction and the REST paths fill them. NULL on older rows.

### Strict attach (`ZOE_PEOPLE_STRICT_ATTACH`, default OFF; person-merge audit 2026-11-28)

Invariant 1 says a write attaches only to a `unique` result. Unique is not the same as *sure*: the only contact a short
form happens to be a prefix of is unique too. With the flag ON the person writers go further (OFF is byte-identical; every
rule returns before it reads anything). Each held belief is a `pending` candidate (`_hold_fact_belief` /
`_hold_edge_belief`) whose metadata names the name as said (`ambiguous_name`), the one person it might be
(`proposed_person_id`, an id) and the tier that matched (`match_tier`); it is listed in `GET /api/memories/review`.
**Nothing asks the member about it by voice or chat yet** (`memory_disputes` only asks about `disputed` rows that
contradict a stored row), and approving one makes it an approved memory row, not a link to the proposed person: a held
belief is safe from a wrong merge but is a silent loss until that ask exists. That gap is why the flag ships off.

- **A prefix is never an attachment** (`person_extractor._attach_hold_basis`, basis `prefix_match`): the regex and model
  fact writers (`process_text`, `apply_person_fact`), the edge writer (`_write_relationship`, either name, and the second
  name re-resolved after a mint) and the named owner of a list (`named_relations._apply_one`) hold a prefix hit. The
  resolver itself is unchanged and still reports `tier="prefix"`: readers and offers that only LOOK may use it.
- **The only Sam on file is not every Sam** (basis `first_name_only`). An EXACT name attaches at once. A whole-word hit
  that is not the whole name ("Sam" -> "Sam Jones") attaches only with supporting context the member's own words give
  (`person_extractor.name_context_supports`; regex and the role lexicon, no model): (1) the words give that name the
  role the matched person has on file (`people.relationship`; synonyms and kinds count), or (2) the person's full
  stored name stands in the same words; and never when the words give the name a role that DIFFERS from a role on file.
  Anything else is held. Same rule in `memory_extractor._resolve_person_link` (the template writer), where "held"
  is that writer's existing not-sure outcome: the fact stays `person_pending`.
- **Unknown people of one name are not one person.** Every not-yet-known "Sam" is filed under `slug:sam`. The
  same-kind reconcile (`_reconcile_same_kind_entity_row`, and the text reconcile's linkage guard) no longer reads slug
  rows for a KNOWN person id, and replaces a slug row for an unknown one only when the words show the same person
  (`_same_unknown_person`: an explicit correction of that name's value, or the same role said in both turns); otherwise
  both values stay. The idle relinker (`memory_digest._resolve_pending_person_links`, itself behind
  `ZOE_MEMORY_LINK_RESOLVER_ENABLED`) re-keys a pending row only with the same supporting context read from the row and
  its excerpt; a slug that visibly holds two people (two values of a one-per-person kind) is never relinked on a name.
  There is no confirmed link to read today: a bare one-word pending name stays pending (still recalled as a fact).
- **A list stamps a role only on the exact name** (`named_relations._mint_owned_people`): "my kids are Sam and Mika"
  no longer makes the contact "Sam Jones" the member's child because he shares one word; no second Sam is minted
  either, and the list is kept as the member's fact as before.

Still open (ledger): event time vs capture time (`valid_from` is when Zoe learned it; no "since 2015" parsing), the
`(A,B)`/`(B,A)` direction duplicate, a DB exclusion constraint over history, `memory_forget_cascade` setting
`close_reason='forgotten'`, and the operator backfill in `docs/knowledge/people-graph-invariants.md`.

## Acceptance criteria (for future increments)

- Multi-hop relationship answers (siblings, circles, "how is X connected to Y") without a
  graph DB, within the relational latency budget; off the chat hot path.
- Superseded relationships return the *current* truth while retaining history.
- Relationship writes are admission-gated + confidence-scored; no silent wrong edges.
- Partial stubs merge cleanly into real contacts without duplicate nodes/edges.
- Every increment flag-gated, byte-for-byte no-op when off, lab-proven before prod (per the
  Samantha build plan guardrails).
