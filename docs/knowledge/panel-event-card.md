---
type: Reference
title: The panel's new-event card - the event sheet before it is saved, spoken spelling fixes, one save, cancel and undo
description: Flag-dark ZOE_PANEL_EVENT_CARD (default OFF; off = main's calendar action form, byte for byte). A spoken calendar create shows the event sheet filled with what Zoe understood; every row changes by touch (steppers, chips) or voice ("change the spelling of X to Y", "make it Friday"); it is added on a tap or a spoken yes (nothing adds it by itself); one save per card; once a save has started the card cannot be cancelled (Undo is the way back); an 8 s "Added to your calendar - Undo" strip.
tags: [calendar, touch-ui, voice-path, flag-dark, panel]
timestamp: 2026-12-10T00:00:00+08:00
---

# The new-event card (`panel_event_card.py`, `ZOE_PANEL_EVENT_CARD`)

Owner, 2026-12-08: "rather than a box where you confirm the new calendar event, you should just have a card with all the
details and the option to edit it"; "I would want to ask Zoe to change the spelling and see it change". Owner, 2026-12-10:
drop the 5-second automatic add for now; the card waits for a tap or a spoken yes (an automatic add may return later as its
own change). Once a save has started, the card cannot be cancelled: Undo is the way back.

## Flow

1. A spoken calendar create on a live panel (`routers/voice_tts.py`, the `calendar_create` panel branch). Flag off: main's
   `calendar_event` action form, unchanged. Flag on: `panel_event_card.build_card` makes the card data (the event fields +
   `card`: `form_id`, `defaulted` = the fields Zoe guessed, `undo_ms`), `register` makes it the panel's active form bound to
   its id BEFORE anything is awaited, and Zoe's line is a read-back that ASKS ("Quiz night, Thursday at 4 PM. Shall I add
   it?"; with a guessed day or time, "Check the day and time, then say yes to add it."). It never says "added" before a row
   exists. The push carries `panel_type: "calendar_event_card"` plus `fields` (what an estate without the card draws).
2. Touch edits (`POST /api/ui/panel/form/card`: one field, the card's `form_id`) and spoken edits write the server's active
   form at once, so what is on screen is what a tap on "Add to calendar" or a spoken yes saves.
3. ONE save per card (`save_card`): the form is taken OUT of the active-form table before the write, so a tap and a spoken yes
   cannot double-save; the second is a no-op ("already"). The write is the same `calendar_create` executor the old Confirm
   used (create executor, kernel door, write receipt). A refused write (a bare title, the kernel said no) puts the card back
   with the reason on its status line, if nothing else changed meanwhile.
4. Cancel versus a save: once Confirm has STARTED a save for a card id, that card can no longer be cancelled. A Cancel for it
   (tap, the backdrop - ignored by the page while saving - or voice) is refused with a truthful line ("I'm already adding that
   one. Say undo to take it off."), marks nothing and changes nothing; Undo by card id is the only way back. A Cancel for a
   card already saved hears "That one's already on your calendar. Say undo to take it off." (only someone the owner rule
   allows; anyone else gets the ordinary refusal); one for an unknown or gone card hears "There's nothing to cancel." On
   touch these come back as `status: not_cancelled` with `card: saving | saved | gone`, never as a success. A Cancel accepted
   BEFORE Confirm clears the card, so a later Confirm finds no card and saves nothing. Saves in progress are tracked by CARD
   id (`_INFLIGHT`), so two cards on one panel never hide each other, each under its own owner rule. No spoken line says the
   event is not on the calendar unless a delete has actually succeeded (that only happens through Undo; a failed Undo says
   it is still on).
5. After a save the panel shows "Added to your calendar" with **Undo** for `UNDO_WINDOW_S` (8 s; the server holds 4 s of
   grace). Undo (`POST /api/ui/panel/form/undo` naming the card, or "undo that" while no other card is open) deletes the event
   THIS save created - identified by the write receipt of the save's own turn (exactly one, or no undo is offered), by id,
   re-checked by owner - through `calendar_service.spoken_delete_event_record` (`_delete_by_id`).

## Who may act on a card (the owner rule)

Undo is owner-only (owner decision 2026-12-08); Confirm/Cancel follow the existing panel rule.

- Confirm, Cancel and every change to an open card (tap or voice): `panel_form_state.caller_may_act`, the rule Confirm already
  enforced (`confirm_is_misattributed`): a signed-in member may act on any card; a guest only on a card bound to a guest.
  "Is this caller a guest?" has ONE answer on every card route and the spoken path: `panel_form_state.is_guest_caller` (no
  identity, `guest`, `voice-guest`, `guest-...`, `voice-daemon`, `anonymous`, any case); no card code compares a caller id to a
  literal. With the flag on `confirm_is_misattributed` uses it too (off: main's rule). The card Confirm also applies
  `owner_allows` itself. By voice the effective speaker is judged; a refused speaker hears one line and nothing changes; a
  refused close changes nothing. A touch edit also needs the card's `form_id`.
- Undo (`panel_event_card.undo_owner_ok`): only the user the event was saved under; a guest's save only by a guest caller on
  that panel, inside the window. Anyone else: 403 on the tap route, a spoken refusal by voice, and the event stays undoable by
  its owner. Both card routes declare `panel_principal.require_member_or_panel`.

## Rails

- The card's WORDS are never pushed or persisted: the open push (over the panel's socket AND the copy the broadcast helper
  stores in `ui_actions` / `ui_action_ledger`, which no forget path reaches; see `forget_reach.py`) carries the card's id and
  shape only (`persisted_card`). The page always fetches the fields with `GET /api/ui/panel/form/card?panel_id=&form_id=`
  (`require_member_or_panel`; the panel showing it, or a member the owner rule allows; fields only while the card is open;
  after a forget the card is `gone`), and a fetch that returns after the card closed never paints. NO push carries card words:
  a spoken edit pushes `_changed` with the card id and the changed row NAMES and the page re-fetches by id; the error status
  pushes `error` only (the executor's line goes back in the Confirm answer); saved/undone carry ids. A push without THIS
  card's id is ignored. A panel build without the card draws the old form EMPTY from such a push.
- Every line that can hold card words (a spoken edit's read-back, the save's executor line) is re-checked after the last
  await before it is returned or spoken (`erase_mark` / `erased_after`: the erase gate plus the forget stamp, and the card
  generation): on a forget the neutral line is said instead.
- `POST /panel/form/open` (the page re-registering a form) never changes a card: with the flag on it refuses anything while a
  card on the panel is being saved (409); a card-type open is accepted only as a no-op for the card that is open (same id,
  owner rule), never with new content; another form replacing an open card needs the owner rule and starts a NEW form (the
  card's id and owner never carry over; the generation moves).
- A failure after the write is still a save (this turn's write receipt is read either way), and a receipt whose row is not
  there (a rolled-back commit) is not "added" (checked by id).
- The re-registration that pushes the card uses what the card holds NOW, so a spoken edit made during the read-back is kept.
- The form generation is kept only with the flag on and only for panels that have shown a card.
- A forget or member delete that lands while a save is awaited (the erase gate's generation, as the voice path's writers use
  it, read before the write; plus the card's own forget stamp) is checked AFTER the save's last await (the row check),
  immediately before the record and the saved push, with no await between. What the save wrote is HARD-deleted by its
  receipt id through `calendar_forget.erase_event` (the calendar eraser, under the erase gate; never the spoken soft
  delete). A failed erase is retried once; still failing, it is counted (`ERASE_FAILURES`), logged at ERROR, handed to the
  forget machinery's durable retry (`memory_forget_cascade.mark_card_erase_pending`: a ledger marker holding only the salted
  hash of a label with the row id; `retry_pending` matches it against the member's own event ids and erases), and reported
  as a FAILURE (`erase_failed`: 502 on a tap, "Something went wrong there..." by voice), never as forgotten. Nothing is
  recorded, no Undo is offered and nothing about the event is said or shown.
- A guest or panel caller may name only ITS OWN panel on every card route (confirm, close, touch, read, undo, open): the
  panel comes from its authenticated identity (`panel_principal.panel_of`), never from the request. A member is not bound.
- The card reads as `saving` from the take until its outcome is recorded (the row check included), so a Cancel or a state
  read in that window gets the truth, and a retry cannot duplicate it.
- With the flag on, a Confirm claiming the old calendar form is refused (409, nothing written) when it carries a card id that
  is not the open form's, or while a card on that panel is saving or just saved. On a panel that has shown a card, an
  old-type calendar Confirm is accepted only while an old-type calendar form is OPEN there (those carry no id): after a
  cancelled, closed or saved card a delayed id-less Confirm gets 409.
- A spoken yes the card's save refused as already taken answers with the card's true state: still adding, already added,
  or gone.
- With the card open (or being saved, or just saved) a close MUST name the card: an id-less close gets 409 and clears
  nothing. Flag off, or another kind of form: main's close, unchanged.
- A Confirm that got no answer (the network, a 5xx) never says "nothing was added": the card says it is checking and asks
  the same read for THIS card's state (`open | saving | saved | gone`), then shows the truthful result; only a definite answer
  (a 4xx refusal, or `gone`) says nothing was added.

- ONE mechanism against "an async step acting on state that changed while it awaited": the panel's form generation
  (`panel_form_state.generation`), bumped by every change of WHICH form is open (register, cancel, close, save, expiry, a
  forget; re-registering the same live card does not bump it). Every async step on a card takes it before its first await
  and acts after an await only while `panel_event_card.still_current(panel, card id, generation)`; no step restores or
  re-registers form state unconditionally (a failed save comes back only if nothing changed and its owner was not forgotten;
  a spoken create superseded while its line was made is never pushed, and Zoe says "Okay, I've left that one.").
- A close names its card (`form_id`): with the flag on, a close for a card that is not the open one is refused (409), a guest
  closing a member's card is refused (403), and nothing is cleared; a close with no id is main's, unchanged. The page retries
  its Cancel with backoff until the server answers.
- Confirm is decided by the SERVER's active form, never the client's claimed `panel_type`: with a card open, a Confirm naming
  another type or another card id gets 409 and changes nothing. A card Confirm for a card that is gone answers `gone` (never
  "saved") unless that card is the panel's most recent save (`already`), and `adding` while its save is running. A card
  Confirm with no card id, or a stale one, while a card is open gets 409 and saves nothing.
- A forget or a member delete (`forget_redact.clear_calendar_memo`) drops any OPEN card that member owns on any panel (its
  fields leave `panel_form_state`, the panel is told to close it) and their undo records; it moves EVERY panel's
  generation and stamps the member forgotten, so a save in flight for them restores and records nothing.
- A touch edit the server did not accept (anything but 409): the card says the change did not reach Zoe, marks the row "Check
  this", and keeps Add (which sends what is on screen).
- The undo record is ONE per panel, the most recent save only: its event id, owner, card id and expiry, never a title or any
  words. An older strip is dead once a newer card saved (409, nothing deleted). Records are swept at expiry on every access
  and every save. Undo consumes its window only after the delete landed: a transient failure keeps the retry.
- The save is its own write-receipt turn (`write_receipts.begin` in that context): only the row written in THAT turn is the
  card's, and it is deleted by id (owner and not-deleted re-checked), never by matching a title.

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
- "On your phone" opens the desktop calendar to add it there; it cannot edit this unsaved draft.

Pinned by `services/zoe-data/tests/test_panel_event_card.py`, `test_panel_event_card_voice.py` (the real `voice_command`)
and `test_touch_event_card_harness.py` (`services/zoe-ui/dist/test_touch_event_card.js`).
