# Zoe Memory Admission Gates

> **Historical (checked against the code 2026-12-08):** `services/zoe-data/zoe_memory_admission.py` still exists, but the Hindsight retain files and the evolution-outcome admission modules named below are no longer in `services/zoe-data/` (Hindsight was removed). Read the Hindsight parts as history.

Zoe memory admission is the contract between pending retain candidates and
trusted durable memory. Reflection, extraction, and sidecar recall may propose
memory, but they cannot silently promote it into truth.

The executable contract lives in
`services/zoe-data/zoe_memory_admission.py`. (The Multica/review converter,
`zoe_multica_memory_admission.py`, was imported by nothing and was deleted in the
2026-11-13 gap audit.) Terminal evolution
outcome memory candidates can be evaluated by
`services/zoe-data/zoe_evolution_outcome_admission.py`. Hindsight retain
payloads can be planned by `services/zoe-data/hindsight_retain_candidates.py`
and executed by `services/zoe-data/hindsight_retain_executor.py` only after
admission allows the Hindsight backend. Verified evolution outcomes can pass
through `services/zoe-data/zoe_evolution_outcome_retain.py` to that same
admitted Hindsight executor. Verified capability-profile PR edits can be
converted into memory admission requests and capability trust evidence by
`services/zoe-data/zoe_capability_profile_edit_outcome.py`; the operator workflow
`scripts/maintenance/capability_profile_edit_outcome_workflow.py` remains
plan-only by default and can execute the admitted Hindsight retain path only when
called with `--execute-hindsight`.

## Rules

- Pending retain candidates may be kept for review.
- Durable writes require approval evidence.
- Durable writes require a successful admission or verification trace.
- Failed or blocked traces prevent promotion.
- Graphiti-style targets require a relationship or supersession edge.
- Self-evolution memories require approved proposal context.
- Scope-bearing Zoe memory events must keep first-class `scope` metadata at the
  MemoryService writer boundary. Legacy `visibility` is derived from scope:
  `shared` maps to `family`; `personal`, `ambient`, `system`, and `project`
  map to `personal` while preserving the explicit scope value.
- Hindsight retain candidates must persist `event_id`, `evidence_refs`,
  `relationships`, `supersedes`, and `retention_policy` as first-class
  metadata, not only candidate-prefixed fields or tags.
- Trace `user_id` values must match the memory candidate user.

## Current Scope

This is a schema, decision contract, Multica metadata bridge, outcome memory
admission bridge, Hindsight admitted-executor bridge, admitted Hindsight
outcome-retain bridge, and profile-edit outcome bridge. Hindsight can execute
admitted retain plans, including approved evolution outcome memories and
explicitly executed profile-edit outcomes, but production chat still does not
auto-write to MemoryService, Hindsight, Graphiti, MemPalace, or Multica.
Additional runtime writers should be wired in later small PRs after each
backend path is reviewed and tested.

`admit_hindsight_retain_candidate(event_id)` is the current runtime-facing
admission interface for pending Hindsight retain candidates. It is intentionally
inert until the admission worker is wired: it returns pending review,
`allowed_to_write_durable: false`, and no side effects. Future chat/runtime code
should call this interface rather than calling retain sidecars directly.

## Intended Flow

1. Memory extraction or Hindsight reflection creates a pending candidate.
2. Zoe records observation traces for recall, retain, admission, or
   verification.
3. Multica or a reviewer supplies explicit `memory_admission_approved: true`
   approval evidence in Zoe ticket metadata, or a `blocked_reason` if the
   candidate must not be promoted.
4. `evaluate_memory_admission()` returns whether Zoe may keep the candidate
   pending or write durable/trusted memory.
5. The runtime writer uses the decision as a gate before touching any backend.

Outcome memory candidates follow the same rule: Zoe may build a pending event
from a terminal proposal outcome, but durable promotion still requires
`memory_admission` proposal context, approval refs, and successful
admission/verification evidence. Hindsight outcome retain execution reuses the
same admitted retain-plan gate and returns a structured non-write result when
admission is pending or blocked. Verified profile-edit outcomes can also build
a pending, relationship-bearing memory event plus trust evidence records from
PR, rollback, verification, Greptile, and promotion-manifest evidence; the
normal admission decision still decides whether any durable backend may be
written. The operator workflow returns structured non-retain results for pending
approval, blocked gates, disabled Hindsight, and config errors, and only reports
retained when the admitted executor confirms the write.

Hindsight retain plans follow the same rule: Zoe may create pending retain
candidates for review, but the sidecar retain payload cannot be built or
executed unless a matching admission decision allows durable writes to the
Hindsight backend. The current `admit_hindsight_retain_candidate(event_id)`
entrypoint is a no-op pending stub; a later worker must load the pending
candidate, build the full admission request, evaluate evidence, and produce an
admitted retain plan before any durable Hindsight write.

## Multica Bridge Rules

- Missing approval metadata remains pending review.
- Only explicit `memory_admission_approved: true` creates a Multica approval
  ref and successful admission trace.
- `blocked_reason` creates a blocked admission trace and prevents durable
  promotion even if an approval flag is present.
- Ticket metadata may request target backends, but Graphiti-style targets still
  require a relationship or supersession edge.
