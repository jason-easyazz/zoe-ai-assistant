"""0085 - home devices: what each device IS and WHO may use it (``home_devices.py``; record
``docs/knowledge/zoe-os-music-home-door.md``).

One table, keyed by the Home Assistant entity id, holding the two facts the household sets about a device:

  * ``kind`` - light | fan | plug | heating | media | cover | lock | other. What the thing IS, as the household says it (a wall
    light on a smart switch is a ``switch.*`` entity and a ``light``). A device with no row has the kind of its entity's own
    domain, and a ``switch.*`` / ``input_boolean.*`` is ``other``: never guessed from its name.
  * ``who``  - everyone | household | adults: who may use it, a SETTING an admin chooses. A device with no row: ``everyone``
    for a light, ``adults`` for everything else; a lock or a cover is always ``adults`` (``home_devices.settle``).

WHY ITS OWN TABLE and not two columns on ``room_devices``: a device that is in no room yet must still be settable, and
``room_devices`` rows are deleted and re-inserted on every edit of a room's list (``routers/rooms.set_room_devices``), which
would wipe what the household said about the device. These facts are about the device, not about where it stands.

No member id is stored here (who changed a row is the Zoe OS kernel's record, ``device.set``), so no forget path reaches it.
Every column TEXT (``updated_at`` is ISO text). Guarded (``IF NOT EXISTS``): a rerun is a no-op. CHAIN: 0085, on 0084
(``0084_care_roles``); whichever open migration lands second re-parents at landing. The downgrade drops the table: every device
goes back to the default for its domain.
"""

from __future__ import annotations

from alembic import op

revision = "0085"
down_revision = "0084"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.execute(
        """CREATE TABLE IF NOT EXISTS home_devices (
               entity_id TEXT PRIMARY KEY,
               kind TEXT NOT NULL,
               who TEXT NOT NULL,
               updated_at TEXT NOT NULL
           )""")


def downgrade() -> None:
    op.execute("DROP TABLE IF EXISTS home_devices")
