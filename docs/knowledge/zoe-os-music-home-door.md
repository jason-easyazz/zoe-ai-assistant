---
type: Reference
title: Zoe OS music and home-control doors - a member's ACTION asks the kernel at the one sender
description: ZOE_OS_MUSIC=kernel and ZOE_OS_HOME=kernel (both default off). Two action areas, nothing stored. Every path to Music Assistant and to Home Assistant, the one sender of each, what is asked first, what is sent first and told afterwards (stop, turn down, lights off), what is never done unchecked (locks and covers, anything whose reach is unknown), home control's TWO LEVELS and the one table the restricted level is held to, what crosses the socket, and the switch-on steps.
tags: [zoe-os, kernel, music, home, home-assistant, levels, door, safety, flag-dark]
timestamp: 2026-11-28T00:00:00Z
---

# Zoe OS music and home-control doors

**Status 2026-11-28: built, flag-dark (`ZOE_OS_MUSIC` and `ZOE_OS_HOME` unset = `off`). Nothing on this page is live.** These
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
(provider set-up, a read, automatic work, a task of a turn that already noted). Voice turns from the panel's device token
act as THE PANEL even when the voice names a member (the scope member can be a bound or recent session, not the speaker), so
a child speaking at the panel is held to the panel's rule. Since 2026-11-28 that is the same rule (one restricted level), and
an ADULT whose verified voice session is open on the panel is asked about as that adult (section 4).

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
| **Quiet** | a light, a listed light switch or a media player turned OFF (a media player's turn-off, pause or stop) | **sent first, told afterwards**: never delayed or refused. Both are in the restricted table, so this lets nobody past it |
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

## 4. Home control: TWO LEVELS, one table [code; `labs/zoe-os/zoe_os/home_door.py`, `services/zoe-data/action_doors.py`]

Owner's rule (2026-11-23): "treat kids and guests the same and fully logged in adults as full control".

| Level | Who | May control |
|---|---|---|
| **FULL** | a signed-in adult member; the panel while an adult's VERIFIED VOICE SESSION is open on it (the kernel is asked as that adult, and its own roster must say she is one) | everything |
| **RESTRICTED** | a child, a guest, the bare shared panel, a voice nobody recognised | only the restricted table |
| nobody | an id that is not on the roster | nothing |

**The restricted table** is ONE line, `RESTRICTED_MAY`, built as a default the owner has not confirmed yet:

| Verb | What it is |
|---|---|
| `light.on`, `light.off`, `light.set` | a light on, off, toggled, its brightness or colour |
| `lightswitch.on`, `lightswitch.off`, `lightswitch.set` | a SWITCH THE HOUSEHOLD HAS LISTED AS A LIGHT, on, off, toggled |
| `media.off`, `media.quieter` | a media player off, paused, stopped; turned down; muted |
| `scene.lights` | a scene or script Zoe has READ and whose every step names a light and nothing else |

Not in it: anything secure (locks, covers, garage doors, alarm panels), heating and cooling, plugs and every switch not
listed as a light, a speaker started, turned up or set to a level, any other scene or script, every automation, and anything
that names no target ("everything", an area, a group). To change what children and guests may do, change that line in
`labs/zoe-os/zoe_os/home_door.py` (the kernel decides with it) and the same line in `services/zoe-data/action_doors.py` (used
only while the kernel cannot be asked); `tests/test_os_shadow_contract.py` fails if they differ. There is no per-child
setting any more: `home-levels.json`, `home_level.py` and the `level.set` verb are removed.

**A switch that is a light.** Home Assistant's `switch` domain is a wiring fact: a wall light on a smart switch is a
`switch.*` entity, and so is a heater or a pump. A switch is restricted-level only when it is LISTED, in zoe-data's environment:

```bash
ZOE_HOME_LIGHT_SWITCHES=switch.<one>,switch.<another>,input_boolean.<a helper light>
```

Empty by default (then no switch is a light, and a child cannot switch a wall light that is a `switch.*`). Only `switch.*` and
`input_boolean.*` ids count; anything else in the list is ignored. It is an explicit list on purpose: Zoe's guess from a
device's name decides what she calls a thing, never who may switch it.

**How a command gets its verb** (`action_doors.home_command`): only a command that is exactly a restricted kind gets a
restricted verb. Every entity it names must be a light (or every one a listed light switch, or every one a media player),
named one by one, with a listed (domain, service) pair. A lamp and a plug in one command is `other.set`; an area or "all" is
`other.open`. An adult's scene is not read (no extra call to the bridge) and is asked about as `scene.open`.

**What the data model knows.** Classes: yes (the entity id's domain). Rooms: only for PANELS (a panel's room and its devices,
used to resolve "the light" at that panel); there is no link from a member to a room, so "a child's own room" cannot be used
and is not part of the levels.

## 5. What crosses the socket and reaches the log [code]

One ask per command: `door_ask` with `area=music` or `home`, the verb (a closed code), the acting member's id (or
`via=panel`), the speaker's or entity's id, `household`, and the actor's erase stamp. Never a track, an artist, a search, a
device's friendly name, a room, a scene's name or a brightness. One log line:
`ZOE_OS_ACT area=music|home verb=... decision=... reason=... ask_ms=...`.

## 6. Switch-on (owner steps; nothing here is done by the PR)

1. This change deployed and **the kernel unit restarted on it** (an older kernel has neither area).
2. The roster current, with roles. Only a member STATED as an adult has full control: a child, a guest and a member whose role is not stated are all the restricted level.
3. Confirm the restricted table (section 4), and list the switches that are lights in `ZOE_HOME_LIGHT_SWITCHES`.
4. `ZOE_OS_MUSIC=kernel` and / or `ZOE_OS_HOME=kernel` in zoe-data's environment, then a zoe-data restart.
5. Live check with a demo adult and a demo child: the child turns a light on (allowed) and tries a plug and the heating
   (refused, "needs a grown-up"); an adult unlocks a test lock (allowed); stop the kernel unit and try the unlock again
   (refused, nothing sent); with it still stopped, the child's light still works and the plug is still refused, the adult's
   heating still works, and turning a light off and pausing the music both happen at once.

Turn off: remove the flag (or set `off`), restart zoe-data.

## 7. Not done, not proven

* Not run live; the voice replay gate has not been run (the spoken music and home paths are touched).
* A spoken command that names several devices ("all the lights") is asked per device: a refusal part-way leaves the earlier
  ones done.
* Some music functions catch every error and answer "failed": a refusal there is said as a failure, not as the sentence
  (the command is still not sent).
* No settings screen for levels (section 4).
