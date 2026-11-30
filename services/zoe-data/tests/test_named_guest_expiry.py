"""Named-guest expiry (``ZOE_NAMED_GUEST_EXPIRY``, migration 0082): a guest's recognition ends 30 days after their last recognised
visit unless an adult keeps them forever; an expired guest is an unknown voice and nothing is deleted. Invented names only (``Quinn``).

Negative controls RUN for real (break the code, see the test fail, restore), named per test:
  C1 drop ``_LIVE_SQL`` from ``_lookup``                  -> test_an_expired_guest_is_an_unknown_voice_and_nothing_is_deleted fails
  C2 drop ``_LIVE_SQL`` from ``sync_entries``             -> the same test fails (an expired guest is still fed to the panel)
  C3 drop ``await _slide(guest)`` from ``accept``         -> test_a_recognised_visit_slides_the_date fails
  C4 drop ``AND guest_expires_at IS NOT NULL`` in _slide  -> test_forever_stays_forever fails
  C5 ``_enrol_expiry`` returns None always               -> test_a_new_guest_is_dated_and_a_forever_guest_stays_forever_on_reenrol fails
  C6 the learned INSERT always takes the off branch       -> test_a_learned_guest_is_dated_too fails
  C7 the route skips the adult check                      -> test_only_an_adult_renews_or_keeps_forever fails
"""
from __future__ import annotations

import sqlite3
from datetime import datetime, timedelta, timezone

import pytest
import sqlalchemy as sa

import named_guest_enrol as nge
import named_guest_memory as ngm
import named_guests as ng
from named_guest_support import (  # noqa: F401 - env is a fixture
    DEVICE, MID, OWNER, PANEL, _migrate, add_guest, claim, env, run, unit,
)

pytestmark = pytest.mark.ci_safe

MIG = "0082_named_guest_expiry.py"


def _now():
    return datetime.now(timezone.utc)


def _iso(dt):
    return dt.strftime("%Y-%m-%dT%H:%M:%SZ")


def _path(db) -> str:
    return db.conn.execute("PRAGMA database_list").fetchall()[0][2]


@pytest.fixture
def xenv(env, monkeypatch):
    """The named-guest schema plus 0082, the flag on."""
    _migrate(sa.create_engine(f"sqlite:///{_path(env)}"), MIG)
    monkeypatch.setenv("ZOE_NAMED_GUEST_EXPIRY", "1")
    nge.reset()
    yield env
    nge.reset()


def _set(db, gid, value):
    db.conn.execute("UPDATE learned_voiceprints SET guest_expires_at = ? WHERE people_id = ?", (value, gid))
    db.conn.commit()


def _until(db, gid):
    return db.q("SELECT guest_expires_at FROM learned_voiceprints WHERE people_id = ?", (gid,))[0][0]


def _days_from_now(value) -> float:
    return (datetime.strptime(value, "%Y-%m-%dT%H:%M:%SZ").replace(tzinfo=timezone.utc) - _now()).total_seconds() / 86400


def test_a_guest_before_their_end_date_is_recognised(xenv):
    """Control: C1 / C2 are the same SQL guard; with it present a dated, unexpired guest still matches and is fed."""
    gid = add_guest(xenv)
    _set(xenv, gid, _iso(_now() + timedelta(days=3)))
    g = run(ng.accept(claim(gid, 0.62), DEVICE, member_identified=False))
    assert g is not None and g.name == "Quinn"
    assert [e["guest_id"] for e in run(ng.sync_entries({MID}))] == [gid]
    (row,) = run(ngm.list_for(OWNER))
    assert row["expired"] is False and "prompt" not in row


def test_an_expired_guest_is_an_unknown_voice_and_nothing_is_deleted(xenv):
    """Negative controls C1 (``_lookup`` without ``_LIVE_SQL``: accept returns Quinn) and C2 (``sync_entries`` without it: the feed
    still serves Quinn) were each run and failed this test; restored."""
    gid = add_guest(xenv)
    xenv.conn.execute("INSERT INTO named_guest_turns (id, user_id, people_id, session_id, user_text, reply, created_at) "
                      "VALUES ('t1', ?, ?, 's', 'hello', 'hi', '2026-11-01T00:00:00Z')", (OWNER, gid))
    _set(xenv, gid, _iso(_now() - timedelta(days=1)))
    g = run(ng.accept(claim(gid, 0.9), DEVICE, member_identified=False))
    assert g is None                                              # the server never matches them ...
    assert run(ng.sync_entries({MID})) == []                      # ... and no panel scores them
    ng.bind_turn(g)
    assert "Quinn" not in run(ng.brain_block("guest"))            # the plain guest turn: the restricted, unknown-voice level
    assert xenv.q("SELECT COUNT(*) FROM learned_voiceprints") == [(1,)]       # nothing deleted at expiry
    assert xenv.q("SELECT COUNT(*) FROM named_guest_turns") == [(1,)]
    (row,) = run(ngm.list_for(OWNER))
    assert row["expired"] is True and row["prompt"].startswith("Zoe stopped recognising Quinn's voice on ")
    assert "renew" in row["prompt"] and "remove" in row["prompt"] and "\n" not in row["prompt"]


def test_a_recognised_visit_slides_the_date(xenv, monkeypatch):
    """Negative control C3 (``accept`` without ``await _slide(guest)``) was run: the date stayed 2 days out and this failed; restored.
    Shadow is not a recognised visit (nothing changes in shadow)."""
    gid = add_guest(xenv)
    near = _iso(_now() + timedelta(days=2))
    _set(xenv, gid, near)
    monkeypatch.setenv("ZOE_NAMED_GUESTS", "shadow")
    run(ng.accept(claim(gid, 0.62), DEVICE, member_identified=False))
    assert _until(xenv, gid) == near
    monkeypatch.setenv("ZOE_NAMED_GUESTS", "on")
    assert run(ng.accept(claim(gid, 0.62), DEVICE, member_identified=False)) is not None
    assert 29.9 < _days_from_now(_until(xenv, gid)) <= 30.0
    assert not run(ng.accept(claim(gid, 0.05), DEVICE, member_identified=False))       # a miss (under the bar) never slides
    _set(xenv, gid, near)
    run(ng.accept(claim(gid, 0.05), DEVICE, member_identified=False))
    assert _until(xenv, gid) == near


def test_forever_stays_forever(xenv):
    """Negative control C4 (``_slide`` without ``AND guest_expires_at IS NOT NULL``) was run: the visit dated a forever guest and
    this failed; restored."""
    gid = add_guest(xenv)
    assert _until(xenv, gid) is None                                # 0082 left the row NULL = forever
    assert run(ng.accept(claim(gid, 0.62), DEVICE, member_identified=False)) is not None
    assert _until(xenv, gid) is None
    (row,) = run(ngm.list_for(OWNER))
    assert row["expires_at"] is None and row["expired"] is False


def _enrol(name="Quinn", vec=None):
    import base64

    t = nge.issue_ticket(OWNER, PANEL, name)
    return run(nge.store_profile({"ticket": t, "model_id": MID, "sample_count": 5,
                                  "embedding_base64": base64.b64encode((vec if vec is not None else unit(5)).tobytes()).decode()},
                                 DEVICE))["guest_id"]


def test_a_new_guest_is_dated_and_a_forever_guest_stays_forever_on_reenrol(xenv):
    """Negative control C5 (``_enrol_expiry`` always None) was run: a new guest came out forever and this failed; restored."""
    gid = _enrol()
    assert 29.9 < _days_from_now(_until(xenv, gid)) <= 30.0         # forever is never the default for a new guest
    _set(xenv, gid, _iso(_now() - timedelta(days=5)))
    assert _enrol(vec=unit(6)) == gid and _days_from_now(_until(xenv, gid)) > 29.9    # an adult's re-teach renews an expired guest
    _set(xenv, gid, None)
    assert _enrol(vec=unit(7)) == gid and _until(xenv, gid) is None                  # a guest kept forever stays forever


def test_a_learned_guest_is_dated_too(xenv, monkeypatch):
    """A voice Zoe learned and was told the name of is a NEW guest: dated like an enrolled one. Negative control C6 (the learned
    INSERT always takes the flag-off branch) was run: the print came out NULL and this failed; restored."""
    import named_guest_learning as ngl
    from test_named_guest_learning import T0, near, say, turn

    monkeypatch.setenv("ZOE_GUEST_VOICE_LEARN", "on")
    monkeypatch.setattr(ngl, "_now", lambda: T0 + timedelta(hours=6))
    ngl.bind_ask(False)
    v = unit(36)
    say(v, 6, session="s1")
    say(v, 2, session="s2", start=T0 + timedelta(hours=3))
    named = run(ngl.observe(turn(near(v, 0.85, 77)), DEVICE, session_id="s2", wake=False, text="I'm Quinn",
                            now=T0 + timedelta(hours=3, minutes=3)))
    ngl.bind_ask(False)
    assert named["action"] == "named"
    assert 29.9 < _days_from_now(_until(xenv, named["guest"].person_id)) <= 30.0


def test_only_an_adult_renews_or_keeps_forever(xenv):
    """Negative control C7 (the route without the adult check) was run: the minor's forever went through and this failed; restored."""
    from fastapi import HTTPException
    from routers import voice_tts as vt

    gid = add_guest(xenv)
    _set(xenv, gid, _iso(_now() - timedelta(days=1)))
    kid = {"source": "session", "user_id": "member-kid", "role": "member"}
    with pytest.raises(HTTPException) as e:
        run(vt.voice_guest_expiry(gid, {"keep": "forever"}, OWNER, caller=kid))
    assert e.value.status_code == 403 and _until(xenv, gid) is not None
    adult = {"source": "session", "user_id": OWNER, "role": "admin"}
    out = run(vt.voice_guest_expiry(gid, {"keep": "renew"}, None, caller=adult))
    assert out["ok"] and _days_from_now(_until(xenv, gid)) > 29.9
    assert run(ng.accept(claim(gid, 0.62), DEVICE, member_identified=False)) is not None     # renewed = recognised again
    run(vt.voice_guest_expiry(gid, {"keep": "forever"}, None, caller=adult))
    assert _until(xenv, gid) is None
    with pytest.raises(HTTPException) as e:
        run(vt.voice_guest_expiry(gid, {"keep": "always"}, None, caller=adult))
    assert e.value.status_code == 400
    with pytest.raises(HTTPException) as e:
        run(vt.voice_guest_expiry("nobody", {"keep": "renew"}, None, caller=adult))
    assert e.value.status_code == 404


def test_flag_off_is_mains_behaviour_on_mains_schema(env, monkeypatch):
    """Flag-off pin: on a database WITHOUT 0082 (main's schema) every path works, so off never names the new column; an end date
    in the past changes nothing; the listing keeps exactly main's four keys; the expiry route is 404. Control: the same expired
    guest with the flag ON is refused (``test_an_expired_guest_is_an_unknown_voice_and_nothing_is_deleted``)."""
    monkeypatch.delenv("ZOE_NAMED_GUEST_EXPIRY", raising=False)
    assert ng.expiry_on() is False
    gid = _enrol()                                                  # the INSERT does not name guest_expires_at
    assert run(ng.accept(claim(gid, 0.62), DEVICE, member_identified=False)) is not None
    assert [e["guest_id"] for e in run(ng.sync_entries({MID}))] == [gid]
    assert set(run(ngm.list_for(OWNER))[0]) == {"guest_id", "name", "owner_user_id", "enrolled_at"}
    with pytest.raises(ngm.ExpiryError) as e:
        run(ngm.set_expiry(OWNER, gid, "renew"))
    assert e.value.status == 404
    _migrate(sa.create_engine(f"sqlite:///{_path(env)}"), MIG)       # now with the column, a past date, flag still off
    _set(env, gid, "2000-01-01T00:00:00Z")
    assert run(ng.accept(claim(gid, 0.62), DEVICE, member_identified=False)) is not None
    assert _until(env, gid) == "2000-01-01T00:00:00Z"               # off never slides
    monkeypatch.setenv("ZOE_NAMED_GUEST_EXPIRY", "1")
    assert run(ng.accept(claim(gid, 0.62), DEVICE, member_identified=False)) is None    # the control: on, it is expired


def test_the_migration_leaves_existing_rows_unchanged(env):
    """0082 on a database holding guests: every existing column is byte-identical, the new one is NULL (forever) for all, a rerun is
    a no-op, and the downgrade drops only the column. Control: the row count and values are compared to the pre-migration read,
    so a migration that backfilled a date (tried: ``UPDATE ... SET guest_expires_at = '2000-...'``) fails the NULL assertion."""
    add_guest(env)
    add_guest(env, name="Rowan", vec=unit(8))
    cols = [r[1] for r in env.q("PRAGMA table_info(learned_voiceprints)")]
    before = env.q(f"SELECT {', '.join(cols)} FROM learned_voiceprints ORDER BY id")
    engine = sa.create_engine(f"sqlite:///{_path(env)}")
    _migrate(engine, MIG)
    _migrate(engine, MIG)                                           # idempotent
    assert env.q(f"SELECT {', '.join(cols)} FROM learned_voiceprints ORDER BY id") == before
    assert env.q("SELECT guest_expires_at FROM learned_voiceprints") == [(None,), (None,)]
    import importlib.util
    from alembic.migration import MigrationContext
    from alembic.operations import Operations
    from named_guest_support import SVC

    spec = importlib.util.spec_from_file_location("mig_0082", SVC / "alembic/versions" / MIG)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    assert (mod.revision, mod.down_revision) == ("0082", "0081")
    with engine.begin() as conn, Operations.context(MigrationContext.configure(conn)):
        mod.downgrade()
    fresh = sqlite3.connect(_path(env))
    assert [r[1] for r in fresh.execute("PRAGMA table_info(learned_voiceprints)")] == cols
    assert sorted(fresh.execute(f"SELECT {', '.join(cols)} FROM learned_voiceprints ORDER BY id").fetchall()) == sorted(before)
