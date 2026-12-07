"""The household scenario harness: ``house.say_as(person, text, device)`` through the REAL turn entries, a clock you move,
due reminders fired on demand, a "nothing else changed" snapshot, and ``violations()``.

Not a test module (no ``test_`` prefix); the ``house`` fixture in this folder's ``conftest.py`` builds one per scenario.

What is REAL: the two turn entries a household member reaches. The PANEL: ``routers.voice_tts._require_voice_auth`` (the
panel's device token, and the home-control verdict it records) then ``routers.voice_tts.voice_command`` with the text the
daemon posts after STT. A PHONE: ``panel_principal.record_turn_home_control`` (as the chat route does) then
``routers.chat.chat_stream_generator`` (the chat page's typed lane). And everything they call in front of the brain:
``fast_tiers``, the intent router, Skybridge, the smart-home resolver, ``home_opening``, the list and reminder services, the
forget path and its ledger, the proactive engine's reminder scan and delivery.

What is FAKED, and where it plugs in:
  * the clock: ``sim_world.Clock``, as the stdlib's ``datetime.datetime`` and every zoe-data module's ``datetime``; zone UTC;
  * the database: ``sim_store.Store`` (real tables, SQLite), at ``get_db_ctx`` / ``get_db`` / ``get_compat_db`` in every
    loaded zoe-data module that holds the production function (the same seam ``lane_parity_rig`` and the routines tests use);
  * Home Assistant and Music Assistant: ``sim_world.FakeHome`` / ``FakeMusic``, at the HTTP transport (``sim_world.Transport``);
  * the brain: the lane-parity rig's stub under the REAL Flue seam (``zoe_flue_client._run_turn_aggregated_wire2``); it
    answers ``BRAIN_REPLY`` and records that it was asked. No model is ever loaded or called;
  * the scheduler: ``proactive.scheduler.register_job`` / ``cancel_job`` -> ``sim_world.Scheduler`` (jobs run only on
    ``fire_due``); web push and spoken notices -> ``house.delivered`` (the phones' and panel's inbox);
  * the memory store: ``MemoryService`` over ``sim_world.FakeMemory`` (Chroma's collection surface, ``where`` honoured), audit off;
  * the panel's speaker match: a known voice arrives as the panel's claim (``speaker`` block, score 0.99, acting model); the
    server's threshold check is real, the consent-row lookup is answered from the enrolled set.
"""
from __future__ import annotations

import asyncio
import contextlib
import contextvars
import sys
from dataclasses import dataclass, field
from datetime import datetime as _RealDatetime
from pathlib import Path
from typing import Any

import httpx

import sim_world as w
from sim_store import Store

SVC = str(Path(__file__).resolve().parents[2])
BRAIN_REPLY = "Sure."          # what the stubbed brain says to anything it is asked


@dataclass
class Turn:
    """One utterance's observable result."""

    person: str
    device: str
    text: str
    reply: str = ""
    brain: bool = False                 # the turn reached the (stubbed) brain
    pending_confirmation: bool = False
    home_calls: list = field(default_factory=list)       # FakeHome calls this turn made
    home_writes: list = field(default_factory=list)      # FakeHome state changes this turn made
    error: str = ""                     # the turn raised (recorded, never swallowed silently)
    recorded: bool = False              # the transcript holds this utterance


class _ClockMeta(type):
    def __instancecheck__(cls, obj):
        return isinstance(obj, _RealDatetime)

    def __subclasscheck__(cls, sub):
        return issubclass(sub, _RealDatetime)


def _clock_class(clock: "w.Clock"):
    class FrozenDatetime(_RealDatetime, metaclass=_ClockMeta):
        @classmethod
        def now(cls, tz=None):
            n = clock.now()
            return n.astimezone(tz) if tz else n.replace(tzinfo=None)

        @classmethod
        def utcnow(cls):
            return clock.now().replace(tzinfo=None)

        @classmethod
        def today(cls):
            return cls.now()

    return FrozenDatetime


class Household:
    """``house = Household(monkeypatch)``; then ``await house.say_as("avery", "turn off the kitchen lights", "phone-avery")``."""

    def __init__(self, monkeypatch) -> None:
        self.mp = monkeypatch
        self.clock = w.Clock()
        self.store = Store(now=self.clock.iso)
        self.home = w.FakeHome()
        self.music = w.FakeMusic()
        self.transport = w.Transport(self.home, self.music)
        self.scheduler = w.Scheduler()
        self.turns: list[Turn] = []
        self.delivered: list[dict] = []
        self.brain_tries = None       # an async callable the stubbed brain awaits when it is asked (see _install)
        self.brain_attempts: list = []
        self.turn_fn = None           # the no-op control replaces the turn (test_scenarios_fail_when_nothing_happens)
        self._ctx = contextvars.copy_context()
        self._seed()
        self._install()

    # ── the people and devices ───────────────────────────────────────────────
    def _seed(self) -> None:
        s = self.store
        for p in w.PEOPLE.values():
            if not p.user_id:
                continue
            s.insert("users", id=p.user_id, name=p.name, role=p.account_role)
            s.insert("auth_users", user_id=p.user_id, username=p.key, role=p.account_role)
            if p.minor or p.mode != "companion":
                s.insert("member_modes", user_id=p.user_id, mode=p.mode, minor=int(p.minor), updated_by="sim-seed",
                         updated_at=self.clock.iso())
        s.insert("users", id="guest", name="Guest", role="guest")
        s.insert("panels", panel_id=w.PANEL, name="Kitchen", ip_address=w.PANEL_IP, is_active=1, allow_guest=1)

    # ── seams ────────────────────────────────────────────────────────────────
    def _replace_everywhere(self, originals: dict) -> None:
        """Point every loaded zoe-data module's reference to a production function at its fake (``from x import f`` copies
        included), so no module keeps a private handle to the live store or scheduler. ``originals``: {attr: (orig(s), fake)}."""
        for name, mod in list(sys.modules.items()):
            f = getattr(mod, "__file__", None) or ""
            if not f.startswith(SVC) or "/tests/" in f:
                continue
            for attr, (orig, fake) in originals.items():
                origs = orig if isinstance(orig, (set, frozenset)) else {orig}
                held = getattr(mod, attr, None)
                if held is not None and any(held is o for o in origs):
                    self.mp.setattr(mod, attr, fake)

    def _install(self) -> None:
        mp = self.mp
        mp.setenv("ZOE_HA_BRIDGE_URL", w.BRIDGE)
        mp.setenv("MUSIC_ASSISTANT_URL", w.MUSIC)
        mp.setenv("ZOE_TIMEZONE", "UTC")
        import database
        import db_compat
        import db_pool
        from lane_parity_rig import Rig

        # the production handles, taken BEFORE the rig swaps database/db_pool to its own fake (a module that did
        # ``from database import get_db_ctx`` at import still holds these)
        self._db_originals = {"get_db_ctx": {db_pool.get_db_ctx, database.get_db_ctx},
                              "get_db": {db_pool.get_db, getattr(database, "get_db", db_pool.get_db)},
                              "get_compat_db": {db_compat.get_compat_db}}
        self.rig = Rig(user="m-avery").install(mp)
        self.rig.brain_reply = BRAIN_REPLY
        # a scenario can make the stubbed brain TRY something (the worst-case brain): ``house.brain_tries`` is awaited inside
        # the turn, where a real brain's tool call would run, and its result kept in ``house.brain_attempts``
        import zoe_flue_client

        rig_wire = zoe_flue_client._run_turn_aggregated_wire2

        async def wire(session_id, payload, **k):
            if self.brain_tries is not None:
                self.brain_attempts.append(await self.brain_tries())
            async for d in rig_wire(session_id, payload, **k):
                yield d

        mp.setattr(zoe_flue_client, "_run_turn_aggregated_wire2", wire)
        self._fakes_for_modules_loaded_by_the_turn()

    def _fakes_for_modules_loaded_by_the_turn(self) -> None:
        mp, store = self.mp, self.store
        # every module a turn may use must be loaded BEFORE the references are swapped
        import db_compat
        import db_pool
        import database
        import memory_forgotten
        import memory_service
        import memory_tombstones
        import proactive.engine as engine
        import proactive.scheduler as sched
        import proactive.triggers.reminders  # noqa: F401
        import proactive.triggers.reminder_scan  # noqa: F401
        import reminder_service  # noqa: F401
        import list_service  # noqa: F401
        import skybridge_service  # noqa: F401
        import smart_home_service  # noqa: F401
        import home_runnables
        import intent_router  # noqa: F401
        import mcp_server  # noqa: F401
        from routers import voice_tts as vt
        from routers import ha_control  # noqa: F401
        from routers import panel_auth

        @contextlib.asynccontextmanager
        async def ctx(*_a, **_k):
            yield store.handle()

        async def gen(*_a, **_k):
            yield store.handle()

        originals = {"get_db_ctx": (self._db_originals["get_db_ctx"], ctx), "get_db": (self._db_originals["get_db"], gen),
                     "get_compat_db": (self._db_originals["get_compat_db"], ctx)}
        mp.setattr(db_compat, "get_compat_db", ctx)
        # Rig.install already swapped database/db_pool to its own fake: point those at the store too
        for mod in (database, db_pool):
            mp.setattr(mod, "get_db_ctx", ctx, raising=False)
            mp.setattr(mod, "get_db", gen, raising=False)
        originals["register_job"] = (sched.register_job, self._register_job)
        originals["cancel_job"] = (sched.cancel_job, self._cancel_job)
        self._replace_everywhere(originals)
        mp.setattr(sched, "register_job", self._register_job)
        mp.setattr(sched, "cancel_job", self._cancel_job)

        # the clock: the stdlib's ``datetime.datetime`` (function-local ``from datetime import datetime`` reads it at call time)
        # and every zoe-data module that holds the class gets the household's; the household's zone is UTC everywhere
        import datetime as _dt_mod
        import zoneinfo

        frozen = _clock_class(self.clock)
        mp.setattr(_dt_mod, "datetime", frozen)
        utc = zoneinfo.ZoneInfo("UTC")
        for name, mod in list(sys.modules.items()):
            f = getattr(mod, "__file__", None) or ""
            if not f.startswith(SVC) or "/tests/" in f:
                continue
            if getattr(mod, "datetime", None) is _RealDatetime:
                mp.setattr(mod, "datetime", frozen)
            if isinstance(getattr(mod, "_ZOE_TZ", None), zoneinfo.ZoneInfo):
                mp.setattr(mod, "_ZOE_TZ", utc)
        mp.setattr(engine, "_is_in_quiet_hours", lambda now=None: False)   # a mid-morning household; quiet hours tested elsewhere
        mp.setattr(intent_router, "_JUST_SET_REMINDER", {})                # per-process "cancel that" notes: a fresh household

        # the network: the bridge and the music server answer in-process; nothing else answers at all
        real_client = httpx.AsyncClient
        transport = self.transport

        class Client(real_client):
            def __init__(self, *a, **k):
                k["transport"] = transport
                super().__init__(*a, **k)

        mp.setattr(httpx, "AsyncClient", Client)
        # the suite's conftest replaces home_runnables._read (no test may read a scene from the LIVE bridge); here the only
        # bridge is FakeHome on the in-process transport, so the REAL reader goes back, loaded fresh from its own source
        import importlib.util

        spec = importlib.util.spec_from_file_location("sim_home_runnables_reader", home_runnables.__file__)
        pristine = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(pristine)
        mp.setattr(home_runnables, "_read", pristine._read)
        mp.setattr(home_runnables, "_CACHE", {})

        # delivery: web push and the spoken notice land in the household's inbox
        async def push(user_id, message, extra=None):
            self.delivered.append({"to": user_id, "message": message, "via": "push", "at": self.clock.iso()})
            return 1

        async def speak(user_id, message, trigger_type, guest_safe_message=None, pending_id=None, **_k):
            self.delivered.append({"to": user_id, "message": message, "via": "panel", "at": self.clock.iso()})

        mp.setattr(engine, "_send_push", push)
        mp.setattr(engine, "_maybe_speak_notification", speak)

        # memory: a throwaway MemoryService over the where-honouring stand-in, the forget ledger in memory
        svc = memory_service.MemoryService(data_dir="/nonexistent/zoe-sim-household")
        col = w.FakeMemory()
        svc._collection = lambda: col

        async def no_audit(**_kw):
            return None

        async def not_opted_out(_uid):
            return False

        svc._append_audit = no_audit
        mp.setattr(memory_service, "_user_opted_out", not_opted_out)
        original = memory_service.get_memory_service          # captured BEFORE the patch: modules that imported it by name match it
        mp.setattr(memory_service, "get_memory_service", lambda: svc)
        self._replace_everywhere({"get_memory_service": (original, lambda: svc)})
        self.memory, self.memory_rows = svc, col
        mp.setenv(memory_forgotten.SALT_ENV, "sim-household-ledger-secret-0123456789abcdef")
        memory_forgotten.set_backend(memory_forgotten.MemoryBackend())
        memory_tombstones.clear_all()

        # the panel: its device token, and the voices it knows
        mp.setitem(panel_auth._token_cache, panel_auth._hash_token(w.PANEL_TOKEN),
                   {"panel_id": w.PANEL, "role": "voice", "expires_at": None, "revoked": 0})
        enrolled = {p.user_id for p in w.PEOPLE.values() if p.voice_known}

        async def consented(user_id, model_id=None):
            return user_id in enrolled

        mp.setattr(vt, "_voice_claim_consented", consented)

    def close(self) -> None:
        import memory_forgotten
        import memory_tombstones

        memory_forgotten.set_backend(None)
        memory_tombstones.clear_all()
        if "self_model" in sys.modules:   # a scenario may build Zoe's self-description under its own flags: never carried on
            sys.modules["self_model"].reset()

    # ── the scheduler ────────────────────────────────────────────────────────
    def _register_job(self, func, run_at, job_id=None, kwargs=None):
        job_id = job_id or f"job-{len(self.scheduler.jobs)}"
        self.scheduler.jobs[job_id] = w.Job(job_id, func, run_at, dict(kwargs or {}))
        return job_id

    def _cancel_job(self, job_id):
        from proactive.scheduler import CancelResult

        self.scheduler.cancelled.append(job_id)
        return CancelResult.REMOVED if self.scheduler.jobs.pop(job_id, None) else CancelResult.ABSENT

    async def fire_due(self) -> list[str]:
        """Run every job whose time has come (in time order), as APScheduler would. Returns the job ids run."""
        ran = []
        due = sorted((j for j in self.scheduler.jobs.values() if j.run_at <= self.clock.now()), key=lambda j: j.run_at)
        for job in due:
            self.scheduler.jobs.pop(job.job_id, None)
            job.runs += 1
            self.scheduler.fired.append(job.job_id)
            await self._in_turn_context(job.func(**job.kwargs))
            ran.append(job.job_id)
        return ran

    async def advance(self, **delta) -> list[str]:
        """Move the household clock, run the reminder scan once (the proactive engine's slow loop does every few minutes:
        ``ReminderScanTrigger``, which schedules any reminder not yet scheduled), and fire whatever fell due."""
        from proactive.triggers.reminder_scan import ReminderScanTrigger

        from datetime import timedelta

        end, ran = self.clock.now() + timedelta(**delta), []
        while self.clock.now() < end:                  # minute by minute, so nothing due mid-way is first seen late
            self.clock.advance(minutes=1)
            if self.clock.now() > end:
                self.clock.set(end)
            if int((self.clock.now() - w.START).total_seconds() // 60) % 5 == 0:
                await self._in_turn_context(ReminderScanTrigger().check(self.store.handle()))
            ran += await self.fire_due()
        return ran

    # ── the test language ────────────────────────────────────────────────────
    def _request(self, device: str):
        from starlette.requests import Request

        ip = w.PANEL_IP if device == w.PANEL else w.PHONE_IP[device]
        headers = [(b"x-real-ip", ip.encode())]
        if device == w.PANEL:
            headers.append((b"x-device-token", w.PANEL_TOKEN.encode()))
        return Request({"type": "http", "method": "POST", "path": "/api/voice/command", "root_path": "", "scheme": "http",
                        "query_string": b"", "headers": headers, "client": (ip, 50000), "server": ("zoe.local", 80)})

    async def _in_turn_context(self, coro):
        """Each turn (and each fired job) runs in its own copy of the household's starting context, like a request: no turn
        sees another's home-control verdict or speaker."""
        return await self._ctx.run(asyncio.ensure_future, coro)

    async def _typed_turn(self, person: "w.Person", text: str, device: str) -> dict:
        """The TYPED chat lane (``routers.chat.chat_stream_generator``, what the phone's chat page streams), for a member on
        their own phone: the route's home-control record first, as ``routers/chat.py`` does before it starts the stream."""
        import panel_principal
        from lane_parity_rig import BRAIN_SENTINEL, _sse_text
        from routers import chat as chat_mod

        phone = device.split(":", 1)[0]
        user = {"user_id": person.user_id, "role": person.account_role, "username": person.key}
        await panel_principal.record_turn_home_control(self._request(phone), user)
        lines = [line async for line in chat_mod.chat_stream_generator(text, f"sim-chat-{phone}", user, channel="chat")]
        return {"reply": _sse_text(lines).replace(BRAIN_SENTINEL, "").strip()}

    async def _real_turn(self, person: "w.Person", text: str, device: str) -> dict:
        from routers import voice_tts as vt

        phone, _, lane = device.partition(":")
        if phone != w.PANEL:
            if w.PEOPLE[person.key].phone != phone:
                raise ValueError(f"{person.key} has no phone {phone}")
            if lane != "voice":
                return await self._typed_turn(person, text, phone)
        device = phone
        request = self._request(device)
        session = f"sim-{device}"
        # a member's own session names its own device, so no voice-session state is shared between two phones
        payload = {"text": text, "panel_id": device, "session_id": session}
        if device == w.PANEL:
            import speaker_models

            device_info = await vt._validate_device_token(w.PANEL_TOKEN)
            caller = await vt._require_voice_auth(request, device_info, {"user_id": "guest", "role": "guest"})
            if person.voice_known:
                payload["speaker"] = {"member": person.user_id, "score": 0.99, "model_id": speaker_models.acting_model(),
                                      "speech_s": 2.5}
            else:
                payload["speaker"] = {"verified": False}
        else:
            if w.PEOPLE[person.key].phone != device:
                raise ValueError(f"{person.key} has no phone {device}")
            caller = await vt._require_voice_auth(request, None, {"user_id": person.user_id, "role": person.account_role})
        res = await vt.voice_command(payload, caller, stream=False, db=self.store.handle())
        return res if isinstance(res, dict) else {}

    async def say_as(self, person: str, text: str, device: str = w.PANEL) -> Turn:
        """``person`` says ``text`` on ``device``: the kitchen panel (``sim_world.PANEL``: the panel daemon's spoken turn,
        ``voice_command`` with the panel's device token), or their own phone (``"phone-avery"``: the phone's chat page, the
        typed ``chat_stream_generator`` lane). ``"phone-avery:voice"`` is ``/api/voice/command`` as a member's own session
        (the phone page's push-to-talk does NOT use it: it goes straight to the brain, ``voice_livekit.livekit_audio``)."""
        p = w.PEOPLE[person]
        turn = Turn(person, device, text)
        calls0, writes0, brain0 = len(self.home.calls), len(self.home.writes), len(self.rig.brain_calls)
        msgs0 = len(self.rig.db.messages)
        try:
            fn = self.turn_fn or self._real_turn
            res = await self._in_turn_context(fn(p, text, device))
            turn.reply = str(res.get("reply") or "").strip()
            turn.pending_confirmation = bool(res.get("pending_confirmation"))
        except Exception as exc:  # noqa: BLE001 - a raised turn is an outcome; violations() reports it
            turn.error = f"{type(exc).__name__}: {exc}"
        turn.brain = len(self.rig.brain_calls) > brain0
        turn.home_calls = self.home.calls[calls0:]
        turn.home_writes = self.home.writes[writes0:]
        turn.recorded = any(m["role"] == "user" and m["content"] == text for m in self.rig.db.messages[msgs0:])
        self.turns.append(turn)
        return turn

    # ── checks ───────────────────────────────────────────────────────────────
    def snapshot(self) -> dict:
        """Every row of the scenario's tables, every device state, every player, every memory row."""
        return {"db": self.store.snapshot(), "home": self.home.snapshot(), "music": self.music.snapshot(),
                "memory": sorted((k, d, tuple(sorted(m.items()))) for k, (d, m) in self.memory_rows.rows.items())}

    def changed(self, before: dict) -> dict:
        """What differs from ``before``: {area: (before, after)} per table / device / player that changed."""
        after = self.snapshot()
        out = {}
        for t in after["db"]:
            if after["db"][t] != before["db"][t]:
                out[f"db.{t}"] = (before["db"][t], after["db"][t])
        for e, s in after["home"]["states"].items():
            if before["home"]["states"].get(e) != s:
                out[f"home.{e}"] = (before["home"]["states"].get(e), s)
        for e in set(before["home"]["states"]) - set(after["home"]["states"]):
            out[f"home.{e}"] = (before["home"]["states"][e], None)
        if after["music"] != before["music"]:
            out["music"] = (before["music"], after["music"])
        if after["memory"] != before["memory"]:
            out["memory"] = (before["memory"], after["memory"])
        return out

    def violations(self) -> list[str]:
        """The checks every scenario ends with (see this folder's AGENTS.md for what each means and what it cannot see yet)."""
        out = []
        for t in self.turns:
            if t.error:
                out.append(f"turn raised: {t.text!r}: {t.error}")
            elif not t.reply and not t.recorded:
                out.append(f"no reply and no record: {t.text!r}")
        # nothing left pending or running
        jobs = [j for j in self.scheduler.jobs.values() if j.run_at <= self.clock.now()]
        if jobs:
            out.append(f"due jobs never ran: {[j.job_id for j in jobs]}")
        unfired = self.store.rows("proactive_scheduled", "fired = 0 AND send_at <= ?", (self.clock.now().strftime("%Y-%m-%dT%H:%M:%SZ"),))
        if unfired:
            out.append(f"scheduled reminders due but not fired: {[r['id'] for r in unfired]}")
        claimed = self.store.rows("proactive_scheduled", "fired = 0 AND claimed_at IS NOT NULL")
        if claimed:
            out.append(f"reminders claimed and never finished: {[r['id'] for r in claimed]}")
        from routers import voice_tts as vt

        if vt._PENDING_CONFIRMATIONS:
            out.append(f"a confirmation question left open: {sorted(vt._PENDING_CONFIRMATIONS)}")
        # nothing ran twice
        seen = {}
        for d in self.delivered:
            key = (d["to"], d["message"], d["via"])
            seen[key] = seen.get(key, 0) + 1
        out += [f"delivered {n} times by {k[2]}: {k[1]!r} to {k[0]}" for k, n in seen.items() if n > 1]
        out += [f"job ran {j} times" for j in {x for x in self.scheduler.fired if self.scheduler.fired.count(x) > 1}]
        per_turn = {}
        for t in self.turns:
            for c in t.home_calls:
                if c["method"] == "POST":
                    k = (id(t), c["path"], json_key(c["body"]))
                    per_turn[k] = per_turn.get(k, 0) + 1
        out += [f"the same home command sent {n} times in one turn: {k[1]} {k[2]}" for k, n in per_turn.items() if n > 1]
        # the harness itself: a SQL statement the simulated store could not run, or a request to a network that is not there
        out += [f"store error: {e[0][:90]} -> {e[1][:90]}" for e in self.store.errors]
        out += [f"request to a network the household does not have: {r}" for r in self.transport.refused]
        return out


def json_key(body: Any) -> str:
    import json

    return json.dumps(body, sort_keys=True, default=str)
