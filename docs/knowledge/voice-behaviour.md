---
type: guide
title: What you hear from the panel, and what is happening
description: Owner-readable walk through one spoken turn at the wall panel, phase by phase (wake word, speaking, thinking, the reply, interrupting, follow-ups, conversation mode, misunderstandings, music, who is speaking, what the microphone keeps), written from the code defaults on main, with a table of the settings behind each statement.
tags: [voice, panel, wake, follow-up, barge-in, privacy, guide]
timestamp: 2026-11-29T00:00:00Z
---

# What you hear from the panel, and what is happening

This page explains a voice turn at the wall panel in plain words, in the order you live it.
Every statement comes from the code. Many behaviours have a setting; this page gives the
**default** (what happens when nobody has changed it). Your panel may be set differently. The
settings are listed at the end, for whoever looks after the system. For the engineering detail,
see [voice-pipeline.md](voice-pipeline.md).

## 1. Saying the wake word

- The panel listens all the time for "Hey Zoe". It does this on the panel itself.
- It must be fairly sure it heard the wake word at two moments less than a second apart
  before it reacts. This keeps one stray sound from waking it.
- Once it has woken, it will not wake again for 3 seconds.
- When it wakes, the screen lights up and the orb shows that Zoe is listening.
- **There is no chime by default.** The speakerphone briefly turns its own microphone off while
  it plays any sound. A chime at this moment used to swallow the first words of the command.
  The screen and the orb are the cue now.
- You do not need to wait. You can say "Hey Zoe, what's the time?" in one breath. The panel keeps
  the last moment or so of sound, so the start of your sentence is not lost.
- Tapping the orb starts listening too, as if you had said the wake word.

**If nothing follows the wake word:** Zoe waits up to 3 seconds for you to start. Then she stops
listening and plays one short, soft beep: the "try again" cue. If all she heard was the wake word
itself ("Hey Zoe."), she does not greet you. She plays the same soft beep and listens once more
for a few seconds. If you still say nothing, she goes back to waiting for the wake word, silently.

## 2. Speaking the command

- **How Zoe decides you have finished:** by default, the panel waits for 1.5 seconds of quiet.
  A pause shorter than that does not end your turn.
- The panel can instead be set to use a speech detector. Then it stops after 0.8 seconds without
  speech. Faster and slower variants of that exist (closing sooner on clear silence or a clean
  stop, or waiting longer after an "um" or a breath). All are off by default.
- **A hesitation mid-sentence:** if your words end on a joining word such as "and" or "but",
  Zoe does not answer half a thought. She waits 2 more seconds for the rest and treats both parts
  as one request. This only applies to sentences of at least three words.
- **Long requests:** a recording normally runs up to 12 seconds. While you are clearly still
  talking it can run to 30 seconds. Then it waits up to 3 more seconds for a pause, so it never
  cuts inside a word. If you are still going, it listens a little longer and joins the pieces,
  up to three times.
- Very short or empty sounds are dropped. So are single words like "yes", "no", "okay", "thanks"
  or "hmm" right after a wake: they are usually the room or the speaker's own echo, not a request.

## 3. While she thinks

- **On screen:** the panel shows what Zoe heard ("Heard: ..."), and the orb shows she is busy.
- **Sound:** usually silence until the answer starts.
- If the request uses one of her tools, she may say one short holding line while it runs (on by
  default, at most one per turn).
- A general "thinking" line on slow answers exists, but is off by default.
- If the main home server is restarting, the panel says "One moment." in a plainer, robotic
  voice, waits 4 seconds and tries once more. If it still cannot reach the server, it says "Sorry,
  I can't reach my brain right now. Try again in a minute."

## 4. The reply

- Zoe speaks the answer sentence by sentence, as each one is ready. She does not wait for the
  whole answer first.
- The answer's text appears on the panel and fades back to the home screen after a while.
- Some requests also show a card on the panel. Which ones is not covered here.
- A "good morning / good evening" greeting before the first answer of the day exists, but it is
  off by default.
- **When she only beeps:** the soft beep alone means "I heard nothing I could use, try again".
- **When she says nothing at all:** she dropped a stray word, or she decided the speech was not
  meant for her (see section 6).

## 5. Interrupting her

- You can talk over Zoe while she is speaking. This is on by default.
- She ignores the first 0.8 seconds of her own reply, because the microphone hears her start.
- After that, about a quarter of a second of clear speech within half a second stops her. A loud,
  unmistakable interruption stops her faster.
- She stops at once. She does not pause and resume (that option exists, but is off by default).
- By default the words you said while interrupting are **not** used. After she stops, you hear
  the soft beep. Say your request again.
- Only Zoe's own voice is stopped. Music or other sound is not touched (see section 9).

## 6. The follow-up window (no wake word needed)

- After Zoe has spoken a reply, she plays the soft beep and listens for 5 seconds. You can
  answer or ask something else without saying "Hey Zoe".
- You need to **start** speaking within those 5 seconds. Once you start, she records to the end
  of your sentence as usual.
- Up to 5 follow-ups can happen in a row after the first answer.
- In this window, a short answer like "yes" or "no" counts, because Zoe may have just asked you
  something. Sounds like "um" or "hmm" are still ignored.
- **How it ends:** 5 seconds of silence; or a turn where she says nothing (a dropped word, or
  speech not meant for her); or the 5-turn limit. Then she goes back to waiting for the wake
  word, without a sound.
- If an empty turn happens inside a follow-up, she does not beep. She just goes back to waiting.
- An optional check for side speech (you talking to someone else) can drop such sentences
  silently. It is off by default.
- What a plain "stop" or "never mind" does in a follow-up window is not covered here (see "Not
  yet documented"). Inside conversation mode, "stop" ends the conversation (next section).

## 7. Conversation mode ("let's talk")

This is **off by default**. When it is turned on:

- Say "Hey Zoe, let's talk" (or "let's chat", "can we talk", "talk to me", "I want to talk").
  It must be the whole sentence: "let's talk about dinner" is an ordinary request.
- She answers with a short line, such as "I'm listening."
- Then she keeps listening without the wake word, 12 seconds at a time. She beeps only at the
  start of the conversation, not before every turn.
- It ends when you say a closing phrase ("stop", "that's all", "that's it", "I'm done",
  "goodbye", "bye", "end conversation"; a "thanks" around them is fine). She says a short
  goodbye such as "Okay."
- It also ends after two silent stretches in a row, after 40 turns, or after 5 minutes.
- These closing phrases only work inside a conversation. Outside one, "stop" is not treated as a
  goodbye.

## 8. When she did not understand

- **Nothing usable heard:** one soft beep after a wake word; silence inside a follow-up.
- **"Did you mean ...?"** For short device commands with one misheard word ("two on the light"),
  Zoe can work out the likely command. Safe ones (a read, one light, play or pause) would just run
  and she says back what she did. Riskier ones would get one question: "Did you mean: ...?". **By
  default this only watches and logs. It never asks or acts.**
- A second check asks "Sorry, what was that?"-style questions when a short line looks badly
  heard. It is off by default.

## 9. Music and other sound

- Nothing in the code read for this page pauses or lowers music while Zoe listens, thinks or
  speaks. Her voice plays alongside whatever is playing.
- Interrupting her stops only her voice.
- The panel can watch whether something else is playing through it, but only to write it in its
  log, and that is off by default.
- An option to ignore follow-up speech while music or TV is playing exists. It is off by default.
  A sentence that says "Zoe" would still be answered.

## 10. Who she thinks is speaking

- By default the panel does **not** try to recognise voices. Even when recognition is turned on,
  a safety setting (on by default) makes it only log its guess and not act on it, until someone
  has reviewed how accurate it is.
- When the home server cannot confirm who spoke, the turn is treated as a **guest's**, unless
  someone has just signed in on the panel with their PIN.
- By default a guest can ask household things: time, weather, timers, music, the lights and other
  home controls, and look at lists and the calendar. A guest cannot add or change calendar
  events, reminders, notes or list items, or reach personal pages. A household admin can change
  these rules.
- In a follow-up or conversation window, if the server checked the voice and it is not a
  household member, the sentence is dropped silently and the window closes. If it names "Zoe",
  it is answered as a guest.

## 11. What the microphone hears and keeps

- The panel listens all the time for the wake word, on the panel itself. It holds the last 1.6
  seconds or so of sound in memory and keeps overwriting it. This is so the start of your
  sentence is not lost.
- After the wake word, the recording of your request is sent to the home server on your own
  network to be turned into text. The server deletes that copy once it has the text.
- **Saving recordings** is off by default. When it is on, each panel request is kept as a sound
  file on the home server, to test future changes against real voices. An option to delete guest
  and unknown voices after 30 days exists. It is also off by default.
- The text of what you said and Zoe's reply is saved in the chat history for a recognised
  household member. A guest's turn is not saved there.
- The panel keeps a voice signature (not a recording) for each enrolled person, in a file only
  its own account can read. Its recognition log holds member ids and scores only, no sound.
- A feature that captures room speech without the wake word exists. It is off by default.

## 12. If it misbehaves

- **She wakes with nobody speaking.** She must be sure of the wake word twice, and she
  will not wake again within 3 seconds. Right after she speaks she ignores the wake word for a
  moment, so her own voice does not wake her. Stray short words after a false wake are dropped.
  How sensitive the wake word is can be tuned (see the table).
- **She mishears the first command.** Known causes, all addressed: the wake chime used to mute
  the microphone (now off by default); the wake word itself sits at the start of every recording
  and the server removes it from the text; a pause after "Hey Zoe" used to end the recording
  (she now waits 3 seconds and listens again if she only heard her name).
- **She talks over you.** If she wakes and hears only her name, she listens instead of greeting
  you. If your sentence ends on "and", she waits for the rest. If she still talks over you,
  speak up: after the first 0.8 seconds, sustained speech stops her.

## Not yet documented

- What a bare "stop" or "never mind" does outside conversation mode. It goes through ordinary
  request handling, which this page did not trace.
- Which requests show a card on the panel, and how long each card stays.
- Whether the speakerphone lowers other sound on its own. That is the device's behaviour, not code.
- The exact wake word model and phrase the panel is trained on (the panel loads a model file).
- How the room-speech capture feature behaves when it is turned on.
- `unclear_turn.py`, named as a source for this page, does not exist on main. The checks that
  handle a badly heard turn live in `stt_snap.py` and `mishear_clarify.py`.

## For engineers: the settings behind this page

Code defaults on main, not live values. `.env.voice` on the panel and zoe-data's environment
may override them. `tests/unit/test_voice_behaviour_doc.py` fails when a row stops matching the
code.

Panel daemon (`scripts/setup/zoe_voice_daemon.py`):

| Setting | Default | Section |
|---|---|---|
| `WAKEWORD_THRESHOLD` | 0.28 | 1, 12 |
| `WAKE_CONFIRM_COUNT` | 2 | 1 |
| `WAKE_CONFIRM_WINDOW_S` | 0.8 | 1 |
| `MIN_WAKE_INTERVAL_S` | 3.0 | 1 |
| `WAKE_CHIME_ON_WAKE` | false | 1 |
| `WAKE_BEEP_ENABLED` | true | 1 |
| `PREROLL_CHUNKS` | 20 | 1, 11 |
| `POST_WAKE_NO_SPEECH_S` | 3.0 | 1, 12 |
| `SILENCE_TIMEOUT_S` | 1.5 | 2 |
| `VAD_ENDPOINT_ENABLED` | false | 2 |
| `VAD_ENDPOINT_SILENCE_S` | 0.8 | 2 |
| `ZOE_VAD_TAIL_MS` | 0 | 2 |
| `ZOE_VAD_CLEAN_TAIL_MS` | 0 | 2 |
| `ZOE_VAD_HESITATION_TAIL_MS` | 0 | 2 |
| `ZOE_CONTINUE_WINDOW_S` | 2.0 | 2 |
| `RECORD_SECONDS_MAX` | 12 | 2 |
| `RECORD_SECONDS_HARD_MAX` | 30 | 2 |
| `RECORD_SNAP_S` | 3.0 | 2 |
| `ZOE_VOICE_STREAM` | true | 4 |
| `ZOE_BUFFER_DELAY_S` | 0.8 | 3 |
| `VOICE_TURN_RESTART_RETRY_S` | 4.0 | 3 |
| `BARGE_IN_ENABLED` | true | 5 |
| `BARGE_GRACE_MS` | 800 | 5 |
| `BARGE_IN_THRESHOLD` | 0.5 | 5 |
| `BARGE_DUCK_ENABLED` | false | 5 |
| `FOLLOW_UP_LISTEN_S` | 5.0 | 6 |
| `FOLLOW_UP_MAX_TURNS` | 5 | 6 |
| `FOLLOW_UP_VAD_THRESHOLD` | 0.35 | 6 |
| `CONV_WINDOW_S` | 12.0 | 7 |
| `CONV_MAX_TURNS` | 40 | 7 |
| `CONV_MAX_S` | 300 | 7 |
| `CONV_SILENT_WINDOWS` | 2 | 7 |
| `CONV_BEEP` | first | 7 |
| `CONV_RECORD_SECONDS_HARD_MAX` | 60 | 7 |
| `MEDIA_WATCH_ENABLED` | false | 9 |
| `SPEAKER_ID_ENABLED` | false | 10 |
| `SPEAKER_ID_SHADOW` | true | 10 |
| `AMBIENT_CAPTURE_ENABLED` | false | 11 |
| `POST_PLAY_COOLDOWN_S` | 0.4 | 12 |

Home server (zoe-data):

| Setting | Default | Where read | Section |
|---|---|---|---|
| `ZOE_VOICE_CONTINUATION_HOLD` | true | `voice_utterance_shape.py` | 2 |
| `ZOE_VOICE_TOOL_FILLER` | true | `routers/voice_tts.py` | 3 |
| `ZOE_VOICE_FILLER_ENABLED` | false | `routers/voice_tts.py` | 3 |
| `ZOE_VOICE_GREETING_ENABLED` | false | `voice_greeting.py` | 4 |
| `ZOE_FOLLOWUP_ADDRESSED` | off | `voice_utterance_shape.py` | 6 |
| `ZOE_CONVERSATION_OPENER_ENABLED` | false | `conversation_opener.py` | 7 |
| `ZOE_STT_SNAP` | shadow | `stt_snap.py` | 8 |
| `ZOE_MISHEAR_CLARIFY` | off | `mishear_clarify.py` | 8 |
| `ZOE_FOLLOWUP_SKIP_WHILE_MEDIA` | false | `voice_utterance_shape.py` | 9 |
| `ZOE_VOICE_SAVE_AUDIO` | false | `routers/voice_tts.py` | 11 |
| `ZOE_VOICE_CLIP_RETENTION` | false | `voice_clips.py` | 11 |

Fixed constants named in the text (no setting): the 3-word
minimum before a sentence is held for its continuation (`voice_utterance_shape._MIN_HOLD_WORDS`);
up to 3 joined pieces for a long request (`_CAP_MERGE_MAX`); the screen held awake 20 s on wake
(`_wake_panel_agent`); guest/unknown clips kept 30 days when retention is on
(`ZOE_VOICE_CLIP_RETENTION_DAYS`). The soft beep (the listen after a wake-word-only turn, the
start of a follow-up window, the "try again" cue) is one tone (`play_follow_up_beep`), and it
plays whatever `WAKE_BEEP_ENABLED` says; that setting silences only the two-tone chime.
