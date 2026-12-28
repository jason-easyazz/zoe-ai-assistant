---
type: Reference
title: The panel's just-added event card - saved at once, revised by id while Zoe listens, then accepted
description: Flag-dark ZOE_PANEL_EVENT_CARD (default OFF; off = main's calendar action form, byte for byte). A spoken calendar add is saved at once for the requester; Zoe says "Added: ..." and the card shows it while she keeps listening. Only the requester can change or remove it, by id, by voice or touch. It closes when listening ends (5 s for a typed add) and the event stands. Writes are guarded against a member erase. Built on the generic just-added item card (panel_item_card).
tags: [calendar, touch-ui, voice-path, flag-dark, panel]
timestamp: 2026-12-11T00:00:00+08:00
---

# The just-added event card (`panel_item_card.py` + `panel_event_card.py`, `ZOE_PANEL_EVENT_CARD`)

Owner, 2026-12-10: "if you add an event via voice, zoe should then say she has added it, the card will be displayed and she
will be listening for additional commands at that stage ... once she stops listening then realistically the card should
dissapear and everything be accepted. the user of course can summon her again and make changes"; "i want to see the changes
made in real time, while that card is on the screen". Earlier designs (a card to confirm, then an auto-add) are retired.

## Flow

1. A spoken "add ... to my calendar" on a live panel SAVES the event at once for the requester through the same
   `calendar_create` executor (one write, in its own write-receipt turn, so only that row is the card's). A retried turn
   (same turn key) never saves twice. A save that fails is said and opens no card.
2. Zoe says "Added: <title>, <day> at <time>." (plus "Check the day and time." when she guessed them) and the panel shows the
   card: the event as the calendar holds it, the guessed rows marked "Check this", Remove and Done.
3. While the card is open the requester may change it: by voice in Zoe's ordinary follow-up window (a spelling fix, "make it
   Friday", "change the time to 4", "make it an hour and a half", "it's at <place>", "call it X", "make it a work event"),
   "no" / "cancel" / "undo" / "take it off" (removes it), "yes" or "close the window" / "dismiss" / "stop" (closes the card,
   the event stays: `panel_event_card.is_dismiss`); or by touch (day, time, length, category, Remove, Done). Each
   change is written to the saved row BY ID through the calendar tools the brain uses (`mcp_server` `calendar_update_event`
   / `calendar_delete_event`: own row only, kernel door, notices) and shows on the card at once. A time given to an event that
   was added without one clears its all-day flag; a length is written as the end time and read back across midnight
   (23:00 for 90 minutes ends 00:30 and still reads as 90, so moving the start keeps the length).
4. When Zoe stops listening the card closes and the event stands. Later changes go through the ordinary voice path after a
   new wake word.

## Who may change it

Only the requester (`panel_item_card.may_act`). A member: the same id. A guest-shaped caller (a guest id, "voice-guest",
"voice-daemon", "anonymous", empty, none): owner, 2026-12-11, "if someone adds an event to their calendar, you are not going to
have a different person immediately after it do anything, if no command is received to edit the card then its accepted to the
person who requested the addition", so an unidentified follow-up is taken to be the requester ONLY (1) on the card's own panel
(the caller's panel: the routes resolve it with `panel_principal.panel_of`, the voice hook passes the turn's panel; another
panel or no panel is refused) and (2) while the card is still open (its listening window / seconds; after that it is refused
like anyone else). Within those bounds a guest-shaped voice acts on a guest's card, never on a member's. A tap on the panel with
nobody signed in counts as the requester's on a member's card too, within the same two bounds: every card is opened by that
panel's own voice turn and is open only while Zoe is still listening to it. Another member, a guest elsewhere or an
unidentified voice on a member's card hears "I can't change that for you. Only the person who added it can." and nothing
changes; a member signed in as someone else never counts. Reading and closing the card follow the same rule (closing a card
whose time ran out answers `gone` to anyone).

## When it closes (how the card learns that listening ended)

- The page: `ZoeEstateVoice` already gets `listening` (`voice:listening_started`, sent by `/api/voice/wake` for every
  follow-up window), `transcript` and `done`. A card opened by voice ends 7 s after a follow-up window opened with no
  transcript (the daemon's window is 5 s and closes silently), 3 s after Zoe is done if no window opens (no follow-ups on
  that path, or the 5-follow-up limit), 30 s into a turn that never finishes, or 12 s after it opened if no voice event
  arrives at all. It then tells the server (`op: close`).
- The server ends listening itself, whether or not the page's close arrives (the page retries a failed close once and sends
  an owed one again on its next contact):
  - every turn on that panel reaches `panel_item_card.note_turn` first thing in `voice_command`: one that is not a follow-up /
    conversation-window turn (a new wake word, a typed turn, any other kind) closes the panel's voice cards;
  - its own clock mirrors the page: `LISTEN_IDLE_S` (8 s: the page's 7 s unanswered window plus a margin) after Zoe's line
    ends or the daemon opens a follow-up window (`/api/voice/wake` -> `note_wake`), and `LISTEN_TURN_S` (31 s) after a
    follow-up turn that ARRIVED in time; a window that opens after listening ended does not revive the card;
  - it accepts a spoken change only on a follow-up / conversation window turn, takes the page's close, and never accepts any
    change more than `CAP_S` (60 s) after the card's last activity.
- A card opened without a voice session (a typed turn): `WINDOW_S` (5 s) after its line, restarted by each accepted change.
- Every limit is checked on the server right before the write. A late change is answered truthfully ("That's saved now. Ask
  me again to change it.") and changes nothing.

## Rails

- No push carries the event's words: `panel_item_card` pushes carry the card id, its kind and (on `changed`) the NAMES of the
  changed rows. The page fetches by id (`GET /api/ui/panel/item-card`), which answers `gone` for a closed, removed or erased
  card: at once on open and on every change, every 2 s as a safety net against a lost close, and on a socket reconnect. A
  fetch that returns after the card closed never paints. Nothing about the card is stored in `ui_actions` or its ledger.
- Every write is GUARDED the way main's member writers are (`routines_store._guarded_write`, `erase_watermark.guarded_write`):
  the member's erase mark is taken before the write (the in-process `user_erase_gate` generation, and the wall time for the
  durable `erase_watermark` that `MemoryService.delete_user` writes before it erases) and read again after it. A member erase
  running before the create: nothing is written ("I can't add that just now"). A member erase that landed during the create:
  the row it CREATED is hard-erased by id (`calendar_forget.erase_event`), no card opens and only "Okay, I've let that go." is
  said; the removal is tried twice, and a failure (an unreachable store included: `erase_event` never reports one as
  "nothing to erase") is logged at ERROR and said ("Something went wrong there..."). There is no
  durable retry marker (main's guarded writers have none either: `erase_watermark.guarded_write` raises on a failed undo); the
  row left behind is a calendar-less local event of the member, which main's member delete does not reach until the separate
  forget PR lands (see Known limits). Any other forget (an entity forget, `forget_member`'s stamp) during the create: the row stays, like main's own spoken create, but no card opens and the line names nothing.
- A revision or removal re-checks that the card is open, and that its requester has not been forgotten, IMMEDIATELY before
  its SQL (`panel_event_card._CheckedDb`: the brain's calendar tool runs on a connection that checks before each writing
  statement). A forget during a revision is never announced: before the SQL the write does not happen; after it the row is
  the member's like any other row.
- A member delete of the requester (`forget_redact.clear_calendar_memo` -> `panel_item_card.forget_member`, synchronous) closes
  all their open cards and drops their words from memory. A forget of one name or topic closes only the cards that name it
  (`panel_item_card.close_naming`: the forget's own matcher, over the request, the line and every revision); a fact, a tapped or named note and "forget that" do the same, at the forget route's
  one exit (`forget_route.exit_rules`, `forget_topic.names_it`), only once the forget has finished. A save, a change or a line still being made when it finishes shows and says nothing of it
  (`panel_item_card.stamp`: hashes of the words for 60 s, matched by the same rule); the same words said after it are a new
  statement; any other card stays
  open and still takes revisions. A forget landing while Zoe's line is made: the
  line names nothing. The turn is neither saved to the chat nor mined for memory when that forget is ABOUT it
  (`panel_item_card.forget_touches`): a member erase of the requester, or an entity forget whose name the event's title or the
  turn's words mention, by the forget's own matcher (the tombstone, then the salted ledger, `memory_forgotten.matches`; an
  entity forget moves no erase generation, so main's gate on the memory passes would not catch it, and the chat save has
  none). An unrelated entity forget keeps the turn (saved with the neutral line). A ledger that cannot be read drops it.
- What main itself does to a calendar row today: a member delete (`calendar_forget.forget_user`) removes the member's calendars,
  their events in them and their synced events, NOT a calendar-less local event such as a spoken or card-made create (ledgered
  as the `events` / `event_attendees` gaps in `forget_reach.py`); an entity forget ("forget everything about X") scrubs only
  legacy `metadata.attendees` and anonymises attendee rows, never an event whose title names X. The card's saved row is such a
  local event, so a card-made event that exists BEFORE a member delete stands after it, exactly as main's own spoken create
  would, until the separate forget PR lands (Known limits). Only the race (an erase landing during the create) is the card's
  own to handle, by the hard erase by id above.
- A retried turn with the same key, even while the first call runs, gets the first call's answer (one row). A started save
  runs to its end even if its turn is cancelled (the panel dropped the stream): the erase post-check, the card and the
  retried turn's answer still happen.
- The panel shows ONE card: a new card retires every older open card on that panel (closed, its item kept), so nothing said
  or tapped later can reach a card nobody sees. A spoken change goes to the requester's own open card.
- The page sends touch changes one at a time, in order, and only the newest waiting value of a field (the last tap wins); a
  read taken before the person's latest touch change is dropped; the steppers follow a spoken change and send only the field
  actually stepped. A session change on the panel (`clearPrivate`) drops the card and every pending answer about it.
- Logs carry field names, lengths and exception classes only.

## The generic core

`panel_item_card` owns the lifecycle for any item type and names none; an item type is one `Adapter`: `save` (owner, request
-> the ids its own receipts name, the line, the guessed fields), `fetch` (by id, the fields the card shows), `revise` and
`take_off` (the type's own delete; by id, checking the card is still open right before the SQL), `erase` (a hard erase by
id), `parse` (a spoken revision), `touch_fields`. The event adapter is `panel_event_card.ADAPTER`; a contact type would be the next.

## Known limits

- A correction on the card that makes a household-visible event a health event ("call it Physio", the Health chip) makes it
  private: the brain's `calendar_update_event` tool narrows it in its own UPDATE (PR 2924, on main), pinned here by
  `test_a_correction_that_makes_it_a_health_event_makes_it_private`.
- A card-made event is a calendar-less local event shared with the household ('family'), the same row a spoken create
  makes. The member delete (`calendar_forget.forget_user`, PR 2925 on main) removes a member's events that are theirs alone
  and KEEPS household-shared ones (owner rule 2026-12-13), so a card-made event stays after its requester is deleted, and
  so does one whose race erase failed twice (said and logged at the time). Pinned in `test_panel_event_card.py`.
- The `calendar_create` executor stores title, day, time and category; a spoken length or place in the first request is not
  written (main's behaviour). Both can be set on the card afterwards (the update tool writes `end_time` and `location`).
- A spoken change made in a conversation window counts as a follow-up (that is the window it came in).
- The listening clocks (page 7 s, server 8 s after a window opens) assume the follow-up's transcript arrives within them. A
  follow-up the daemon is still RECORDING past that (a long spelling, speech begun late in the 5 s window) closes the card
  first, and its words go to the ordinary voice path. Fixing it needs a speech-onset signal from the voice daemon.
- A generic action form (a shopping list) still open when a card opens stays above it (`#zoe-action-form-overlay`).

Pinned by `services/zoe-data/tests/test_panel_event_card.py` (the real schema, executor and tools in SQLite),
`test_panel_event_card_voice.py` (the real `voice_command`) and `test_touch_event_card_harness.py`
(`services/zoe-ui/dist/test_touch_event_card.js`).
