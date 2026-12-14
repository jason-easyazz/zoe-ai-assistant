"""Household notifications on the wall panel: the store, the orb dot, the card and its taps (``notifications_store.py``, flag
``ZOE_NOTIFICATIONS``; the spoken tail is ``test_notification_tail.py``).
Spec + owner acceptance: docs/knowledge/notifications.md. Each privacy / do-not-overwhelm guard has a NEGATIVE CONTROL beside it
(the same call with the guard's condition removed does the thing). Synthetic ids and text only.
"""
from __future__ import annotations

import json
import pytest

pytestmark = pytest.mark.ci_safe

import asyncio
import contextlib
import sqlite3
import types
from datetime import datetime, timezone
from pathlib import Path

import db_compat
import notifications_store as ns
import panel_review_cards as prc
import user_erase_gate as erase_gate
from db_pool import _Cursor, _ExecResult

SVC = Path(__file__).resolve().parents[1]
MEMBER, OTHER = "member-a", "member-b"
PANEL = "panel-1"
LINE = "the blue kettle is on the windowsill"          # synthetic "what the pendant heard"


class _Sqlite:
    def __init__(self, path):
        self.conn = sqlite3.connect(path, check_same_thread=False)      # TestClient runs the app in its own thread
        self.conn.create_function("NOW", 0, lambda: datetime.now(timezone.utc).isoformat())

    def execute(self, sql, params=()):
        async def _run():
            await asyncio.sleep(0)
            cur = self.conn.execute(sql, tuple(params))
            rows = cur.fetchall()
            self.conn.commit()
            return _Cursor(rows, rowcount=cur.rowcount)
        return _ExecResult(_run())

    async def commit(self):
        self.conn.commit()

    def rows(self, sql, params=()):
        return self.conn.execute(sql, params).fetchall()


QUIET_NOW = {"quiet": False}   # what the pinned quiet-hours clock answers; a test sets it to try the other half of the day


@pytest.fixture
def env(monkeypatch, tmp_path):
    db = _Sqlite(str(tmp_path / "zoe.db"))
    db.conn.execute("CREATE TABLE notifications (id TEXT PRIMARY KEY, user_id TEXT NOT NULL, type TEXT NOT NULL, title TEXT, message TEXT, "
                    "data TEXT, delivered INTEGER DEFAULT 0, action_taken TEXT, created_at TEXT)")
    db.conn.execute("CREATE TABLE app_settings (key TEXT PRIMARY KEY, value TEXT NOT NULL, updated_at TEXT)")
    db.conn.execute("CREATE TABLE users (id TEXT PRIMARY KEY, name TEXT, role TEXT)")
    db.conn.executemany("INSERT INTO users VALUES (?, ?, 'member')", [(MEMBER, "A"), (OTHER, "B")])

    @contextlib.asynccontextmanager
    async def fake_db():
        yield db

    monkeypatch.setattr(db_compat, "get_compat_db", fake_db)
    # The inbox answer carries ``quiet`` (the household's quiet hours, read from the wall clock). The captured answers below were
    # taken by day, so the clock is pinned to "not quiet" here: unpinned, every comparison with them went red in any run that
    # started in the evening (first seen 2026-12-06, on every branch brought up to date after dark).
    from proactive import pull as _pull
    monkeypatch.setattr(_pull, "_quiet", lambda now: QUIET_NOW["quiet"])
    monkeypatch.setitem(QUIET_NOW, "quiet", False)
    monkeypatch.delenv("ZOE_NOTIFICATIONS", raising=False)            # default ON
    monkeypatch.delenv("ZOE_OMI_SYNC_ENABLED", raising=False)
    pushed: list = []

    async def send(panel_id, event, frame):
        pushed.append((panel_id, event, frame))
        return 1
    import voice_session
    monkeypatch.setattr(voice_session, "send_to_panel", send)
    ns.reset()
    prc.reset()
    db.pushed = pushed
    yield db
    ns.reset()
    prc.reset()


def run(coro):
    return asyncio.run(coro)


def seed(n=3, member=MEMBER, sensitive=()):
    for i in range(n):
        assert run(ns.create(member, "note", f"Title {i}", f"Message {i}", dedupe_id=str(i), sensitive=i in sensitive))


# -- the store -------------------------------------------------------------------------------------------------------------------
def test_create_is_deduped_and_counts_only_logged(env, caplog):
    caplog.set_level("INFO")
    assert run(ns.create(MEMBER, "note", "Secret title", "Secret words", dedupe_id="x"))
    assert run(ns.create(MEMBER, "note", "Secret title", "Secret words", dedupe_id="x")) is None      # same key: one row
    assert run(ns.unread_count(MEMBER)) == 1
    assert "Secret" not in caplog.text


def test_flag_off_creates_nothing_and_control(env, monkeypatch):
    monkeypatch.setenv("ZOE_NOTIFICATIONS", "off")
    assert run(ns.create(MEMBER, "note", "T", "M", dedupe_id="a")) is None
    assert env.rows("SELECT COUNT(*) FROM notifications")[0][0] == 0
    monkeypatch.setenv("ZOE_NOTIFICATIONS", "on")                   # control
    assert run(ns.create(MEMBER, "note", "T", "M", dedupe_id="a"))


def test_an_erased_member_gets_nothing_and_control(env):
    gen = erase_gate.generation(MEMBER)

    async def erase():
        async with erase_gate.erasing(MEMBER):
            pass
    run(erase())
    assert run(ns.create(MEMBER, "note", "T", "M", dedupe_id="a", scheduled_at=gen)) is None        # scheduled before the erase
    assert env.rows("SELECT COUNT(*) FROM notifications")[0][0] == 0
    assert run(ns.create(OTHER, "note", "T", "M", dedupe_id="a"))                                    # control: a live member


def test_a_create_during_an_erase_is_refused(env):
    async def go():
        async with erase_gate.erasing(MEMBER):
            task = asyncio.ensure_future(ns.create(MEMBER, "note", "T", "M", dedupe_id="mid"))
            await asyncio.sleep(0.01)                  # the create is waiting on the erase
        return await task
    assert run(go()) is None
    assert env.rows("SELECT COUNT(*) FROM notifications")[0][0] == 0


def test_a_member_with_no_account_gets_nothing_and_control(env):
    env.conn.execute("DELETE FROM users WHERE id = ?", (MEMBER,))                       # the account is gone
    assert run(ns.create(MEMBER, "note", "T", "M", dedupe_id="a")) is None
    env.conn.execute("INSERT INTO users VALUES ('member-g', 'G', 'guest')")
    assert run(ns.create("member-g", "note", "T", "M", dedupe_id="a")) is None          # a guest-role account
    assert run(ns.create(OTHER, "note", "T", "M", dedupe_id="a"))                        # control: a live member


def test_a_forgotten_name_is_never_written_and_control(env, monkeypatch):
    import memory_tombstones
    monkeypatch.setattr(memory_tombstones, "matching_tombstone", lambda uid, text: "x" if "Quill" in text else None)
    assert run(ns.create(MEMBER, "note", "Call Quill", "M", dedupe_id="a")) is None
    assert run(ns.create(MEMBER, "note", "Call the plumber", "M", dedupe_id="b"))                     # control


def test_a_guest_owns_no_notifications(env):
    for who in ("guest", "", "voice-guest", "panel-1"):
        assert run(ns.create(who, "note", "T", "M", dedupe_id="a")) is None


# -- the dot -------------------------------------------------------------------------------------------------------------------
def test_the_dot_counts_only_the_callers_own_rows(env):
    from routers import proactive as r
    seed(2)
    me = run(r.pending_inbox({"user_id": MEMBER, "role": "user"}))
    assert me["notify"] == 2 and "Title" not in str(me)                               # a count, never words
    assert "notify_any" not in me                                                      # a member gets their own count only
    assert run(r.pending_inbox({"user_id": OTHER, "role": "user"}))["notify"] == 0    # another member
    for caller in ({"user_id": "guest", "role": "guest"}, {"user_id": MEMBER, "role": "user", "device_token_role": "panel"},
                   {"user_id": MEMBER, "role": "user", "auth_degraded": True}):
        out = run(r.pending_inbox(caller))
        assert "notify" not in out and out["notify_any"] is True                       # not the member: a bare boolean, no count


def test_the_kiosk_boolean_says_only_someone_has_something(env):
    from routers import proactive as r
    guest = {"user_id": "guest", "role": "guest"}
    assert run(r.pending_inbox(guest))["notify_any"] is False                         # nothing waiting
    seed(1)
    out = run(r.pending_inbox(guest))
    assert out["notify_any"] is True
    assert MEMBER not in str(out) and "Title" not in str(out) and "notify" not in out  # never whose, never words, never a count


def test_a_guests_own_rows_never_light_the_kiosk_dot_and_control(env):
    from routers import proactive as r
    guest = {"user_id": "guest", "role": "guest"}
    env.conn.execute("INSERT INTO notifications (id, user_id, type, title, message, data, delivered) VALUES ('g', 'guest', 'note', 'T', 'M', '{}', 0)")
    assert run(r.pending_inbox(guest))["notify_any"] is False
    env.conn.execute("UPDATE notifications SET user_id = ? WHERE id = 'g'", (MEMBER,))   # control: the same row, a member's
    assert run(r.pending_inbox(guest))["notify_any"] is True


def test_only_sensitive_unread_never_lights_the_kiosk_dot_and_control(env):
    from routers import proactive as r
    guest = {"user_id": "guest", "role": "guest"}
    assert run(ns.create(MEMBER, "note", "Private", "M", dedupe_id="s", sensitive=True))
    assert run(r.pending_inbox(guest))["notify_any"] is False
    assert run(r.pending_inbox({"user_id": MEMBER, "role": "user"}))["notify"] == 1   # the member still sees their own
    assert run(ns.create(MEMBER, "note", "Plain", "M", dedupe_id="p"))                 # control: a non-sensitive one
    assert run(r.pending_inbox(guest))["notify_any"] is True


def test_flag_off_the_inbox_is_unchanged(env, monkeypatch):
    from routers import proactive as r
    seed(1)
    on = run(r.pending_inbox({"user_id": MEMBER, "role": "user"}))
    monkeypatch.setenv("ZOE_NOTIFICATIONS", "off")
    off = run(r.pending_inbox({"user_id": MEMBER, "role": "user"}))
    assert "notify" in on and "notify" not in off
    assert off == {k: v for k, v in on.items() if k not in ("notify", "notify_touch")}
    guest = {"user_id": "guest", "role": "guest"}
    assert "notify_any" not in run(r.pending_inbox(guest))                            # the kiosk boolean is absent too
    monkeypatch.setenv("ZOE_NOTIFICATIONS", "on")
    assert "notify_any" in run(r.pending_inbox(guest))


def test_home_paints_the_existing_dot_for_notify():
    html = (SVC.parents[1] / "services/zoe-ui/dist/touch/home.html").read_text()
    assert "var mine=!!(d&&!d.quiet&&((d.enabled&&d.count>0)||d.notify>0));" in html
    assert "paint(mine||!!(d&&!d.quiet&&d.notify_any===true)," in html                # main's own line, as main pins it
    assert "notifications-panel.js" not in html                                       # desktop's bell never loads on the estate


def test_a_notifications_dot_press_opens_the_list_never_the_voiceless_pull_and_control():
    """``notify_any`` alone proves no one and /pull carries no voice, so the voiceless pull is refused for a dot lit by notifications
    alone. Since 2026-11-24 that press opens the LIST (POST /api/panel/notifications/open, no mic); only a selector-reported item
    pulls aloud. Behaviour is pinned in dist/test_touch_review_cards.js (the real orb block in a vm); this pins the wiring."""
    html = (SVC.parents[1] / "services/zoe-ui/dist/touch/home.html").read_text()
    paint = html[html.index("function paint(on,review"):]
    paint = paint[:paint.index("}")]
    assert "_dotVoiceOnly=!!(on&&voiceOnly)" in paint and "_dotNotes" not in paint     # the painter is main's; flag off nothing else runs
    touch = html[html.index("function paintTouch(d,on,pullable){"):]
    touch = touch[:touch.index("\n")]                                                # the one-line function (it holds inner braces)
    assert "_dotNotes=!!(on&&" in touch and "_dotPull=!!(on&&pullable)" in touch       # the touch press's two inputs, worked out apart
    assert "var pullable=!!(d&&!d.quiet&&d.enabled&&d.count>0);" in html and "paintTouch(d,mine||" in html
    # ONE press path (orbPress): the orb and Settings > Notifications "Show the card" both run it
    assert "orb.addEventListener('click',function(){orbPress();});" in html
    click = html[html.index("function orbPress(idlePrompt){"):]
    click = click[:click.index("\n  }")]
    lst, pull = click.index("if(_listOn&&orbPressList(idlePrompt))return;"), click.index("else if(ready)orbPull();")
    assert lst < pull                                                                  # the list comes before the pull; a selector item (_dotPull) skips it and pulls aloud
    listing = html[html.index("function orbPressList(idlePrompt){"):]
    listing = listing[:listing.index("\n  }")]
    assert "if(free&&(idlePrompt||(ready&&_dotNotes&&!_dotPull))){orbList(idlePrompt&&'Nothing new — say “what’s up?” to hear the rest');return true;}" in listing and "orbPull" not in listing
    old = click.index("if(ready&&_dotVoiceOnly)panelVoice(")                           # flag off: the old press, branch for branch
    assert lst < old < pull and "if(_listOn=!!(d&&d.notify_touch===true))paintTouch(" in html
    assert click.count("orbPull()") == 1                                               # control: a selector item still pulls
    assert "'/api/panel/notifications/open'" in html


def _fake_repass(monkeypatch, *, confirmed=0, props=("p1",), confirm_status="confirmed"):
    state = {"props": list(props), "confirmed": [], "rejected": []}

    async def wearer_status(db, uid):
        props = state["props"] if uid == MEMBER else []          # proposals are per member, like the real table
        return {"confirmed": confirmed, "needed": 10, "proposals": [{"id": p, "windows": 6, "recordings": 2} for p in props]}

    async def proposal_lines(db, uid, pid, limit=6):
        return [{"recording_id": "r", "at_ms": 0, "text": LINE}]

    async def confirm_wearer(db, uid, pid):                       # the real shape: a dict, truthy whatever happened
        if confirm_status != "confirmed":
            return {"status": confirm_status, "confirmed": 0}
        state["props"].remove(pid)
        state["confirmed"].append((uid, pid))
        return {"status": "confirmed", "confirmed": 6}

    async def reject_wearer(db, uid, pid):
        state["props"].remove(pid)
        state["rejected"].append((uid, pid))
        return 1
    mod = types.SimpleNamespace(wearer_status=wearer_status, proposal_lines=proposal_lines, confirm_wearer=confirm_wearer,
                                reject_wearer=reject_wearer)
    import sys
    monkeypatch.setitem(sys.modules, "omi_repass", mod)
    monkeypatch.setenv("ZOE_OMI_SYNC_ENABLED", "1")
    return state


def test_the_wearer_creator_makes_one_notification_per_batch(env, monkeypatch):
    state = _fake_repass(monkeypatch)
    nid = run(ns.notify_wearer_proposals(MEMBER))
    assert nid and run(ns.notify_wearer_proposals(MEMBER)) is None                     # same batch: once
    (row,) = env.rows("SELECT title, message, data FROM notifications")
    assert row[0] == ns.WEARER_TITLE and LINE not in "".join(map(str, row))            # the row never holds what was said
    state["props"].append("p2")
    assert run(ns.notify_wearer_proposals(MEMBER)) is None                             # the batch grew: the SAME ask, updated in place
    state["props"].remove("p1")
    assert run(ns.notify_wearer_proposals(MEMBER)) is None                             # the batch shrank: still no second row
    (row,) = env.rows("SELECT data FROM notifications")
    assert json.loads(row[0])["proposals"] == ["p2"] and run(ns.unread_count(MEMBER)) == 1


def test_an_old_wearer_ask_buried_under_newer_notifications_is_still_the_one_ask(env, monkeypatch):
    state = _fake_repass(monkeypatch)
    assert run(ns.notify_wearer_proposals(MEMBER))
    seed(60)                                                                           # 60 newer unread rows push it out of any newest-50 read
    state["props"].append("p2")
    assert run(ns.notify_wearer_proposals(MEMBER)) is None
    rows = env.rows("SELECT data FROM notifications WHERE type = ?", (ns.WEARER_TYPE,))
    assert len(rows) == 1 and json.loads(rows[0][0])["proposals"] == ["p1", "p2"]


def test_no_wearer_notification_once_the_print_is_confirmed(env, monkeypatch):
    _fake_repass(monkeypatch, confirmed=10)
    assert run(ns.notify_wearer_proposals(MEMBER)) is None


def test_proposal_lines_reach_only_the_members_own_panel_card(env, monkeypatch, caplog):
    caplog.set_level("DEBUG")
    _fake_repass(monkeypatch)
    run(ns.notify_wearer_proposals(MEMBER))
    extra = {"scope_user": MEMBER, "panel_id": PANEL}
    assert run(ns.pull_addendum(MEMBER, "voice", extra, alone=True)) == "You have a notification on the screen."
    ((panel, event, frame),) = env.pushed
    assert panel == PANEL and event == "voice_card" and frame["member_id"] == MEMBER and frame["private"] is True
    assert LINE in frame["items"][0]["meta"]
    assert [a["key"] for a in frame["items"][0]["actions"]] == ["me", "not_me", "clear"]
    assert LINE not in caplog.text
    # an unverified voice / guest turn: no card, no count (control is the call above)
    env.pushed.clear()
    for who, ctx in (("guest", {"panel_id": PANEL}), (MEMBER, {"scope_user": None, "panel_id": PANEL}),
                     (MEMBER, {"scope_user": "guest", "panel_id": PANEL}), (MEMBER, {"scope_user": OTHER, "panel_id": PANEL})):
        assert run(ns.pull_addendum(who, "voice", ctx, alone=True)) == ""
    assert env.pushed == []


def test_a_tap_confirms_the_voice_and_clears_the_notification(env, monkeypatch):
    from fastapi import FastAPI
    from fastapi.testclient import TestClient
    from routers import notifications as rn
    state = _fake_repass(monkeypatch)
    run(ns.notify_wearer_proposals(MEMBER))
    frame = run(ns.card(PANEL, MEMBER))
    app = FastAPI()
    assert rn.register(app) is True
    caller = {"user_id": MEMBER, "role": "user"}
    app.dependency_overrides[rn._caller] = lambda: caller
    c = TestClient(app)
    h = {"X-Panel-Card": frame["card_token"]}
    caller.update(user_id=OTHER)
    assert c.post("/api/panel/notifications/act", json={"item": "w1", "action": "me"}, headers=h).status_code == 403   # not theirs
    caller.update(user_id=MEMBER)
    assert c.post("/api/panel/notifications/act", json={"item": "zz", "action": "me"}, headers=h).status_code == 404
    assert c.post("/api/panel/notifications/act", json={"item": "w1", "action": "me"}, headers=h).json()["ok"] is True
    assert state["confirmed"] == [(MEMBER, "p1")]
    assert run(ns.unread_count(MEMBER)) == 0                                            # nothing left to ask: read


@pytest.mark.parametrize("status,code", [("not_found", 409), ("not_eligible", 403)])
def test_a_confirm_that_did_not_happen_never_says_it_did(env, monkeypatch, status, code):
    state = _fake_repass(monkeypatch, confirm_status=status)
    run(ns.notify_wearer_proposals(MEMBER))
    run(ns.card(PANEL, MEMBER))
    item = {"type": "wearer", "ref": "p1", "nid": "x", "batch": ["p1"]}
    with pytest.raises(ns.ActError) as ei:
        run(ns.act(MEMBER, item, "me"))
    assert ei.value.status == code and state["confirmed"] == [] and run(ns.unread_count(MEMBER)) == 1


def test_flag_off_the_card_routes_are_absent(env, monkeypatch):
    from fastapi import FastAPI
    from routers import notifications as rn
    monkeypatch.setenv("ZOE_NOTIFICATIONS", "off")
    assert rn.register(FastAPI()) is False


def test_flag_off_the_orb_press_says_and_pushes_nothing(env, monkeypatch):
    seed(1)
    monkeypatch.setenv("ZOE_NOTIFICATIONS", "off")
    assert run(ns.pull_addendum(MEMBER, "voice", {"scope_user": MEMBER, "panel_id": PANEL}, alone=True)) == ""
    assert env.pushed == []


# -- forget ----------------------------------------------------------------------------------------------------------------------
def test_a_member_erase_deletes_their_rows_and_tail_caps_and_control(env):
    seed(2)
    seed(1, member=OTHER)
    env.conn.execute("INSERT INTO app_settings (key, value) VALUES (?, '{}'), (?, '{}')", (ns.tail_key(MEMBER), ns.tail_key(OTHER)))
    assert run(ns.forget_user(OTHER)) == 1                                             # control: another member's erase leaves ours
    assert run(ns.unread_count(MEMBER)) == 2
    assert run(ns.forget_user(MEMBER)) == 2
    assert env.rows("SELECT COUNT(*) FROM notifications")[0][0] == 0
    assert env.rows("SELECT COUNT(*) FROM app_settings")[0][0] == 0


def test_an_erase_during_the_wearer_read_leaves_no_row_and_control(env, monkeypatch):
    """The wearer creator's erase generation is taken BEFORE its awaited read: a forget_user that completes during the read stales it."""
    _fake_repass(monkeypatch)
    real = ns._wearer_status

    async def control_read(uid):
        return await real(uid)
    monkeypatch.setattr(ns, "_wearer_status", control_read)
    assert run(ns.notify_wearer_proposals(OTHER)) is None                              # OTHER has no proposals: nothing
    assert run(ns.notify_wearer_proposals(MEMBER))                                     # control: no erase, a row lands
    run(ns.forget_user(MEMBER))
    ns.reset()

    async def erasing_read(uid):
        st = await real(uid)
        await ns.forget_user(uid)                                                      # the erase completes mid-read
        return st
    monkeypatch.setattr(ns, "_wearer_status", erasing_read)
    assert run(ns.notify_wearer_proposals(MEMBER)) is None
    assert env.rows("SELECT COUNT(*) FROM notifications")[0][0] == 0


def test_a_create_scheduled_before_the_erase_stays_erased(env):
    gen = erase_gate.generation(MEMBER)
    run(ns.forget_user(MEMBER))
    assert run(ns.create(MEMBER, "note", "T", "M", dedupe_id="late", scheduled_at=gen)) is None
    assert env.rows("SELECT COUNT(*) FROM notifications")[0][0] == 0



def test_a_failed_tail_state_erase_fails_the_erase_and_control(env, monkeypatch):
    seed(1)
    real = env.execute

    def broken(sql, params=()):
        if sql.startswith("DELETE FROM app_settings"):
            raise RuntimeError("disk I/O error")
        return real(sql, params)
    monkeypatch.setattr(env, "execute", broken)
    with pytest.raises(RuntimeError):
        run(ns.forget_user(MEMBER))
    monkeypatch.setattr(env, "execute", real)                                          # control: the same erase, a healthy store
    assert run(ns.forget_user(MEMBER)) == 0


def test_the_card_holds_eight_rows_after_wearer_expansion(env, monkeypatch):
    _fake_repass(monkeypatch, props=("p1", "p2", "p3"))
    run(ns.notify_wearer_proposals(MEMBER))
    seed(7)
    frame = run(ns.card(PANEL, MEMBER))
    assert len(frame["items"]) == ns.MAX_CARD and frame["more"] == 2 and frame["more_label"] == "And 2 more."
    assert set(prc._CARDS[frame["card_token"]].items) == {it["id"] for it in frame["items"]}   # a hidden row cannot be acted on


def test_a_minted_card_is_dead_once_the_flag_is_off_and_control(env, monkeypatch):
    from fastapi import FastAPI
    from fastapi.testclient import TestClient
    from routers import notifications as rn
    seed(1)
    frame = run(ns.card(PANEL, MEMBER))
    app = FastAPI()
    assert rn.register(app) is True                                                    # mounted while on
    app.dependency_overrides[rn._caller] = lambda: {"user_id": MEMBER, "role": "user"}
    c = TestClient(app)
    h = {"X-Panel-Card": frame["card_token"]}
    monkeypatch.setenv("ZOE_NOTIFICATIONS", "off")                                     # turned off after the card was minted
    assert c.post("/api/panel/notifications/act", json={"item": "n1", "action": "done"}, headers=h).status_code == 404
    assert env.rows("SELECT delivered FROM notifications")[0][0] == 0                  # nothing was marked read
    monkeypatch.setenv("ZOE_NOTIFICATIONS", "on")                                      # control: the same tap, flag on
    assert c.post("/api/panel/notifications/act", json={"item": "n1", "action": "done"}, headers=h).json()["ok"] is True


def test_a_dry_pull_says_nothing_about_notifications_and_control(env):
    seed(2)
    ctx = {"scope_user": MEMBER, "panel_id": PANEL}
    assert run(ns.pull_addendum(MEMBER, "voice", ctx, alone=True, dry=True)) == ""
    assert env.pushed == [] and ns.ANNOUNCED == {}
    assert run(ns.pull_addendum(MEMBER, "voice", ctx, alone=True)) == "You have two notifications on the screen."   # control


# -- the orb press with the proactive selector off ---------------------------------------------------------------------------------
def test_whats_up_collects_notifications_with_the_selector_off_and_controls(env, monkeypatch):
    import fast_tiers
    import proactive.pull as pl
    monkeypatch.delenv("ZOE_PROACTIVE_SELECTOR", raising=False)                       # its default: pull() answers None
    monkeypatch.delenv("ZOE_PULL_NOT_PUSH", raising=False)
    seed(2)
    ctx = {"scope_user": MEMBER, "panel_id": PANEL, "speaker_verified": True}
    for who, c in ((MEMBER, {**ctx, "speaker_verified": None}), (MEMBER, {**ctx, "speaker_verified": False}),
                   ("guest", {"panel_id": PANEL, "speaker_verified": True})):         # unverified voice / guest: nothing
        assert run(fast_tiers._pull_tier("what's up", who, "s1", "voice", c)) is None
    assert run(fast_tiers._pull_tier("what's up", MEMBER, "s1", "voice", ctx, dry=True)) is None   # a dry replay: nothing
    assert env.pushed == [] and ns.ANNOUNCED == {}
    res = run(fast_tiers._pull_tier("what's up", MEMBER, "s1", "voice", ctx))
    assert res is not None and res.reply == "You have two notifications on the screen." and res.tier == "pull"
    assert env.pushed and env.pushed[-1][0] == PANEL
    # control: with the selector ON its None stays final (a brief about to speak, a guest, a lost race)

    async def declined(*a, **k):
        return None
    monkeypatch.setenv("ZOE_PROACTIVE_SELECTOR", "1")
    monkeypatch.setattr(pl, "pull", declined)
    assert run(fast_tiers._pull_tier("what's up", MEMBER, "s1", "voice", ctx)) is None


# -- the second channel for "owner alerting is broken" ---------------------------------------------------------------------------
SINCE = 1_790_000_000.0


def test_broken_alerting_is_created_by_the_tick_without_any_refresh_idempotent_and_kept_after_heal(env, monkeypatch):
    """An alert about the Telegram credential failing cannot travel over Telegram. The ops helper records each broken spell;
    zoe-data's periodic tick (sync_alerting_broken, no request, no refresh) creates ONE row per owner per spell, idempotent
    across ticks, kept and marked resolved after the spell heals. Negative controls: a non-owner gets nothing; never broken =
    nothing."""
    import kv_miss_alert

    env.conn.execute("UPDATE users SET role = 'admin' WHERE id = ?", (MEMBER,))
    spells = [{"since": SINCE, "reason": "auth", "healed": None}]
    monkeypatch.setattr(kv_miss_alert, "alerting_spells", lambda: spells)
    called = []
    monkeypatch.setattr(ns, "refresh", lambda *a, **k: called.append(a))     # proves no refresh is involved
    assert run(ns.sync_alerting_broken()) == 1
    assert run(ns.sync_alerting_broken()) == 0                                # next tick: same spell, no second row
    rows = env.rows("SELECT id, user_id, type, message, data FROM notifications")
    assert len(rows) == 1 and rows[0][1] == MEMBER and rows[0][2] == ns.ALERTING_TYPE and "Telegram" in rows[0][3]
    assert not json.loads(rows[0][4]).get("resolved") and called == []
    spells[0]["healed"] = SINCE + 600                                         # the spell heals
    run(ns.sync_alerting_broken())
    run(ns.sync_alerting_broken())
    rows = env.rows("SELECT id, data FROM notifications")
    assert len(rows) == 1 and json.loads(rows[0][1]) == {"reason": "auth", "since": int(SINCE), "resolved": True,
                                                           "healed_at": int(SINCE + 600)}
    assert env.rows("SELECT COUNT(*) FROM notifications WHERE user_id = ?", (OTHER,))[0][0] == 0


def test_a_spell_that_healed_before_any_tick_still_leaves_a_resolved_row(env, monkeypatch):
    import kv_miss_alert

    env.conn.execute("UPDATE users SET role = 'admin' WHERE id = ?", (MEMBER,))
    monkeypatch.setattr(kv_miss_alert, "alerting_spells", lambda: [{"since": SINCE, "reason": "config", "healed": SINCE + 5}])
    assert run(ns.sync_alerting_broken()) == 1
    (data,) = env.rows("SELECT data FROM notifications")[0]
    assert json.loads(data)["resolved"] is True
    # a healed spell must stop READING as broken (review of PR 2458): the kept row says alerts work again
    title, message = env.rows("SELECT title, message FROM notifications")[0]
    assert title == ns.ALERTING_HEALED_TITLE and message == ns.ALERTING_HEALED_MESSAGE
    assert "not getting through" not in title and "refusing" not in message
    assert run(ns.sync_alerting_broken()) == 0                                # a later tick neither re-creates nor rewrites it
    assert env.rows("SELECT title FROM notifications")[0][0] == ns.ALERTING_HEALED_TITLE
    assert env.rows("SELECT COUNT(*) FROM notifications")[0][0] == 1


def test_an_open_spell_still_reads_as_broken(env, monkeypatch):
    import kv_miss_alert

    env.conn.execute("UPDATE users SET role = 'admin' WHERE id = ?", (MEMBER,))
    monkeypatch.setattr(kv_miss_alert, "alerting_spells", lambda: [{"since": SINCE, "reason": "auth", "healed": None}])
    assert run(ns.sync_alerting_broken()) == 1
    title, message = env.rows("SELECT title, message FROM notifications")[0]
    assert title == ns.ALERTING_TITLE and message == ns.ALERTING_MESSAGE["auth"]


def test_never_broken_creates_nothing(env, monkeypatch):
    import kv_miss_alert

    env.conn.execute("UPDATE users SET role = 'admin' WHERE id = ?", (MEMBER,))
    monkeypatch.setattr(kv_miss_alert, "alerting_spells", lambda: [])
    assert run(ns.sync_alerting_broken()) == 0
    assert env.rows("SELECT COUNT(*) FROM notifications")[0][0] == 0


def test_the_runtime_health_tick_runs_the_sync():
    """The 5-minute tick that needs no request is what creates the row."""
    import ast

    tree = ast.parse((SVC / "main.py").read_text())
    fns = {n.name: ast.get_source_segment((SVC / "main.py").read_text(), n) for n in tree.body
           if isinstance(n, ast.AsyncFunctionDef)}
    assert "await _sync_alerting_notice()" in fns["_runtime_health_refresh_loop"]
    assert "sync_alerting_broken()" in fns["_sync_alerting_notice"]


# -- the orb press with no voice: the list, clear that stays cleared, a tap that opens something (owner, 2026-11-24) ----------------
GUEST = {"user_id": "guest", "role": "guest"}


def _raw(env, nid, member, type_, title="T", message="M", data="{}", delivered=0):
    env.conn.execute("INSERT INTO notifications (id, user_id, type, title, message, data, delivered, created_at) VALUES (?,?,?,?,?,?,?,?)",
                     (nid, member, type_, title, message, data, delivered, datetime.now(timezone.utc).isoformat()))
    env.conn.commit()


def _client(monkeypatch, caller, *, at_panel):
    """The card routes with ``caller`` as the request's principal; ``at_panel`` = is the request the registered panel itself."""
    from fastapi import FastAPI
    from fastapi.testclient import TestClient
    import panel_principal
    from routers import notifications as rn

    async def is_panel_guest(request, user, db=None, *, mode=None):
        return bool(at_panel) and panel_principal.is_guest_id((user or {}).get("user_id"))

    async def panel_of(request, user, db=None):
        return PANEL if at_panel else ""
    monkeypatch.setattr(panel_principal, "is_panel_guest", is_panel_guest)
    monkeypatch.setattr(panel_principal, "panel_of", panel_of)
    app = FastAPI()
    assert rn.register(app) is True
    app.dependency_overrides[rn._caller] = lambda: caller
    return TestClient(app)


def test_a_long_note_opens_out_whole_up_to_the_bound_and_control(env, monkeypatch):
    monkeypatch.setenv("ZOE_NOTIFICATIONS_PANEL_TOUCH", "on")
    long_msg = " ".join(f"word{i:03d}" for i in range(125)) + "z"                       # 1000 chars, no open target (type "note")
    assert len(long_msg) == 1000 and long_msg.rstrip() == long_msg
    assert run(ns.create(MEMBER, "note", "Long one", long_msg, dedupe_id="long"))
    item = run(ns.card(PANEL, MEMBER))["items"][0]
    assert item["detail"] == long_msg and len(item["meta"]) <= 120 + 3                  # the words arrive whole; the line stays short
    assert "open" not in item
    over = "x" * (ns.NOTE_DETAIL_MAX + 500)                                             # control: past the bound it is cut AT the bound
    db_rows = ns.__dict__["_note_item"]("n1", {"type": "note", "title": "T", "message": over, "data": {}}, False)
    assert db_rows["detail"] == "x" * (ns.NOTE_DETAIL_MAX - 1) + "..."                    # ``_short``: the bound less one, then the dots
    opens = ns.__dict__["_note_item"]("n2", {"type": "reminder", "title": "T", "message": over, "data": {}}, False)
    assert "detail" not in opens and opens["open"] == "reminder"                        # a row that opens a screen carries no detail


def test_receipts_never_light_the_dot_or_fill_the_card_and_control(env):
    from routers import proactive as r
    for i, t in enumerate(ns.RECEIPT_TYPES * 20):                                      # 60 "reminder created / snoozed / done" echoes
        _raw(env, f"r{i}", MEMBER, t, "Reminder Created", "Reminder added: water the fern")
    assert run(ns.unread_count(MEMBER)) == 0 and run(ns.unread(MEMBER)) == []
    assert run(r.pending_inbox({"user_id": MEMBER, "role": "user"}))["notify"] == 0
    assert run(r.pending_inbox(GUEST))["notify_any"] is False
    assert run(ns.card(PANEL, MEMBER)) is None
    _raw(env, "due", MEMBER, "reminder", "Reminder", "water the fern")                 # control: a reminder that FIRED is a notification
    assert run(ns.unread_count(MEMBER)) == 1 and run(r.pending_inbox(GUEST))["notify_any"] is True


def test_the_press_shows_the_panel_the_wall_safe_rows_without_a_voice_and_controls(env, monkeypatch):
    _raw(env, "h1", MEMBER, "omi_health", "Pendant", "The pendant battery is low.")
    _raw(env, "r1", OTHER, "reminder", "Reminder", "collect the purple parcel")       # a member's own words: never on the wall
    _raw(env, "s1", MEMBER, "omi_health", "Pendant", "private pendant line", json.dumps({"sensitive": True}))
    c = _client(monkeypatch, GUEST, at_panel=True)
    frame = c.post("/api/panel/notifications/open", json={"panel_id": "x"}).json()
    texts = json.dumps(frame)
    assert [it["id"] for it in frame["items"]] == ["n1", "locked"] and frame["touch"] is True and frame["private"] is False
    assert frame["items"][0]["text"] == ns.PANEL_DEVICE_TEXT["omi_health"][0] and frame["items"][0]["open"] == "settings"
    assert "purple parcel" not in texts and "private pendant line" not in texts        # locked, and sensitive not even counted
    assert MEMBER not in texts and OTHER not in texts and frame["member_id"] == ""     # never whose
    assert frame["items"][1]["open"] == "voice" and frame["items"][1]["actions"] == []
    assert env.pushed == []                                                            # answered to the press, pushed to no screen
    # controls: the same press from a guest session that is NOT the panel, and with the touch flag off
    assert _client(monkeypatch, GUEST, at_panel=False).post("/api/panel/notifications/open", json={}).status_code == 403


def test_touch_flag_off_is_the_old_press_for_every_caller_and_control(env, monkeypatch):
    """Off = the route answers as if unmounted for the panel AND for a member's own session, and the inbox poll (what the page
    already loads) carries no ``notify_touch``, so the page never asks /open at all."""
    from routers import proactive as r
    seed(1)
    _raw(env, "h1", MEMBER, "omi_health", "Pendant", "The pendant battery is low.")
    member = {"user_id": MEMBER, "role": "user"}
    monkeypatch.setenv("ZOE_NOTIFICATIONS_PANEL_TOUCH", "off")
    assert _client(monkeypatch, GUEST, at_panel=True).post("/api/panel/notifications/open", json={}).status_code == 404
    assert _client(monkeypatch, member, at_panel=False).post("/api/panel/notifications/open", json={}).status_code == 404
    assert "notify_touch" not in run(r.pending_inbox(GUEST)) and "notify_touch" not in run(r.pending_inbox(member))
    assert run(r.pending_inbox(GUEST))["notify_any"] is True and run(r.pending_inbox(member))["notify"] == 2   # the dot itself is as before
    assert env.pushed == [] and prc._CARDS == {}                                       # nothing minted, nothing pushed
    monkeypatch.setenv("ZOE_NOTIFICATIONS_PANEL_TOUCH", "on")                          # control: the same calls, flag on
    assert _client(monkeypatch, GUEST, at_panel=True).post("/api/panel/notifications/open", json={}).json()["touch"] is True
    assert _client(monkeypatch, member, at_panel=False).post("/api/panel/notifications/open", json={}).json()["private"] is True
    assert run(r.pending_inbox(GUEST))["notify_touch"] is True and run(r.pending_inbox(member))["notify_touch"] is True


def test_a_clear_from_the_panel_stays_cleared_and_controls(env, monkeypatch):
    from routers import proactive as r
    _raw(env, "h1", MEMBER, "omi_health", "Pendant", "The pendant battery is low.")
    c = _client(monkeypatch, GUEST, at_panel=True)
    frame = c.post("/api/panel/notifications/open", json={}).json()
    h = {"X-Panel-Card": frame["card_token"]}
    # control: the same token and tap from somewhere that is not the panel is refused and clears nothing
    away = _client(monkeypatch, GUEST, at_panel=False)
    assert away.post("/api/panel/notifications/act", json={"item": "n1", "action": "done"}, headers=h).status_code == 403
    assert env.rows("SELECT delivered FROM notifications")[0][0] == 0
    with pytest.raises(prc.CardError):                                                 # and no other card route honours a panel token
        prc.authorize(frame["card_token"], {"user_id": MEMBER, "role": "user"})
    c = _client(monkeypatch, GUEST, at_panel=True)
    assert c.post("/api/panel/notifications/act", json={"item": "n1", "action": "done"}, headers=h).json() == {"ok": True}
    assert env.rows("SELECT delivered, action_taken FROM notifications")[0] == (1, "done_panel")
    # ... and it STAYS cleared: a reload (a fresh press), the dot's poll, the member's own count, the same creator running again
    assert c.post("/api/panel/notifications/open", json={}).json().get("empty") is True
    assert run(r.pending_inbox(GUEST))["notify_any"] is False
    assert run(r.pending_inbox({"user_id": MEMBER, "role": "user"}))["notify"] == 0
    env.conn.execute("INSERT INTO notifications (id, user_id, type, title, message, data, delivered) VALUES ('h1', ?, 'omi_health', 'P', 'M', '{}', 0) "
                     "ON CONFLICT (id) DO NOTHING", (MEMBER,))
    assert run(ns.unread_count(MEMBER)) == 0


def test_a_cleared_voice_ask_is_not_asked_again_when_the_batch_only_shrinks_and_control(env, monkeypatch):
    state = _fake_repass(monkeypatch, props=("p1", "p2"))
    nid = run(ns.notify_wearer_proposals(MEMBER))
    assert nid and run(ns.mark_read(MEMBER, nid, "later"))                             # the member cleared the ask ("Not now")
    state["props"].remove("p1")                                                        # one proposal expired: a different batch hash
    assert run(ns.notify_wearer_proposals(MEMBER)) is None
    assert run(ns.unread_count(MEMBER)) == 0                                           # cleared stays cleared
    state["props"].append("p9")                                                        # control: a voice never asked about IS asked
    assert run(ns.notify_wearer_proposals(MEMBER)) and run(ns.unread_count(MEMBER)) == 1


def test_an_old_cleared_ask_is_remembered_past_fifty_newer_cleared_batches_and_control(env, monkeypatch):
    """The asked-proposals lookup is by proposal id over ALL the member's read asks, not the newest 50: an old cleared batch
    (p1, p2) that has since shrunk to (p2) is not asked again after 51 newer cleared batches of other voices. NEGATIVE CONTROL
    (in the test): the old newest-50 scan, swapped back in, asks it again."""
    state = _fake_repass(monkeypatch, props=("p1", "p2"))

    def read_ask(nid, proposals, day):
        _raw(env, nid, MEMBER, ns.WEARER_TYPE, "T", "M", json.dumps({"proposals": proposals}), delivered=1)
        env.conn.execute("UPDATE notifications SET created_at = ? WHERE id = ?", (f"2026-01-{day:02d}T00:00:00", nid))
        env.conn.commit()

    read_ask("old", ["p1", "p2"], 1)
    for i in range(51):
        env.conn.execute("INSERT INTO notifications (id, user_id, type, title, message, data, delivered, created_at) VALUES (?,?,?,?,?,?,1,?)",
                         (f"new{i}", MEMBER, ns.WEARER_TYPE, "T", "M", json.dumps({"proposals": [f"q{i}"]}), f"2026-03-{i % 28 + 1:02d}T00:00:{i:02d}"))
    env.conn.commit()
    state["props"].remove("p1")                                                        # the old batch shrank: a different hash
    assert run(ns.notify_wearer_proposals(MEMBER)) is None and run(ns.unread_count(MEMBER)) == 0
    state["props"].append("p9")                                                        # control: a voice never asked about IS asked
    assert run(ns.notify_wearer_proposals(MEMBER)) and run(ns.unread_count(MEMBER)) == 1
    env.conn.execute("UPDATE notifications SET delivered = 1 WHERE delivered = 0")
    env.conn.commit()

    async def newest_fifty(uid, ids):                                                  # control: the old scan of the newest 50
        async with ns._db() as db:
            cur = await db.execute("SELECT data FROM notifications WHERE user_id = ? AND delivered = 1 AND type = ? "
                                   "ORDER BY created_at DESC LIMIT 50", (uid, ns.WEARER_TYPE))
            return {str(x) for r in await cur.fetchall() for x in (json.loads(r[0]).get("proposals") or [])}

    env.conn.execute("DELETE FROM notifications WHERE id NOT LIKE 'new%' AND id <> 'old'")
    env.conn.commit()
    state["props"][:] = ["p2"]
    monkeypatch.setattr(ns, "_asked_proposals", newest_fifty)
    assert run(ns.notify_wearer_proposals(MEMBER))                                     # the limit back: p2's old ask is forgotten, it is asked again


def test_not_now_takes_every_row_of_the_ask_off_the_card_and_registry_and_control(env, monkeypatch):
    """One ask with two proposals is two rows but ONE notification: "Not now" on either clears it, so the response names both rows
    (``gone``) and the registry drops both (a later tap on the sibling is 404, not a stale hit). CONTROLS: "That is me" on one
    row leaves the other usable and names nothing else; revert the sibling pop in ``panel_act`` and the sibling is still on the registry."""
    from fastapi import FastAPI
    from fastapi.testclient import TestClient
    from routers import notifications as rn
    state = _fake_repass(monkeypatch, props=("p1", "p2"))
    run(ns.notify_wearer_proposals(MEMBER))
    frame = run(ns.card(PANEL, MEMBER, touch=True))
    held = prc.peek(frame["card_token"])
    assert sorted(held.items) == ["w1", "w2"]
    app = FastAPI()
    assert rn.register(app) is True
    caller = {"user_id": MEMBER, "role": "user"}
    app.dependency_overrides[rn._caller] = lambda: caller
    c = TestClient(app)
    h = {"X-Panel-Card": frame["card_token"]}
    out = c.post("/api/panel/notifications/act", json={"item": "w1", "action": "clear"}, headers=h).json()
    assert out["ok"] is True and sorted(out["gone"]) == ["w1", "w2"]
    assert held.items == {}                                                            # no stale sibling left on the registry
    assert c.post("/api/panel/notifications/act", json={"item": "w2", "action": "clear"}, headers=h).status_code == 404
    assert run(ns.unread_count(MEMBER)) == 0
    # control: a decision on ONE proposal leaves the sibling row live and names no one else
    ns.reset(); prc.reset(); env.conn.execute("DELETE FROM notifications"); env.conn.commit()
    state["props"][:] = ["p1", "p2"]
    run(ns.notify_wearer_proposals(MEMBER))
    frame = run(ns.card(PANEL, MEMBER, touch=True))
    h = {"X-Panel-Card": frame["card_token"]}
    out = c.post("/api/panel/notifications/act", json={"item": "w1", "action": "me"}, headers=h).json()
    assert out["ok"] is True and "gone" not in out and sorted(prc.peek(frame["card_token"]).items) == ["w2"]


def test_not_now_clears_the_voice_ask_and_leaves_the_proposals_undecided(env, monkeypatch):
    state = _fake_repass(monkeypatch)
    run(ns.notify_wearer_proposals(MEMBER))
    frame = run(ns.card(PANEL, MEMBER))
    assert [a["key"] for a in frame["items"][0]["actions"]] == ["me", "not_me", "clear"]
    item = prc._CARDS[frame["card_token"]].items["w1"]
    assert run(ns.act(MEMBER, item, "clear")) == {"ok": True}
    assert run(ns.unread_count(MEMBER)) == 0 and state["props"] == ["p1"] and not state["confirmed"] and not state["rejected"]
    assert run(ns.notify_wearer_proposals(MEMBER)) is None                             # the creator's next pass does not bring it back


def test_clear_all_takes_the_rows_that_did_not_fit_and_only_the_cards_own_and_controls(env, monkeypatch):
    _fake_repass(monkeypatch)
    run(ns.notify_wearer_proposals(MEMBER))
    seed(12)
    seed(2, member=OTHER)
    _raw(env, "rc", MEMBER, "reminder_created", "Reminder Created", "Reminder added: x")
    c = _client(monkeypatch, {"user_id": MEMBER, "role": "user"}, at_panel=False)
    frame = c.post("/api/panel/notifications/open", json={"panel_id": PANEL}).json()   # the member's own session: their own card
    assert frame["private"] is True and frame["member_id"] == MEMBER and frame["more"] == 5 and frame["clear_all"] == "Clear all"
    out = c.post("/api/panel/notifications/act", json={"item": "*", "action": "clear_all"}, headers={"X-Panel-Card": frame["card_token"]})
    assert out.json() == {"ok": True, "cleared": 13}                                   # all 12, shown or not, and the old receipt
    assert run(ns.unread_count(MEMBER)) == 1                                           # the voice ask wants an answer: not swept up
    assert env.rows("SELECT type FROM notifications WHERE user_id = ? AND delivered = 0", (MEMBER,)) == [(ns.WEARER_TYPE,)]
    assert run(ns.unread_count(OTHER)) == 2                                            # control: another member's rows are untouched
    # the panel's own clear-all: the household's wall-safe rows, never a member's own words
    _raw(env, "h1", OTHER, "omi_health", "Pendant", "The pendant battery is low.")
    _raw(env, "r1", OTHER, "reminder", "Reminder", "collect the purple parcel")
    k = _client(monkeypatch, GUEST, at_panel=True)
    kf = k.post("/api/panel/notifications/open", json={}).json()
    assert k.post("/api/panel/notifications/act", json={"item": "*", "action": "clear_all"}, headers={"X-Panel-Card": kf["card_token"]}).json()["cleared"] == 1
    left = {r[0] for r in env.rows("SELECT id FROM notifications WHERE user_id = ? AND delivered = 0", (OTHER,))}
    assert "h1" not in left and "r1" in left and len(left) == 3


def test_many_sync_notices_are_one_row_and_one_clear_and_control(env):
    for i in range(5):
        _raw(env, f"s{i}", MEMBER, "omi_sync", "Pendant synced", f"I've synced {i + 1} recordings from your pendant.")
    _raw(env, "a", MEMBER, "note", "A", "one")
    _raw(env, "b", MEMBER, "note", "A", "two")                                         # control: other kinds are never folded
    frame = run(ns.card(PANEL, MEMBER))
    sync = [it for it in frame["items"] if it["text"] == "Pendant synced"]
    assert len(sync) == 1 and "(and 4 earlier)" in sync[0]["meta"] and len(frame["items"]) == 3
    item = prc._CARDS[frame["card_token"]].items[sync[0]["id"]]
    assert run(ns.act(MEMBER, item, "done")) == {"ok": True}
    assert env.rows("SELECT COUNT(*) FROM notifications WHERE type = 'omi_sync' AND delivered = 0")[0][0] == 0
    assert run(ns.unread_count(MEMBER)) == 2


def test_a_tap_on_a_row_names_what_it_opens_and_controls(env):
    long = "Telegram is refusing the sign-in of the alert bot. " * 4
    _raw(env, "1", MEMBER, "reminder", "Reminder", "water the fern")
    _raw(env, "2", MEMBER, "transcript_check", "Transcript check", "A few words need you.")
    _raw(env, "3", MEMBER, "omi_health", "Pendant", "The pendant battery is low.")
    _raw(env, "4", MEMBER, "ops_alerting_broken", "Phone alerts are not getting through", long)
    _raw(env, "5", MEMBER, "note", "Bins", "tonight", json.dumps({"open": "calendar"}))  # a creator may name an estate screen
    _raw(env, "6", MEMBER, "note", "Odd", "x", json.dumps({"open": "/people.html"}))     # control: anything else is not a target
    by = {it["text"]: it for it in run(ns.card(PANEL, MEMBER))["items"]}
    assert by["Reminder"]["open"] == "reminder" and by["Transcript check"]["open"] == "checks" and by["Pendant"]["open"] == "settings"
    assert by["Bins"]["open"] == "calendar" and "open" not in by["Odd"] and by["Odd"]["detail"] == "x"
    alert = by["Phone alerts are not getting through"]
    assert "open" not in alert and len(alert["detail"]) > len(alert["meta"])            # no screen for it: the row opens out instead
    # the panel's own card cannot open a member's private screen: there the tap asks for a voice
    wall = {it["text"]: it for it in run(ns.panel_card(PANEL))["items"]}
    assert wall[ns.LOCKED_TEXT]["open"] == "voice" and wall["Pendant"]["open"] == "settings"
    assert set(wall) == {"Pendant", ns.LOCKED_TEXT}                                    # every other kind is inside the locked row


def test_every_row_does_something_on_a_tap_and_control(env, monkeypatch):
    _fake_repass(monkeypatch)
    run(ns.notify_wearer_proposals(MEMBER))
    _raw(env, "1", MEMBER, "note", "Short", "hi")                                      # short, no screen: used to have no tap at all
    _raw(env, "2", MEMBER, "info", "No words", "")
    _raw(env, "3", MEMBER, "omi_health", "Pendant", "The pendant battery is low.")
    _raw(env, "4", MEMBER, "ops_alerting_broken", "Phone alerts are not getting through", "short")
    for frame, n in ((run(ns.card(PANEL, MEMBER)), 5), (run(ns.panel_card(PANEL)), 2)):
        assert len(frame["items"]) == n
        for it in frame["items"]:
            assert bool(it.get("open")) != bool(it.get("detail")), it["text"]           # exactly one of: a screen / the mic, or its words
    by = {it["text"]: it for it in run(ns.card(PANEL, MEMBER))["items"]}
    assert by["Short"]["detail"] == "hi" and by["No words"]["detail"] == "No words"    # control: a row with a screen keeps the screen
    assert by["Pendant"]["open"] == "settings" and "detail" not in by["Pendant"]


def test_one_clear_takes_the_whole_sync_backlog_not_a_read_window_and_control(env, monkeypatch):
    for i in range(55):
        _raw(env, f"n{i:03d}", MEMBER, "note", f"Note {i}", "m")
    for i in range(130):                                                               # newest, and far past any 50-row read
        _raw(env, f"s{i:03d}", MEMBER, "omi_sync", "Pendant synced", "I've synced 2 recordings from your pendant.")
    _raw(env, "so", OTHER, "omi_sync", "Pendant synced", "I've synced 1 recording from your pendant.")
    c = _client(monkeypatch, {"user_id": MEMBER, "role": "user"}, at_panel=False)
    frame = c.post("/api/panel/notifications/open", json={"panel_id": PANEL}).json()
    (sync,) = [it for it in frame["items"] if it["text"] == "Pendant synced"]          # folded by kind in SQL: counted over the
    assert "(and 129 earlier)" in sync["meta"] and len(frame["items"]) == ns.MAX_CARD  # whole table, and the notes still get rows
    h = {"X-Panel-Card": frame["card_token"]}
    assert c.post("/api/panel/notifications/act", json={"item": sync["id"], "action": "done"}, headers=h).json() == {"ok": True}
    left = dict(env.rows("SELECT type, COUNT(*) FROM notifications WHERE user_id = ? AND delivered = 0 GROUP BY type", (MEMBER,)))
    assert left == {"note": 55}                                                        # every sync row, and control: only that kind
    assert run(ns.unread_count(OTHER)) == 1                                            # control: and only that member's
    again = c.post("/api/panel/notifications/open", json={"panel_id": PANEL}).json()
    assert not [it for it in again["items"] if it["text"] == "Pendant synced"]         # it does not come back


def test_clear_all_is_one_update_past_every_cap_and_controls(env, monkeypatch):
    _fake_repass(monkeypatch)
    run(ns.notify_wearer_proposals(MEMBER))
    for i in range(520):                                                               # past the panel read's 500
        _raw(env, f"h{i:03d}", MEMBER, "omi_health", "Pendant", "The pendant battery is low.")
    for i in range(520):                                                               # newer rows the panel may not clear fill any window
        _raw(env, f"r{i:03d}", OTHER, "reminder", "Reminder", "collect the purple parcel")
    _raw(env, "ops", MEMBER, "ops_alerting_broken", "Phone alerts are not getting through", "Telegram is refusing the sign-in.")
    _raw(env, "tc", MEMBER, "transcript_check", "Transcript check", "A few words need you.")
    _raw(env, "hs", MEMBER, "omi_health", "Pendant", "private", json.dumps({"sensitive": True}))
    _raw(env, "hg", "guest", "omi_health", "Pendant", "a guest row")
    k = _client(monkeypatch, GUEST, at_panel=True)
    kf = k.post("/api/panel/notifications/open", json={}).json()
    out = k.post("/api/panel/notifications/act", json={"item": "*", "action": "clear_all"}, headers={"X-Panel-Card": kf["card_token"]}).json()
    assert out == {"ok": True, "cleared": 520}                                         # every device notice, not the first 500 rows read
    left = {r[0] for r in env.rows("SELECT id FROM notifications WHERE delivered = 0 AND type <> 'reminder'")}
    # controls: a member's voice ask and transcript check, the owner alert, a sensitive row and a guest's row are all untouched
    assert {"ops", "tc", "hs", "hg"} <= left and len(left) == 5
    assert env.rows("SELECT COUNT(*) FROM notifications WHERE delivered = 0 AND type = 'reminder'")[0][0] == 520
    m = _client(monkeypatch, {"user_id": OTHER, "role": "user"}, at_panel=False)       # a member's own Clear all: all 520 of theirs
    mf = m.post("/api/panel/notifications/open", json={"panel_id": PANEL}).json()
    assert m.post("/api/panel/notifications/act", json={"item": "*", "action": "clear_all"}, headers={"X-Panel-Card": mf["card_token"]}).json()["cleared"] == 520
    assert run(ns.unread_count(OTHER)) == 0 and run(ns.unread_count(MEMBER)) == 4      # control: MEMBER's four are still theirs


def test_the_panel_shows_one_uncounted_private_row_for_every_ask_and_alert_and_control(env, monkeypatch):
    """PRIVACY: at the panel nobody is identified, so a member's asks (confirm this voice, the transcript check) and the owner
    alert are inside the ONE "Some are private" row - none of their titles or words, no count, however many wait - and its tap
    opens the mic. Negative control run 2026-11-28: ``panel_card`` showing ``wearer_confirm`` / ``transcript_check`` /
    ``ops_alerting_broken`` rows again (the three kinds added back to the shown set) -> titles on the card, red here. In-test
    controls: the device notice is in words with Clear, and the member's own card still shows every one of them."""
    _fake_repass(monkeypatch)
    wid = run(ns.notify_wearer_proposals(MEMBER))
    private = {wid}
    for i in range(3):                                                                 # several of each, for two members
        for who in (MEMBER, OTHER):
            _raw(env, f"tc{i}{who}", who, "transcript_check", "Transcript check", "A few words from last night need you.")
            _raw(env, f"ops{i}{who}", who, "ops_alerting_broken", "Phone alerts are not getting through", "Telegram is refusing the sign-in.")
            _raw(env, f"wc{i}{who}", who, ns.WEARER_TYPE, ns.WEARER_TITLE, ns.WEARER_MESSAGE, json.dumps({"proposals": [f"q{i}"]}))
            private |= {f"tc{i}{who}", f"ops{i}{who}", f"wc{i}{who}"}
    _raw(env, "h1", MEMBER, "omi_health", "Pendant", "The pendant battery is low.")
    k = _client(monkeypatch, GUEST, at_panel=True)
    frame = k.post("/api/panel/notifications/open", json={}).json()
    text = json.dumps(frame)
    assert [it["text"] for it in frame["items"]] == ["Pendant", ns.LOCKED_TEXT]        # exactly one private row for all nineteen
    locked = frame["items"][1]
    assert locked == {"id": "locked", "text": ns.LOCKED_TEXT, "meta": ns.LOCKED_META, "open": "voice", "actions": []}
    assert frame["more"] == 0 and frame["more_label"] == "" and not any(ch.isdigit() for ch in locked["text"] + locked["meta"])   # no count
    for words in (ns.WEARER_TITLE, ns.WEARER_MESSAGE, "Transcript check", "last night need you", "Phone alerts", "refusing the sign-in",
                  "voice", LINE, MEMBER, OTHER):
        assert words not in text.replace(ns.LOCKED_META, "").replace('"open": "voice"', ""), words
    held = prc._CARDS[frame["card_token"]].items
    assert [v["ref"] for v in held.values()] == ["h1"]                                 # only the device notice can be acted on at all
    h = {"X-Panel-Card": frame["card_token"]}
    assert k.post("/api/panel/notifications/act", json={"item": "locked", "action": "done"}, headers=h).status_code == 404
    assert k.post("/api/panel/notifications/act", json={"item": "*", "action": "clear_all"}, headers=h).json()["cleared"] == 1
    assert {r[0] for r in env.rows("SELECT id FROM notifications WHERE delivered = 0")} == private
    # with ONLY private kinds waiting the card is the one row alone, the same row for one waiting as for nineteen
    assert [it["id"] for it in k.post("/api/panel/notifications/open", json={}).json()["items"]] == ["locked"]
    # controls: the device notice was in words and the panel's to clear; the member's own card names every ask and offers Not now
    assert frame["items"][0]["meta"] == ns.PANEL_DEVICE_TEXT["omi_health"][1] and frame["items"][0]["actions"] == [{"key": "done", "label": "Clear"}]
    mine = run(ns.card(PANEL, MEMBER))
    titles = [it["text"] for it in mine["items"]]
    assert "Transcript check" in titles and "Phone alerts are not getting through" in titles
    ask = next(it for it in mine["items"] if it["text"] == ns.WEARER_TITLE)
    assert [a["key"] for a in ask["actions"]] == ["me", "not_me", "clear"]


# ZOE_NOTIFICATIONS_PANEL_TOUCH off must be main. This is what main 75046b677 answered for the rows ``_main_rows`` writes, captured
# by running that scenario in a ``git archive`` export of 75046b677 (never from this branch): every unread row counts and is
# listed (the three reminder receipts too), and the three pendant-sync rows are three rows, each with "Done".
_MAIN_ORDER = [["nt0", "note"], ["sy2", "omi_sync"], ["sy1", "omi_sync"], ["sy0", "omi_sync"], ["rc2", "reminder_acknowledged"],
               ["rc1", "reminder_snoozed"], ["rc0", "reminder_created"]]
_MAIN_ROWS = [("A note", "the demo bar is open"), ("Pendant synced", "3 new recordings"), ("Pendant synced", "2 new recordings"),
              ("Pendant synced", "1 new recordings")] + [("Reminder Created", "Reminder added: water the womble")] * 3
MAIN_75046B677 = {
    "kiosk_dot_receipts_only": True, "unread": _MAIN_ORDER, "unread_count": 7, "inbox_notify": 7,
    "card": {"panel_id": "panel-1", "member_id": "member-a", "kind": "notifications", "private": True, "title": "Notifications",
             "subtitle": "", "more": 0, "more_label": "", "empty": "No new notifications.", "endpoint": "/api/panel/notifications",
             "items": [{"id": f"n{i + 1}", "text": t, "meta": m, "actions": [{"key": "done", "label": "Done"}]}
                       for i, (t, m) in enumerate(_MAIN_ROWS)]},
    "reg": {f"n{i + 1}": {"type": "note", "ref": nid} for i, (nid, _) in enumerate(_MAIN_ORDER)},
    # The COMPLETE inbox answers (every key, every value - the page's poll reads all of them), captured 2026-12-06 the same way from
    # a ``git archive`` export of main f3ece98a0 (which has no ZOE_NOTIFICATIONS_PANEL_TOUCH at all); the keys above matched too.
    "inbox_guest_receipts_only": {"count": 0, "enabled": False, "notify_any": True, "quiet": False, "top": None},
    "inbox_guest_end": {"count": 0, "enabled": False, "notify_any": True, "quiet": False, "top": None},
    "inbox_member_end": {"count": 0, "enabled": False, "notify": 7, "quiet": False, "top": None},
}


def r_inbox(who):
    from routers import proactive as r
    return r.pending_inbox(who)


def _main_rows(env):
    """The capture scenario, line for line: three receipts, three pendant-sync rows, one note; what the stores answer for them."""
    from routers import proactive as r

    def raw(nid, type_, title, message, data, at):
        env.conn.execute("INSERT INTO notifications (id, user_id, type, title, message, data, delivered, created_at) VALUES (?,?,?,?,?,?,0,?)",
                         (nid, MEMBER, type_, title, message, data, f"2026-11-28T10:00:{at:02d}+00:00"))
        env.conn.commit()
    out = {}
    for i, t in enumerate(("reminder_created", "reminder_snoozed", "reminder_acknowledged")):
        raw(f"rc{i}", t, "Reminder Created", "Reminder added: water the womble", "{}", i)
    out["inbox_guest_receipts_only"] = run(r.pending_inbox(GUEST))                 # the whole answer, not one key of it
    out["kiosk_dot_receipts_only"] = out["inbox_guest_receipts_only"].get("notify_any")
    for i in range(3):
        raw(f"sy{i}", "omi_sync", "Pendant synced", f"{i + 1} new recordings", json.dumps({"count": i + 1}), 10 + i)
    raw("nt0", "note", "A note", "the demo bar is open", "{}", 20)
    out["unread"] = [[n["id"], n["type"]] for n in run(ns.unread(MEMBER, limit=50))]
    out["unread_count"] = run(ns.unread_count(MEMBER))
    out["inbox_notify"] = run(r.pending_inbox({"user_id": MEMBER, "role": "user"})).get("notify")
    out["inbox_guest_end"] = run(r.pending_inbox(GUEST))
    out["inbox_member_end"] = run(r.pending_inbox({"user_id": MEMBER, "role": "user"}))
    frame = run(ns.card(PANEL, MEMBER))
    out["reg"] = prc._CARDS[frame.pop("card_token")].items
    out["card"] = frame
    return out


def test_touch_flag_off_answers_what_main_answers_for_receipts_and_repeated_sync_rows_and_control(env, monkeypatch):
    """Flag off = main 75046b677 for the member's unread rows, count (the spoken tail's number), dot, card and what a tap may
    touch. Negative controls run 2026-11-28, each red here: ``_receipts_out`` returning the filter always (count 4, not 7);
    ``card`` without its ``_card_flag_off`` branch (one folded "Clear" row); ``act`` taking "clear" / a folded kind with the flag
    off; the router's ``clear_all`` without ``touch_enabled()``. In-test control: the same rows with the flag on differ."""
    monkeypatch.setenv("ZOE_NOTIFICATIONS_PANEL_TOUCH", "off")
    got = _main_rows(env)
    for key in ("inbox_guest_receipts_only", "inbox_guest_end", "inbox_member_end"):   # named first, so a failure says which answer
        assert got[key] == MAIN_75046B677[key], key
    assert got == MAIN_75046B677
    # a card minted while the flag was on does not keep the new acts once it is off: main knew no "Not now", no whole-kind clear
    with pytest.raises(ns.ActError) as exc:
        run(ns.act(MEMBER, {"type": "wearer", "ref": "p1", "nid": "x", "batch": []}, "clear"))
    assert exc.value.status == 400
    assert run(ns.act(MEMBER, {"type": "note", "ref": "sy2", "kind": "omi_sync"}, "done")) == {"ok": True}
    assert run(ns.unread_count(MEMBER)) == 6                                           # the one row, not the whole kind
    c = _client(monkeypatch, {"user_id": MEMBER, "role": "user"}, at_panel=False)
    tok = run(ns.card(PANEL, MEMBER))["card_token"]
    assert c.post("/api/panel/notifications/act", json={"item": "*", "action": "clear_all"}, headers={"X-Panel-Card": tok}).status_code == 404
    assert run(ns.unread_count(MEMBER)) == 6
    # control: the same rows with the flag on are NOT what main answered (so the comparison above can fail)
    monkeypatch.setenv("ZOE_NOTIFICATIONS_PANEL_TOUCH", "on")
    env.conn.execute("DELETE FROM notifications")
    prc.reset()
    on = _main_rows(env)
    assert on["unread_count"] == 4 and on["kiosk_dot_receipts_only"] is False and len(on["card"]["items"]) == 2
    assert on["card"]["clear_all"] == "Clear all" and on != MAIN_75046B677
    assert on["inbox_member_end"] != MAIN_75046B677["inbox_member_end"]                 # the whole-answer comparison can fail too
    # control for the pinned clock: the same poll in quiet hours answers ``quiet: true``, so the pin is what the comparison rests on
    monkeypatch.setitem(QUIET_NOW, "quiet", True)
    assert run(r_inbox(GUEST))["quiet"] is True


def test_touch_flag_off_a_card_tap_is_mains_authorize_alone_and_control(env, monkeypatch):
    """ZOE_NOTIFICATIONS_PANEL_TOUCH off: a tap on a card runs main's ``authorize()`` and nothing before it - no ``peek()`` (a second
    registry lookup and a clock check main never made) - and the flag is read ONCE for the whole request (the card check, the tap
    and ``act`` share it). NEGATIVE CONTROL run 2026-12-06: ``_prc.peek(token)`` ungated in ``_require_card`` -> red here (the
    sequence is peek, authorize). In-test control: the same tap with the flag on does peek first."""
    seed(2)
    calls: list = []
    reads: list = []
    real_peek, real_authorize, real_touch = prc.peek, prc.authorize, ns.touch_enabled

    def peek(*a, **k):
        calls.append("peek")
        return real_peek(*a, **k)

    def authorize(*a, **k):
        calls.append("authorize")
        return real_authorize(*a, **k)

    def touch_enabled():
        reads.append(1)
        return real_touch()
    monkeypatch.setattr(prc, "peek", peek)
    monkeypatch.setattr(prc, "authorize", authorize)
    monkeypatch.setattr(ns, "touch_enabled", touch_enabled)
    c = _client(monkeypatch, {"user_id": MEMBER, "role": "user"}, at_panel=False)
    monkeypatch.setenv("ZOE_NOTIFICATIONS_PANEL_TOUCH", "off")
    tok = run(ns.card(PANEL, MEMBER))["card_token"]
    calls.clear()
    reads.clear()
    assert c.post("/api/panel/notifications/act", json={"item": "n1", "action": "done"}, headers={"X-Panel-Card": tok}).json() == {"ok": True}
    assert calls == ["authorize"]                                                      # main's sequence, exactly
    assert len(reads) == 1                                                             # one flag read for the whole tap
    monkeypatch.setenv("ZOE_NOTIFICATIONS_PANEL_TOUCH", "on")                          # control: flag on, unchanged behaviour
    tok = run(ns.card(PANEL, MEMBER))["card_token"]
    calls.clear()
    assert c.post("/api/panel/notifications/act", json={"item": "n1", "action": "done"}, headers={"X-Panel-Card": tok}).json() == {"ok": True}
    assert calls == ["peek", "authorize"]
    assert run(ns.unread_count(MEMBER)) == 0
    # The inbox poll, as a member and as the kiosk: ONE flag read per poll (the handler reads it and passes it down to the count, the
    # kiosk boolean and ``notify_touch``), and the answer is still main's captured one. NEGATIVE CONTROL run 2026-12-06:
    # ``unread_count`` without the pass-down (``_receipts_out()``) -> the member poll reads it twice, red here.
    from routers import proactive as r
    env.conn.execute("DELETE FROM notifications")
    env.conn.commit()
    prc.reset()
    monkeypatch.setenv("ZOE_NOTIFICATIONS_PANEL_TOUCH", "off")
    _main_rows(env)
    member = {"user_id": MEMBER, "role": "user"}
    for who, key in ((member, "inbox_member_end"), (GUEST, "inbox_guest_end")):
        reads.clear()
        assert run(r.pending_inbox(who)) == MAIN_75046B677[key], key
        assert len(reads) == 1, (key, len(reads))
    monkeypatch.setenv("ZOE_NOTIFICATIONS_PANEL_TOUCH", "on")                          # control: flag on, the behaviour as before
    for who, key, want in ((member, "inbox_member_end", {"notify": 4, "notify_touch": True}), (GUEST, "inbox_guest_end", {"notify_touch": True})):
        reads.clear()
        assert run(r.pending_inbox(who)) == {**MAIN_75046B677[key], **want}, key
        assert len(reads) == 1, (key, len(reads))


def test_the_spoken_pull_counts_what_the_card_shows_and_flag_off_is_mains_and_control(env, monkeypatch):
    """Touch ON: "what's up?" says the number the card SHOWS - three pendant-sync notices are ONE folded row, so three syncs and one
    note are "two" (``card_rows``, the one folding the card itself uses). Touch OFF: main's count (every unread row: "four") and the
    folding helper is never called. NEGATIVE CONTROL run 2026-12-06: ``_touch_pull`` counting the raw rows -> "four" with touch on,
    red here."""
    for i in range(3):
        _raw(env, f"sy{i}", MEMBER, "omi_sync", "Pendant synced", f"{i + 1} new recordings")
    seed(1)
    ctx = {"scope_user": MEMBER, "panel_id": PANEL}
    monkeypatch.setenv("ZOE_NOTIFICATIONS_PANEL_TOUCH", "on")
    assert run(ns.pull_addendum(MEMBER, "voice", ctx, alone=True)) == "You have two notifications on the screen."
    assert len(env.pushed[-1][2]["items"]) == 2                                       # the card shows the same two
    folded: list = []
    real = ns.card_rows

    async def spy(uid):
        folded.append(uid)
        return await real(uid)
    monkeypatch.setattr(ns, "card_rows", spy)
    monkeypatch.setenv("ZOE_NOTIFICATIONS_PANEL_TOUCH", "off")
    assert run(ns.pull_addendum(MEMBER, "voice", ctx, alone=True)) == "You have four notifications on the screen."   # main's count
    assert len(env.pushed[-1][2]["items"]) == 4 and folded == []                      # main's card; the folding never ran
    monkeypatch.setenv("ZOE_NOTIFICATIONS_PANEL_TOUCH", "on")                          # control: the spy sees the folding when on
    assert run(ns.pull_addendum(MEMBER, "voice", ctx, alone=False)) == "And two notifications on the screen." and folded


def _flag_reads(monkeypatch) -> list:
    """A spy on THE flag reader (``notifications_store.touch_enabled``): every read of ZOE_NOTIFICATIONS_PANEL_TOUCH appends one."""
    reads: list = []
    real = ns.touch_enabled

    def spy():
        reads.append(1)
        return real()
    monkeypatch.setattr(ns, "touch_enabled", spy)
    return reads


# Every request path the touch flag reaches. Each entry sets its scene up (outside the count) and returns the request itself plus how
# many flag reads it may make with the flag OFF: one, or none where main's path never needs the flag (/pending without ``panel``,
# which the flag-off page never sends). The wearer creator runs inside the inbox and pull paths (proposals waiting).
def _scene_inbox_member(env, monkeypatch):
    from routers import proactive as r
    _fake_repass(monkeypatch)
    seed(1)
    return (lambda: run(r.pending_inbox({"user_id": MEMBER, "role": "user"}))), 1


def _scene_inbox_kiosk(env, monkeypatch):
    from routers import proactive as r
    _fake_repass(monkeypatch)                                                          # the household refresh runs (pendant on)
    env.conn.execute("CREATE TABLE omi_wearer_samples (user_id TEXT, status TEXT)")
    env.conn.execute("INSERT INTO omi_wearer_samples VALUES (?, 'proposed')", (MEMBER,))
    seed(1, member=OTHER)
    return (lambda: run(r.pending_inbox(GUEST))), 1


def _scene_pending(panel):
    def scene(env, monkeypatch):
        from routers import notifications as rn

        async def allowed(*a, **k):
            return None
        monkeypatch.setattr(rn, "require_feature_access", allowed)
        return (lambda: run(rn.get_pending_notifications(panel=panel, user={"user_id": MEMBER, "role": "user"}, db=env))), int(panel)
    return scene


def _scene_open(env, monkeypatch):
    c = _client(monkeypatch, {"user_id": MEMBER, "role": "user"}, at_panel=False)
    return (lambda: c.post("/api/panel/notifications/open", json={"panel_id": PANEL})), 1


def _scene_act(action, item):
    def scene(env, monkeypatch):
        seed(2)
        c = _client(monkeypatch, {"user_id": MEMBER, "role": "user"}, at_panel=False)
        tok = run(ns.card(PANEL, MEMBER))["card_token"]
        return (lambda: c.post("/api/panel/notifications/act", json={"item": item, "action": action}, headers={"X-Panel-Card": tok})), 1
    return scene


def _scene_pull(env, monkeypatch):
    _fake_repass(monkeypatch)
    seed(1)
    return (lambda: run(ns.pull_addendum(MEMBER, "voice", {"scope_user": MEMBER, "panel_id": PANEL}, alone=True))), 1


def _scene_push_card(env, monkeypatch):
    seed(2)
    return (lambda: run(ns.push_card(PANEL, MEMBER))), 1


ONE_READ_SCENES = {
    "inbox poll, member": _scene_inbox_member, "inbox poll, kiosk": _scene_inbox_kiosk,
    "GET /pending": _scene_pending(False), "GET /pending?panel=1": _scene_pending(True),
    "POST /open": _scene_open, "card act (Done)": _scene_act("done", "n1"), "card act (clear_all)": _scene_act("clear_all", "*"),
    "voice pull (what's up)": _scene_pull, "card push (voice)": _scene_push_card,
}


@pytest.mark.parametrize("scene", sorted(ONE_READ_SCENES))
def test_touch_flag_off_one_flag_read_per_request(env, monkeypatch, scene):
    """ZOE_NOTIFICATIONS_PANEL_TOUCH off: each request path reads the flag at most ONCE (the handler reads it and hands the boolean
    down). Control: the same spy counts 2+ when a pass-down is removed (run 2026-12-06 on ``unread_count``, see the test above)."""
    monkeypatch.setenv("ZOE_NOTIFICATIONS_PANEL_TOUCH", "off")
    go, expected = ONE_READ_SCENES[scene](env, monkeypatch)
    reads = _flag_reads(monkeypatch)
    go()
    assert len(reads) == expected, (scene, len(reads))


def test_touch_flag_off_the_press_route_looks_up_no_caller_and_reads_no_body_and_control(env, monkeypatch):
    """Off, POST /open answers 404 before anything of the route runs: no caller lookup and no body read (main has no such route).
    In-test controls: flag on, a malformed body is still a 422 and a good one is used."""
    from routers import notifications as rn
    looked: list = []
    c = _client(monkeypatch, GUEST, at_panel=True)
    c.app.dependency_overrides[rn._caller] = lambda: (looked.append(1), GUEST)[1]
    monkeypatch.setenv("ZOE_NOTIFICATIONS_PANEL_TOUCH", "off")
    r = c.post("/api/panel/notifications/open", content=b"{not json", headers={"Content-Type": "application/json"})
    assert (r.status_code, r.json()) == (404, {"detail": "Not Found"}) and looked == []
    monkeypatch.setenv("ZOE_NOTIFICATIONS_PANEL_TOUCH", "on")
    assert c.post("/api/panel/notifications/open", content=b"{not json", headers={"Content-Type": "application/json"}).status_code == 422
    assert c.post("/api/panel/notifications/open", json={"panel_id": 5}).status_code == 422
    assert c.post("/api/panel/notifications/open", json={"panel_id": PANEL}).status_code == 200 and looked
    assert c.post("/api/panel/notifications/open").status_code == 200                 # no body at all, as before


def test_touch_flag_off_a_cleared_voice_ask_is_asked_again_as_on_main_and_control(env, monkeypatch):
    """Main asked again when the open batch changed after a clear; "cleared stays cleared" is the flag's. Negative control run
    2026-11-28: ``notify_wearer_proposals`` reading ``_asked_proposals`` with the flag off -> None here, red."""
    monkeypatch.setenv("ZOE_NOTIFICATIONS_PANEL_TOUCH", "off")
    _fake_repass(monkeypatch, props=("p1", "p2"))
    first = run(ns.notify_wearer_proposals(MEMBER))
    assert first and run(ns.mark_read(MEMBER, first, "later"))
    _fake_repass(monkeypatch, props=("p1",))                                           # the batch shrank
    again = run(ns.notify_wearer_proposals(MEMBER))
    assert again and again != first
    monkeypatch.setenv("ZOE_NOTIFICATIONS_PANEL_TOUCH", "on")                          # control: flag on, the shrunk batch is not re-asked
    assert run(ns.mark_read(MEMBER, again, "later"))
    assert run(ns.notify_wearer_proposals(MEMBER)) is None


SENSITIVE_FORMS = ['{"sensitive": 1}', '{"sensitive": "true"}', '{"sensitive": true}', '{"sensitive":true}', '{"Sensitive": true, "sensitive": 2}',
                   '{"kind": "low", "sens\\u0069tive": true}',                         # an escaped key json reads as "sensitive"
                   'not json at all', '{"kind": "low", "sensi', '{"kind": tru}', '[1, 2]', '"words"']


@pytest.mark.parametrize("payload", SENSITIVE_FORMS)
def test_every_truthy_or_unreadable_sensitive_payload_is_kept_off_the_panel_and_control(env, monkeypatch, payload):
    """PRIVACY: a row is the panel's to show or clear only when its payload provably carries no ``sensitive`` - every truthy form
    (1, "true", true, no space) and a payload that cannot be read as an object (malformed, cut short) count as sensitive, for
    the card, for Clear on a folded row and for Clear all. Negative controls run 2026-11-28, each red here: ``_PLAIN`` back to
    the literal ``'%"sensitive": true%'`` with ``_sealed`` returning False (1 / "true" / malformed shown and cleared);
    ``_clear_plain`` not re-reading with ``_sealed`` (the escaped key and ``{"kind": tru}`` cleared); ``panel_card`` not dropping
    ``sealed`` rows (the same two shown). In-test control: the plain rows beside it are shown and cleared."""
    _raw(env, "hs", MEMBER, "omi_health", "Pendant", "private pendant line", payload)
    _raw(env, "ss", MEMBER, "omi_sync", "Pendant synced", "private sync line", payload)
    _raw(env, "h1", MEMBER, "omi_health", "Pendant", "The pendant battery is low.", json.dumps({"kind": "low"}))
    _raw(env, "s1", MEMBER, "omi_sync", "Pendant synced", "one new recording", json.dumps({"count": 1}))
    _raw(env, "h0", MEMBER, "omi_health", "Pendant", "The pendant is nearly full.", None)       # control: no payload at all is plain
    k = _client(monkeypatch, GUEST, at_panel=True)
    frame = k.post("/api/panel/notifications/open", json={}).json()
    text = json.dumps(frame)
    assert "private pendant line" not in text and "private sync line" not in text and "earlier" not in text
    assert [it["text"] for it in frame["items"]].count("Pendant") == 2 and "Pendant synced" in text   # control: the plain rows are there
    held = prc._CARDS[frame["card_token"]].items
    assert sorted(v["ref"] for v in held.values()) == ["h0", "h1", "s1"]
    h = {"X-Panel-Card": frame["card_token"]}
    sync = next(it for it in frame["items"] if it["text"] == "Pendant synced")
    assert k.post("/api/panel/notifications/act", json={"item": sync["id"], "action": "done"}, headers=h).json() == {"ok": True}
    assert k.post("/api/panel/notifications/act", json={"item": "*", "action": "clear_all"}, headers=h).json() == {"ok": True, "cleared": 2}
    assert {r[0] for r in env.rows("SELECT id FROM notifications WHERE delivered = 0")} == {"hs", "ss"}


def test_a_false_or_absent_sensitive_key_is_not_hidden_by_the_python_reading_and_the_sql_only_errs_closed():
    """``_sealed`` is ``is_sensitive``'s truthiness plus fail-closed on an unreadable payload; ``_PLAIN`` (text SQL, one reading on
    Postgres and SQLite) may only ever be STRICTER. Negative control run 2026-11-28: ``_sealed`` returning False on ValueError."""
    for raw, sealed in [(None, False), ("", False), ("{}", False), ('{"sensitive": false}', False), ('{"sensitive": 0}', False),
                        ('{"sensitive": null}', False), ('{"sensitive": ""}', False), ('{"sensitive": 1}', True),
                        ('{"sensitive": "true"}', True), ('{"sensitive": true}', True), ("{oops", True), ("[]", True), ("7", True)]:
        assert ns._sealed(raw) is sealed, raw
        if not sealed and raw:
            assert ns.is_sensitive({"data": json.loads(raw)}) is False
    con = sqlite3.connect(":memory:")
    plain = lambda raw: bool(con.execute(f"SELECT {ns._PLAIN.replace('data', '?')}", (raw,) * ns._PLAIN.count("data")).fetchone()[0])  # noqa: E731
    assert plain(None) and plain("") and plain("{}") and plain('{"count": 2}')
    for raw in SENSITIVE_FORMS[:5] + ['{"sensitive": false}', "not json at all", '{"kind": "low", "sensi', "[1, 2]"]:
        assert not plain(raw), raw


def _member_create(monkeypatch, env, member):
    """The REAL ``POST /api/notifications/`` create route as ``member``: any type, title and message it likes."""
    from fastapi import FastAPI
    from fastapi.testclient import TestClient
    from auth import get_current_user
    from database import get_db
    from routers import notifications as rn

    async def no_gate(*a, **k):
        return None

    async def no_broadcast(*a, **k):
        return None
    monkeypatch.setattr(rn, "require_feature_access", no_gate)
    monkeypatch.setattr(rn.broadcaster, "broadcast", no_broadcast)
    app = FastAPI()
    app.include_router(rn.router)
    app.dependency_overrides[get_current_user] = lambda: {"user_id": member, "role": "user"}
    app.dependency_overrides[get_db] = lambda: env
    return TestClient(app)


def test_a_member_written_device_row_puts_only_fixed_words_on_the_panel_and_control(env, monkeypatch):
    """PRIVACY: the create route lets a member post ANY type with any words, so the type is no proof the text is fixed. The
    panel's card says only the fixed words of each device kind (``PANEL_DEVICE_TEXT``) and never reads a stored title or
    message. Negative control run 2026-11-28: ``panel_card`` rendering device rows with ``_note_item`` (the stored words) again
    -> the posted words on the kiosk, red here. In-test control: the member's own card still shows the words they posted."""
    m = _member_create(monkeypatch, env, MEMBER)
    for t in ns.PANEL_DEVICE_TYPES:
        r = m.post("/api/notifications/", json={"type": t, "title": f"zebra title {t}", "message": f"the violet secret {t}"})
        assert r.status_code == 200, r.text
    frame = _client(monkeypatch, GUEST, at_panel=True).post("/api/panel/notifications/open", json={}).json()
    text = json.dumps(frame)
    assert "zebra" not in text and "violet secret" not in text
    shown = sorted((it["text"], it["meta"]) for it in frame["items"])
    assert shown == sorted(ns.PANEL_DEVICE_TEXT.values()) and all(it["open"] == "settings" for it in frame["items"])
    mine = json.dumps(run(ns.card(PANEL, MEMBER)))                                     # control: the member's own card keeps them
    assert all(f"violet secret {t}" in mine for t in ns.PANEL_DEVICE_TYPES)


def test_the_private_row_is_decided_over_the_whole_table_not_the_rows_read_and_control(env, monkeypatch):
    """PRIVACY / honesty: the "Some are private" row is decided by its own query, so 600 newer device notices (more than the
    card's 500-row read) cannot hide one older private row. Negative control run 2026-11-28: the decision back to "any
    non-device row among the rows read" -> no locked row, red here. In-test control: with the private row cleared, no
    locked row is shown."""
    _raw(env, "old", MEMBER, "reminder", "Reminder", "an older private reminder")
    env.conn.executemany("INSERT INTO notifications (id, user_id, type, title, message, data, delivered, created_at) "
                         "VALUES (?, ?, 'omi_health', 'Pendant', 'x', '{}', 0, ?)",
                         [(f"h{i:04d}", MEMBER, f"2999-01-01T00:{i // 60:02d}:{i % 60:02d}") for i in range(600)])
    env.conn.commit()
    ids = [it["id"] for it in run(ns.panel_card(PANEL))["items"]]
    assert "locked" in ids
    env.conn.execute("UPDATE notifications SET delivered = 1 WHERE id = 'old'")
    env.conn.commit()
    assert "locked" not in [it["id"] for it in run(ns.panel_card(PANEL))["items"]]   # control


def test_a_press_announces_a_folded_kind_by_kind_past_any_read_window_and_control(env, monkeypatch):
    """VOICE PATH: a folded row (``omi_sync``) stands for its whole backlog and its Clear takes the whole kind, so a press marks
    the WHOLE kind announced - all 600 here, past the old 500-row read. Negative control run 2026-11-28: ``shown_ids`` reading
    the kind from ``unread(member, limit=500)`` again -> 100 rows not announced, red here. In-test control: a row of another
    kind past the card's cap is NOT announced."""
    env.conn.executemany("INSERT INTO notifications (id, user_id, type, title, message, data, delivered, created_at) "
                         "VALUES (?, ?, 'omi_sync', 'Pendant synced', 'x', '{}', 0, ?)",
                         [(f"s{i:04d}", MEMBER, f"2999-01-01T00:{i // 60:02d}:{i % 60:02d}") for i in range(600)])
    for i in range(9):
        _raw(env, f"n{i}", MEMBER, "note", f"Note {i}", "words")
    c = _client(monkeypatch, {"user_id": MEMBER, "role": "user"}, at_panel=False)
    frame = c.post("/api/panel/notifications/open", json={"panel_id": PANEL}).json()
    assert len(frame["items"]) == ns.MAX_CARD
    told = ns.ANNOUNCED[MEMBER]
    assert {f"s{i:04d}" for i in range(600)} <= told
    assert {f"n{i}" for i in range(9)} - told                                          # control: a note past the cap is still untold


def test_panel_clear_all_leaves_a_guest_principal_whose_role_is_not_guest_and_control(env, monkeypatch):
    """The panel's Clear all uses the card's own owner test (a real account, never a guest sentinel or ``guest-*``), not
    ``users.role`` alone: a device notice owned by ``guest-x1`` (database role 'member') cannot show on the card, so it must
    not be cleared. NEGATIVE CONTROL: drop the ``owner_ok`` argument in ``clear_all`` and the guest-principal row is cleared."""
    env.conn.execute("INSERT INTO users VALUES ('guest-x1', 'G', 'member')")
    env.conn.commit()
    _raw(env, "d1", MEMBER, "omi_health", "Pendant", "The pendant battery is low.")
    _raw(env, "d2", "guest-x1", "omi_health", "Pendant", "The pendant battery is low.")
    k = _client(monkeypatch, GUEST, at_panel=True)
    kf = k.post("/api/panel/notifications/open", json={}).json()
    out = k.post("/api/panel/notifications/act", json={"item": "*", "action": "clear_all"}, headers={"X-Panel-Card": kf["card_token"]}).json()
    assert out == {"ok": True, "cleared": 1}
    left = {r[0] for r in env.rows("SELECT id FROM notifications WHERE delivered = 0")}
    assert left == {"d2"}                                  # the real member's notice went; the guest principal's stayed


def test_the_panels_pending_read_leaves_receipts_out_before_the_ten_row_limit_and_control(env, monkeypatch):
    """Eleven newer reminder receipts sit on top of one older row that needs the member. The panel's read (``panel=1``) with
    touch notifications on leaves the receipts out BEFORE ``LIMIT 10``, so the older row is listed; filtered after the limit
    (the old client-side filter) the member saw "No new notifications". Controls, in the test: the same read without ``panel``
    returns ten receipts and not the older row; with the flag off ``panel=1`` changes nothing (main's read)."""
    from routers import notifications as rn

    async def allow(*_a, **_k):
        return None

    monkeypatch.setattr(rn, "require_feature_access", allow)
    env.conn.execute("INSERT INTO notifications (id, user_id, type, title, message, delivered, created_at) VALUES "
                     "('old-1', ?, 'note', 'Needs you', 'm', 0, '2026-01-01T00:00:00')", (MEMBER,))
    for i in range(11):
        env.conn.execute("INSERT INTO notifications (id, user_id, type, title, message, delivered, created_at) VALUES "
                         "(?, ?, 'reminder_created', 'Receipt', 'm', 0, ?)", (f"rc-{i}", MEMBER, f"2026-02-{i + 1:02d}T00:00:00"))
    env.conn.commit()
    env.conn.row_factory = sqlite3.Row                  # the endpoint does ``dict(row)``: the real database returns mapping rows
    me = {"user_id": MEMBER, "role": "user"}

    def ids(**kw):
        return [n["id"] for n in run(rn.get_pending_notifications(user=me, db=env, **kw))["notifications"]]

    monkeypatch.setenv("ZOE_NOTIFICATIONS_PANEL_TOUCH", "on")
    assert ids(panel=True) == ["old-1"]
    plain = ids(panel=False)
    assert len(plain) == 10 and "old-1" not in plain                                   # control: other callers are unchanged
    monkeypatch.setenv("ZOE_NOTIFICATIONS_PANEL_TOUCH", "off")
    assert ids(panel=True) == plain                                                    # flag off: main's read, whatever is asked


def test_a_device_notice_is_not_hidden_by_500_newer_rows_of_other_kinds_and_control(env, monkeypatch):
    """The panel's card shows only device notices, so the device kinds are picked in the query's WHERE, before its 500-row
    limit: 600 newer notes of another kind cannot push one older device notice out of the read. Control run: move the kind
    filter back after the read (drop ``AND type IN (...)`` from ``panel_card``'s query) -> the device notice is missing, red.
    In-test control: with the device notice cleared, the card shows no device row."""
    _raw(env, "dev-old", MEMBER, "omi_health", "Pendant", "x")
    env.conn.executemany("INSERT INTO notifications (id, user_id, type, title, message, data, delivered, created_at) "
                         "VALUES (?, ?, 'note', 'Note', 'x', '{}', 0, ?)",
                         [(f"p{i:04d}", MEMBER, f"2999-01-01T00:{i // 60:02d}:{i % 60:02d}") for i in range(600)])
    env.conn.commit()
    shown = [it["id"] for it in run(ns.panel_card(PANEL))["items"]]
    assert any(i != "locked" for i in shown), shown                                    # the device notice is there
    env.conn.execute("UPDATE notifications SET delivered = 1 WHERE id = 'dev-old'")
    env.conn.commit()
    card = run(ns.panel_card(PANEL))
    assert card is None or all(it["id"] == "locked" for it in card["items"])           # control


def test_touch_flag_off_costs_one_env_read_and_the_master_is_not_read(monkeypatch):
    """Review 6 December: ``touch_enabled()`` reads the TOUCH flag first and short-circuits, so with it off the answer costs exactly
    one environment read - the master ``ZOE_NOTIFICATIONS`` is read only when touch is on. Control run: the old order
    (``enabled() and ...``) -> the master is read too (2 reads)."""
    import notifications_store as ns

    reads: list = []
    real = ns.env_str
    monkeypatch.setattr(ns, "env_str", lambda name, default="": (reads.append(name), real(name, default))[1])

    monkeypatch.setenv("ZOE_NOTIFICATIONS", "on")
    monkeypatch.setenv("ZOE_NOTIFICATIONS_PANEL_TOUCH", "off")
    assert ns.touch_enabled() is False
    assert reads == ["ZOE_NOTIFICATIONS_PANEL_TOUCH"], reads

    reads.clear()
    monkeypatch.setenv("ZOE_NOTIFICATIONS_PANEL_TOUCH", "on")
    assert ns.touch_enabled() is True
    assert reads == ["ZOE_NOTIFICATIONS_PANEL_TOUCH", "ZOE_NOTIFICATIONS"], reads

    reads.clear()
    monkeypatch.setenv("ZOE_NOTIFICATIONS", "off")                      # the master off still turns touch off (same truth table as before)
    assert ns.touch_enabled() is False
    monkeypatch.setenv("ZOE_NOTIFICATIONS_PANEL_TOUCH", "off")
    assert ns.touch_enabled() is False

