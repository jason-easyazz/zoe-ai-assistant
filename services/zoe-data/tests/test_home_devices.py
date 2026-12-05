"""What each device IS and WHO may use it (``home_devices.py``, alembic 0085, ``routers/rooms.py`` ``/api/rooms/devices``, the
phone page ``zoe-ui/dist/setup-home.html``).

The household sets two facts per device, on the phone, as a signed-in adult: ``kind`` and ``who``. Pinned here: the defaults
(a switch is never a light by its name), the three rules nobody can set away (a lock or a cover is always that and always
adults; ``everyone`` only where it opens something), who may read and who may set (API auth), the kernel's door around a
change (asked first as ``device.set.<kind>.<who>``, never changed unchecked, flag off = no kernel call), that the routes that
existed before answer exactly as they did, the migration, and the page (a node harness with mutation controls).
Real sqlite3 behind the router's async db surface, as ``test_rooms.py``. Invented rooms, devices and members only.
"""
from __future__ import annotations

import asyncio
import json
import os
import shutil
import sqlite3
import subprocess
import tempfile
from pathlib import Path

import pytest
from fastapi import HTTPException

import action_doors
import home_devices
import kernel_door
import manner_block
import os_shadow
import user_erase_gate
from routers import rooms
from test_kernel_door import AreaKernel

import voice_session as _voice_session

pytestmark = pytest.mark.ci_safe
REAL_ACTIVE_MEMBER = _voice_session.active_member      # taken at import, before any fixture replaces it

SVC = Path(__file__).resolve().parents[1]
DIST = SVC.parent / "zoe-ui" / "dist"
ANN, KIP = "ann-0001", "member-kip"
ADULT, CHILD = {"user_id": ANN, "role": "user"}, {"user_id": KIP, "role": "user"}
GUEST = {"user_id": "guest", "role": "guest"}
PANEL = "panel-demo-0001"
BARE_PANEL = {"user_id": "guest", "role": "guest", "panel_id": PANEL}
PANEL_TOKEN = {"user_id": ANN, "role": "user", "device_token_role": "panel", "panel_id": PANEL}      # a device token bound to an adult: still the panel
HOUSE = {
    "light.kitchen_lamp": {"state": "on", "attributes": {"friendly_name": "Kitchen lamp"}},
    "switch.bedroom_light": {"state": "off", "attributes": {"friendly_name": "Bedroom Light"}},      # a light by its NAME only
    "switch.kettle_plug": {"state": "off", "attributes": {"friendly_name": "Kettle plug"}},
    "lock.front_door": {"state": "locked", "attributes": {"friendly_name": "Front door"}},
    "cover.garage_door": {"state": "closed", "attributes": {"friendly_name": "Garage door"}},
    "media_player.lounge": {"state": "idle", "attributes": {"friendly_name": "Lounge speaker"}},
    "scene.movie_time": {"state": "scening", "attributes": {"friendly_name": "Movie time"}},
    "sensor.backup_state": {"state": "idle", "attributes": {}},
}


class _Cur:
    def __init__(self, cursor):
        self._c = cursor

    async def fetchone(self):
        return self._c.fetchone()

    async def fetchall(self):
        return self._c.fetchall()


class _Db:
    def __init__(self, path):
        self._conn = sqlite3.connect(path, check_same_thread=False)
        self._conn.row_factory = sqlite3.Row
        self.statements: list = []

    async def execute(self, sql, params=()):
        self.statements.append(sql.split()[0].upper() + " " + (sql.split("FROM")[-1].split()[0] if "FROM" in sql else sql.split()[2]))
        return _Cur(self._conn.execute(sql, params))

    async def commit(self):
        self._conn.commit()


class _Request:
    method, client, headers = "PUT", None, {}

    class url:
        path = "/api/rooms/devices/x"

    def __init__(self, body=None):
        self._body = body

    async def json(self):
        return self._body


@pytest.fixture
def db(tmp_path, monkeypatch):
    d = _Db(str(tmp_path / "home.db"))
    d._conn.executescript(
        """
        CREATE TABLE rooms (id TEXT PRIMARY KEY, name TEXT NOT NULL, slug TEXT NOT NULL UNIQUE, ha_area_id TEXT, sort INTEGER DEFAULT 0,
                            created_at TIMESTAMP, updated_at TIMESTAMP);
        CREATE TABLE room_devices (room_id TEXT NOT NULL, entity_id TEXT NOT NULL UNIQUE, sort INTEGER DEFAULT 0, created_at TIMESTAMP,
                                   PRIMARY KEY (room_id, entity_id));
        CREATE TABLE home_devices (entity_id TEXT PRIMARY KEY, kind TEXT NOT NULL, who TEXT NOT NULL, updated_at TEXT NOT NULL);
        INSERT INTO rooms (id, name, slug) VALUES ('r-bed', 'Bedroom', 'bedroom'), ('r-kit', 'Kitchen', 'kitchen');
        INSERT INTO room_devices (room_id, entity_id, sort) VALUES ('r-bed', 'switch.bedroom_light', 0), ('r-kit', 'light.kitchen_lamp', 0);
        """)

    async def index():
        return dict(HOUSE)

    async def account_is_adult(user_id, db=None):
        return user_id == ANN

    import panel_principal
    import voice_session

    async def panel_of(request, user):      # which panel a caller is: the record's own (the real resolver has its own tests)
        return str((user or {}).get("panel_id") or "")

    d.sessions = {}                         # panel id -> the member whose VERIFIED VOICE SESSION is open on it now
    monkeypatch.setattr(panel_principal, "panel_of", panel_of)
    monkeypatch.setattr(voice_session, "active_member", lambda panel: d.sessions.get(panel))
    monkeypatch.setattr(rooms, "_entity_index", index)
    monkeypatch.setattr(manner_block, "_account_is_adult", account_is_adult)
    monkeypatch.delenv("ZOE_OS_HOME", raising=False)
    return d


def _run(coro):
    """As a request runs: inside the request scope the middleware opens for every HTTP request (``kernel_door.request_scope``)."""
    async def scoped():
        with kernel_door.request_scope():
            return await coro
    return asyncio.run(scoped())


def _put(db, entity_id, body, user=ADULT):
    async def go():      # the route's own dependency, as FastAPI resolves it on EVERY request
        import panel_principal

        assert rooms.set_device.__defaults__[0].dependency is rooms.require_adult
        assert rooms.require_adult.__defaults__[0].dependency is panel_principal.require_member_or_panel
        caller = await rooms.require_adult(_Request(), dict(user))
        return await rooms.set_device(entity_id, _Request(body), user=caller, db=db)
    return _run(go())


def _get(db, user=ADULT):
    return _run(rooms.list_devices(_Request(), db=db, caller=dict(user)))


def _row(db, entity_id):
    r = db._conn.execute("SELECT kind, who FROM home_devices WHERE entity_id = ?", (entity_id,)).fetchone()
    return None if r is None else (r["kind"], r["who"])


# ---- the defaults, and the three rules nobody can set away -----------------------------------------------------------------------
def test_a_device_nobody_set_has_its_domains_kind_and_a_switch_is_never_a_light_by_its_name():
    """Control run: ``switch_named_light_is_a_light`` (``default_kind`` reading "light" in the id) fails the first line."""
    assert home_devices.default_kind("switch.bedroom_light") == "other" == home_devices.default_kind("input_boolean.porch_light")
    assert [home_devices.default_kind(e) for e in ("light.a", "fan.a", "climate.a", "water_heater.a", "media_player.a", "cover.a",
                                                   "valve.a", "lock.a", "alarm_control_panel.a", "vacuum.a", "sensor.light", "")] == [
        "light", "fan", "heating", "heating", "media", "cover", "cover", "lock", "lock", "other", "other", "other"]
    assert home_devices.settle("light.a") == ("light", "everyone")                    # a light is for everyone until someone says not
    for entity in ("switch.a", "fan.a", "climate.a", "media_player.a", "cover.a", "lock.a", "vacuum.a"):
        assert home_devices.settle(entity)[1] == "adults", entity                     # everything else: adults


def test_the_two_rules_hold_whatever_is_stored():
    """A row no screen could have written still cannot open anything. Controls run: ``stored_kind_beats_the_domain`` (a lock
    stored as a light is a light); ``marked_lock_can_be_for_everyone`` (the always-adults rule dropped from ``settle``);
    ``unknown_stored_code_is_trusted``."""
    assert home_devices.settle("lock.front_door", "light", "everyone") == ("lock", "adults")
    assert home_devices.settle("cover.garage_door", "other", "everyone") == ("cover", "adults")
    assert home_devices.settle("alarm_control_panel.house", "light", "everyone") == ("lock", "adults")
    assert home_devices.settle("switch.gate_relay", "lock", "everyone") == ("lock", "adults")
    assert home_devices.settle("switch.garage_relay", "cover", "everyone") == ("cover", "adults")
    assert home_devices.settle("switch.gate_relay", "lock", "household") == ("lock", "adults")
    assert home_devices.settle("fan.hall", "fan", "everyone") == ("fan", "everyone")              # a setting, for any kind
    assert home_devices.settle("switch.kettle_plug", "plug", "household") == ("plug", "household")
    assert home_devices.settle("climate.hall", "heating", "household") == ("heating", "household")
    assert home_devices.settle("media_player.lounge", "media", "everyone") == ("media", "everyone")
    assert home_devices.settle("switch.odd", "rocket", "everybody") == ("other", "adults")
    assert home_devices.settle("switch.bedroom_light", "light", "everyone") == ("light", "everyone")
    assert home_devices.settle("switch.bedroom_light", "light", "nonsense") == ("light", "everyone")      # the kind's default
    assert home_devices.settle("light.study_lamp", "light", "adults") == ("light", "adults")
    # review 1 December (F2): a kind the door would never read this entity as counts as nothing stored, and an entity no door
    # kind fits is adults only whatever is stored
    assert home_devices.settle("light.study_lamp", "plug", "everyone") == ("light", "everyone")
    assert home_devices.settle("climate.hall", "light", "everyone") == ("heating", "everyone")
    assert home_devices.settle("vacuum.robo", "other", "everyone") == ("other", "adults")


def test_every_kind_that_cannot_open_the_house_offers_all_three_settings():
    """Owner's standing rule 2026-12-01: who may use a device is a setting. Every kind but a lock or a cover offers
    everyone / household / adults; a lock or a cover offers adults only. Defaults: a light everyone, the heating and every
    other kind adults. Control run: ``secure_kind_settable`` (``who_choices`` giving a lock all three) fails the second line."""
    for kind in ("light", "fan", "plug", "heating", "media", "other"):
        assert home_devices.who_choices(kind) == ("everyone", "household", "adults"), kind
    assert home_devices.who_choices("lock") == home_devices.who_choices("cover") == ("adults",)
    assert home_devices.who_choices("other", "vacuum.robo") == ("adults",)                      # no door kind fits it
    assert home_devices.who_choices("light", "switch.bedroom_wall") == ("everyone", "household", "adults")


def test_the_kinds_offered_for_a_device_are_the_kinds_the_home_door_reads_it_as():
    """Review 1 December (F2): the screens offer, and the API stores, only a kind the home door will read THIS entity as
    (``action_doors.fits``: its own domain's kind, or anything for a switch or a helper). The table is the door's, pinned
    equal here. Control run: ``any_kind_for_any_domain`` (``kind_choices`` returning every kind) -> the lamp row fails."""
    assert home_devices.kind_choices("light.study_lamp") == ("light",)
    assert home_devices.kind_choices("climate.hall") == ("heating",) and home_devices.kind_choices("fan.hall") == ("fan",)
    assert home_devices.kind_choices("media_player.lounge") == ("media",) and home_devices.kind_choices("lock.front") == ("lock",)
    assert home_devices.kind_choices("switch.kettle_plug") == home_devices.KINDS == home_devices.kind_choices("input_boolean.x")
    assert home_devices.kind_choices("vacuum.robo") == ("other",)
    assert home_devices.ASSIGNABLE_DOMAINS == action_doors.ASSIGNABLE_DOMAINS
    for entity in ("light.a", "fan.a", "climate.a", "water_heater.a", "media_player.a", "cover.a", "lock.a", "switch.a", "vacuum.a"):
        for kind in home_devices.KINDS:
            assert home_devices.door_takes(kind, entity) is action_doors.fits(kind, entity), (kind, entity)
    assert {k: home_devices.default_who(k) for k in home_devices.KINDS} == {
        "light": "everyone", "fan": "adults", "plug": "adults", "heating": "adults", "media": "adults", "cover": "adults",
        "lock": "adults", "other": "adults"}


@pytest.mark.parametrize("entity, now, kind, who, want", [
    ("switch.bedroom_light", ("other", "adults"), "light", None, ("light", "everyone")),       # called a light: its default who
    ("switch.bedroom_light", ("light", "everyone"), None, "adults", ("light", "adults")),
    ("light.kitchen_lamp", ("light", "adults"), None, "everyone", ("light", "everyone")),
    ("light.kitchen_lamp", ("light", "everyone"), "plug", None, "kind_not_for_device"),         # a lamp is a light: the door
    ("light.kitchen_lamp", ("light", "everyone"), "heating", "everyone", "kind_not_for_device"),  # reads nothing else of it
    ("climate.hall", ("heating", "adults"), "light", None, "kind_not_for_device"),
    ("switch.kettle_plug", ("other", "adults"), "heating", "household", ("heating", "household")),  # a switch may be anything
    ("vacuum.robo", ("other", "adults"), None, "everyone", "adults_only_device"),               # no door kind fits a vacuum
    ("vacuum.robo", ("other", "adults"), "light", None, "kind_not_for_device"),
    ("switch.garage_relay", ("other", "adults"), "cover", None, ("cover", "adults")),          # a relay marked as a door
    ("switch.kettle_plug", ("other", "adults"), "plug", "adults", ("plug", "adults")),
    ("lock.front_door", ("lock", "adults"), "lock", "adults", ("lock", "adults")),
    ("lock.front_door", ("lock", "adults"), None, "everyone", "always_adults"),
    ("cover.garage_door", ("cover", "adults"), None, "everyone", "always_adults"),
    ("switch.garage_relay", ("cover", "adults"), None, "everyone", "always_adults"),
    ("switch.garage_relay", ("other", "adults"), "lock", "everyone", "always_adults"),
    ("lock.front_door", ("lock", "adults"), "light", None, "fixed_kind"),
    ("cover.garage_door", ("cover", "adults"), "other", "adults", "fixed_kind"),
    ("switch.kettle_plug", ("plug", "adults"), None, "everyone", ("plug", "everyone")),
    ("climate.hall", ("heating", "adults"), None, "household", ("heating", "household")),     # the household may set the heating
    ("climate.hall", ("heating", "household"), None, "everyone", ("heating", "everyone")),
    ("media_player.lounge", ("media", "adults"), None, "household", ("media", "household")),
    ("lock.front_door", ("lock", "adults"), None, "household", "always_adults"),
    ("switch.garage_relay", ("other", "household"), "cover", "household", "always_adults"),
    ("light.kitchen_lamp", ("light", "everyone"), "rocket", None, "bad_kind"),
    ("light.kitchen_lamp", ("light", "everyone"), None, "kids", "bad_who"),
])
def test_what_may_be_set_and_what_is_refused(entity, now, kind, who, want):
    """Controls run: ``secure_kind_can_be_everyone`` (the ``always_adults`` refusal dropped from ``wanted``) -> the four
    always-adults rows store ``adults`` silently instead of refusing; ``lock_can_be_renamed`` (``fixed_kind`` refusal dropped);
    ``any_kind_for_any_domain`` (the ``kind_choices`` refusal dropped, review 1 December F2) -> the lamp is stored as a plug and
    the heater as a light: the three ``kind_not_for_device`` rows fail."""
    if isinstance(want, tuple):
        assert home_devices.wanted(entity, now, kind, who) == want
    else:
        with pytest.raises(home_devices.DeviceError) as exc:
            home_devices.wanted(entity, now, kind, who)
        assert exc.value.code == want


# ---- the API: who reads, who sets ---------------------------------------------------------------------------------------------
def test_the_list_gives_every_device_its_room_kind_and_who_and_says_who_is_looking(db):
    out = _get(db)
    by = {d["entity_id"]: d for d in out["devices"]}
    assert set(by) == {"light.kitchen_lamp", "switch.bedroom_light", "switch.kettle_plug", "lock.front_door", "cover.garage_door",
                       "media_player.lounge"}                                                    # no scene, no sensor
    assert (by["light.kitchen_lamp"]["room_name"], by["light.kitchen_lamp"]["kind"], by["light.kitchen_lamp"]["who"]) == ("Kitchen", "light", "everyone")
    assert (by["switch.bedroom_light"]["room_id"], by["switch.bedroom_light"]["kind"], by["switch.bedroom_light"]["who"]) == ("r-bed", "other", "adults")
    assert by["switch.kettle_plug"]["room_id"] is None and by["switch.kettle_plug"]["name"] == "Kettle plug"
    assert by["lock.front_door"]["kind_fixed"] is True and by["lock.front_door"]["who_choices"] == ["adults"]
    assert by["light.kitchen_lamp"]["kind_choices"] == ["light"] and by["light.kitchen_lamp"]["kind_fixed"] is True
    assert by["switch.kettle_plug"]["kind_choices"] == list(home_devices.KINDS) and by["switch.kettle_plug"]["kind_fixed"] is False
    assert (by["light.kitchen_lamp"]["who_default"], by["switch.kettle_plug"]["who_default"], by["lock.front_door"]["who_default"]) == ("everyone", "adults", "adults")
    assert by["light.kitchen_lamp"]["who_choices"] == ["everyone", "household", "adults"] == by["media_player.lounge"]["who_choices"]
    assert out["kinds"] == list(home_devices.KINDS) and out["rooms"] == [{"id": "r-bed", "name": "Bedroom"}, {"id": "r-kit", "name": "Kitchen"}]
    assert (out["can_edit"], out["viewer_full"], out["enforced"]) == (True, True, False)
    for user in (CHILD, GUEST, BARE_PANEL, PANEL_TOKEN):
        seen = _get(db, user)
        assert (seen["can_edit"], len(seen["devices"])) == (False, 6), user                       # they may look; never change
        assert seen["needs_adult"] == "Say “Zoe, it’s me” or sign in to change these."
    db.sessions[PANEL] = ANN                                                                      # an adult's verified voice session opens
    assert _get(db, BARE_PANEL)["can_edit"] is True and _get(db, PANEL_TOKEN)["can_edit"] is True
    db.sessions[PANEL] = KIP
    assert _get(db, BARE_PANEL)["can_edit"] is False


@pytest.mark.parametrize("user, session", [(CHILD, None), (GUEST, None), (BARE_PANEL, None), (PANEL_TOKEN, None), ({}, None),
                                           ({"user_id": "member-zzz", "role": "user"}, None), (BARE_PANEL, KIP), (CHILD, ANN)],
                         ids=["child", "guest", "bare-panel", "device-token-of-an-adult", "nobody", "unknown-account",
                              "panel-childs-voice-session", "child-signed-in-while-an-adult-speaks-elsewhere"])
def test_only_an_adult_identified_on_the_request_sets_what_a_device_is_or_who_may_use_it(db, user, session):
    """A child, a guest, the bare panel, a device token (even one bound to an adult), nobody, an unknown account and the panel
    inside a CHILD's voice session are all refused 403 with the one line, before anything is read or written. Named control,
    in the test: the adult's same change is stored.
    Controls run: ``adult_check_dropped`` (``require_adult`` letting everyone through: the child's change is stored);
    ``panel_token_counts_as_its_member`` (``acting_adult`` not treating a principal with panel identity as the panel: the
    device token bound to an adult sets it with no voice session); ``panel_is_always_an_adult`` (the bare panel sets it)."""
    if session:
        db.sessions[PANEL] = session
    before = len(db.statements)
    for body in ({"who": "adults"}, {"kind": "plug"}, {"room_id": "r-bed"}):
        with pytest.raises(HTTPException) as exc:
            _put(db, "light.kitchen_lamp", body, user)
        assert exc.value.status_code == 403 and exc.value.detail == rooms.NEEDS_ADULT
    assert len(db.statements) == before and _row(db, "light.kitchen_lamp") is None
    assert _put(db, "light.kitchen_lamp", {"who": "adults"})["device"]["who"] == "adults"         # the control
    assert _row(db, "light.kitchen_lamp") == ("light", "adults")


@pytest.mark.parametrize("panel", [BARE_PANEL, PANEL_TOKEN], ids=["kiosk", "device-token"])
def test_at_the_panel_an_adults_verified_voice_session_may_set_it_and_every_write_asks_again(db, panel):
    """THE PANEL can do the whole set-up (it is all picks), for an adult identified as strongly as for opening the house: an
    adult's VERIFIED VOICE SESSION open on that panel (``home_opening.full_adult``). The check is the route's dependency, so
    it runs on EVERY write: the first change is stored; the session then closes (it lasts ``ZOE_VOICE_SESSION_TTL_S`` after
    the last verified turn) and the very next write from the same screen is refused and stores nothing; a child's session
    opening on the panel does not bring it back.
    Controls run: ``voice_session_ignored_for_settings`` (``acting_adult`` never reading the session: the first write is
    refused); ``expired_session_still_counts`` (the adult remembered from an earlier request: the write after expiry is
    stored); ``panel_is_always_an_adult``."""
    db.sessions[PANEL] = ANN
    out = _put(db, "switch.bedroom_light", {"kind": "light"}, panel)
    assert (out["device"]["kind"], out["can_edit"]) == ("light", True) and _row(db, "switch.bedroom_light") == ("light", "everyone")
    db.sessions.pop(PANEL)                                                       # the session expired
    with pytest.raises(HTTPException) as exc:
        _put(db, "switch.bedroom_light", {"who": "adults"}, panel)
    assert exc.value.status_code == 403 and exc.value.detail == rooms.NEEDS_ADULT
    db.sessions[PANEL] = KIP
    with pytest.raises(HTTPException):
        _put(db, "switch.bedroom_light", {"room_id": "r-kit"}, panel)
    assert _row(db, "switch.bedroom_light") == ("light", "everyone") and _get(db, panel)["can_edit"] is False
    assert db._conn.execute("SELECT room_id FROM room_devices WHERE entity_id = 'switch.bedroom_light'").fetchone()[0] == "r-bed"


def test_the_real_voice_session_closes_the_panels_way_in_when_its_time_is_up(db, monkeypatch):
    """The seam is ``voice_session.active_member`` itself: with the REAL module (its clock driven here), an adult's session
    opened on the panel lets the panel set a device until ``ZOE_VOICE_SESSION_TTL_S`` (default 120 s) has passed since the
    last verified turn, and not one write after; and with the voice-session feature off (``ZOE_VOICE_SESSION``, default off)
    the panel never can. Named control, in the test: one second before the limit the write is stored.
    Control run: ``expired_session_still_counts``."""
    import voice_session

    now = [1000.0]
    monkeypatch.setattr(voice_session, "active_member", REAL_ACTIVE_MEMBER)
    monkeypatch.setattr(voice_session, "_clock", lambda: now[0])
    monkeypatch.setattr(voice_session, "_arm_timer", lambda panel, generation: None)
    monkeypatch.setenv("ZOE_VOICE_SESSION", "1")
    monkeypatch.delenv("ZOE_VOICE_SESSION_TTL_S", raising=False)
    voice_session.reset()
    try:
        voice_session._open_or_renew(PANEL, ANN, now[0], "test")
        assert voice_session.ttl_s() == 120
        now[0] += 119
        assert _put(db, "switch.bedroom_light", {"kind": "light"}, BARE_PANEL)["device"]["kind"] == "light"      # the control
        now[0] += 1
        with pytest.raises(HTTPException) as exc:
            _put(db, "switch.bedroom_light", {"who": "adults"}, BARE_PANEL)
        assert exc.value.status_code == 403 and _row(db, "switch.bedroom_light") == ("light", "everyone")
        voice_session._open_or_renew(PANEL, ANN, now[0], "test")
        monkeypatch.setenv("ZOE_VOICE_SESSION", "0")                             # the feature off: no session is ever open
        with pytest.raises(HTTPException):
            _put(db, "switch.bedroom_light", {"who": "adults"}, BARE_PANEL)
    finally:
        voice_session.reset()


def test_an_adult_calls_a_switch_a_light_opens_it_to_everyone_and_moves_it(db):
    """Control run: ``kind_not_stored`` (``set_facts`` writing the old kind) fails the first assertion."""
    out = _put(db, "switch.bedroom_light", {"kind": "light"})
    assert (out["device"]["kind"], out["device"]["who"], out["device"]["who_choices"]) == ("light", "everyone", ["everyone", "household", "adults"])
    assert _row(db, "switch.bedroom_light") == ("light", "everyone")
    assert _put(db, "switch.bedroom_light", {"who": "adults"})["device"]["who"] == "adults"
    assert _put(db, "switch.bedroom_light", {"who": "everyone", "room_id": "r-kit"})["device"]["room_name"] == "Kitchen"
    assert _put(db, "switch.kettle_plug", {"kind": "plug", "room_id": "r-kit"})["device"]["kind"] == "plug"
    kitchen = [r["entity_id"] for r in db._conn.execute("SELECT entity_id FROM room_devices WHERE room_id = 'r-kit' ORDER BY sort")]
    assert kitchen == ["light.kitchen_lamp", "switch.bedroom_light", "switch.kettle_plug"]
    assert _put(db, "switch.bedroom_light", {"room_id": None})["device"]["room_id"] is None        # out of every room, still settable
    assert _put(db, "switch.bedroom_light", {"kind": "fan"})["device"]["who"] == "adults"           # no longer a light: adults
    assert _row(db, "switch.bedroom_light") == ("fan", "adults")


class _AutoDb(_Db):
    """The production database's semantics (``db_pool.AsyncpgCompat``): every statement commits as it runs and ``commit`` is a
    no-op, so another connection sees each statement's result at once. ``before``: called with each write statement just before
    it runs (a reader slipping in between statements); ``fail_on``: a statement prefix that raises instead of running (the
    save interrupted there)."""

    def __init__(self, path, before=None, fail_on=None):
        super().__init__(path)
        self._conn.isolation_level = None
        self.before, self.fail_on = before, fail_on

    async def execute(self, sql, params=()):
        head = sql.lstrip().split()[0].upper()
        if head in ("INSERT", "UPDATE", "DELETE"):
            if self.before:
                await self.before(sql)
            if self.fail_on and sql.lstrip().upper().startswith(self.fail_on):
                raise sqlite3.OperationalError("induced: the connection dropped mid-save")
        return await super().execute(sql, params)

    async def commit(self):
        return None


def _seen_between(db, tmp_path, entity_id):
    """``(a db whose every write first reads the device's setting on ANOTHER connection, the settings read)``."""
    reader = _AutoDb(str(tmp_path / "home.db"))
    seen: list = []

    async def read(sql):
        seen.append((await home_devices.facts([entity_id], reader))[entity_id])

    return _AutoDb(str(tmp_path / "home.db"), before=read), seen


def test_a_saved_setting_is_never_missing_while_it_is_changed(db, tmp_path):
    """SECURITY (review 1 December, S1): a lamp kept for ADULTS is changed to the household. A command evaluated at ANY moment of
    the save (a reader on another connection, before every write statement, on the production database's autocommit semantics)
    sees the old setting or the new one, never no row (which reads as the kind's default: a light for EVERYONE). One statement
    replaces the row (``home_devices.UPSERT``). Control run: ``delete_then_insert`` (the save as two statements, DELETE then
    INSERT, the code before this review) -> a reader between them sees ``("light", "everyone")``: the first assertion fails."""
    db._conn.execute("INSERT INTO home_devices VALUES ('light.study_lamp', 'light', 'adults', '2026-01-01')")
    db._conn.commit()
    auto, seen = _seen_between(db, tmp_path, "light.study_lamp")
    assert _run(home_devices.set_facts(auto, "light.study_lamp", actor=ANN, who="household")) == ("light", "household")
    assert seen and all(s in {("light", "adults"), ("light", "household")} for s in seen), seen
    assert _row(db, "light.study_lamp") == ("light", "household")


def test_an_interrupted_save_keeps_the_old_setting(db, tmp_path):
    """SECURITY (S1): the connection drops in the middle of the save: the device keeps the setting it had (still adults), the
    error reaches the caller, and nothing reads as the default. Control run: ``delete_then_insert`` -> the DELETE has run when the
    INSERT fails: the row is gone and the lamp reads as for everyone: the second assertion fails."""
    db._conn.execute("INSERT INTO home_devices VALUES ('light.study_lamp', 'light', 'adults', '2026-01-01')")
    db._conn.commit()
    auto = _AutoDb(str(tmp_path / "home.db"), fail_on="INSERT")
    with pytest.raises(sqlite3.OperationalError):
        _run(home_devices.set_facts(auto, "light.study_lamp", actor=ANN, who="everyone"))
    assert _row(db, "light.study_lamp") == ("light", "adults")
    assert _run(home_devices.facts(["light.study_lamp"], db))["light.study_lamp"] == ("light", "adults")


def test_a_move_to_another_room_is_one_statement_and_an_interrupted_one_keeps_the_room(db, tmp_path):
    """The room move (``rooms.MOVE_DEVICE``) is the same: one statement, so the device is never in no room, and a move that
    fails leaves it where it was. Control run: ``move_as_delete_then_insert`` -> the lamp is in no room afterwards."""
    auto = _AutoDb(str(tmp_path / "home.db"), fail_on="INSERT")
    with pytest.raises(sqlite3.OperationalError):
        _run(rooms.set_device("light.kitchen_lamp", _Request({"room_id": "r-bed"}), user=dict(ADULT, acting_adult=ANN), db=auto))
    assert [r[0] for r in db._conn.execute("SELECT room_id FROM room_devices WHERE entity_id = 'light.kitchen_lamp'")] == ["r-kit"]
    assert _put(db, "light.kitchen_lamp", {"room_id": "r-bed"})["device"]["room_id"] == "r-bed"


def test_a_settings_read_that_fails_is_adults_for_every_device(db, monkeypatch):
    """The read side fails closed: when the table cannot be read every device is adults (its kind by its domain)."""
    async def broken(ids, db=None):
        raise sqlite3.OperationalError("induced: no table")

    monkeypatch.setattr(home_devices, "_read", broken)
    got = _run(home_devices.facts(["light.kitchen_lamp", "switch.bedroom_light", "climate.hall"]))
    assert got == {"light.kitchen_lamp": ("light", "adults"), "switch.bedroom_light": ("other", "adults"),
                   "climate.hall": ("heating", "adults")}


@pytest.mark.parametrize("entity, body, sentence", [
    ("lock.front_door", {"who": "everyone"}, "always for adults"),
    ("cover.garage_door", {"who": "everyone"}, "always for adults"),
    ("switch.kettle_plug", {"kind": "lock", "who": "everyone"}, "always for adults"),
    ("lock.front_door", {"kind": "light"}, "cannot be called something else"),
    ("switch.garage_relay", {"kind": "cover", "who": "household"}, "always for adults"),
    ("light.kitchen_lamp", {"kind": "rocket"}, "kind must be one of"),
    ("light.kitchen_lamp", {"who": "kids"}, "who must be everyone, household or adults"),
    ("scene.movie_time", {"who": "everyone"}, "not a device"),
    ("light.kitchen_lamp", {"room_id": "r-nowhere"}, "room not found"),
    ("light.kitchen_lamp", {"kind": "plug"}, "can't be called that"),
    ("climate.hall", {"kind": "light", "who": "everyone"}, "can't be called that"),
    ("vacuum.robo", {"who": "everyone"}, "stays adults only"),
])
def test_the_api_refuses_what_cannot_be_set_and_stores_nothing(db, entity, body, sentence):
    """The always-adults kinds, by the adult herself. Control run: ``secure_kind_can_be_everyone`` -> the first three rows
    answer 200."""
    with pytest.raises(HTTPException) as exc:
        _put(db, entity, body)
    assert exc.value.status_code in (400, 404) and sentence in exc.value.detail
    assert db._conn.execute("SELECT COUNT(*) FROM home_devices").fetchone()[0] == 0
    assert db._conn.execute("SELECT COUNT(*) FROM room_devices").fetchone()[0] == 2


def test_the_routes_that_were_there_before_answer_exactly_as_they_did(db):
    """``GET /api/rooms`` and ``/unassigned`` carry no kind or who and read nothing of the new table, whatever was set.
    Control run: ``facts_added_to_the_room_payload`` (``resolve_device`` given the device's kind) fails this."""
    _put(db, "switch.bedroom_light", {"kind": "light"})
    db.statements.clear()
    out = _run(rooms.list_rooms(db=db, caller=dict(ADULT)))
    free = _run(rooms.unassigned_devices(db=db, caller=dict(ADULT)))
    assert not [s for s in db.statements if "home_devices" in s]
    for device in [d for r in out["rooms"] for d in r["devices"]] + free["devices"]:
        assert set(device) == {"entity_id", "name", "state", "icon", "available"}
    assert [r["name"] for r in out["rooms"]] == ["Bedroom", "Kitchen"] and set(out) == {"rooms", "ha_available"}


# ---- the older ROOM writes: adults only while the two levels are on, main's rule while they are off ------------------------------
ROOM_WRITES = ["create", "rename", "delete", "set_devices", "remove_device"]


def _room_write(db, which, user, *, request_user_check=True):
    """One room write as FastAPI runs it: the route's OWN dependency (``require_room_editor``, asked on every request), then the
    handler with what it returned. Invented rooms and devices only."""
    async def go():
        handler = {"create": rooms.create_room, "rename": rooms.update_room, "delete": rooms.delete_room,
                   "set_devices": rooms.set_room_devices, "remove_device": rooms.unlink_device}[which]
        deps = [d.dependency for d in handler.__defaults__ if hasattr(d, "dependency")]
        gate = next(d for d in deps if getattr(d, "__name__", "").startswith("require"))
        caller = await gate(_Request(), dict(user))           # the route's OWN dependency, whatever it is
        if which == "create":
            return await rooms.create_room(_Request({"name": "Den"}), user=caller, db=db)
        if which == "rename":
            return await rooms.update_room("r-bed", _Request({"name": "Spare room"}), user=caller, db=db)
        if which == "delete":
            return await rooms.delete_room("r-bed", user=caller, db=db)
        if which == "set_devices":
            return await rooms.set_room_devices("r-bed", _Request({"devices": ["switch.kettle_plug"]}), user=caller, db=db)
        return await rooms.unlink_device("r-kit", "light.kitchen_lamp", user=caller, db=db)
    return _run(go())


def _rooms_now(db):
    return (sorted(tuple(r) for r in db._conn.execute("SELECT id, name FROM rooms")),
            sorted(tuple(r) for r in db._conn.execute("SELECT room_id, entity_id FROM room_devices")))


@pytest.fixture
def levels_on(db, monkeypatch):
    """``ZOE_OS_HOME=kernel`` with no kernel to ask (room writes never ask it), and ``require_member_or_panel`` admitting a member
    or a principal carrying panel identity (its own resolution has its own tests)."""
    from fastapi import HTTPException as _H
    from panel_principal import is_member

    async def member_or_panel(request, user):
        if is_member(user) or (user or {}).get("panel_id"):
            return user
        raise _H(status_code=403, detail="Sign in, or use the wall panel")

    monkeypatch.setenv("ZOE_OS_HOME", "kernel")
    monkeypatch.setattr(rooms, "require_member_or_panel", member_or_panel)
    return db


@pytest.mark.parametrize("which", ROOM_WRITES)
def test_with_the_levels_on_a_child_is_refused_every_room_write_and_an_adult_is_not(levels_on, which):
    """A signed-in CHILD (a member, not an adult) is refused each room write 403 with the one sentence and nothing changes;
    the adult's same write goes through (the control in the test).
    Control run: ``room_writes_stay_members_only`` (``require_room_editor`` returning ``require_member`` whatever the flag):
    the child's write is stored, red on every row."""
    db = levels_on
    before = _rooms_now(db)
    with pytest.raises(HTTPException) as exc:
        _room_write(db, which, CHILD)
    assert exc.value.status_code == 403 and exc.value.detail == rooms.NEEDS_ADULT
    assert _rooms_now(db) == before
    _room_write(db, which, ADULT)                                                               # the control
    assert _rooms_now(db) != before


@pytest.mark.parametrize("which", ROOM_WRITES)
def test_with_the_levels_on_the_panel_writes_rooms_only_inside_an_adults_voice_session(levels_on, which):
    """The bare panel, and the panel after the adult's voice session has closed, are refused with the one sentence; inside
    the adult's session the write goes through (the control in the test: the same caller, the SAME route, allowed while the
    session is open, its own effect seen in the rooms table). Control runs: ``room_writes_stay_members_only`` (the panel then
    gets main's sentence, not this one); ``create_room_not_adult_only`` (``create_room``'s dependency swapped for
    ``require_member_or_panel``): the bare panel's create goes through and the ``create`` case fails (before this fix every
    case called rename, so it passed)."""
    db = levels_on
    before = _rooms_now(db)
    for session in (None, KIP):
        db.sessions.pop(PANEL, None)
        if session:
            db.sessions[PANEL] = session
        with pytest.raises(HTTPException) as exc:
            _room_write(db, which, BARE_PANEL)
        assert exc.value.status_code == 403 and exc.value.detail == rooms.NEEDS_ADULT
    db.sessions[PANEL] = ANN
    assert _rooms_now(db) == before                                                            # nothing refused changed anything
    _room_write(db, which, BARE_PANEL)                                                         # inside her session: THIS route
    assert _rooms_now(db) != before                                                            # ... and its own effect landed
    db.sessions.pop(PANEL)                                                                     # ... and then it expires
    with pytest.raises(HTTPException) as exc:
        _room_write(db, which, BARE_PANEL)
    assert exc.value.status_code == 403 and exc.value.detail == rooms.NEEDS_ADULT


@pytest.mark.parametrize("which", ROOM_WRITES)
def test_with_the_levels_off_room_writes_are_mains_rule_any_member_never_the_panel(db, which):
    """``ZOE_OS_HOME`` unset (the default, as on main): ANY signed-in member may write rooms, a child included, exactly as
    ``require_member`` on main; the panel (bare, or a device token bound to an adult, even inside an adult's voice session)
    and a guest are refused with main's own sentence. Control run: ``room_writes_adult_only_always`` (the flag read dropped
    from ``require_room_editor``) refuses the child here."""
    for user in (GUEST, BARE_PANEL, PANEL_TOKEN):
        db.sessions[PANEL] = ANN
        with pytest.raises(HTTPException) as exc:
            _room_write(db, which, user)
        assert exc.value.status_code == 403 and exc.value.detail == "Sign in to change this"
    before = _rooms_now(db)
    _room_write(db, which, CHILD)
    assert _rooms_now(db) != before


# ---- the kernel's door around a change -----------------------------------------------------------------------------------------
@pytest.fixture
def door(monkeypatch):
    k = AreaKernel()
    state = Path(tempfile.mkdtemp(prefix="osd"))
    (state / "creds.json").write_text(json.dumps({"socket": k.path, "creds": {s: c.hex() for s, c in k.creds.items()}}))
    (state / "people.json").write_text(json.dumps({"people": [ANN]}))
    monkeypatch.setenv("ZOE_OS_SHADOW_DIR", str(state))
    monkeypatch.setattr(os_shadow, "OP_TIMEOUT_S", 0.3)
    os_shadow._reset_for_tests()
    user_erase_gate.reset()
    yield k
    os_shadow._reset_for_tests()
    user_erase_gate.reset()
    k.close()
    shutil.rmtree(state, ignore_errors=True)


def test_with_the_flag_off_a_change_never_reaches_the_kernel(db, door, monkeypatch):
    """Control run: ``setting_asks_whatever_the_flag_says`` (the flag read dropped from ``set_facts``) raises here."""
    def never(*a, **k):
        raise AssertionError("the kernel was reached with the flag off")

    for name in ("ask_door", "record_door", "report_door", "stamp_snapshot"):
        monkeypatch.setattr(os_shadow, name, never)
    assert _put(db, "switch.bedroom_light", {"kind": "light"})["device"]["kind"] == "light"
    assert door.calls == [] and _get(db)["enforced"] is False


def test_with_the_door_on_a_change_is_asked_first_as_closed_codes_and_reported(db, door, monkeypatch):
    """The kernel records WHO changed WHAT: the adult's id, the device's id, and the new kind and who as closed codes in the
    verb. Never the device's name or its room. Control run: ``setting_not_asked`` (the ask dropped: stored with nothing asked)."""
    monkeypatch.setenv("ZOE_OS_HOME", "kernel")
    assert _put(db, "switch.bedroom_light", {"kind": "light", "room_id": "r-kit"})["enforced"] is True
    (ask,) = door.ops("door_ask")
    assert (ask["area"], ask["verb"], ask["person"], ask["target"]) == ("home", "device.set.light.everyone", ANN, "switch.bedroom_light")
    # ... and from THE PANEL inside her verified voice session the kernel is asked as HER (never as the bare panel, which it refuses)
    door.calls.clear()
    db.sessions[PANEL] = ANN
    assert _put(db, "light.kitchen_lamp", {"who": "adults"}, BARE_PANEL)["device"]["who"] == "adults"
    (ask,) = door.ops("door_ask")
    assert (ask["verb"], ask["person"], ask.get("via"), ask["target"]) == ("device.set.light.adults", ANN, None, "light.kitchen_lamp")
    sent = json.dumps(door.calls)
    assert "Bedroom" not in sent and "Kitchen" not in sent and "r-kit" not in sent
    end = __import__("time").monotonic() + 3
    while __import__("time").monotonic() < end and not door.ops("door_report"):
        __import__("time").sleep(0.01)
    assert door.ops("door_report") and {r["outcome"] for r in door.ops("door_report")} == {"done"}


@pytest.mark.parametrize("how, reason", [("refuse:adults_only", "adults_only"), ("close", "unavailable"), ("slow", "unavailable")])
def test_a_kernel_that_refuses_or_cannot_be_asked_changes_nothing(db, door, monkeypatch, how, reason):
    """Who may use a device is never changed unchecked. Control run: ``setting_proceeds_unchecked`` (a kernel that is down
    treated as allow) stores the change with the kernel gone."""
    monkeypatch.setenv("ZOE_OS_HOME", "kernel")
    if how == "slow":
        door.delay = 0.8
        monkeypatch.setattr(os_shadow, "ASK_DEADLINE_S", 0.2)
    else:
        door.door = how
    with pytest.raises(action_doors.HomeRefused) as exc:
        _put(db, "light.kitchen_lamp", {"who": "adults", "room_id": "r-bed"})
    assert exc.value.reason == reason and isinstance(exc.value, kernel_door.Refused)
    assert _row(db, "light.kitchen_lamp") is None
    assert db._conn.execute("SELECT room_id FROM room_devices WHERE entity_id = 'light.kitchen_lamp'").fetchone()[0] == "r-kit"


def test_the_two_levels_read_what_was_set_through_the_api(db, monkeypatch):
    """ONE SOURCE: what the adult set on the phone is what ``action_doors.home_command`` reads (no environment list).
    Control run: ``door_reads_no_table`` (``home_command`` using the domain's defaults) fails the second line."""
    async def read(ids, conn=None):
        return await home_devices.stored(db, ids)

    monkeypatch.setattr(home_devices, "_read", read)
    cmd = {"entity_id": "switch.bedroom_light", "action": "turn_on"}
    assert _run(action_doors.home_command("/devices/control", cmd))[0] == "other.on.adults"
    _put(db, "switch.bedroom_light", {"kind": "light"})
    assert _run(action_doors.home_command("/devices/control", cmd))[0] == "light.on.everyone"
    _put(db, "light.kitchen_lamp", {"who": "adults"})
    assert _run(action_doors.home_command("/devices/control", {"entity_id": "light.kitchen_lamp", "action": "turn_off"}))[0] == "light.off.adults"
    _put(db, "switch.kettle_plug", {"kind": "cover"})
    verb = _run(action_doors.home_command("/devices/control", {"entity_id": "switch.kettle_plug", "action": "turn_on"}))[0]
    assert verb == "cover.on.adults" and action_doors.home_secure(verb)
    assert "ZOE_HOME_LIGHT_SWITCHES" not in (SVC / "action_doors.py").read_text("utf-8") + (SVC / "flag_registry.py").read_text("utf-8")


# ---- the migration ---------------------------------------------------------------------------------------------------------------
def test_the_migration_makes_the_table_the_code_reads_and_stores_no_member(monkeypatch):
    """Control run: a ``updated_by`` column added to the migration fails the column assertion (a member id would need a
    forget path)."""
    import importlib.util

    spec = importlib.util.spec_from_file_location("m0085", SVC / "alembic" / "versions" / "0085_home_devices.py")
    mod = importlib.util.module_from_spec(spec)
    statements: list = []
    import alembic

    # restored by pytest whatever happens (a direct assignment would leak a fake ``op`` into every later test on a failure)
    monkeypatch.setattr(alembic, "op", type("Op", (), {"execute": staticmethod(statements.append)}))
    spec.loader.exec_module(mod)
    mod.upgrade()
    assert (mod.revision, mod.down_revision) == ("0085", "0084") and len(statements) == 1
    conn = sqlite3.connect(":memory:")
    conn.execute(statements[0])
    conn.execute(statements[0])                                                   # guarded: a rerun is a no-op
    assert [r[1] for r in conn.execute("PRAGMA table_info(home_devices)")] == ["entity_id", "kind", "who", "updated_at"]


# ---- the phone page (node harness, with mutation controls) -------------------------------------------------------------------
HARNESS, MODULE = DIST / "test_setup_home.js", DIST / "js" / "setup-home.js"


def _node() -> str:
    node = shutil.which("node") or shutil.which("nodejs")
    if not node:
        if os.environ.get("CI"):
            pytest.fail("node is required on CI to run the Rooms & devices page harness")
        pytest.skip("Node.js is not installed on this host")
    return node


def _harness(src: Path | None = None) -> subprocess.CompletedProcess:
    env = dict(os.environ)
    if src is not None:
        env["SETUP_HOME_SRC"] = str(src)
    return subprocess.run([_node(), str(HARNESS)], capture_output=True, text=True, timeout=60, env=env)


def test_the_phone_page_harness_passes():
    proc = _harness()
    assert proc.returncode == 0, f"harness failed:\n{proc.stdout}\n{proc.stderr}"
    assert "11 checks passed" in proc.stdout


@pytest.mark.parametrize("old,new", [
    ("if (text !== undefined && text !== null) n.textContent = String(text);",
     "if (text !== undefined && text !== null) n.innerHTML = String(text);"),                      # string-built DOM
    ("if (busy || !state || !state.can_edit) return;\n            busy = true;\n            try {\n                var out",
     "if (busy || !state) return;\n            busy = true;\n            try {\n                var out"),              # a viewer's tap is sent
    ("b.disabled = !edit || (d.who_choices || []).indexOf(w[0]) < 0;", "b.disabled = !edit;"),     # Everyone offered on a lock
    ("edit && !d.kind_fixed", "edit"),                                                             # a lock can be renamed
    ("if (d.who !== w[0]) return save(d, { who: w[0] });", "if (d.who !== w[0]) return save(d, { who: w[0], kind: d.kind });"),  # more than the field
    ("save(d, { room_id: v === NO_ROOM ? null : v })", "save(d, { room_id: v })"),                 # "no room" sends an empty id
    ("state = out;\n                draw();\n                toast('Saved');", "draw();\n                toast('Saved');"),  # drawn from the tap
    ("toast(e.message || 'Not saved');", "toast('Saved');"),                                       # "Saved" for a refusal
    ("'/api/rooms/devices/' + encodeURIComponent(d.entity_id)", "'/api/rooms/' + encodeURIComponent(d.entity_id)"),  # the wrong route
    ("if (!state.enforced) note.appendChild", "if (false) note.appendChild"),                      # silent while it restricts nobody
    ("await api('PUT', '/api/rooms/' + encodeURIComponent(room.id), { name: name });",
     "await api('PUT', '/api/rooms/' + encodeURIComponent(room.id), { name: name, id: room.id });"),  # rename sends more than the name
    ("if (busy || !state || !state.can_edit) return;\n            name = String", "if (busy || !state) return;\n            name = String"),  # a viewer renames
    ("(d.who_default === w[0] ? ' (default)' : '')", "''"),                                        # the default is not said
    ("(d.kind_choices || [d.kind])", "(state.kinds || [])"),                                       # every kind offered on a lamp
    ("return Promise.race([promise, late])", "return promise"),                                    # no deadline: a hung server hangs it
])
def test_negative_controls_turn_the_page_harness_red(tmp_path, old, new):
    src = MODULE.read_text(encoding="utf-8")
    assert src.count(old) == 1, f"mutation anchor drifted: {old!r}"
    mutated = tmp_path / "setup-home.js"
    mutated.write_text(src.replace(old, new), encoding="utf-8")
    proc = _harness(mutated)
    assert proc.returncode != 0, f"the harness stayed green on a mutation: {new!r}\n{proc.stdout}"


# ---- the panel's own set-up screen (touch/home.html HOMEDEV block, run for real by a node harness) ----------------------------
PANEL_HARNESS, PANEL_PAGE = DIST / "test_touch_home_devices.js", DIST / "touch" / "home.html"


def _panel_harness(src: Path | None = None) -> subprocess.CompletedProcess:
    env = dict(os.environ)
    if src is not None:
        env["SRC"] = str(src)
    return subprocess.run([_node(), str(PANEL_HARNESS)], capture_output=True, text=True, timeout=60, env=env)


def test_the_panel_harness_passes():
    """What a restricted viewer sees on the panel (every pick disabled, the server's one line, nothing sent), one field per
    adult write, the redraw from the server's answer, the always-adults kinds, a write refused after the session closed.
    Controls: the mutations below, each run and each red."""
    proc = _panel_harness()
    assert proc.returncode == 0, f"panel harness failed:\n{proc.stdout}\n{proc.stderr}"
    assert "11 checks passed" in proc.stdout


@pytest.mark.parametrize("old,new", [
    ("((ok&&o[2]!==false)?'':' disabled')", "((o[2]!==false)?'':' disabled')"),                     # a viewer gets live picks
    ("if(!b||b.disabled||b.classList.contains('on')||_dvBusy)return;", "if(!b||_dvBusy)return;"),    # a disabled pick is sent
    ("_dvBusy=false;_devs=out;_rooms=null;if(still())_dvOne(eid);", "_dvBusy=false;_rooms=null;if(still())_dvOne(eid);"),  # drawn from the tap
    ("change[f]=(f==='room_id'&&v==='')?null:v;", "change[f]=v;change.kind=d.kind;"),                 # more than one field
    ("var locked=!_devs||!_devs.can_edit;", "var locked=true;"),                                     # every refusal blamed on the viewer
    ("function _dvNeed(){return (_devs&&!_devs.can_edit)?", "function _dvNeed(){return false?"),      # read-only says nothing
    ("[w,DV_WHO[w]+(d.who_default===w?' (default)':''),(d.who_choices||[]).indexOf(w)>=0]",
     "[w,DV_WHO[w]+(d.who_default===w?' (default)':''),true]"),                                     # Everyone offered on a lock
    ("return (_devWho&&_devWho.enforced&&!_devWho.full&&", "return (_devWho&&_devWho.enforced&&"),    # the mark for an adult too
    ("var kinds=(d.kind_choices||[d.kind]).map(", "var kinds=(_devs.kinds||[]).map("),              # every kind offered on a lamp
])
def test_negative_controls_turn_the_panel_harness_red(tmp_path, old, new):
    src = PANEL_PAGE.read_text(encoding="utf-8")
    assert src.count(old) == 1, f"mutation anchor drifted: {old!r}"
    mutated = tmp_path / "home.html"
    mutated.write_text(src.replace(old, new), encoding="utf-8")
    proc = _panel_harness(mutated)
    assert proc.returncode != 0, f"the panel harness stayed green on a mutation: {new!r}\n{proc.stdout}"


def test_every_route_the_page_and_the_panel_call_is_served_and_the_page_is_not_precached():
    from fastapi import FastAPI

    app = FastAPI()
    app.include_router(rooms.router)
    served = {(m.upper(), p) for p, ops in app.openapi()["paths"].items() for m in ops}
    assert {("GET", "/api/rooms/devices"), ("PUT", "/api/rooms/devices/{entity_id}")} <= served
    src = MODULE.read_text("utf-8")
    assert "api('GET', '/api/rooms/devices')" in src and "api('PUT', '/api/rooms/devices/' + encodeURIComponent(d.entity_id), change)" in src
    assert "setup-home" not in (DIST / "sw.js").read_text("utf-8")
    # the older, exact routes still win over the new ones (``/devices`` is not read as a room id)
    paths = [r.path for r in rooms.router.routes]
    assert paths.index("/api/rooms/devices/{entity_id}") < paths.index("/api/rooms/{room_id}/devices")


# ---- the retired per-child levels file: a forget removes it whole ------------------------------------------------------------------
def test_a_forget_removes_the_retired_levels_file_and_delete_user_fails_closed_on_it(tmp_path, monkeypatch):
    """The per-child levels (``home-levels.json``, member ids + a level) are read by nothing since who may use a device became
    a per-device setting. An older install may still have the file, so a forget removes it WHOLE (no member id outlives a
    forget in it), with every orphaned temp copy the old writer could leave (``.home-levels-*``), and ``delete_user`` fails
    closed when it cannot. Controls run: ``forget_retired_levels`` returning 0 without removing the file fails the count line;
    ``orphan_not_swept`` (only ``home-levels.json`` matched) fails the count line (1 != 2) and the orphan is still there."""
    import os_shadow

    monkeypatch.setattr(os_shadow, "state_dir", lambda: tmp_path)
    where = tmp_path / home_devices.RETIRED_LEVELS_FILE
    where.write_text(json.dumps({"levels": {"member-kip": "most"}}))
    orphan = tmp_path / ".home-levels-k3x9q1"           # a copy the old writer left when it died before its rename
    orphan.write_text(json.dumps({"levels": {"member-kip": "most", "member-kop": "lights"}}))
    keep = tmp_path / "people.json"
    keep.write_text("{}")
    assert asyncio.run(home_devices.forget_retired_levels("member-kip")) == 2
    assert not where.exists() and not orphan.exists() and keep.exists()     # only the levels and its copies
    assert asyncio.run(home_devices.forget_retired_levels("member-kip")) == 0                       # nothing there: nothing done
    assert asyncio.run(home_devices.forget_retired_levels("")) == 0
    src = (SVC / "memory_service.py").read_text("utf-8")
    step = src[src.index("import home_devices"):][:300]
    assert "await home_devices.forget_retired_levels(user_id)" in step and "raise MemoryServiceError" in step      # fail closed
    assert not (SVC / "home_level.py").exists()


def test_two_partial_saves_of_one_device_never_undo_each_other(db, monkeypatch):
    """Review 5 December: a save reads the row, (with the door on) waits for the kernel, then writes BOTH columns. A kind save and
    a who save of one device at the same moment both read the old row, and the one written last silently restored the other's
    field. Saves of one device now take turns (``home_devices._save_lock``): both changes land. Control run: the lock removed from
    ``set_facts`` -> the final row keeps only one of the two changes."""
    import asyncio as _aio

    db._conn.execute("INSERT INTO home_devices VALUES ('switch.bedroom_light', 'light', 'adults', '2026-01-01')")
    db._conn.commit()
    real, paused = home_devices._read, []

    async def slow_read(ids, conn=None):
        got = await real(ids, conn)
        paused.append(1)
        await _aio.sleep(0.02)                 # the kernel's ask, in effect: both saves have read before either writes
        return got

    monkeypatch.setattr(home_devices, "_read", slow_read)

    async def both():
        return await _aio.gather(home_devices.set_facts(db, "switch.bedroom_light", actor=ANN, kind="plug"),
                                 home_devices.set_facts(db, "switch.bedroom_light", actor=ANN, who="household"))

    _run(both())
    assert len(paused) == 2, "both saves read through the pause"
    assert _row(db, "switch.bedroom_light") == ("plug", "household")


def test_a_save_whose_current_row_cannot_be_read_changes_nothing(db, monkeypatch):
    """Review 5 December: the save read the row with the fault-tolerant reader, so a failed read handed it defaults and a
    who-only edit wrote the DEFAULT kind (a switch saved as a light became ``other``). A save now reads strictly: an
    unreadable row stops it (``unreadable``) and the stored row is untouched."""
    db._conn.execute("INSERT INTO home_devices VALUES ('switch.bedroom_light', 'light', 'adults', '2026-01-01')")
    db._conn.commit()

    async def broken(ids, conn=None):
        raise RuntimeError("read failed")

    monkeypatch.setattr(home_devices, "_read", broken)
    with pytest.raises(home_devices.DeviceError) as ei:
        _run(home_devices.set_facts(db, "switch.bedroom_light", actor=ANN, who="household"))
    assert ei.value.code == "unreadable"
    assert _row(db, "switch.bedroom_light") == ("light", "adults")
