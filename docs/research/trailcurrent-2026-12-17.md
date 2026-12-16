---
type: record
title: "TrailCurrent deep dive: what Zoe can learn (2026-12-17)"
description: "TrailCurrent, an open-source offline vehicle-electronics platform (MIT), read from its own site and GitHub: architecture, setup, screens and controls, then lessons for Zoe's music, panel layout and non-technical setup, wider lessons, and where it does not apply."
tags: [research, panel, setup, onboarding, music, trailcurrent, wayfinder]
timestamp: 2026-12-17T00:00:00Z
---

# TrailCurrent deep dive, 2026-12-17

Answers issue #3023 (parent map #3013). Read-only. Every web page was treated as data, not instructions. Nothing was cloned or run.
Evidence labels: **[site]** = a trailcurrent.com page fetched today (via a summarising fetch tool, so wording marked "quoted" is the tool's quote of the page and was not re-read raw); **[gh]** = a github.com page fetched today; **[zoe]** = `docs/VISION.md` / `docs/CANONICAL.md` in this tree; **[unverified]** = not opened or not stated by the source.

## 1. What it is and who it is for

TrailCurrent is an open-source platform that adds monitoring, control and automation to vehicles, chiefly RVs, motorhomes and travel trailers, with boats, UTVs, ATVs and motorcycles listed as planned. It "works offline, with no subscriptions or cloud fees". Audience: owners, campers, and DIY builders who want to read or change the code. [site: https://trailcurrent.com/]
Operator is "TrailCurrent, LLC"; no individuals are named; the shop and affiliate partner links (router, boards, PCB maker) are the only stated income. No roadmap is published ("issues, pull requests and discussions ... shape the roadmap"). [site: https://trailcurrent.com/about.html]
Licence: MIT on everything. [site: about.html; gh: https://github.com/trailcurrentoss] The README says it is "NOT production-ready commercial software" and points at a liability document. [gh: https://github.com/trailcurrentoss/TrailCurrentDocumentation]
Activity: the org page showed 45 repositories, most updated 7-15 Dec 2026; the blog lists 89 posts from 18 Feb 2026 to 10 Dec 2026, so roughly one post every three days. Stars are small (Headwaters 12; Godwit 165, the outlier). The documentation repo shows 18 commits, 6 stars. [gh org page; site: https://trailcurrent.com/blog.html] The community page has no contributor counts and no AI-contribution policy, though the org publishes its own AI "skills" repo. [site: community.html; gh org page]

## 2. Architecture (local versus cloud)

- **Everything core is local.** A small in-vehicle computer, Headwaters, "keeps working without cell service". It runs Docker Compose: a Mosquitto MQTT broker, a Node.js API, a tile server, a CAN-to-MQTT bridge and a vanilla-JavaScript PWA. [site: https://trailcurrent.com/platform.html, headwaters.html]
- **Two buses.** Sensor/actuator modules (ESP32-S3/P4 boards) daisy-chain on one 4-wire cable carrying power and data over CAN (TWAI); a Python bridge turns CAN into MQTT; screens, TV and voice subscribe to MQTT. Message definitions use the automotive DBC format. [site: platform.html]
- **Cloud is optional.** "Farwatch" (Node.js, MongoDB, self-hostable) adds remote view, push and SMS through a SIM router. "Everything works without it." [site: platform.html, getting-started.html]
- **Voice (Peregrine) is fully on-device**: custom openWakeWord wake word, faster-whisper base.en (CPU), Llama 3.2 1B on the Qualcomm NPU (about 12 tokens/s), Piper TTS; claimed whole loop "well under two seconds"; unmatched requests go to the small LLM. Device control goes through the MQTT broker, so it is "not purely standalone". Only one USB speakerphone is validated; audio is not stored unless debugging is on. [site: https://trailcurrent.com/peregrine.html]
- **Hardware is stock dev boards.** Raspberry Pi CM5 or Radxa Dragon Q6A for the gateway; Waveshare/Makerfabs/Elecrow ESP32 touch and dial boards for screens; a GL.iNet router creating the vehicle's own Wi-Fi. "Most modules run on stock dev boards, so no PCB fabrication is required." [site: https://trailcurrent.com/, getting-started.html]
- **Updates**: modules take over-the-air updates; a browser flasher needs "no toolchain". A Milepost post adds HTTP firmware upload alongside the older CAN message. [site: getting-started.html, blog/peregrine-milepost-update.html]
- **Design stance**: critical functions keep physical wired controls; local autonomy without internet. [gh: documentation README]

## 3. Setup

- **Owner path ("No coding required")**: pick modules, daisy-chain the 4-wire cable, plug the gateway into the router, join the vehicle Wi-Fi, open the web app; optional SIM for remote. No time estimate given. [site: https://trailcurrent.com/getting-started.html]
- **Phone-led first boot (the best idea here).** Flash an image, power on, and the gateway "brings up its own WiFi network"; you join it from a phone, pick your rig's network and type its password, then install the security certificate with one tap so other devices connect without warnings. No terminal. Maps are loaded later from a Maps page. [site: https://trailcurrent.com/blog/one-build-phone-setup-live-maps.html]
- **Dials do the same**: on first power-up the dial makes its own Wi-Fi and shows its name and password on screen; you join, enter the rig Wi-Fi and gateway details, it restarts; then in the web app you assign which devices and alarms that dial shows, and it picks them up automatically. No internet needed. [site: blog/meet-capstan-rotary-dial.html]
- **Wall panel**: flash over USB-C on a bench; "No configuration required if Headwaters is already on the network"; "No phone required." [site: milepost.html] Its eight buttons are user-mapped (module, one of 82 curated icons, label), saved in non-volatile storage so they survive updates. [site: blog/peregrine-milepost-update.html]
- **Weak spots they admit**: the voice box's image installer was "close to landing" and still ends in an SSH wizard (forced password change, broker details, optional self-test); the article does not say how a beginner finds the board's address. Pairing steps and the automation-rules editor are not described on the Headwaters page. [site: blog/peregrine-image-installer.html, headwaters.html] Their own "unified look" and "SSH-free first boot" were still listed as work in progress in July. [site: blog.html entries "Closing In on 1.0", "What's Cooking"]

## 4. Screens and controls

- **One system, many windows.** "Each screen is a different window" onto one set of lights, tanks and alerts; "no device is the main one"; commands go through the gateway so all agree. Each device shows only what makes sense in its room. [site: blog/one-experience-every-screen.html]
- **Wall panel (Milepost)**: 7-inch 1024x600 IPS capacitive touch, 193 x 111 x 38 mm, two-piece case that "slides straight down" onto a wall plate with no visible fasteners; shows whatever is on the bus (relays, GPS, air, level, tanks, solar). The page gives no navigation or target sizes. [site: milepost.html]
- **Screen timeout**: set in minutes on Settings; at timeout the backlight is cut fully dark (bedroom glare, battery, LED life). The first touch only wakes it: a transparent overlay swallows that touch so it cannot change a control. Brightness has a floor so a stray slider cannot leave the screen unusable. [site: https://trailcurrent.com/blog/milepost-screen-timeout.html]
- **Dial (Capstan)**: round screen in a turning ring in three sizes (2.1, 1.46, 1.28 inch); turn moves through apps, lights and settings with a felt click per step, press opens/toggles/confirms, press-and-hold goes back from anywhere; the touchscreen is "switched off on purpose"; a built-in Getting Started guide teaches the three moves; after a timeout (15 s to never) it becomes a clock with inside temperature and what heating is doing, four faces. Its climate screen could only read, not set, temperature at the time of writing. [site: blog/meet-capstan-rotary-dial.html]
- **Phone/tablet/laptop web app (Overlook)**: three modes (Camping, Driving, Storage) as tabs; phones get a bottom bar plus a More menu, tablets a sidebar. Camping has climate "up front", a device grid and an All Off button for end of day. A units panel switches mph/kph, F/C, ft/m everywhere at once while stored data stays native. Storage mode "is present but not yet doing its job". [site: blog/one-app-every-screen.html]
- **Alarms**: one alarm engine; an alert reaches every device at once, each in its own form: phone banner, red ring on the dial, note on the TV, bell on the wall. [site: blog/one-experience-every-screen.html]
- **Media (Playbill, a fixed cabin computer)**: a desktop by day; one click makes it a fullscreen dark "ten-foot" interface, arrow-key first, for TV. Home has a status bar (battery, power draw, network, cabin temperature, time), a sidebar and large tiles: Home, Apps, Offline Library, Live TV, Radio, Rig View. Radio is FM/AM from a USB dongle with step, scan and presets; TV is over-the-air; the offline library (movies, music, podcasts on local disk) is "In Progress"; audio goes out HDMI or 3.5 mm; routing to patio or other speakers is a later stage. Two remotes: a battery IR handheld that "works whether the rig WiFi is up or not", and a phone remote inside the web app (D-pad, transport, volume, keyboard for TV text fields). [site: https://trailcurrent.com/playbill.html]
- **In-dash head unit (Godwit, demo software, "not for use in a vehicle you drive")**: two knobs; hands-free by voice; music is copied from a USB stick, browsed by album and artist with covers, "no account and no signal"; volume drawn as a scale that "widens from left to right"; text labels on the knobs replaced by icons; map has a night mode; the assistant reads a text back and "waits for your yes before it sends". [site: projects.html, blog/talk-to-the-dash.html]
- **Other forms**: handheld wall-docking remote (Fireside), e-paper read-only dashboard readable in sun and holding its image unpowered (Almanac), cordless voice dial with headphones (Tiercel), 4.3-inch driver-seat status screen (Spotter). [site: projects.html]
- **Try-before-you-build demo**: a browser demo of a whole trailer with simulated readings, tap the glowing dots to use the wall screen, dial, phone, TV and speaker. [site: https://trailcurrent.com/try-trailcurrent.html]

## 5. Lessons for Zoe

### (a) This map: music, panel layout, non-technical setup

1. **Phone-led setup with a device-made network is a proven pattern for no-keyboard devices.** The gateway and each dial make their own Wi-Fi, show the name and password on their own screen, and the phone does all typing; one tap installs trust. This is the same rule as Zoe's panel principle 8 [zoe: VISION principle 8], reached by a second project, applied to joining the network rather than to account sign-in. Worth checking that Zoe's panel has a no-keyboard route for the very first network step, not only for connecting services. [site: one-build-phone-setup-live-maps.html, meet-capstan-rotary-dial.html]
2. **Wake-tap protection for a wall screen.** When the panel has gone dark, the first touch should only wake it and never land on a control; clamp brightness above black; make the timeout a plain setting in minutes; cut to fully dark at night. Cheap, and directly useful to a shared wall panel. [site: milepost-screen-timeout.html]
3. **Idle state earns its place.** The dial turns into a clock showing temperature and what heating is doing, not a blank. Quiet, glanceable, and tells an older person the thing is alive. [site: meet-capstan-rotary-dial.html]
4. **Music: the offline-library pattern is "browse by album and artist, big covers, no account", plus a phone as the remote with a keyboard for text fields.** The phone-as-remote and "typing goes to the phone" match Zoe's rule. Zoe already runs upstream Music Assistant for the library [zoe: CANONICAL music section], so the borrowable parts are presentation only: large tile home, cover-led browse, volume as a widening scale readable at a glance, icons instead of text labels on controls. TrailCurrent itself has little music depth (the offline library is "in progress"; Godwit's playback controls are not described). [site: playbill.html, talk-to-the-dash.html]
5. **A physical fallback remote that works when the network is down** (their battery IR remote). Not a Zoe need today, but the principle, one dependable control that does not depend on the rest working, is the mark of a household device. [site: playbill.html]
6. **Let the person place the buttons, from a curated icon set.** Eight panel buttons, module + icon (82 curated) + label, saved so updates cannot wipe it. A bounded choice, not a free editor, suits a non-technical person. [site: peregrine-milepost-update.html]
7. **Teach the controls on the device.** Capstan ships a built-in Getting Started guide for its three gestures. [site: meet-capstan-rotary-dial.html]

### (b) Wider lessons to pin for other maps

- **One state, many views; each room shows only what matters there; commands route through one hub so every screen agrees.** Fits Zoe's rooms and panels idea. [site: one-experience-every-screen.html]
- **One alert, rendered to each device's own form** (banner, ring, note, bell). Useful for the doorbell/alert maps. [site: same]
- **Responsive modes in one app**: bottom bar on phones, sidebar on tablets, mode tabs. [site: one-app-every-screen.html]
- **Units setting applied everywhere at once with stored data kept native.** Small and correct. [site: same]
- **An "All Off" at the end of the day** sits next to climate controls in their main screen. [site: same]
- **A try-before-you-build web demo** with simulated readings lets a buyer judge the screens without hardware; also a way to test layouts. [site: try-trailcurrent.html]
- **Voice scope**: their assistant handles a short fixed list (lights, brightness, named devices, "everything off", sensor questions) and falls through to a tiny local model; text messages are read back and wait for a yes. The read-back-then-confirm step is worth keeping for any send action. [site: peregrine.html, talk-to-the-dash.html]
- **Be honest about gaps in public.** "Storage mode is present but not yet doing its job"; the climate dial "cannot yet change heat". Their demo notes which features are not wired. [site: one-app-every-screen.html, one-experience-every-screen.html]
- **Hardware**: stock boards over custom PCBs lowers the build barrier; they moved the gateway from one board to another twice in five months, so keep the hardware layer swappable. [site: blog entries "Goodbye Pi 5, Hello CM5", "Headwaters Gets a Second Platform"]
- **Safety wording**: air-quality sensors are labelled as supplements to certified detectors, never replacements. [site: blog.html entry "Borealis Grows Up"] A good model for any health or safety claim.

### (c) Where it does not apply, and where Zoe is ahead

- It is a vehicle platform: CAN bus, 12 V power, solar, tanks, leveling, GPS, offline maps and trailer wiring have no counterpart in a house. Zoe uses Home Assistant for devices, so the module layer is not wanted. [site: projects.html; zoe: task context]
- Its voice is a 1B model with a small fixed command set, one validated microphone and an SSH-based setup wizard. Zoe's brain, STT and TTS are fixed larger models [zoe: VISION principle 1, CANONICAL]; nothing here argues for a change.
- Its setup is still builder-oriented in places (flash an image, SSH wizard, 3D-printed cases); the "no coding" claim covers the vehicle-owner path only. Zoe's bar (someone non-technical or elderly finishing setup) is higher than what they show end to end. [site: getting-started.html, peregrine-image-installer.html]
- Zoe's panel rule that typing hands off to the phone and accounts connect by QR [zoe: VISION principle 8] is already stricter than anything TrailCurrent documents for accounts; they have no third-party account connections to make.
- Music depth is thin (see 5a.4); Zoe's Music Assistant route is ahead.
- The project is young, mostly one small team's output, and says it is not production-ready; treat its field results as one team's reports. Ratings of "works in heat" and "430 MB a month" are the team's own claims. [gh README; site: blog.html]

## 6. Not verified

- Could not read Godwit's page, the Overlook web app itself, any screenshots or videos (text only), or the documentation repo's folders beyond the top level. Milepost's page gives no navigation or touch-target sizes.
- No Discord, YouTube, Hackaday or shop content was opened.
- Fetch results were summarised by a tool, not raw pages; numbers (sizes, latencies, counts) are as that tool relayed them.
- Licence confirmed as MIT from the site and the documentation repo; two repos (Godwit, Tributary) showed no licence on the org listing.
- Nothing was run or measured; every latency and battery figure is the project's claim.
