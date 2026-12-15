# Music API

Routes served by `music.py` (a thin layer over Music Assistant). Request and response shapes live in the code.

Method, path and one line each, read from the route decorators in `services/zoe-data/routers/music.py` (prefix `/api/music`). Authentication differs per route; read the decorator's `dependencies` and the function for the exact rule.

| Method | Path | What it does |
|---|---|---|
| GET | `/api/music/status` | Returns MA availability, version, player count, and configured providers. |
| GET | `/api/music/providers` | Returns the list of music providers currently configured in MA. |
| GET | `/api/music/players` | Returns the list of players currently registered in MA. |
| GET | `/api/music/queue/{queue_id}` | Returns up to 50 queue items for the given player/queue ID. |
| GET | `/api/music/available-providers` | Returns the full catalogue of provider types MA can use, merged with |
| GET | `/api/music/now-playing` | (no docstring; see `music_now_playing`) |
| POST | `/api/music/control` | action ∈ play/pause/play_pause/resume/stop/next/previous/volume_up/ |
| POST | `/api/music/seek` | Seek the current track to an absolute position. body: {position_seconds, |
| GET | `/api/music/preferred-player` | The household's remembered default speaker for new plays. |
| POST | `/api/music/preferred-player` | Remember a speaker as the default target for future plays. |
| POST | `/api/music/transfer` | Move current playback to another speaker. body: {target_player_id, |
| GET | `/api/music/groups` | Multi-room grouping state: who is grouped with whom, and who CAN group. |
| POST | `/api/music/group` | Join and/or unjoin speakers to a target in one atomic call. |
| POST | `/api/music/ungroup` | Remove one speaker from whatever group it is in. |
| POST | `/api/music/play` | Search MA and play the top hit. body: {query, player_id?, radio?}. |
| GET | `/api/music/search` | Search the connected providers, grouped by media type. |
| POST | `/api/music/play_media` | Play a specific search result on a chosen speaker. |
| POST | `/api/music/queue/move` | Reorder the queue. body: {queue_id, item_id, to_index}. |
| POST | `/api/music/queue/remove` | Remove a track from the queue. body: {queue_id, item_id}. |
| POST | `/api/music/queue/clear` | Clear the queue. body: {queue_id}. |
| POST | `/api/music/queue/play-index` | Jump to a queue position. body: {queue_id, index}. |
| POST | `/api/music/queue/save` | Save the current queue as a playlist. body: {queue_id, name}. |
| GET | `/api/music/playlists` | The user's playlist library. |
| GET | `/api/music/playlists/tracks` | Tracks in a playlist. ?uri=<playlist uri>. |
| POST | `/api/music/playlists/add` | Add a track to a playlist. body: {playlist_uri, track_uri}. |
| POST | `/api/music/favorite` | Favorite / add-to-library a media item. body: {uri}. |
| POST | `/api/music/unfavorite` | Un-favorite a media item. body: {uri}. The other half of /favorite — |
| GET | `/api/music/recommendations` | MA's native recommendation shelves ("Listen again", "Mixed for you", …), |
| GET | `/api/music/recently-played` | The household's recently played items from MA's play history. |
| POST | `/api/music/dont-stop` | Toggle MA's "Don't stop the music" (auto-continue with similar tracks). |
| POST | `/api/music/jukebox/start` | Panel: mint a jukebox token bound to this panel + a single-use QR handle for it. |
| GET | `/api/music/jukebox/qr/{handle}` | The QR (SVG) for `<origin>/jukebox.html#t=<token>`; redeems the single-use handle, so the |
