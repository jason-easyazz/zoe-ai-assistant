---
type: Reference
title: Keep trying a device that is not connected (ZOE_HOME_KEEP_TRYING)
description: A spoken or typed command for a home device that reads unavailable is kept for a few minutes, sent when the device comes back, confirmed from its own state, and the requester is told how it ended. What is kept, what calls it off, who may, how the ending is told, and what is not covered.
tags: [home, home-assistant, voice-path, flag-dark]
timestamp: 2027-01-02T00:00:00+08:00
---

# Keep trying a device that is not connected (`home_keep_trying.py`)

Owner decision 2027-01-02: "Keep trying". Device integrations drop out for minutes at a time, and people asked again and again.

**Flags.** `ZOE_HOME_KEEP_TRYING` (default off: today's replies, nothing kept). `ZOE_HOME_KEEP_TRYING_S` (default 300, clamped 30-900).

| Moment | What happens |
|---|---|
| The device is unavailable | "... isn't connected right now, so I haven't changed it. I'll keep trying for a few minutes and let you know." Nothing is sent, nothing is claimed |
| Several devices | the reachable ones act now; only the others are kept |
| The same request again | "I'm still trying"; it is not stacked and the time is not extended |
| The same request from somebody else | theirs is the one kept: their permission is judged, they hear the ending. The earlier person is not told |
| Another command for that device, from anyone who may send it | replaces the kept one (the one sender, `home_control.send`, drops it too) |
| "stop", "cancel", "never mind" | calls off what this person, or this panel, asked for. "Stop trying" and "cancel the heater" work from anywhere. Needs no permission: it only prevents something. A bare "stop" with music or a timer going also stops that |
| The device is back | permission is judged again, the command is sent once, then the device's state is read (up to 5 times). Only that state makes it "done"; otherwise "I can't tell whether it worked" |
| It is back, but the time ran out on the way to sending (judged last, right before the post) | "... came back too late, so I didn't turn it on." Nothing is sent |
| The time ends | "... still isn't connected, so I didn't turn it on. I've stopped trying." |

**Cost.** Nothing on the reply path but the permission ask (with the home door on, that is the door's own read and ask, per device). In the background, one read of one device every 10 seconds.

**Permission.** Asked when the command is given (with the Zoe OS home door on, that ask is closed as not sent, so the ledger shows
one extra ask) and again before it is sent: the member's account is read afresh, or the panel's credential is judged as at the start
of a turn; then the adults-only check and the home door decide as for any command. The task runs in the turn's own context, so the
action is the requester's.

**Never kept: locks, doors, covers, alarms**, in either direction. By the entity's domain, or a switch named like a way in
(`_way_in`, nothing read): the caller gets today's answer. By what the household calls the device (`home_devices`, a stored row):
read by the background task before it looks at the device at all, never on the reply path, so she has said she will keep trying and
then says "... isn't something I do later on my own". Both are judged again, with the device's name at that moment, before sending.
A kind that cannot be read counts as one.

**Telling.** At a panel: that panel's speaker queue (`voice_announce`, trigger `device_retry`, panel-scoped), the lane a timer's
ending uses. It answers something a person there asked, so it does not read `ZOE_PROACTIVE_SPOKEN`. In quiet hours, or when asked
away from a panel: a notification for the member. Nobody identified at the panel in quiet hours: kept in memory and said before the
reply to the next home command there. The same when a member's notification cannot be written: their last three endings, at whichever
panel they are next.

**Limits.** In memory only: a zoe-data restart drops what was pending, and nobody is told. A caller who could not be told later
(nobody identified and no panel token, such as a touch on the panel as a guest) gets today's answer. Scenes, the panel's own
control route and the brain's direct device tool are not kept. A queued line the panel's speaker does not fetch within its
lifetime (`ZOE_ANNOUNCE_TTL_S`) is not said again.
