"""A practice run is READ ONLY at Postgres on any connection it acquires, also from a pool opened before the mode (``db_pool._acquire``):
a write the SQL classifier misses (``SELECT nextval(...)``) is refused by the server. Needs a scratch PostgreSQL (``ZOE_TEST_PG_URL``, or
``POSTGRES_URL`` under ``CI``); not ``ci_safe``, skips cleanly without one. Creates and drops one uniquely named sequence."""
from __future__ import annotations

import asyncio
import os
import uuid

import pytest

import db_pool
import night_dry_run as nd

URL = os.environ.get("ZOE_TEST_PG_URL") or (os.environ.get("POSTGRES_URL") if os.environ.get("CI") else None)
asyncpg = pytest.importorskip("asyncpg")
pytestmark = pytest.mark.skipif(not URL, reason="no scratch PostgreSQL (ZOE_TEST_PG_URL)")


def test_select_nextval_on_a_pool_opened_before_the_mode_is_refused_by_postgres():
    """Failing before (58db32560): the classifier read ``SELECT nextval`` as a read and the pre-opened pool's connection was writable."""
    seq = f"zoe_dry_run_probe_{uuid.uuid4().hex[:10]}"

    async def go():
        pool = await asyncpg.create_pool(URL, min_size=1, max_size=1)
        try:
            async with pool.acquire() as c:
                await c.execute(f"CREATE SEQUENCE {seq}")
            with nd.scope():
                conn = await db_pool._acquire(pool)
                try:
                    with pytest.raises(asyncpg.ReadOnlySQLTransactionError):
                        await conn.fetchval(f"SELECT nextval('{seq}')")
                finally:
                    await pool.release(conn)
            conn = await db_pool._acquire(pool)               # control: outside the mode the same pooled session writes again
            try:
                assert await conn.fetchval(f"SELECT nextval('{seq}')") == 1
            finally:
                await pool.release(conn)
        finally:
            async with pool.acquire() as c:
                await c.execute(f"DROP SEQUENCE IF EXISTS {seq}")
            await pool.close()
    asyncio.run(go())
    assert not nd.active()
