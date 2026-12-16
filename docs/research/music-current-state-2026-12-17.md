---
type: research
title: What music on Zoe is today, step by step (2026-12-17)
date: 2026-12-17
status: open; read-only code audit of origin/main eb5f69826, nothing run, nothing changed. Feeds the music decisions under map issue 3013 (answers issue 3014).
description: Every music surface on main (panel, phone, desktop, voice, brain tool, backend, Music Assistant calls, flags) marked built-and-reachable, built-not-wired or designed-only, with file:line evidence; the exact path to add a source from nothing; the three empty first-page states; which spoken phrases reach which handler; and the commits that sized the speaker picker.
---

# What music on Zoe is today, step by step

Scope and method: a **code audit** of `origin/main` at `eb5f69826` (2026-12-16). No service was started, no
test was run, nothing on the box or in Music Assistant (MA) was read or changed, so everything below says what the
code does, not what the live house is doing. "Live" facts (which flags are on in the running process, which
providers are actually connected, how many players MA reports) are **not determinable from code** and are listed in
section 7. Paths are relative to the repo root; `H` = `services/zoe-ui/dist/touch/home.html`,
`MS` = `services/zoe-data/music_service.py`, `SB` = `services/zoe-data/skybridge_service.py`,
`IR` = `services/zoe-data/intent_router.py`. Evidence tags: **[code]** read directly; **[inferred]** follows from
code but was not run; **[computed]** arithmetic on CSS values, not measured in a browser.

## 0. Answer first

1. **Music is one real, fairly complete panel surface (the Music card, plus its other face, Browse) sitting on a
   thin set of backend routes, all of which go through one MA client.** The panel plays, queues, seeks, groups
   speakers, favourites, keeps music going and saves the queue; it has **no typed search and no radio screen**.
   Search on the panel is "hand the mic to Zoe" (`H:3475`); typed search lives only on the phone Jukebox page and the
   desktop page.
2. **Adding a source from nothing is 5 taps over 3 screens for a free source (radio), and 5 taps plus a phone for
   an account source** (section 2). The first page never mentions sources; the way to them is an unlabelled icon button
   whose tooltip promises "radio" that does not exist as a tab.
3. **Voice has two parallel music handlers with different grammars**: the Skybridge fast path (voice first) and the
   keyword intent router / brain tool. A short follow-up answer to "What would you like to hear?" is **not bound to
   anything** for music (calendar and smart-home have follow-up memory; music does not).
4. **"Radio" has exactly two meanings**: a spoken "play <seed> radio" turns on MA's endless similar-tracks mode
   (`radio_mode`), and "Radio (free)" / "TuneIn (free)" are two no-account sources in the catalogue. "Play the radio"
   with no seed means nothing special: it is searched as a plain word.
5. **The speaker picker was last re-laid-out on 2026-07-26 (#1548). No commit since 2026-11-15 touched its sizing**
   (section 5). The in-repo contract for it (`services/zoe-ui/AGENTS.md`) still describes the pre-#1548 design.
6. **The most important defects** (section 6): the panel reports "no speakers" as "music service offline"; a per-panel
   default-speaker setting that nothing reads; "set the music volume to N" is classified as a status question by the
   voice fast path; no pending-question memory for music; stale contract text and a deleted test the contract still
   cites.

## 1. Inventory of surfaces

Reachability key: **BR** built and reachable (a person can get to it by a normal route today, flag defaults
considered); **BNW** built but not wired (code exists, no caller / no renderer / no reachable entry, or a flag that
defaults off); **DO** designed only (a doc or idea, no code).

### 1a. Panel (`H`, the estate)

| surface | status | how a person reaches it | evidence |
|---|---|---|---|
| Music card (Cover Flow queue, title/artist, seek bar, transport, heart, shuffle/repeat/keep-playing, volume popover) | BR | apps button beside the orb, then the Music tile | tile `H:2196`, launcher `H:2206-2212`, card `H:1442-1443`, `loadMusic` `H:2515`, `wireMusic` `H:3447` |
| Speaker button "Play on..." picker (single pick when idle, multi-zone group toggles while playing) | BR | top-right chip on the Music card | `H:1443`, `H:3511-3600` |
| Search button (left side of card) | BR but voice-only: it opens the mic ("Listening - what would you like to hear?") | tap the magnifier | `H:3474-3475` |
| Browse button (right side of card, a three-line icon; tooltip "Playlists, radio & sources") | BR | tap the icon | `H:1443`, `H:3476-3477` |
| Browse - Recent tab | BR | Browse, first tab; on an empty history it **auto-jumps to Playlists** | `H:2806-2819` |
| Browse - Playlists tab (tap = replace-play) | BR | Browse, second tab | `H:2824-2827` |
| Browse - Sources tab (list, Connect / Reconnect / Connected) | BR | Browse, third tab; or voice "set up music" via the typed-chat intent (opens it directly) | `H:2828-2850`, `H:6162`, `routers/chat.py:74` |
| Save queue as playlist / Clear queue (Browse header) | BR | Browse header icons | `H:1448-1449`, `H:3408-3420` |
| Per-row Play next / Add to queue on Recent rows | BR | Recent tab row buttons | `H:2952-2956` |
| authCard (QR, "Send to my phone", live status) | BR | tapping Connect/Reconnect on a Sources row | `H:2867-2960` |
| Jukebox QR on the Music card (phones scan to search and queue) | BR | always drawn on the card | `H:3491-3507`, `routers/music.py:758-790` |
| Dock now-playing chip (art/title, play-pause) | BR | appears on every surface except Music while something plays | `H:1795-1845` |
| Rooms page now-playing hero + volume | BR | Rooms tile | `H:3640-3660` |
| Settings > panel speaker ("default_player", Set / Clear) | **BNW**: it saves a value nothing reads (section 6, D2) | Settings, panel section | `H:4189-4194`, `H:4544-4553`, `routers/panel_config.py:453-486` |
| Card chips from voice answers ("Jazz", "The news", "Relaxing", "+ Add music service") | **BNW**: the card is produced, the panel has no card renderer for it (no `card_type` handling in `H` or `touch/js`) | none; only the spoken line and dock text reach the panel | `MS:1349-1368` produced; grep of `H` shows none |
| Orb reacting to what plays | DO | none | `docs/IDEAS.md:93` |
| Lower the music while she listens | DO | none | `docs/ROADMAP.md:179` |
| Panel as a selectable MA speaker | DO (feasibility only; the picker can already show one, as a "speaker" kind, if present) | none | `docs/knowledge/panel-as-ma-speaker-feasibility.md`; `routers/music.py:189-193` |

### 1b. Phone, desktop, MA's own UI

| surface | status | how reached | evidence |
|---|---|---|---|
| Phone Jukebox page (search by text, queue) | BR | scan the card's QR; token is play/queue-only, 2 h TTL | `services/zoe-ui/dist/jukebox.html`, `routers/music.py:758-790`, `ZOE_JUKEBOX_TTL_S=7200` (`flag_registry.py:438`) |
| Phone setup page (provider form / OAuth / remote-browser sign-in) | BR | scan the authCard QR | `services/zoe-ui/dist/setup-music.html`, `routers/music_setup.py:109-255` |
| Desktop `music.html` (player, search, queue, provider wizard) | BR for members (linked from every desktop page's More menu) | desktop browser | `dist/music.html`; its no-provider state opens **MA's own UI** ("Open Music Assistant Setup") at `music.html:789-806` |
| MA's native UI at `/modules/music-assistant/` | BR for members (nginx `auth_request` gate) | desktop `openMAUI()` | `routers/music_ma_ui.py:18-42`, `services/zoe-ui/AGENTS.md:146` |
| Desktop music widgets (`widgets/core/music.js`, `widgets/music/*`) | BNW; no page loads them (the manifest lists them) | none found | `dist/js/widgets/widget-manifest.json:251-270` |

### 1c. Voice and brain

| surface | status | how reached | evidence |
|---|---|---|---|
| Skybridge fast path, music domain (setup, transfer, keep-going, transport, radio, play, status) | BR (voice lane runs it first) | spoken | `routers/voice_tts.py:5056-5075` calls `resolve_skybridge_request`; classifier `SB:3268-3342`; resolver `MS:1428-1520` |
| Keyword intents `music_play / music_control / music_volume / music_favorite / music_setup` | BR (typed chat, Telegram, and the voice turns the fast path did not claim) | spoken or typed | `IR:1396-1407`, `IR:1555-1607`, executors `IR:6450`, `IR:6672-6800`, `IR:6824-7141` |
| Brain tool `media` (`music_play`, `music_control`, `music_volume`, `music_setup`, system volume) | BR | the brain calls it | `services/zoe-core/abilities/media.ts:22-71` (it dispatches the same keyword intents; no speaker argument, no radio flag, no transfer) |
| "Keep the music going" (MA don't-stop-the-music) | BR | spoken (fast path only) or the infinity button | `SB:3289-3296`, `MS:1246-1262`, `H:2740-2750` |
| "I like this song" (favourite) | BR via the keyword path only | spoken | `IR:1570-1607` |
| Zoe OS music door (kernel decides who may act) | BNW; `ZOE_OS_MUSIC` defaults `off` | flag | `flag_registry.py:746`; one choke point `MS:112-165` |
| Music alarm / clock radio (starts MA on the panel at ring time) | BNW; `ZOE_ALARMS` defaults off | flag | `flag_registry.py:98`, `alarm_music.py:54-74` |
| Weekly discovery playlist ("play my discovery playlist") | BR when `ZOE_MUSIC_DISCOVERY=on` (default `off`; the registry note says the live `.env` has it on, not verified here) | spoken | `flag_registry.py:609`, `MS:1485-1499`, `music_discovery.py` |
| Per-member listening journal | BR, on by default | automatic | `flag_registry.py:613`, `music_history.py` |

### 1d. Backend endpoints (`/api/music`, `routers/music.py` unless noted)

All are behind `require_member_or_panel` or `require_member_panel_or_jukebox` (a guest-Wi-Fi phone is refused; the
panel itself passes). Panel callers marked P.

| endpoint | panel calls it? | status |
|---|---|---|
| `GET /now-playing` (`:440`) | P (every 5 s) | BR |
| `POST /control` (`:447`), `POST /seek` (`:459`) | P | BR |
| `GET /players` (`:390`), `GET /groups` (`:515`), `POST /group` (`:553`), `POST /transfer` (`:502`), `POST /preferred-player` (`:481`) | P | BR |
| `POST /ungroup` (`:577`) | no (the picker removes members through `/group` with `remove`) | BNW for the panel |
| `GET /queue/{id}` (`:407`), `POST /queue/move|remove|clear|play-index|save` (`:646-678`) | P | BR |
| `GET /playlists` (`:686`), `GET /recently-played` (`:736`) | P | BR |
| `POST /play_media` (`:626`) | P (tap a row/playlist) | BR |
| `POST /favorite`, `/unfavorite` (`:713-720`), `POST /dont-stop` (`:745`) | P | BR |
| `GET /search` (`:610`), `POST /play` (`:593`) | no (desktop and phone only) | BR for them, unused by the panel |
| `GET /playlists/tracks` (`:698`), `POST /playlists/add` (`:705`), `GET /recommendations` (`:728`) | no caller found in `H` | BNW |
| `GET /status` (`:352`), `/providers` (`:379`), `/available-providers` (`:418`) | no (desktop only) | BR for desktop |
| `GET /setup/catalogue`, `POST /setup/start`, `/save`, `/oauth/*`, `/browser/*` (`routers/music_setup.py`) | catalogue only | BR |
| `POST /api/handoff/start` + `/status` + `/send-to-phone` (`routers/handoff.py:42-90`) | P (authCard) | BR |
| `GET/POST /api/music/ma-ui/*` (`routers/music_ma_ui.py`) | no | BR for desktop |

### 1e. Every call Zoe makes to Music Assistant

All go through `MS:_ma_response` (`MS:112`) as `POST <MA>/api {command, args}`, except as noted.

- **Reads:** `players/all`, `player_queues/all`, `player_queues/items`, `music/search`, `music/item_by_uri`,
  `music/recently_played_items`, `music/recommendations`, `music/playlists/library_items`,
  `music/playlists/playlist_tracks`, `music/artists/library_items` (discovery), `config/providers`, `providers`,
  `config/providers/get_entries`, `config/providers/get`.
- **Playback:** `player_queues/play`, `pause`, `play_pause`, `stop`, `next`, `previous`, `seek`, `shuffle`, `repeat`,
  `play_media` (carries `radio_mode`), `play_index`, `move_item`, `delete_item`, `clear`, `transfer`,
  `dont_stop_the_music`, `save_as_playlist`; `players/cmd/volume_set|volume_up|volume_down|volume_mute`,
  `players/cmd/set_members`, `players/cmd/ungroup` (`MS:469-560`, `MS:745-880`).
- **Library:** `music/favorites/add_item`, `music/favorites/remove_item`, `music/playlists/create_playlist`,
  `music/playlists/add_playlist_tracks`, `music/playlists/remove_playlist_tracks`.
- **Setup:** `config/providers/setup`, `reconfigure`, `save`, `config/flows/submit`, `config/flows/abort`
  (`MS:1674-1815`); OAuth runs on a **WebSocket** (`auth`, `config/providers/get_entries`, `config/flows/submit`)
  from `music_oauth.py:90-211`, outside `_ma_response`.
- **Second client, outside the choke point:** `routers/music.py:46-80` and `:308-330` call MA directly with
  `GET /info`, `providers`, `players/all`, `player_queues/items`. They skip the kernel door and the idle-reap
  accounting that `_ma_response` carries (`MS:120-143`); see defect D6.

### 1f. Flags (defaults from `services/zoe-data/flag_registry.py`)

| flag | default | effect |
|---|---|---|
| `ZOE_OS_MUSIC` | `off` (`kernel`) | the kernel door at the one MA sender (`:746`) |
| `ZOE_MA_IDLE_REAP` | `False` | stop MA when idle; reads do not wake it (`:531`); `ZOE_MA_IDLE_MIN=45`, `ZOE_MA_START_TIMEOUT_S=25` |
| `ZOE_MA_UI_GATE` | `True` | nginx gate in front of MA's native UI (`:536`) |
| `ZOE_MUSIC_DISCOVERY` | `off` (`on`) | weekly discovery batch (`:609`); day/hour `sun`/`3` |
| `ZOE_MUSIC_HISTORY` | `True` | listening journal (`:613`), poll `300 s` |
| `ZOE_MUSIC_SETUP_TTL_S` | `900` | phone setup token life (`:619`) |
| `ZOE_MUSIC_OAUTH_TTL_S` | `150` | OAuth attempt life (`:615`) |
| `ZOE_JUKEBOX_TTL_S` | `7200` | jukebox token life (`:438`) |
| `ZOE_YTMUSIC_REFRESH_ENABLED` | `False` | scheduled cookie refresh (`:1152`) |
| `ZOE_ALARMS` / `ZOE_ALARM_MUSIC_PLAYER` | `False` / `Zoe Panel` | clock-radio music (`:98-100`) |
| `ZOE_VOICE_FILLER_ENABLED` | `False` | timer filler (`:1095`) |
| `ZOE_FIRST_SOUND_TOOL_ACK` | `False` | dispatch-time acknowledgement (`:352`) |
| `ZOE_VOICE_TOOL_FILLER` | `True` | tool-call filler (`:1132`) |
| `ZOE_SKYBRIDGE_ROUTER_VETO` | `True` | the router may veto the fast path (`:971`) |

Env names that are not flags: `MUSIC_ASSISTANT_URL` (default `http://localhost:8095`), `MUSIC_ASSISTANT_TOKEN`
(`MS:76-80`). No flag gates the panel's Music card; it is always there.

## 2. Adding a source from nothing

Source catalogue (`MS:1547-1555`): Spotify (oauth), YouTube Music (browser sign-in), Tidal (oauth), Qobuz (form),
Deezer (oauth), **Radio (free)** and **TuneIn (free)** (no account).

Panel path, free source (radio), signed in:

| # | tap | screen |
|---|---|---|
| 1 | apps button beside the orb | Home, launcher grid opens (`H:2206-2212`) |
| 2 | Music tile | Music card (idle) |
| 3 | Browse icon, top-right side button | Browse opens on Recent; with no history it silently switches to Playlists after one request (`H:2806-2819`) |
| 4 | Sources tab | Sources list: `GET /api/music/setup/catalogue` (wakes MA if reaped, `MS:1571-1605`) |
| 5 | Connect on "Radio (free)" | no phone step: `POST /api/handoff/start` saves the provider at once and returns `immediate` (`routers/handoff.py:60-69`); toast "Connected", list reloads (`H:2885-2890`) |

**5 taps, 3 screens (launcher, Music, Browse/Sources), then a toast.** Nothing says what to do next; the Music
card's idle line is unchanged (section 3).

Panel path, account source (Spotify, Tidal, Deezer, Qobuz, YouTube Music): taps 1-4 as above, then tap 5 Connect
opens the **authCard** modal with a QR (4th screen). The rest happens on a phone: scan, then `setup-music.html`
(`services/zoe-ui/dist/setup-music.html:73-98`), which shows (a) a form for credential providers, (b) a Spotify-style
OAuth hand-off, or (c) for YouTube Music an embedded remote-browser Google sign-in (tens of seconds, plus a Premium
account and the local PO-token service, `ytmusic_signin.py:1-40`). The panel polls the handoff and closes on done
(`H:2905-2960`). Phone-side taps are not counted here: they depend on the provider. **[code]**

Preconditions that add steps:

- **A signed-in member.** `POST /api/handoff/start` depends on `require_signed_in` (`routers/handoff.py:42`), and the
  catalogue only on member-or-panel (`routers/music_setup.py:54`). So a guest kiosk can *see* the Sources list but
  Connect answers 403, which raises the who+PIN sign-in card ("Sign in first to connect", `H:2891-2894`) before the
  flow can start. The Sources tab's own "Sign in to manage music services" branch (`H:2840-2845`) therefore
  rarely shows on a registered panel. **[inferred]**
- **MA must be up** (reaped MA is woken by the catalogue read; if it cannot be, 503 "Music isn't available right
  now", `H:2846-2848`).

Voice path to the same place:

- Typed chat or the keyword intent "set up music" / "connect music": navigates the panel to Browse > Sources
  directly (`?domain=music_sources`, `routers/chat.py:74`, `H:6162`, `IR:1396-1407`). **0 taps** to reach Sources;
  Connect is still a tap.
- Spoken "add music" / "connect Spotify": goes through the **Skybridge fast path**, which only *speaks* the
  directions ("open Music, then Sources on the panel, and tap Connect", `MS:1882-1884`) and returns a QR card the
  voice turn does not render (`MS:1878` says so). It does not navigate. **[code]**

## 3. First page: the three empty states

The Music card is one DOM (`H:1443`); only the text changes. Idle means `!available || !np || no title and not
playing/paused` (`H:2520`).

| state | what the page shows | evidence |
|---|---|---|
| **No source connected, players exist** (typical new house) | title "Nothing playing"; line "Say **"Hey Zoe, play some music"** - or pick a speaker first."; transport, seek bar, tools, volume hidden; empty Cover Flow; speaker chip shows the last player MA reported; Search, Browse and Jukebox QR still drawn. **No mention of sources anywhere on the page.** | `H:2527-2540` |
| **No speaker** (MA up, `players/all` empty) | the card says **"Music isn't available right now"** and "The music service is offline - the speakers come back when it does." (wrong: MA is fine, there is just no player). Tapping the speaker chip is the only place "No speakers found" appears, as a toast | `now_playing` returns `None` when there is no player (`MS:393-400`); `routers/music.py:440-444` turns that into `available:false`; `H:2520-2533`; toast `H:3521` |
| **Nothing playing, source and speaker both present** | "Nothing playing" plus the same voice hint; speaker chip keeps the remembered/chosen name and it is not overwritten by a poll (`H:2540-2547`); Browse > Recent works | `H:2527-2547` |
| MA stopped / unreachable | "Music isn't available right now", "The music service is offline" (same copy as no-speaker); a failed poll shows "Couldn't reach the music service - retrying." | `H:2532-2533`, `H:2593` |

Deeper dead ends from the idle card: tapping a transport button with no `player_id` does nothing and says nothing
(`musicControl`, `H:3395`; the transport is hidden idle, so this is mostly unreachable); Browse > Recent is empty on a new
house and auto-hops to Playlists, which on a new house says "No playlists yet - build one with Save." (`H:2825`, the empty-playlists copy) where
Save is a header button that saves the *queue*, which is empty (`H:1448`, `H:3408`).

## 4. The voice path

### 4a. Which phrases reach which handler

Order on a voice turn: the **Skybridge fast path runs first** (`routers/voice_tts.py:5056-5075`, behind the two-stage
router's veto `ZOE_SKYBRIDGE_ROUTER_VETO`, default on); anything it does not claim goes to the deterministic tiers
(`fast_tiers.resolve`, which executes the keyword intents) and then the brain (which has the `media` tool).

Skybridge music classifier, `SB:3268-3342`, in precedence order (text is lower-cased, trailing punctuation stripped; the
whole command is dropped if it names a delayed time, `SB:2470-2472`):

| said (shape) | action | notes |
|---|---|---|
| "add / connect / set up / link" + spotify, youtube music, tidal, qobuz, deezer, radio, "music service", "music" | `setup` | `radio` maps to the Radio provider (`SB:3277-3282`) |
| "move / switch / send / transfer / cast / play" + music/it/this/playback + "to/in/on" + a room | `transfer` | `SB:3286-3288` |
| "keep the music going", "don't stop the music", "play something like this", "more songs like this" | `dont_stop` | before transport, so it is not read as stop |
| with a music word (music, song, track, tune, album, playlist, artist, **radio**, spotify, "now playing") **or** the word "playing": pause/hold; resume/unpause/keep playing/carry on; next/skip/forward; previous/back/last song; stop/turn off; up/louder/higher; down/quieter/lower | `pause`, `resume`, `next`, `previous`, `stop`, `volume_up`, `volume_down` | **a bare "pause" or "stop" is not claimed here** (no music word) and falls to the keyword intents |
| "play / put on / start <seed> radio" | `play` with `radio_mode=True` | seed required; "play radio" and "play the radio" are **not** radio mode (`SB:3318-3324`) |
| "play / put on / start playing / listen to <x>" | `play` | "play music/something/anything" gives an empty query (resume or ask) |
| a music word plus any of what/show/see/playing/song/music | `status` | very broad, see defect D4 |

Resolver (`MS:1428-1520`): `play` splits a trailing "in/on (the) <room>" against the real player names
(`split_play_target`, `MS:1403`); a generic play resumes whatever is paused/queued, else asks "What would you like
to hear - an artist, a song, or the radio?" (`MS:1480`); "discovery playlist" is special-cased; everything else is
`music/search` across artist/album/track/playlist/radio, first non-empty bucket in the order tracks, albums,
artists, playlists, radio wins, then `player_queues/play_media` (`MS:826-880`).

Keyword intents (`IR`): `^play|put on|play me|play some|start playing <x>` (`IR:1555`); bare transport words
`pause|stop|resume|skip|next|previous|louder|quieter|mute|unmute|shuffle|repeat|what's playing` (`IR:1558-1562`);
`set volume|volume (to|at) N` (`IR:1564`); "like / love / favourite / thumbs up / heart + this / this song / it"
(`IR:1570`); "set up music / music settings / connect my music" (`IR:1396-1407`). The executor tries MA first, then
falls back to Home Assistant media players (`IR:6862-6910`).

Which speaker plays:

- named in the phrase ("in the kitchen"): that player, and it becomes the remembered default (`MS:867-869`);
- otherwise `_pick_player` (`MS:368-390`): a **playing** player, else a **paused** one, else the remembered household
  default (set by an explicit pick or an explicit voice target), else the first available and powered player, else the
  first listed. **Which panel you are standing at plays no part**, and neither does the per-panel `default_player` (D2).

### 4b. A short follow-up after Zoe asks a music question

Music has **no pending-question memory**. The prompts "What would you like to hear - an artist, a song, or the
radio?" (`MS:1480`) and "What would you like to add?" (`MS:1859`) set no state. The only follow-up logic that exists is:

- `ConversationContext.resolve_coreference` (`conversation_context.py:88-94`): after a music intent, a bare number or
  percentage becomes a volume and a cancel word becomes stop. Two-minute window. It is not asked music questions
  and it is not the Skybridge lane.
- Skybridge follow-ups exist for **calendar and smart-home only** (`SB:2571-2574`, `SB:3369-3470`).

So the answer "jazz" has no play verb and no music word and is claimed by nobody on the fast path; it falls to the
deterministic tiers (no `^play`) and then to the brain, whose tool (`media.ts:47-49`) may or may not call
`music_play`. The answer "the radio" has a music word but no verb and no status word, so it also falls through. The
answer "some music" is classified as **status** and replies "Nothing's playing. Ask me to put something on."
(`SB:3341-3342`, `MS:1539`). **[inferred; not run]** The code carries a comment that exactly this loop was
fixed for "play some music" with a verb (`SB:3332-3335`), not for the follow-up.

### 4c. Where an acknowledgement line can be spoken without a tool call following

Three mechanisms, one shared policy (`voice_spacer.py:1-8`), at most one line per turn:

| mechanism | fires when | flag (default) | can fire with no tool call? |
|---|---|---|---|
| timer filler | first audio is late (`routers/voice_tts.py:7301`) | `ZOE_VOICE_FILLER_ENABLED` (off) | **Yes**, any slow brain turn except a router "chat" turn |
| tool ack at dispatch | a brain turn the router tags tool-class (music is one: `DOMAIN_FAMILY`, `voice_spacer.py:50`), spoken **before** the brain decides, with the brain request already running (`routers/voice_tts.py:6208-6226`, `voice_first_sound.py:85-102`) | `ZOE_FIRST_SOUND_TOOL_ACK` (off) | **Yes**: the router's guess, not a call, triggers it; the brain may then just ask "which artist?" |
| tool filler | the brain's first tool-call sentinel arrives with nothing spoken yet (`routers/voice_tts.py:6240-6250`; line from `_VOICE_TOOL_FILLERS`, music has no entry so "One sec.") | `ZOE_VOICE_TOOL_FILLER` (on) | No, a tool call is by definition in flight |

The Skybridge fast path speaks the result only; it has no acknowledgement and does not need one. A domain-flavoured
line needs the words to name the domain (`ZOE_SPACER_REQUIRE_CLAIM`, default on; music words listed in
`lexicons_data/en.json` "spacer" > "domain_words"). So for music today (defaults) a line is spoken only **after** a
tool call has begun; the two early mechanisms that could speak first are both off. **[code]**

## 5. The speaker picker: sizing history

Picker markup `H:3569`, CSS `H:386-416`, wrapper `.estmodal` `H:378`. Commits to the picker's size and layout, oldest
first (all before the 2026-11-15 cut-off the ticket asked about):

| date | commit | what changed |
|---|---|---|
| 2026-07-13 | `26b6f680f` #1271 | first picker: a list of full-width buttons, `font-size:21px`, in the shared 520 px `.estmc` dialog |
| 2026-07-13 | `d7f0b1dca` #1278 | list becomes a 2-column grid, `max-height:380px`, scrolls |
| 2026-07-23 | `eb91ed611` #1516 | typed tiles (icon + name + subtitle); dialog widened to **1120 px** for this dialog only via `.estmc:has(.spkgrid)`; **4-column** tile grid, tile `min-height:104px` |
| 2026-07-23 | `f061a8763` #1523 | dialog becomes a flex column capped to the stage (`max-height:calc(100% - 24px)`); title, hint and button pinned, **only the grid scrolls** (`overflow-y:auto`) |
| 2026-07-24 | `b9cb4cfab` #1528 | drops the "This device" name cap |
| 2026-07-26 | `907ec048e` #1548 | **current**: back to **2 columns** (`grid-template-columns:repeat(2,1fr)`, gap 12), row tiles (`min-height:74px`, icon 46 px, name 19 px, subtitle 13.5 px, chips 11 px), multi-select check on the right; also deletes `dist/test_touch_speaker_picker.js` and adds `test_touch_multizone.js` |

**Since 2026-11-15 nothing touched the picker's sizing** (`git log --since=2026-11-15 -G'spkgrid|spkopt|estmc:has|Play on'`
on `H` and the music tests is empty). The only later commit touching `.estmc` is `8326a1e42` (#2906, 2026-12-15), which
adds `.estmc.evcard` rules scoped to the event card and does not match `.spkgrid`. If the picker looks different since
mid-November, the cause is not a CSS change to the picker; candidates are the player list (more or differently named
players, a long "(AirPlay)" suffix, more rows) or the unrelated stage scale, which only a live look can settle (section 7).

How tall it is now **[computed, not measured]**: the 1280x720 stage gives the dialog at most 696 px; minus 60 px
padding, the title (about 30), hint (about 30) and button row (about 70) leaves roughly 500 px for the grid, which is
5 full rows of 86 px (tile 74 + gap 12), so about 10-11 tiles are visible before scrolling.

## 6. Defects and rough edges, by class

**Empty vs failed vs unknown (the house rule, `services/zoe-ui/AGENTS.md:134`)**
- D1. No speaker is shown as "The music service is offline" (`H:2520-2533`; cause `MS:393-400`, `routers/music.py:440-444`).
  `available` means "some player exists", not "MA is up".
- D1b. A voice "what's playing" with no player says "Music isn't set up yet" (`MS:1536`), also for a stopped MA.

**Settings that do not change behaviour**
- D2. Per-panel default speaker (Settings, `H:4189-4194`, `routers/panel_config.py:453-486`) has no reader in the play
  path: `_pick_player` reads only the household default (`MS:368-390`), voice plays read `get_preferred_player_id`, and the
  music picker's idle choice writes the **household** default (`H:3592`). `routers/AGENTS.md` says the panel setting
  "OVERRIDES" it; code shows only the config response does. `self_player`, which the picker reads (`H:3529`), is never
  produced by the server, so "this device" always matches the literal name `Zoe Panel`.

**Discoverability**
- D3. The only route to sources is an unlabelled icon (`H:1443`); its tooltip promises "radio" and Browse has no radio
  tab (`H:1446-1451`). The idle card never says "no music service connected". "Radio" works only as the free source plus
  the spoken "<seed> radio" form.
- D3b. Voice "I couldn't find that to play" when no source is connected (`MS:1509`); it does not mention sources, though
  `catalog_health` (`MS:1089`) exists and is used only by the HTTP search.

**Voice grammar**
- D4. "set the music volume to 30" is classified as **status**: it has a music word, no up/down word, so the broad status
  rule (`SB:3341`) takes it and answers with what is playing instead of setting volume. Absolute volume works only in the
  keyword path as "set volume to N" / "volume N" (`IR:1564`). **[code; not run]**
- D5. Two grammars: the fast path needs a music word for transport, the keyword path accepts bare "pause / stop / next",
  and "like this song", "shuffle", "repeat", "set volume N", "mute" exist only in the keyword path.
  The brain tool has no speaker argument and no radio flag (`media.ts:27-33`), so the brain cannot say "on the kitchen".
- D5b. "Play the radio" / "play radio" is not radio mode and not a station; it is a search for the word (`SB:3318-3324`).
- D5c. No pending-question state for music (4b).

**Two clients to MA**
- D6. `routers/music.py:46-80`, `:308-330` bypass `_ma_response`, so they skip the kernel door and idle-reap bookkeeping
  (the docstring of `IR:6672` and the router comments call `music_service` "the single place that speaks MA"). Only
  matters once `ZOE_MA_IDLE_REAP` or `ZOE_OS_MUSIC` is on; those routes are reads.

**Stale contract text**
- D7. `services/zoe-ui/AGENTS.md:108-115` still says the picker is a "no-scroll tile grid", "4-column grid", and cites
  `dist/test_touch_speaker_picker.js`, which #1548 deleted. Today it is a 2-column scrolling grid.
- D8. Source-list comments call the catalogue "owner-only" (`H:2830-2832`); the route is member-or-panel
  (`routers/music_setup.py:54`). The real gate is on **Connect** (signed-in member).

**Unreached code**
- D9. Skybridge music cards and their action chips have no panel renderer (section 1a). Desktop widgets and several
  endpoints (`/ungroup`, `/playlists/tracks`, `/playlists/add`, `/recommendations`) have no panel caller.
- D10. The desktop no-provider page tells a person to open **Music Assistant's own setup UI**, against the rule that the
  user never sees MA (`dist/music.html:789-806` vs `music_setup.py:1-12`).

**Gate / process**
- D11. This record is added to `docs/research/index.md` as `open`; `origin/main` already has 25 open records, which is
  the cap enforced by `tests/unit/test_research_index.py`. One existing record must be absorbed before this merges.

## 7. What code alone cannot say

- Which providers are connected and how many players MA reports on the live house (so which empty state a person sees today).
- Whether `ZOE_MUSIC_DISCOVERY` and any other flag in 1f is on in the running process (the registry note says the live
  `.env` has discovery on; unverified here). `scripts/maintenance/zoe_ground_truth.sh` reads it.
- Why the picker looks different to the owner since mid-November (no CSS change; see section 5).
- Whether a guest panel in practice shows the Sources sign-in branch or the 403 card (depends on the panel's live
  principal).
- Real timing of the 3-screen path, the sign-in pad's taps, and the real tile count visible before the grid scrolls (the
  500 px figure is arithmetic).
