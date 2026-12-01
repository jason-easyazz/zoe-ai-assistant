---
type: Reference
title: Zoe OS lookups and messages doors - what leaves the box, and what the kernel knows about it
description: ZOE_OS_LOOKUPS=kernel and ZOE_OS_MESSAGES=kernel (both default off). Every outbound path for the weather, web search, page fetches and messages; which are a member's and which are Zoe's own; lookups told to the kernel afterwards (who and the class, never the query or URL); a member's send asked first (channel class and member ids, never the words or an address); findings (no child rule for the web; no member-driven send to an outside address exists).
tags: [zoe-os, kernel, lookups, web, weather, messages, telegram, push, intercom, door, egress, flag-dark]
timestamp: 2026-11-20T00:00:00Z
---

# Zoe OS lookups and messages doors

**Status 2026-11-20: built, flag-dark (both flags unset = `off`). Nothing on this page is live.**

## 1. Everything that leaves the box for a lookup [code]

| Class | Sender (module: function) | Goes to | Carries |
|---|---|---|---|
| weather | `routers/weather`: `_fetch_openmeteo_current`, `_fetch_openmeteo_forecast`, `_geocode`, `search_locations` | api.open-meteo.com, geocoding-api.open-meteo.com | latitude and longitude, or a place name typed into the search |
| weather | `routers/weather`: `_fetch_owm_current`, `_fetch_owm_forecast`, `search_locations` (only with an OpenWeatherMap key) | api.openweathermap.org | latitude and longitude or a place name, and the API key |
| weather | `mcp_server`: the brain's `weather_current` and `weather_forecast` tools | api.open-meteo.com | latitude and longitude |
| web_search | `research_evidence`: `_fetch_ddg` | duckduckgo.com | the query |
| web_search | `web_search_provider.tavily_search_outcome` (only with a Tavily key) | the Tavily API | the query, and the API key |
| web_search | `zoe_agent`: `_ddg_search_sync`, `_cloak_search`, `_google_maps_local_search` | duckduckgo.com (three hosts), google.com/maps (through the browser) | the query |
| web_fetch | `zoe_agent`: `_web_browse`, `_visit_with_search`; `browser_broker.fetch_page_text` and its plan executor (`build_cloak_executor._execute`); `research_evidence._fetch_page_price`; the brain's `cloakbrowser_fetch` / `cloakbrowser_screenshot` tools (`mcp_server`) | any site a result or the member named, through the local CloakBrowser | the URL (and whatever the site's own page requests) |

There is no separate path for the time: it is read from the box's clock.

**Entry points** (each calls `lookup_door.acheck(<class>)` (awaited; `check` in worker-thread entries) as its first statement: the off-roster refusal, which records
nothing): the six weather functions and the two weather tools; the two page tools; `zoe_agent._web_search_ddg`,
`_web_research`, `_web_browse`; `browser_broker.search_web`, `fetch_page_text`; `research_evidence.fetch_web_fallback`,
`fetch_web_fallback_results`. **The record** is `lookup_door.sent(<class>)` right after the line in each sender that sent the
request (the provider answered, the page loaded). The senders were NOT merged into one per class: they are many functions on
three transports (urllib in worker threads, httpx, the browser), and merging them is a rewrite of the research flow. A test
scans EVERY module of zoe-data for outbound transport calls and lists each function with its exact count (`SENDERS`), so a
new sender anywhere fails until it is listed, and a listed lookup must record after it sends.

## 2. The lookups door [code; `lookup_door.py`]

* **Told afterwards, never asked, never delayed.** Told once the request went out and was answered; a lookup that never
  left (an empty query, a cache hit, a provider off or not installed, a URL refused as private) is not recorded, and nor is
  one that failed before an answer came back (DNS, a refused connection, a timeout). Who, and the class (`lookup.weather` / `lookup.web_search` /
  `lookup.web_fetch`). Never the query, the place, the URL or the result: there is no field for them. One record per class
  per request, however many fetches a search fans out into.
* **Who** is the request's or turn's caller (`kernel_door.acting`). Nobody noted = automatic: the wall panel's weather card
  (its routes are not signed in), a background refresh. Not recorded.
* **One refusal:** a caller the kernel's roster does not name is refused before anything is sent (it would leave the box in
  their name), with no kernel call. A caller the roster AS LAST READ does not name first has the roster rewritten from the
  accounts (`os_shadow.roster_after_miss`, built on the helper the asked-first areas use, with its rate limits: one rewrite
  per id per `ROSTER_MISS_S`, never sooner than `ROSTER_SYNC_MIN_S` after the last, one at a time) and is judged on the
  roster after that, in the same call: a member whose account is newer than the roster is allowed their FIRST lookup, and a
  stranger is refused `unknown_person` every time, costing at most one rewrite per window. A rewrite that began BEFORE the miss
  (in flight, or one the `ROSTER_SYNC_MIN_S` limit would otherwise leave standing, e.g. another new member's a moment
  earlier) may have read the accounts before this member existed, so if they are still missing the door begins ONE more
  (`os_shadow._roster_force`): once per id per `ROSTER_MISS_S`, and at most `ROSTER_FORCE_MAX` (6) for everyone per
  `ROSTER_FORCE_WINDOW_S` (60 s), so a flood of unknown ids costs at most six extra reads of the accounts a minute (not counted
  as roster events when they name nobody new). The asked-first areas (lists, notes, journal, messages: `os_shadow._ask`) settle
  through the same body (`_roster_settle`), so a member made just after someone else's rewrite is decided on a roster that names them. The wait is bounded to
  `ROSTER_WAIT_SHARE` of the lookups ask budget (one budget for all of it) and only an id off the roster ever waits. Entry points on the event loop
  `await lookup_door.acheck(<class>)`; the worker-thread entries (`research_evidence`, so the brain's web search too) call
  `lookup_door.check`, which hands the rewrite to the service's loop (noted by `kernel_door.note_actor` while the door is
  on) and waits for it out of that SAME budget, started on the worker thread (a delayed loop does not stretch it). The messages door asks the kernel through `os_shadow._ask`, which waits for the
  same rewrite, so a new member's first send is decided the same way.
* **A refusal never reaches a caller's general error handler.** Every entry point that calls the door, who calls it, and what
  a refused caller gets (`tests/test_lookups_messages_kernel_door.py` has one test per caller kind, each with its control):

  | Entry (`check` / `acheck`) | Called from | A refused caller gets |
  |---|---|---|
  | `research_evidence.fetch_web_fallback` | the chat research package (`routers/chat._build_research_package`, streaming and not) | the package with `web_lookup.status = refused`; the turn goes on |
  | | the brain's web-search endpoint (`routers/system.web_search`) | the tool payload with `status: refused` |
  | | `browser_broker.search_web` (below) | `status: refused` |
  | `research_evidence.fetch_web_fallback_results` | `zoe_agent._ddg_search_sync`, a last fallback inside tools that already asked the door | no rows (its own catch); the tool itself said the sentence first |
  | `browser_broker.search_web` | the "are you sure?" check (`verify_on_challenge`, chat and voice) | `status: refused`, so the check says its can't-check sentence |
  | `browser_broker.fetch_page_text` | no caller in the service today (the brain's tools ask the door themselves) | `{"ok": False, "status": "refused", "error": <the sentence>}` |
  | `browser_broker.execute_text_extraction`, the broker's plan executor | the brain's browser tools (each asks the door first and answers `status: refused`); the chat research screenshot (non-fatal: no screenshot) | raises to those callers, which handle it as listed |
  | `zoe_agent._web_browse` / `_web_search_ddg` / `_web_research` | the brain's tools | the sentence as the tool's answer |
  | `mcp_server` `weather_current` / `weather_forecast` / `cloakbrowser_fetch` / `cloakbrowser_screenshot` | the brain's tools | an error result with `status: refused` |
  | `routers/weather` fetchers (`_geocode`, the four provider fetchers) | the weather routes | 403 with the sentence (the app-level handler for `kernel_door.Refused`) |
  | | the spoken weather intent (`intent_router._execute_weather_direct`) | the sentence, spoken |
  | | the Skybridge weather resolver (`skybridge_service._resolve_with_db`) | the sentence, a status card, `status: refused` |
  | | the daily briefing's weather line (`intent_router._daily_briefing_weather`) | the briefing without a weather line (its own catch) |
  | `routers/weather.search_locations` | its own route | 403 with the sentence |
* **A refusal is FINAL for its request: nothing tries another way out after it.** A tool that tries several providers checks
  the door more than once, and the roster can change in between. A refusal raised part-way is never treated as "no rows":
  `zoe_agent._ddg_search_sync` re-raises it and `_web_search_ddg` returns the sentence before its browser fallback; the spoken
  weather intent re-raises one from its forecast read; a refused chat research lookup takes no screenshot either.
  `test_no_broad_catch_swallows_a_lookup_refusal` scans every module: a `try` that calls the door, or a function that can raise
  its refusal, must name a `...Refused` class before any broad `except` (`SWALLOW_KNOWN` is empty).
* **Finding: there is no child rule for the web today.** No safe-search setting, no per-child block, in any sender. So a
  child's lookup is recorded like anyone's and is not asked first. If a rule is wanted it must be built in zoe-data first.

## 3. Everything that leaves the box as a message [code]

| Channel | Sender | Who starts it | Goes to |
|---|---|---|---|
| Telegram | `telegram_notify.send` | Zoe (reminders, change notices, the day-review digest and raise) | the bot's loopback route, which messages a LINKED member only; then Telegram |
| Telegram | `auth_handoff.send_to_phone` | a member ("send the sign-in link to my phone") | the member's OWN linked chat (through the bot, or straight to api.telegram.org with the legacy token) |
| Web push | `routers/push.send_push_to_user` | Zoe (reminders, proactive nudges) | the browser vendor's push service for that member's own subscriptions |
| Panels | `intercom.handle` (announce, ring; `ZOE_INTERCOM`, default off) | a member | the house's own panels, over the LAN |
| Panels | the brain's `panel_announce` tool | a member (through the brain), or the bare panel | a panel toast, over the LAN |
| Panels | `voice_announce`, `proactive.engine` | Zoe (reminders, alarms, arrivals) | the house's own panels |

There is no email and no SMS sender. **No path lets a member send to another person's phone or to an address outside the
household.**

## 4. The messages door [code; `message_door.py`]

A member-driven send is ASKED FIRST at the three places that exist: the intercom (`send.panel`), the panel toast
(`send.panel`), the sign-in link (`send.telegram`, recipient = the member themself). A refusal sends nothing and the member
is told why. Kernel down or slow: the send proceeds, `not_checked`. zoe-data keeps its own rules and makes them first (guests
cannot use the intercom; only an adult drops in; quiet hours; only a linked member is ever messaged).

`send.external` (an address that is not a known contact or channel of the household) is never sent unchecked: a kernel that
cannot be asked means NO. Nothing sends that today; the rule is in place for the first sender that does. `send.push` is
reserved the same way.

Zoe's own notifications are neither asked nor recorded.

| Who | `send.panel` | `send.telegram` / `send.push` | `send.external` |
|---|---|---|---|
| an adult | allow | allow | allow |
| a child, a guest on the roster | allow | to themself: allow; to anyone else: refuse | refuse |
| the panel, nobody identified | allow | refuse | refuse |
| not on the roster | refuse | refuse | refuse |

**On the wire:** the channel class, the acting member's id, and the recipient's member id when the recipient is a known
person. Never the words, a phone number, a chat id or an address.

## 5. Switch-on (owner steps)

1. This change deployed and the kernel unit restarted on it.
2. The roster current, with roles.
3. `ZOE_OS_LOOKUPS=kernel` and / or `ZOE_OS_MESSAGES=kernel` in zoe-data's environment; restart zoe-data.
4. Live check: a signed-in member asks for the weather and a web search (two `recorded` lines, no query in either); the
   sign-in link sent to their own phone (`allow`, `done`); with the kernel stopped, both still work.

## 6. Not done, not proven

* Not run live; the voice replay has not been run (the spoken weather, web and intercom paths are touched).
* No fixture of outbound calls against main was made for lookups: no sender moved, the door is one call that returns after a
  flag read with the flag off, and the senders' own suites run unchanged.
* A lookup started in a worker thread with no caller noted is not recorded. `run_in_executor` does not copy the context, so
  the three executor calls that run a sender (`browser_broker.search_web`, the Tavily and ddgs tiers of
  `zoe_agent._web_search_ddg`) go through `lookup_door.carry`; `asyncio.to_thread` copies it on its own.
* **Gap found by the sender scan, not closed here:** two place searches leave the box with no lookups record:
  `routers/geo._fetch_nominatim` (the place search and reverse lookup) and `zoe_ui_components._geocode` (a map card's
  address), both to nominatim.openstreetmap.org. There is no lookups class for a place search; one is needed (in the
  kernel's table first). They are listed in `SENDERS` as unrecorded, by name.
* The brain's tool dispatcher notes who each call acts for, for THAT call only (`mcp_server._actor_for_this_call_only`,
  `kernel_door.actor_scope`): a call that states its caller (the stdio transport) acts for that member whatever an earlier
  call left noted; a call with no context keeps the member the service's own dispatch noted, or notes its own when nothing
  did. The actor is put back when the call returns, so on the stdio server (one task for every call) a child's call never
  reaches a door as the adult before them.
* The broker's plan pipeline (`browser_broker.execute_text_extraction` and the plan executor's `_execute`) checks before it
  plans or navigates. The place search route (`routers/weather.search_locations`) notes its signed-in caller itself.
* Every request a lookup makes has a record of its own (`test_every_outbound_sender...`: a record after each request and
  before the next one), so a fallback branch cannot send unrecorded behind the first branch's record.
* `GET /api/weather/current` and `/forecast` note their signed-in caller (as the place search does): a member's weather
  read through them is that member's lookup, refused off the roster and recorded. Only an identified member is noted
  (`routers/weather._note_member`: not a guest id per `panel_principal.is_guest_id`, which covers the kiosk and voice
  guests and the bare panel): an unsigned caller, including the wall panel's periodic poll, stays automatic and is not recorded.
  The place search uses the same rule.
* The brain's `web_search` tool (`POST /api/system/web-search`) sends the turn's member whenever it knows one, with no flag
  read in the brain sidecar (`ZOE_OS_LOOKUPS` is zoe-data's flag alone; with it off zoe-data treats the request exactly as
  one without a member), and the endpoint notes them before the thread hop. A call with no member (the tool could not tell whose turn it is) is automatic, as
  before. A refusal there is a status of the tool's own payload (`status: refused`, the reason code as `detail`), not a 403: the tool
  says it could not check.
