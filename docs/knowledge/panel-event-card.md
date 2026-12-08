---
type: Reference
title: The panel's new-event card - the event sheet before it is saved, spoken spelling fixes, auto-add and undo
description: Flag-dark ZOE_PANEL_EVENT_CARD (default OFF; off = main's calendar action form, byte for byte). A spoken calendar create shows the event sheet filled with what Zoe understood; every row changes by touch (steppers, chips) or voice ("change the spelling of X to Y", "make it Friday"); the server adds it after 5 quiet seconds when the day AND time were said, else waits for a tap or a yes; an 8 s "Added to your calendar - Undo" strip takes it back.
tags: [calendar, touch-ui, voice-path, flag-dark, panel]
timestamp: 2026-12-08T00:00:00+08:00
---

# The new-event card (`panel_event_card.py`, `ZOE_PANEL_EVENT_CARD`)

Owner, 2026-12-08: "rather than a box where you confirm the new calendar event, you should just have a card with all the
details and the option to edit it"; "I would want to ask Zoe to change the spelling and see it change"; and the decision
"if no response is given or edits made, the card will disappear after 5 seconds and be automatically added".

## Flow

1. A spoken calendar create on a live panel (`routers/voice_tts.py`, the `calendar_create` panel branch). Flag off: main's
   `calendar_event` action form, unchanged. Flag on: `panel_event_card.build_card` makes the card data (the event fields +
   `card`: `form_id`, `defaulted` = the fields Zoe guessed, `auto_ok`, `wait_ms`, `undo_ms`, `speak_ms`). Zoe's line is a
   read-back that ends with what happens next ("Quiz night, Thursday at 4 PM. I'll add that unless you change it."); it
   never says "added" before a row exists. The audio is made FIRST, and the push carries `panel_type: "calendar_event_card"`
   plus `fields` (what an estate without the card draws: the old generic form).
2. The deadline is the SERVER's. `arm` binds `form_id`, `auto_ok` and `save_at` to the panel's active form
   (`panel_form_state`) and `schedule` starts one task per card. `save_at` = now + the reply audio's own length (read from its
   WAV header; words / 2.5 s when it is not a WAV) + `SPEECH_MARGIN_S` (1 s) + `AUTO_ADD_WAIT_S` (5 s). The voice path has no
   "the panel finished speaking" signal (the daemon plays the returned audio and tells nobody), so the audio length is the
   closest true measure. A panel that drops off does NOT get a save: no live push socket for 3 s drops the card unsaved, and
   the save needs a fresh page beat (below).
3. `auto_ok` only when the day AND the time were both said and the title is not a bare day word (`calendar_service.is_bare_title`).
   Otherwise the card shows "Check this" on the guessed rows and waits for a tap or a spoken yes; it never adds itself.
4. Any touch (`POST /api/ui/panel/form/card`, one field or a bare touch) or spoken edit restarts the wait from now; an open
   stepper/chip row or "Say it" holds it (`paused`) until the change is heard or the row is closed.
5. ONE save per card (`save_card`): the form is taken OUT of the active-form table before the write, so the tap, a spoken
   yes and the deadline cannot double-save; the second is a no-op ("already"). The write is the same `calendar_create`
   executor the Confirm button uses (create executor, kernel door, write receipt). A refused write (a bare title, the kernel
   said no) puts the card back with the reason on its status line and never auto-adds again.
6. After a save the panel shows "Added to your calendar" with **Undo** for `UNDO_WINDOW_S` (8 s; the server holds 4 s of
   grace). Undo (`POST /api/ui/panel/form/undo`, or "undo that" / "no, cancel that" while no other card is open) deletes the
   event THIS save created - identified by the write receipt of the save's own turn (exactly one, or no undo is offered), by
   id, re-checked by owner - through `calendar_service.spoken_delete_event_record`, for a caller the owner rule allows.

## Who may act on a card (the owner rule)

Undo is owner-only (owner decision 2026-12-08); Confirm/Cancel follow the existing panel rule.

- Confirm, Cancel and every change to an open card (tap or voice): `panel_form_state.caller_may_act`, the rule Confirm already
  enforced (`confirm_is_misattributed`): a signed-in member may act on any card; a guest (or no identity, or a guest id such as
  `voice-guest`) only on a card whose bound owner is `guest`. By voice the effective speaker is judged; a refused speaker hears
  one line and nothing changes. A touch edit also needs the card's `form_id`.
- Undo (`panel_event_card.undo_owner_ok`): only the user the event was saved under; a guest's save only by a guest caller on
  that panel, inside the window. Anyone else: 403 on the tap route, a spoken refusal by voice, and the event stays undoable by
  its owner. Both card routes declare `panel_principal.require_member_or_panel`.

## Safety rails on the automatic save

- The deadline task (`_deadline`, `@kernel_door.fresh`, notes the card's owner as the actor) is bound to its card's id: it saves
  only while the active form carries that id. A new card cancels the old task, and `set_active_form` carries the card keys over
  only for a re-registration of the SAME card (its id in the new slots).
- It saves only while the page is SHOWING that card, and order on the wire cannot matter: every page beat carries the card id,
  a page-side sequence number and a state (`showing` | `dismissed`, on `/panel/form/card`; presence only: no owner rule, the
  wait is not restarted). A `dismissed` ever seen for the card is FINAL: it never auto-saves after that, whatever arrives
  later. When the deadline begins waiting it notes the highest sequence seen so far; only a `showing` beat with a HIGHER
  sequence counts, and none within `BEAT_AFTER_DEADLINE_S` (1.5 s) = dropped unsaved. So a Cancel whose close and dismissal
  are both lost, or a showing beat delayed behind its own dismissal, can never become a save. A page that never beats (an old
  build's generic form) never auto-adds.
- A close names its card (`form_id`): with the flag on, a close for a card that is not the open one is refused (409), a guest
  closing a member's card is refused (403, the Confirm rule), and nothing is cleared; a close with no id is main's, unchanged.
- ONE mechanism against "an async step acting on state that changed while it awaited": the panel's form generation
  (`panel_form_state.generation`), bumped by every change of WHICH form is open (register, cancel, close, save, drop, expiry;
  re-registering the same live card does not bump it). Every async step on a card takes it before its first await and acts
  after an await only while `panel_event_card.still_current(panel, card id, generation)`; no step restores or re-registers form
  state unconditionally (a failed save comes back only if nothing changed; a superseded spoken create is never armed or pushed).
- Undo consumes its window only after the delete landed: a transient failure keeps the retry.
- The server is final on its own, independent of beats: a close request naming a card id, or any `dismissed` beat, puts that
  id in a per-panel dismissed set (`mark_dismissed`, swept at the form TTL); the deadline never saves a dismissed card. A new
  card id is unaffected. The page sends the close FIRST, then the dismissed beat, then no more beats.
- Confirm is decided by the SERVER's active form, never the client's claimed `panel_type`: with a card open, a Confirm naming
  another type or another card id gets 409 and changes nothing. A card Confirm for a card that is gone answers `gone` (never
  "saved") unless that card is the panel's most recent save (`already`).
- A forget or a member delete (`forget_redact.clear_calendar_memo`) also drops any OPEN card that member owns on any panel (its
  fields leave `panel_form_state`, the generation moves so its deadline dies, the panel is told to close it) and their
  dismissed marks.
- A touch edit or pause the server did not accept (anything but 409): the card stops beating (so it can never auto-add), marks
  the row "Check this", says the change did not reach Zoe, and keeps Add (which sends what is on screen).
- The undo record is ONE per panel, the most recent save only: its event id, owner, card id and expiry, never a title or any
  words. An Undo names the card its strip was shown for: an older strip is dead once a newer card saved (409, nothing
  deleted), and a spoken "undo that" means the most recent save, inside its window. Records are swept at expiry on every
  access and every save, and dropped by member on a forget or a member delete (`forget_redact.clear_calendar_memo`, the
  in-process calendar cache hook both run).
- The spoken create binds the panel's active form to the new card's id (`register`) BEFORE anything is awaited, then makes the
  audio, arms the deadline for that id, then pushes the card.
- It saves only while the panel has a live push socket (`push.broadcaster.panel_subscriber_count`); a panel with none for
  `DISCONNECT_GRACE_S` (3 s) has its card dropped, unsaved. The page retries its Cancel (`/panel/form/close`) with backoff until
  the server answers.
- The save is its own write-receipt turn (`write_receipts.begin` in that context): only the row written in THAT turn is the
  card's, and Undo deletes it by id (owner and not-deleted re-checked), never by matching a title.

## Spoken edits while the card is open

Matched before anything else on the card's turn, case-insensitive, capitals kept as heard: "change / correct / fix the
spelling of X to Y", "X is spelled Y", "it's spelled Y", "spell it Y", letter by letter ("that's S-A-O-I-R-S-E", joined, a
capital first when the word it replaces had one). X is found as a whole word in the title, then the place, then the notes;
absent or in two fields = a short question and nothing changes. With no X the closest word wins only when it is clearly
the one. Field edits: "call it X", "change the time to 4" (a bare hour keeps the afternoon the card was in), "make it
Friday", "move it to the 12th" (the card's month, then the repo's own parser), "make it an hour and a half", "it's at
<place>", "make it a work event". Card-only yes/no words: "that's right", "add it" / "no", "nope", "don't add it". Anything
else goes to ordinary chat; the old form's parser never sees a card turn.

## Known limits

- The calendar_create executor stores title, day, time and category only (main's behaviour for the old form too): the
  length, place and notes on the card are shown and edited but not written. Not changed here ("nothing else about calendar
  creation changes").
- A spoken edit after a wake word (not via "Say it") is not known to the server until the words arrive; a slow utterance
  can land after the 5 s. The undo strip is the net for that.
- "On your phone" opens the desktop calendar to add it there; it cannot edit this unsaved draft.

Pinned by `services/zoe-data/tests/test_panel_event_card.py`, `test_panel_event_card_voice.py` (the real `voice_command`)
and `test_touch_event_card_harness.py` (`services/zoe-ui/dist/test_touch_event_card.js`).
