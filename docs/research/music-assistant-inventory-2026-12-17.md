---
type: record
title: "Music Assistant inventory: what it can do at 2.10.16, and what Zoe uses (2026-12-17)"
description: "Two-column inventory for ticket 3015: Music Assistant 2.10.16 capabilities from its own source and docs, against what Zoe uses, wraps, duplicates or ignores. Radio, source-adding paths, announcements, the API and the setup UI."
tags: [music, music-assistant, research, inventory]
timestamp: 2026-12-17T00:00:00Z
---

# Music Assistant inventory (ticket 3015, parent map 3013)

Read-only. Nothing was run against the live Music Assistant (MA), Home Assistant or the box; the live API was not called. MA was inspected from a shallow clone of the tag in a scratch directory, plus its public docs site. Zoe's side is read from `origin/main` at `eb5f69826`.

## Version and how to read the sources

- Zoe pins `ghcr.io/music-assistant/server@sha256:438e425a...` = **2.10.16** (`docker-compose.modules.yml:59,78`; moved live 2026-12-14).
- Primary sources, tag **2.10.16** (commit `6a730449`, 2026-12-10), listed by repo path: [server tag 2.10.16](https://github.com/music-assistant/server/tree/2.10.16), [release 2.10.16](https://github.com/music-assistant/server/releases/tag/2.10.16) (only an orjson security fix over 2.10.15), the [models repo](https://github.com/music-assistant/models) (enums; read at its Dec 15 head, which is newer than the 1.1.205 the 2.10.16 tag pins) and the [frontend repo](https://github.com/music-assistant/frontend) (read at its Dec 16 head, not a release tag).
- **The docs site is not versioned and already describes 2.11** (the MCP page says "From Music Assistant 2.11, the plugin comes from the community catalog"). So: where the tag's source and the docs differ, the source wins; docs are cited for setup steps, and each is marked "docs".
- Legend for Zoe: **uses** (calls MA directly as intended), **wraps** (Zoe adds a layer/policy on top), **duplicates** (Zoe's own code does what MA does), **ignores**.

## 1. Music sources (providers)

At 2.10.16 there are 59 `music` providers in `music_assistant/providers/*/manifest.json` (57 real ones plus demo/test), and the type split in the table below is read from the manifests ([providers dir](https://github.com/music-assistant/server/tree/2.10.16/music_assistant/providers)). Docs list: [music-providers](https://www.music-assistant.io/music-providers/).

How each class is added (all go through the same MA mechanism: `config/providers/setup` starts a **setup flow**, then `config/flows/submit` per step; `controllers/config`, [`models/setup_flow.py`](https://github.com/music-assistant/server/blob/2.10.16/music_assistant/models/setup_flow.py)):

| class | provider (domain) | how it is added | user does | source |
|---|---|---|---|---|
| Streaming-video-site music | `ytmusic` (stage beta) | form: account id + **login cookie** + PO-token server URL; Premium required | copy a cookie from a signed-in private browser window; run a PO-token generator | [ytmusic/setup_flow.py](https://github.com/music-assistant/server/blob/2.10.16/music_assistant/providers/ytmusic/setup_flow.py), docs [youtube-music](https://www.music-assistant.io/music-providers/youtube-music/) |
| | `nicovideo` | **nothing** for search and playback; optional `user_session` cookie unlocks mylists, recommendations | none, or paste one cookie | [nicovideo/setup_flow.py](https://github.com/music-assistant/server/blob/2.10.16/music_assistant/providers/nicovideo/setup_flow.py), docs [niconico](https://www.music-assistant.io/music-providers/niconico/) |
| | | plain YouTube (video side) | **no provider exists**; only YouTube Music | n/a | absent from the providers dir and the [docs list](https://www.music-assistant.io/music-providers/) |
| | `soundcloud` | form: client id + `oauth_token` + refresh-token cookies | copy three values from browser tools | docs [soundcloud](https://www.music-assistant.io/music-providers/soundcloud/) |
| Big streaming, **browser/OAuth sign-in** | `spotify` (Premium; playback needs a second approval, "Soloist" or librespot), `tidal` (device code approved at `link.tidal.com`, polled), `apple_music` (pop-up sign-in; manual `media-user-token` cookie fallback; token lasts 180 days) | MA shows a link/code; user approves in a browser | sign in once | [spotify/setup_flow.py](https://github.com/music-assistant/server/blob/2.10.16/music_assistant/providers/spotify/setup_flow.py), [tidal/setup_flow.py](https://github.com/music-assistant/server/blob/2.10.16/music_assistant/providers/tidal/setup_flow.py), docs [spotify](https://www.music-assistant.io/music-providers/spotify/), [tidal](https://www.music-assistant.io/music-providers/tidal/), [apple-music](https://www.music-assistant.io/music-providers/apple-music/) |
| Big streaming, **password form** | `qobuz` (paid); `deezer`, `pandora`, `ibroadcast`, `siriusxm`, `nugs` auth method not checked | typed username and password (qobuz) | type it | docs [qobuz](https://www.music-assistant.io/music-providers/qobuz/) |
| **Nothing needed** | `builtin` (always on, cannot be removed), `radiobrowser`, `tunein` (login "None"), `somafm`, `radioparadise`, `nts`, `ambient_sounds`, `rain_mood`, `internet_archive`, `podcast_index`, `itunes_podcasts` | Save, or toggle | nothing | docs [radio-browser](https://www.music-assistant.io/music-providers/radio-browser/), [tunein](https://www.music-assistant.io/music-providers/tunein/), [builtin](https://www.music-assistant.io/music-providers/builtin/) |
| Local files | `filesystem_local`, `filesystem_smb`, `filesystem_nfs`, `webdav`, plus beta Google Drive / OneDrive (OAuth) | pick a folder that is a mounted storage location (Docker: a mapped volume); one source per content type (music, audiobooks, podcasts) | map a volume; for SMB/WebDAV a password | docs [local-files](https://www.music-assistant.io/music-providers/local-files/) |
| Self-hosted servers | `plex`, `jellyfin` (unmaintained), `emby`, `opensubsonic`, `audiobookshelf` | URL plus credentials | type it | providers dir |
| National radio and podcast apps | `bbc_sounds`, `abc_radio_network`, `ard_audiothek`, `orf_radiothek`, `sverigesradio`, `nts`, `podcastfeed`, `gpodder`... | mostly none or a form | | providers dir |

The tunein docs page says a username is entered in General Settings and the login method is "None"; it does not say whether the username is optional (docs [tunein](https://www.music-assistant.io/music-providers/tunein/)). Treat TuneIn as no-login with an optional account import until tried.

**Easiest paths to add**, in order: (1) Radio Browser, TuneIn, SoMa-type radios, `builtin` (nothing to type); (2) Tidal/Spotify/Deezer/Apple Music (one browser approval, QR-friendly); (3) local files (one volume mapping); (4) Nico Nico (works with no login); (5) YouTube Music is the hardest (Premium plus a pasted cookie plus a PO-token sidecar, and cookies expire; the repo's own runbook already records the re-auth risk, `docs/knowledge/music-ytdlp-js-runtime.md`).

### Zoe, providers

| capability | Zoe | where |
|---|---|---|
| Drive the setup flow over the API (`config/providers/setup`, `reconfigure`, `flows/submit`, `flows/abort`) | **wraps** (own form/QR front end, picks the 2.10 flow API by the version MA reports) | `music_service.py:1690-1813` |
| OAuth sign-in for streaming | **wraps**: opens its own MA websocket and watches `setup_flow_updated` events for the flow | `music_oauth.py:95-250` |
| Provider catalogue shown to the user | **duplicates**: a hard-coded 7-entry list (Spotify, YouTube Music, Tidal, Qobuz, Deezer, Radio Browser, TuneIn) with a hand-labelled auth class | `music_service.py:1547-1555` |
| Second hard-coded list of "known providers" | **duplicates**; carries `subsonic`, but MA's domain at 2.10.16 is `opensubsonic`; has no Nico Nico, SoundCloud, local files, SomaFM, builtin | `routers/music.py:335-344` |
| Provider list/health (`config/providers`, `providers`) | **uses** | `music_service.py:1089-1122,1571-1606` |
| Local files, Plex/Jellyfin/Emby/Subsonic, Nico Nico, SoundCloud, podcasts, audiobooks, other radios | **ignores** (no setup entry, no UI, no voice path) | n/a |

## 2. Radio, and how "play the radio" maps

What MA has:
- Radio is a first-class media type with its own library (`music/radios/library_items`, `radio_versions`, `radio_tracks`, import/export; [media/radio.py:66-80](https://github.com/music-assistant/server/blob/2.10.16/music_assistant/controllers/music/media/radio.py)) and its own UI route `/radios` ([frontend router.ts:508](https://github.com/music-assistant/frontend/blob/main/src/plugins/router.ts)).
- Radio Browser: browse by country, tag or popularity; search; **does not add stations to the Radio tab by default; a station is in the library only after "add to library"**; browse stops at 1000 per category (docs [radio-browser](https://www.music-assistant.io/music-providers/radio-browser/)). Its `search()` answers only for the radio media type ([radiobrowser/__init__.py](https://github.com/music-assistant/server/blob/2.10.16/music_assistant/providers/radiobrowser/__init__.py)).
- TuneIn imports the account's stations into the library; builtin adds any stream URL ("Add item from URL", incl. a household's own Icecast) (docs [builtin](https://www.music-assistant.io/music-providers/builtin/)).
- A station can be a **favourite** (`music/favorites/add_item`; `FAVORITE_RADIOS_EDIT` in the models enum) and can be put in a **playlist** (`PLAYLIST_CREATE_RADIOS`). Favourites are per user (docs [usage#favorites](https://www.music-assistant.io/usage/#favorites-and-dislikes)).
- A different thing also called "radio": **Endless Mix / "radio mode"**: a station of similar tracks seeded from a track or artist. At 2.10.16 `radio_mode` on `player_queues/play_media` is marked **Deprecated**: it is translated into a `radio_playlist://playlist/<seed-uri>` dynamic playlist; the docstring says to enqueue that URI directly ([player_queues/controller.py:496-515](https://github.com/music-assistant/server/blob/2.10.16/music_assistant/controllers/player_queues/controller.py), [radio_playlist/__init__.py:58-64](https://github.com/music-assistant/server/blob/2.10.16/music_assistant/providers/radio_playlist/__init__.py)). Needs a provider with similar-tracks (`ProviderFeature.SIMILAR_TRACKS`).

How "play the radio" can map (options, nothing built): a named favourite station (`music/radios/library_items` with `favorite=true`, then `play_media` of its `uri`); a provider search restricted to `media_types=["radio"]`; or a household-chosen default station kept as a Zoe setting.

How Zoe handles it **today** (the gap):
- `skybridge_service.py:3318-3339`: "play radio / play the radio" has no seed and "falls through to the normal play/search path" with query `radio`. "Play X radio" is read as **Endless Mix seeded from X** (`radio_mode=True`), never as an internet-radio station.
- `music_service.py:846-858` (`search_and_play`) searches all five types, then takes the first non-empty list in this order: tracks, albums, artists, playlists, **radio last**. So "play the radio" plays a track or album whose title matches "radio" if any exists; a station is only chosen when nothing else matches. There is no favourites/stations lookup and no `radio`-only search.
- The `radio_mode` flag is passed to the deprecated parameter (`music_service.py:865,1230`).

## 3. Players, groups and sync

MA 2.10.16 player providers (manifests): AirPlay, Chromecast, Sonos (and S1), DLNA, Bluesound, HEOS, MusicCast, WiiM, Squeezelite, Snapcast (unmaintained), MPD, Fully Kiosk, Sendspin (built in, beta), Home Assistant media players, Roku, Samsung WAM, AmpliPi, Yandex Station, Alexa (experimental), plus group types `sync_group` and `universal_group`, and the built-in `universal_player` ([providers dir](https://github.com/music-assistant/server/tree/2.10.16/music_assistant/providers); docs [player-support](https://www.music-assistant.io/player-support/)).

- Sync groups: permanent group player with its own queue; only speakers sharing a streaming protocol are offered; protocols that can sync: AirPlay, Sonos, Google Cast, Snapcast, Sendspin (bridges link Sendspin with AirPlay and Cast). Universal groups play the same audio on speakers that cannot sync, **not in sync** (docs [groups](https://www.music-assistant.io/faq/groups/)). API: `players/cmd/group`, `group_many`, `set_members`, `ungroup`, `ungroup_many`, `create_group_player`, `remove_group_player`, `group_volume*` ([players/controller.py:997-1558](https://github.com/music-assistant/server/blob/2.10.16/music_assistant/controllers/players/controller.py)).
- Per-player settings: volume strategy for announcements, pre-announce chime, mute/volume/power control types, power-off when idle, playback method, preferred output protocol (docs [individual-player](https://www.music-assistant.io/settings/individual-player/)).
- Player extras in the API: sleep timer (`players/sleep_timer/*`), `players/cmd/power`, `select_source`, `select_sound_mode`, `set_option`, DSP (`config/players/dsp/*`), crossfade (`player_queues/crossfade`), playback speed.

| capability | Zoe | where |
|---|---|---|
| List players, now playing | **uses** | `music_service.py:340,393` (`players/all`, `player_queues/all`) |
| Preferred/default speaker; name matching ("in the kitchen") | **duplicates** (own remembered default and fuzzy match; MA has `players/get_by_name`) | `music_service.py:347-392,1381-1425` |
| Group / ungroup | **wraps**: `set_members`, `ungroup`, plus its own can-group-with and role view | `music_service.py:598-820`, `routers/music.py:515-590` |
| Create a persistent group player, universal groups, group volume | **ignores** | n/a |
| Sleep timer, power, source/sound mode, crossfade, DSP, player options | **ignores** | n/a |
| Panel as a speaker (Sendspin / AirPlay receiver) | docs only, no MA call in code | `docs/knowledge/panel-as-ma-speaker-feasibility.md` |

## 4. Queue, search, favourites, playlists, recently played

MA: per-player queue (`player_queues/*`: items, move_item, move_item_end, delete_item, clear, play_index, shuffle, repeat, seek, transfer, save_as_playlist, `autoplay`, `crossfade`, `overlay`, `set_playback_speed`); search (`music/search` across providers); library browse (`music/browse`, `music/<type>/library_items`); favourites and dislikes are **per user**; playlists on a source or MA-hosted mixed ones, M3U8 import/export; `music/recently_played_items`, `in_progress_items`, `mark_played`; recommendation rows (`music/recommendations`, `.../items`); lyrics (`metadata/get_track_lyrics`) ([queue controller](https://github.com/music-assistant/server/blob/2.10.16/music_assistant/controllers/player_queues/controller.py), [music controller](https://github.com/music-assistant/server/blob/2.10.16/music_assistant/controllers/music/controller.py), docs [usage](https://www.music-assistant.io/usage/)).

| capability | Zoe | where |
|---|---|---|
| Transport (play/pause/next/previous/stop), seek, shuffle, repeat | **uses** | `music_service.py:469-537` |
| Search and play | **wraps** (picks the first hit by a fixed type order) | `music_service.py:826-880,1123-1180` |
| Play a URI with replace/add/next | **uses** | `music_service.py:1181-1245` |
| Queue items, move, delete, clear, play index, save as playlist | **uses** (thin proxies) | `music_service.py:883-932`, `routers/music.py:646-684` |
| Transfer queue to another speaker | **uses** | `music_service.py:541-560` |
| Playlists: list, tracks, add, create, remove tracks | **uses** (plus a weekly discovery playlist) | `music_service.py:935-975`, `music_discovery.py:229-281` |
| Favourite add/remove, favourite now playing | **uses**; **no favourites list read**, so stations or tracks cannot be played "from my favourites" | `music_service.py:977-1050` |
| "Don't stop the music" | **uses** the old name `player_queues/dont_stop_the_music`; it still works at 2.10.16 as a backward-compatible alias of `player_queues/autoplay` (`alias=True`, controller.py:349-355) | `music_service.py:1246-1264` |
| Autoplay modes (similar / playlist, configured per queue) | **ignores** | n/a |
| Recently played | **wraps**: polled every 300 s into Zoe's own per-user listening journal (the "observed" events) | `music_service.py:1299-1320`, `music_history.py:167` |
| Recommendation shelves | **skips on 2.10+** (code says the command was removed); but `music/recommendations` and `/items` ARE registered at the 2.10.16 tag ([recommendations/controller.py:42-52](https://github.com/music-assistant/server/blob/2.10.16/music_assistant/controllers/music/recommendations/controller.py)). Not tested live (not allowed here): the skip is probably stale | `music_service.py:1266-1296` |
| Library browse, `music/<type>/library_items` for albums/artists/tracks/radios, in-progress items, lyrics, mark played, audiobooks/podcasts | **ignores** | n/a |
| Per-user favourites/library (MA users with own sources) | **ignores**; Zoe talks to MA as one service identity and keeps per-person taste in its own tables | `music_history.py`, `database.py:45` |
| Dislikes | **ignores** | n/a |

## 5. Announcements and TTS over music

MA has a first-class announcement command: `players/cmd/play_announcement` takes either a **URL** or a **message** (rendered by a TTS engine, optional engine uid and language), optional volume and pre-announce chime; it ducks or pauses what is playing, announces, then restores, handles members of sync groups, and serialises per player ([announcements.py:175-258](https://github.com/music-assistant/server/blob/2.10.16/music_assistant/controllers/players/announcements.py)). `players/tts_engines` lists engines (the Home Assistant plugin and `openai_tts` supply them). Per-player settings control the volume strategy and chime (docs [individual-player](https://www.music-assistant.io/settings/individual-player/)); the UI's "Speak" option needs HTTPS (docs [usage#the-queue](https://www.music-assistant.io/usage/#the-queue)).

Zoe: **ignores** it. Zoe's spoken announcements go through its own voice daemon (`routers/voice_tts.py:2658-2690`, `voice_announce`), not through MA, so there is no MA-side ducking or restore around a spoken line. `play_announcement` with `url=` pointing at a Zoe-made audio file would be the way to speak on any MA speaker; not tried.

## 6. Volume, power and transfer

- MA: `players/cmd/volume_set`, `volume_up`, `volume_down`, `volume_mute`, group volume, power, per-player volume strategy, `player_queues/transfer` (carries shuffle and repeat).
- Zoe: volume set/up/down/mute **uses** (`music_service.py:478-501`); transfer **uses** (`music_service.py:541-560`, voice "move the music to the kitchen" at `:1441`); power, group volume **ignore**.

## 7. API, events and auth

- Transports at 2.10.16 ([webserver/controller.py:325-372](https://github.com/music-assistant/server/blob/2.10.16/music_assistant/controllers/webserver/controller.py)): **WebSocket `/ws`** (commands, plus a pushed event stream), **JSON-RPC `POST /api`**, `GET /info`, and generated docs: `/api-docs`, `/api-docs/commands.json`, `/api-docs/openapi.json`, `/api-docs/swagger`. About 190 commands carry an `@api_command` decorator, and the media controllers register more by name, so the live `/api-docs/commands.json` is the authoritative list.
- Events (models `EventType`): `player_updated`, `queue_updated`, `queue_items_updated`, `queue_time_updated`, `media_item_played`, `favorite_updated`, `playlog_updated`, `providers_updated`, `setup_flow_updated`, `music_sync_completed`, `core_state_updated` and more ([models enums.py](https://github.com/music-assistant/models/blob/main/music_assistant_models/enums.py)).
- Auth: token-based. Users and roles (`ADMIN`, `USER`, `GUEST`, `SERVICE` for integrations, custom roles) with scopes per command; tokens are JWTs: short-lived sliding (30 days, capped 90) or **long-lived (1 year) for integrations**; login by built-in password or Home Assistant OAuth; join codes and QR sign-in; rate-limited ([webserver/README.md](https://github.com/music-assistant/server/blob/2.10.16/music_assistant/controllers/webserver/README.md)). A command with a scope returns 401 without a Bearer token (`controller.py:868-900`). `allow_impersonation` exists on `music/search` and `play_media` so a service role can act as a user.
- Also in the tree: an experimental **MCP server plugin** (`fastmcp_server`, stage experimental; per-client tokens, 29 permission toggles, read-only by default; docs [fastmcp-server](https://www.music-assistant.io/plugins/fastmcp-server/)), a Home Assistant plugin, Last.fm/ListenBrainz scrobblers, a Party plugin and a Music Quiz plugin.
- Remote access over WebRTC through MA's own signalling server exists (webserver README); not relevant to Zoe's LAN-only setup.

| capability | Zoe | where |
|---|---|---|
| JSON-RPC `POST /api` with a bearer token | **uses** for every command; a fresh HTTP client per call, token from environment | `music_service.py:76-86,112-165` |
| WebSocket `/ws` | **uses only for the provider sign-in flow** | `music_oauth.py:56-120` |
| Event stream (`player_updated`, `queue_updated`, `favorite_updated`...) | **ignores**; the panel polls `players/all` and `player_queues/all` every 5 s and the journal polls recently-played every 300 s (`music_service.py:90-93`), which is also why the idle-reap design must avoid waking MA on reads | `music_service.py:88-101` |
| Roles/scopes, per-user tokens, impersonation | **ignores**: one token, one service identity | `music_service.py:80-86` |
| `/api-docs` command listing as a version check | **ignores**; Zoe reads `/info` for the version only | `music_service.py:255-300` |
| MCP server plugin | **ignores** (Zoe has its own tool layer; not evaluated here) | n/a |
| Kernel gate on every command | **wraps**: the music door asks the Zoe OS kernel before a command leaves | `music_service.py:128-146` |

## 8. MA's own setup UI: embed or deep-link

- The UI is a Vue single-page app served by MA on port 8095, using **hash routing** (`createWebHashHistory`, [router.ts:954](https://github.com/music-assistant/frontend/blob/main/src/plugins/router.ts)). So these links work as plain URLs: `#/settings/music` (sources), `#/settings/providers`, `#/settings/players`, `#/settings/players/playback`, `#/settings/plugins`, `#/settings/users`, `#/settings/profile/security` (tokens), `#/settings/editprovider/<instance>`, `#/settings/editplayer/<player>`, `#/settings/editqueue/<queue>`, `#/radios`, `#/radios/<provider>/<item>`, `#/search`, `#/browse`, `#/now-playing`, `#/party`, `#/ai-radio`. Those paths are in the frontend router; whether the live 2.10.16 frontend build has the same set was not checked (the repo head is newer than the tag).
- Embedding: no `X-Frame-Options` or `frame-ancestors` is set by the main webserver in the server tree (only the MCP plugin sets them), so an iframe is not blocked by MA itself. It is designed to be embedded in Home Assistant as an ingress panel ([webserver README](https://github.com/music-assistant/server/blob/2.10.16/music_assistant/controllers/webserver/README.md), "Home Assistant integration via Ingress"). Not tested in a browser.
- Zoe today: **wraps** MA's own UI behind an nginx `auth_request` gate and exposes it at `/modules/music-assistant/` (`services/zoe-ui/nginx.d/locations.inc:259-292`); `music.html:927,1558` and `settings.html:1848` link to it as a whole, never to a settings sub-page. Because the router uses hashes, adding the deep links above to Zoe's "add a source" and "radio" buttons would need no nginx change.

## 9. Biggest unused capabilities (short list)

1. **Radio as a thing you can play by name or favourite**: library radios, favourite stations, a `radio`-only search. Zoe ranks stations last.
2. **`players/cmd/play_announcement`** with ducking and restore, and `players/tts_engines`.
3. **Event stream over `/ws`** instead of 5-second polling (also friendlier to idle-reap).
4. **Sync/universal group players** and group volume as saved named rooms.
5. **Per-user MA accounts, favourites and dislikes** (Zoe uses one service identity).
6. **Autoplay** modes and the `radio_playlist://` Endless Mix URI (replaces the deprecated `radio_mode` Zoe still sends).
7. **Library browse and recommendation rows** (the "removed in 2.10" skip looks stale).
8. **Easy sources not in Zoe's catalogue**: local files, SomaFM/NTS/other free radios, Nico Nico (no login), podcasts and audiobooks.
9. **Deep links into MA's own setup UI** for what Zoe's catalogue does not cover.
10. The experimental **MCP server plugin** as an alternative tool surface (not recommended without a separate decision; experimental).

## 10. Not verified

- Live behaviour of anything: the live MA API was not called, so whether `music/recommendations` answers on the running 2.10.16 container, what `/api-docs/commands.json` lists, and which providers are installed are unchecked.
- Docs pages are for a newer build than 2.10.16 in places; provider auth was cross-checked against the 2.10.16 `setup_flow.py` files for ytmusic, tidal and spotify only. Qobuz, Deezer, Apple Music, SoundCloud and Nico Nico auth rest on the docs pages.
- TuneIn: whether a username is optional (docs silent).
- Whether `radio_mode` still works at 2.10.16 on Zoe's providers (it is deprecated and translated; not exercised).
- Iframe embedding and the hash deep links were read from source, not tried in a browser.
- Provider counts come from manifests in the tag; the docs list shows a few names (FIP, Global Player, VRT MAX, Yoto, Sunshine Live...) with no matching directory in the 2.10.16 tag, so they are newer than the pin.
