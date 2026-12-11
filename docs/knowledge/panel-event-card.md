---
type: Reference
title: The panel's just-added event card - saved at once, revised by id while Zoe listens, then accepted
description: Flag-dark ZOE_PANEL_EVENT_CARD (default OFF; off = main's calendar action form, byte for byte). A spoken calendar add is saved at once for the requester; Zoe says "Added: ..." and the card shows it while she keeps listening. Only the requester can change or remove it, by id, by voice or touch. It closes when listening ends (5 s for a typed add) and the event stands. A forget erases it hard. Built on the generic just-added item card (panel_item_card).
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
   "no" / "cancel" / "undo" (removes it), "yes" (closes it); or by touch (day, time, length, category, Remove, Done). Each
   change is written to the saved row BY ID through the calendar tools the brain uses (`mcp_server` `calendar_update_event`
   / `calendar_delete_event`: own row only, kernel door, notices) and shows on the card at once.
4. When Zoe stops listening the card closes and the event stands. Later changes go through the ordinary voice path after a
   new wake word.

## Who may change it

Only the requester (`panel_item_card.owns`: the same id; a guest's card any guest's on that panel). Another member, a guest or
an unidentified voice hears "I can't change that for you. Only the person who added it can." and nothing changes. A tap on the
panel with nobody signed in counts as the requester's: every card is opened by that panel's own voice turn and is open only
while Zoe is still listening to it, and the route binds such a caller to its own panel (`panel_principal.panel_of`); a member
signed in as someone else never counts. Reading the card follows the same rule.

## When it closes (how the card learns that listening ended)

- The page: `ZoeEstateVoice` already gets `listening` (`voice:listening_started`, sent by `/api/voice/wake` for every
  follow-up window), `transcript` and `done`. A card opened by voice ends 7 s after a follow-up window opened with no
  transcript (the daemon's window is 5 s and closes silently), 3 s after Zoe is done if no window opens (no follow-ups on
  that path, or the 5-follow-up limit), 30 s into a turn that never finishes, or 12 s after it opened if no voice event
  arrives at all. It then tells the server (`op: close`).
- The server has no end-of-listening signal of its own: it accepts a spoken change only on a follow-up / conversation window
  turn (`window` in the turn payload), closes the card on the next wake-word turn on that panel, takes the page's close, and
  never accepts any change more than `CAP_S` (60 s) after the card's last activity.
- A card opened without a voice session (a typed turn): `WINDOW_S` (5 s) after its line, restarted by each accepted change.
- Every limit is checked on the server right before the write. A late change is answered truthfully ("That's saved now. Ask
  me again to change it.") and changes nothing.

## Rails

- No push carries the event's words: `panel_item_card` pushes carry the card id, its kind and (on `changed`) the NAMES of the
  changed rows. The page fetches by id (`GET /api/ui/panel/item-card`), which answers `gone` for a closed, removed or erased
  card: at once on open and on every change, every 2 s as a safety net against a lost close, and on a socket reconnect. A
  fetch that returns after the card closed never paints. Nothing about the card is stored in `ui_actions` or its ledger.
- A forget or member delete of the requester closes their open card at once (`forget_redact.clear_calendar_memo` ->
  `panel_item_card.forget_member`, synchronous: a save or a line in flight sees it) and then AWAITS its erase before the
  forget reports done (`forget_redact.settle_item_cards`, called by `on_forget` and `MemoryService.delete_user`): the row is
  HARD-erased by id (`calendar_forget.erase_event`, under the erase gate), or, after two failed attempts, counted
  (`ERASE_FAILURES`), logged at ERROR and durably left to the forget retry: a ledger marker
  (`memory_forget_cascade.mark_card_erase_pending`: the salted hash of the row id, plus `event_card_erase` saying "one is
  pending"), or, when the ledger cannot take it, the same kind of salted hash in
  `services/zoe-data/data/forget_pending/card_erases.json` (its own random salt; member id and hash only). When neither
  holds, the forget FAILS and is not reported as done. `retry_pending` finishes both kinds; with nothing pending it costs
  one label in its own ledger read and no disk access (the file is looked at once, when `memory_forget_cascade` is
  imported, and remembered when this process writes it), so a marker left while the card was on is still retried after it
  is turned off. The file is read and written off the event loop.
- The card is registered as a placeholder, with its turn key, BEFORE the save is awaited (never shown, fetched or
  revisable): a forget landing during the save waits for it (`SAVE_WAIT_S`, 15 s) and erases what it wrote; a save that
  outlasts the wait fails the forget (it cannot know what to erase yet), and when the save ends `add` sees the forget and
  erases it itself. A retried turn with the same key, even while the first save runs, gets the first call's answer.
- The pending-marker file is read, changed and written as one step under a lock, in a worker thread, through a unique
  temp file that is fsynced and `os.replace`d, then the directory fsynced: two failed erases, or a retry and a new marker,
  never lose one.
- Nothing writes after an erase: every revision and removal holds the card's lock across its tool call (at most
  `WRITE_TIMEOUT_S`, 10 s), and the forget's erase and `close` take the same lock first.
- A forget landing while Zoe's line is made: the line is replaced, and "Okay, I've let that go." is said only once the erase
  is done or durably owed (else "Something went wrong there, so I couldn't finish letting that go."). That turn is neither
  saved to the chat nor mined for memory (an entity forget moves no erase generation, so main's gate on the memory passes
  would not catch it, and the chat save has none). A forget after the card closed is ordinary forget.
- Two cards on one panel: every touch change names its card; a spoken change goes to the requester's own newest open card.
- Logs carry field names, lengths and exception classes only.

## The generic core

`panel_item_card` owns the lifecycle for any item type and names none; an item type is one `Adapter`: `save` (owner, request
-> the ids its own receipts name, the line, the guessed fields), `fetch` (by id, the fields the card shows), `revise` (by id,
checking the card is still open right before its write), `delete` and `erase` (by id), `mark_erase_pending`, `parse` (a
spoken revision), `touch_fields`. The event adapter is `panel_event_card.ADAPTER`; a contact type would be the next.

## Known limits

- The `calendar_create` executor stores title, day, time and category; a spoken length or place in the first request is not
  written (main's behaviour). Both can be set on the card afterwards (the update tool writes `end_time` and `location`).
- A spoken change made in a conversation window counts as a follow-up (that is the window it came in).

Pinned by `services/zoe-data/tests/test_panel_event_card.py` (the real schema, executor and tools in SQLite),
`test_panel_event_card_voice.py` (the real `voice_command`) and `test_touch_event_card_harness.py`
(`services/zoe-ui/dist/test_touch_event_card.js`).
