"""What the household holds private, for the web-lookup query scrubber.

``household_private_terms()`` returns every member's name and every contact's
name, household-wide (the brain's ``web_search`` call carries no user
identity, and one member's contact is no more public for another). ``None``
means the names could not be read: the caller must then REFUSE the lookup -
a scrubber that does not know the names cannot vouch for a query.

Not covered here (see docs/knowledge/web-lookup.md, acceptance list): places
and the memory texts in play for the turn. The scrubber's structural rules
(street addresses, coordinates, numbers) still apply without them.
"""

from __future__ import annotations

import logging

from web_lookup_scrub import PrivateTerms

logger = logging.getLogger(__name__)

# NO cache, on purpose: names are written by many paths (accounts, contacts, voice-made people, imports), none of them a
# single hook, and a name added a moment ago that is also an ordinary word must not leave in a lookup. The path is behind
# ZOE_WEB_SEARCH_TOOL and already awaits a DB read, so correctness beats a few saved queries.


async def household_private_terms() -> PrivateTerms | None:
    """Member + contact names, read fresh on every call, or ``None`` when unreadable."""
    try:
        from db_pool import get_db_ctx

        async with get_db_ctx() as db:
            users = await db.fetch("SELECT id, name, role FROM users")
            people = await db.fetch("SELECT name FROM people WHERE deleted = 0 OR deleted IS NULL")
    except Exception as exc:  # noqa: BLE001 - fail closed: no names, no lookup
        logger.warning("web_lookup: private names unreadable (%s) - lookups are refused", type(exc).__name__)
        return None
    from user_filters import real_member_rows

    users = real_member_rows(users, id_of=lambda r: r["id"], keep_guests=True)
    return PrivateTerms.of(names=[str(r["name"] or "").strip() for r in list(users) + list(people)])
