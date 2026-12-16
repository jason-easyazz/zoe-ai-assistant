---
type: record
title: "Music interfaces and design for older adults (2026-12-17)"
description: "How Music Assistant, Home Assistant music cards, the big speaker and streaming apps, simplified modes and older-adult products handle first screen, start-music, speaker picking, adding a source and empty states; plus published touch guidance for older adults, ending in patterns to adopt, patterns to avoid and numbers to hold the panel to."
tags: [music, panel, accessibility, older-adults, music-assistant, research]
timestamp: 2026-12-17T00:00:00Z
---

# Music interfaces and design for older adults - 2026-12-17

Answers issue #3016 (child of the map #3013). Read-only; no code, no box. Every claim carries a URL. "READ" means the page text reached me; "SEEN" means it only appeared in a search result snippet. Numbers I computed myself are marked **(calc)**. Where a page could not be read (Apple's HIG and Google's Material pages are script-rendered and returned only a title), I did not fill in from memory; the gap is listed in the last section.

## Verdict in six lines

- The research on older adults is consistent on one thing: **targets bigger than platform defaults**. The best-evidenced figure for tap targets is **14 mm square or more, 17.5 mm for swipes**, from a 40-person study aged 65-95. Platform minimums (WCAG 24 CSS px, Android 48 dp) are far below that.
- The products that work for this group do the same three things: **one obvious thing per screen, music already chosen for them (presets, one playlist, curated buttons), and a big stop**.
- Music Assistant's own first-run wizard asks sources before players, runs 7-9 steps, and its library stays empty until a source is added. The empty state is a wizard, not a prompt on the first page.
- Speaker picking is the weak spot everywhere. The best patterns found: a "follows whichever speaker starts" player, "Move Music Here", greyed-out speakers that cannot join, and one-tap saved groups.
- No source gives a hard maximum number of choices per screen for older adults. The panel's limit below is a design decision supported by examples, not a measured threshold.
- Gestures: tap is the safe one; WCAG requires a single-pointer alternative to any path or multi-finger gesture.

## 1. Interface by interface

For each: first screen, fewest steps to music, speaker pick, adding a source, empty state.

### Music Assistant (the web UI Zoe sits on)

- **First screen after install.** "Welcome to Music Assistant" then "Create your account"; run as a Home Assistant app, an admin account is made automatically and you go straight to the wizard. READ https://beta.music-assistant.io/first-run
- **Wizard.** After "How would you primarily like to use Music Assistant?" the answer picks a path. Full path: add sources, add players, connect Home Assistant, listen away from home, AI enrichment, add users, finish (9 steps counting account). Short path ("Connect my music apps to my speakers"): add players, connect music apps, connect Home Assistant, finish. READ same URL. The wizard can be re-run from the bottom of settings; "nothing opens by itself for an administrator added later" (SEEN in search snippet of the same page).
- **Adding a source.** Settings, Music, "Add a music source", which opens a Marketplace filtered to music sources; pick one, configure (name, advanced settings, library import toggles), then sharing (a source added by an admin starts shared with everyone). READ https://www.music-assistant.io/music-providers/
- **Empty state.** "Nothing appears until you add at least one" source, even when Home Assistant already detects media. READ https://www.music-assistant.io/music-providers/ . The same docs describe no empty-state wording for queues or playlists. READ https://www.music-assistant.io/usage/
- **Starting music.** "Meant to be picked up by using it: add a source, add a player, press play." Each player has its own queue; move a queue to another player from the player bar or player list; multi-speaker play lives under Groups. A queue paused more than 30 seconds becomes stopped. READ https://www.music-assistant.io/usage/
- **Adding players.** Settings, Players, Player support, Add player support, which opens the Marketplace; discovery is automatic where the provider supports it ("a speaker you plug in next month turns up on its own"), otherwise an address is typed by hand. READ https://www.music-assistant.io/player-support/ . In the wizard, found players are listed, can be switched off or renamed, and "Add a player provider" opens a list of provider types, not speakers (SEEN, first-run page).
- **Fit for older adults.** Queue drag handles (six-dot icon), a Marketplace, and a "Settings" tree are administrator tools. None of the pages describe target sizes or a simple mode.

### Home Assistant media cards and popular music dashboards

- **Stock media control card.** Entity, name, theme only; it "displays media player entities ... with easy to use controls". READ https://www.home-assistant.io/dashboards/media-control/ (page does not say which controls).
- **Mini Media Player.** Compact card; `hide` options can reduce it to one row; `source` shows an icon or the full source name; `speaker_group` lists speakers and ticking one joins the card's group, unticking removes it; `shortcuts` appear "in a list or as buttons". READ https://raw.githubusercontent.com/kalkih/mini-media-player/master/README.md
- **MA Easy Player** (community card for wall tablets, author states the goal: after trying other cards and getting "lost in the menus", a card "truly easy to use" with big art and big buttons). Now Playing with large art and a dedicated stop button; "Stop all music" on every screen; a player that follows whichever speaker starts playing; "Move Music Here"; tap "Add" next to a speaker while music plays to group it; groups saved as a one-tap selection; speakers that cannot be grouped are greyed out and only syncable ones offered; a display-only mode (art, title, progress, no buttons). READ https://community.home-assistant.io/t/ma-easy-player-a-simple-touch-friendly-music-assistant-card-built-by-a-non-developer/1035997
- **Other cards in circulation** (existence only): Music Assistant Player Card, HOMEii Flow (compact mode, Panel view for kiosks), Mushroom media card, Maxi and Mediocre media players. SEEN in a search; I did not read their docs. Search result list: https://community.home-assistant.io/t/music-assistant-player-card-control-your-players-adjust-transfer-and-join-queues-and-browse-your-media/929266
- **Pattern across HA cards.** Power-user cards expose everything and rely on hiding options in YAML; the one card aimed at non-technical wall use puts speaker joining and "stop all" on the main screen.

### Sonos app

- **First screen.** Scrollable Home: system name, account and settings icons, collections (Recently played, Sonos Favorites, pinned), "Your services", Now Playing bar with volume, output selector and play/pause; navigation Home, System, Search. READ https://www.sonos.com/en-us/guides/sonosapp
- **Pick a speaker.** "Select the arrow next to the play button to open the output selector." Selecting an output in System does not move active content; use the output selector for that. READ same URL. (Two places, two behaviours: the awkward-picker pattern.)
- **Add a source.** From Home, "Your services", "+" at the end of the list, search or filter by Music or Audiobooks; or Account, Content services, "+ Add content service". READ same URL; older steps SEEN at https://faq.sonos.com/musicservices
- **Empty state.** Not described in the guide.

### Spotify (including Car View)

- **Car View (Android, 2019).** Simplified Now Playing: larger track title and artist, "the big control buttons", only skip, play/pause, shuffle and favourite, "gone too is the distracting album artwork"; turns on automatically when the phone connects to the car by Bluetooth, can be dismissed or disabled. READ https://www.engadget.com/2019-01-17-spotify-car-view-drivers-distractions.html
- **Status.** Community staff replies say Car View was discontinued on Android; the replies are undated. SEEN https://community.spotify.com/t5/Android/Car-View-missing/m-p/5300865/highlight/true . Treat the pattern as sound and the product as gone.

### Android Auto and Automotive OS media (the "car mode" with real numbers)

- **Touch target.** "Minimum touch-target size is 76 x 76dp", "based on both the driver's distance from the head unit and the need to accommodate quick taps while driving." READ https://developers.google.com/cars/design/android-auto/design-system/sizing . 76 dp is about 12 mm **(calc: 1 dp = 1/160 inch)**.
- **Contrast and spacing.** Media apps must keep 4.5:1 for text and icons and targets above 76 x 76 dp; video apps 64 dp with 24 dp between targets. SEEN in search of https://docs.partner.android.com/drivingux/automotive-os/design-system/sizing
- **Glance and response.** A driver should read content and understand state within 2 seconds; the system should respond within 0.25 s; show a spinner if loading takes over 2 s; one-handed gestures; robust voice. READ https://docs.partner.android.com/drivingux/foundations/design-principles
- **Step and list limits.** An app may push up to five templates onto the screen stack; list and grid templates cap item counts, but the cap is host-dependent ("different cars can allow for differing numbers"), so there is no fixed list length to quote. READ https://developer.android.com/training/cars/apps/library/glossary-concepts.md.txt ; SEEN https://developer.android.com/training/cars/apps/library/constraints-api
- **Fit.** The closest published numeric model for "touch at arm's length, glance only, few steps". The 76 dp figure is driven by distance, which matches a wall panel.

### Smart displays (Echo Show, Nest Hub)

- **Alexa.** Linking a music service is done in the phone app (More, Settings, Music & Podcasts, Link New Service), not on the display. SEEN https://digprjsurvey.amazon.com/csad/help/node/GHXX4KHZYFN6SF2Y . Voice is the primary way to start music; I did not obtain the Echo Show first screen or any simple mode from a first-party page.
- **Google Nest.** Services are linked in the Google Home app (Settings, Music); one account per service per speaker; a default service is used first; to use another, say "... on [service]"; speakers and groups are targeted by name in the request. READ https://support.google.com/googlehome/answer/7030379?hl=en ; SEEN https://support.google.com/googlehome/answer/7060506 . The page says nothing on what happens when no service is linked.
- **Pattern.** Adding a source is moved off the shared display to a personal phone; the wall device is for playing.

### Products and modes built for older adults

- **Apple Assistive Access (iPhone).** "High-contrast buttons, large text labels, and visual alternatives to text", designed with people with cognitive disabilities; Music is one of the customised apps. SEEN https://www.apple.com/ae/accessibility (via search). Setup is done by a carer: Settings, Accessibility, Assistive Access, Manage Apps, add Music, tap the playlists allowed; "Simplify the Music app by adding just one playlist": Music then opens directly to that playlist's songs. READ https://support.apple.com/guide/assistive-access-iphone/dev73fbaf636/ios . Items shown "in a large grid that emphasizes images and icons" READ https://support.apple.com/guide/assistive-access-iphone/dev50df63992/ios . Empty state not described. Playlists are made outside the mode (SEEN in search).
- **Samsung Easy Mode.** Enlarges screen size and font; the Australian support page says only that. READ https://www.samsung.com/au/support/mobile-devices/using-easy-mode/ . Claims about fewer home-screen items and a bigger music player are third-party (SEEN) and not used.
- **GrandPad.** A "Music" button giving curated, ad-free stations; seven genre buttons named in the vendor blog (Big Band, Show Tunes, American Classics, Country, Classical, Relaxation, Christian). SEEN https://grandpad.net/tablet-features/music and https://grandpad.net/blog/grandpad-radio-streaming (search result). The music page itself returned no layout detail; "big buttons" is not documented in what I could read. A reviewer said Spotify was not available (SEEN, laptopmag.com).
- **Dementia and sight-loss radio (Relish).** Large on/off button, four preset buttons, a volume dial that never reaches zero "so the user always knows it's on". SEEN via https://relish-life.com/blogs/articles/best-dementia-radio ; the RNIB page returned 404. Review-site comparisons say radios needing "press the preset button then scroll" are poor for older users; this is reviewer opinion (SEEN, bestradios.co.uk).
- **Pattern.** Presets are chosen by someone else once; the older user only presses.

## 2. Published guidance: numbers and rules

| topic | finding | source |
|---|---|---|
| tap target, older adults | accuracy fell significantly below 14 mm square; no significant difference above 14 mm; 97% accuracy needs more than 14 mm (tap) and 17.5 mm (swipe); 40 people aged 65-95, mean 76.9, phone-sized screen | READ https://mural.maynoothuniversity.ie/6045/1/PS-Target-Spacing.pdf (Leitao and Silva) |
| swipe target | accuracy significantly lower below 10.5 mm; satisfactory (over 97%) at 17.5 mm and up | same |
| spacing | "did not show significant effects" on accuracy or time, in that study | same |
| platform guides too small | "official guidelines recommend targets between 7 and 9 mm", smaller than a finger (10 to 14 mm) | same |
| large-screen target | 40 mm best for older participants vs 30 mm for younger on a 65-inch wall screen (Jin et al. via a 2024 citation); a 2009 paper cites Jin et al. 2007 as recommending 19.05 mm | SEEN, search results https://unpaywall.org/10.1007%2F978-3-031-76818-7_21 and Springer chapter https://rd.springer.com/chapter/10.1007/978-3-642-02707-9_29 (full text not read) |
| older adults choose well | older adults (60+) picked their own best target size better than younger adults, who underestimated the smallest size they could touch by almost 6 mm (7 older, 12 younger: very small study) | READ https://faculty.washington.edu/wobbrock/pubs/assets-19.06.pdf |
| text size on a touch device | at 22 pt older participants "performed as well as the young"; tested 10, 14, 18, 22 pt; top-positioned buttons helped; 32 older, aged 65-76 | READ https://pmc.ncbi.nlm.nih.gov/articles/PMC7330495 |
| web text size | 16 px (12 pt) minimum; "consider ... 19 pixels or 14 points" for many older users | READ https://odphp.health.gov/hlo/2016/display/section-3-3 |
| older-adult text size | other sources list "12 pt minimum" and "14 pt" | READ https://www.w3.org/WAI/WAI-AGE/additions.html (an editor's draft summarising other authors, not W3C's own position) |
| WCAG target minimum | 24 by 24 CSS px (AA), with spacing exception; the stricter enhanced criterion is 44 by 44 CSS px | READ https://www.w3.org/WAI/WCAG22/Understanding/target-size-minimum.html |
| Android target | at least 48 dp, separated by 8 dp or more | READ https://support.google.com/accessibility/android/answer/7101858 |
| Android Auto target | 76 x 76 dp minimum | READ https://developers.google.com/cars/design/android-auto/design-system/sizing |
| contrast | 4.5:1 normal text; 3:1 large text (18 pt or 14 pt bold); icons 3:1 (non-text criterion, the page only exemplifies it) | READ https://www.w3.org/WAI/WCAG22/Understanding/contrast-minimum.html |
| gestures | everything done by multipoint or path-based gestures must also work with a single pointer; "Not everyone can perform complex and multi-touch gestures" | READ https://www.w3.org/WAI/WCAG22/Understanding/pointer-gestures.html |
| accidental taps | activate on the up-event with an abort path, or provide undo | READ https://www.w3.org/WAI/WCAG22/Understanding/pointer-cancellation.html |
| timeouts | allow turn off, adjust to at least ten times, or warn and give 20 s or more to extend | READ https://www.w3.org/WAI/WCAG22/Understanding/timing-adjustable.html |
| errors and layout | older-user lists recommend clear error messages, simple uncluttered layout | READ https://www.w3.org/WAI/WAI-AGE/additions.html (draft, secondary) |
| time on task | older adults take 30 to 70% longer than younger on tasks (literature review) | READ https://mural.maynoothuniversity.ie/6045/1/PS-Target-Spacing.pdf |
| false touches | "identification errors or false touches" are the most common older-user problem | READ https://pmc.ncbi.nlm.nih.gov/articles/PMC7330495 |
| touch widgets | dropdowns and sliders are harder for people with declining motor skills, especially on touch | SEEN, NN/g report summary https://www.nngroup.com/reports/senior-citizens-on-the-web/ |

Unit conversions **(calc)**: 24 CSS px about 6.4 mm; 44 CSS px about 11.6 mm; 48 dp about 7.6 mm; 76 dp about 12 mm. These assume the standard 96 px per inch and 160 dp per inch references; on the real panel, measure the physical size rather than trust the pixel value.

## 3. (a) Ten patterns to adopt

1. **Open on music, not on a menu.** One screen with the last or a chosen thing ready and a huge play button. Apple's Assistive Access opens Music straight onto one playlist's songs (https://support.apple.com/guide/assistive-access-iphone/dev73fbaf636/ios).
2. **A carer presets what the person sees.** A handful of named buttons set up once by someone else: GrandPad's genre buttons (https://grandpad.net/blog/grandpad-radio-streaming), Relish's four presets (https://relish-life.com/blogs/articles/best-dementia-radio), Assistive Access's allowed playlists.
3. **A stop that is always there and always big.** "Stop all music" on every screen (https://community.home-assistant.io/t/ma-easy-player-a-simple-touch-friendly-music-assistant-card-built-by-a-non-developer/1035997).
4. **Four controls in car-view style: play/pause, skip, favourite, and one more.** Larger title text, no distracting art on the controls screen (https://www.engadget.com/2019-01-17-spotify-car-view-drivers-distractions.html).
5. **The player follows the speaker.** Show whatever is playing, wherever it started, rather than making the person find the speaker first (MA Easy Player, same link).
6. **"Move music here" instead of a speaker list.** The panel knows its own room, so one button transfers playback to it (same link).
7. **Only offer what works.** Grey out speakers that cannot group, and offer only those that can; save a group as one tap (same link).
8. **Add sources off the wall.** Smart displays link services on the phone (https://support.google.com/googlehome/answer/7030379?hl=en); the panel shows a plain-words prompt and a code or QR path rather than a Marketplace.
9. **Check first run before it matters.** Music Assistant leaves the library empty until a source exists (https://www.music-assistant.io/music-providers/); the panel's first music page should itself say "Nothing to play yet" with the next step, because the product will not.
10. **Activate on release, with a way out.** Tap-and-lift-elsewhere cancels; every action has undo (https://www.w3.org/WAI/WCAG22/Understanding/pointer-cancellation.html). Respond within 0.25 s and show a spinner after 2 s (https://docs.partner.android.com/drivingux/foundations/design-principles).

## 4. (b) Patterns to avoid

1. **Two places that look like the same picker but behave differently** (Sonos: output selector moves playback, System selection does not). https://www.sonos.com/en-us/guides/sonosapp
2. **Marketplace-style source adding on the shared screen** (Music Assistant: Marketplace, advanced settings, sharing). https://www.music-assistant.io/music-providers/
3. **A 7 to 9 step wizard for the first run** and one that offers a fork ("how would you primarily like to use it?") before anything works. https://beta.music-assistant.io/first-run
4. **Drag handles, sliders and dropdowns as the main control.** Queue reordering by six-dot drag (https://www.music-assistant.io/usage/); NN/g notes dropdowns and sliders are harder on touch (https://www.nngroup.com/reports/senior-citizens-on-the-web/).
5. **Path-based or multi-finger gestures as the only way** (swipe-only skip, pinch). https://www.w3.org/WAI/WCAG22/Understanding/pointer-gestures.html
6. **Press-and-scroll preset schemes** (a single preset button then scroll); review-level evidence only. https://bestradios.co.uk/?p=4350
7. **Platform-default target sizes** (7 to 9 mm; 24 CSS px). https://mural.maynoothuniversity.ie/6045/1/PS-Target-Spacing.pdf
8. **Timeouts that undo the person's choice** (MA turns a queue stopped after 30 s paused; any panel idle-reset must not drop the music screen state without warning). https://www.music-assistant.io/usage/ and https://www.w3.org/WAI/WCAG22/Understanding/timing-adjustable.html
9. **Error text addressed to an administrator** ("connection error, try again" with no cause) -- the Sonos room-selection complaint is a user report only (SEEN https://en.community.sonos.com/controllers-music-services-229131/selecting-rooms-in-the-app-6903653); the rule behind it is the draft guidance on clear error messages (https://www.w3.org/WAI/WAI-AGE/additions.html).
10. **Letting the empty state be a blank list.** Most pages read do not describe their empty state at all (Sonos, Apple, Google), which is itself the finding.

## 5. (c) Numbers to hold the panel to

| limit | value | why this value | source |
|---|---|---|---|
| minimum target size, any control | **14 mm square** | accuracy drops below it for 65-95 year olds | https://mural.maynoothuniversity.ie/6045/1/PS-Target-Spacing.pdf |
| primary targets (play/pause, stop, preset buttons, "Move here") | **17.5 mm or more, and as large as the screen allows** | 97% accuracy for swipes; a wall screen at arm's length argues larger; Jin et al. report 19.05 mm and a 40 mm figure for a 65-inch wall screen | same; Springer chapter above (secondary) |
| gap between targets | **at least 8 dp (about 1.3 mm) as a floor; design for 4 mm or more** | Google's 8 dp floor; the older-adult study found spacing made no significant difference, so the floor is not research-backed for this group | https://support.google.com/accessibility/android/answer/7101858 ; Leitao and Silva |
| minimum text size | **22 pt for labels on controls; no text under 18 pt** | 22 pt let older adults match young performance; 14 pt is the older-adult web floor | https://pmc.ncbi.nlm.nih.gov/articles/PMC7330495 ; https://odphp.health.gov/hlo/2016/display/section-3-3 |
| contrast | **4.5:1 text, 3:1 large text and icons** | WCAG AA | https://www.w3.org/WAI/WCAG22/Understanding/contrast-minimum.html |
| maximum choices per screen | **6 or fewer; 4 on the first music screen** | design decision: examples are one playlist (Assistive Access), four presets (Relish), seven genre buttons (GrandPad). No source states a measured maximum; Android's list cap is host-set | sources above; https://developer.android.com/training/cars/apps/library/constraints-api |
| maximum taps from the first panel screen to music playing | **1 tap with a preset; 2 taps from scratch** | design decision: Assistive Access with one playlist is open-then-play; Android Auto allows 5 templates on its stack as an outer bound | https://support.apple.com/guide/assistive-access-iphone/dev73fbaf636/ios ; https://developer.android.com/training/cars/apps/library/glossary-concepts.md.txt |
| response time | **under 0.25 s feedback; spinner after 2 s** | automotive glance rules | https://docs.partner.android.com/drivingux/foundations/design-principles |
| gestures | **tap only for anything essential; no drag, pinch or long-press as the only route** | WCAG single-pointer rule | https://www.w3.org/WAI/WCAG22/Understanding/pointer-gestures.html |
| timeouts | **warn, and give 20 s or more to extend, or none** | WCAG 2.2.1 | https://www.w3.org/WAI/WCAG22/Understanding/timing-adjustable.html |
| activation | **on release, with abort or undo** | WCAG 2.5.2 | https://www.w3.org/WAI/WCAG22/Understanding/pointer-cancellation.html |

## 6. Weakly sourced, or not found

- **No hard "maximum choices per screen" or "maximum taps" number for older adults was found in anything read.** The panel limits for those two rows are design choices backed by product examples. Android's list cap is set per car by the host, so the often-quoted "6 items" could not be confirmed and is not used as a source.
- **Apple HIG and Material Design 3 pages** returned only titles (script-rendered); 44 pt and 48 dp are not cited from Apple; the 48 dp figure comes from Google's accessibility help instead.
- **Jin, Plocher and Kiff (2007)** paywalled; 19.05 mm and 40 mm are second-hand citations, treat as indicative.
- **Franz et al. (2019)** is a poster with 7 older participants; small.
- **Yeh (2020)** tested a blood-pressure-monitor screen with font size and button position, not button size or music.
- **Echo Show first screen, Nest Hub touch controls, and Alexa or Google simple modes** were not obtained from first-party pages. Samsung Easy Mode detail is thin. GrandPad's layout and "big buttons" are not documented in readable pages.
- **Spotify Car View** discontinuation rests on undated staff replies in a community forum.
- **Relish radio** details are from a retailer page (RNIB page 404).
- **NIA/NLM "Making Your Web Site Senior Friendly"** original checklist wording not read; text-size figures come from health.gov and the W3C WAI draft summary instead.
- **WCAG 1.4.11 threshold** (3:1 for icons) is shown on the page only by example; its value is not read directly.
- **Music Assistant UI target sizes, empty-state wording** in the UI itself were not observed (docs only). A screen check of the live product, not done here, would settle that.
