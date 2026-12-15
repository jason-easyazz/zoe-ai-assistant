---
type: record
title: "Kiosk Satellite deep dive and panel gap list (2026-12-01)"
description: What Kiosk Satellite and similar kiosk projects offer, the gaps in Zoe's panel (health, updates, config as code first), and licence limits on copying.
tags: [panel, kiosk, gaps, research]
timestamp: 2026-12-01T00:00:00Z
---

# Kiosk Satellite deep dive and Zoe panel gap list (2026-12-01)

Read-only research. Web pages were read through a fetch tool that summarises each page with a small model, so every "READ" below means "read through that summariser", not byte-for-byte. Third-party text is paraphrased. No household details are used. Nothing was installed or signed into.

Marks: READ = a page or file read this session. MENTIONED = named on another page, not opened. UNVERIFIED = I could not confirm.

---

## PART A. Kiosk Satellite

### A1. What it is (READ: kiosksatellite.com, GitHub repo, LICENSE, community thread)

- An Android app that turns a tablet, an old smart display or a similar Android device into a dedicated Home Assistant wall display. It bundles a kiosk browser, an on-device voice satellite, a music player, photo and clock screensavers, camera sensing, an intercom and a Bluetooth proxy.
- Made by one independent developer (named on the site and in the licence; not affiliated with Home Assistant). The same developer makes the "Voice Satellite" browser integration for Home Assistant. The Kiosk Satellite page calls itself the official companion of that integration.
- GitHub: about 3.1k stars, 105 forks, about 2,700 commits (READ, repo page).
- Platforms: Android 7.0 and newer. Needs a reachable Home Assistant and a long-lived access token. Device notes exist for Amazon Fire tablets, Meta Portal, Echo Show 5 and 8 (two generations each), Echo Dot 2nd and 3rd gen, and Raspberry Pi 4 (page titles READ; the Pi 4 and Echo pages were not opened). Echo Show 8 units with 1 GB RAM were reported sluggish, 2 GB fine (forum).
- Price: free for personal use; donations accepted. No paid tier found.
- Licence (READ, LICENSE file): Creative Commons Attribution-NonCommercial-NoDerivatives 4.0 (CC BY-NC-ND 4.0), copyright 2026 by the developer. Commercial use is not allowed. If you modify it you may not distribute the modified version. A separate file, PLUGIN-EXCEPTION.md, gives independent plugins extra permission (the file itself not read). The plugin SDK interfaces are separately Apache-2.0. The site calls the project "open source"; by the usual definition it is source-available, because NC and ND fail the open source definition. Our earlier lead (intercom under CC BY-NC-ND) is correct but understated: the whole app is.
- Maturity and cadence: first public release v0.1.0-beta, described as "about four months ago" by a release aggregator (so roughly July to August 2026; our earlier note said about 2026-07-18; I could not confirm the exact day). The Home Assistant community feedback thread opened 2026-09-09. By 2026-11-29 the version was 2026.11.38, and the last ten releases run one per day or two (11-23 to 11-29: eight releases in seven days). The release list has 36 pages of ten, so something like 350 releases (estimate; exact count not shown). The changelog file is about 4,000 lines and 865 KB. Verdict: extremely active, one-person, fast-moving, still labelled beta in its first release; daily releases mean churn risk for anyone depending on it.
- Release builds are signed. A separate server component only talks to release-signed builds and refuses source builds (READ, Ground Control page).

### A2. Full feature list, how each works

**Wake word (READ: Voice Satellite doc, README, v0.1.0 notes)**
- Runs inside the app, on the device, not in a browser. Works with the screen off and with another app in front. Plain HTTP dashboards are fine (a browser-based voice page would need HTTPS for the microphone; the app removes that).
- Engines: its own "vsWakeWord" (the default), microWakeWord, openWakeWord; a vendor engine on some Echo images if its files are installed. Custom models can be added in a folder on the device. Two wake words at once; each maps to its own assistant pipeline and its own visual skin. A "Wake Word Aligner" option appeared in November (purpose not read).
- Wake threshold is tightened automatically while the device is playing its own audio with echo cancellation on.
- Detection recovers from a crashed detector (release note, mentioned in search results).

**Voice pipeline (READ)**
- It is a Home Assistant "Assist satellite" exposed over a built-in ESPHome server. Commands go to a Home Assistant Assist pipeline (speech to text, conversation agent, text to speech). Alternatively "realtime" providers (OpenAI, xAI, Google Gemini, Vercel AI Gateway) can be chosen: speech-to-speech cloud models, up to nine minutes a conversation, interruptible. That path leaves the house.
- Barge-in: "Talk over answers" lets you interrupt the reply. It depends on the echo canceller; a sensitivity slider sets how loud you must be.
- Follow-up without wake word: a follow-up delay plus chime is configurable. Continued conversation is supported when the agent allows it (Voice Satellite README).
- Echo cancellation and noise cancellation toggles exist (forum, version 2026.9.32). Equalizer, adaptive volume, TTS playback diagnostics, and LED control pages exist (titles only, not opened).
- Ducking: not described in the voice doc. The closest feature is that announcements pause a media player's music while they play. I could not confirm automatic ducking of music on wake.
- Announcements: Home Assistant's announce action triggers speech; an "announcement time" controls how long the card stays.
- Mute: a "mute microphone" setting and a Home Assistant switch stop wake word listening. Status rows show Listening, Busy, Muted, Not listening. Chimes and ten overlay "skins" show state. No hardware mic light or camera indicator is described (camera doc says nothing; microphone page not opened).
- Timers and alarms (READ, timers doc): voice set/pause/extend/cancel through Home Assistant's built-in agent; a full-screen Timers view with the soonest timer large and a progress bar, others listed; "Time's up" with Dismiss; optional floating pills instead; repeating sound with silence and dismiss limits; optionally speaks at the end; timers can be shared so other kiosks show and ring them; they are Home Assistant entities. Alarms with snooze (1 to 60 minutes), "skip next alarm" button, a family calendar view.
- Result panels (weather, stocks, images, video) draw in the overlay for the agent, but only with an administrator token (so the answer-card feature is gated).
- "Companion screens" (Nov 27): one kiosk can show another kiosk's voice session.

**Audio and multi-room (READ)**
- Music: Sendspin (Music Assistant's synchronised multi-room protocol) with queue, grouping, synced lyrics, Now Playing and a Music Library; AirPlay receiver; DLNA; can follow a Home Assistant or Sonos player. Reported glitch: a TLS handshake error on an old Android build.
- Intercom (READ): direct kiosk-to-kiosk, no server in the path. Raw 16 kHz mono audio, 80 ms frames over one WebSocket per call (about 256 kbit/s, about a quarter second delay), optional encryption per kiosk (mismatch blocks calls). Push-to-talk by default; hands-free needs the echo canceller. Per-kiosk answer mode: ring, auto-answer (chime, three-second countdown, optional camera on), or do-not-disturb. One call at a time. "Announce to all" is one-way. Calls capped 1 to 60 minutes. Lockdown counts as do-not-disturb. Wake word pauses during a call. Home Assistant can answer, decline, hang up and announce, but cannot speak on a call. The remote admin cannot answer calls or see video (a privacy-friendly limit). Discovery needs remote management plus "find other kiosks".
- Bluetooth proxy: relays Bluetooth advertisements and a few connections (locks, buttons) to Home Assistant, with handoff to the closer proxy.
- Media player role: yes; also exposes volume and a media player to Home Assistant.

**Screen behaviour (READ: screensavers doc)**
- Idle timeout (default 300 s). Modes: Weather Mood (animated sky), Celestial night sky, Calendar, Dim, Black, Clock (digital, flip, roller, hand), Home Assistant Media, Local Media, Photo Gallery, Image URL, Immich albums, Website, Camera Streams, Home Assistant Dashboard.
- Dimming: separate screensaver brightness (default 20 percent), adaptive brightness from the light sensor, clock Night mode below a lux threshold (default 5 lux) that can also turn the screen off, schedules by time of day with per-entry overrides. Night mode can follow a Home Assistant light-sensor entity.
- Wake or dismiss on motion, face, proximity (needs a hardware sensor) or person, each separately switchable, with "only when screen is off", "postpone while someone is present", and "wake to screensaver". Face recognition can limit dismissal to chosen people (via the separate server, which explicitly says it is a convenience, not security: a photo can fool it).
- Widgets in corners (clock, weather, forecast, battery, next alarm, up next, one entity) and an "At a glance" row of up to four entity states with tap actions.
- Notifications brighten the screen; touch brightens for 5 seconds.

**Dashboard and kiosk features (READ)**
- Shows a Home Assistant dashboard (view rotation, hiding header and sidebar, dashboard link handling, custom pages, optimisations for old tablets, JavaScript injection). Camera views: up to twelve live feeds via Home Assistant or go2rtc, opened by automation or gesture; the device camera can be exposed; RTSP and ONVIF snapshot output.
- Lockdown: PIN, a hidden exit gesture (5 or 7 fast taps), blocked hardware buttons, a status-bar shield, lock-task on device-owner tablets, Lockdown Mode (touch disabled, screen still visible, auto-unlock 1 to 10 minutes), Blackout mode, home-launcher mode, gestures (screen corners, hand "show fingers", clapping). An optional Android accessibility service closes the notification shade; it says it cannot read the screen. No dedicated child or guest mode; lockdown is the answer for kids.
- Remote admin on a web port: settings, live screenshots, logs, config backup. Works even if the PIN is lost.

**Sensors and control exposed to Home Assistant (READ: ESPHome doc)**
- Native ESPHome connection (port 6053, encryption key), not MQTT. Entities: Screen as a light (state and brightness), volume, screensaver switch, reload page button, CPU and RAM diagnostics, charging, battery percent (if a battery), motion (needs a camera), light sensor, presence (camera-based, off by default), a screenshot camera entity, live camera entity, an Update entity with release notes and an Install button, Do-not-disturb switch, lockdown switch. Entities can be excluded.

**Device management (READ: fleet and updates docs)**
- Fleet: one "leader" kiosk invites "followers" with profiles that decide which settings sync; identity, hardware, brightness, volume and zoom are excluded by default; updates roll out followers first, leader last; "keep followers on this version"; leader export/import for restore (the export contains secrets).
- Updates: checks GitHub 20 seconds after launch then every 12 hours, or a self-hosted folder (`releases.json` plus APKs) for offline homes. No stable or beta channel is described. Install is user-triggered (device, remote admin or Home Assistant button); silent depth depends on device-owner status or a helper. Downgrades are refused; no rollback. Same signing key on every APK so a custom repository can only serve genuine builds.
- Analytics page exists (counts and ranges, not names or addresses, for companion screens and the server).
- Plugins: a Plugin Manager with a community plugin list, "Trust and install", a JavaScript API and an SDK (Apache-2.0 interfaces); a fleet leader can push plugins to followers.

**Companion server "Ground Control" (READ: README, Ground Control page)**
- Optional service you run at home (Docker on CPU or NVIDIA GPU, or a Home Assistant app). "Voice Match": speaker recognition, trimming and voice isolation. "Vision Match": face detection, hand gestures and face recognition from the device camera; motion-triggered frames are sent to it. Off by default; first connection needs approval; its licence is not stated on the page I read. This is the nearest thing to Zoe's voice ID and face ID that I found in a neighbour.

**Accessibility:** no accessibility entries in the eight latest changelog versions; text scaling 75 to 200 percent on the Timers view; no screen reader, large-type mode, or contrast mode found. UNVERIFIED beyond that.

**Generated or dynamic interface for answers:** only overlay result panels for agent answers (administrator token needed) and ten pre-built voice skins. No model-composed layouts.

### A3. Known problems (READ: community thread, 2026-09-09 to 09-14; changelog headlines)
- Sluggish on 1 GB RAM; fine on 2 GB.
- After a voice command it returns to Now Playing rather than the floating player (on the author's fix list).
- Some remotely triggered commands failed (unresolved in the thread).
- The "display over other apps" permission could not be granted on one custom ROM without a debug-bridge command.
- Old-Android TLS errors on Sendspin.
- Echo devices lost wake word after the privacy button (fixed 11-27).
- Users asked to choose which entities are exposed, and for how to reproduce a screen-off-on-motion setup from the older kiosk product; the author declined to merge it with Voice Satellite.
- Face features are convenience only (author's own warning).
- I did not read the GitHub issue list; the count and any security issues are UNVERIFIED.

---

### A4. Nearest neighbours (one paragraph each: what they add that Kiosk Satellite does not)

**Fully Kiosk Browser (READ: product page).** Commercial, closed. One-time 8.90 euro per device (PLUS licence), cloud subscription optional, claims 780,000 licensed installs. Adds a mature MDM layer: Fully Cloud for fleet monitoring and provisioning, a REST and JavaScript API, MQTT, NFC and QR scanning, single-app and video-playlist variants, fast provisioning and settings export, and years of old-device compatibility. Kiosk Satellite's own users cite Fully's "turn the screen off on idle, wake on motion" behaviour as the thing to match. No voice features. Not usable in a public repository (proprietary).

**WallPanel Android (READ: repo).** Apache-2.0, but archived by its owner in May 2025 and read-only. Adds an MQTT/HTTP-controlled, Apache-licensed baseline: camera streaming server (MJPEG), motion, face and QR detection, device sensors (temperature, light, pressure, battery), spoken notifications through Android text to speech sent over MQTT or HTTP, and runs on very old Android (4.4). Nothing for wake word. Dead upstream, so only worth reading, not depending on.

**TouchKio (READ: repo).** MIT, Electron, targets Raspberry Pi and 64-bit Debian with a DSI or HDMI touch screen. This is the only neighbour on the same hardware class as Zoe's panel. Adds MQTT with Home Assistant auto-discovery, screen power and brightness, volume, on-screen keyboard toggle, reboot and shutdown commands, and health monitoring (battery, temperature, CPU, memory, network addresses, pending package upgrades) plus screenshots. Update is by re-running its install script. No voice. Our October lane note already judged it to have no real watchdog.

**Voice Satellite card/integration (READ: repo, by the same author).** AGPL-3.0, about 950 stars. Browser-side wake word in three engines (needs WebGPU for two of them), two wake words with separate pipelines, timers with countdown pills, announce / start_conversation / ask_question actions for automations, continued conversation, ten skins with custom CSS, a media player view and screensaver. Its own README says it is heavy on low-end tablets and that the screen must stay on; Kiosk Satellite exists to fix exactly those two limits. Adds beyond Kiosk Satellite: works in any browser and on iOS, no APK needed. Does not accept pull requests.

**View Assist (READ: repo page, thin).** About 578 stars; open source (licence not read). Adds the "visual feedback for Assist" idea: dashboard views, custom sentences and scripts that show a view per kind of answer, multi-device satellite network, aimed at Android devices and ESPHome satellites. This is the closest idea to "the screen shows something suited to the answer" and the most relevant to the gap list below. It is a Home Assistant blueprint set, not an app.

**Home Assistant Companion app, Android (READ: Assist on Android docs).** Official. Adds on-device microWakeWord with three fixed English phrases ("Hey Nabu", "Hey Jarvis", "Hey Mycroft"), works while locked or backgrounded, remote on/off of detection by an automation (useful to only listen when someone is home), Assist shortcuts and a watch tile. Documented as experimental with notable battery drain, and when several devices hear one phrase only the first keeps its session. It also exposes microphone-muted, screen-interactive, brightness, and media-session sensors. No kiosk, no custom words in the doc I read.

**ViewAssist Companion App, "VACA" (READ: repo).** Apache-2.0, about 550 stars. Adds, for Android 8+: on-device openWakeWord or microWakeWord with custom words, appears as an Assist satellite with announcements and continued conversation, screen wake on wake word, motion, proximity or a bump, motion and face detection with a camera stream, Bluetooth proxy, Sendspin, external mic and speaker choice, entities for last speech-to-text, text-to-speech and intent, and in-app updates (details not given). Compared with Kiosk Satellite it is smaller and permissively licensed; Kiosk Satellite adds the screensaver suite, intercom, fleet, plugin manager and music library.

---

## PART B. Zoe's panel today (READ: files named; nothing else assumed)

Sources: `generative-interface-review-2-zoe-today-2026-12-01.md`; `docs/research/stack-currency-and-field-2026-10-27/lane-P-panel.md` (October device state); `services/zoe-ui/AGENTS.md`; `docs/knowledge/voice-pipeline.md` (grep only, 2,000+ lines); `docs/knowledge/lan-intercom.md` (header and table); constant names in `scripts/setup/zoe_voice_daemon.py`; `docs/IDEAS.md` (grep for panel pins). I did not run the ground-truth script, so "live" is by repo claim.

Facts used:
- Pi 5 with a rotated DSI touch screen, kiosk Chromium on X11, plain HTML and vanilla JS pages served by Zoe. One panel surface only: `dist/touch/home.html` (the "estate", with stages for work, home, ask, memories, weather, music, timer/alarms, lists, calendar, people, rooms, reminders, settings, day, sleep, "checks").
- Voice daemon (`zoe_voice_daemon.py`): names show wake word threshold and confirm count, a wake energy gate (`WAKE_ENERGY_GATE`, built, off by default), VAD endpointing and clean/hesitation tails, speculative turns, streaming speech upload, barge-in (`BARGE_IN_ENABLED`, thresholds) with a duck-then-resume mode (`BARGE_DUCK_ENABLED`, built, "not yet run at the panel" per IDEAS), follow-up listen window and a longer "let's talk" conversation mode (`FOLLOW_UP_*`, `CONV_*`), wake beep and chime, speaker ID (with shadow mode), an announcement poll (`ANNOUNCE_POLL_*`), an ambient capture option, a health port, and an enrolment mode.
- Panel is an AirPlay-2 speaker; idle screensaver ("sleep clock") on a 3-minute inactivity timer, room-presence gated; orb; boot animation design (untracked); voice and face ID enrolled; LAN intercom (`lan-intercom.md`, flag `ZOE_INTERCOM`): announcements to a room or the whole house and ring-first calls work by speech; two-way live audio and drop-in are stated as not built.
- October lane note: deploy by ssh copy; no update channel, no health pushed to Zoe, no rollback; at that time throttle flags were set at 79.6 C with no fan; Chromium writes ~1.3 to 2.4 GB a day to the SD card; household CA absent (`--ignore-certificate-errors`). The note's own fix list ranks "push health to zoe-data" and "pull-based updater with rollback" as items. I have not re-checked whether any shipped since.
- The assistant is Zoe's own brain; Home Assistant and Music Assistant are hidden engines.
- The answer-card gap (from the lane-2 review): answers without a built stage land as text on the Ask stage and drift home after about 10 seconds; no "thinking" detail; no map or chart; composed-card work (#2758) is open and flag-off.

---

## PART C. Compare and recommend

### C1. Capability table

Zoe column key: has / partly / missing, with the evidence. Effort: S small (days), M medium, L large.

| Capability | Kiosk Satellite | Best neighbour | Zoe today | Copy? | Effort | Why |
|---|---|---|---|---|---|---|
| On-device wake word, custom words | vsWakeWord, microWakeWord, openWakeWord, custom folder | VACA (permissive licence) | HAS: openWakeWord custom "hey zoe" on the Pi (lane-P) | no | - | Done. Note: oww verifier model for false triggers is in the October plan |
| Two wake words, two assistants | yes, each with own skin | Voice Satellite | MISSING (one phrase, one brain) | later | M | Zoe has one assistant; only matters for per-person or kids' modes |
| Silent-room wake protection | echo-aware threshold | - | PARTLY: `WAKE_ENERGY_GATE` built, off by default | yes (turn on after replay) | S | Already built; the gate is the work of the replay |
| Barge-in | "talk over answers", needs AEC | KS | HAS: `BARGE_IN_ENABLED`, replay-tested (voice-pipeline.md) | no | - | Zoe is ahead (duck-then-resume built too) |
| Follow-up without wake word | delay + chime | KS | HAS: `FOLLOW_UP_*`, `CONV_*` windows | no | - | Done |
| Music ducking on wake | not found in docs | OHF linux voice assistant (October note) | PARTLY: duck on barge-in only; role-based Pulse ducking is a note, not built | yes | S | Biggest felt audio gap when the panel is also an AirPlay speaker |
| Announcements, multi-room, intercom | direct calls, announce-all, auto-answer, DND | KS | PARTLY: speech announcements and ring-first work; two-way audio and drop-in not built (lan-intercom.md) | later | L | Real value, big build; Opus-over-WebSocket plan already exists |
| Media player role, synced multi-room | Sendspin + AirPlay + DLNA | KS | HAS: AirPlay-2 speaker; Music Assistant hidden | no | - | Sendspin needs Music Assistant's protocol; park |
| Screensaver clock / photos / weather mood | 15 modes, Immich | KS | PARTLY: sleep clock, home face, canvas sun and weather; no photo frame | yes (photo frame) | M | Household-photo frame is the most-wanted idle surface |
| Dim by time and ambient light | adaptive brightness, lux night mode, schedules | KS | PARTLY: brightness via panel agent; no light sensor in October note; no schedule documented | yes | S | Schedule dimming needs no sensor |
| Wake on presence / motion / face | motion, face, proximity, person, per-person | KS (Fully for motion) | PARTLY: presence-gated screensaver; face ID exists; no mmWave | yes | M | Face and presence plumbing exists; wire it to screen wake |
| Dashboard shown / navigate by voice | HA dashboard + view rotation | View Assist | HAS: estate stages + `panel_navigate` | no | - | Zoe is ahead |
| Pop-up cards for answers | overlay result panels, admin token only | View Assist | PARTLY: text on Ask; composed card #2758 flag-off | yes | M | Already in flight; see lane-2 review |
| Timers on screen | full-screen view, pills, shared timers | KS | HAS: timer stage, alarms stage (alarms flag off) | partial: shared timers | S | Alarms flag is the gap, not the design |
| Camera / doorbell pop-up | 12 feeds, opened by automation | KS | UNVERIFIED (doorbell is an allowed unprompted line; no pop-up checked) | later | M | Needs a camera path and an owner rule check |
| Notifications on screen | brighten + card | KS | PARTLY: dot + list in open PR #2723 | yes | S | PR in flight |
| Sensors exposed (battery, light, motion) | ESPHome entities | TouchKio | MISSING (no panel sensors pushed; no light sensor) | yes (as health) | S | Same as health reporting below |
| Health and diagnostics entities | CPU, RAM, update entity, screenshots | TouchKio | MISSING (October note; I did not re-check) | yes | S | Top of the existing October fix list |
| Remote settings page | browser admin, screenshots, logs | KS / Fully | PARTLY: Zoe settings page, DevTools on loopback only | yes (screenshot + logs) | M | A "Check Zoe" page is open as #2743 |
| Update channel / update entity | GitHub check every 12 h, custom repo, install button | Fully Cloud | MISSING (ssh copy) | yes | M | Pull updater with health-gated revert is the October plan |
| Rollback | none (downgrade refused) | none found | MISSING | yes | M | Nobody has it; Zoe can do better |
| Fleet provisioning, profiles | leader/follower sync | Fully Cloud | MISSING (single panel today) | later | L | Matters when a second panel exists |
| Backup / restore of panel config | leader export, config backup | KS | MISSING (config is in repo scripts; device state drifts) | yes | S | "config as code" item in October note |
| Accessibility | text scale on timers only | - | MISSING (no large-type or screen-reader mode found) | yes | M | Not a competitor strength; worth leading |
| Mic mute / privacy indicator | mute switch, status rows; no hardware light | HA Companion mic-muted sensor | PARTLY: spoken mute exists; on-screen mic state is the orb only | yes | S | A plain mic-off badge and a hardware-visible state |
| Child / guest mode | lockdown only | - | HAS: guest kiosk level, PIN, voice-verified session (AGENTS.md) | no | - | Zoe is ahead |
| Speaker / face recognition | optional server (Voice Match, Vision Match) | KS | HAS: both enrolled, on-box | no | - | Zoe is ahead and not a separate service |
| Generated / dynamic answer UI | pre-built overlay + skins | View Assist | PARTLY: catalog, #2758 | later | M | In flight |
| Plugins / extensions | Plugin Manager | KS | no | no | - | Violates "users never run code" |
| Screen content off on sleep, kids' lockdown | Lockdown, blackout | KS | HAS sleep clock; no lockdown (touch off while visible) | later | S | Cleaning mode / toddler lock is cheap |

### C2. The ten things the panel most clearly lacks, by household value

Each: what the person gets, smallest change, builds on.

1. **Health and version reporting, shown plainly ("Check Zoe").** Person: the screen can say "the panel is hot / out of date / voice is down" and an adult can see it. Smallest change: the panel agent posts a minute-by-minute heartbeat (git sha of the page bundle, throttle flags, temperature, free memory, daemon uptime, last wake time, Chromium alive) to zoe-data; show it on the existing Check Zoe page. Builds on: panel agent, `HEALTH_PORT` in the daemon, PR #2743, October lane-P item 4 and section 5. Kiosk Satellite exposes the same set as Home Assistant entities, TouchKio as MQTT sensors.
2. **A safe update path with automatic revert.** Person: updates stop needing an ssh session; a bad update undoes itself. Smallest change: a pull timer on the panel that fetches a signed bundle, flips a `current` link, restarts, and reverts if the heartbeat from item 1 goes missing for two minutes. Builds on item 1 and the October note's updater proposal. Nobody in this comparison offers rollback, so this is a place to lead.
3. **Screen that wakes when you walk up and sleeps when the room is empty.** Person: no tap to wake; a dim, calm clock at night. Smallest change: use the existing room-presence signal and face-in-frame detection to wake the sleep clock, plus a time-of-day dimming schedule (needs no sensor). Builds on: presence gate on the screensaver, face ID, panel agent brightness, `proactive/presence.py`. An LD2410 mmWave module is the cheap hardware option in the October note, owner at the panel.
4. **Music ducking when she is listening or answering.** Person: music dips on wake and returns. Smallest change: tag the AirPlay stream as music and the voice reply as a phone-type stream in PulseAudio so role-based ducking applies, then replay-gate. Builds on: shairport and Pulse already on the panel, `BARGE_DUCK_*` constants for the answer side. Kiosk Satellite does not document this; the OHF Linux voice assistant does, which makes it a case where Zoe can match the stronger neighbour.
5. **The answer view that suits the answer (cards, steps, times).** Person: a how-to or schedule shows as a tidy card instead of a text block that vanishes in ten seconds. Smallest change: land the composed-card work in local mode after replay, add a "show me that again" phrase. Builds on #2758 and the estate voice-text lifecycle. View Assist is the field's proof that this is expected.
6. **Photo frame and weather-mood idle screen.** Person: the wall looks alive at rest. Smallest change: a "photos" mode on the sleep stage drawing from a household photo folder on the box (same-origin, no internet), cross-fading every few seconds, falling back to the clock at night. Builds on the sleep stage and the existing canvas weather. Kiosk Satellite's Immich and Weather Mood are the models; the same-origin rule in `services/zoe-ui/AGENTS.md` fits a local folder, not an Immich link.
7. **Two-way calls and drop-in between panels.** Person: "call the kitchen" connects audio, not just a ring. Smallest change: the push-to-talk first version the Kiosk Satellite page shows is the model: a WebSocket per call, 16 kHz mono, push-to-talk, no echo cancellation needed. Builds on `intercom.py` and its adult-only, quiet-hours rules (all decided by the owner already). It is the largest item here, and the rules are the hard part Zoe already has.
8. **A clear mic-listening state and a mute you can see.** Person: knows when the panel is listening, and can mute without speaking. Smallest change: an always-visible small mic badge (listening, muted) in the orb corner, plus a touch mute that the daemon honours and reports; later, a hardware light. Builds on the orb, `voice:listening` frames, and the daemon health port. Kiosk Satellite shows status rows but no hardware light; the Companion app exposes a mic-muted sensor.
9. **Cleaning and toddler lock.** Person: wipe the screen or let a child tap without changing anything. Smallest change: a "lock the screen for 30 seconds / 5 minutes" spoken or tapped state that ignores touches while keeping the clock visible, with a PIN or voice-verified adult to release. Builds on the kiosk guest level and the PIN pad. Kiosk Satellite's Lockdown Mode with auto-unlock is the model.
10. **Panel config as code, with a backup.** Person: replacing a dead SD card is minutes, not an afternoon. Smallest change: one committed panel manifest (daemon settings, kiosk flags, pinned package list) and a "restore this panel" script; the October note lists the drift (`.bak` files, hand-built venv) that blocks this. Builds on `scripts/setup` and the proposed updater. Kiosk Satellite and Fully both export and import settings.

Next in line: accessibility (large-type and high-contrast mode, since none of these products offers more than timer text scaling); shared timers across panels; alarms flag-on after rehearsal; doorbell camera pop-up (owner already allows the doorbell line).

### C3. What Zoe already does that they do not (do not undersell it)

- Her own brain with memory, not a pass-through to Home Assistant's Assist. The only products here with a "brain" are Home Assistant's own Assist agent or cloud realtime models; Zoe's runs on the box.
- On-box speaker recognition and face recognition, enrolled and used for who-is-asking, with no separate service. Kiosk Satellite needs the optional Ground Control server, says its face features are convenience only, and offers no voice-verified session that opens a person's private view.
- A voice-verified session and a PIN window that raise a shared screen to a member's own level; Kiosk Satellite has a PIN and a lockdown but no per-person content levels.
- Barge-in with a replay-tested speech gate (`voice-pipeline.md`), a duck-and-resume design, speculative turns, and a said-versus-did voice regression harness against a real-voice corpus. The neighbours document no equivalent test method.
- Spoken enrolment and guided physical flows (voice ID, face ID) done by the panel speaking, matching the owner's "voice first" rule.
- Estate stages that are real household data (lists, reminders, calendar, people, memories) editable at the panel with the fridge rule; Kiosk Satellite shows a Home Assistant dashboard instead.
- Local-first and offline posture enforced by tests (no third-party subresources; no CDN). Kiosk Satellite's realtime voice providers are cloud services.
- Intercom with owner-set rules (adults only for drop-in, quiet hours, ring first, guests can't) already enforced server side.
- A panel that is a live AirPlay-2 speaker, plus "Zoe may speak" and "night mind" behaviours the neighbours don't have.

### C4. What could be adopted instead of copied: licence check

For a public repository, reusing source needs a licence that allows redistribution and modification.

| Item | Licence | May Zoe copy or vendor code? | Notes |
|---|---|---|---|
| Kiosk Satellite app and docs | CC BY-NC-ND 4.0 | NO. Do not copy code, text, assets, or skins. "NoDerivatives" forbids sharing any adapted version; "NonCommercial" forbids commercial use. A public repo carrying adapted copies would be a breach even if it is not sold. | Ideas and behaviour descriptions (not expression) are fine to reimplement; keep the report's paraphrase and cite the behaviour only |
| Kiosk Satellite plugin SDK interfaces | Apache-2.0 (per LICENSE) | Technically yes, but they are Android plugin interfaces and useless to a Chromium-on-Pi panel | no value |
| Ground Control server | licence not stated on the page read | UNVERIFIED, do not use | Zoe's own voice and face ID already cover it |
| Voice Satellite card and integration | AGPL-3.0 | Copying code into Zoe would make Zoe's whole combined work subject to AGPL, including a network-use source-offer duty. Vendoring is a legal project, not a free use. | Its three wake-word engines are not it's own work: read the upstream licences (openWakeWord, microWakeWord) separately before any use |
| ViewAssist Companion App (VACA) | Apache-2.0 | Yes, with attribution and the licence file kept. Android code only. | Ideas for on-device wake word packaging; no direct use on a Pi |
| WallPanel Android | Apache-2.0 | Yes in principle; archived, Android | Camera motion and MJPEG ideas only |
| TouchKio | MIT | Yes, with the notice kept. Electron, Linux, Pi | Most relevant adoptable thing: its MQTT sensor and discovery layout for health fields (CPU, memory, temperature, upgrades available, screenshot). Reading it to mirror the field names is cleaner than depending on it; Zoe would not run an Electron shell beside Chromium |
| Fully Kiosk Browser | proprietary, paid per device | No | A commercial Android app; not applicable to a Pi |
| View Assist | open source, licence not read | UNVERIFIED | Only the "view per answer type" idea is wanted, which Zoe is already building |
| Home Assistant Companion app | open source (GPL-style, not read) | UNVERIFIED | Idea only |

Practical answer: nothing from Kiosk Satellite can be adopted. The adoptable pieces are permissively licensed ones on a different platform (TouchKio's health-sensor shape, VACA's wake-word packaging), and even those are references, not drop-ins. Zoe's own panel agent, daemon, and the October plan already hold the code seams for every item in C2.

### C5. What I could not verify

- Kiosk Satellite's exact first-release date (the lead said 2026-07-18; the only evidence is "about four months ago") and the total number of releases.
- The oldest changelog entries and any dated history before 2026.11.31 (the file is truncated by the fetch tool).
- Ground Control's licence, and what data leaves the device to it in practice. The Voice Match page was not read.
- Whether Kiosk Satellite ducks music on wake. The voice doc is silent; the Screen-off section was reported as not covered there.
- The GitHub issue list: open count, security issues, crash reports.
- The Plugin Exception text; the Microphone, Navigation, Permissions, TLS and Analytics docs; the Pi 4 and Echo device pages; the Gestures and Home Launcher pages (listed, not opened).
- Battery and CPU cost on real hardware, beyond the camera doc's "about 10 percent CPU" for motion.
- View Assist's licence and release state; ViewAssist Companion App's latest release and the real behaviour of its in-app update.
- Fully Kiosk's full feature page: the fetch returned only a high-level list.
- Zoe side: I did not run the live ground-truth script, so whether the energy gate, ducking flag, alarms, intercom, the open PRs (#2723, #2743, #2758), or any heartbeat since the October note are on the live box is unknown. I also did not read the full voice-pipeline doc, the daemon's body, or the panel agent code.
- The October lane note's panel numbers (temperature, SD writes) are six weeks old.

Sources read (all fetched 2026-12-01): kiosksatellite.com (home, docs index, voice-satellite, screensavers, esphome, intercom, fleet, kiosk, camera, plugins, updates, timers, ground-control); github.com/jxlarrea/kiosk-satellite (repo, LICENSE, releases, raw CHANGELOG first 100k characters); newreleases.io v0.1.0-beta; community.home-assistant.io feedback thread (first page); github.com/jxlarrea/voice-satellite-card-integration; github.com/dinki/View-Assist; github.com/msp1974/ViewAssist_Companion_App; github.com/leukipp/touchkio; github.com/TheTimeWalker/wallpanel-android; fully-kiosk.com; home-assistant.io Assist on Android; companion.home-assistant.io sensors.
