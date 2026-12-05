---
type: register
audience: owner + all agents
---
# Follow-ups register

Small things found in review or live use that were deliberately not fixed in the
PR that found them. One line each: what is wrong or missing, where (file:line as
last seen, so grep the symbol if it moved), the source PR, and the kind:
**bug**, **test gap**, **check** (something owed a look), **security**, **docs**.

**What goes here:** findings deferred from PR reviews (including the review round
cap's test-only gaps), small bugs, checks owed.
**What does not:** ideas go to [IDEAS.md](IDEAS.md); the order of work goes to
[ROADMAP.md](ROADMAP.md).

**Rules**
- When a PR merges with deferred findings, add them here in the same or the next PR.
- Follow-ups are fixed in batches, one PR per area (the area headings below).
- A fixed item is deleted with the fixing PR's number in the commit message. The
  register lists only what is still open; git history is the record of what closed.
- Bugs and security come first within an area, then test gaps.

## Home & climate

- **security** HA's port 8123 may be reachable from the LAN without the nginx `/ha/` gate, and host networking adds per-integration listeners (climate call-back, WebRTC, discovery). The compose change must bind HA to loopback and list every LAN port; check `docker-compose.yml`, `tests/unit/test_compose_loopback_binds.py`, `test_host_firewall_ruleset`, `modules/test_validate_module_security`. (home work 2026-11-30)
- **bug** HA runs on host networking from a compose override outside the repo; a plain recreate (deploy touching HA, HA upgrade) reverts it. Move it into `docker-compose.yml` and re-check before any HA recreate. (home work 2026-11-30)
- **bug** `touch/home.html:4202` `_dvList`: a late device-list response can overwrite another dialog; needs the dialog-child guard. (#2789)
- **bug** `setup-home.js:38` save-timeout message says "Nothing was changed" though `rooms.py:359` may have committed; say "not confirmed, reload to check". (#2789)
- **bug** `setup-home.js:120` enables Rename for a panel adult-voice-session viewer while the rename route stays member-only (flag off). (#2789)
- **bug** `routers/ha_control.py:177` panel climate writes never send `check_limits`, so the bridge range check covers spoken settings only (flag on). (#2789)
- **bug** A child's spoken title like "Word: rest" reads as a URI scheme and is adult-only on the HA play path; require a non-space after the scheme or use a known-scheme list. (#2716)
- **check** Unlock/open asks from a non-adult over chat gave a half-sentence from the brain and no tool call; the refusal path is proven by tests only. Re-check live. (#2715)
- **check** A trial custom component and local config in the live HA config are untracked: add `.gitignore` entries for `homeassistant/custom_components/fglair_local/` and `homeassistant/harmony_*.conf`, and keep per-household HA config outside the tracked `configuration.yaml` (a deploy fast-forward refuses when an incoming commit touches a locally modified tracked HA file). (live checkout 2026-11-30)
- **check** The `music_jsruntime_probe` was not run after bgutil 2.0.2 went live; run it next time Music Assistant is up. (#2768)
- **test gap** `test_home_climate.py:80,82` lamp / named-room tests pass an empty or pre-filtered list; exercise the resolver with lamp plus climate devices. (#2789)
- **test gap** `test_ha_bridge.py:416` slow-read tests patch the cap to 0.05; assert the shipped 1.5 s default. `:387` wrong-domain cases send `hvac_mode` instead of each action's own field. (#2789)
- **test gap** `labs/zoe-os/tests/test_music_home_door.py:168` loops over its own fixed `_CHILD_MAY`/`_GUEST_MAY`, not `home_door.RESTRICTED_MAY`; `:372` documented control (`heating.set`) is already in the expected table. (#2789)
- **test gap** The shared-actor same-as-main test derives main's values from verbatim lines instead of running main, and does not drive a lookup in the turn. (#2789)
- **test gap** `test_home_temperature.py:968` intent-dispatch identity test never calls the real endpoint. (#2789)
- **test gap** `test_home_devices_postgres.py:100` room-move test needs a synchronised reader or a negative control. (#2789)
- **test gap** `test_setup_home.js` late-reply guard is checked by source only (harness `El` lacks `firstElementChild`). (#2789)

## Reminders

- **bug** `create_reminder_record` callers (REST, MCP, spoken, background makers) hold a pool connection while create schedules the job and `schedule_reminder` borrows another: pool exhaustion or deadlock near 10 concurrent creates. (found via #2686)
- **bug** `reminder_scan.py:312` / snooze: after a failed snooze insert the kept original job is superseded (schedule generation already bumped) and delivery is lost; bump in the same transaction as the insert, or restore on failure. (#2780)
- **bug** `reminder_scan.py:312` re-arm/registration race under concurrency (stable id + `replace_existing` collapses it; a lock would close it). (#2780)
- **bug** Snooze cleanup would delete another owner's scheduled row for a re-owned reminder (nothing re-owns today). (#2780)
- **bug** `proactive.engine.fire_notification`: quiet-hours deferral reschedules non-reminder nudges via `schedule_reminder` with `item_id` = person id; the reminder fire path discards jobs with no matching reminder, so deferred nudges are lost. (found via #2686)
- **bug** `intent_router.py:2909` cancel note is keyed by title digest; bind it to the conversation/create id. "Cancel that" straight after a create on the chat path is not bound (falls to the brain, ~8 s, "did not manage"). (#2686)
- **bug** `pending_suggestions.py:1241` deferred callback uses the in-transaction row; re-read after commit and honour forget before broadcast, schedule, shadow. (#2686)
- **bug** Spoken "cancel that" a second time on voice does not get `after=reminder_create` (works on chat). (#2693)
- **bug** `reminder_service.py:716` snooze tool adds a DB read with `ZOE_OS_REMINDERS` on, though the door contract says it adds none; re-check now both fixes are on main. (#2694)
- **bug** MCP `reminder_snooze` `UnboundLocalError` (fixed by #2687; re-check) and a people nudge that repeats at 9 o'clock. (#2653/#2687)
- **bug** A fast ack before the delivery update commits is overwritten by the delivery note; skipped acks do not set `acked_at`; an unreadable timestamp stamps `delivered_unacked` with `age_s=-1` (require more than 10 s of evidence); the 5-row window can drop an old unacked nav. (#2724)
- **check** One create logged two schedule lines (`proactive.triggers.reminders` and `reminder_scan`, same due time); it fired once. Confirm there is no double schedule or fire. (reminders live 2026-12-01)
- **test gap** `test_reminder_one_job_per_reminder.py:885` negative control does not interleave the delete; `:519` must assert the delivered member and text come from the claimed row. (#2780)
- **test gap** `test_reminder_schedule_calls_scan.py` cannot see aliased `schedule_reminder` or `**kwargs` `item_id`; harden or route item scheduling through one function. (#2780)
- **test gap** `test_reminders_kernel_door` greps `2099`, which can appear inside a nanosecond stamp (flaky). (#2780)
- **test gap** No real-Postgres test for the snooze path. (#2780)
- **test gap** Startup-latency test runs a copy of the scheduling line, not `main.lifespan`; drive the lifespan. (#2689)
- **test gap** Alarms split-edit guard uses `updated_at` equality as its version token; add a per-write version column (migration). (#2689)
- **test gap** `test_os_shadow` FakeKernel: GC restore is not in a `finally`, and out-of-order nested close re-enables GC; use a refcount and `finally`. (#2689)

## Routines

- **bug** `routines_tier.py:141` "no number" guard misses spelled-out quantities ("take two drills" passes, "take 2 drills" is rejected); cover both. (#2607)
- **bug** `routines_dialogue.py:720` status answers "Yes" when one line is done but another is paused or skipped; answer "not all". Status wording when no item is marked taken ("Not yet"), all skipped, or paused needs tests. (#2785, #2787)
- **bug** `routines_store.py:847` a days change hides an already-copied day in `day_copy`; read the existing copy before the schedule check. (#2785)
- **bug** A routine paused after today's copy exists gives no answer on start; `pause_routine` should mark today's copied lines. (#2771)
- **bug** An existing routine's days cannot be changed (PATCH takes name only; panel only at creation); add days to PATCH and the edit UI. (#2771)
- **bug** "Today and tomorrow" one-off is accepted for one day; an expired day with only one-off lines is never settled or missed. (#2607)
- **bug** The night digest's richer wording of a member row is refused as an edit, then stored approved beside it (duplicate) while the authority wall acts. (kernel quality pass)
- **check** Switch-on prerequisites for `ZOE_ROUTINES`: creation must exist (nothing outside tests creates a routine or permanent step); the desktop Permissions entry (carer/parent/guardian) must land; the pause verb (anyone in the household may pause) is not built; a carer or recognised adult may tick a child's step (today subject-only); migration 0082 on 0081 renumbers if another PR adds a revision on 0081; the routines rehearsal must be updated for the child-may-add rule. (#2739, #2785)
- **bug** `touch/home.html:4559` the Permissions section only shows if `ZoePermissions` loaded before Settings renders; mount it from the script's onload too. (#2785)

## Memory & forget

- **bug** `memory_service` ~4672: with shadow state present and `_physical_erase` returning `{"ok": false}` on the `finish_missing=False` path, mark the plan failed so the park is retained. (#2631, P1)
- **bug** A non-shadow word-erase failure in "forget that" still answers "Done"; fail honestly and keep the retry target. (found via #2631)
- **bug** `memory_space.forget_row`, `guardian_forget` and `memory_curation._forget_locked` report a forget as done when `erase_rows` soft-fails (physical not ok), so text may stay on disk while the user hears "forgotten". (#2679, pre-existing)
- **bug** Kernel forget races (lists flag-on): a timed-out ask recorded after a later forget; queued `list_report` writes a receipt after forget with no generation check; `_door_undo` loses the corrective forget if `_pending_add` fails. Class fix: a kernel-side per-member erase tombstone plus generation on every ask/report. (#2681)
- **bug** `list_service.py:148` reports before the caller's outer transaction commits (pending_suggestions); `labs/zoe-os/zoe_os/lists.py:112` receipt and recovery intent are not one kernel transaction. (#2681)
- **bug** `shadow_daemon.py:283` a member removed from the roster and then whole-person forgotten is not added to `self.forgotten`; a later re-add writes a grant naming them without a new act. (#2684)
- **bug** `shadow_daemon.py:190` whole-person forget tombstones the grant record; `GrantStore.of()` then rejects the in-memory grant for a member still on the roster, so their shadow actions fail until restart. (#2632)
- **bug** `list_service.py:128` / `os_shadow.py:1318` owner stamp is read after an awaited list lookup; snapshot stamps before the await. (#2682)
- **bug** `os_shadow._ask` (~1590): a new member added just after another's roster rewrite gets `unknown_person` on their first asked-first change (live for lists/notes/journal); also keep the kernel roster current automatically. (pre-existing, #2682)
- **bug** `skybridge_service.py:5675` an edit ask stays open if the turn is cancelled during the memory-fact store (`CancelledError` not caught); close it in a `finally`. (#2700)
- **bug** `os_shadow_report.py:31` a marker glued to garbage (`OS_SHADOW_LIST_ADDgarbage`) is neither record nor rejection; `:121` an unrecognised kernel state counts as answered and enters latency p95. (#2625)
- **bug** First kernel record for a new member may be "objected" once (kernel not yet re-read `people.json`); test against the real kernel or re-read on miss. (#2710)
- **bug** Per-row kernel forget needs the row id on the remember's done report (a wire change). (#2788)
- **security** Before the memory door is switched on: wrap `request_scope()` set-up so a failure falls through unscoped (gate response unchanged), wrap each APScheduler job in a scope at registration, and fix `conftest.py:206` STRICT_SCOPE bypass (any test frame on the stack disables strict), then re-run the full suite strict. (#2708)
- **check** Live log: look for `ZOE_OS_ACT ... reason=worker` (a lookup outside any request or job scope is not recorded) and `OS_SHADOW area forget escalated scope=person`; any live path hitting the first needs a scope. (#2782, #2788)
- **test gap** `test_os_roster_sync.py:527` caller scan misses aliased imports and follows only one rebinding (`make = create`); `:617` cover the asked-first change on a worker thread. (#2684, #2685, #2779)
- **test gap** `test_lists_kernel_door.py:394` vacuous stamps-dict assertion. (#2682)
- **test gap** One-writer scan does not fold string concatenation (`BinOp Add`) or `UPDATE ONLY` / `DELETE FROM ONLY`; use `sql_scan.py`. (#2686, #2690)
- **test gap** `test_cross_member_read_sweep.py:93` merges every assignment to a variable, so an earlier scoped SQL masks a later unscoped one; track assignments separately with a negative control. (#2667)
- **test gap** Single-writer pin for `home-levels.json`: extend to a repo-wide scan (no module other than `home_level` opens or writes it). (#2703)
- **test gap** `test_people_kernel_door.py:670` day-review guarded zero-row test checks source text only; drive `write_person_relation` with a zero-row update and assert "failed". (#2700)
- **test gap** Let-go tests: add reversed two-pointer cases (forgotten/missing row on `superseded_by_id`, live on `duplicate_of`). (#2732)
- **test gap** End-to-end test driving review(approve) -> `_apply_edge_dispute` -> `ask_contact` after a confirmed forget, asserting entry-point stamps reach the ask. (#2708)
- **test gap** Scans limited to `services/zoe-data` (`scripts/maintenance/memory_supersede_collateral_audit.py` `restore_superseded` unlisted); `getattr` with a non-literal name; container handles. (#2704)
- **test gap** `LATE_MEMBER_KNOWN` accepts 14 late-member sites and pass-on helpers are checked only for `acting=`; floats rounded to 4dp and returned memory objects reduced to id/text/status in the comparison. (#2706, #2705)
- **test gap** Sender scan misses a client passed as an argument (#2710); door-on comparison sorts consecutive SQL (#2713); timer pin calls `cancel_any_timer`/`_resolve_timer` directly, bypassing panel/voice/skybridge entry points (#2688); `_isolated` guard accepts symlinks (#2711).
- **test gap** Offered memory fuzz-corpus cases (non-blocking): "red lovely box replacement prices", "0491 big green 570 big green 006", "red big box", "PO-Box-1234", "PO.Box.1234". (#2527)
- **test gap** `test_zmb_runner::test_the_artifact_never_carries_household_text` flaked on a short synthetic date string; match generated names, not short dates. (#2697)
- **test gap** `test_kernel_forget_scope.py::test_an_area_forget_of_a_former_member_keeps_them_forgettable_...` failed once in CI with `ShadowForgetUnavailable`; wait for the shadow daemon in the fixture. (#2787, flake)
- **test gap** `test_kernel_door.py::test_every_area_shares_one_thread_and_one_connection` times out on the hosted runner (first ask ~958 ms); warm the door worker first. (flake)

## Kernel (Zoe OS)

- **bug** Lookups switch-on must also set `ZOE_OS_LOOKUPS=kernel` in the brain sidecar env; the lookup roster refresh cannot start from a worker thread. (#2710)
- **bug** `proactive/scheduler.py:18,23` import `AsyncIOExecutor`/`kernel_door`/`os_shadow` lazily (only when a door is on); pin `functools.partial` and spawned async tasks in the strict-guard tests. (#2781)
- **bug** A flag-on authority wall can send a stored list name that differs from the requested one (Shopping -> Groceries); the reconcile report would read it as kernel-only. Send the resolved name. (#2639, file not on main; check when it returns)
- **test gap** `conftest.py:230` excuses any test-dir function named `test*` immediately; tighten to the real pytest test function. (#2781)
- **test gap** `tests/test_request_scope.py:242` `_gated()` must reset `_GateStandIn.calls` via `monkeypatch.setattr`. (#2781)
- **test gap** `test_night_window.py:3055,3098` `wake_order()` iterates `RESTORE_ORDER`, so it is vacuous for order; compare the recorded sequence. `:3624` duplicate-name scan should walk nested compound statements. (#2782, #2783)
- **test gap** `test_lookups_messages_kernel_door.py:1314` refused-chat test must use a cited source plus a screenshot stub that records or fails, to pin no-outbound-fetch on refusal. (#2710)
- **test gap** Read-timeout/5xx tests assert only the absence of wording (#2733); a write that returns 200 without `ok:true` gives a generic unconfirmed message without "do not try again", and any sent write lacking `ok:true` should say "outcome unknown, do not try again" including `set_timer` (#2733).

## Router

- **bug** `export_router_heads.py:319` refuse export when `--heads agree` lacks calibration (or a typo'd name), with tests. (#2784)
- **bug** `voice_clip_checks.py:255` `router_watch` merges partial owner labels per field like `check_clip`; fix before judging the step-2 switch-on replay. (#2784)
- **test gap** `test_router_policy_agree.py:496` shared-budget test does not advance a clock during decode (a fresh budget would also pass). (#2784)
- **test gap** `test_interrupt_after_model_swap_rolls_back` passes on the guard's early refusal; stub the guard and assert the post-swap failure is reached. (#2784)

## Voice

- **bug** Retry offer from the write-claim guard is not in the brain's history (#2763 fixed the offer); remaining: the history window is about 250-400 tokens, a pending-contact offer appears on unrelated turns, and there is no tool to correct a person's name. (live session 2026-11-29)
- **bug** `unclear_turn` check before warm-up loads lexicons on the loop (skip the note until warm); matcher-claimed text can still get the note; the startup-warm test is source-only. (#2725)
- **bug** `_bg_release` bookkeeping fault can escape on the non-streaming background path; wrap fail-open. (#2734)
- **bug** `measure_wake.py:993` replay applies the gate after the min-interval (live applies it before); a full writer queue in `zoe_voice_daemon.py:1140` drops `WAKE_FIRE` lines. (#2728)
- **bug** Voice recordings: the newest 24 showed speech in only 14 (below the 60% floor); wake false-triggers and Silero missing real speech are unresolved. (2026-11-18, re-measure)
- **check** `docs/knowledge/voice-feel-switch-on.md:106` clean-tail gate compares `close=` within deep/quiet but clean-tail turns become "clean" (excluded), and `close=` is the configured limit, not elapsed time; `:32` inventory omits the built-but-dark `ZOE_VAD_HESITATION_TAIL_MS`. (#2602)
- **check** Auth adds a pooled DB read on every member session-cache miss (relay, member-bound device tokens, voice auth), pool wait up to 10 s; measure voice-auth latency under contention and consider a short positive "not under removal" cache. (#2669)
- **check** The Self-Hosted Tests workflow runs the full zoe-data suite on the Jetson on every push to main and inflates replay timing (cold TTFT 898 ms under it); make the probe wait for an idle runner or take `/tmp/zoe-voice-harness.lock`. (probe/CI)
- **check** Re-baseline cold TTFT once the warm-import change (#2760) is in, on a quiet box. `docs/knowledge/voice-pipeline.md:583` says preload includes held service modules; now third-party top-level only. (#2760)
- **test gap** Quiet-wake test is synthetic (`test_voice_daemon_wake_gate.py:140` uses a tone): add labelled real quiet-speaker wakes (owner labels 6 quiet wakes before switch-on). (#2728)
- **test gap** Ready-order test vacuous (#2729); test counts sha256 calls as curl and multi-sentence errors (#2729); brain-gate scanner misses built URLs/send and recording uses fakes (#2734); card composer (skip) can start while a conversation is hot (#2734); flag-off test stub vacuous (#2725).

## Brain sidecar

- **security** `flue-zoe-brain-2x` listens on `*:3579` (all interfaces); the token gate fails closed and no off-box clients were seen 2026-12-05. Bind to 127.0.0.1 (owner to OK). (Muse optimisation doc 10.9)
- **bug** `flue-zoe-brain-2x` `recall_precedence_doctrine.test.ts` "doctrine stays short and imperative for the 4B model" fails on main (532/533) and the whole TS suite is not in CI; fix it, then add the suite to CI (marker-equivalent).

## Panel UI

- **bug** `settings.html:1783` "Permanently delete" calls `DELETE /api/admin/users/{id}` without `permanent=true`, so zoe-auth only deactivates; even permanent removes auth rows only, never zoe-data memory (owner rule 2026-11-15: member delete erases everything). Not covered by #2598.
- **bug** `settings.html:1835` stops polling on "retrying" and the member is already in `resumedRemovals`, so a background retry that finishes is not shown until Settings is reopened; keep a slow poll. (#2669)
- **bug** Calendar card for another date opens Day on today; pass the date. (#2762)
- **bug** Notifications: spoken "You have N notifications" counts raw unread rows capped at 50; "Clear all" disappears when more rows remain; a panel device notice can sit behind 500 newer private rows; tapped notice detail is cut at 400 chars; device query `LIMIT 500` runs before `_sealed` rejects unreadable payloads; Settings opened before the first inbox poll can hide an older actionable notice; the cleared-proposal history reads 50 rows. (#2723)
- **bug** "Show my contacts" from an unidentified speaker does not reach navigation (needs identity plus the `people_search` gate). (#2764)
- **test gap** Flag-off inbox pin compares selected values vs captured main, not the full response byte for byte. (#2723)

## Landing & tooling

- **bug** `after_voice_more.sh` re-appends a held PR to `voice-pending` every ~5 s through the default branch (`landing_requeue_decision` should drop it when `landing_is_held`), keeping the test lane shut (tm.sh exit 97); also do not re-queue rc 6/143. (2026-12-03)
- **bug** `release_on_green.py`: a watcher started on head A released after head B was pushed, on A's green validate; re-read the head each poll and require validate green on that head. (2026-11-29)
- **bug** A lander does not re-check the gate during its probe, so a manually started night window can overlap (the window then refuses). (#2731)
- **bug** `scripts/setup/p0-deroot/libexec/zoe-db-exec:53-56` 4 KiB exclusion-list limit bypassed: command substitution strips trailing newlines before `${#list}` and `head` ignores the rest; check the raw byte count before stripping. (#2494)
- **bug** `cross_review_polly.sh:48` / `cross_review.sh:91` bound the `sudo -n -l` probe with a timeout and count it in the budget. (#2627)
- **test gap** `test_cross_review_fallback.py:784` default-order test covers only codex success; add codex-fails -> pi runs. (#2661)
- **test gap** `tests/test_panel_auth.py` fails to import when run alone (`routers/auth.py` shadows top-level `auth`); mixed with house_state/relay/auth/member_delete files it gives 20 failures and 42 errors (`proactive` is not a package). Fix the import path or conftest. (pre-existing)
- **test gap** Test pollution: running the 96-98 zoe-data test files that use auth in one process makes `test_struggle_e2e`, `test_transcript_check` and `test_settings_member_delete` fail with 401/403; each passes alone. Find the polluter (dependency_overrides, a monkeypatched auth function, or the session cache) and add a conftest reset. (pre-existing)
- **test gap** `tests/unit/test_samantha_person_checkout.py`: 3 fail when run alone ("no such column: end_date"), pass in the full lane; order-dependent schema setup.
- **test gap** Collected integration/e2e tests and `test_tool_calling` "Add bread to shopping list" post to the running app as `test_user`; use a sandbox user/app, never the live household lists. (#2717)
- **test gap** Guard checker permits rebinding `_sys.exit` inside the refusal branch; check `_sys`/attr rebinding and require the guard body to be exactly print + exit. (#2717)
- **test gap** #2759 r4: narrow the three strict xfails to the known outcome (`pytest.raises` or a targeted assert); the stays-forgotten later-mention assertion needs a control showing the mention would store without the forget. (#2759)
- **check** The full zoe-data lane grew swap by 373 MB in one run; look at the full lane's memory use and the test-lane memory guard. (safe-test, 2026-11-30)
- **check** cloudflared 2026.10.0 -> 2026.10.2 or later (intermediate-certificate compromise noted in Cloudflare's 2026-10-20 post): update, redeploy, verify version and tunnel connected.
- **docs** Runbook examples next to live config should not be paste-runnable (placeholder guard or comment-prefixed): a docs helper ran an example as shell and appended a placeholder to the switch-on env file. (near-miss 2026-11-30)

## Security

- **security** `pull_request_target` is blocked by default in public repos: confirm `voice-gate.yml` still reports on a PR head and the break-glass label works; the owner must add an Actions event policy allowing `pull_request_target` scoped to `voice-gate.yml` and `break-glass.yml`. (2026-12-02)
- **security** `plan-loop` switch-on: `detect_strict` must also cover present-tense self-assessments under `ZOE_MEDICAL_SELF_ASSESS=enforce`. (#2509)

## Docs

- `docs/architecture/zoe-os-clean-house.md:576` MCP heading says 59 tools; `mcp_server.py` registers more. (#2651)
- `docs/architecture/zoe-os-clean-house.md` X09 (:424) must carry the "keep until promotion workflow retired" prerequisite from :721; severity totals (:796) should be 150 medium / 185 low, DOC subtotal 4 medium / 10 low. (#2651)
- Zoe OS design record (#2644): removal migration needs edit provenance (:492); outage table vs reminders still firing (:141); C.5 provenance carried with data, not a turn-only marker (:441); drop the "low-sensitivity" claim, schedules and relationships are sensitive (:215).
- `docs/architecture/zoe-os-implementation-map.md:966` Q5 still proposes the child-AGENTS.md exemption; mark it answered per the owner's 2026-11-16 decision (rule stands, kernel genericised before WP-03). (#2636)
- `docs/research/kiosk-satellite-deep-dive-2026-12-01.md:146` and C2 item 3: mark panel scheduled dimming as built (`ZoePanelAgent.decide_target`/`tick`). (#2772)
- `voice-feel-switch-on.md` items live under Voice. ROADMAP.md:181 errand-lane item should carry the "nod guides = hints gated by scenarios, no pass-rate gain" qualification, and ROADMAP:153 qualify for item 10. (#2726)
- Docs naming the box's old mDNS hostname are stale.
- Public repo hygiene: the test tree uses a real person's first name as the default test member id in ~1,700 lines (conftest, auth hand-off, biometrics, ambient memory); a mechanical rename to an invented id is the owner's call.

## Other

- **bug** `first_boot_probe.py`: `_owner()` picks the first active admin even when its password is `SETUP_REQUIRED` (a later configured admin should count); a failed deferral read becomes an empty set (should stay unknown so a deferred item does not resurface during its quiet period). (#2618)
- **bug** Unbounded `get_pool().acquire()` on main (house rule: bounded): `pending_suggestions.py:894`, `system_stats.py:140`; switch to `get_db_ctx()`.
