import asyncio
import time
import importlib.util
from pathlib import Path

import pytest
from fastapi import HTTPException
from fastapi.testclient import TestClient


MODULE_PATH = Path(__file__).resolve().parents[1] / "main.py"


@pytest.fixture()
def bridge_module():
    spec = importlib.util.spec_from_file_location("ha_bridge_main", MODULE_PATH)
    module = importlib.util.module_from_spec(spec)
    assert spec.loader is not None
    spec.loader.exec_module(module)
    return module


class _FakeResponse:
    def __init__(self, status_code, text="upstream error", payload=None):
        self.status_code = status_code
        self.text = text
        self._payload = payload or {}

    def json(self):
        return self._payload


class _FakeAsyncClient:
    def __init__(self, status_code):
        self.status_code = status_code

    async def __aenter__(self):
        return self

    async def __aexit__(self, exc_type, exc, tb):
        return False

    async def get(self, *args, **kwargs):
        return _FakeResponse(self.status_code, text=f"HA returned {self.status_code}")


@pytest.mark.asyncio
@pytest.mark.parametrize("status_code", [401, 404])
async def test_make_request_preserves_upstream_http_status(bridge_module, monkeypatch, status_code):
    monkeypatch.setattr(
        bridge_module.httpx,
        "AsyncClient",
        lambda: _FakeAsyncClient(status_code),
    )
    bridge = bridge_module.HomeAssistantBridge("http://ha.local", "token")

    with pytest.raises(HTTPException) as exc_info:
        await bridge._make_request("GET", "states")

    assert exc_info.value.status_code == status_code
    assert exc_info.value.detail == "Home Assistant request failed"


def test_automation_upstream_http_error_reaches_client(bridge_module, monkeypatch):
    async def raise_unauthorized():
        raise HTTPException(status_code=401, detail="unauthorized")

    monkeypatch.setattr(bridge_module.ha_bridge, "get_automations", raise_unauthorized)

    response = TestClient(bridge_module.app).get("/automations")

    assert response.status_code == 401
    assert response.json()["detail"] == "unauthorized"


def test_lights_upstream_http_error_reaches_client(bridge_module, monkeypatch):
    async def raise_missing():
        raise HTTPException(status_code=404, detail="missing states")

    monkeypatch.setattr(bridge_module.ha_bridge, "get_states", raise_missing)

    response = TestClient(bridge_module.app).get("/lights")

    assert response.status_code == 404
    assert response.json()["detail"] == "missing states"


def test_automation_scene_and_script_endpoints_filter_states(bridge_module, monkeypatch):
    states = [
        {
            "entity_id": "automation.morning_lights",
            "state": "on",
            "attributes": {
                "friendly_name": "Morning Lights",
                "last_triggered": "2026-06-28T10:00:00+00:00",
            },
        },
        {
            "entity_id": "scene.movie_time",
            "state": "scening",
            "attributes": {"friendly_name": "Movie Time"},
        },
        {
            "entity_id": "script.goodnight",
            "state": "off",
            "attributes": {"friendly_name": "Goodnight"},
        },
        {
            "entity_id": "light.kitchen",
            "state": "on",
            "attributes": {"friendly_name": "Kitchen"},
        },
    ]

    async def fake_get_states():
        return states

    monkeypatch.setattr(bridge_module.ha_bridge, "get_states", fake_get_states)
    client = TestClient(bridge_module.app)

    assert client.get("/automations").json() == {
        "automations": [
            {
                "entity_id": "automation.morning_lights",
                "name": "Morning Lights",
                "state": "on",
                "last_triggered": "2026-06-28T10:00:00+00:00",
            }
        ],
        "count": 1,
    }
    assert client.get("/scenes").json() == {
        "scenes": [
            {
                "entity_id": "scene.movie_time",
                "name": "Movie Time",
                "state": "scening",
            }
        ],
        "count": 1,
    }
    assert client.get("/scripts").json() == {
        "scripts": [
            {
                "entity_id": "script.goodnight",
                "name": "Goodnight",
                "state": "off",
            }
        ],
        "count": 1,
    }


def test_analysis_uses_state_filtered_automation_scene_script_counts(bridge_module, monkeypatch):
    states = [
        {"entity_id": "automation.morning_lights", "state": "on", "attributes": {}},
        {"entity_id": "scene.movie_time", "state": "scening", "attributes": {}},
        {"entity_id": "script.goodnight", "state": "off", "attributes": {}},
        {"entity_id": "light.kitchen", "state": "on", "attributes": {}},
    ]

    calls = 0

    async def fake_get_states():
        nonlocal calls
        calls += 1
        return states

    monkeypatch.setattr(bridge_module.ha_bridge, "get_states", fake_get_states)

    response = TestClient(bridge_module.app).get("/analysis")

    assert response.status_code == 200
    summary = response.json()["analysis"]["summary"]
    assert summary["total_entities"] == 4
    assert summary["total_automations"] == 1
    assert summary["total_scenes"] == 1
    assert summary["total_scripts"] == 1
    assert calls == 1


# -- 2026-10-04 container log review: quiet polls, loud failures ---------------------------


def _access_record(bridge_module, method, path, status):
    import logging

    return logging.LogRecord(
        "uvicorn.access", logging.INFO, __file__, 0,
        '%s - "%s %s HTTP/%s" %d', ("172.18.0.1:1234", method, path, "1.1", status), None,
    )


@pytest.mark.parametrize(
    "method,path,status,kept",
    [
        ("GET", "/", 200, False),  # Docker healthcheck, every 30 s
        ("GET", "/entities", 200, False),  # zoe-data entity poll
        ("GET", "/entities?domain=light", 200, False),  # query string is not part of the path
        ("GET", "/", 503, True),  # a failing health probe is signal
        ("GET", "/entities", 500, True),
        ("POST", "/devices/control", 200, True),  # a user action is the audit trail
        ("GET", "/entities/light.x", 200, True),  # only the exact poll paths are quiet
        ("POST", "/", 200, True),
    ],
)
def test_access_log_drops_only_successful_polls(bridge_module, method, path, status, kept):
    flt = bridge_module.QuietPollAccessFilter()
    assert flt.filter(_access_record(bridge_module, method, path, status)) is kept


def test_access_filter_passes_records_it_cannot_parse(bridge_module):
    import logging

    flt = bridge_module.QuietPollAccessFilter()
    odd = logging.LogRecord("uvicorn.access", logging.INFO, __file__, 0, "plain text", None, None)
    assert flt.filter(odd) is True


def test_filter_is_installed_on_the_uvicorn_access_logger(bridge_module):
    import logging

    installed = logging.getLogger("uvicorn.access").filters
    assert any(type(f).__name__ == "QuietPollAccessFilter" for f in installed)


class _RaisingClient:
    def __init__(self, exc):
        self.exc = exc

    async def __aenter__(self):
        return self

    async def __aexit__(self, exc_type, exc, tb):
        return False

    async def get(self, *args, **kwargs):
        raise self.exc


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "factory,expected",
    [
        (lambda m: _FakeAsyncClient(401), "401"),
        (lambda m: _RaisingClient(m.httpx.TimeoutException("slow")), "408"),
        (lambda m: _RaisingClient(m.httpx.ConnectError("down")), "503"),
        (lambda m: _RaisingClient(RuntimeError("boom")), "500"),
    ],
)
async def test_every_ha_failure_is_logged_not_swallowed(bridge_module, monkeypatch, caplog, factory, expected):
    # The /entities handler turns these HTTPExceptions into HTTP 200 bodies, so before this the
    # only trace of an expired token or a dead HA was a 200 in the access log.
    import logging

    monkeypatch.setattr(bridge_module.httpx, "AsyncClient", lambda: factory(bridge_module))
    bridge = bridge_module.HomeAssistantBridge("http://ha.local", "token")
    with caplog.at_level(logging.WARNING, logger="zoe.ha_bridge"):
        with pytest.raises(HTTPException):
            await bridge._make_request("GET", "states")
    msgs = [r.getMessage() for r in caplog.records if r.name == "zoe.ha_bridge"]
    assert len(msgs) == 1 and f"-> {expected}" in msgs[0], msgs
    assert "token" not in msgs[0].lower().replace("states", ""), "never log credentials"


@pytest.mark.asyncio
async def test_repeated_failures_are_rate_limited_per_interval(bridge_module, monkeypatch, caplog):
    import logging

    monkeypatch.setattr(bridge_module.httpx, "AsyncClient", lambda: _FakeAsyncClient(503))
    clock = {"t": 1000.0}
    monkeypatch.setattr(bridge_module.time, "monotonic", lambda: clock["t"])
    bridge = bridge_module.HomeAssistantBridge("http://ha.local", "token")

    async def fail():
        with pytest.raises(HTTPException):
            await bridge._make_request("GET", "states")

    with caplog.at_level(logging.WARNING, logger="zoe.ha_bridge"):
        for _ in range(6):  # an HA outage polled every 10 s for a minute
            await fail()
            clock["t"] += 10
        assert len([r for r in caplog.records if r.name == "zoe.ha_bridge"]) == 1
        clock["t"] += bridge_module._FAILURE_LOG_INTERVAL_S
        await fail()
        assert len([r for r in caplog.records if r.name == "zoe.ha_bridge"]) == 2


@pytest.mark.asyncio
async def test_distinct_failing_services_each_get_their_own_line_within_the_interval(
    bridge_module, monkeypatch, caplog
):
    # Review of #1850: services/<domain>/<service> used to share one "services" rate-limit key,
    # so a second, different failed control inside 60 s was unlogged.
    import logging

    class _PostClient(_FakeAsyncClient):
        async def post(self, *args, **kwargs):
            return _FakeResponse(self.status_code)

    monkeypatch.setattr(bridge_module.httpx, "AsyncClient", lambda: _PostClient(503))
    monkeypatch.setattr(bridge_module.time, "monotonic", lambda: 5000.0)
    bridge = bridge_module.HomeAssistantBridge("http://ha.local", "token")
    with caplog.at_level(logging.WARNING, logger="zoe.ha_bridge"):
        for endpoint in ("services/light/turn_on", "services/switch/turn_off", "services/light/turn_on"):
            with pytest.raises(HTTPException):
                await bridge._make_request("POST", endpoint, {})
    msgs = [r.getMessage() for r in caplog.records if r.name == "zoe.ha_bridge"]
    assert len(msgs) == 2, msgs  # light + switch once each; the repeat of light is suppressed
    assert "light/turn_on" in msgs[0] and "switch/turn_off" in msgs[1]


# -- climate settings through /devices/control ---------------------------------


_UNIT = {"state": "cool", "attributes": {
    "min_temp": 18, "max_temp": 30, "hvac_modes": ["off", "cool", "heat"], "fan_modes": ["quiet", "low"],
    "swing_modes": ["on", "off"], "preset_modes": ["none", "eco"]}}


#: a state that WOULD refuse every setting the slow tests send (out of range, nothing listed that they ask for), returned
#: only after the cap: if the cap were not applied the command would be refused
_REFUSING = {"state": "cool", "attributes": {"min_temp": 40, "max_temp": 41, "hvac_modes": ["dry"], "fan_modes": ["auto"],
                                             "swing_modes": ["both"], "preset_modes": ["away"]}}
_SLOW: dict = {}


def _control(bridge_module, monkeypatch, body, unit=_UNIT, check_limits=True):
    """POST /devices/control with Home Assistant faked: ``unit`` is the state the bridge reads first (an exception class
    there = the unit cannot be read). ``calls`` is every service call that went out. ``check_limits``: the caller asks for the
    pre-check (Zoe does only while her home door is on); the climate tests here exercise the check, so it defaults to asked."""
    calls = []
    headers = ({"X-Zoe-Check-Limits": "1"} if check_limits and body.get("action", "").startswith("set_")
               and body.get("action") != "set_brightness" else {})

    async def fake_call_service(domain, service, entity_id=None, data=None):
        calls.append((domain, service, entity_id, data))
        return []

    async def fake_make_request(method, endpoint, data=None):
        assert (method, endpoint) == ("GET", f"states/{body['entity_id']}")
        if unit == "slow":
            try:
                await asyncio.sleep(1.0)
            except asyncio.CancelledError:
                _SLOW["cancelled"] = True
                raise
            _SLOW["finished"] = True
            return _REFUSING
        if isinstance(unit, Exception):
            raise unit
        return unit

    monkeypatch.setattr(bridge_module.ha_bridge, "call_service", fake_call_service)
    monkeypatch.setattr(bridge_module.ha_bridge, "_make_request", fake_make_request)
    _SLOW.clear()
    started = time.monotonic()
    resp = TestClient(bridge_module.app).post("/devices/control", json=body, headers=headers)
    _SLOW["elapsed"] = time.monotonic() - started
    return resp, calls


def test_the_shipped_cap_is_one_and_a_half_seconds(bridge_module):
    assert bridge_module.CLIMATE_STATE_READ_S == 1.5


def _assert_capped():
    """The slow read was cut off at the cap: cancelled, never finished, and the whole call well under the read's 1 s."""
    assert _SLOW.get("cancelled") is True and not _SLOW.get("finished"), _SLOW
    assert _SLOW["elapsed"] < 0.05 + 0.5, _SLOW


@pytest.mark.parametrize(
    ("action", "field", "value"),
    [
        ("set_hvac_mode", "hvac_mode", "heat"),
        ("set_fan_mode", "fan_mode", "quiet"),
        ("set_swing_mode", "swing_mode", "on"),
        ("set_preset_mode", "preset_mode", "eco"),
    ],
)
def test_climate_setting_reaches_the_matching_climate_service(bridge_module, monkeypatch, action, field, value):
    resp, calls = _control(
        bridge_module, monkeypatch, {"entity_id": "climate.demo", "action": action, "data": {field: value}}
    )
    assert resp.status_code == 200
    assert calls == [("climate", action, "climate.demo", {"entity_id": "climate.demo", field: value})]


@pytest.mark.parametrize("action", ["set_temperature", "set_hvac_mode", "set_fan_mode", "set_swing_mode", "set_preset_mode"])
def test_climate_action_on_another_domain_is_refused_and_nothing_is_sent(bridge_module, monkeypatch, action):
    resp, calls = _control(
        bridge_module, monkeypatch, {"entity_id": "switch.demo", "action": action, "data": {"hvac_mode": "heat"}}
    )
    assert resp.status_code == 400
    assert calls == []


@pytest.mark.parametrize("data", [None, {}, {"mode": "heat"}, {"hvac_mode": 3}])
def test_climate_setting_without_its_field_is_refused_and_nothing_is_sent(bridge_module, monkeypatch, data):
    body = {"entity_id": "climate.demo", "action": "set_hvac_mode"}
    if data is not None:
        body["data"] = data
    resp, calls = _control(bridge_module, monkeypatch, body)
    assert resp.status_code == 400
    assert calls == []


@pytest.mark.parametrize("data", [{"temperature": 17.5}, {"temperature": 30.5}, {"target_temp_low": 20, "target_temp_high": 31}])
def test_temperature_outside_the_units_own_range_is_refused_and_nothing_is_sent(bridge_module, monkeypatch, data):
    resp, calls = _control(bridge_module, monkeypatch, {"entity_id": "climate.demo", "action": "set_temperature", "data": data})
    assert resp.status_code == 400 and "outside this unit's range" in resp.json()["detail"]
    assert calls == []


@pytest.mark.parametrize("unit", [HTTPException(status_code=503, detail="down"), RuntimeError("boom"), "slow",
                                  {"state": "cool", "attributes": {}}, None,
                                  # a state of an unusable SHAPE is a state not read: sent as on main
                                  {"state": "cool", "attributes": [18, 30]}, {"state": "cool", "attributes": "min 18"},
                                  {"state": "cool", "attributes": None}, {"state": "cool", "attributes": 7},
                                  {"state": "cool", "attributes": {"min_temp": "eighteen", "max_temp": "30C"}},
                                  [{"state": "cool"}], "a string state"],
                         ids=["503", "raises", "slow", "no-limits", "none", "attrs-list", "attrs-str", "attrs-none", "attrs-num",
                              "limits-unparseable", "state-list", "state-str"])
@pytest.mark.parametrize("data", [{"temperature": 24}, {"temperature": 99}])
def test_the_pre_check_is_fail_open_a_setting_goes_out_as_on_main_when_the_unit_says_nothing(bridge_module, monkeypatch, unit, data):
    """A state read that fails, raises, is slower than ``CLIMATE_STATE_READ_S`` (here shortened), or reports no limits: the
    set_temperature call is made with main's payload exactly and Home Assistant decides. Control run: ``fail_closed`` (the
    read's failure refusing, as before) fails the raise, slow and no-limits rows."""
    monkeypatch.setattr(bridge_module, "CLIMATE_STATE_READ_S", 0.05)
    resp, calls = _control(bridge_module, monkeypatch,
                           {"entity_id": "climate.demo", "action": "set_temperature", "data": data}, unit=unit)
    assert resp.status_code == 200, resp.text
    assert calls == [("climate", "set_temperature", "climate.demo", {"entity_id": "climate.demo", **data})]
    if unit == "slow":                      # the late answer would have REFUSED: only the cap lets it through
        _assert_capped()


@pytest.mark.parametrize(("action", "field", "value"), [("set_hvac_mode", "hvac_mode", "heat"), ("set_fan_mode", "fan_mode", "low"),
                                                        ("set_swing_mode", "swing_mode", "on"), ("set_preset_mode", "preset_mode", "eco")])
def test_the_new_settings_are_fail_open_the_same_way(bridge_module, monkeypatch, action, field, value):
    monkeypatch.setattr(bridge_module, "CLIMATE_STATE_READ_S", 0.05)
    for unit in (RuntimeError("boom"), "slow", {"state": "cool", "attributes": {}}):
        resp, calls = _control(bridge_module, monkeypatch, {"entity_id": "climate.demo", "action": action, "data": {field: value}},
                               unit=unit)
        assert resp.status_code == 200 and calls == [("climate", action, "climate.demo", {"entity_id": "climate.demo", field: value})]
        if unit == "slow":                  # the late answer would have REFUSED (not in its list): only the cap lets it through
            _assert_capped()


@pytest.mark.parametrize("value", [18, 24, 30])
def test_temperature_inside_the_units_range_is_sent(bridge_module, monkeypatch, value):
    """The control for the test above: the same call with a value the unit takes goes out."""
    resp, calls = _control(
        bridge_module, monkeypatch, {"entity_id": "climate.demo", "action": "set_temperature", "data": {"temperature": value}})
    assert resp.status_code == 200
    assert calls == [("climate", "set_temperature", "climate.demo", {"entity_id": "climate.demo", "temperature": value})]


@pytest.mark.parametrize(("action", "field"), [("set_hvac_mode", "hvac_mode"), ("set_fan_mode", "fan_mode"),
                                               ("set_swing_mode", "swing_mode"), ("set_preset_mode", "preset_mode")])
def test_a_mode_the_unit_does_not_list_is_refused_and_nothing_is_sent(bridge_module, monkeypatch, action, field):
    resp, calls = _control(bridge_module, monkeypatch, {"entity_id": "climate.demo", "action": action, "data": {field: "turbo"}})
    assert resp.status_code == 400
    assert calls == []



def test_without_the_ask_a_temperature_goes_out_as_on_main_with_no_extra_read(bridge_module, monkeypatch):
    """Review 5 December: the pre-read ran for every set_temperature, so with Zoe's home door OFF the existing panel control
    made an extra Home Assistant request and could wait up to the cap. Now the bridge reads the unit's state ONLY when the
    caller asks (``check_limits``, sent by Zoe only with her home door on): absent, the call is main's exactly - no read, the
    command sent even when the unit would refuse it."""
    reads = []

    async def no_read(method, endpoint, data=None):
        reads.append(endpoint)
        return _REFUSING

    resp, calls = _control(bridge_module, monkeypatch, {"entity_id": "climate.den", "action": "set_temperature",
                                                       "data": {"temperature": 99}}, check_limits=False)
    monkeypatch.setattr(bridge_module.ha_bridge, "_make_request", no_read)
    assert resp.status_code == 200 and calls and calls[0][1] == "set_temperature"


def test_a_fans_preset_is_sent_through_as_on_main(bridge_module, monkeypatch):
    """Review 5 December (14): the climate-only guard refused set_preset_mode for fan.* entities, a service Home Assistant fans
    have (fan.set_preset_mode) and the bridge passed through on main."""
    resp, calls = _control(bridge_module, monkeypatch, {"entity_id": "fan.bedroom", "action": "set_preset_mode",
                                                       "data": {"preset_mode": "sleep"}}, check_limits=False)
    assert resp.status_code == 200 and calls and calls[0][:2] == ("fan", "set_preset_mode"), (resp.text, calls)
