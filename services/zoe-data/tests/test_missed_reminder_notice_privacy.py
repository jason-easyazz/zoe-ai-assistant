"""The missed-reminder notice in the notification centre: forgotten by an entity forget, and never pushed as text.

  * "forget Dana" (the real ``memory_forget_entity`` entry point, through the cascade) deletes the member's notification rows that name
    Dana, a missed-reminder notice included, and leaves other rows and other members' rows alone;
  * the cascade's ``notifications`` step is in ``ALL_LABELS`` (so a pending retry covers it) and the inventory says the store is reached.
Every name is a fixture.

Red controls (run for real): the ``notifications`` step removed from the cascade -> the notice survived the forget; ``erase_entity`` made a
no-op -> the same.
"""
from __future__ import annotations

import contextlib

import pytest

import forget_reach
import memory_forget_cascade as cascade
import notifications_store
import voice_phrases
from forgotten_support import FRIEND, OTHER, USER, ledger_env, no_offers, open_forgotten_db, svc, use_db  # noqa: F401 - fixtures
from test_forget_durable_ledger import _alive, _forget, _teach

pytestmark = pytest.mark.ci_safe


@pytest.fixture(autouse=True)
def _no_retry_pause(monkeypatch):
    monkeypatch.setattr(cascade, "RETRY_DELAY_S", 0)


async def _seed(db, monkeypatch):
    await db.execute("CREATE TABLE notifications (id TEXT PRIMARY KEY, user_id TEXT NOT NULL, type TEXT, title TEXT, message TEXT, "
                     "data TEXT, delivered INTEGER DEFAULT 0, created_at TEXT)")
    missed = voice_phrases.say("reminder_missed", "s1", due="9 PM", reminder=f"ring {FRIEND} back")
    rows = [("n1", USER, "reminder_missed", "Missed reminder", missed),
            ("n2", USER, "reminder_missed", "Missed reminder", "This was due at 9 PM and didn't reach you in time: water the ferns"),
            ("n3", OTHER, "reminder_missed", "Missed reminder", f"This was due at 9 PM: ring {FRIEND} back")]
    for r in rows:
        await db.execute("INSERT INTO notifications (id, user_id, type, title, message) VALUES (?,?,?,?,?)", r)
    await db.commit()

    @contextlib.asynccontextmanager
    async def ctx():
        yield db

    monkeypatch.setattr(notifications_store, "_db", ctx)


@pytest.mark.asyncio
async def test_forgetting_an_entity_removes_the_missed_reminder_notice_that_names_it(svc, monkeypatch, no_offers):
    db = await open_forgotten_db()
    try:
        use_db(monkeypatch, db)
        await _seed(db, monkeypatch)
        await _teach(svc)
        await _forget()
        assert await _alive(db, "notifications", "id = 'n1'") == 0                      # the notice naming the entity is gone
        assert await _alive(db, "notifications", "id = 'n2'") == 1                      # an unrelated notice stays
        assert await _alive(db, "notifications", "id = 'n3'") == 1                      # another member's row is never touched
    finally:
        await db.close()


def test_the_cascade_and_the_inventory_know_the_notifications_step():
    assert "notifications" in cascade.ALL_LABELS
    (s,) = [s for s in forget_reach.STORES if s.key == "notifications"]
    assert s.entity == "notifications_store.erase_entity"
