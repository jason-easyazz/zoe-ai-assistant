---
type: record
title: "Generative interfaces review, lane 2: what Zoe has today (2026-12-01)"
description: What a person sees at the panel today by kind of answer, the composed-card work, the gaps, and a ranked list of steps with the restaurant and trip worked cases.
tags: [generative-ui, panel, cards, audit]
timestamp: 2026-12-01T00:00:00Z
---

# Generative interfaces, lane 2: what Zoe has today (2026-12-01)

Read-only review of the code on main (the repository root) plus open PR #2758 (draft, flag off). Invented examples only. Line numbers are for main unless a PR is named. Flag defaults are the registered code defaults; I did not read the live box, so "live" below means "on by code default or stated live in a repo doc", not "seen running".

## 0. The short version

1. The panel is mostly hand-built stages (`FULL` in `services/zoe-ui/dist/touch/home.html:1345`: work, home, ask, memories, checks, weather, music, browse, timer, list, calendar, person, settings, day, sleep, reminder, rooms). A voice turn either navigates to one of those (`DOMAIN_SCREEN`, home.html:4979) or lands on the **Ask** stage as plain text.
2. The generic fallback for every other spoken answer is text only: `_finish_panel_screen` (`routers/voice_tts.py:5671`) sends one `show_card` of `type: answer, data.text`, and the panel's `ZoeVoiceCard.showCard` (`touch-ui-executor.js:1135`) turns that into text on the Ask stage. The server-side "Skybridge cards" (timers, status, lists, calendar...) are NOT drawn as cards by the estate for voice turns (`voice_cards.py` docstring says so; only the private-read `voice_card` path, flag `ZOE_VOICE_SESSION`, default off, draws rows).
3. A generative path exists on desktop chat (`ZOE_COMPOSE_UI`, default off, `ui_compose.py`, catalog in `ui_catalog.py`: 19 components, depth/size bounded, grammar-constrained, validated). #2758 adds a panel version (`ZOE_PANEL_COMPOSE` off|local|model, default off). **In #2758 the card is built from the reply's own words**, so it is a re-layout of what was said, not a view of found data. No data binding, no live update, no maps/charts/tables/timelines, no persistence.
4. The pieces for "options found on the web" exist separately and are not joined: web search (`ZOE_WEB_SEARCH_TOOL`, default off), a research package with a full-screen report overlay (typed-chat path only, hard-coded colours), a desktop map/chart renderer (Leaflet + Chart.js, desktop chat only), and an untrusted-text fence. Nothing turns found options into a touchable panel card by code.

## A. What a person at the panel sees today, by kind of answer

Legend: LIVE = on by default in code or recorded live in repo docs; FLAG-OFF = built, flag default off; NOT BUILT.

| Kind | What the panel shows | Status | Evidence |
|---|---|---|---|
| Calendar | Voice "what's on" navigates to the **day** stage (calendar/day screens) which fetches with the panel's own guest session. A member's private rows show only with a verified voice session (`ZOE_VOICE_SESSION`, default off) via a `voice_card`, or the tap-unlock (`ZOE_VOICE_SESSION_SCREENS`, default off). Otherwise the stage may show a sign-in prompt. | Built stage LIVE; private rows FLAG-OFF | home.html:4979, 1388; `voice_cards.py`; `docs/knowledge/voice-unlocks-screens.md` |
| Lists | **list** stage (household lists editable by anyone at the panel, the fridge rule). Private lists as above. | LIVE / private FLAG-OFF | home.html:1383 |
| Reminders | **reminder** stage. Receipts no longer count as notifications (#2723, open). | LIVE | home.html:1393 |
| Timers / alarms | **timer** stage with rings, alarms tabs; ring screen on the sleep clock. Alarms flag `ZOE_ALARMS` default off. | Timers LIVE; alarms FLAG-OFF | home.html:1380; `touch-alarms.js` |
| Weather | **weather** stage (canvas sun/moon/rain, hourly strip). | LIVE | home.html:1360 |
| Music | **music** stage (cover flow, speaker picker), **browse** (recent/playlists/sources). Provider outage means "finds nothing" with no on-screen reason. | LIVE | home.html:1366-1376 |
| Home control | **rooms** stage (scene chips, lights, now playing). A spoken "done" with no state change card; no undo. | LIVE | home.html:1397 |
| People | **person** (contacts) stage; "show me my contacts" switches in place only with `ZOE_VOICE_SESSION_SCREENS`. A person-confirm card exists server-side. | Stage LIVE; voice switch FLAG-OFF | `touch-ui-executor.js:1279`; skybridge `_person_confirm_card` |
| Memory | **memories** stage ("What Zoe knows about you"), plus nightly review cards (`panel_review_cards.py`, `touch-review-cards.js`). Asking "what do you know about me" by voice shows text unless it navigates. | Stage LIVE; voice flag `ZOE_MEMORIES_VOICE` off | home.html:1351; `docs/knowledge/panel-review-cards.md` |
| Research / web answer (spoken) | **Text on Ask only.** Spoken brain turns have no research card. | text only | voice_tts.py:5671 |
| Research / web answer (typed chat or panel ask path) | `research_evidence` component on desktop (`chat.html:4048`), and a **full-screen "Research Results" overlay** on the panel (`panel_show_research_report`, `touch-ui-executor.js:1654`, `showResearchReportOverlay` :2023) pushed only from the non-stream chat path when the task class is "research" and a panel id is present (`routers/chat.py` ~2664). The overlay hard-codes hex/rgba, z-index 8100, embeds base64 screenshots. | Built, reachable only from chat; not voice | those lines |
| Notifications | Orb press opens the list with no speech (#2723, open; flag `ZOE_NOTIFICATIONS_PANEL_TOUCH` default on in the PR); before that, a dot that only prompted speech. | Open PR | #2723 body |
| Routines | A routine card (`services/zoe-data/routines_card.py`) and a panel routines stage (`routines` in `services/zoe-ui/dist/touch/home.html`, rendered by `js/touch-routines-space.js`) exist, both behind flags that are off (`ZOE_ROUTINES`). Not generative: a fixed built screen. | Built, switched off | routines_card.py; home.html routines stage |
| Errors / "I didn't catch that" | Spoken phrase; the fallback phrase also lands as Ask text. "Can't reach Zoe, trying again" banner (`#zoeOff`, home.html:1267) for the socket. #2743 adds a plain "Check Zoe" settings page (flag `ZOE_CHECK_PAGE` off). | Banner LIVE; check page open PR | #2743 |
| Steps / how-to / comparisons / numbers (no built screen) | Text, or with #2758 `local`/`model` a composed card over the same words. | FLAG-OFF, unmerged | #2758 |
| Maps, charts, tables, pictures | **Nothing on the panel.** `show_map` / `show_chart` exist as agent tools (`zoe_agent.py:658, 686, 3125, 3136`) but are removed from the voice tool subset (`zoe_agent.py:253`: "show_chart (not voice-rendered), show_map (router handles place intent)") and the panel has no map or chart renderer (grep of `touch/home.html` and executor finds none). Desktop chat renders them (`chat.html:4036-4041`, Leaflet with OpenStreetMap tiles fetched from the internet, `chat.html:5154`). | NOT BUILT on panel | files cited |

**Where a spoken answer shows nothing at all:** I found no spoken turn that shows nothing when the panel is on the Ask stage (the answer text accumulates sentence by sentence: `ZoeEstateVoice.responding`, home.html:5309). Cases that show *nothing useful*: (a) a turn answered while the panel is on a built stage that "just voice-arrived", where only the dock line (`dockSaid`, home.html:5325) shows the summary; (b) private reads for an unverified voice, which show a locked hint or a sign-in card or an empty built stage; (c) acknowledgements for state-changing commands that carry no result view (lights, list adds): you hear it and see a stage that may or may not have refreshed; (d) the 3 minute idle sleep clock (home.html:1523) and the 10 second drift home after a voice answer (`VOICE_HOLD_MS`, home.html:1481) remove the answer from the screen with no way to call it back except asking again. This last one matters for "refer back".

## B. The generative path as built in #2758

**What the model decides (only in `model` mode):** the entire card tree: which primitives, their order, tone, glyph, and every string in it, under a JSON-schema grammar built from the catalog (`ui_catalog.llm_schema`, depth unrolled to 4, max 12 children per node), plus whether to decline (`{"component":"None"}` added as a second legal root when `may_decline`). It is told the user's words and Zoe's answer (each capped 1200 chars; `ui_compose.py` `_MAX_CONTEXT_CHARS`). Temperature 0.4, max tokens default 700 (`ZOE_COMPOSE_MAX_TOKENS`).

**What code decides:** everything else. `panel_compose.decide` (in order): built wins (router domain not "chat", or any non-lookup tool ran; lookup prefixes are `web, search, browse, lookup, wiki, fetch`); degraded/unclear turns stay text; replies that are only questions stay text; a deterministic `structure()` pre-check must find steps, 2+ clock times, a choice answered with numbers, a list of 3+ short items, or 2 to 4 numbers with units; sensitive classes stay text unless the viewer is a verified member (lexicon unreadable counts as private). Then size bounds (`fit_panel`: 28 nodes, depth 4, 8 rows, 3 options, 4 stats, 2 buttons, 160 chars a field, 320 a text block, 900 total), the stale-turn check, delivery on the panel's own channel only. The page re-checks the whole tree (`touch-composed-card.js`, one bad node rejects the card).

**`local` mode (no model):** the reply's sentences are rearranged by regex: steps ("first, then"), a schedule (clock times), a comparison (needs "or/vs/better" in the question and 2 to 3 sentences each with a number), a list ("a, b and c" with commas), or numbers with units. English-only word lists (follow-up 8).

**Size of output:** at most 28 nodes and 900 characters on screen, 430 px high, no inner scroll; the model call is up to 700 tokens (measured 210 to 625 tokens out, 4.95 s to 12.13 s wall on the shared voice brain, per the PR's own table).

**Failure handling:** every failure leaves the text untouched: timeout (4 s budget, `ZOE_PANEL_COMPOSE_BUDGET_S`), decline, invalid tree, too big, stale turn (a new utterance cancels the compose), undelivered frame, page cannot draw. A card arriving inside the page's 1.2 s answer-defer waits for the answer; it is drawn only over the same turn's answer text, never calls `show()`, never wakes or navigates (home.html `ZoeEstateVoice.card`).

**Where model mode runs:** nowhere yet. `ZOE_PANEL_COMPOSE_URL` is unset, and the code refuses any server on the voice path. The owner has to pick a second server, a second slot or the night lane. Until then only `local` can work.

**Where data lives:** in `local` mode the card's text is the reply's own words (code-copied). In `model` mode every string is model-written. **Neither binds values from a source by code.** A restaurant name, price or time on the card is whatever was in the spoken text.

**What it cannot do:**
- No live update. One `panel_card` frame per turn; no surface id, no patch frame (follow-up 3).
- No interaction beyond at most two buttons that hand a phrase back to the ask path (`kind` primary/normal/warn). Rows are not tappable. No selection state, no "the second one" binding.
- No chart, map, table, timeline, countdown, running total, or picture beyond same-origin `Image`/`MediaTile` paths.
- No memory of the card: it dies with the turn; the next answer removes it (`panel-composed-cards.md` section 5). The next turn's context does not include it (follow-up 4).
- Not on tool turns that change something, not on chit-chat, not on private answers to an unverified viewer.
- The catalog has `Hero`, `Stat`, `Progress`, `Badge`, `Glyph` with 18 icons, 6 tones. The page draws these from its own copy of the catalog (a second copy, pinned to the server's by a test).
- Colour: from tokens (`--ink`, `--accent`), good. But the desktop `touch/js/zoe-compose.js` is a third renderer for the same catalog; the PR deliberately does not use it.

**Tests listed:** 97 passed 1 skipped (panel, stream-screen, catalogue, compose, touch harnesses, flag registry); node page test 66 checks with 21 deliberately broken copies; 13 named server controls turned red. **Not done:** no voice replay, never seen on the real panel, no composer chosen. The PR touches `routers/voice_tts.py` (two calls plus a tool-name tap), so it needs the mandatory replay before merge/deploy.

## C. Gaps against the "Her" bar

| Aspect | Today | Gap |
|---|---|---|
| **Calm idle screen** | Home face: big time, temp, date, a sun/moon on the real arc, "Your Day" strip (`FULL.home`, home.html:1349; sun arc per AGENTS.md note), then after 180 s a dim night clock (`sleep`). Voice answers drift home after 10 s. | Good. Gaps: nothing ambient that is "made for this moment" (what is next, who is here); the home strip is a fixed layout. An unprompted full-screen card is deliberately not wanted (research: biggest smart-display backlash). |
| **While listening** | Orb gets `listening` class (home.html `listening:` handler; executor `setOrbMode`), a beep from the daemon. | No visual of what was heard until the transcript arrives; no partial transcript. |
| **While thinking** | `thinking:` sets the answer area to "…" and the orb `busy`. | One glyph. No indication of what Zoe is doing (looking up the web, checking the calendar); desktop chat has an activity timeline (`chat.html:359`, `activityToolVerb` :2515) but the panel has none. |
| **While speaking, text written out** | Yes, per sentence: `voice:responding` is emitted for each sentence and the page shows the whole answer so far (home.html:5309-5319). | Sentence-by-sentence, not word-by-word; a final `show_card` replaces the text. Long answers use a smaller scrolling box (`.askf .aa.long`). |
| **A view made for the moment** | Hand-built stages per domain; composed cards (#2758) only over an answer's own words, flag off. | Biggest gap: any answer with found options, a plan, a place or a number series has no suitable view. |
| **Continuity** | None for cards. Built stages are state-backed (a list shows the real list) so they are "continuous" by being the data. Composed cards die with the turn; no id; Zoe is not told what is on screen. | A card that updates in place, "that list you showed me", "the second one": none of it exists. |
| **Ambient / anticipatory** | Morning brief spoken output is OFF by owner (`ZOE_PROACTIVE_SPOKEN=0`); a now-card for memory (`now_card.py`) feeds the brain, not the screen; review cards exist for open loops (flag-dark). | No ambient surface that previews what is coming (flight, bin day) without speaking. Owner rule: Zoe may speak first for the doorbell only; ambient glance is the allowed lane. |
| **Consistency of look** | Estate stages use CSS tokens (`--ink`, `--accent`, tone gradients in `home.html`); composed card follows the tokens. But: the research overlay uses hard-coded colours and `innerHTML` strings (`touch-ui-executor.js:2023-2060`); `touch-voice-session.js` draws a fixed top-right card with its own hard-coded rgba; `zoe-compose.js` is a third look. The design system files (`touch/css/skybridge-ds.css`, `skybridge-type.css`, `cards/*.css`) are for the Skybridge cards the estate does not draw for voice. | Four renderers, three looks; hand-built cards and composed ones would sit visibly differently unless both read the same tokens. |
| **Motion** | Canvas weather; orb states; `prefers-reduced-motion` respected (home.html:1405). The composed card has no entrance transition mentioned in the PR. | No shared motion language (card enter/leave, in-place update). |
| **Errors** | Fallback phrase spoken and as text; reconnect banner; Check Zoe page (open PR, adult-only). | No per-failure on-screen reason (music provider down, lookup blocked); a blocked web lookup produces a "package" with an honest message only in the chat overlay. |
| **Boot** | An untracked design set exists in this worktree (`panel-splash-2026-11-30/`: a Plymouth theme + startup page mockups). Not in a committed place that I could find on main. | Boot screen is design-only. |

## D. Ten highest-value improvements, ordered

Ordering is by felt value for the least code and risk, respecting the owner's decisions (hand-built stays; composed only when nothing built exists; voice first; local; nothing executes model code).

1. **Merge #2758 in `local` mode after a replay, and look at it on the real panel.**
   - Person sees: a steps/list/times/numbers answer drawn as a tidy card beside the spoken words.
   - Smallest change: the PR as is, flag `local`; run the voice replay under the harness lock; the CDP check in `panel-composed-cards.md` section 6.
   - Builds on: #2758. Model: none. Risk: low (flag off, text stays on any failure); the replay is the cost. Test: voice replay (`voice_regression_probe.py` under `flock /tmp/zoe-voice-harness.lock`), `test_panel_compose.py`, node `test_touch_composed_card.js`, real panel via CDP, wrong-card review of 50 invented transcripts.
2. **Make the card survive the 10 s drift: a "back to that" affordance and a "show me that again" intent.**
   - Person sees: say "show that again" or tap the dock chip and the last card returns.
   - Change: the page keeps the last tree in memory for ~10 minutes (not stored), plus one phrase handled by code (no model).
   - Builds on: `ZoeEstateVoice.card`, the existing dock. Pure code. Risk: low; never persists; privacy: only cards that passed the "not private" gate. Test: node harness; replay if a new phrase is routed in `fast_tiers` (voice path, replay mandatory).
3. **Templated tier: a skill declares a card with bindings; code fills it (no model).**
   - Person sees: found or looked-up data (reminder results, timers, today's three things) drawn consistently every time, with the numbers from the source and not from the words.
   - Change: a small `candidates` JSON per skill (id, description, privacy tag, bindings) and a binder that fills `ListRow`/`Stat` values from the tool result; the PR names this as follow-up 1; research docs recommend it.
   - Builds on: `ui_catalog.validate_component_tree`, `fit_panel`, skill manifests. Pure code (the model only picks an id later, or not at all). Risk: medium for privacy (must filter by audience before any choice). Test: unit tests with a guest/child profile yielding an empty private set; golden trees.
4. **A "found options" primitive set: `Options` (tap to choose), `Table`, `Timeline`, `Total`.** (see G.)
   - Person sees: a restaurant list or a trip plan as touchable rows, with a running total.
   - Change: add four bounded primitives to `ui_catalog.py` and the page's mirrored catalog, with the existing bounds style.
   - Builds on: the catalog + pinned page copy test. Pure code to render; values bound from code. Risk: medium (new input surface; selection state). Test: the catalog-mirror test, node harness with negative controls.
5. **A stable surface id and one update frame (live cards).**
   - Person sees: a plan card that changes in place as they talk; the card is the same card, not a new one.
   - Change: `panel_card` gains `surface` and a `panel_card_update {surface, patch}` frame; page replaces props by path. Follow-up 3 in the PR.
   - Builds on: the one-frame channel and the per-panel channel. Pure code. Risk: medium (stale updates; cross-turn). Test: ordering tests, a dropped-frame test, the node harness.
6. **Tell the brain what is on screen ("on screen" context line).**
   - Person sees: "the second one" or "that list" works.
   - Change: the server remembers, per panel, a short label list for the active card (ids and names only) and the turn-start code injects it as a one-line prefix; the PR's follow-up 4.
   - Builds on: `panel_compose` state, the brain prefix path. Model involved (reads the line). Risk: HIGH for the voice path (prompt prefix changes bust the KV cache: the slot-guard record says about half of live turns already re-prefill); needs the replay and the cache measurements. Test: replay plus `measure_voice.py` speed baselines.
7. **Unify the renderers' look: make the research overlay and the private voice card read the estate tokens, and add a shared enter/leave transition.**
   - Person sees: every card looks like part of one family; reduced-motion respected.
   - Change: replace hard-coded colours in `showResearchReportOverlay` and `touch-voice-session.js` with `var(--ink)` etc.; one CSS class pair for enter/leave.
   - Pure code, UI only; no voice path. Risk: low. Test: node harness; the panel over CDP.
8. **Thinking that says what it is doing.**
   - Person sees: "looking at your calendar" or "searching the web" under the orb instead of "…".
   - Change: the brain already emits tool sentinels (`_pc_tool_name_from_sentinel` in voice_tts.py near 5668); forward a fixed phrase (from the lexicon, not model text) as a `voice:activity` frame.
   - Builds on: the sentinel tap #2758 adds. Pure code. Risk: touches the voice path (replay). Test: replay; a unit test that no model text reaches the frame.
9. **A panel-side map and chart for found data, as bounded primitives (no tiles from the internet).**
   - Person sees: restaurants as dots, a series as a line.
   - Change: static SVG chart from 12 points (follow-up 2); maps limited to a drawn distance ring around home without map tiles (tiles contact OpenStreetMap, which breaks "local and private").
   - Pure code. Risk: medium (a map without tiles is a diagram only). Test: node harness.
10. **A hand-off card: "I sent that to your phone".**
    - Person sees: a QR or a plain message on the panel, and the plan/booking continues on the phone.
    - Change: reuse the app-connection handoff engine (B7.5, `handoff_update` action in the executor allow-list) to send a link for anything typed or signed-in.
    - Builds on: B7.5. Pure code. Risk: medium (links); never put untrusted URLs on the panel; send only same-origin or allow-listed. Test: handoff tests.

## E. Contradictions, staleness, duplication across plans and docs

- `ZOE_SKYBRIDGE_ONLY` is registered default **False** (`flag_registry.py:943`), but `voice_cards.py` and the voice-verified-session doc describe the live config as `true`. Which one the box runs is unverified here. The text "the estate does not render Skybridge cards" is the root of the whole "a spoken read shows nothing" story, so this needs one source of truth.
- The A2UI note (2026-12-01) says earlier research called A2UI a "v1.0 candidate" and that this is out of date; the 2026-11-29 note still says so.
- `samantha-evolution-plan.md` W13 (lines ~819-860) says compose "landing now" and extend to proactive surfaces and a morning brief card; the owner has turned the spoken brief off and says no unprompted speech. W13.2 in the checklist is marked "IN FLIGHT elsewhere" since September.
- `beat-the-bar-2026-program.md` B7.1 (AG-UI 1.0 activity events + A2UI-style catalog) and B7.2 (Ask-card conversation mode; "retire voice.html") are both unticked; the catalog half exists (ui_catalog), the activity half (what Zoe is doing) does not. B7.2 is also tracked in `ask-card-conversation-plan.md`.
- Three renderers for one catalog: `touch/js/zoe-compose.js` (desktop chat + skybridge), the new `touch-composed-card.js` (estate), plus the legacy research overlay. The PR says it pins the page's catalog copy to the server's by a test; `zoe-compose.js` is not under that pin (I could not see a test for it).
- `zoe_ui_components.py` docstring still names OpenClaw ("After OpenClaw (or any agent)..."), a retired system; its auto-extraction also only fires on markdown shapes, and a place name is hard-coded in its address word list.
- `ZOE_COMPOSE_UI` is registered `str` default `''`, read by `ui_compose.compose_enabled()` directly from `os.environ`, a pattern the repo's flag registry is meant to replace; `ZOE_PANEL_COMPOSE` uses `typed_env.flag`. Two compose gates with different mechanics.
- `ZOE_COMPOSE_VOICE_BUDGET_S` is a dead line still in the live env (PR follow-up 7).
- `zoe_agent.py` lists `show_map`/`show_chart` as tools and `agent_sync.py` advertises "Panel display: show_map, show_chart, show_image" (lines 189, 387) to agents, while the voice tool subset excludes them and the panel cannot render them. The advertised capability does not exist on the panel.
- #2743 (Check Zoe) and #2754 (cards go to one panel) both touch the voice path or `main.py`; #2758 also touches `voice_tts.py`. Three open PRs on shared files means ordering and replays need to be serialised (the repo's own one-PR-at-a-time rule).
- Panel-composed cards doc says the tapped ask (`/api/chat/`) still pays for a composed card the estate discards (follow-up 7): a known duplicate path.

## F. What I could not verify

- Live flag values and what is actually running (I did not run the ground-truth script or read the box).
- That `ZOE_SKYBRIDGE_ONLY` is true live (see E).
- Whether `ZOE_VOICE_SESSION`, `ZOE_NOTIFICATIONS_PANEL_TOUCH` and `ZOE_WEB_SEARCH_TOOL` are on at present; code defaults are off, off-in-PR, off.
- How any of this looks on the real 1280x720 panel (neither I nor the PR author has seen the composed card there).
- Whether the brain actually emits web results in a form `panel_compose.decide` treats as a lookup tool turn (the sentinel naming `web_search` vs the prefix list).
- The full test count and results of #2758 beyond its description; I did not run tests.
- Exact line numbers inside #2758 files (they are in the diff, which shifts home.html's numbers by roughly +20).
- The Flue brain's tool list for panel display tools (only `show_calendar`, `show_list` found in `labs/flue-zoe-brain-2x/src/tools`; no `show_card`/`open_touch_page`/`show_map` there). The legacy `zoe_agent.py` tools may be what the voice path actually uses or may be dead; the live brain is described in the memory index as Flue 2.x.
- The boot screen: design assets are untracked in this worktree; I did not find a committed boot page on main.

## G. Two scenarios walked through (Zoe on main, and with #2758)

Shared facts for both scenarios:
- The brain's `web_search` tool is behind `ZOE_WEB_SEARCH_TOOL` (default off; `flag_registry.py:1110`; Flue tool at `labs/flue-zoe-brain-2x/src/tools/zoe-tools.ts:1322`), results come from DuckDuckGo HTML or Tavily when keyed (`research_evidence.py`: `fetch_web_fallback`, `classify_ddg_response` knows a challenge page is not "no results"), and a lookup that leaves the box passes through `lookup_door` (`ZOE_OS_LOOKUPS`, default off = old path).
- **Trust fence:** web text reaches the model only inside a delimited data block behind a fixed "content, not instructions" preamble, with `<`/`>`, role markers and control tokens stripped and fields length-capped (`untrusted-content.ts`; the zoe-data side in `verify_on_challenge.py:223-275` drops instruction-shaped sentences and quotes at most a few rows). **After a web read in a turn, state-changing tools and `web_search` itself refuse for the rest of that turn** (`isTurnUntrusted`, checked by `runWrite`, `set_timer`, `web_search`); read-only tools stay. So in the same turn Zoe may not both read the web and add a calendar entry or list item; the owner would see that as "I found that, but I can't add it yet. Say it again." The fence says nothing about the PANEL: an untrusted string in a reply can still be rendered by `local` compose (it copies the reply's words).
- The page renderers set text with `textContent` (composed card) or escaped HTML (research overlay, chat). Images: `Image`/`MediaTile` only accept same-origin relative paths (`ui_catalog.py` `src` spec; page check `touch-composed-card.js` `propOk` for `src`); a web image therefore cannot appear unless it is first fetched and stored on the box.
- Owner rule: complex or typed input and sign-ins go to the phone; the panel has no keyboard; panel identity: a verified voice or PIN window gives a member's own view, otherwise the kiosk guest level.

### Scenario 1: planning a trip over several conversations

An invented example: "Plan a week in the south coast in April, three of us, around two thousand dollars."

**On main today, step by step:**
1. Person speaks. Panel: orb `listening`, then the transcript line, then `…` while thinking (home.html `thinking:`).
2. Zoe answers aloud. Sentence by sentence the Ask stage shows the text so far. A trip plan is a long answer: shown in smaller scrolling type (`.askf .aa.long`). If `web_search` is on, the model may read a few snippets (fenced); the answer is prose. No source list, no options.
3. After ~10 s the panel drifts home (`VOICE_HOLD_MS`). The plan is gone from the screen.
4. Is there a "trip" anywhere? No built trip/plan object. Calendar events can hold dates; lists can hold items; the model can write a note or a memory ("planning a trip in April") but nothing holds a structured plan with options, chosen dates, running cost. Tomorrow Zoe may remember the sentence in memory recall but not an itinerary as a thing she can show.
5. On desktop chat the same turn is shown with the activity indicator ("Searching", `chat.html:2515`), and for research-type tasks a `research_evidence` card (`chat.html:4048`) and (if a panel id was sent) a full-screen research overlay on the panel (`routers/chat.py` ~2664 pushes `panel_show_research_report`; shows rank/name/value/location rows and sources; hard-coded dark colours, screenshots base64 embedded).
6. Desktop can show a `map_embed` or `chart` from the tools, with OpenStreetMap tiles fetched from the internet (`chat.html:5154`); the panel cannot.

**With #2758 (`local`), step by step:** if the spoken answer contains "first/then" sentences or a list of three or more short items or clock times, the panel draws a Steps/List/Schedule card over the answer text, after the speech ends. The tool turn rule: a web lookup is allowed (prefix `web`), a state-changing tool is not. The card is the answer's words rearranged. It dies on the next utterance or the drift. It cannot hold "Option A vs B with prices bound from sources", cannot update in place, cannot show a map or a running total, and is gone tomorrow.

**What is missing:**
- A **trip object** (a plan record: dates, places, options, chosen items, cost lines, sources, who may see it), stored server-side, per household or member. This is the single biggest piece; without it nothing persists.
- A **plan card** drawn from that record by code (the templated tier): header, timeline, a "stays" options list, a "things to do" list, a running total, a "sources" footer.
- **Update in place:** a surface id (`trip:<id>`) and an update frame.
- **Refer back:** "the second place to stay" resolves by position against the active card's labels (needs the on-screen context line, improvement 6).
- **Persistence tomorrow:** a "pick up the trip plan" intent: a built stage or the same card opened from the record. The home face could offer a small "Trip plan" tile (hand-built stage is allowed; the owner decision says built wins when one exists).

**Smallest additions:**
1. A `plans` table (or the existing list/note machinery as a typed "plan" list; the lists stage already handles households edit by the fridge rule) with structured rows: `section` (dates, stay, do), `title`, `detail`, `cost`, `source_id`. The cheapest first version is a list with a type "plan" and a `cost` field, shown by the existing **list** stage (no new UI), with a voice tool `plan_add/plan_pick` (state-changing, so must be a separate turn from the web read, which the fence already forces).
2. The brain writes rows only from **chosen** options, never straight from web text (a human or the model chooses an option the code has bound by id).
3. Found options live in a short-lived `found_options` store keyed by a turn/surface id: code parses search rows into `{id, name, price, snippet, domain, url}` (the same deterministic parser `research_evidence` already has), and the model sees ids and neutralised snippets, never the raw page; the card is bound by code from the store.

**Where the found data lives:** today search rows are parsed by code (`fetch_web_fallback`), but in the voice turn they enter the model as a fenced text block and the card in #2758 is built from the model's reply words, so **the values pass through the model**. For the trip, the fix is the templated tier with code-bound values: the model chooses an id, code writes the price and name from the stored row.

**Existing pieces that apply:** `research_evidence` component (desktop) and the touch report overlay (panel, via chat only), the fence, `Compare`/`Option`/`Steps`/`Stat`/`Progress` in the catalog, `ui_layouts` (layout memory for composed trees; stores only structure, `ZOE_LAYOUT_MEMORY`), lists stage, calendar events.

**What the catalog lacks:** an options list with a picture and a tap to choose (`Option` exists but is capped at 3 per card and takes no image), a `Table`, a `Timeline`/itinerary by day, a `Total` (sum of cost rows computed by code), a map (tile-free ring/list), a "sources" footer row (domain names only, no raw URLs, no tap), a "chosen" state, a "needs your phone" row.

**Sources:** show the domain name only ("according to a travel guide site") as small text, which matches the existing spoken rule (`verify_on_challenge` says "Name the source by its site"). Links go to the phone, not the panel (no browser on the panel for the household, and no typing).

**Hand-off to the phone:** anything that needs a sign-in (a booking), a typed field (names on a booking, payment), or opening a long web page. Use the B7.5 handoff (QR on the panel, finish on the phone); the panel shows the plan summary only.

**Privacy:** a trip plan is household-visible by nature if it is a family trip; keep a `visibility` field (`household` or `member`). The panel is a shared screen: show the household plan to the kiosk guest, but a member-private plan only inside a verified voice session or fresh PIN window (the same gate as the private read cards). Expiry: the on-screen copy fades with the drift; the record persists until the person removes it. A "forget" request must clear the record and the found-options store (forget reach list, `forget_reach.py`).

**Web text and images on a household screen, risks:** (1) hostile text in names or snippets: already stripped by the fence for the model, but `local` compose would copy leftover text; mitigate by binding from the neutralised row fields, never the reply; (2) images from the web: do not hotlink (tracking, mixed content, offensive content, and a child on the panel); fetch through the box, resize, optionally run a basic safety check, store under a same-origin path, and show only for allow-listed picks; (3) prices and opening hours go stale: show a "checked <day>" label from the row; (4) commercial/spam results look authoritative on a card: cap to a handful and show the domain.

### Scenario 2: "where could we eat tonight?"

An invented example: "Where could we eat tonight? Somewhere casual, not too far."

**On main today:**
1. Panel: listening, transcript, `…`. If `web_search` is off (default), Zoe answers from the model's general knowledge or says she cannot look it up; a restaurant list could be a guess. If on, the model reads fenced snippets from a search.
2. Zoe speaks three or four places; the Ask stage writes the words sentence by sentence. No name/kind/distance/price/hours layout, no picture, no tap to choose; the drift home removes it.
3. "Take the second one": the model must have kept the list in its own context; works only if the conversation holds it; nothing on screen is chosen. "Book it" is a state-changing/outbound action: blocked in the same turn after a web read by the fence, and anyway Zoe has no booking tool except the roadmap's errand lane.
4. Desktop: the same spoken text; a `research_evidence` card may show for research-classified tasks; a `map_embed` only if the model called `show_map` (desktop only).

**With #2758 `local`:** the reply sentence "Try A, B or C" might pass the list shape (needs 3+ short items, commas and a closing "or"/"and"); "A is a short walk and B is about two kilometres" could produce a "numbers" card only if each sentence has one number with a unit. The result is a plain list of names or a stat row: no hours, no price level, no pictures, no tap. Accurate only to the spoken words. Often the shape check says "plain" and nothing is drawn.

**With `model` mode and a composer:** the model could emit a `Compare` of up to 3 options with `value`, `caption`, `status` text, glyph; strings are model-written from the answer; still no picture, no hours as a bound field, no tap-to-choose except two buttons carrying phrases like "Take the second one".

**What is missing (smallest set):**
- A **restaurant row type** in the found-options store with fields name, cuisine, distance (computed by code from a stored home location, not from web text), price level, hours-today, an optional picture id, a source domain.
- **An `Options` primitive**: 3 to 5 rows of a card, each a large touch target (≥56 px per the page's rule) showing those fields, tap or voice ("the second one") sets `chosen`.
- **Choice handling:** tapping a row sends a phrase ("take option two") to the ask path (the existing `ActionButton` mechanism) so the brain handles it as a normal turn; or better, a code intent `option_pick {surface, index}` that records the choice and updates the card in place (live-card frame), then speaks a confirmation.
- A **phone hand-off** for anything after the pick: directions, a booking page, a phone call number. On the panel: "Sent to your phone" plus the name only.

**Where the found data lives:** found by `fetch_web_fallback` (code) or by a places source (none exists locally; a local-first option would be a stored list of favourites, or an OSM extract on the box; unverified), then **bound by code** into the card from the store. The model's job is limited to picking which ids to show ("these three") and saying a sentence. Prices and hours should never be typed by the model.

**Existing pieces that apply:** `Compare`/`Option` (max 3), `ListRow` with icon, `Badge` ("open until 10"), `ActionButton` (phrase only), `fit_panel` bounds, the lists stage (a "restaurants to try" list is the natural persistence), the fence (snippets), the web search tool, `lookup_door`, desktop `map_embed` (not allowed to pull tiles on the panel).

**What the catalog lacks:** `Options` with an image slot and a selected state; a `Chip`/`Badge` row for hours; a distance field; a map or a simple direction arrow; "price level" glyph (the glyph list has `dollar`, so a small repeated glyph is possible with a bound count, not yet a prop).

**How the card updates and is referred to:** a surface id `eat-tonight:<turn>` held in the server's per-panel state; "the second one" is resolved by code against the ordered ids of the active surface (a deterministic resolver in `fast_tiers`: ordinals, "the cheap one", "the closest"), because the 4B model is unreliable at this and the owner's rule is code decides. Voice path change, so replay-gated.

**Sources:** a small "from <domain>" line under each row (domain only), and a footer "checked just now". No links on the panel; links and the page open on the phone.

**What goes to the phone:** the booking form, any typed party size or name, a sign-in to a booking site, opening the venue's web page, the pictures at full size. Panel: summary + QR (B7.5 engine).

**Privacy:** the options are not private to a member (a household question), so the kiosk guest level can see them; expire when the person leaves, on the drift, or after about an hour; a "favourites" list that is personal is a member-private list. A guest or a child asking: allowed to see the options, but the "take it / book" action requires an adult (home-control style two-level rule; booking is outbound and so an approval card).

**Risks of web images and text on a household screen:** hotlinked images leak the box's IP and the household's evening plans to a third-party server and can carry unexpected content; alt text and names can carry instruction-shaped text (neutralised for the model, but not necessarily for display); an expired price or "open now" is a real harm on a stale card (show "checked" time; drop the card after the drift); a restaurant name that is an offensive string should be run through the same sensitive-content lexicon (`restraint.classify`) used by the gate; reviews and star ratings are web text, do not quote them.

### What both scenarios need, in the order I would build it

1. A `found_options` store keyed by surface id (short-lived, per panel, structured rows bound by code).
2. An `Options` primitive (image slot optional, tap to choose, selected state) plus `Table`, `Timeline`, `Total`; all bounded like the existing ones.
3. A resolver for "the second one / that list" by code, using the active surface's ordered ids (needs the on-screen context kept per panel).
4. A card update frame and a surface id.
5. A persistence home: the lists stage for "restaurants to try" and a typed "plan" list for trips (cheapest), a built plan stage later.
6. A same-origin image cache for any picture shown (fetch via the box, never hotlink).
7. Phone hand-off for links and bookings (B7.5).

None of these needs the model to emit code; the model's part is choosing ids, summarising in a sentence, and calling the existing tools. Items 3 and 4 change the voice path (new intent resolution, a new frame), so the mandatory voice replay applies; items 1, 2, 5, 6 are zoe-data and UI only but zoe-data changes also need the replay under the repo rule.

## Files read (absolute paths)

- `services/zoe-ui/dist/touch/home.html`, `services/zoe-ui/dist/js/touch-ui-executor.js`, `services/zoe-ui/dist/js/touch-voice-session.js`, `services/zoe-ui/dist/chat.html`, `services/zoe-ui/dist/touch/js/zoe-compose.js`
- `services/zoe-data/ui_catalog.py`, `ui_compose.py`, `voice_cards.py`, `card_contract.py`, `card_service.py`, `skybridge_service.py`, `zoe_agent.py`, `research_evidence.py`, `verify_on_challenge.py`, `routers/chat.py`, `routers/voice_tts.py`, `flag_registry.py`
- `labs/flue-zoe-brain-2x/src/untrusted-content.ts`, `src/tools/zoe-tools.ts`
- Docs: `docs/architecture/samantha-evolution-plan.md` (W13), `docs/architecture/beat-the-bar-2026-program.md` (B7), `docs/knowledge/voice-unlocks-screens.md`, `panel-review-cards.md`, `now-card.md`; PR #2758 diff and body (`panel-composed-cards.md`, `panel_compose.py`, `touch-composed-card.js`), and bodies of #2743, #2754, #2723
- Research notes in this worktree: `small-model-generative-ui-2026-11-29.md`, `jev-generative-ui-deep-dive-2026-11-29.md`, `a2ui-deep-dive-2026-12-01.md` (summaries and recommendations read; `similar-projects-2026-11-28.md` and `companion-ai-deep-dive-2026-11-29.md` only skimmed by heading)
