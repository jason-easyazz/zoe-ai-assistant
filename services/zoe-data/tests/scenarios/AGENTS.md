# services/zoe-data/tests/scenarios/ — household scenarios

## Purpose

Outcome-checked scenarios in a simulated household. A scenario says something as a member, on a device, through the REAL
voice turn, and checks what actually happened in the world (rows, device states, deliveries), never the reply's words alone.
**A behaviour finding in review becomes a scenario here**; review then reads the code once instead of re-checking the behaviour
round after round.

## Ownership

- `sim_world.py` — the people, devices and clock (all invented), and the stateful fakes: `FakeHome` (the Home Assistant
  bridge's HTTP routes over entity state, modes `ok` / `down` / `slow`, `rename()`, a lock that can `jam()`), `FakeMusic`
  (Music Assistant's `/api`), the one `Transport` that answers them and refuses every other address.
- `sim_store.py` — the database: every Alembic migration run against SQLite once per process (Postgres spellings translated;
  what SQLite cannot run is listed in `SCHEMA_SKIPPED`), copied fresh for each household, behind the `get_db_ctx` handle.
- `sim_household.py` — the test language (`say_as`, `advance` / `fire_due`, `snapshot` / `changed`, `violations`,
  `brain_tries` for a worst-case brain) and where each fake plugs in (its module docstring is the authority). Devices: the
  kitchen panel is the panel daemon's spoken turn (`voice_command` with its device token; the members it knows arrive as the
  panel's speaker claim); a phone is that member's typed chat lane (`chat_stream_generator`).
- `conftest.py` — the `house` fixture.
- `test_*.py` — the scenarios; `test_scenarios_fail_when_nothing_happens.py` is the instrument's own control.

## Local Contracts

- **Every scenario is `ci_safe`, deterministic, offline and fast** (the folder under 60 s). No model is loaded or called (the
  brain is the lane-parity rig's stub under the real Flue seam), the clock is the household's (`house.advance(minutes=4)`),
  and the network is `sim_world.Transport` only.
- **A scenario ends with `assert not house.violations()`**: no turn raised; every utterance got a reply or a transcript
  record; no job or scheduled reminder that fell due is left unrun or claimed-and-unfinished; no confirmation question is left
  open; nothing was delivered twice, no job ran twice, no home command was sent twice in one turn; the simulated store ran
  every statement (a store error is a harness gap, never a pass); and nothing asked for a network the household does not
  have (a helper's own call to the local model server, such as the LLM intent classifier, is refused as a stopped model
  server would be and kept apart in `house.transport.model_refused`: no model is ever called). NOT checked yet: kernel
  records (the Zoe OS kernel is not in the loop), turns still running in the background after the reply (fire-and-forget
  tasks are not awaited), cards shown on the panel, and the post-turn memory capture (the rig stubs it).
- **Every scenario must FAIL when the system does nothing** (`test_scenarios_fail_when_nothing_happens.py` runs each one with
  the turn replaced by an empty reply). A new scenario must also be seen failing once on code with its behaviour broken: name
  that negative control in its docstring.
- **Each scenario has a decoy and a snapshot**: a twin device or a same-named item that must NOT change, checked with
  `house.changed(before)` ("nothing else changed"), and every negative check ("nothing was sent") is paired with a check that
  its precondition happened (the request was heard, the reply was given).
- **Product faults are not fixed here.** A scenario that exposes one is marked `xfail(strict=True, reason=...)` naming the
  fault, so it turns red the day the fault is fixed and the mark must come off.
- Invented people, words and devices only (the repo is public).

## Work Guidance

- Adding a scenario: write `async def test_<what>(house)` in the matching `test_<area>.py` (about 20-40 lines): seed with
  `house.store.insert(...)` / `house.home.entities`, take `before = house.snapshot()`, `await house.say_as(person, text,
  device)`, assert on the world, assert `house.changed(before)` holds only the intended change, end with
  `assert not house.violations()`. Complications are modes (`house.home.mode = "down"`), never stricter graders.
- When a scenario needs a seam the harness does not fake yet, add it to `sim_household._fakes_for_modules_loaded_by_the_turn`
  at the same seam other tests use, and say so in that module's docstring.

## Verification

`pytest services/zoe-data/tests/scenarios -p no:cacheprovider -q` from the repo root.

## Child DOX Index

No child AGENTS.md files.
