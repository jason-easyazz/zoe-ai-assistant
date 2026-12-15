---
type: Reference
title: Zoe OS music and home-control doors - a member's ACTION asks the kernel at the one sender
description: ZOE_OS_MUSIC=kernel and ZOE_OS_HOME=kernel (both default off). Two action areas, nothing stored. Every path to Music Assistant and to Home Assistant, the one sender of each, what is asked first, what is sent first and told afterwards (stop, turn down, lights off), what is never done unchecked (locks and covers, anything whose reach is unknown), home control's per-device "who may use it" setting and the one table it opens, what crosses the socket, and the switch-on steps.
tags: [zoe-os, kernel, music, home, home-assistant, settings, door, safety, flag-dark, climate]
timestamp: 2026-11-28T00:00:00Z
---

# Zoe OS music and home-control doors

**Status 2026-12-07: both doors are LIVE (`ZOE_OS_MUSIC=kernel` and `ZOE_OS_HOME=kernel` in the running process; the code default stays `off`).** These
are ACTION areas: nothing is stored in Zoe for either. The kernel decides and records the action; the command goes to Music
Assistant or Home Assistant as before. Same mechanism as the other areas
([zoe-os-alarms-door.md](zoe-os-alarms-door.md) for "told afterwards").

## 1. Every way out, and the one sender of each [code]

| Area | The one sender | Who reaches it |
|---|---|---|
| Music | `music_service._ma_response` (every command to Music Assistant) | the screen (`routers/music.py`), the spoken resolver (`music_service.resolve_music`), the intent executor (`intent_router`), alarm music and the discovery jobs (automatic) |
| Home | `home_control.send` (the bridge's device and scene command paths) | the spoken / Skybridge resolver (`smart_home_service`), the panel's control route (`routers/ha_control`), the brain's `ha_control` tool (`zoe_agent`), music through a house media player (`intent_router`) |

`tests/test_actions_one_door.py` pins both over every module; `tests/test_actions_same_as_main.py` pins every outbound call of
every entry point against a record captured from main (a fake Music Assistant and a fake bridge).

**Outside both doors, by design:** reads (what is playing, device states); the provider sign-in (`music_oauth.py`); the
admin-gated proxy of Music Assistant's own UI (`routers/music_ma_ui.py`: whoever may open that UI can do anything in it);
the panel's AirPlay speaker (shairport on the panel: Zoe sends it no commands). The Home Assistant MCP bridge is a separate
service: an agent that calls it directly, not through zoe-data, is not behind this door.

**Who is acting.** Every authenticated entry point notes its caller for the doors (`kernel_door.note_actor`: the turn recorder
`panel_principal.record_turn_home_control`, `require_member_or_panel`, the jukebox dependency, `/api/ha`'s own check, the
brain's dispatch, the typed Skybridge route, the A2A stream, the card / form / suggestion actions, the PIN-resumed voice
command, the lab's operator check, and each LiveKit room turn). A command sent with nobody noted is AUTOMATIC (an alarm's
music, the discovery jobs, a routine Zoe runs herself): not asked, not told. Which entry points must note is DERIVED from the
code (`tests/actor_reach.py`: the call graph walked back from the two senders to every route, websocket handler and spawned
task); one that reaches a sender without noting fails `test_actions_kernel_door.py` unless it is listed with its reason
(provider set-up, a read, automatic work, a task of a turn that already noted).

**A voice turn at the panel acts as the member the turn resolves to.** The turn enters as THE PANEL (its device token).
Once the server has settled the turn's member, `voice_command` calls `kernel_door.rebind_actor(member)` and the doors ask
as that member from there on, keeping the turn's erase stamps. So a recognised child at the panel is held to what each device's setting
opens to a child (`household` or `everyone`), not to the panel's (`everyone` only). A voice matched to a named guest is never a member, and a turn with no member
stays the panel.

**Owner decision, 2026-11-30: "Follow the PIN sign-in".** The turn's member follows the panel's identity model, not only
this turn's voice match: while an adult's PIN session on the panel is fresh, spoken home commands act with that adult's
level, whoever is speaking. This was weighed against a stricter rule (rebind only on this turn's accepted voice match, a
PIN-only turn staying the restricted shared panel) and the stricter rule was declined. Do not narrow the rebind to
voice-only without a new owner decision. What bounds it is the PIN session's freshness window and the service's own
adults-only check on opening commands (below), which is unchanged.

## 2. What happens to a home command, in order [code]

**One place asks, so no sender can skip it.** `home_control.send` is the only sender to the bridge. Before anything else, on
whatever the flag says, it asks the service's own adults-only check (`home_opening.refused`, main #2715 and #2716): unlocking
and opening, a command that names no target one by one (an area, "all", a group), a (domain, service) pair that is not on
the list, and a scene or script that opens something or cannot be read are sent only for an adult member, or for the panel
while an adult's verified voice session is open on it. A refusal raises `home_opening.Refused`; nothing is sent; each entry
point answers it in its own words. (The spoken resolver also asks before it starts on a group of devices, so the refusal is
said plainly and no device of the group is switched.) **Flag off, that is all that happens: main plus #2716 exactly.**

With `ZOE_OS_HOME=kernel` the kernel's door comes next, in the same function, and BOTH must agree:

| Kind | Which | Kernel |
|---|---|---|
| **Quiet** | a light that is for everyone, or a media player, turned OFF (a media player's turn-off, pause or stop) | **sent first, told afterwards**: never delayed or refused. Both are in the restricted table, so this lets nobody past it |
| **Secure** | a lock or a cover and any act but closing it (an alarm panel counts as a lock; an unknown service on one counts as opening); a command whose reach is not known (no target named, not a listed pair, a payload); a scene or script that opens something, cannot be read, or was not read (an adult's) | **always asked first, and a kernel that is down, old or slow means NO, for everyone** |
| the rest | everything else | asked first; the kernel's refusal is final. Kernel down or slow: a RESTRICTED person keeps only the restricted table (the rest is refused); a FULL adult's command is sent, `not_checked` |

| The service's check | The kernel | Result |
|---|---|---|
| refuses | not asked, and told nothing | not sent; the service's sentence is said |
| allows | refuses | not sent; the kernel's sentence is said |
| allows | down, old or slow | secure: not sent. Restricted person outside the table: not sent. Otherwise sent, `not_checked` |
| allows | allows | sent, and the outcome is reported |

Music keeps its two kinds: quiet (pause, stop, mute, volume down, a set volume: sent first, told afterwards) and the rest
(asked first; kernel down = sent, `not_checked`).

How a refusal reaches the person: the screen gets 403 with a plain sentence; a spoken turn says it; the brain's tool returns
an error result with `status: refused`. A refused music play does not fall back to a house speaker.

**Flag off is main plus #2716 exactly:** the adults-only check, a flag read, no kernel call; all 103 scenarios send what an
export of that commit (c99cae47f) sent (`tests/fixtures/actions_as_on_main.json`, never captured from this branch). With the
doors on and the kernel allowing, the outbound calls are the same.

## 3. Music: who may [code; `labs/zoe-os/zoe_os/music_door.py`]

Anyone on the roster and the shared panel may control the music. Not on the roster: refused. The point is the record.

## 4. Home control: who may use each device is a SETTING [code; `labs/zoe-os/zoe_os/home_door.py`, `services/zoe-data/action_doors.py`, `home_devices.py`]

Owner's standing rule (2026-12-01): "permissions for individual items will be determined by settings, so it stops holding
everything up, and that way if someone wants to allow children and guests to adjust the temperature they can". It replaces the
fixed two levels of 2026-11-23 (which stay the DEFAULTS). The kernel never takes the verb's word for what a thing is: for
everyone but an adult the target id must be able to BE the verb's kind (its own domain says so, or it is a `switch.*` /
`input_boolean.*`, which the household may call anything). `light.on.everyone` aimed at a lock id, an id with a domain neither
table knows, or no id, is adults only (`fits`, the same in `home_door.py` and `action_doors.py`). A scene's, script's or
automation's target crosses as `<domain>.any`.

| Who is asking | Level | May control |
|---|---|---|
| a signed-in adult member; the panel while an adult's VERIFIED VOICE SESSION is open on it (the kernel is asked as that adult, and its own roster must say she is one) | FULL | everything |
| a child on the roster | `household` | what the one rule allows on a device set `household` or `everyone` |
| a guest member, the bare shared panel, a voice nobody recognised | `guest` | what the one rule allows on a device set `everyone` |
| an id that is not on the roster | nobody | nothing |

**Who the caller is, decided once** (`home_opening.decide`; the kernel ask and its kernel-down fallback, the adults-only
check and the settings writes all call it; `secure` = the command could open the house):

| This turn (in order; the first row that applies) | Asked as | Openings (lock, cover, valve, alarm) | Non-secure adults-only (heating) |
|---|---|---|---|
| A member's OWN authenticated session (their phone / desktop / member token, not the panel or kiosk account), by voice or touch | that member | yes if an adult (as main) | yes if an adult; a child: their own level |
| Adult voice-verified this turn (any session or none) | that adult | yes | yes |
| Fresh adult PIN + touch (their signed-in record) | that adult | yes | yes |
| Fresh adult PIN + voice identified as nobody | that adult (the panel for an opening) | no | yes |
| Voice identified this turn as a named guest (whatever is open) | the panel (guest level) | no | no |
| Voice identified this turn as a child / another non-adult member | that speaker (their level) | no | no (unless the device is set for them) |
| Voice-only session (no PIN) + voice not verified as that adult | the panel (guest level) | no | no |
| Touch / typed with no voice inside an adult's voice session | that adult (as on main) | yes | yes |

A voice claim on a member's own session does not change whose session it is (as on main: a known limit). The voice inputs come from one per-turn note (`home_opening.note_voice_turn`, set by `routers/voice_tts`) that only the
HOME door reads; every other door (music included, it is live) sees exactly main's shared actor. Kernel down: an opening is
refused for everyone (`unavailable`); the rest follows the table above. Pinned cell by cell by
`tests/test_home_temperature.py::test_the_table`.

**What a device IS and WHO may use it is an admin's to set** (table `home_devices`, alembic 0085; one row per entity id):

| Fact | Values | With nothing set |
|---|---|---|
| `kind` | light, fan, plug, heating, media, cover, lock, other | the entity's own domain (`climate.*` is `heating`); a `switch.*` / `input_boolean.*` is `other`, never guessed from its name |
| `who` | everyone (guests and the bare panel too), household (members, children included), adults | a light (a switch called a light included): everyone. Everything else, the heating included: adults |

Two rules no setting gets round (applied on every read and every write, so a hand-edited row cannot get round them; the
integrity rule that what opens the house needs a verified adult): an entity whose own domain is a lock, an alarm panel, a
cover or a valve IS that; a lock or a cover (by domain, or a switch the household MARKED as one, such as a relay on a garage
door) is ALWAYS adults. It is its own table, not columns on `room_devices`: a device in no room must be settable, and a room
edit deletes and re-inserts that room's rows. A device can only be SET to a kind the home door reads it as (`kind_choices`:
its own domain's kind, or any kind for a `switch` / `input_boolean`; a lamp is a light, a vacuum is `other` and adults only),
and the screens offer exactly those. Each save is ONE statement (`home_devices.UPSERT`; a room move `rooms.MOVE_DEVICE`): on
the production database every statement commits on its own, so a delete-then-insert had a moment with no saved setting (read
as the kind's default) and an interrupted one lost the row; a failed read of the table makes every device adults.

**The one table and the one rule.** `RESTRICTED_MAY` is one line of `<kind>.<act>` anyone but a full adult may EVER do: on,
off and set of a light, fan, plug, the heating, a media player and an `other` device (set = a brightness, a temperature, a
mode, a fan speed, a volume), `media.quieter`, `scene.lights`, and CLOSING a lock or a cover (`lock.close`, `cover.close`).
Of a lock or a cover only closing, never `open`, never a scene Zoe has not proved lights-only, never anything that names no
target. **Securing the house is everyone's** (`CLOSE_FREE`, switch-on rehearsal 2026-12-06): a secure command is `close`
exactly when its service is in `home_opening.CLOSING` (lock, close a cover / garage / valve, arm an alarm, stop a cover), and
that is open to a child, a guest member, the bare panel and an unidentified voice whoever the device is for (a lock or a cover
is always `adults`, so its setting can never open it to them) -- the same callers main lets lock, close and arm with the door
off. Unlocking, opening and disarming stay an identified adult's whatever is set; someone not on the roster is refused
`unknown_person` for a lock as for a lamp. Pinned by `tests/test_home_closing.py` against the real kernel. A lights-only scene or script is asked as
`scene.lights.<who>`: `<who>` is the STRICTEST setting among the lights it turns on (`home_runnables.light_members`; a member
it cannot list makes it `adults`), so a scene is never a way round a lamp kept for adults. Several devices in one spoken
command are all asked before any is sent (`home_control.ask_all`): one refusal and none is switched; an area or a group is
`unseen.open`, an adult's only. A command is allowed when its `<kind>.<act>` is in that line AND
the device's setting opens it to the asker (`open_to(actor, level, kind, act, who)`: `everyone` to both levels, `household`
to a child); a speaker's quiet stops (`QUIET_FREE`: pause, stop, off, turn down, mute) and closing a lock or a cover
(`CLOSE_FREE`) are open whoever it is for. The same
lines are in `labs/zoe-os/zoe_os/home_door.py` (the kernel decides with them) and `services/zoe-data/action_doors.py` (used
only while the kernel cannot be asked, and then at the STRICTEST level, `guest`); `tests/test_os_shadow_contract.py` compares
the two verb by verb, at both levels.

**How the kernel gets kind and who.** As CLOSED CODES inside the verb, `<kind>.<act>.<who>` (`light.on.everyone`,
`heating.set.household`). Nothing else about the device crosses: the target is the entity id, as before.
`<cover|lock>.*.<everyone|household>` are not verbs, so an ask that claims one is a protocol fault the kernel rejects before
reading or writing anything. Several devices in one command carry the STRICTEST setting among them.

**Setting it** (`GET /api/rooms/devices`, `PUT /api/rooms/devices/{entity_id}` with `kind` / `who` / `room_id`): read by a
member or the panel; SET ONLY BY AN ADULT identified on that request as strongly as for opening the house
(`routers/rooms.require_adult` -> `acting_adult` -> `home_opening.full_adult`): an adult signed in on their own device, or THE
PANEL while an adult's verified voice session is open on it (`voice_session.active_member`; the session closes
`ZOE_VOICE_SESSION_TTL_S`, default 120 s, after the last verified turn, and exists only with `ZOE_VOICE_SESSION` on). A device
token, even one bound to an adult, is the panel and nothing more. The check is the route's dependency, so it runs on EVERY
write: a session that closed since the screen was drawn changes nothing. The bare panel, a guest, a child and an expired
session get the same screen read-only with one line: "Say “Zoe, it’s me” or sign in to change these." With the door on a
change is asked first as `device.set.<kind>.<who>`, AS THAT ADULT (the kernel refuses the bare panel and records who changed
which device), and is never made while the kernel cannot be asked.

**Two interfaces, one API.** It is all picks, no typing, so THE PANEL does it: Settings > Manage rooms > Set up devices (in
`touch/home.html`, touch-sized chips for room, what it is, who may use it). The PHONE page `setup-home.html` is the second way
in (the code on that screen, "Use my phone"; sign in as an adult). Both redraw from the server's answer and send one field per
write. A room's rows on the panel carry a small "adults" mark on an adults-only device when the viewer is not a full adult and
the home door is on. Room NAMES are picked from the panel's list when a room is created, as before; RENAMING a room (typed) is on
the phone page (one `PUT /api/rooms/{id}` with the name, offered only when `can_edit`). There is no voice "rename the room"
intent. EVERY ROOM WRITE (create, rename, delete, set or remove a room's devices) goes through ONE dependency,
`routers/rooms.require_room_editor`, asked on every write: with the home door ON (`ZOE_OS_HOME=kernel`) the same adult check
as the device PUT (a child, a guest, the bare panel or an expired voice session: 403 with the one sentence); with them OFF,
main's rule exactly (any signed-in member, never the panel). Reads are unchanged. A refused write on the panel reloads the
screen: read-only with the server's line when the viewer can no longer change anything, else "nothing was changed" (the
kernel could not be asked).

**A per-person grant would plug in at ONE place**, `open_to` (in `home_door.py` and, the same lines, `action_doors.py`), which
the rule calls with the acting person and their level. `everyone` includes people nobody has identified, which is why a lock or
a cover can never be set to it (closing one needs no setting: `CLOSE_FREE`).

**Flag off, none of this restricts anyone**: the table is stored and shown, the page says "Not switched on yet", and who may
switch what is main plus #2716 exactly (only opening the house is adults-only).

**A refusal says where to change it**: "That one needs a grown-up, so I haven't done it. An adult can allow it in the device
settings."

**The temperature** (an air conditioner, the heating; `smart_home_service`, `skybridge_service`; record in
`services/zoe-data/AGENTS.md`): a temperature, a change, a mode or a fan speed is `heating.set.<who>` (turning the heating on or
off is `heating.on` / `heating.off`), so the device's setting decides as for every other device. Kernel down: not SECURE, so a
full adult's change is sent `not_checked`; anyone else only on a device set `everyone`.

**What the data model knows.** Classes: yes (the entity id's domain). Rooms: the room table (a panel's room, and each device's
room, set on the panel or the phone) resolves "the light" at that panel and "set the bedroom to 21"; there is no link from a
member to a room, so "a child's own room" cannot be used and is not part of any setting. A TYPED request on a panel carries its
panel id, so it is always room-scoped. A SPOKEN one is room-scoped only with `ZOE_ROOM_VOICE` on (default off): the voice lane's
stored context carries no panel id, and with the flag the resolver reads the panel that heard the turn
(`skybridge_service._room_eids_for_context`); with it off a spoken "turn on the light" has no room and asks, as before.

## 5. What crosses the socket and reaches the log [code]

One ask per command: `door_ask` with `area=music` or `home`, the verb (a closed code), the acting member's id (or
`via=panel`), the speaker's or entity's id, `household`, and the actor's erase stamp. Never a track, an artist, a search, a
device's friendly name, a room, a scene's name or a brightness. A scene's, a script's and an automation's id IS the name
someone typed for it, so for that class the target is the closed code `scene.any` / `script.any` / `automation.any`: the
record says who ran a scene, not which. One log line:
`ZOE_OS_ACT area=music|home verb=... decision=... reason=... ask_ms=...`.

## 6. Switch-on (owner steps; nothing here is done by the PR)

1. Deploy in this order: the migration (0085), **the kernel unit restarted on this code** (an older kernel has neither area),
   **the Home Assistant bridge image rebuilt and restarted** (an older bridge refuses a mode, fan, preset or swing setting:
   only the new one maps them, and checks a value against the unit before calling Home Assistant), and only THEN the flag
   (step 4).
2. The roster current, with roles. Only a member STATED as an adult has full control; a member STATED as a child is `household`;
   a guest and a member whose role is not stated are `guest`.
3. Set up the devices (panel > Settings > Manage rooms > Set up devices, or the phone page; an adult signed in or verified by
   voice): call each wall-light switch a Light, put each device in its room, and choose who may use each one (the air
   conditioner / heating defaults to Adults only; pick The family to let children change it, Everyone for guests too).
4. `ZOE_OS_MUSIC=kernel` and / or `ZOE_OS_HOME=kernel` in zoe-data's environment, then a zoe-data restart.
5. Live check with a demo adult and a demo child: the child turns a light on (allowed) and tries a plug and the heating
   (refused, "an adult can allow it in the device settings"); an adult sets the heating to The family and the child's
   "a bit warmer" now works; the child LOCKS a test lock (allowed) and tries to unlock it (refused); an adult unlocks it
   (allowed); stop the kernel unit and try the unlock again (refused, nothing sent) and the child's lock (still sent); with
   it still stopped, the child's light still works, the child's heating (set The family) is refused,
   the adult's heating still works, and turning a light off and pausing the music both happen at once.

6. Temperature proof on a real unit, leaving it as it was found: read the unit's current state first (mode, target, fan);
   change the target by ONE step (as an adult, then as a child with the setting at The family); poll the target for up to
   about 10 seconds until it shows the new value; a unit that answers `unavailable` on the first try (an idle unit can) is
   retried once, never more; then RESTORE exactly what was read (target, and mode if a mode was tried). A unit may report no
   temperature unit and no `hvac_action`, and in dry or fan mode no target at all: the proof must not depend on them.

Turn off: remove the flag (or set `off`), restart zoe-data.

## 7. Not done, not proven

* Not run live; the voice replay for the spoken music and home paths ran at landing.
* A spoken command that names several devices ("all the lights", "turn everything off"): its QUIET commands (a light or a
  speaker turned off) are sent first, without waiting on the kernel; the rest are then asked, all of them BEFORE the first
  of them is sent, and one refusal sends none of the rest. Devices already turned off stay off, and the reply is the refusal.
  An ask that times out in that pass still proceeds unchecked, as any single command does.
* A send to the house that timed out after the request left, or was cancelled mid-flight, may have landed: it is not
  reported `failed`. The ask is left open and the kernel closes it `uncertain` at its next start.
* Some music functions catch every error and answer "failed": a refusal there is said as a failure, not as the sentence
  (the command is still not sent).
* No settings screen for levels (section 4).
