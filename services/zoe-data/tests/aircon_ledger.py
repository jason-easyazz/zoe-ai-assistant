"""The call ledger for main's OWN home-control forms (helper for ``test_aircon_resolved_device.py``; not a test file itself).

``ledger(case, lane)`` drives one sentence through one lane - the voice Skybridge entry (router agreeing / disagreeing / veto
off), the typed chat lane (``detect_and_extract_intent``, the keyword gate with the head agreeing / disagreeing, the step the
chat routes take after a veto when this tree has it, ``execute_intent``) or the ``/api/skybridge/resolve`` route function - over a
fake home hub, and returns how many times each OUTSIDE call was made: the speaker-room lookup, ``may_control_home``, every hub
read by kind, every send. It needs nothing from this branch, so the same file runs on an export of main's tree to measure main's
ledger (the values pinned in the test). Every device, id and person is invented.
"""
from __future__ import annotations

import asyncio
import contextvars
import os
from collections import Counter

CASES = ("turn on the air con", "turn off the air con", "turn on the air con in the study", "set the air con to 23",
         "turn off the reading lamp", "is the air con on")
LANES = ("voice_agree", "voice_disagree", "voice_veto_off", "typed_agree", "typed_disagree", "route_panel")

UNIT = {"entity_id": "climate.test_study_unit", "name": "Study Air Conditioner", "domain": "climate", "state": "cool", "on": True,
        "available": True, "dimmable": False, "brightness": None, "target": 22.0, "current": 24.0, "min": 16.0, "max": 30.0,
        "step": 0.5, "modes": ["off", "auto", "cool", "heat"], "fan_modes": ["low", "high", "auto"]}
LAMP = {"entity_id": "light.test_reading_lamp", "name": "Reading Lamp", "domain": "light", "state": "on", "on": True,
        "available": True, "dimmable": True, "brightness": 80}
USER = "member-ledger-test"


def _verdict(domain, conf):
    return {"domain": domain, "two_stage": {"tool": None if domain == "chat" else "x", "domain": domain, "args": {},
                                            "shortlist": ["memory", "people"], "head_top": domain, "head_conf": conf,
                                            "gated": False}}


class _Patch:
    """Set module attributes for one run and put them back after (no pytest needed, so a plain process can use it)."""

    def __init__(self):
        self.saved = []

    def set(self, obj, name, value):
        self.saved.append((obj, name, getattr(obj, name)))
        setattr(obj, name, value)

    def undo(self):
        for obj, name, value in reversed(self.saved):
            setattr(obj, name, value)


def ledger(case: str, lane: str) -> dict:
    import fast_tiers
    import intent_router
    import panel_principal
    import skybridge_service
    import smart_home_service
    from routers import skybridge as sky_route

    calls: Counter = Counter()
    p = _Patch()

    async def list_devices(climate=False):
        calls["hub.list" + (".climate" if climate else "")] += 1
        return [dict(LAMP)] + ([dict(UNIT)] if climate else [])

    async def climate_devices():
        calls["hub.climate"] += 1
        return [dict(UNIT)]

    async def list_scenes():
        calls["hub.scenes"] += 1
        return []

    async def rooms_of(ids):
        calls["hub.rooms_of"] += 1
        return {}

    async def get_climate():
        calls["hub.get_climate"] += 1
        return None

    async def ha_get(path):
        calls["hub.get"] += 1
        return None

    async def post(path, payload, **asked):
        calls[f"send:{payload.get('entity_id')}:{payload.get('action')}"] += 1
        return {"message": "Successfully executed"}

    async def room_lookup(context, db):
        calls["room_lookup"] += 1
        return set()

    async def may_control_home(request, user, db=None):
        calls["may_control_home"] += 1
        return True

    async def mark_if_panel(request, user, db=None):
        return None

    p.set(smart_home_service, "list_devices", list_devices)
    p.set(smart_home_service, "_climate_devices", climate_devices)
    p.set(smart_home_service, "list_scenes", list_scenes)
    p.set(smart_home_service, "_rooms_of", rooms_of)
    p.set(smart_home_service, "get_climate", get_climate)
    p.set(smart_home_service, "_ha_get", ha_get)
    p.set(smart_home_service, "_ha_post", post)
    p.set(skybridge_service, "_room_eids_for_context", room_lookup)
    p.set(panel_principal, "may_control_home", may_control_home)
    p.set(panel_principal, "mark_if_panel", mark_if_panel)
    head = lane.endswith("agree") and not lane.endswith("disagree")
    p.set(fast_tiers, "intent_gate", lambda *a, **k: head)
    old_veto = os.environ.get("ZOE_SKYBRIDGE_ROUTER_VETO")
    if lane == "voice_veto_off":
        os.environ["ZOE_SKYBRIDGE_ROUTER_VETO"] = "false"
    else:
        os.environ.pop("ZOE_SKYBRIDGE_ROUTER_VETO", None)

    def turn():
        panel_principal.record_home_control(True)       # the panel's turn: allowed to drive the house
        if lane.startswith("voice"):
            router = _verdict("smart_home", 0.95) if lane == "voice_agree" else _verdict("chat", 0.82)
            asyncio.run(skybridge_service.resolve_skybridge_request(case, USER, router_decision=router))
        elif lane.startswith("typed"):
            intent = asyncio.run(intent_router.detect_and_extract_intent(case, USER))
            if intent is not None and not fast_tiers.keyword_intent_allowed(intent.name, case, lane="chat"):
                exempt = getattr(intent_router, "climate_veto_exemption", None)
                intent = asyncio.run(exempt(intent, case)) if exempt is not None else None
            if intent is not None:
                asyncio.run(intent_router.execute_intent(intent, USER))
        else:
            asyncio.run(sky_route.resolve_skybridge_command({"message": case}, user={"user_id": "guest", "role": "guest"},
                                                            db=None, request=None))

    try:
        contextvars.Context().run(turn)
    finally:
        p.undo()
        if old_veto is None:
            os.environ.pop("ZOE_SKYBRIDGE_ROUTER_VETO", None)
        else:
            os.environ["ZOE_SKYBRIDGE_ROUTER_VETO"] = old_veto
    return dict(sorted(calls.items()))


def all_ledgers() -> dict:
    return {f"{lane}|{case}": ledger(case, lane) for lane in LANES for case in CASES}
