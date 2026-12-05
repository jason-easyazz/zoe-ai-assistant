"""The simulated household's world: the people, the devices, the fixed clock, and the stateful fakes behind the real seams.

Not a test module. Everything is invented (the repo is public).

* ``FakeHome`` IS the Home Assistant bridge, at its HTTP boundary: every bridge client in zoe-data (``smart_home_service``'s
  ``_ha_get`` / ``_ha_post``, ``routers.ha_control``, ``zoe_agent._ha_control``, ``home_runnables._read``) builds an
  ``httpx.AsyncClient`` and calls ``$ZOE_HA_BRIDGE_URL<path>``; the harness gives those clients a transport that answers the
  bridge's own routes (``/lights``, ``/switches``, ``/entities``, ``/sensors``, ``/scenes``, ``/devices/control``,
  ``/scenes/activate``, ``/definitions/<id>``) from STATE, with the bridge's own response shapes and error texts. The address
  stays the dead one ``tests/conftest.py`` pins; any URL that is not the bridge or the fake music server is refused with a
  connect error, so nothing can reach a network.
* Two logs on every fake: ``calls`` (every request attempted, refused and failed ones included, with how it ended) and
  ``writes`` (successful state changes only). Checks read the end state and the writes, never the reply's words alone.
* Complications: ``mode`` ``ok``, ``down`` (the bridge does not answer) or ``slow`` (a command is APPLIED, then the answer
  times out: "timeout after send"); ``rename(old, new)`` (an entity's id changed under Zoe); ``jam()`` (the lock sticks).
"""
from __future__ import annotations

import copy
import json
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from typing import Any, Optional
from urllib.parse import parse_qs, urlsplit

import httpx

BRIDGE = "http://127.0.0.1:9"          # the dead address tests/conftest.py pins; FakeHome answers it in-process only
MUSIC = "http://127.0.0.1:10"          # the same rule for the fake Music Assistant
MODEL_SERVER = "http://127.0.0.1:11434"  # the local model server's default address: refused (no model is ever called)
START = datetime(2026, 6, 10, 10, 0, 0, tzinfo=timezone.utc)      # a Wednesday mid-morning; household clock UTC


@dataclass(frozen=True)
class Person:
    key: str
    user_id: str            # "" = no account
    name: str
    kind: str               # adult | teen | child | guest | unknown
    account_role: str = ""  # auth_users.role
    minor: bool = False
    mode: str = "companion"
    phone: str = ""         # their own signed-in phone, if any
    voice_known: bool = False   # the panel recognises this voice (an enrolled member)


PEOPLE = {
    "avery": Person("avery", "m-avery", "Avery", "adult", "user", phone="phone-avery", voice_known=True),
    "blake": Person("blake", "m-blake", "Blake", "adult", "user", voice_known=True),
    "casey": Person("casey", "m-casey", "Casey", "teen", "user", minor=True, mode="mentor", phone="phone-casey", voice_known=True),
    "dell": Person("dell", "m-dell", "Dell", "child", "child", minor=True, mode="kid", voice_known=True),
    "eli": Person("eli", "", "Eli", "guest"),                     # a named guest: a person in a member's layer, no account
    "stranger": Person("stranger", "", "", "unknown"),            # a voice nobody knows
}
PANEL = "kitchen-panel"
PANEL_IP = "192.168.50.20"
PHONE_IP = {"phone-avery": "192.168.50.31", "phone-casey": "192.168.50.32"}
PANEL_TOKEN = "sim-kitchen-panel-device-token"


def _entity(entity_id: str, state: str, name: str, **attrs) -> dict:
    return {"entity_id": entity_id, "state": state, "attributes": {"friendly_name": name, **attrs}}


def default_entities() -> dict[str, dict]:
    """Two rooms with twin lights (the decoys), a switch, a thermostat, a lock, a garage, a blind, and scenes."""
    rows = [
        _entity("light.kitchen_ceiling", "on", "Kitchen Ceiling Light", brightness=200),
        _entity("light.kitchen_pendant", "on", "Kitchen Pendant Light", brightness=180),
        _entity("light.lounge_lamp", "on", "Lounge Lamp", brightness=150),
        _entity("light.lounge_ceiling", "on", "Lounge Ceiling Light", brightness=220),
        _entity("light.porch", "off", "Porch Light"),
        _entity("switch.kettle_plug", "off", "Kettle Plug"),
        _entity("climate.hallway", "heat", "Hallway Thermostat", temperature=20, current_temperature=19),
        _entity("lock.front_door", "locked", "Front Door"),
        _entity("cover.garage_door", "closed", "Garage Door", device_class="garage"),
        _entity("cover.lounge_blind", "open", "Lounge Blind", device_class="blind"),
        _entity("sensor.hallway_temperature", "19", "Hallway Temperature", unit_of_measurement="°C", device_class="temperature"),
        _entity("scene.movie_night", "scening", "Movie Night"),
        _entity("scene.welcome_home", "scening", "Welcome Home"),
    ]
    return {r["entity_id"]: r for r in rows}


#: what each scene does (the bridge's /definitions body): Movie Night dims the lounge; Welcome Home also unlocks the door
SCENE_DEFINITIONS = {
    "scene.movie_night": {"readable": True, "actions": [
        {"entity_id": "light.lounge_lamp", "service": "", "state": "on"},
        {"entity_id": "light.lounge_ceiling", "service": "", "state": "off"}]},
    "scene.welcome_home": {"readable": True, "actions": [
        {"entity_id": "light.porch", "service": "", "state": "on"},
        {"entity_id": "lock.front_door", "service": "", "state": "unlocked"}]},
}
_SCENE_EFFECT = {"scene.movie_night": {"light.lounge_lamp": "on", "light.lounge_ceiling": "off"},
                 "scene.welcome_home": {"light.porch": "on", "lock.front_door": "unlocked"}}
#: the bridge's ``/devices/control`` action -> Home Assistant service map (homeassistant-mcp-bridge main.py ``service_mapping``)
BRIDGE_ACTIONS = {"turn_on": "turn_on", "turn_off": "turn_off", "toggle": "toggle", "set_brightness": "turn_on",
                  "set_color": "turn_on", "set_temperature": "set_temperature", "media_play": "media_play",
                  "media_pause": "media_pause", "volume_set": "volume_set", "play_media": "play_media"}
#: the services each domain has in Home Assistant, of those the bridge can call
DOMAIN_SERVICES = {"light": {"turn_on", "turn_off", "toggle"}, "switch": {"turn_on", "turn_off", "toggle"},
                   "input_boolean": {"turn_on", "turn_off", "toggle"}, "cover": {"toggle"}, "lock": set(),
                   "climate": {"turn_on", "turn_off", "set_temperature"}}


class FakeHome:
    """The Home Assistant bridge, stateful. ``mode``: ok | down | slow. ``rename(old, new)`` changes an entity's id under Zoe;
    ``jam()`` makes the lock refuse to move."""

    def __init__(self) -> None:
        self.entities = default_entities()
        self.mode = "ok"
        self.jammed = False
        self.calls: list[dict] = []        # every request attempted: method, path, body, outcome
        self.writes: list[dict] = []       # successful state changes only: entity, before, after

    # ── test helpers ─────────────────────────────────────────────────────────
    def jam(self) -> None:
        """The lock sticks: any service on it fails as Home Assistant reports a jammed lock."""
        self.jammed = True

    def state(self, entity_id: str) -> Optional[str]:
        row = self.entities.get(entity_id)
        return row["state"] if row else None

    def states(self) -> dict[str, str]:
        return {e: r["state"] for e, r in sorted(self.entities.items())}

    def rename(self, old: str, new: str) -> None:
        """The household renamed a device in Home Assistant: the old id is gone."""
        row = self.entities.pop(old)
        row["entity_id"] = new
        self.entities[new] = row

    def commands(self) -> list[dict]:
        return [c for c in self.calls if c["method"] == "POST"]

    def snapshot(self) -> dict:
        # each entity's state AND its attributes (a set_temperature changes only an attribute): a collateral-change check must
        # see a thermostat moved even when its state did not
        import json as _json

        return {"states": {e: (row.get("state"), _json.dumps(row.get("attributes") or {}, sort_keys=True, default=str))
                           for e, row in self.entities.items()}, "jammed": self.jammed}

    # ── the bridge's routes ──────────────────────────────────────────────────
    def _set(self, entity_id: str, new: str) -> None:
        row = self.entities[entity_id]
        before = row["state"]
        row["state"] = new
        if before != new:
            self.writes.append({"entity_id": entity_id, "before": before, "after": new})

    def _control(self, body: dict) -> tuple[int, Any]:
        """``POST /devices/control`` as the bridge does it: only its mapped actions; the service runs in the entity's own domain,
        and Home Assistant refuses a service that domain does not have. (On main the bridge maps no lock, unlock, open or close
        action at all, so a lock can only be moved by a service its domain has: none of on / off / toggle.)"""
        entity_id, action = str(body.get("entity_id") or ""), str(body.get("action") or "")
        domain = entity_id.partition(".")[0]
        if action not in BRIDGE_ACTIONS:
            return 400, {"detail": f"Unsupported action: {action}"}
        service = BRIDGE_ACTIONS[action]
        if entity_id not in self.entities:
            # Home Assistant answers an unknown entity's service call with success and changes nothing; the bridge passes that
            # through (smart_home_service._control_ok's comment): the fake does the same, and nothing is written.
            return 200, {"message": f"Successfully executed {action} on {entity_id}", "result": []}
        if service not in DOMAIN_SERVICES.get(domain, ()):
            return 500, {"detail": f"Service {domain}.{service} not found."}
        if domain == "lock" and self.jammed:
            return 500, {"detail": f"Failed to call service lock/{service}: {entity_id} is jammed"}
        state = self.state(entity_id)
        if domain == "climate" and service == "set_temperature":
            self.entities[entity_id]["attributes"]["temperature"] = (body.get("data") or {}).get("temperature")
            self.writes.append({"entity_id": entity_id, "before": None, "after": "set_temperature"})
            return 200, {"message": f"Successfully executed {action} on {entity_id}", "result": []}
        if service == "toggle":
            new = {"on": "off", "off": "on", "open": "closed", "closed": "open"}.get(state, state)
        else:
            new = {"turn_on": "on", "turn_off": "off"}.get(service, state)
            if domain == "climate":
                new = "heat" if service == "turn_on" else "off"
        self._set(entity_id, new)
        return 200, {"message": f"Successfully executed {action} on {entity_id}", "result": [copy.deepcopy(self.entities[entity_id])]}

    def _scene(self, body: dict) -> tuple[int, Any]:
        sid = str(body.get("scene_id") or "")
        if sid not in self.entities:
            return 500, {"detail": f"Entity {sid} not found"}
        for eid, new in _SCENE_EFFECT.get(sid, {}).items():
            self._set(eid, new)
        return 200, {"message": f"Successfully activated scene {sid}", "result": []}

    def _get(self, path: str, query: dict) -> tuple[int, Any]:
        def of(domain):
            return [r for e, r in sorted(self.entities.items()) if e.startswith(domain + ".")]

        if path == "/lights":
            rows = [{"entity_id": r["entity_id"], "name": r["attributes"]["friendly_name"], "state": r["state"],
                     "brightness": r["attributes"].get("brightness"), "color_temp": None, "rgb_color": None,
                     "supported_features": 0} for r in of("light")]
            return 200, {"lights": rows, "count": len(rows)}
        if path == "/switches":
            rows = [{"entity_id": r["entity_id"], "name": r["attributes"]["friendly_name"], "state": r["state"],
                     "device_class": None} for r in of("switch")]
            return 200, {"switches": rows, "count": len(rows)}
        if path == "/sensors":
            rows = [{"entity_id": r["entity_id"], "name": r["attributes"]["friendly_name"], "state": r["state"],
                     "unit_of_measurement": r["attributes"].get("unit_of_measurement"),
                     "device_class": r["attributes"].get("device_class")} for r in of("sensor")]
            return 200, {"sensors": rows, "count": len(rows)}
        if path == "/scenes":
            rows = [{"entity_id": r["entity_id"], "name": r["attributes"]["friendly_name"], "state": r["state"]} for r in of("scene")]
            return 200, {"scenes": rows, "count": len(rows)}
        if path == "/entities":
            domain = (query.get("domain") or [""])[0]
            rows = [copy.deepcopy(r) for e, r in sorted(self.entities.items()) if not domain or e.startswith(domain + ".")]
            return 200, {"entities": rows, "count": len(rows)}
        if path.startswith("/entities/"):
            row = self.entities.get(path.split("/", 2)[2])
            return (200, copy.deepcopy(row)) if row else (404, {"detail": "Entity not found"})
        if path.startswith("/definitions/"):
            eid = path.split("/", 2)[2]
            return 200, SCENE_DEFINITIONS.get(eid, {"readable": False, "reason": "no_members"})
        return 404, {"detail": "Not Found"}

    def handle(self, request: httpx.Request) -> httpx.Response:
        url = urlsplit(str(request.url))
        body = json.loads(request.content or b"{}") if request.method == "POST" else None
        call = {"method": request.method, "path": url.path, "body": body, "outcome": ""}
        self.calls.append(call)
        if self.mode == "down":
            call["outcome"] = "unreachable"
            raise httpx.ConnectError("All connection attempts failed", request=request)
        if request.method == "POST":
            status, payload = (self._control(body or {}) if url.path == "/devices/control"
                               else self._scene(body or {}) if url.path == "/scenes/activate" else (404, {"detail": "Not Found"}))
            if self.mode == "slow":
                call["outcome"] = "timed_out_after_send"
                raise httpx.ReadTimeout("timed out", request=request)
        else:
            status, payload = self._get(url.path, parse_qs(url.query))
        call["outcome"] = str(status)
        return httpx.Response(status, json=payload, request=request)


class FakeMusic:
    """Music Assistant's JSON API, stateful: two players, a queue and a volume each. Same two logs as ``FakeHome``."""

    def __init__(self) -> None:
        self.players = {"media_player.kitchen_speaker": {"name": "Kitchen Speaker", "state": "idle", "volume": 30, "queue": []},
                        "media_player.lounge_speaker": {"name": "Lounge Speaker", "state": "idle", "volume": 30, "queue": []}}
        self.mode = "ok"
        self.calls: list[dict] = []
        self.writes: list[dict] = []

    def snapshot(self) -> dict:
        return copy.deepcopy(self.players)

    def handle(self, request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content or b"{}") if request.method == "POST" else {}
        command = str((body or {}).get("command") or "")
        args = (body or {}).get("args") or {}
        call = {"method": request.method, "path": urlsplit(str(request.url)).path, "command": command, "args": args, "outcome": ""}
        self.calls.append(call)
        if self.mode == "down":
            call["outcome"] = "unreachable"
            raise httpx.ConnectError("All connection attempts failed", request=request)
        pid = str(args.get("player_id") or args.get("queue_id") or "")
        if command == "players/all":
            call["outcome"] = "200"
            return httpx.Response(200, json={"result": [{"player_id": k, "display_name": v["name"], "state": v["state"],
                                                         "volume_level": v["volume"], "available": True}
                                                        for k, v in self.players.items()]}, request=request)
        if pid and pid not in self.players:
            call["outcome"] = "error"
            return httpx.Response(200, json={"error_code": 999, "details": f"Player {pid} not found"}, request=request)
        if command in ("player_queues/play_media", "players/cmd/play", "players/cmd/pause", "players/cmd/stop",
                       "players/cmd/volume_set"):
            p = self.players[pid]
            before = copy.deepcopy(p)
            if command == "player_queues/play_media":
                p["queue"] = [str(args.get("media"))]
                p["state"] = "playing"
            elif command == "players/cmd/volume_set":
                p["volume"] = int(args.get("volume_level") or 0)
            else:
                p["state"] = {"players/cmd/play": "playing", "players/cmd/pause": "paused", "players/cmd/stop": "idle"}[command]
            self.writes.append({"player_id": pid, "before": before, "after": copy.deepcopy(p)})
        call["outcome"] = "200"
        return httpx.Response(200, json={"result": None}, request=request)


class Transport(httpx.AsyncBaseTransport):
    """The one network the household has: the bridge and the music server, in-process. Everything else is refused."""

    def __init__(self, home: FakeHome, music: FakeMusic) -> None:
        self.home, self.music = home, music
        self.refused: list[str] = []
        self.model_refused: list[str] = []     # a helper's own model call (e.g. the LLM intent classifier): no model here

    async def handle_async_request(self, request: httpx.Request) -> httpx.Response:
        url = str(request.url)
        if url.startswith(BRIDGE + "/"):
            return self.home.handle(request)
        if url.startswith(MUSIC + "/"):
            return self.music.handle(request)
        where = f"{request.method} {url.split('?', 1)[0]}"
        if url.startswith(MODEL_SERVER):
            self.model_refused.append(where)      # answered as a stopped model server would be: the caller's fallback runs
        else:
            self.refused.append(where)
        raise httpx.ConnectError("the simulated household has no network", request=request)


class Clock:
    """The household's one clock. ``now()`` is aware UTC; ``advance(minutes=4)`` moves it."""

    def __init__(self, start: datetime = START) -> None:
        self._now = start

    def now(self) -> datetime:
        return self._now

    def advance(self, **delta) -> None:
        self._now = self._now + timedelta(**delta)

    def set(self, when: datetime) -> None:
        self._now = when

    def iso(self) -> str:
        return self._now.strftime("%Y-%m-%d %H:%M:%S")


@dataclass
class Job:
    job_id: str
    func: Any
    run_at: datetime
    kwargs: dict
    runs: int = 0


@dataclass
class Scheduler:
    """The APScheduler seam (``proactive.scheduler.register_job`` / ``cancel_job``): jobs kept, run only by ``fire_due``."""

    jobs: dict = field(default_factory=dict)
    cancelled: list = field(default_factory=list)
    fired: list = field(default_factory=list)


def _matches(meta: dict, where) -> bool:
    """Chroma's ``where`` over one row's metadata: equality, ``$and`` / ``$or``, and ``$eq`` / ``$ne`` / ``$in`` / ``$nin``."""
    if not where:
        return True
    for key, want in where.items():
        if key == "$and":
            if not all(_matches(meta, w) for w in want):
                return False
        elif key == "$or":
            if not any(_matches(meta, w) for w in want):
                return False
        elif isinstance(want, dict):
            have = meta.get(key)
            for op, val in want.items():
                # only the requested operator is evaluated (a dict of every comparison would compare a string with a list)
                checks = {"$eq": lambda: have == val, "$ne": lambda: have != val, "$in": lambda: have in (val or ()),
                          "$nin": lambda: have not in (val or ()), "$gt": lambda: have is not None and have > val,
                          "$gte": lambda: have is not None and have >= val, "$lt": lambda: have is not None and have < val,
                          "$lte": lambda: have is not None and have <= val}
                check = checks.get(op)
                if check is None or not check():
                    return False
        elif meta.get(key) != want:
            return False
    return True


def _words(text: str) -> set:
    import re

    return {w for w in re.findall(r"[a-z0-9']+", str(text or "").lower()) if len(w) > 2}


class FakeMemory:
    """The memory palace's collection (Chroma's surface as ``memory_service`` uses it), honouring ``where``; ``query`` ranks by
    shared words (distance = 1 - overlap), which is all a scenario needs to find the row it is about."""

    def __init__(self) -> None:
        self.rows: dict[str, tuple[str, dict]] = {}

    def upsert(self, *, ids, documents, metadatas, **_kw):
        for i, d, m in zip(ids, documents, metadatas):
            self.rows[i] = (d, dict(m))

    add = upsert

    def update(self, *, ids, metadatas=None, documents=None, **_kw):
        for n, i in enumerate(ids):
            if i not in self.rows:
                continue
            doc, meta = self.rows[i]
            self.rows[i] = (documents[n] if documents else doc, dict(metadatas[n]) if metadatas else meta)

    def get(self, *, ids=None, where=None, include=None, limit=None, offset=None, **_kw):
        keys = [i for i in ids if i in self.rows] if ids is not None else list(self.rows)
        keys = [k for k in keys if _matches(self.rows[k][1], where)]
        if offset:
            keys = keys[offset:]
        if limit is not None:
            keys = keys[:limit]
        return {"ids": keys, "documents": [self.rows[i][0] for i in keys], "metadatas": [dict(self.rows[i][1]) for i in keys]}

    def delete(self, *, ids=None, where=None, **_kw):
        for k in [k for k in (ids if ids is not None else list(self.rows)) if k in self.rows and _matches(self.rows[k][1], where)]:
            del self.rows[k]

    def count(self) -> int:
        return len(self.rows)

    def query(self, *, query_texts=None, query_embeddings=None, n_results=10, where=None, include=None, **_kw):
        want = _words((query_texts or [""])[0])
        scored = []
        for k, (doc, meta) in self.rows.items():
            if not _matches(meta, where):
                continue
            have = _words(doc)
            overlap = len(want & have) / max(1, len(want | have))
            scored.append((1.0 - overlap, k))
        scored.sort()
        keys = [k for _, k in scored[:n_results]]
        return {"ids": [keys], "documents": [[self.rows[k][0] for k in keys]],
                "metadatas": [[dict(self.rows[k][1]) for k in keys]], "distances": [[d for d, _ in scored[:n_results]]]}
