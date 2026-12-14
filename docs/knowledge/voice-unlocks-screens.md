---
type: Design
title: A verified voice unlocks the screens you tap (ZOE_VOICE_SESSION_SCREENS, flag-dark)
description: While an adult member's verified voice session is open on a panel, the screens tapped on THAT panel (Contacts, Lists, Calendar and Day, Reminders) show that member's own things, read-only, through an opaque per-session voice grant; sign-in shows the PIN pad at once with the likely name picked; "show me my contacts" opens the Contacts screen. Allowlist, what it never does, every event that ends it, the flag, the tests, and what is left for later.
tags: [voice-path, auth, touch-ui, zoe-data, flag-dark, voice-session]
timestamp: 2026-11-29T00:00:00+08:00
---

# A verified voice unlocks the screens you tap

Owner decision (2026-11-29), after Zoe recognised him by voice and read his contacts aloud, then asked him to sign in
when he tapped Contacts, with no PIN pad in sight. Builds on [the voice-verified panel session](voice-verified-session.md).

## Owner's words: true when done

1. I say something to Zoe, she knows it's me, and then I tap Contacts: I see my contacts. No sign-in.
2. The same for Lists, Calendar / Day and Reminders, for as long as my voice session lasts (it does not get longer because I tap).
3. In that window I can look by tapping. Changing something by tap needs my PIN, except ticking or editing items on a household list, which anyone at the panel can already do (the fridge rule).
4. When Zoe does ask me to sign in, the PIN pad is right there with my name already picked. I type my PIN and I'm in.
5. "Show me my contacts" opens the Contacts screen (and reads them, as before). "Who is ..." just answers.
6. My child, a guest, a friend Zoe knows by voice, or a voice she does not know: tapping still shows "Sign in". Never my things.
7. When I say "lock", when the session times out, when someone else speaks, or when someone else is recognised, my things leave the screen at once and it goes back to Home. They also leave on time if the panel loses its connection to Zoe.
8. My voice never unlocks the house, payments, settings, Zoe's work board, voice/face enrolment or forgetting, and never someone else's data.
9. A phone or another panel that somehow got the grant can do nothing with it.

## Mechanism

- **Grant (server, `voice_session.py`).** When the screens flag is on and a verified voice session is open for a
  POSITIVELY ADULT member (`manner_block.is_adult`, the same test home control's two levels use: a child role or kid
  mode, a guest, a named guest without an adult account, the sentinels, an unknown account and a failed lookup are all
  NOT adults), the session's `open` / `renewed` frame carries `grant`: an opaque `secrets.token_urlsafe(32)`, minted
  once per session (bound to the panel id, the member id and the session's generation at open) and resent unchanged on
  renew. The frame goes to `panel_<id>` only (`send_to_panel`, never the `all` fallback). The grant lives only inside
  the session record: when the session closes for any reason the grant is gone with it.
- **Request (server, `auth.get_current_user` -> `voice_grant.upgrade`).** A request carrying `X-Voice-Grant` becomes
  the member ONLY when ALL hold, checked at request time, fail closed on any doubt or error: the flag is on; the request
  is NOT relayed; the request's own principal is a plain guest (the kiosk's guest session or device token; never a
  degraded or unauthenticated-override principal; a member session is never replaced); method is `GET`; the matched
  route template is on the allowlist below; the grant matches the OPEN, unexpired session of some panel; the request
  proves it IS that panel (`panel_principal.request_is_this_panel`: its kiosk credential names it, or its trusted
  address is that panel's registered address; never over the Cloudflare tunnel); and that member is still an adult.
  The member id comes from the server's session record, never from anything the page sends. The principal is
  `{"user_id": <member>, "role": "user", "voice_grant": true}`: member scope, never admin. Reading never renews the session.
- **Page (`touch/home.html`, `js/touch-voice-grant.js`).** The grant is held in memory only (never localStorage or
  sessionStorage). `apiGet` / `apiJson('GET', ...)` attach it while it is live, no member is signed in by PIN, and the open screen is one a
  person taps to see their things (Contacts, Lists, Day, Calendar, Reminders; the ambient Home never sends it);
  `sessKey()` includes it, so every paint is tied to it. On a `closed` frame or a different member, private content is
  cleared at once (`clearPrivate()`, which now also covers the Memories and Transcript check containers) and a private
  screen goes back to Home.
- **Sign-in at once.** Every "Sign in to see your ..." line is a button that opens the who + PIN card with the pad
  shown and a name picked (the open voice session's member, else the last member who signed in on this panel, kept as
  an id only). With no likely name the names and pad show together; the pad works once a name is tapped. The PIN is
  still required; the login endpoint is unchanged.
- **"Show me my contacts".** For the navigation phrases only (`intent_router.is_contacts_navigation`: open / show /
  go to / bring up / take me to my contacts), after the spoken answer the panel gets a `voice_screen` frame
  (`{panel_id, screen: "person"}`) on its own channel and switches screen in-page (a reload would drop the grant); if
  no socket took it, a `panel_navigate` to `?domain=people&screens=1` is the fallback. The page maps `?domain=people` to
  Contacts ONLY when the navigation carries `screens=1`, which the server adds only with the flag on
  (`voice_tts._screens_nav_param`, also on the Skybridge `people` navigate): the page's flag channel. Flag off = no param =
  Home, as main.
- **Expiry always reaches the panel, in order (flag on only).** Whoever notices a session past its TTL (a grant read, a scan
  of every panel, a status read, the timer) closes it in `_expire`, which puts its `closed` frame in that panel's outbox at
  once; every later frame queues behind it and one sender drains it (`_drain`), so an old close never lands after a new
  open. A turn that notices it sends the close itself, before its own open. Each frame carries `session` (the session's
  own id, not the grant), and the executor and the grant holder drop a `closed` for a session the page is not showing.
  Flag off: `_expire`, the timer and the frames are main's (no outbox, no `session` / `expires_in_s` field).
- **Late answers.** Every read the grant newly authorises paints only for the session it started under: Contacts links and
  linked-person opens also check the contact is still the one shown; list items check the session too.
- **Logs.** A refused grant logs a closed reason code only (`VOICE_SESSION event=grant_refused reason=<code>`): never the
  member, the panel, the grant or a score.

## The allowlist (GET only, exact FastAPI route templates)

`/api/people/`, `/api/people/{person_id}`, `/api/people/{person_id}/relationships`, `/api/calendar/events`,
`/api/reminders/`, `/api/lists/{list_type}`, `/api/lists/{list_type}/{list_id}/items`. Each of these filters its rows to
`user_id = <the principal>` plus `visibility = 'family'` (calendar also `busy`), so the member sees their own rows and
what any household member sees.

## What it may never do

Any write (POST / PUT / PATCH / DELETE); any route not listed (settings, admin, Zoe's work board, payments, security,
biometrics / enrolment, forget, memories, notifications, home control, music); another member's rows; replace a PIN
session; work for a child, guest, named guest or sentinel; work from another panel, a phone, a relayed request or the
tunnel; work with the flag off (the header is ignored, nothing is minted or sent: byte-for-byte main).

## Every event that ends it

The voice session closing: `timeout` (TTL after the last VERIFIED turn), `lock`, `close`, `unverified_voice`,
`no_verdict`, `different_voice`, `consent_revoked`, `voice_profile_deleted`, a zoe-data restart. Also, at request
time: the member no longer counting as an adult, the flag going off. On the PAGE, without any frame: the server-given
deadline (`expires_in_s` in the open / renewed frame: the seconds the session has left, so no clock comparison; only a
newer frame moves it) passing, the push socket closing, being replaced or stopped (`zoe:push-closed` /
`zoe:push-dropped`), and a reconnect (the `connected` hello). Each clears the grant and private content and goes Home.

## Tests (each names its negative control)

- `services/zoe-data/tests/test_voice_grant.py`: grant dies at expiry, on lock, on an unverified voice, on another
  member's verified voice, on consent revoke; a tap does not renew; panel A's grant is refused from panel B and with no
  panel identity; a child, a guest, a named guest and the sentinel get none; a non-GET, a non-allowlisted GET and a
  relayed request are refused; flag off = header ignored and nothing minted; the user is the server's even when the page
  sends another id; another member's private row is not returned by the real people route; "show my contacts" pushes
  the screen frame and "who is X" does not.
- `services/zoe-ui/dist/test_touch_voice_grant.js` (CI: `services/zoe-data/tests/test_touch_voice_grant_harness.py`):
  the grant is held in memory and attached to reads; the page clears private content at once on close and on member
  change and leaves a private screen; the pad shows at once with the name preselected; the `people` domain lands on
  Contacts; a `voice_screen` frame opens Contacts.

## Left for later

Writes by tap inside the window (they still ask for the PIN, except household list items under the fridge rule, unchanged from main); other screens (Memories, Timers/Alarms, Settings, Zoe's
work, Music); keeping the grant across a page reload; a crowded-room check (the server still has no signal for a second
person in the room, the same open problem as the voice cards).
