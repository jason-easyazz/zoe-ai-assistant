---
type: index
title: Research records - status index
description: Every record under docs/research with a status (open | absorbed | retired), the absorb-then-retire rule at 30 days and the cap of 25 open records.
---
# Research records

Research records are **evidence**, not plans. The thing to do next lives in [`../ROADMAP.md`](../ROADMAP.md); a record is linked from the roadmap item it feeds.
This index gives every record one status.

## Status and the rules

| status | meaning |
|---|---|
| `open` | the record still drives unfinished work or an undecided owner question |
| `absorbed` | its findings have landed in code, a contract, an ADR, `docs/knowledge/` or `open-problems.md`; the record stays only until its retire date |
| `retired` | the file has been deleted (git history keeps it); retired records are removed from the table below and listed under "Retired" |

1. **Absorb, then retire at 30 days.** When a record's findings are absorbed, change its row to `absorbed` and write the date. Thirty days after that date, **delete the file** and move
   its row to "Retired". A record is never absorbed into a *new* parallel plan; the destination is code, a contract, `docs/knowledge/` or a ROADMAP item.
2. **At most 25 `open` records.** Opening a 26th means absorbing or retiring one first (`tests/unit/test_research_index.py` fails otherwise). New research starts `open` the day it merges.
3. **Every file in this directory appears here** exactly once (the same test), with a status. A new record without a row fails CI.
4. The architecture deep dive's evidence lanes (`architecture-deep-dive-2026-10-18/`) belong to that record and share its status.

## Records

| record | added | status | note |
|---|---|---|---|
| [ARCHITECTURE_DIAGRAM.md](ARCHITECTURE_DIAGRAM.md) | 2025-11-18 | absorbed 2026-10-18 | November 2025 memory-hallucination study; long superseded; retire by 2026-11-17 |
| [EXECUTIVE_SUMMARY.md](EXECUTIVE_SUMMARY.md) | 2025-11-18 | absorbed 2026-10-18 | November 2025 memory-hallucination study; long superseded; retire by 2026-11-17 |
| [IMPLEMENTATION_GUIDE_P0.md](IMPLEMENTATION_GUIDE_P0.md) | 2025-11-18 | absorbed 2026-10-18 | November 2025 memory-hallucination study; long superseded; retire by 2026-11-17 |
| [MEMORY_HALLUCINATION_ANALYSIS.md](MEMORY_HALLUCINATION_ANALYSIS.md) | 2025-11-18 | absorbed 2026-10-18 | November 2025 memory-hallucination study; long superseded; retire by 2026-11-17 |
| [README.md](README.md) | 2025-11-18 | absorbed 2026-10-18 | index of the November 2025 study only; replaced by this index; retire by 2026-11-17 |
| [agent-sessions-off-box-2026-10-04.md](agent-sessions-off-box-2026-10-04.md) | 2026-10-04 | absorbed 2026-10-18 | engineering-off-box.md in knowledge; retire by 2026-11-17 |
| [architecture-deep-dive-2026-10-18.md](architecture-deep-dive-2026-10-18.md) | 2026-10-18 | absorbed 2026-11-02 | task list A-D still being worked; ROADMAP derives from it; retire by 2026-12-02 |
| [samantha-initiative-2026-11-03.md](samantha-initiative-2026-11-03.md) | 2026-11-03 | open | the Samantha Initiative: current state vs code, frontier report (7 lanes), gap analysis, next-gen architecture, roadmap, top ten, experiments, metrics; plan of record for the Samantha direction |
| [samantha-frontier-2026-11-11.md](samantha-frontier-2026-11-11.md) | 2026-11-11 | open | the circuit re-measured eight days on (still open; the break moved from delivery to supply and matching), what landed vs what executes (5 of 23 items), the pendant funnel, the latency waterfall, two lab results (forget lineage, recall matching), the sequence and owner items; builds on the initiative record |
| [gap-audit-2026-11-13.md](gap-audit-2026-11-13.md) | 2026-11-13 | open | whole-system gap audit from five read-only lanes (panel UI, desktop UI, feature map, data model, vision vs reality): the fifteen gaps that matter most, what is broken, built but off, built with no screen, missing entirely, and the staged data plan for calendar, contacts and mail feeds; ROADMAP.md owns the order |
| [nod-deep-dive-2026-11-28.md](nod-deep-dive-2026-11-28.md) | 2026-11-28 | absorbed 2026-11-28 | study of n8n's nod agent (Apache-2.0; copy ideas, no code): one durable approval-and-outcome record in the kernel, scenario harness, tool-result coaching, vault, errands, permissions; its ten-step order is absorbed as the ROADMAP Later block "After the kernel migration (from the nod study, 2026-11-28)" (entered absorbed because the open cap of 25 is full); retire by 2026-12-28 |
| [similar-projects-2026-11-28.md](similar-projects-2026-11-28.md) | 2026-11-28 | absorbed 2026-11-28 | six-lane survey of comparable projects (local voice assistants, real-time voice frameworks, personal agents, memory systems, generated interfaces and home hubs, browser agents and agent safety); its ranked fifteen are absorbed as the ROADMAP Later block "Also after the kernel migration (from the similar-projects survey, 2026-11-28)"; retire by 2026-12-28 |
| [deep-reads-2026-11-29.md](deep-reads-2026-11-29.md) | 2026-11-29 | absorbed 2026-11-29 | fifteen read-only deep reads of comparable projects (Hermes, OpenClaw, Leon, the HA and OHF voice stacks, turn-taking frameworks, Graphiti and other memory systems) at the depth of the nod study: mechanisms by theme, faults in Zoe checked against the code, what not to copy, wording and thresholds; absorbed as the ROADMAP Later block "From the deep reads (2026-11-29)" mapped onto the nod item numbers (entered absorbed because the open cap of 25 is full); retire by 2026-12-29 |
| [generative-interface-review-synthesis-2026-12-01.md](generative-interface-review-synthesis-2026-12-01.md) | 2026-12-01 | absorbed 2026-12-01 | joined conclusion of the four-report generative-interface review (code holds found data, a closed card catalog, seven ordered steps); absorbed as ROADMAP Next 2 to 7 and the lab trials (entered absorbed because the open cap of 25 is full); retire by 2027-01-01 |
| [generative-interface-review-1-landscape-2026-12-01.md](generative-interface-review-1-landscape-2026-12-01.md) | 2026-12-01 | absorbed 2026-12-01 | lane 1 of that review: the film's interface per its designers, shipping and open generative-interface systems, lessons for a voice-first wall panel with children (entered absorbed because the open cap of 25 is full); retire by 2027-01-01 |
| [generative-interface-review-2-zoe-today-2026-12-01.md](generative-interface-review-2-zoe-today-2026-12-01.md) | 2026-12-01 | absorbed 2026-12-01 | lane 2 of that review: what the panel shows today per kind of answer, the composed-card work, ranked steps, the restaurant and trip worked cases (entered absorbed because the open cap of 25 is full); retire by 2027-01-01 |
| [a2ui-deep-dive-2026-12-01.md](a2ui-deep-dive-2026-12-01.md) | 2026-12-01 | absorbed 2026-12-01 | A2UI v1.0 against Zoe's card catalog; the idea taken is a stable card identity with in-place updates (ROADMAP Next 6); one lab trial of a compatible subset; not adopted as a framework (entered absorbed because the open cap of 25 is full); retire by 2027-01-01 |
| [mcp-apps-generative-ui-comparison-2026-12-01.md](mcp-apps-generative-ui-comparison-2026-12-01.md) | 2026-12-01 | absorbed 2026-12-01 | MCP Apps, a generative-UI pattern guide and space-agent against Zoe's cards; one lab trial of an MCP Apps host; model-written pages not adopted (entered absorbed because the open cap of 25 is full); retire by 2027-01-01 |
| [recipes-deep-dive-2026-12-01.md](recipes-deep-dive-2026-12-01.md) | 2026-12-01 | absorbed 2026-12-01 | recipe cards: a small own table or a hidden maintained manager (Mealie lab check), guided cooking with timers, photo-to-card with a confirm step; ROADMAP Next 5 and 7 and the lab trials (entered absorbed because the open cap of 25 is full); retire by 2027-01-01 |
| [kiosk-satellite-deep-dive-2026-12-01.md](kiosk-satellite-deep-dive-2026-12-01.md) | 2026-12-01 | absorbed 2026-12-01 | Kiosk Satellite and neighbours against Zoe's panel: ten gaps, health reporting, a self-reverting update path and panel config as code first (ROADMAP Now 4, Next 9); no code may be copied (licences) (entered absorbed because the open cap of 25 is full); retire by 2027-01-01 |
| [oh-my-openagent-notes-2026-12-01.md](oh-my-openagent-notes-2026-12-01.md) | 2026-12-01 | absorbed 2026-12-01 | ideas from a multi-agent coding harness for the agents that build Zoe (ROADMAP Next 1); not adopted as a tool (entered absorbed because the open cap of 25 is full); retire by 2027-01-01 |
| [music-assistant-inventory-2026-12-17.md](music-assistant-inventory-2026-12-17.md) | 2026-12-17 | absorbed 2026-12-17 | what Music Assistant 2.10.16 can do against what Zoe uses, wraps, duplicates or ignores (providers and how each is added, radio, groups, announcements, API, setup UI); feeds map issue 3013 and tickets 3019-3021 (entered absorbed because the open cap of 25 is full); retire by 2027-01-16 |
| [recall-gate-shadow-replay-2026-11-05.md](recall-gate-shadow-replay-2026-11-05.md) | 2026-11-05 | open | initiative experiment 1 (lane C E2): the recall gate's live shadow log; precision unscorable from logs, real sample 28 adds; synthetic 0.63 (n=24); verdict do not enforce yet, and the fix; the opt-in private trace |
| [architecture-deep-dive-2-2026-10-19.md](architecture-deep-dive-2-2026-10-19.md) | 2026-11-02 | absorbed 2026-11-02 | round 2 (security, traffic, panel, data, tests, iPhone app); task list in the ledger and the modernization queue; retire by 2026-12-02 |
| [stack-currency-and-field-2026-10-27.md](stack-currency-and-field-2026-10-27.md) | 2026-11-02 | absorbed 2026-11-02 | every component vs latest + the four-tier upgrade plan; in the ledger and the queue; retire by 2026-12-02 |
| [synthesis-deep-dive-2026-10-29.md](synthesis-deep-dive-2026-10-29.md) | 2026-11-02 | absorbed 2026-11-02 | the diagnosis and the thirty-day order; sections 2, 5, 7 are in the owner pack; retire by 2026-12-02 |
| [completeness-and-issues-2026-11-02.md](completeness-and-issues-2026-11-02.md) | 2026-11-02 | open | round 4: unfinished inventory, half-built surfaces, code and live issues (sensitive lanes held privately), the TV panel, natural conversation |
| [arousal-detection-licence-scope-2026-10-04.md](arousal-detection-licence-scope-2026-10-04.md) | 2026-10-04 | open | licence decision before any build |
| [tone-of-voice-deep-dive-2026-10-26.md](tone-of-voice-deep-dive-2026-10-26.md) | 2026-10-26 | open | tone-of-voice options and phased plan; owner decisions pending |
| [omi-data-to-teach-zoe-2026-10-26.md](omi-data-to-teach-zoe-2026-10-26.md) | 2026-10-26 | open | pendant data as a teacher: ranked use cases, night-window budget, AU recording law (WA worked example), phased plan; sister of the tone record; owner decisions pending |
| [brain-slot-isolation-2026-10-29.md](brain-slot-isolation-2026-10-29.md) | 2026-10-29 | open | second llama slot vs save/restore vs separate server vs night batching; lab plan and gates; owner decisions pending (lab window, lazy-mode RAM package, slot policy) |
| [bakeoff-ram-latency-optimisation-2026-10-06.md](bakeoff-ram-latency-optimisation-2026-10-06.md) | 2026-10-07 | absorbed 2026-10-18 | bake-off closed; retire by 2026-11-17 |
| [bakeoff-run-20261006-0935.md](bakeoff-run-20261006-0935.md) | 2026-10-06 | absorbed 2026-10-18 | run record; verdict in 10-08 decision; retire by 2026-11-17 |
| [bakeoff-run-20261008-1805.md](bakeoff-run-20261008-1805.md) | 2026-10-08 | absorbed 2026-10-18 | run record; verdict in 10-08 decision; retire by 2026-11-17 |
| [bakeoff-setup-verification-2026-10-06.md](bakeoff-setup-verification-2026-10-06.md) | 2026-10-06 | absorbed 2026-10-18 | instrument check; done; retire by 2026-11-17 |
| [barge-in-duck-decide-resume-2026-10-04.md](barge-in-duck-decide-resume-2026-10-04.md) | 2026-10-04 | open | Pi lab outstanding |
| [best-ideas-register-2026-10-09.md](best-ideas-register-2026-10-09.md) | 2026-10-09 | absorbed 2026-11-03 | borrow list carried into the Samantha Initiative record (frontier report + top ten); retire by 2026-12-03 |
| [brain-extraction-stack-best-practice-2026-10-05.md](brain-extraction-stack-best-practice-2026-10-05.md) | 2026-10-05 | absorbed 2026-10-18 | findings fixed or in open-problems; retire by 2026-11-17 |
| [common-questions-ha-intents-2026-10.md](common-questions-ha-intents-2026-10.md) | 2026-10-14 | open | everyday-command follow-ups open |
| [communication-preferences-2026-10.md](communication-preferences-2026-10.md) | 2026-10-16 | open | code exists since (change_notices.py, ZOE_CHANGE_NOTICES default off; docs/knowledge/change-notices.md) |
| [companion-field-vs-samantha-2026-10-03.md](companion-field-vs-samantha-2026-10-03.md) | 2026-10-03 | absorbed 2026-10-18 | folded into beat-the-bar and ROADMAP; retire by 2026-11-17 |
| [credential-vault-2026-10.md](credential-vault-2026-10.md) | 2026-10-18 | open | lab and broker code exist (labs/credential-vault/, account_secrets.py); owner decisions pending |
| [failure-fed-proposals-2026-10-04.md](failure-fed-proposals-2026-10-04.md) | 2026-10-04 | absorbed 2026-10-26 | runtime half + router retrain built as the struggle detector phases 1-3 (docs/architecture/struggle-detector.md); the unbuilt ledger, digest, tickets and the four owner decisions carried to knowledge/open-problems.md (2026-10-27); retire by 2026-11-25 |
| [flue-and-agent-runtimes-2026-10-03.md](flue-and-agent-runtimes-2026-10-03.md) | 2026-10-04 | absorbed 2026-10-18 | Flue 2.x cutover done; retire by 2026-11-17 |
| [identity-presence-scorecard-2026-10.md](identity-presence-scorecard-2026-10.md) | 2026-10-13 | open | score-card engine not built |
| [incomplete-turn-marker-2026-10-04.md](incomplete-turn-marker-2026-10-04.md) | 2026-10-04 | absorbed 2026-10-18 | built (incomplete-turn marker); retire by 2026-11-17 |
| [inference-speech-stack-2026-10-03.md](inference-speech-stack-2026-10-03.md) | 2026-10-04 | absorbed 2026-10-29 | swa-full, cache-ram sizing and the B0.4 build landed; unfinished rows carried to knowledge/open-problems.md (section "Carried from the inference + speech stack audit"); llama.cpp currency and slots continue in brain-slot-isolation-2026-10-29.md; retire by 2026-11-28 |
| [infra-data-config-2026-10-03.md](infra-data-config-2026-10-03.md) | 2026-10-04 | absorbed 2026-10-18 | findings fixed or in open-problems; retire by 2026-11-17 |
| [integration-stack-docs-vs-zoe-2026-10-05.md](integration-stack-docs-vs-zoe-2026-10-05.md) | 2026-10-05 | absorbed 2026-10-18 | findings fixed or in open-problems; retire by 2026-11-17 |
| [memory-arm-hm-hindsight-mempalace-2026-10-06.md](memory-arm-hm-hindsight-mempalace-2026-10-06.md) | 2026-10-06 | absorbed 2026-10-18 | bake-off closed; retire by 2026-11-17 |
| [memory-bakeoff-decision-2026-10-08.md](memory-bakeoff-decision-2026-10-08.md) | 2026-10-08 | absorbed 2026-10-18 | decision KEEP_Z0 in docs/CANONICAL.md and memory; retire by 2026-11-17 |
| [memory-fidelity-audit-2026-10-05.md](memory-fidelity-audit-2026-10-05.md) | 2026-10-05 | open | follow-ups owed in the audit |
| [memory-system-decision-2026-10-05.md](memory-system-decision-2026-10-05.md) | 2026-10-05 | absorbed 2026-10-18 | decision recorded; superseded by 10-08 verdict; retire by 2026-11-17 |
| [mempalace-agent-arm-2026-10-07.md](mempalace-agent-arm-2026-10-07.md) | 2026-10-08 | absorbed 2026-10-18 | bake-off closed; retire by 2026-11-17 |
| [mempalace-chroma-best-practice-2026-10-05.md](mempalace-chroma-best-practice-2026-10-05.md) | 2026-10-05 | absorbed 2026-10-18 | findings fixed or in open-problems; retire by 2026-11-17 |
| [mempalace-deep-dive-2026-10-06.md](mempalace-deep-dive-2026-10-06.md) | 2026-10-06 | absorbed 2026-10-18 | bake-off closed; retire by 2026-11-17 |
| [night-mind-2026-10-09.md](night-mind-2026-10-09.md) | 2026-10-09 | absorbed 2026-10-18 | knowledge/night-mind.md; retire by 2026-11-17 |
| [omi-gap-audit-2026-10.md](omi-gap-audit-2026-10.md) | 2026-10-17 | open | findings still being closed (P0/P1 follow-ups) |
| [omi-press-to-record-firmware-2026-10.md](omi-press-to-record-firmware-2026-10.md) | 2026-10-13 | open | firmware path undecided |
| [panel-anywhere-2026-10.md](panel-anywhere-2026-10.md) | 2026-10-17 | open | code exists since (relay_ingress.py, ZOE_RELAY_* default blank; docs/knowledge/panel-relay-r1-box.md) |
| [panel-remote-access-2026-10.md](panel-remote-access-2026-10.md) | 2026-10-16 | open | design only; away P1 landed, link home not built |
| [people-graph-temporal-model-2026-10-05.md](people-graph-temporal-model-2026-10-05.md) | 2026-10-05 | absorbed 2026-10-18 | ADR-relationship-memory; retire by 2026-11-17 |
| [person-likeness-2026-10-09.md](person-likeness-2026-10-09.md) | 2026-10-09 | absorbed 2026-11-03 | restraint/salience rules carried into the Samantha Initiative record (lane F); retire by 2026-12-03 |
| [personality-identity-layer-2026-10-04.md](personality-identity-layer-2026-10-04.md) | 2026-10-04 | absorbed 2026-10-18 | persona layer phase 0 built; retire by 2026-11-17 |
| [presence-without-sensors-2026-10-04.md](presence-without-sensors-2026-10-04.md) | 2026-10-04 | open | not built |
| [pull-not-push-inbox-2026-10-04.md](pull-not-push-inbox-2026-10-04.md) | 2026-10-04 | absorbed 2026-10-18 | proactive/pull.py and lines.py contract bullets; retire by 2026-11-17 |
| [samantha-context-engineering-2026-09-29.md](samantha-context-engineering-2026-09-29.md) | 2026-09-29 | absorbed 2026-10-18 | context manager built and live; retire by 2026-11-17 |
| [samantha-flags-ab-2026-10-06.md](samantha-flags-ab-2026-10-06.md) | 2026-10-06 | absorbed 2026-10-18 | A/B done; flags flipped; retire by 2026-11-17 |
| [samantha-gap-register-2026-10-09.md](samantha-gap-register-2026-10-09.md) | 2026-10-09 | absorbed 2026-11-03 | ranked gaps carried into the Samantha Initiative record (gap analysis, section 3); retire by 2026-12-03 |
| [samantha-mind-layer-2026-10-07.md](samantha-mind-layer-2026-10-07.md) | 2026-10-08 | absorbed 2026-11-03 | scorecard + loop definition carried into the Samantha Initiative record (lane D); retire by 2026-12-03 |
| [scout-companion-voice-persona-2026-10-07.md](scout-companion-voice-persona-2026-10-07.md) | 2026-10-08 | absorbed 2026-10-18 | folded into what-gets-us-closer / best-ideas; retire by 2026-11-17 |
| [scout-memory-cognition-2026-10-07.md](scout-memory-cognition-2026-10-07.md) | 2026-10-08 | absorbed 2026-10-18 | folded into what-gets-us-closer / best-ideas; retire by 2026-11-17 |
| [scout-setups-inference-hardware-2026-10-07.md](scout-setups-inference-hardware-2026-10-07.md) | 2026-10-08 | absorbed 2026-10-18 | folded into what-gets-us-closer / best-ideas; retire by 2026-11-17 |
| [self-building-skills-2026-10-04.md](self-building-skills-2026-10-04.md) | 2026-10-04 | open | not built |
| [speaker-gate-rebuild-2026-10-04.md](speaker-gate-rebuild-2026-10-04.md) | 2026-10-04 | absorbed 2026-10-18 | speaker gate built; retire by 2026-11-17 |
| [speaker-gate-step1-results-2026-10-05.md](speaker-gate-step1-results-2026-10-05.md) | 2026-10-04 | absorbed 2026-10-18 | speaker gate built; retire by 2026-11-17 |
| [speaker-model-bakeoff-2026-10.md](speaker-model-bakeoff-2026-10.md) | 2026-10-12 | absorbed 2026-10-18 | ResNet34 dual-run built (docs/knowledge); retire by 2026-11-17 |
| [speaker-resnet34-optimisation-2026-10.md](speaker-resnet34-optimisation-2026-10.md) | 2026-10-13 | absorbed 2026-10-18 | built into zoe_speaker_resnet34.py; retire by 2026-11-17 |
| [speech-stack-docs-vs-zoe-2026-10-05.md](speech-stack-docs-vs-zoe-2026-10-05.md) | 2026-10-05 | absorbed 2026-10-18 | findings fixed or in open-problems; retire by 2026-11-17 |
| [structural-floors-2026-10-09.md](structural-floors-2026-10-09.md) | 2026-10-09 | open | enforce flip pending (shadow) |
| [telegram-calls-voice-photos-2026-10-04.md](telegram-calls-voice-photos-2026-10-04.md) | 2026-10-04 | open | not built |
| [tools-best-practice-program-2026-10-05.md](tools-best-practice-program-2026-10-05.md) | 2026-10-05 | absorbed 2026-10-18 | program items landed or in open-problems; retire by 2026-11-17 |
| [what-gets-us-closer-2026-10-07.md](what-gets-us-closer-2026-10-07.md) | 2026-10-08 | absorbed 2026-10-18 | folded into best-ideas register; retire by 2026-11-17 |
| [zoe-abilities-connectors-2026-10.md](zoe-abilities-connectors-2026-10.md) | 2026-10-16 | open | research done; code exists since (connected_accounts.py, ZOE_CALENDAR_FEED default off; docs/knowledge/connected-accounts.md) |
| [zoe-action-agent-2026-10.md](zoe-action-agent-2026-10.md) | 2026-10-12 | open | research only; owner answers pending |
| [zoe-context-audit-2026-09-29.md](zoe-context-audit-2026-09-29.md) | 2026-09-29 | absorbed 2026-10-18 | audit PRs merged; retire by 2026-11-17 |
| [zoe-memory-bench-design-2026-10-05.md](zoe-memory-bench-design-2026-10-05.md) | 2026-10-05 | absorbed 2026-10-18 | bench built (zmb); retire by 2026-11-17 |

## Lane bundles

Folders of research from one multi-lane round; each has its own `index.md` listing its files.

- [architecture-deep-dive-2-2026-10-19](architecture-deep-dive-2-2026-10-19/index.md)
- [architecture-deep-dive-2026-10-18](architecture-deep-dive-2026-10-18/index.md)
- [completeness-and-issues-2026-11-02](completeness-and-issues-2026-11-02/index.md)
- [samantha-frontier-2026-11-11](samantha-frontier-2026-11-11/index.md)
- [samantha-initiative-2026-11-03](samantha-initiative-2026-11-03/index.md)
- [stack-currency-and-field-2026-10-27](stack-currency-and-field-2026-10-27/index.md)

## Retired

None yet. Every absorbed record was marked absorbed on 2026-10-18 (the first pass of this index), so none is due before 2026-11-17; the five November 2025 files (`README.md` and the four memory-hallucination studies) are the oldest and the first to go.
