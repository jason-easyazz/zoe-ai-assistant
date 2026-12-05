---
type: record
title: "Generative interface for Zoe: synthesis (2026-12-01)"
description: "The joined conclusion of the four-report generative-interface review: code-held data, a closed catalog, seven ordered steps, and what stays out."
tags: [generative-ui, synthesis, roadmap]
timestamp: 2026-12-01T00:00:00Z
---

# Generative interface for Zoe: synthesis of the full review (2026-12-01)

Owner prompt: "Samantha had a generative interface on her OS", and the worked cases "planning a trip with a user" and "showing
options of restaurants for the evening".

This file joins four reports written the same day. Each carries its own sources and its own "not verified" list:

- `generative-interface-review-1-landscape-2026-12-01.md` (the film's interface per its designers; what shipping systems do)
- `generative-interface-review-2-zoe-today-2026-12-01.md` (what the panel and desktop show today, with file references; the
  two scenarios walked through)
- `a2ui-deep-dive-2026-12-01.md` (A2UI against Zoe's card format)
- `mcp-apps-generative-ui-comparison-2026-12-01.md` (MCP Apps, a pattern guide, an agent that writes its own interface)

Nothing here is built or decided. Standing owner decisions it works inside: hand-built cards stay and Zoe composes a card only
where no built screen exists; the panel is voice first, touch second, no keyboard; complex input and sign-ins go to the phone;
nothing runs model-written code; local and private; the small local brain is fixed.

## 1. What the review found

**The film.** What its designers describe is not a screen that invents layouts. It is a screen that recedes: voice leads, the
look is warm and calm, there is no face, no floating text, no clutter, and the screen is used rarely. Nothing found says what
appeared moment to moment, and handwriting-like text is not supported by the sources read. So the bar is restraint and fit,
more than generation.

**The field.** Systems where the model writes whole pages need the largest cloud models, take up to a minute or more, and
people still rate hand-built pages above them. In a study with real users, generated interfaces beat plain chat by 51% to 41%,
far less than in controlled ratings. Home assistants with screens use built or templated cards. The "no app" devices failed
on speed, reliability and usefulness. For small models, forcing valid structure makes a card well-formed, not correct.

**Zoe today.** The panel is mostly hand-built stages; a voice turn moves to one or lands on plain text. Text does appear as
she speaks, but the answer drifts home after about ten seconds and nothing brings it back. The composed-cards work (#2758,
draft, off) in its only working mode rearranges the reply's own words into building blocks: no model runs, no data is bound
from a source, the card cannot update, cannot be tapped to choose, and dies with the turn; the brain is not told what is on
screen. Maps and charts exist for desktop chat only and are not available to voice turns or drawable on the panel.

**The protocols.** They are layers, not rivals. AG-UI carries events (the chat already uses it). Cards are for what Zoe
composes; her own format is cheaper for the small model than A2UI's and already has the privacy, permission and expiry rules
A2UI lacks; the one idea to take is a stable identity per card with small data updates. MCP Apps is for screens a developer or
connector wrote in advance, shown in a sealed frame: worth a lab trial on the desktop only.

## 2. What "generative" should mean for Zoe

Three tiers, cheapest and safest first. Each answer uses the lowest tier that fits.

1. **Built screens** (today): calendar, lists, reminders, timers and the rest. Fast, consistent, learned once.
2. **Templated cards, bound by code** (new): for answers whose shape is known but has no screen, such as "a set of options",
   "a comparison", "a plan with days", "a total". Code holds the found data and fills the card; no model is involved in the
   layout. This is the tier the trip and restaurant cases need, and it is the missing middle.
3. **Composed cards** (#2758, extended): for the long tail. The model picks building blocks from the closed set under a
   grammar; code fills every value; a validator rejects anything else. Never model-written code.

Around all three: a calm idle screen, a clear line for what Zoe is doing while she works, and cards that stay, update and can
be asked for again.

## 3. The two worked cases

**"Where could we eat tonight?"** Zoe searches, code keeps the found places in a short-lived store, and a templated Options
card shows name, kind of food, distance, price level and hours. "The second one" or a tap resolves in code against what is on
screen. Sources are shown. Directions or a booking link go to the phone. Pictures appear only if fetched and cached by the
box, never loaded by the panel from the web.

**Planning a trip over several conversations.** Needs one more thing than the restaurant case: a plan that persists. The
smallest version is a typed list on the existing lists store (so sharing, forget and the kernel already apply), shown as a
Timeline card with a running Total, updated in place as the plan changes, and still there tomorrow. Web reading stays fenced:
after a web read in a turn, Zoe changes nothing in that turn, so "add that to the plan" is the next turn's act.

**Cooking from a recipe (owner, 2026-12-01).** "Find a recipe for this kind of pasta", or "here is what we have, give me some
options": Zoe shows options (the same Options card as the restaurant case), the person picks one, and Zoe turns the recipe
into a guided flow that prompts each step, offers a timer where a step names a time, and can be driven hands-free ("next",
"repeat that", "how much flour?"). This joins three things already in Zoe rather than adding a new engine: the Options card,
a guided flow (the routines store already has ordered steps, tick, skip and one-off lines), and timers. Two points make it
realistic on the small brain. First, most recipe pages carry a machine-readable recipe (ingredients, ordered steps, times), so
code can read the steps without the model; the model is the fallback for pages without one, under a grammar, and every
quantity shown must be traceable to the page. Second, step times are found by code and offered as a button and a spoken
offer, never started unasked. Care: recipe text is web text, so the fence holds (reading and setting up the flow are separate
turns: "shall I set this up to cook now?" then "yes"); the source stays on screen; nothing is invented into a recipe; a
child's level applies to anything that turns an appliance on. New pieces beyond the two cases above: a recipe reader, a
one-off guided flow shown as one step at a time, a step-with-timer block, and spoken prompts that wait for the cook.

Missing for both today: the found-options store, the Options / Table / Timeline / Total building blocks, a card identity with
an update frame, the code resolver for "the second one", telling the brain what is on screen, and a phone hand-off card.

## 4. Order of work (proposal)

| Step | What a person would see | Model involved? | Voice replay needed? |
|---|---|---|---|
| 1. "Show that again" and answers that stay until dismissed | The last answer comes back when asked | No | Yes |
| 2. Land #2758 in its current mode after a replay and a look on the real panel | Wordy answers laid out, not a wall of text | No | Yes |
| 3. Templated tier: found-options store + Options card + "the second one" | Restaurant case works | No | Yes |
| 4. Table, Timeline, Total building blocks; plan as a typed list | Trip case works | No | Yes |
| 5. Card identity + update frame | A card changes in place | No | Panel only |
| 6. One look: shared tokens and motion across built, templated and composed cards | Everything looks like one product | No | No |
| 7. A plain line for what Zoe is doing while she works | "Looking up places near you…" | No | Yes |
| 8. Brain knows what is on screen | "That list you showed me" works | Yes (context) | Yes, highest risk |
| 9. Model-chosen layout for the long tail (composer under a grammar) | A fitting card where no template exists | Yes | Yes |
| 10. Chart and map without web tiles; phone hand-off card | Trends, places, and "finish this on your phone" | No | Panel only |

Lab trials alongside, not on the panel: MCP Apps host on the desktop with five break-out attempts; the 20-answer test of
Zoe's format against an A2UI-style subset.

Steps 1 to 7 need no model work at all, which is the main finding: most of the distance to the "Her" feel is ordinary
interface work on staying power, fit and calm, and it is all within the small model's limits because the model is not asked
to do it.

## 5. Risks to hold onto

- A late or wrong card is worse than none. Measure time-to-card and correctness before widening anything.
- Web text and pictures on a household screen: keep the fence, cache pictures on the box, show sources, respect the child rule.
- Privacy: found data and plans follow the existing rules (which panel, who is recognised, expiry with the session).
- Consistency: three renderers share one catalogue today; fix that before adding building blocks.
- Step 8 changes what the brain is told on every turn; it needs the full replay and its own review.

## 6. Housekeeping found on the way

Stale or contradictory: a flag described as on in docs but off by default in the registry; A2UI's "candidate" status; a plan
section that assumes the proactive spoken brief the owner turned off; a component file that still names a retired agent; a
tool list that advertises map and chart on the panel, which cannot draw them. These belong in the documentation clean-up.

## 7. Not verified

How any of this looks on the real panel; live flag values; time-to-card on the box; whether the brain sidecar has panel
display tools; parts of the MCP Apps and A2UI specifications read only through summaries; every vendor number in the landscape
report.
