# Voice API

Routes served by `voice_tts.py`. Request and response shapes live in the code; the engineering description of the pipeline is `docs/knowledge/voice-pipeline.md`.

Method, path and one line each, read from the route decorators in `services/zoe-data/routers/voice_tts.py` (prefix `/api/voice`). Authentication differs per route; read the decorator's `dependencies` and the function for the exact rule.

| Method | Path | What it does |
|---|---|---|
| POST | `/api/voice/synthesize` | (no docstring; see `synthesize`) |
| POST | `/api/voice/speak` | (no docstring; see `speak`) |
| GET | `/api/voice/announcements` | P-W2.3: claim-and-return pending spoken announcements for the voice daemon. |
| POST | `/api/voice/announcements/{announcement_id}/played` | The daemon's playback ACK: the claimed announcement was actually played. |
| POST | `/api/voice/stream` | Streaming TTS endpoint: sentence-splits text and streams WAV chunks. |
| POST | `/api/voice/transcribe` | Transcribe base64 WAV/PCM audio using Moonshine v2 on the Jetson (Pi voice daemon). |
| POST | `/api/voice/command` | Receive a transcribed voice command from the Pi daemon (after wake word + STT). |
| POST | `/api/voice/turn` | Combined STT + LLM + TTS in a single HTTP call. |
| POST | `/api/voice/turn_stream` | Streaming variant of /turn: STT, then stream brain→sentence→TTS audio |
| POST | `/api/voice/stt_stream/chunk` | Under-speech STT upload (flag `ZOE_STT_STREAM_UNDER_SPEECH`, default OFF; 409 when off so a daemon latches). |
| POST | `/api/voice/turn_stream/speculation` | B1.1 verdict for a speculative /turn_stream turn (flag-gated, default OFF). |
| POST | `/api/voice/wake` | Signal from the Pi daemon that the wake word was detected. |
| POST | `/api/voice/ambient` | Receive an ambient audio segment from the Pi daemon, transcribe it, and store in DB. |
| POST | `/api/voice/enroll` | Enroll a speaker voice profile. ONE `speaker_profiles` row per (member, `model_id`); profiles of different |
| POST | `/api/voice/guests/enroll` | A NAMED GUEST's finished panel profile (`named_guests.store_profile`): device token on the LAN only, and only under the |
| GET | `/api/voice/guests` | The signed-in member's named guests (an admin: the household's). Names and dates only, never a voice signature. |
| DELETE | `/api/voice/guests/{guest_id}` | Erase a named guest: their panel voice signature AND every conversation Zoe kept with them (the contact stays). A member |
| POST | `/api/voice/clip-playback` | The panel daemon redeems a `voice_clip_play` token for the few seconds of audio it plays (named_guest_clips.py): device token on |
| GET | `/api/voice/unknown-voices` | Unknown voices Zoe has heard addressing her at the panel (an admin's view): counts and dates only, never a voice. |
| POST | `/api/voice/unknown-voices/{voice_id}/name` | a member names an unknown voice; it becomes a named guest in THEIR layer. 409 when the name is |
| DELETE | `/api/voice/unknown-voices/{voice_id}` | Erase one unknown voice (`all` erases every one): its samples and its row. Admin only; fails closed. |
| POST | `/api/voice/identify` | Identify speaker by comparing to enrolled profiles. |
| GET | `/api/voice/profiles/sync` | Panel-facing profile feed for ON-DEVICE speaker matching. |
| GET | `/api/voice/profiles` | List the CALLER'S OWN enrolled speaker profiles (never embeddings). |
| DELETE | `/api/voice/profiles/{profile_id}` | Delete an enrolled speaker profile — the caller's own, or any for an admin. |
| GET | `/api/voice/chatgpt-auth-status` | Stub: ChatGPT voice auth status (not connected). |
| GET | `/api/voice/livekit-token` | Mint a LiveKit join token for the voice page. |
