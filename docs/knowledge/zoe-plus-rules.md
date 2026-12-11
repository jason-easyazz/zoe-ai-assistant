---
type: Reference
title: "Zoe+ : rules for using a household's own cloud AI"
description: The owner-decided rules for the optional Zoe+ tier, where a household attaches its own Claude or ChatGPT subscription. Rules only; nothing is built yet.
tags: [zoe-plus, cloud, privacy, rules, not-built]
timestamp: 2026-12-11T00:00:00Z
---

# Zoe+ : rules for using a household's own cloud AI

**Status:** decided by the owner 2026-12-11. Nothing is built yet. This page is the rulebook the build must follow.

## What Zoe+ is

There are two tiers.

- **Plain Zoe** is fully local and is pushed as far as the box allows.
- **Zoe+** is when a household attaches its OWN Claude or ChatGPT subscription. The project never pays for or supplies a cloud key.

Connecting must be as easy as adding a connector in a consumer assistant: scan a QR on the panel, pick the service, log in on the service's own page, and it works from then on (the panel side of this is the same idea as the [app-connection handoff](app-connection-handoff.md)). If a connection drops, Zoe falls back to plain Zoe and says so.

## The rules

1. **Local first.** Zoe tries on the box. She offers Zoe+ only when she cannot do the job well herself, and says so.
2. **Ask before each hand-off, showing what will be sent.** This is the default. An admin setting can allow regular cloud use without a prompt.
3. **No Zoe+ connected means no cloud.** She explains what she could not do and stops.
4. **Device facts may be sent** (make, model, error text, integration settings, entity types). **Household facts never are:** people's names, addresses, location, schedules, camera images, who is home.
5. **Secrets never leave the box** (passwords, tokens, network keys). If a step needs one, the person types it on the box.
6. **If a request cannot be made safe, it is not sent,** and Zoe says why.
7. **The cloud plans, Zoe acts.** The cloud model writes steps; Zoe carries them out through Home Assistant's own controls and checks each one. The cloud never gets direct access to the home. For setup jobs the cloud model may work step by step, reading results as it goes; Zoe is still the one who acts.
8. **Setup changes are shown before they are made** (devices, room links, automations) with a Confirm.
9. **Physical actions** (unlock, open, heat, arm) need their own yes.
10. **Everything is logged and undoable:** what was sent, what was changed.
11. **Failure is clean.** Nothing is left half-applied, and Zoe says what happened.

## What the no-prompt setting changes

It switches off the prompt in rule 2 only. Rules 4 to 6 are not prompts and always apply. Rules 8 and 9 follow the household's existing home-control permission settings.

## Names in device labels

A device label that contains a person's name is sent with a neutral label and mapped back on the box.

## First use: smart-home setup

When setting up a device or integration in Home Assistant is beyond the local model, that is the first Zoe+ job, under these rules.

## Not decided / not built

- The sign-in routes for each service.
- The scrubber that enforces rules 4 to 6.
- The log of what was sent and changed.
- The name of the no-prompt setting.

Direction: [docs/VISION.md](../VISION.md) (local, private, fast). No pinned entry for Zoe+ exists yet in `docs/IDEAS.md`.
