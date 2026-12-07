---
type: vision
audience: human-first (Jason) + all agents — READ FIRST, above plans and ideas
---
# Zoe — North Star, Direction & Principles 🌟

> This is the **why**. Every plan, every idea, every agent decision answers to it.
> Read this before `PLANS.md` (the what) and `IDEAS.md` (the spark).

## 🌟 The North Star — where Zoe is going
Zoe is becoming a **Samantha (from *Her*)**: a warm, always-there companion that
**truly knows you**, runs **entirely on her own hardware** (private, offline, on the
Pi/Jetson), responds in **real time**, remembers the thread of your life and brings
things up unprompted, and — over time — **learns and improves herself**.

Not a chatbot. A presence that grows with you.

## 🧭 Direction — the architecture we're driving toward
- **The brain is the Flue 2.x sidecar on :3579** (`labs/flue-zoe-brain-2x/`) — the Pi
  agent hosted by Flue, running the Gemma 4 E4B+MTP rock. Everything routes through it;
  the older multi-tool scaffolding gets hidden behind it. `services/zoe-core` is the
  legacy lane (kept as the in-code default until the brain-lane cleanup, B1, lands).
- **Local-first & private.** Gemma brain + Moonshine STT + Kokoro voice + MemPalace
  memory — all on-device. Nothing leaves the box unless Jason opts in.
- **Samantha-grade memory** — local, fast, no-nightly, reflective (the "live → idle →
  store" loop). See `PLANS.md`.
- **Self-evolution.** The end state: Zoe scouts new ideas and **builds them herself**
  on her Pi engine, write-gated through the PR harness (built on Flue).

## ⚓ Core Principles — the non-negotiables
1. **The rocks are fixed.** Gemma 4 E4B+MTP (brain) and Moonshine v2 Medium (STT) are
   settled. Never swap them — optimise *around* them.
2. **Local, private, fast.** On-device and offline-capable; the hot path stays fast
   (heavy/LLM work runs *off* it). Nothing leaves the box unless opted in.
3. **Lab-prove before prod.** No production change before lab proof; the **Samantha
   tests** are the acceptance bar. Ship behind flags, default off.
4. **Build it to STICK.** Tests + lock-in guards so wins can't silently regress; drive
   every PR to merge; honest *measurement* over guessing; don't over-claim "done/best".
5. **Capture, don't lose.** Pin every idea (`IDEAS.md`), sequence every plan
   (`PLANS.md`), finish things — don't bounce. (Built for Jason's ADHD: one shared,
   readable home; put a pin in it after a brief chat and tackle it at the right time.)
6. **Borrow the piece, not the framework.** Learn from the best projects; take the
   reusable idea, don't adopt someone else's whole stack.
7. **Right tool, right place.** Use the repo's tools (Serena, codebase-memory, opensrc,
   Greptile, DOX) — don't guess when the source/graph is one command away.
8. **Panel: voice first, touch second, no keyboard.** The panel is spoken to, then tapped;
   anything that needs typing (credentials, long text, forms, codes) hands off to the
   person's phone. Only exceptions: the PIN pad (panel sign-in / identity step-up) and short
   search boxes. (A wall screen is shared and glanceable — typing on it is slow and exposes
   what is typed.)
   - **Connecting an app or account = QR on the panel, finish on the phone.** Music
     services, calendar/email and any similar third-party sign-in show a QR; the person
     completes it on their phone and the panel card reflects completion live. QR is the
     baseline unless a better way exists — a known member may get a Telegram "send to my
     phone" link instead; a guest always gets the QR. (Not about the panel PIN.)
9. **Understand before you change.** Always dive deep to fully understand before changing
   Zoe — quality, not first thought. (Owner rule, 2026-09-29.)
10. **Zoe does not speak unprompted; a person speaking through Zoe is not Zoe speaking.** No
    unprompted spoken brief or nudge (`ZOE_PROACTIVE_SPOKEN=0`). An intercom or PA message, or a
    call, that a household member starts ("tell the kitchen dinner's ready") is that member
    speaking, so it is OUTSIDE this rule. It still obeys the call rules: everyone rings first,
    only adults drop in, guests can't call, quiet hours hold. (Owner decision, 2026-10-18;
    `docs/knowledge/lan-intercom.md`.)
    **Owner amendment, 2026-12-06:** once Zoe has a video camera and presence detection, she may
    speak first; until then Principle 10 holds. (Not a build instruction; no spoken-first feature is
    built or enabled by this line.)

## 🗂️ Where things live (the hierarchy)
| Layer | File | Holds |
|---|---|---|
| **WHY** | **this doc** (`docs/VISION.md`) | north star, direction, principles — read first |
| **WHAT** | [`docs/PLANS.md`](PLANS.md) | what we're building + status |
| **SPARK** | [`docs/IDEAS.md`](IDEAS.md) | the pin-board for ideas/inspiration |
| detail | `docs/architecture/*.md` | executable plans (e.g. the memory build plan) |
| deep context | agent memory | the hard-won "why it is the way it is" |
