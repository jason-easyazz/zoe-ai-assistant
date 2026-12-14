#!/usr/bin/env python3
"""
Zoe Home Assistant MCP Bridge Service
Provides MCP tools for controlling Home Assistant devices and automations
"""

from fastapi import FastAPI, HTTPException, Query, Depends, Request
from pydantic import BaseModel
from typing import List, Optional, Dict, Any
from datetime import datetime
import asyncio
import httpx
import re
from urllib.parse import quote
import json
import logging
import os
import sys
import asyncio
import time
from pathlib import Path

# Add parent directory to path for imports
sys.path.append('/app')
# ... and main.py's own directory, so the module resolves when tests load main.py by path.
sys.path.append(str(Path(__file__).resolve().parent))

from ha_tool_names import (  # noqa: E402 — same directory as main.py (volume-mounted /app)
    PREFIXED_SINCE,
    UNPREFIXED_BREAKS_IN,
    HaToolNameSchemeDetector,
    UnknownHaToolError,
    ha_tool_name,
    normalize_tool_name,
    script_tool_name,
    tool_table,
)

app = FastAPI(title="Zoe Home Assistant MCP Bridge", version="1.0.0")

# -- Logging ------------------------------------------------------------------
# 2026-10-04 container log review. Two defects made this container's log useless:
#   1. 99.9% of it was access lines for the Docker healthcheck (GET /, every 30 s) and the
#      zoe-data entity poll (GET /entities, ~every 10 s) -- 122 MB in weeks, all "200".
#   2. The failures were INVISIBLE. /entities (and friends) catch the HTTPException raised
#      by _make_request and answer HTTP 200 with {"error": ..., "status": ...}, so an expired
#      HA token (401), an HA restart (503) or a timeout (408) left no trace here at all.
# Fix: drop only SUCCESSFUL polls from the access log, and WARN (rate-limited) on every HA
# failure at the one place they all pass through.
logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s %(message)s")
log = logging.getLogger("zoe.ha_bridge")

_QUIET_POLLS = frozenset({("GET", "/"), ("GET", "/entities")})


class QuietPollAccessFilter(logging.Filter):
    """Drop 2xx/3xx ``uvicorn.access`` records for the health + entity polls.

    uvicorn's access record args are ``(client_addr, method, full_path, http_version,
    status_code)``. Anything that does not look like that, or any status >= 400, passes.
    """

    def filter(self, record: logging.LogRecord) -> bool:
        try:
            _client, method, full_path, _version, status = record.args  # type: ignore[misc]
            path = str(full_path).split("?", 1)[0]
            return not (int(status) < 400 and (str(method), path) in _QUIET_POLLS)
        except (TypeError, ValueError):
            return True


logging.getLogger("uvicorn.access").addFilter(QuietPollAccessFilter())

# One WARNING per (method, endpoint head incl. domain/service, status) per interval, so an HA outage polled every
# 10 s costs a handful of lines an hour instead of one per request.
_FAILURE_LOG_INTERVAL_S = 60.0
_failure_last_logged: Dict[tuple, float] = {}


def _log_ha_failure(method: str, endpoint: str, status: int, reason: str) -> None:
    # services/<domain>/<service> must not collapse into one "services" bucket: a second,
    # different failing control inside the interval is its own line. First three segments.
    key = (method.upper(), "/".join(endpoint.split("/")[:3]), status)
    now = time.monotonic()
    last = _failure_last_logged.get(key)
    if last is not None and now - last < _FAILURE_LOG_INTERVAL_S:
        return
    _failure_last_logged[key] = now
    log.warning("HA request failed: %s /api/%s -> %s (%s)", method.upper(), endpoint, status, reason)


# Configuration
HA_BASE_URL = os.getenv("HA_BASE_URL", "http://homeassistant:8123")
HA_ACCESS_TOKEN = os.getenv("HA_ACCESS_TOKEN", "")
ZOE_HA_VOICE_INGRESS_URL = os.getenv("ZOE_HA_VOICE_INGRESS_URL", "http://host.docker.internal:8000").rstrip("/")
ZOE_HA_VOICE_TOKEN = os.getenv("ZOE_HA_VOICE_TOKEN", "")

# Initialize Home Assistant bridge service
class HomeAssistantBridge:
    def __init__(self, base_url: str, access_token: str):
        self.base_url = base_url.rstrip('/')
        self.access_token = access_token
        self.headers = {
            "Authorization": f"Bearer {access_token}",
            "Content-Type": "application/json"
        }
    
    async def _make_request(self, method: str, endpoint: str, data: Dict = None) -> Dict:
        """Make HTTP request to Home Assistant API"""
        url = f"{self.base_url}/api/{endpoint}"
        
        async with httpx.AsyncClient() as client:
            try:
                if method.upper() == "GET":
                    response = await client.get(url, headers=self.headers, timeout=10.0)
                elif method.upper() == "POST":
                    response = await client.post(url, headers=self.headers, json=data, timeout=10.0)
                elif method.upper() == "PUT":
                    response = await client.put(url, headers=self.headers, json=data, timeout=10.0)
                else:
                    raise ValueError(f"Unsupported HTTP method: {method}")
                
                if response.status_code == 200:
                    return response.json()
                else:
                    _log_ha_failure(method, endpoint, response.status_code, "non-200 from Home Assistant")
                    raise HTTPException(
                        status_code=response.status_code,
                        detail="Home Assistant request failed",
                    )
                    
            except httpx.TimeoutException:
                _log_ha_failure(method, endpoint, 408, "timeout")
                raise HTTPException(status_code=408, detail="Home Assistant request timeout")
            except httpx.ConnectError:
                _log_ha_failure(method, endpoint, 503, "cannot connect")
                raise HTTPException(status_code=503, detail="Cannot connect to Home Assistant")
            except HTTPException:
                raise
            except Exception as e:
                _log_ha_failure(method, endpoint, 500, type(e).__name__)
                raise HTTPException(status_code=500, detail=f"Home Assistant API error: {str(e)}")

    async def _get_states_by_domain(self, domain: str) -> List[Dict]:
        """Get Home Assistant state entities for a domain."""
        prefix = f"{domain}."
        states = await self.get_states()
        return [s for s in states if s.get("entity_id", "").startswith(prefix)]
    
    async def get_states(self) -> List[Dict]:
        """Get all entity states from Home Assistant"""
        return await self._make_request("GET", "states")
    
    async def get_services(self) -> Dict:
        """Get all available services from Home Assistant"""
        return await self._make_request("GET", "services")

    async def get_config(self) -> Dict:
        """Get HA core config (``version`` drives the LLM tool-name scheme)."""
        return await self._make_request("GET", "config")
    
    async def call_service(self, domain: str, service: str, entity_id: str = None, data: Dict = None) -> Dict:
        """Call a Home Assistant service"""
        endpoint = f"services/{domain}/{service}"
        payload = {}
        
        if entity_id:
            payload["entity_id"] = entity_id
        if data:
            payload.update(data)
        
        return await self._make_request("POST", endpoint, payload)
    
    async def get_automations(self) -> List[Dict]:
        """Get all automations from Home Assistant"""
        return await self._get_states_by_domain("automation")
    
    async def trigger_automation(self, automation_id: str) -> Dict:
        """Trigger an automation"""
        return await self.call_service("automation", "trigger", automation_id)
    
    async def get_scenes(self) -> List[Dict]:
        """Get all scenes from Home Assistant"""
        return await self._get_states_by_domain("scene")
    
    async def activate_scene(self, scene_id: str) -> Dict:
        """Activate a scene"""
        return await self.call_service("scene", "turn_on", scene_id)
    
    async def get_scripts(self) -> List[Dict]:
        """Get all scripts from Home Assistant"""
        return await self._get_states_by_domain("script")
    
    async def run_script(self, script_id: str, variables: Dict = None) -> Dict:
        """Run a script"""
        data = {}
        if variables:
            data["variables"] = variables
        return await self.call_service("script", "turn_on", script_id, data)

# Initialize bridge
ha_bridge = HomeAssistantBridge(HA_BASE_URL, HA_ACCESS_TOKEN)

# HA >= 2026.9 domain-prefixes every LLM/MCP tool name (intent__HassTurnOn); detected
# once from /api/config and cached for the process. See ha_tool_names.py.
tool_name_scheme = HaToolNameSchemeDetector(ha_bridge.get_config)

# Pydantic models
# Climate settings /devices/control accepts, each with the one field it must carry. Which VALUES a unit takes (its modes,
# its fan speeds) is the unit's own list in its state attributes: this bridge never keeps a copy.
_CLIMATE_SETTING_FIELD = {
    "set_hvac_mode": "hvac_mode",
    "set_fan_mode": "fan_mode",
    "set_swing_mode": "swing_mode",
    "set_preset_mode": "preset_mode",
}
_CLIMATE_ONLY_ACTIONS = frozenset({"set_temperature", *_CLIMATE_SETTING_FIELD})


_CLIMATE_LISTS = {"hvac_mode": "hvac_modes", "fan_mode": "fan_modes", "swing_mode": "swing_modes", "preset_mode": "preset_modes"}
_CLIMATE_TEMPERATURES = ("temperature", "target_temp_high", "target_temp_low")


#: how long the pre-send read of the unit's state may take before the setting is sent unchecked, as it always was
CLIMATE_STATE_READ_S = 1.5


def _climate_refusal(action: str, data: Dict[str, Any], attrs: Dict[str, Any]) -> str:
    """Why this climate setting must not be sent to this unit, or "". Judged ONLY against what the unit itself reports, and
    only where it reports something: a value outside its reported min / max, or a mode / fan / preset / swing not in its own
    list. Anything the unit does not report (no limits, no list, a value that is not a number) is not judged here: the
    command goes as it always did and Home Assistant decides."""
    if action == "set_temperature":
        low, high = attrs.get("min_temp"), attrs.get("max_temp")      # only NUMBERS are limits: a string is no limit
        for key in (k for k in _CLIMATE_TEMPERATURES if k in data):
            value = data[key]
            if isinstance(value, bool) or not isinstance(value, (int, float)):
                continue
            if isinstance(low, (int, float)) and value < low or isinstance(high, (int, float)) and value > high:
                return f"{key} {value:g} is outside this unit's range ({low} to {high})"
        return ""
    field = _CLIMATE_SETTING_FIELD[action]
    offered = attrs.get(_CLIMATE_LISTS[field])
    if not isinstance(offered, list) or not offered:
        return ""
    if data[field] not in offered:
        return f"{field} '{data[field]}' is not one of this unit's: {', '.join(str(m) for m in offered)}"
    return ""


class DeviceControlRequest(BaseModel):
    entity_id: str
    action: str  # 'turn_on', 'turn_off', 'toggle', 'set_brightness', 'set_color', etc.
    data: Optional[Dict[str, Any]] = None
    # asked by Zoe ONLY while her home door is on: check the value against the unit's own state first (fail-open). Absent =
    # main's behaviour exactly: the command is sent with no extra read.
    check_limits: bool = False

class AutomationTriggerRequest(BaseModel):
    automation_id: str
    variables: Optional[Dict[str, Any]] = None

class SceneActivateRequest(BaseModel):
    scene_id: str

class ScriptRunRequest(BaseModel):
    script_id: str
    variables: Optional[Dict[str, Any]] = None


class VoiceWakeRequest(BaseModel):
    panel_id: str = "zoe-touch-pi"
    source: str = "ha_assist"


class VoiceTurnRequest(BaseModel):
    panel_id: str = "zoe-touch-pi"
    transcript: str
    session_id: Optional[str] = None
    source: str = "ha_assist"

# API Endpoints
@app.get("/")
async def root():
    """Service health check"""
    try:
        # Test connection to Home Assistant
        states = await ha_bridge.get_states()
        return {
            "service": "Zoe Home Assistant MCP Bridge",
            "status": "healthy",
            "version": "1.0.0",
            "ha_connected": True,
            "entities_count": len(states),
            "tool_name_scheme": (
                tool_name_scheme.cached.scheme if tool_name_scheme.cached else "undetected"
            ),
        }
    except Exception as e:
        return {
            "service": "Zoe Home Assistant MCP Bridge",
            "status": "unhealthy",
            "version": "1.0.0",
            "ha_connected": False,
            "error": str(e)
        }

@app.get("/entities")
async def get_entities(
    domain: Optional[str] = Query(None, description="Filter by domain (e.g., 'light', 'switch', 'sensor')"),
    state: Optional[str] = Query(None, description="Filter by state (e.g., 'on', 'off')")
):
    """Get all entities from Home Assistant with optional filtering"""
    try:
        states = await ha_bridge.get_states()
        
        # Filter by domain if specified
        if domain:
            states = [s for s in states if s.get("entity_id", "").startswith(f"{domain}.")]
        
        # Filter by state if specified
        if state:
            states = [s for s in states if s.get("state") == state]
        
        # Format response
        entities = []
        for state in states:
            entities.append({
                "entity_id": state.get("entity_id"),
                "state": state.get("state"),
                "attributes": state.get("attributes", {}),
                "last_changed": state.get("last_changed"),
                "last_updated": state.get("last_updated")
            })
        
        return {"entities": entities, "count": len(entities)}
        
    except HTTPException as e:
        # Return a proper error response instead of raising
        return {
            "entities": [],
            "count": 0,
            "error": e.detail,
            "status": e.status_code
        }
    except Exception as e:
        return {
            "entities": [],
            "count": 0,
            "error": f"Failed to get entities: {str(e)}",
            "status": 500
        }

@app.get("/entities/{entity_id}")
async def get_entity(entity_id: str):
    """Get specific entity state from Home Assistant"""
    try:
        states = await ha_bridge.get_states()
        
        entity = next((s for s in states if s.get("entity_id") == entity_id), None)
        if not entity:
            raise HTTPException(status_code=404, detail="Entity not found")
        
        return {
            "entity_id": entity.get("entity_id"),
            "state": entity.get("state"),
            "attributes": entity.get("attributes", {}),
            "last_changed": entity.get("last_changed"),
            "last_updated": entity.get("last_updated")
        }
        
    except HTTPException:
        raise
    except Exception as e:
        raise HTTPException(status_code=500, detail=str(e))

@app.post("/devices/control")
async def control_device(request: DeviceControlRequest, http_request: Request = None):
    """Control a device (light, switch, etc.) in Home Assistant"""
    try:
        entity_id = request.entity_id
        action = request.action
        data = request.data or {}
        
        domain = entity_id.split(".")[0]

        # input_number.set_value — used for thermostat sliders
        if action == "set_value" and domain == "input_number":
            service_data = {"entity_id": entity_id, "value": data.get("value", 0)}
            result = await ha_bridge.call_service("input_number", "set_value", entity_id, service_data)
            return {"message": f"Set {entity_id} to {data.get('value')}", "result": result}

        # a fan's preset is Home Assistant's own fan.set_preset_mode (sent through, as on main): only climate settings are guarded
        if action in _CLIMATE_ONLY_ACTIONS and domain != "climate" and not (action == "set_preset_mode" and domain == "fan"):
            raise HTTPException(
                status_code=400,
                detail=f"{action} is only supported for climate entities",
            )
        # A climate setting names its ONE field (hvac_mode / fan_mode / swing_mode / preset_mode). Refuse a call without
        # it here: Home Assistant would answer 400 with a schema dump, and a caller that sent the wrong key would see
        # that as "the air conditioner is broken".
        needed = _CLIMATE_SETTING_FIELD.get(action)
        if needed and not isinstance(data.get(needed), str):
            raise HTTPException(status_code=400, detail=f"{action} needs a '{needed}' string")
        if action in _CLIMATE_ONLY_ACTIONS and domain == "climate" and (request.check_limits or (http_request is not None and http_request.headers.get("x-zoe-check-limits") == "1")):
            # Only when the caller asks (Zoe, with her home door on): with it off every climate call is main's, no extra read.
            # Checked against the unit's own state BEFORE the call, FAIL-OPEN: a temperature outside its reported range or a
            # mode / fan / preset / swing not in its own list is refused with the reason; a state read that fails, is slower
            # than CLIMATE_STATE_READ_S or reports nothing to judge by sends the command exactly as before (Home Assistant
            # decides). A slow or failing read never blocks a control that used to work.
            try:
                unit = await asyncio.wait_for(ha_bridge._make_request("GET", f"states/{entity_id}"), CLIMATE_STATE_READ_S)
            except Exception:  # noqa: BLE001 - not knowing the unit's limits is not a reason to refuse
                log.info("climate pre-check skipped for %s: state not read", action)
                unit = None
            try:
                attrs = unit.get("attributes") if isinstance(unit, dict) else None
                why_not = _climate_refusal(action, data, attrs) if isinstance(attrs, dict) else ""
            except Exception:  # noqa: BLE001 - a state of any unusable shape is a state not read: the command goes as before
                log.info("climate pre-check skipped for %s: state not usable", action)
                why_not = ""
            if why_not:
                raise HTTPException(status_code=400, detail=why_not)

        # Map common actions to Home Assistant services
        service_mapping = {
            "turn_on": "turn_on",
            "turn_off": "turn_off",
            "toggle": "toggle",
            "set_brightness": "turn_on",
            "set_color": "turn_on",
            "set_temperature": "set_temperature",
            # climate settings (same name as the Home Assistant service)
            "set_hvac_mode": "set_hvac_mode",
            "set_fan_mode": "set_fan_mode",
            "set_swing_mode": "set_swing_mode",
            "set_preset_mode": "set_preset_mode",
            # media_player
            "media_play": "media_play",
            "media_pause": "media_pause",
            "media_next_track": "media_next_track",
            "media_previous_track": "media_previous_track",
            "volume_up": "volume_up",
            "volume_down": "volume_down",
            "volume_set": "volume_set",
            "play_media": "play_media",
        }
        
        if action not in service_mapping:
            raise HTTPException(status_code=400, detail=f"Unsupported action: {action}")
        
        service = service_mapping[action]
        
        # Prepare service data
        service_data = {"entity_id": entity_id}
        
        if action == "set_brightness" and "brightness" in data:
            service_data["brightness"] = data["brightness"]
        elif action == "set_brightness" and "brightness_pct" in data:
            service_data["brightness_pct"] = data["brightness_pct"]
        elif action == "set_color" and "rgb_color" in data:
            service_data["rgb_color"] = data["rgb_color"]
        elif action == "volume_set" and "volume_level" in data:
            service_data["volume_level"] = data["volume_level"]
        elif action == "play_media":
            service_data["media_content_id"] = data.get("media_content_id", "")
            service_data["media_content_type"] = data.get("media_content_type", "music")
        
        # Pass through any extra data fields
        for k, v in data.items():
            if k not in service_data:
                service_data[k] = v
        
        result = await ha_bridge.call_service(domain, service, entity_id, service_data)
        
        return {
            "message": f"Successfully executed {action} on {entity_id}",
            "result": result
        }
        
    except HTTPException:
        raise
    except Exception as e:
        raise HTTPException(status_code=500, detail=str(e))

@app.get("/lights")
async def get_lights():
    """Get all lights from Home Assistant"""
    try:
        states = await ha_bridge.get_states()
        lights = [s for s in states if s.get("entity_id", "").startswith("light.")]
        
        formatted_lights = []
        for light in lights:
            attributes = light.get("attributes", {})
            formatted_lights.append({
                "entity_id": light.get("entity_id"),
                "name": attributes.get("friendly_name", light.get("entity_id")),
                "state": light.get("state"),
                "brightness": attributes.get("brightness"),
                "color_temp": attributes.get("color_temp"),
                "rgb_color": attributes.get("rgb_color"),
                "supported_features": attributes.get("supported_features", 0)
            })
        
        return {"lights": formatted_lights, "count": len(formatted_lights)}

    except HTTPException:
        raise
    except Exception as e:
        raise HTTPException(status_code=500, detail=str(e))

@app.get("/switches")
async def get_switches():
    """Get all switches from Home Assistant"""
    try:
        states = await ha_bridge.get_states()
        switches = [s for s in states if s.get("entity_id", "").startswith("switch.")]
        
        formatted_switches = []
        for switch in switches:
            attributes = switch.get("attributes", {})
            formatted_switches.append({
                "entity_id": switch.get("entity_id"),
                "name": attributes.get("friendly_name", switch.get("entity_id")),
                "state": switch.get("state"),
                "device_class": attributes.get("device_class")
            })
        
        return {"switches": formatted_switches, "count": len(formatted_switches)}

    except HTTPException:
        raise
    except Exception as e:
        raise HTTPException(status_code=500, detail=str(e))

@app.get("/sensors")
async def get_sensors():
    """Get all sensors from Home Assistant"""
    try:
        states = await ha_bridge.get_states()
        sensors = [s for s in states if s.get("entity_id", "").startswith("sensor.")]
        
        formatted_sensors = []
        for sensor in sensors:
            attributes = sensor.get("attributes", {})
            formatted_sensors.append({
                "entity_id": sensor.get("entity_id"),
                "name": attributes.get("friendly_name", sensor.get("entity_id")),
                "state": sensor.get("state"),
                "unit_of_measurement": attributes.get("unit_of_measurement"),
                "device_class": attributes.get("device_class")
            })
        
        return {"sensors": formatted_sensors, "count": len(formatted_sensors)}

    except HTTPException:
        raise
    except Exception as e:
        raise HTTPException(status_code=500, detail=str(e))

@app.get("/automations")
async def get_automations():
    """Get all automations from Home Assistant"""
    try:
        automations = await ha_bridge.get_automations()
        
        formatted_automations = []
        for automation in automations:
            formatted_automations.append({
                "entity_id": automation.get("entity_id"),
                "name": automation.get("attributes", {}).get("friendly_name", automation.get("entity_id")),
                "state": automation.get("state"),
                "last_triggered": automation.get("attributes", {}).get("last_triggered")
            })
        
        return {"automations": formatted_automations, "count": len(formatted_automations)}

    except HTTPException:
        raise
    except Exception as e:
        raise HTTPException(status_code=500, detail=str(e))

@app.post("/automations/trigger")
async def trigger_automation(request: AutomationTriggerRequest):
    """Trigger an automation in Home Assistant"""
    try:
        result = await ha_bridge.trigger_automation(request.automation_id)
        
        return {
            "message": f"Successfully triggered automation {request.automation_id}",
            "result": result
        }
        
    except HTTPException:
        raise
    except Exception as e:
        raise HTTPException(status_code=500, detail=str(e))

@app.get("/scenes")
async def get_scenes():
    """Get all scenes from Home Assistant"""
    try:
        scenes = await ha_bridge.get_scenes()
        
        formatted_scenes = []
        for scene in scenes:
            formatted_scenes.append({
                "entity_id": scene.get("entity_id"),
                "name": scene.get("attributes", {}).get("friendly_name", scene.get("entity_id")),
                "state": scene.get("state")
            })
        
        return {"scenes": formatted_scenes, "count": len(formatted_scenes)}

    except HTTPException:
        raise
    except Exception as e:
        raise HTTPException(status_code=500, detail=str(e))

@app.post("/scenes/activate")
async def activate_scene(request: SceneActivateRequest):
    """Activate a scene in Home Assistant"""
    try:
        result = await ha_bridge.activate_scene(request.scene_id)
        
        return {
            "message": f"Successfully activated scene {request.scene_id}",
            "result": result
        }
        
    except HTTPException:
        raise
    except Exception as e:
        raise HTTPException(status_code=500, detail=str(e))

# -- What a scene or a script DOES (read-only) ----------------------------------------------------------------------
# zoe-data decides who may run one (an adult only when it unlocks or opens something, or cannot be read). This endpoint
# adds no ability to act and returns only entity ids, service names and target states: no names, no free text. Anything
# it cannot fetch or does not recognise is answered {"readable": false, "reason": <closed code>} with HTTP 200.
_NO_OP_STEPS = frozenset({"delay", "wait_template", "variables", "stop", "condition"})
_CONTAINER_STEPS = frozenset({"sequence", "parallel", "repeat", "choose", "default", "if", "then", "else"})
_STEP_NOISE = frozenset({"alias", "enabled", "continue_on_error", "metadata", "response_variable", "conditions", "count",
                         "while", "until", "for_each"})


_SELECTOR_KEYS = frozenset({"area_id", "device_id", "label_id", "floor_id"})
_DEFINITION_ID = re.compile(r"^(scene|script)\.[a-z0-9_]+$")


class _Unreadable(Exception):
    """A step this reader does not recognise: the whole definition is unreadable."""


def _plain(value: Any) -> str:
    if not isinstance(value, str) or not value.strip() or "{{" in value or "{%" in value:
        raise _Unreadable("templated_or_not_text")
    return value.strip().lower()


def _entity_ids(value: Any) -> List[str]:
    if value is None:
        return []
    items = value if isinstance(value, list) else str(value).split(",") if isinstance(value, str) else None
    if items is None:
        raise _Unreadable("target_shape")
    return [_plain(i) for i in items]


def _names_a_selector(value: Any, depth: int = 0) -> bool:
    """Does this call data name an area, a device, a label or a floor anywhere in it? Home Assistant resolves those to
    entities this reader cannot see, in ``data`` and ``service_data`` exactly as in ``target``."""
    if depth > 8:
        raise _Unreadable("data_shape")
    if isinstance(value, dict):
        return any(str(k).strip().lower() in _SELECTOR_KEYS or _names_a_selector(v, depth + 1) for k, v in value.items())
    return isinstance(value, list) and any(_names_a_selector(v, depth + 1) for v in value)


# What a scene member's stored attributes can make Home Assistant SEND when the scene is applied: a media player restored with
# a content id is told to play it (an address is fetched by the player), a remote with an activity runs a stored command
# sequence. zoe-data is given states only, so a member carrying any of these makes the whole scene unreadable.
_PAYLOAD_KEYS = frozenset({"media_content_id", "activity", "command", "payload", "url", "code"})


def _names_a_payload(value: Any, depth: int = 0) -> bool:
    if depth > 8:
        raise _Unreadable("data_shape")
    if isinstance(value, dict):
        return any(str(k).strip().lower() in _PAYLOAD_KEYS or _names_a_payload(v, depth + 1) for k, v in value.items())
    return isinstance(value, list) and any(_names_a_payload(v, depth + 1) for v in value)


def _moves(value: Any, depth: int = 0) -> bool:
    """Does this member carry a position or a tilt, at ANY depth (a stored ``attributes`` block included), that is not a
    plain 0? Anything this cannot read (too deep, a template, a string, a list under such a key) counts as moving."""
    if depth > 8:
        return True
    if isinstance(value, dict):
        for key, inner in value.items():
            name = str(key).lower()
            if "position" in name or "tilt" in name:
                if isinstance(inner, bool) or not isinstance(inner, (int, float)) or inner != 0:
                    return True
            elif _moves(inner, depth + 1):
                return True
        return False
    return isinstance(value, list) and any(_moves(v, depth + 1) for v in value)


def _scene_state(target: Any) -> str:
    """The state a scene sets one member to, or "" when it is not known. A member given a position or tilt that is not 0, anywhere in what
    is stored for it, is not known to be closed whatever its ``state`` says: Home Assistant moves a cover or a valve to the position. A member whose
    stored attributes carry a payload (``_PAYLOAD_KEYS``) is not a state at all: the scene is unreadable."""
    if isinstance(target, dict):
        if _names_a_payload(target):
            raise _Unreadable("payload")
        if _moves(target):
            return ""
        target = target.get("state")
    state = target.strip().lower() if isinstance(target, str) else ""
    return state if state in _SCENE_STATES else ""      # a fixed vocabulary only: a member's state can be free text


# The only target states this endpoint repeats. Anything else (an input_text's words, a sensor reading) is returned as "".
_SCENE_STATES = frozenset({
    "on", "off", "open", "opening", "closed", "closing", "locked", "locking", "unlocked", "unlocking", "disarmed", "armed_home",
    "armed_away", "armed_night", "armed_vacation", "armed_custom_bypass", "arming", "pending", "triggered", "playing", "paused",
    "idle", "standby", "heat", "cool", "auto", "heat_cool", "dry", "fan_only", "home", "not_home", "unavailable", "unknown"})


def _script_calls(steps: Any, depth: int = 0) -> List[Dict[str, str]]:
    """Every service call in a script's sequence as {"service", "entity_id"} (entity_id "" when the call names none)."""
    if depth > 8 or not isinstance(steps, list):
        raise _Unreadable("sequence_shape")
    calls: List[Dict[str, str]] = []
    for step in steps:
        if not isinstance(step, dict):
            raise _Unreadable("step_shape")
        keys = set(step) - _STEP_NOISE
        if "action" in step and "service" in step:
            raise _Unreadable("call_shape")      # two names for one call: which one runs is not this reader's guess
        service = step.get("action", step.get("service"))
        if service is not None:
            if keys - {"action", "service", "target", "data", "entity_id", "service_data"}:
                raise _Unreadable("call_shape")      # service_template, data_template, a call mixed with a block ...
            target, data, service_data = (step.get(k) if step.get(k) is not None else {} for k in ("target", "data", "service_data"))
            if not all(isinstance(block, dict) for block in (target, data, service_data)):
                raise _Unreadable("target_kind")      # a whole block that is a template or a list
            if set(target) - {"entity_id"} or _names_a_selector(data) or _names_a_selector(service_data):
                raise _Unreadable("target_kind")      # a device, an area, a label or a floor, wherever it is written:
            #                                           which entities that reaches is not knowable here
            ids = (_entity_ids(target.get("entity_id")) + _entity_ids(step.get("entity_id"))
                   + _entity_ids(data.get("entity_id")) + _entity_ids(service_data.get("entity_id")))
            calls += [{"service": _plain(service), "entity_id": e} for e in (ids or [""])]
        elif keys and keys <= _NO_OP_STEPS:
            continue
        elif keys and keys <= _CONTAINER_STEPS:
            for key in [k for k in step if k in keys]:      # the definition's own order
                inner = step[key]
                if key == "repeat":
                    inner = inner.get("sequence") if isinstance(inner, dict) else None
                elif key == "choose":
                    inner = [{"sequence": o.get("sequence")} if isinstance(o, dict) else o for o in (inner or [])]
                elif key == "if":
                    continue                                    # conditions: nothing is called
                calls += _script_calls(inner, depth + 1)
        else:
            raise _Unreadable("step_kind")      # a scene step, a device action, an event, anything newer than this reader
    return calls


@app.get("/definitions/{entity_id}")
async def get_definition(entity_id: str):
    """What ``scene.<x>`` or ``script.<x>`` does: {"readable": true, "actions": [{"entity_id", "service", "state"}]}."""
    try:
        domain, _, object_id = entity_id.partition(".")
        if not _DEFINITION_ID.match(entity_id):
            raise _Unreadable("entity_id_shape")
        if domain == "script":
            config = await ha_bridge._make_request("GET", f"config/script/config/{object_id}")
            if not isinstance(config, dict) or "sequence" not in config:
                raise _Unreadable("config_shape")
            return {"readable": True, "actions": [dict(c, state="") for c in _script_calls(config["sequence"])]}
        if domain != "scene":
            raise _Unreadable("not_a_scene_or_script")
        state = await ha_bridge._make_request("GET", f"states/{entity_id}")
        attrs = state.get("attributes") if isinstance(state, dict) else None
        members = _entity_ids(attrs.get("entity_id")) if isinstance(attrs, dict) and "entity_id" in attrs else None
        if not members:
            raise _Unreadable("no_members")
        if not attrs.get("id"):
            # A scene written in YAML has no config this API can read. Its member list alone does not say what it sets them
            # to, so it is unreadable (the contract: anything outside the UI config API is adult-only).
            raise _Unreadable("no_config_id")
        states: Dict[str, str] = {}
        # A read that fails, times out or is not a 200 raises here and the whole scene is unreadable (never "members with
        # unknown states": the config may name members the state does not).
        config = await ha_bridge._make_request("GET", f"config/scene/config/{quote(str(attrs['id']), safe='')}")
        entities = config.get("entities") if isinstance(config, dict) else None
        if not isinstance(entities, dict):
            raise _Unreadable("config_shape")
        for member, target in entities.items():
            states[_plain(member)] = _scene_state(target)
        return {"readable": True, "actions": [{"entity_id": m, "service": "", "state": states.get(m, "")}
                                              for m in sorted(set(members) | set(states))]}
    except _Unreadable as exc:
        return {"readable": False, "reason": str(exc)}
    except HTTPException as exc:
        return {"readable": False, "reason": f"home_assistant_{exc.status_code}"}
    except Exception as exc:  # noqa: BLE001 - never an error to the caller: not knowing is "unreadable"
        return {"readable": False, "reason": type(exc).__name__}


@app.get("/scripts")
async def get_scripts():
    """Get all scripts from Home Assistant"""
    try:
        scripts = await ha_bridge.get_scripts()
        
        formatted_scripts = []
        for script in scripts:
            formatted_scripts.append({
                "entity_id": script.get("entity_id"),
                "name": script.get("attributes", {}).get("friendly_name", script.get("entity_id")),
                "state": script.get("state")
            })
        
        return {"scripts": formatted_scripts, "count": len(formatted_scripts)}

    except HTTPException:
        raise
    except Exception as e:
        raise HTTPException(status_code=500, detail=str(e))

@app.post("/scripts/run")
async def run_script(request: ScriptRunRequest):
    """Run a script in Home Assistant"""
    try:
        result = await ha_bridge.run_script(request.script_id, request.variables)
        
        return {
            "message": f"Successfully ran script {request.script_id}",
            "result": result
        }
        
    except HTTPException:
        raise
    except Exception as e:
        raise HTTPException(status_code=500, detail=str(e))

@app.get("/services")
async def get_services():
    """Get all available services from Home Assistant"""
    try:
        services = await ha_bridge.get_services()
        
        return {"services": services}
        
    except HTTPException as e:
        # Return a proper error response instead of raising
        return {
            "services": {},
            "error": e.detail,
            "status": e.status_code
        }
    except Exception as e:
        return {
            "services": {},
            "error": f"Failed to get services: {str(e)}",
            "status": 500
        }

@app.get("/tools/names")
async def get_tool_names():
    """The HA LLM tool-name scheme the connected HA speaks, and the full base→name table.

    Consumers (zoe-data, the brain, prompts) MUST spell HA tool names through this
    table rather than hard-coding ``HassTurnOn`` / ``intent__HassTurnOn``: HA 2026.9
    prefixed every name and 2027.3 rejects the unprefixed ones.
    """
    detected = await tool_name_scheme.detect()
    return {
        "scheme": detected.scheme,
        "ha_version": detected.ha_version,
        "source": detected.source,
        "prefixed_since": ".".join(map(str, PREFIXED_SINCE)),
        "unprefixed_breaks_in": ".".join(map(str, UNPREFIXED_BREAKS_IN)),
        "tools": tool_table(detected.scheme),
        "script_tool_example": script_tool_name("script.example", detected.scheme),
    }


@app.get("/tools/names/{name}")
async def resolve_tool_name(name: str):
    """Normalise a tool name given in EITHER scheme; unknown names are 404, never echoed.

    The detected scheme is passed through so a legacy HA's bare script names
    (``morning``, ``_3am_check``) resolve; on a prefixed HA those stay 404.
    """
    detected = await tool_name_scheme.detect()
    try:
        base = normalize_tool_name(name, scheme=detected.scheme)
    except UnknownHaToolError as e:
        raise HTTPException(status_code=404, detail=str(e))
    if base.startswith("script."):
        legacy, prefixed = script_tool_name(base, "legacy"), script_tool_name(base, "prefixed")
    else:
        legacy, prefixed = ha_tool_name(base, "legacy"), ha_tool_name(base, "prefixed")
    return {
        "base": base,
        "legacy": legacy,
        "prefixed": prefixed,
        "active": prefixed if detected.scheme == "prefixed" else legacy,
        "scheme": detected.scheme,
    }

@app.get("/analysis")
async def analyze_home_assistant():
    """Get comprehensive analysis of Home Assistant setup"""
    try:
        states = await ha_bridge.get_states()
        automations = [s for s in states if s.get("entity_id", "").startswith("automation.")]
        scenes = [s for s in states if s.get("entity_id", "").startswith("scene.")]
        scripts = [s for s in states if s.get("entity_id", "").startswith("script.")]
        
        # Analyze entities by domain
        domains = {}
        for state in states:
            domain = state.get("entity_id", "").split(".")[0]
            if domain not in domains:
                domains[domain] = {"count": 0, "states": {}}
            domains[domain]["count"] += 1
            
            entity_state = state.get("state")
            if entity_state not in domains[domain]["states"]:
                domains[domain]["states"][entity_state] = 0
            domains[domain]["states"][entity_state] += 1
        
        # Calculate insights
        total_entities = len(states)
        total_automations = len(automations)
        total_scenes = len(scenes)
        total_scripts = len(scripts)
        
        # Find most common domains
        most_common_domain = max(domains.keys(), key=lambda k: domains[k]["count"]) if domains else None
        
        # Find entities that are on
        on_entities = sum(1 for state in states if state.get("state") == "on")
        
        analysis = {
            "summary": {
                "total_entities": total_entities,
                "total_automations": total_automations,
                "total_scenes": total_scenes,
                "total_scripts": total_scripts,
                "entities_on": on_entities,
                "entities_off": total_entities - on_entities
            },
            "domains": domains,
            "insights": {
                "most_common_domain": most_common_domain,
                "automation_density": total_automations / total_entities if total_entities > 0 else 0,
                "scene_density": total_scenes / total_entities if total_entities > 0 else 0,
                "script_density": total_scripts / total_entities if total_entities > 0 else 0,
                "automation_level": "high" if total_automations > 10 else "medium" if total_automations > 5 else "low",
                "scene_level": "high" if total_scenes > 5 else "medium" if total_scenes > 2 else "low"
            }
        }
        
        return {"analysis": analysis}

    except HTTPException:
        raise
    except Exception as e:
        raise HTTPException(status_code=500, detail=str(e))


@app.post("/voice/wake")
async def ha_voice_wake(request: VoiceWakeRequest):
    """Forward HA wake events to zoe-data HA voice ingress."""
    headers = {"Content-Type": "application/json"}
    if ZOE_HA_VOICE_TOKEN:
        headers["X-HA-Voice-Token"] = ZOE_HA_VOICE_TOKEN
    async with httpx.AsyncClient(timeout=10.0) as client:
        resp = await client.post(
            f"{ZOE_HA_VOICE_INGRESS_URL}/api/voice/ha/wake",
            headers=headers,
            json=request.model_dump(),
        )
    if resp.status_code >= 400:
        raise HTTPException(status_code=resp.status_code, detail=resp.text)
    return resp.json()


@app.post("/voice/turn")
async def ha_voice_turn(request: VoiceTurnRequest):
    """Forward HA transcript turns to zoe-data -> Hermes voice ingress."""
    headers = {"Content-Type": "application/json"}
    if ZOE_HA_VOICE_TOKEN:
        headers["X-HA-Voice-Token"] = ZOE_HA_VOICE_TOKEN
    last_status = 502
    last_body = "voice turn forward failed"
    payload = request.model_dump(exclude_none=True)
    for attempt in (1, 2):
        try:
            async with httpx.AsyncClient(timeout=90.0) as client:
                resp = await client.post(
                    f"{ZOE_HA_VOICE_INGRESS_URL}/api/voice/ha/turn",
                    headers=headers,
                    json=payload,
                )
            if resp.status_code < 400:
                return resp.json()
            last_status = resp.status_code
            last_body = resp.text
            # Retry only transient backend failures.
            if attempt == 1 and resp.status_code in (500, 502, 503, 504):
                await asyncio.sleep(0.35)
                continue
            break
        except Exception as exc:
            last_status = 502
            last_body = str(exc)
            if attempt == 1:
                await asyncio.sleep(0.35)
                continue
            break
    raise HTTPException(status_code=last_status, detail=last_body)

if __name__ == "__main__":
    import uvicorn
    uvicorn.run(app, host="0.0.0.0", port=8007)
