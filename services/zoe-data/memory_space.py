"""memory_space - the touch panel's "Memories" space: what Zoe knows about the signed-in member, and per-item forget.

Why. The estate (``dist/touch/home.html``) gets a Memories stage where the identified member sees what Zoe holds about them.
The voice tier already answers "what do you know about me?" from the owner's own rows (``provenance_answers``); this module is
the same read as DATA for a screen, with the same walls, so the screen can never show more than Zoe would say.

Walls (each pinned by ``tests/test_memory_space.py``, each with a break-the-fix control):

1. **Identity comes from the server, never from the page.** ``require_member`` takes the user the session resolved to and
   refuses: no ``X-Session-ID`` at all (a device token or nothing - a panel's standing binding is not a person), a degraded auth
   check, a guest role, or a guest-shaped id. A guest never gets rows, not even an empty list that names a member.
2. **Own rows only.** There is no ``user_id`` parameter anywhere. ``provenance_answers.gather`` reads the caller's rows and
   drops anything another owner wrote.
3. **Private classes are counted, never read** (health, money, private, mood) - a wall display in a family room shows
   "3 private notes are not shown here", never their words; they are pulled by name by voice, as ever.
4. **Forget is the owner's alone, and gives no oracle.** A row that does not exist, belongs to someone else, or is already
   gone answers the same ``gone``; a row of the caller's is rejected with its twins, erased for real (when physical erase is on)
   and its verbatim words removed - the steps of the voice "forget it" (``provenance_answers.forget_it``).

Pure of HTTP: the router (``routers/memories.py``) turns :class:`SpaceRefused` into a status code.
"""
from __future__ import annotations

import memory_actor
import asyncio
import datetime
import logging
import re
import time
from typing import Any, Optional

import memory_provenance as mp
import provenance_answers as pa

logger = logging.getLogger(__name__)

#: group key -> heading, in display order. ``dates`` is this screen's own group (birthdays, anniversaries, deadlines).
GROUP_LABELS = (
    ("people", "People"),
    ("preferences", "Preferences"),
    ("routines", "Routines"),
    ("dates", "Important dates"),
    ("places", "Places"),
    ("other", "Other"),
)
PRIVATE_LABELS = {"health": "health", "money": "money", "private": "personal", "mood": "feelings"}
#: rows shown per group (the rest are counted in ``more``): the payload stays small enough for a wall panel
GROUP_MAX_ITEMS = 40
PEOPLE_MAX = 30
TEXT_MAX_CHARS = 280

_DATES_RE = re.compile(r"\b(?:birthdays?|anniversar(?:y|ies)|born\s+on|due\s+date|deadline)\b", re.IGNORECASE)

#: a request must carry a session id; ``get_current_user`` also resolves a device token to the panel's bound user, and that
#: standing binding is not a person at the screen
SESSION_HEADER = "x-session-id"

SIGN_IN_DETAIL = "Sign in to see what Zoe knows about you."


class SpaceRefused(Exception):
    """The request may not see or change memories. ``status`` is the HTTP code, ``detail`` a safe sentence (never a row)."""

    def __init__(self, status: int, detail: str):
        super().__init__(detail)
        self.status = status
        self.detail = detail


def require_member(user: Optional[dict], *, has_session_header: bool) -> str:
    """The member id behind a request, or :class:`SpaceRefused`. Fails closed on every doubt. Pure."""
    if not has_session_header:
        raise SpaceRefused(401, SIGN_IN_DETAIL)
    if not isinstance(user, dict) or user.get("auth_degraded"):
        raise SpaceRefused(401, SIGN_IN_DETAIL)
    uid = str(user.get("user_id") or "").strip()
    role = str(user.get("role") or "").strip().lower()
    if not uid or role in ("", "guest") or pa._is_guest(uid):
        raise SpaceRefused(403, SIGN_IN_DETAIL)
    try:
        from memory_service import is_guest_memory_user

        if is_guest_memory_user(uid):
            raise SpaceRefused(403, SIGN_IN_DETAIL)
    except SpaceRefused:
        raise
    except Exception:  # noqa: BLE001 - the shared predicate is a second wall; the local one above already held
        pass
    return uid


def _clean(text: str) -> str:
    return pa.trim(pa.second_person(text), TEXT_MAX_CHARS)


def _when(epoch: Optional[float]) -> str:
    if not epoch:
        return ""
    try:
        return pa.short_day(epoch)
    except Exception:  # noqa: BLE001
        return ""


#: how a row came to be held, in the member's words (``provenance``): the writer and the authority class decide, never a model
PROVENANCE_LABELS = {
    "curated": "Added for you",
    "day_review": "From your day review, approved by you",
    "confirmed": "You confirmed this",
    "told": "You told me",
    "derived": "From something you said",
    "inferred": "I worked this out",
}


def provenance_kind(it: Any) -> str:
    """``curated`` | ``day_review`` | ``confirmed`` | ``told`` | ``derived`` | ``inferred`` for a gathered item. Pure."""
    import memory_authority as auth

    origin = str(getattr(it, "origin", "") or "")
    cls = str(getattr(it, "cls", "") or "")
    if origin == CURATED_ORIGIN:
        return "curated"
    if origin == "omi_review":
        return "day_review"
    if cls == auth.USER_CONFIRMED:
        return "confirmed"
    if not getattr(it, "inferred", True):
        return "told"
    if cls == auth.USER_STATED_DERIVED:
        return "derived"
    return "inferred"


def provenance_label(it: Any) -> str:
    """"You told me on 3 Oct" / "From your day review, approved by you on 3 Oct" / "I worked this out (3 Oct)". Pure."""
    kind = provenance_kind(it)
    day = _when(getattr(it, "epoch", None))
    base = PROVENANCE_LABELS[kind]
    if kind == "curated" and getattr(it, "curated_by", ""):
        base = f"Added for you by {it.curated_by}"
    if not day:
        return base
    return f"{base} ({day})" if kind == "inferred" else f"{base} on {day}"


#: the STAGE of a row on the owner's own page, in four plain words, derived ONLY from the STORED authority class
#: (``memory_authority.RANK``), never from the writer, the origin or a model's judgement:
#:   added     - curated (6) or operator (6): someone else (a grown-up, an admin) put it there for the member
#:   confirmed - user_confirmed (5): the member approved it (the review page; a day review stamps this class when approved)
#:   told      - user_stated (4): the member's own words, or a deterministic extractor over them
#:   noticed   - user_stated_derived (3) and every lower class: Zoe's reading of what they said, a guess until confirmed
STAGE_LABELS = {"added": "Added for you", "confirmed": "Confirmed", "told": "You told me", "noticed": "I noticed"}

#: the channel a writer stands for, in the member's words (``came_from.channel``); an unknown writer has no channel, never a guess
CHANNEL_LABELS = {"voice": "By voice", "chat": "In chat", "pendant": "From your pendant"}
_CHAT_WRITERS = frozenset({"chat", "chat_regex", "chat_regex_fallback", "conversation", "conversation_correction", "turn_digest"})


def stored_class(meta: Optional[dict]) -> str:
    """The authority class the row has STORED (``authority_class``, else - only when NO class is stored - the stored three-way
    ``authority``), or "" when none is stored or it is not a known class. Never inferred from the writer, the origin, the text or
    the ``authority_basis`` (``memory_authority.row_class``'s basis promotion and legacy fallback are deliberately NOT used here: a
    page saying how sure Zoe is must not be more certain than the stored class). A stored class this code does not know is ""
    (the weakest stage), never a fall-back to ``authority``. Pure."""
    import memory_authority as auth

    meta = meta or {}
    c = str(meta.get("authority_class") or "").strip()
    if c:
        return c if c in auth.RANK else ""
    a = str(meta.get("authority") or "").strip()
    return {auth.USER_STATED: auth.USER_STATED, auth.USER_CONFIRMED: auth.USER_CONFIRMED}.get(a, "")


def stage_of(it: Any) -> str:
    """``added`` | ``confirmed`` | ``told`` | ``noticed`` for a gathered item (see :data:`STAGE_LABELS`), from the row's STORED
    class only (:func:`stored_class`). No origin promotes it; an unknown or unreadable class is ``noticed``. Pure."""
    import memory_authority as auth

    cls = stored_class(getattr(it, "meta", None))
    if cls in (auth.CURATED, auth.OPERATOR):
        return "added"
    if cls == auth.USER_CONFIRMED:
        return "confirmed"
    if cls == auth.USER_STATED:
        return "told"
    return "noticed"


def channel_of(meta: Optional[dict]) -> str:
    """``voice`` | ``chat`` | ``pendant`` | "" from the row's stored writer (``source`` / ``origin``). Pure."""
    import memory_authority as auth

    meta = meta or {}
    writers = {str(meta.get("source") or "").strip(), str(meta.get("origin") or "").strip()} - {""}
    if any(w.startswith("omi") for w in writers):
        return "pendant"
    if writers & auth.VOICE_LANE_WRITERS or any(w.startswith("voice") for w in writers):
        return "voice"
    if writers & _CHAT_WRITERS:
        return "chat"
    return ""


def _excerpt_is_sensitive(meta: dict, quote: str) -> bool:
    """True when the owner's source excerpt (what would be quoted) or the stored excerpt it was cut from falls in any sensitive
    class, by the same check a row gets (``provenance_answers.sensitive_classes``). Unreadable = sensitive (nothing quoted)."""
    try:
        full = str((meta or {}).get("source_excerpt") or "")
        return bool(pa.sensitive_classes(quote) or (full and pa.sensitive_classes(full)))
    except Exception:  # noqa: BLE001
        return True


def came_from(it: Any) -> dict:
    """Where a row came from, for its OWNER's page: ``{quote, channel, channel_label, day, kept}``. Pure.

    ``quote`` is the owner's OWN words only (``provenance_answers.owner_quote``: the excerpt of a per-turn writer after the
    own-words wall - never a pasted text, an unverified voice, a model's paraphrase or another speaker's words). A row that keeps
    a source the wall will not quote (a pendant recording, a curator's note, a transcript pass) gives the day and channel only
    (``kept`` True, ``quote`` ""); a row with no source record at all is ``kept`` False ("source not kept").
    """
    meta = getattr(it, "meta", None) or {}
    try:
        quote = pa.owner_quote(meta, getattr(it, "text", "") or "") if meta else ""
    except Exception:  # noqa: BLE001 - a quote that cannot be checked is not shown
        quote = ""
    if quote and _excerpt_is_sensitive(meta, quote):
        quote = ""   # a public row's quote may carry a sensitive clause of the same sentence: classes are counts, never words
    channel = channel_of(meta)
    kept = bool(quote or str(meta.get("source_excerpt") or "").strip() or str(meta.get("user_turn_id") or "").strip())
    return {"quote": quote, "channel": channel, "channel_label": CHANNEL_LABELS.get(channel, ""),
            "day": _when(getattr(it, "epoch", None)), "kept": kept}


def _item(it: Any, mutes: Optional[list] = None) -> dict:
    stage = stage_of(it)
    out = {
        "id": it.id,
        "text": _clean(it.text),
        "when": _when(it.epoch),
        "epoch": it.epoch,
        # "told": the owner's own words (or a fact they stated); "inferred": Zoe picked it up from what they said
        "source": "inferred" if it.inferred else "told",
        "provenance": provenance_kind(it),
        "provenance_label": provenance_label(it),
        "stage": stage,
        "stage_label": STAGE_LABELS[stage],
        "came_from": came_from(it),
    }
    if mutes is not None:   # None = the mute list is unknown (restraint not enforcing, or the read failed): say nothing
        import restraint

        out["muted"] = bool(restraint.muted(it.text, str(it.id), mutes))
    return out


def group_key(it: Any) -> str:
    """The screen's group for an item: ``pa.group_of``'s, plus ``dates`` (a birthday is a date before it is a person's)."""
    if _DATES_RE.search(it.text or ""):
        return "dates"
    return it.group


def build_view(known: "pa.Known", *, mutes: Optional[list] = None, let_go: Optional[list] = None) -> dict:
    """The wire shape of what Zoe knows, from an already-gathered, OWN-rows-only ``Known``. Pure.

    ``groups`` are non-empty only, in display order; each is ``{key, label, kind, entries|items, more}``. People are merged
    entries (one per person: name, relationship, facts) with no row id - a person is forgotten by voice, which asks for the PIN.
    ``private`` maps a class to a COUNT. No private text ever appears. ``mutes`` (the owner's ACTIVE, ENFORCED mutes) marks each item
    ``muted``; ``let_go`` (already-walled rows, :func:`read_let_go`) is passed through; either None leaves its key out.
    """
    buckets: dict = {key: [] for key, _ in GROUP_LABELS}
    for it in known.items:
        buckets.setdefault(group_key(it), buckets["other"]).append(it)
    groups = []
    for key, label in GROUP_LABELS:
        rows = buckets.get(key) or []
        if key == "people":
            entries = pa.people_entries(rows, known.people)
            if not entries:
                continue
            shown = [
                {
                    "name": e.name,
                    "relationship": (e.rel if e.rel and e.rel.lower() not in ("contact", "other", "unknown") else ""),
                    # an entry the parser could not name ("someone") is just its facts - no heading
                    "label": e.label() if (e.name or e.rel) else "",
                    "facts": [pa.trim(f, TEXT_MAX_CHARS) for f, _ in e.facts][:6],
                    "when": _when(e.epoch),
                }
                for e in entries[:PEOPLE_MAX]
            ]
            groups.append({"key": key, "label": label, "kind": "people", "entries": shown,
                           "more": max(0, len(entries) - len(shown))})
            continue
        if not rows:
            continue
        groups.append({"key": key, "label": label, "kind": "items", "items": [_item(i, mutes) for i in rows[:GROUP_MAX_ITEMS]],
                       "more": max(0, len(rows) - GROUP_MAX_ITEMS)})
    private = {PRIVATE_LABELS.get(c, c): len(v) for c, v in sorted((known.private or {}).items()) if v}
    view = {
        "groups": groups,
        "private": private,
        "unsure": int(known.unconfirmed or 0),
        # what the screen lists (people count once each) - NOT known.total, which also counts the private rows held back
        "total": sum(len(g.get("entries") or g.get("items") or []) + g["more"] for g in groups),
    }
    if let_go is not None:
        view["let_go"] = let_go
    return view


#: the "Let go" list: rows the store retired (``superseded`` / ``archived``), newest first, bounded. A forgotten (``rejected``)
#: row is NEVER listed: forgotten means forever.
LET_GO_STATUSES = ("superseded", "archived")
LET_GO_MAX = 20
#: why a row was let go, from a CLOSED list, only when the stored row says so (no reason = no reason shown)
LET_GO_REASONS = {"replaced": "Replaced", "duplicate": "Duplicate", "expired": "Expired", "by_you": "Archived by you"}


def _epoch_of(raw: Any) -> Optional[float]:
    """An epoch from a stored number or ISO-8601 string, else None. Pure."""
    if raw in (None, ""):
        return None
    try:
        return float(raw)
    except (TypeError, ValueError):
        pass
    try:
        return datetime.datetime.fromisoformat(str(raw).replace("Z", "+00:00")).timestamp()
    except (TypeError, ValueError):
        return None


def let_go_reason(meta: dict, user_id: str, *, now: Optional[float] = None) -> str:
    """The closed-list reason key for a retired row, or "" when the stored row does not say. Pure."""
    meta = meta or {}
    status = str(meta.get("status") or "").lower()
    if status == "superseded":
        return "replaced"
    if status != "archived":
        return ""
    if str(meta.get("duplicate_of") or "").strip():
        return "duplicate"
    exp = _epoch_of(meta.get("expires_at"))
    if exp is not None and exp <= (now if now is not None else time.time()):
        return "expired"
    if str(meta.get("reviewed_by") or "") == user_id:
        return "by_you"
    return ""


async def read_let_go(user_id: str, *, svc: Any = None) -> list:
    """The owner's retired rows for the "Let go" list, through the SAME walls as :func:`provenance_answers.gather`: own rows only,
    forgotten entities dropped, no pasted / instruction-shaped / unverified / recorded-change rows, and a private class is left
    out entirely (it is never text on this page). Read-only. Raises on a store failure (the caller leaves the list out).

    Store cost: exactly THREE list reads whatever the row count - one per status in ``LET_GO_STATUSES`` (superseded, archived)
    and one of the approved rows for the live successors. Never one read per row."""
    import memory_authority as auth
    import own_words

    svc = svc or pa._svc_default()
    rows: list = []
    for status in LET_GO_STATUSES:
        # RETIRED rows only: a row retired because it expired is one of the things this list is for, and every other read
        # leaves expired rows out (``include_expired``). The live successors below are read the ordinary way.
        rows.extend(await asyncio.wait_for(svc.list_by_status(user_id=user_id, status=status, limit=pa.SCAN_LIMIT, strict=True,
                                                              include_expired=True), pa.READ_BUDGET_S))
    rows = await pa._drop_forgotten(user_id, rows, pa._row_words)
    known = {r.id: r for r in rows}
    # the third and last list read: the live successors in one batch (never one store read per row): a successor that is in neither this set nor the
    # retired rows above is not shown to be alive, so the old value is not shown either (fail closed).
    # THE SAME FORGOTTEN-ROW WALL AS THE RETIRED ROWS: an approved successor the forget cascade missed (the ledger or a tombstone
    # hides it from every read) is not "alive" - without this it would vouch for its older versions and bring them back.
    live_rows = await asyncio.wait_for(svc.list_by_status(user_id=user_id, status="approved", limit=pa.SCAN_LIMIT, strict=True),
                                       pa.READ_BUDGET_S)
    for live in await pa._drop_forgotten(user_id, live_rows, pa._row_words):
        known.setdefault(live.id, live)
    out = []
    for ref in rows:
        if not await _head_is_live(user_id, ref, known, svc):
            continue   # a later version was forgotten (or is gone): its earlier versions are forgotten with it, never "let go"
        meta = ref.metadata or {}
        text = (ref.text or "").strip()
        if not text or not pa._owns(meta, user_id) or str(meta.get("status") or "").lower() not in LET_GO_STATUSES:
            continue
        if str(meta.get("memory_type") or "") == "state_change":
            continue
        if own_words.is_pasted_row(meta) or own_words.instruction_shaped(text) or auth.is_unverified(meta):
            continue
        if pa.sensitive_classes(text, meta):
            continue
        try:   # a guess no word of the owner's supports is never said back (gather's "unconfirmed" rule); unreadable = left out
            if (str(meta.get("authority_basis") or "") in auth.NO_STANDING_BASES
                    and auth.row_rank(meta, text) < auth.DERIVED_RANK):
                continue
        except Exception:  # noqa: BLE001
            continue
        reason = let_go_reason(meta, user_id)
        epoch = pa._row_epoch(meta)
        out.append({"id": ref.id, "text": _clean(text), "when": _when(epoch), "epoch": epoch,
                    "reason": reason, "reason_label": LET_GO_REASONS.get(reason, "")})
    out.sort(key=lambda r: r["epoch"] or 0.0, reverse=True)
    return out[:LET_GO_MAX]


def _forget_marked(meta: dict) -> bool:
    """True when the row was retired BY A FORGET (``review_note`` of ``forget_topic``, ``forget_memory_space``,
    ``guardian_forget`` or any later forget path). A topic forget archives its rows and, with physical erase off or failed,
    leaves them archived with no entity-ledger entry: such a row is forgotten, never "let go". Pure."""
    return "forget" in str((meta or {}).get("review_note") or "").lower()


async def _head_is_live(user_id: str, ref: Any, known: dict, svc: Any) -> bool:
    """True when EVERY row reachable from ``ref`` - along ``superseded_by_id`` AND ``duplicate_of``, both followed wherever a
    row carries both - exists, is the owner's and is neither ``rejected`` nor retired by a forget. One missing, foreign, rejected
    or forget-marked row anywhere, a loop, or more than :data:`CHAIN_MAX` rows is False (fail closed: an old value is never shown
    when anything it leads to cannot be shown to be alive). Two pointers meeting at the same row is not a loop. Pure: it reads
    only ``known`` (the retired rows plus the owner's approved rows, loaded once by :func:`read_let_go`)."""
    cleared: set = set()           # rows whose whole onward graph is already known to be alive

    def alive(cur: Any, path: frozenset) -> bool:
        rid = str(getattr(cur, "id", "") or "")
        if rid in cleared:
            return True
        if rid in path or len(cleared) + len(path) >= CHAIN_MAX:
            return False           # a loop has no live head; a graph this large is not walked
        meta = cur.metadata or {}
        if not pa._owns(meta, user_id) or str(meta.get("status") or "").lower() == "rejected" or _forget_marked(meta):
            return False
        for key in ("superseded_by_id", "duplicate_of"):
            nxt = str(meta.get(key) or "").strip()
            if not nxt:
                continue
            step = known.get(nxt)  # no per-row store read: whatever was not loaded is not alive
            if step is None or not alive(step, path | {rid}):
                return False
        cleared.add(rid)
        return True

    return alive(ref, frozenset())


async def _enforced_mutes(user_id: str) -> Optional[list]:
    """The owner's ACTIVE mutes when ``ZOE_RESTRAINT`` enforces them, else None. In ``shadow`` a mute is recorded but does not
    bite, so the page must not say "muted"; a failed read is None too (unknown is never "not muted")."""
    try:
        import restraint

        if restraint.mode() != "enforce":
            return None
        return list(await restraint.list_mutes_strict(user_id))
    except Exception as exc:  # noqa: BLE001
        logger.info("memory_space: mute read skipped (%s)", type(exc).__name__)
        return None


async def read_view(user_id: str, *, svc: Any = None) -> dict:
    """What Zoe knows about ``user_id`` (own rows only). Raises on a store failure - the caller says so, it never shows 'nothing'.
    The "Let go" list and the mute marks are extras: their failure leaves their key out, never the view."""
    known = await pa.gather(user_id, svc=svc)
    mutes = await _enforced_mutes(user_id)
    try:
        let_go = await read_let_go(user_id, svc=svc)
    except Exception as exc:  # noqa: BLE001
        logger.info("memory_space: let-go read skipped (%s)", type(exc).__name__)
        let_go = None
    return build_view(known, mutes=mutes, let_go=let_go)


#: a curated row (``origin="curator"``, memories-space 2.3 / owner D7 + D9): only an ADULT member's own word changes it
CURATED_ORIGIN = "curator"


async def curated_locked(user_id: str, meta: Optional[dict]) -> bool:
    """True when ``meta`` is a curated row and ``user_id`` is not known to be an adult member (owner D9, 2026-10-19: a child's
    passing remark never overwrites what an admin curated for them). Fail-closed: an unreadable role locks a curated row. Rows
    that are not curated are never locked (no read at all).

    Adulthood comes from the AUTHORITATIVE account (``manner_block._account_is_adult``: no minor / kid ``member_modes`` row AND an
    adult ``auth_users`` role) - never the data-plane ``users`` mirror, which ``_ensure_user_and_chat_session`` fills with
    ``member`` for every chatting account, children included."""
    if str((meta or {}).get("origin") or "") != CURATED_ORIGIN:
        return False
    import memory_authority as auth

    if str((meta or {}).get("authority_class") or "") == auth.CURATED:
        return True            # protected (a child, or an adult who opted this category in): a curator changes it (P7)
    try:
        import manner_block
        from db_compat import get_compat_db

        async with get_compat_db() as db:
            adult = await manner_block._account_is_adult(user_id, db=db)
    except Exception:  # noqa: BLE001
        return True
    return not adult


#: a forget that would take something a grown-up added: refused whole, and nothing is written
LOCKED_REPLY = "A grown-up added that one for you, so I'll leave it as it is. Ask them to change it."
LOCKED_ABOUT_REPLY = "A grown-up added something about that for you, so I haven't forgotten any of it. Ask them to change it."

#: ... and one whose rows could not be read, so nobody knows whether it would
UNREAD_REPLY = "I couldn't reach the memory store right now, so nothing was changed."


def _curated_live(rows: Any) -> list:
    """The metadata of the curated rows of ``rows``. A row a curator already removed (``rejected``) holds nothing back. Pure."""
    mds = [getattr(r, "metadata", None) or {} for r in rows]
    return [m for m in mds if str(m.get("origin") or "") == CURATED_ORIGIN and str(m.get("status") or "").lower() != "rejected"]


async def any_locked(user_id: str, rows: Any) -> bool:
    """Is any of ``rows`` one ``user_id`` may not remove (:func:`curated_locked`)? THE check of every forget that asks no role, made
    BEFORE its first write: decide, then record, then act. A long list is looked through in a worker thread."""
    rows = list(rows)
    mds = _curated_live(rows) if len(rows) <= pa.TWIN_INLINE_WORK else await asyncio.to_thread(_curated_live, rows)
    if not mds:
        return False
    import memory_authority as auth

    # a protected one locks by itself; for the rest the answer is the member's account, the same for every row: asked once
    return await curated_locked(user_id, next((m for m in mds if str(m.get("authority_class") or "") == auth.CURATED), mds[0]))


async def _curated_of(user_id: str, svc: Any, keep: Any) -> list:
    """The member's curated rows ``keep`` (pure) takes, whatever their status. The store filters by origin, and ``keep`` runs in the
    worker thread that read them: a forget never text-matches a member's rows on the event loop. RAISES when they cannot be read."""
    if hasattr(svc, "list_curated_strict"):
        return await svc.list_curated_strict(user_id=user_id, keep=keep)
    rows = [r for st in ("approved", "pending", "disputed", *RETIRED_STATUSES)
            for r in await svc.list_by_status(user_id=user_id, status=st, limit=1000, strict=True)]
    return await asyncio.to_thread(lambda: [r for r in rows if _curated_live([r]) and keep(r)])


async def may_reach_locked(user_id: str, known: list, *, svc: Any) -> bool:
    """A forget could not walk everything it reaches: may the rest hold a note ``user_id`` may not remove? Only when they have one that is
    not among the ``known`` rows. Unreadable: yes, unless they are known to be an adult."""
    ids = {r.id for r in known}
    try:
        return await any_locked(user_id, await _curated_of(user_id, svc, lambda r: r.id not in ids))
    except Exception as exc:  # noqa: BLE001
        logger.warning("memory_space: curated rows not readable (%s)", type(exc).__name__)
        return await curated_locked(user_id, {"origin": CURATED_ORIGIN})


async def name_locked(user_id: str, name: str, *, svc: Any = None) -> str:
    """The reply that refuses a forget of ``name``, or "": :func:`any_locked` over every row it would hide or take, whatever its status (an
    earlier version too). The forget ledger hides a row by its words alone, so the store's own refusal to archive it comes too late. A
    person's THING ("Marlo's savings") is also forgotten as a topic, so that forget's own reading (``forget_topic._refusal``: twins and
    history) is asked too. Rows that cannot be read: refused as unreadable, unless ``user_id`` is known to be an adult (their forget is
    still recorded while the store is down, as before)."""
    import forget_topic
    from memory_forgotten import name_pattern

    named = name_pattern(name)

    def takes(r: Any) -> bool:
        md = getattr(r, "metadata", None) or {}
        return pa._owns(md, user_id) and bool(named.search(getattr(r, "text", "") or "")
                                              or named.search(str(md.get("retire_quote") or "")))

    try:
        svc = svc or pa._svc_default()
        if await any_locked(user_id, await _curated_of(user_id, svc, takes)):
            return LOCKED_ABOUT_REPLY
        if forget_topic.is_possessive_thing(name) and await may_reach_locked(user_id, [], svc=svc):
            refused = await forget_topic._refusal(svc, user_id, name)
            if refused is not None and refused.store_down:
                raise RuntimeError("the rows behind the name could not all be read")
            if getattr(refused, "locked", False):
                return LOCKED_ABOUT_REPLY
        return ""
    except Exception as exc:  # noqa: BLE001
        logger.warning("memory_space: rows not readable for the lock check (%s)", type(exc).__name__)
        return UNREAD_REPLY if await curated_locked(user_id, {"origin": CURATED_ORIGIN}) else ""


#: the statuses of a row a correction or a consolidation retired: still the member's words, so a forget asked by one of their
#: ids (a page loaded before the correction) takes it, and with it the whole history
RETIRED_STATUSES = ("superseded", "archived")
#: how far ``_head_is_live`` follows a let-go row's successors before it hides the row (a display check: fail closed = not shown)
CHAIN_MAX = 64
#: a forget's history walk that finds more rows than this is REFUSED (:class:`ChainIncomplete`), never cut short: a safety bound
#: far above any real correction history, so a corrupt store cannot make a forget run without end
CHAIN_WALK_LIMIT = 10_000
#: a forget's twin search compares each row of the history with each approved row of the owner; more comparisons than this
#: is REFUSED the same way (nothing changed), so no forget can hold a worker thread without end
TWIN_WORK_LIMIT = 20_000_000
#: the history walk gives the event loop back after this many rows visited, so a wide or deep history cannot monopolise it
WALK_YIELD_EVERY = 64


class ChainIncomplete(RuntimeError):
    """The whole history of a row could not be read, so the forget did not start (nothing was changed). Calling again retries."""


#: the links that tie one fact's rows together: a correction (``supersedes_id`` back, ``superseded_by_id`` forward) and a
#: consolidation duplicate (``duplicate_of``, pointing at the row it duplicates). The walk follows each FORWARD (read the row it
#: names) and in REVERSE (the rows that name this one), so the history is walked as one graph.
HISTORY_LINKS = ("supersedes_id", "superseded_by_id", "duplicate_of")
# The reverse index is built from the owner's rows WHATEVER their status (``list_all_rows_strict``): a link may sit on a row of
# any status, and a row with a missing or unexpected status is still the member's words ("forgotten means forever").


async def _retired_index(user_id: str, svc: Any, *, inline_budget: Optional[list] = None) -> tuple:
    """``(by_successor, approved, own_ids)``: the owner's rows by every row they link to (any :data:`HISTORY_LINKS` key, any
    status, a missing or unexpected one included) - the REVERSE edges of the history graph - every approved row (the complete twin
    candidates), and the id of EVERY row that is the owner's (the only ids a history walk may read: a link naming any other id
    is another member's row or no row, and is never loaded), from the store's UNBOUNDED strict listing, expired rows included.
    RAISES :class:`ChainIncomplete` when it cannot be read in full.

    The listing is the member's WHOLE store, so building the index is work in proportion to it: it runs ON the event loop only
    when every row listed fits what is left of ``inline_budget`` (``pa.new_inline_budget()``, shared with the twin scans of the
    same forget: a tiny store makes NO executor hop), else in ONE worker thread (:func:`_index_rows`, pure CPU over the rows
    already read - no store, no loop, no context variable)."""
    lister = getattr(svc, "list_all_rows_strict", None)
    if lister is None:
        raise ChainIncomplete("this memory store cannot list every earlier version, so the forget did not start")
    try:
        # ONE listing, not filtered by status; expired rows too: hidden from every read, but still the member's words
        listing = await asyncio.wait_for(lister(user_id=user_id, include_expired=True), pa.READ_BUDGET_S)
    except Exception as exc:  # noqa: BLE001 - "could not look" is never "no history"
        raise ChainIncomplete(
            f"the earlier versions could not be read ({type(exc).__name__}), so the forget did not start") from exc
    budget = inline_budget if inline_budget is not None else pa.new_inline_budget()
    if len(listing) <= budget[0]:
        budget[0] -= len(listing)
        return _index_rows(user_id, listing)
    return await asyncio.to_thread(_index_rows, user_id, listing)


def _index_rows(user_id: str, listing: list) -> tuple:
    """:func:`_retired_index`'s CPU half over the rows already read: pure (reads row metadata only), so it may run in a worker
    thread. A row's status is read from the row; one with none, or one no list names, is indexed like any other."""
    by_successor: dict = {}
    approved: list = []
    own_ids: set = set()
    for r in listing:
        meta = r.metadata or {}
        if not pa._owns(meta, user_id):
            continue
        own_ids.add(r.id)
        if meta.get("status") == "approved":
            approved.append(r)
        for key in HISTORY_LINKS:
            target = str(meta.get(key) or "").strip()
            if target and target != r.id:
                by_successor.setdefault(target, []).append(r)
    return by_successor, approved, own_ids


def _admit(seen: dict, row: Any) -> None:
    seen[row.id] = row
    if len(seen) > CHAIN_WALK_LIMIT:
        raise ChainIncomplete("this fact has more versions than a forget can check, so the forget did not start")


async def _walk(user_id: str, start: list, by_successor: dict, seen: dict, svc: Any, own_ids: set) -> None:
    """Add to ``seen`` every own row reachable from ``start`` through the history links, as ONE graph: from every row reached,
    each :data:`HISTORY_LINKS` key forward (the row it names) and every row naming it (``by_successor``), until nothing new is
    found. OWNERSHIP IS CHECKED BEFORE ANY READ: a forward link is followed only when the id it names is in ``own_ids`` (the
    owner's complete listing) - a link naming another member's row never loads that row into this request. Each forward step
    that is followed is read with the STRICT
    ``get``: a failed read RAISES :class:`ChainIncomplete` (a read failure is never "that version is absent"); None from a
    strict read means only that the store holds no such row."""
    frontier = list(start)
    work = 0
    while frontier:
        nxt = []
        for r in frontier:
            meta = r.metadata or {}
            rev = by_successor.get(r.id) or ()
            if len(rev) > CHAIN_WALK_LIMIT:     # BEFORE any copy or visit: one row named by more rows than the bound is refused outright
                raise ChainIncomplete("this fact has more versions than a forget can check, so the forget did not start")
            near = []
            for key in HISTORY_LINKS:
                other = str(meta.get(key) or "").strip()
                if other and other not in seen and other in own_ids:      # not the owner's id: never read, never followed
                    try:
                        got = await asyncio.wait_for(svc.get(other, strict=True), pa.READ_BUDGET_S)
                    except Exception as exc:  # noqa: BLE001
                        raise ChainIncomplete(
                            f"a version could not be read ({type(exc).__name__}), so the forget did not start") from exc
                    if got is not None:
                        near.append(got)
            for o in (*rev, *near):
                work += 1
                if work % WALK_YIELD_EVERY == 0:
                    await asyncio.sleep(0)      # a deep or wide history never holds the loop for more than this many rows
                if o.id not in seen and pa._owns(o.metadata or {}, user_id):
                    _admit(seen, o)
                    nxt.append(o)
        frontier = nxt


async def history_index(user_id: str, svc: Any, *, inline_budget: list) -> tuple:
    """The owner's history index (:func:`_retired_index`: reverse links, every approved row, own ids), read ONCE for a forget that
    walks several rows (a topic forget): pass it to :func:`chain_of` as ``index`` and its ``approved`` rows to ``pa.twins_of`` as
    ``candidates`` with the SAME ``inline_budget`` - the way :func:`history_of` shares one allowance - so the index and every twin
    scan hold the event loop for at most one ``pa.TWIN_INLINE_WORK`` in total; the rest runs in worker threads. RAISES
    :class:`ChainIncomplete` when the listing cannot be read in full."""
    return await _retired_index(user_id, svc, inline_budget=inline_budget)


async def chain_of(user_id: str, ref: Any, *, svc: Any, index: Optional[tuple] = None) -> list:
    """Every OTHER row of ``user_id`` in ``ref``'s history - the earlier versions a correction kept (``superseded_by_id`` forward,
    ``supersedes_id`` back), any later version, and the duplicates consolidation archived into it (``duplicate_of``) - whatever
    their status. A forget must take them all: forgotten means forever, and a corrected fact's old value is the same fact. Own rows
    only.

    COMPLETE or it RAISES (:class:`ChainIncomplete`): the retired rows come from the store's UNBOUNDED strict listing
    (``list_all_rows_strict``: every row of the member whatever its status, not the newest page), every version is read strictly, the
    walk has no depth limit (a cycle ends it because no row is visited twice), and a store without that listing, a failed or
    timed-out read, or a history larger than :data:`CHAIN_WALK_LIMIT` raises BEFORE the caller changes anything - a forget never
    takes part of a history and says it took it all."""
    seen = {ref.id: ref}
    # ``index`` (:func:`history_index`, read once by a caller walking several rows); None = this call reads its own, as before
    by_successor, _approved, own_ids = index if index is not None else await _retired_index(user_id, svc)
    await _walk(user_id, [ref], by_successor, seen, svc, own_ids)
    return [r for rid, r in seen.items() if rid != ref.id]


async def history_of(user_id: str, ref: Any, *, svc: Any) -> tuple:
    """``(twins, chain)``: everything a forget of ``ref`` must take, to a FIXED POINT - ``ref``'s history (:func:`chain_of`'s
    walk), the twins one utterance left (``pa.twins_of`` over EVERY approved row of the owner, expired included - the complete
    strict listing :func:`_retired_index` already read, not the newest page) of ``ref`` and of EVERY row found WHATEVER ITS
    STATUS (a superseded or archived earlier version can have a live twin from the utterance that made it: those words must go
    too), and each twin's own history in turn, until a pass finds nothing new. Complete or it RAISES :class:`ChainIncomplete`,
    with ONE :data:`CHAIN_WALK_LIMIT` over the whole set and ONE :data:`TWIN_WORK_LIMIT` over the twin comparisons, all before
    anything changes. The index of the whole listing (:func:`_retired_index`) and the twin scans hold the event loop for at most
    ONE ``pa.TWIN_INLINE_WORK`` allowance over the whole forget; the rest runs in worker threads."""
    # ONE on-loop allowance for this forget's CPU over the store - the index of the whole listing and every twin scan: past
    # pa.TWIN_INLINE_WORK rows in total, each runs in a worker thread - each a yield - so the loop is held for at most that much
    # however large the listing or long the history. (The walk itself is bounded by the reachable set: CHAIN_WALK_LIMIT.)
    inline = pa.new_inline_budget()
    # approved = the COMPLETE twin candidates (expired included); own_ids = the only ids the walk may read
    by_successor, approved, own_ids = await _retired_index(user_id, svc, inline_budget=inline)
    seen = {ref.id: ref}
    await _walk(user_id, [ref], by_successor, seen, svc, own_ids)
    twins: dict = {}
    looked = set()
    while True:
        todo = [r for rid, r in seen.items() if rid not in looked]
        if not todo:
            break
        found = []
        for r in todo:
            looked.add(r.id)
            if len(looked) * len(approved) > TWIN_WORK_LIMIT:
                raise ChainIncomplete("this fact's history is too large for a forget to check for twins, so the forget did not start")
            try:
                found_twins = await pa.twins_of(user_id, r, svc=svc, strict=True, candidates=approved,
                                                  inline_budget=inline)
            except Exception as exc:  # noqa: BLE001 - "could not look" is never "no twins"
                raise ChainIncomplete(
                    f"the twins could not all be read ({type(exc).__name__}), so the forget did not start") from exc
            for tw in found_twins:
                if tw.id not in seen and pa._owns(tw.metadata or {}, user_id):
                    _admit(seen, tw)
                    twins[tw.id] = tw
                    found.append(tw)
        await _walk(user_id, found, by_successor, seen, svc, own_ids)
    chain = [r for rid, r in seen.items() if rid != ref.id and rid not in twins]
    return list(twins.values()), chain


async def _reject_versions(user_id: str, chain: list, svc: Any, *, actor: str, note: str, acting: "memory_actor.Acting",
                           origin: Optional[str] = None) -> list:
    """Reject every chain row not already rejected; their ids. RAISES when one is refused (the retry finishes it)."""
    gone = []
    for row in chain:
        if str((row.metadata or {}).get("status") or "").lower() != "rejected":
            kw = {"origin": origin} if origin else {}
            if await svc.review(row.id, decision="reject", actor=actor, note=note, acting=acting, **kw) is None:
                raise RuntimeError("memory store refused an earlier version's forget")
        gone.append(row.id)
    return gone


async def _read_target(svc: Any, rid: str) -> Any:
    """The row a forget was asked for, read STRICTLY: a failed read RAISES :class:`ChainIncomplete` (nothing changed, plain 503),
    never "gone" - which would tell the person it was forgotten while it is still there. None = the store really holds no such row."""
    try:
        return await asyncio.wait_for(svc.get(rid, strict=True), pa.READ_BUDGET_S)
    except Exception as exc:  # noqa: BLE001
        raise ChainIncomplete(f"the row could not be read ({type(exc).__name__}), so the forget did not start") from exc


async def forget_row(user_id: str, row_id: str, *, svc: Any = None) -> str:
    """Forget ONE of the caller's rows: ``'forgotten'`` | ``'gone'`` (absent, someone else's, or already forgotten - one answer)
    | ``'protected'`` (a curated row a child may not remove, :func:`curated_locked`).

    The steps of ``provenance_answers.forget_it``: reject the row, its twins (one utterance leaves several) and every other version
    in its supersede chain (:func:`chain_of`: a corrected fact's earlier values), erase them for real when physical erase is on,
    remove the owner's verbatim words behind each. RAISES when a step could not finish (the row may already
    be hidden): calling again redoes EVERY remaining step - a row that is already rejected is finished the same way, twins and
    erase included - so the caller must not report a forget that did not hold.
    """
    acting = memory_actor.member(user_id)
    svc = svc or pa._svc_default()
    rid = str(row_id or "").strip()
    if not rid:
        return "gone"
    ref = await _read_target(svc, rid)
    if ref is None:         # already erased: unless its scrub never confirmed (its id is still noted as scrub-pending), nothing here to forget
        return "forgotten" if await _finish_marked(svc, user_id, rid, actor=user_id, acting=acting) else "gone"
    if not pa._owns(ref.metadata or {}, user_id):
        return "gone"
    status = str((ref.metadata or {}).get("status") or "approved").lower()
    if status not in ("approved", "rejected", *RETIRED_STATUSES):
        return "gone"          # pending / disputed rows are not on the screen: nothing here to forget
    if await curated_locked(user_id, ref.metadata):     # a retired version gets the same ownership + protection checks
        return "protected"
    # the WHOLE history and every twin's history, read before anything changes (raises: retryable, nothing changed)
    twins, chain = await history_of(user_id, ref, svc=svc)
    if await any_locked(user_id, [*twins, *chain]):
        return "protected"
    import os_shadow
    await os_shadow.forget_for_erase(user_id)
    exp = _explained_for(rid, ref)
    plan = await pa._plan_forget(user_id, [ref.id, *(tw.id for tw in twins), *(c.id for c in chain)], exp, ref.text or "",
                                 *_chain_words([*twins, *chain]),
                                 turn_ids=_chain_turns([*twins, *chain]))   # PARK FIRST (os_shadow.plan_erase)
    if status != "rejected":      # approved, or a retired version the page still showed (a correction landed after it loaded)
        if await svc.review(ref.id, decision="reject", actor=user_id, note="forget_memory_space", acting=acting) is None:
            await plan.drop()
            import memory_forget_cascade

            await memory_forget_cascade.drop_owed(user_id)      # nothing was removed: nothing derived is owed
            raise RuntimeError("memory store refused the forget")
    gone = [ref.id]
    for tw in twins:
        if await svc.review(tw.id, decision="reject", actor=user_id, note="forget_memory_space", acting=acting) is None:
            raise RuntimeError("memory store refused a twin's forget")
        gone.append(tw.id)
    chain_new = sum(1 for c in chain if str((c.metadata or {}).get("status") or "").lower() != "rejected")
    gone.extend(await _reject_versions(user_id, chain, svc, actor=user_id, note="forget_memory_space", acting=acting))
    physical = False
    unconfirmed = False
    can_erase = False
    if hasattr(svc, "erase_rows"):
        from memory_service import physical_erase_enabled

        can_erase = physical_erase_enabled()
    reason = "forgotten by request (memories screen)"
    # ORDER (no shadow plan means no durable lead, so each step may only remove what a later retry no longer needs): EVERY row's
    # words first (saved turn, index entry, transcript line - their leads are the rows still in the store), then the rest of the
    # history's rows, and the TARGET row LAST. An interruption anywhere leaves the row the person asked about, so the repeat finds it,
    # walks the history again and finishes (a deleted target would answer "gone").
    if can_erase:
        physical = True
    words_erased = 0
    for c in (*twins, *chain):      # EVERY row taken: its own turn id, quote and text leave the index, and the saved transcript line is taken off the record (flagged ``off_record``, as the spoken forget does; the history itself stays)
        words_erased += await pa._erase_history_words(user_id, _explained_for(c.id, c), c.text or "")
    words_erased += await pa._erase_history_words(user_id, exp, ref.text or "")
    words_erased += await pa._apply_parked_words(user_id, plan)    # every parked words id applied before the plan is cleared
    if can_erase:
        # a failed physical erase is NOT "forgotten": the text is still on disk. The rows stay rejected; a retry finishes it. ORDER: the
        # rest of the history, THEN the requested row alone, so an interruption leaves the row the repeat looks for
        retry, noted, taken = await _begin_erase_note(svc, user_id, gone, ref.id, plan)
        rest = [g for g in taken if g != ref.id]
        if rest:
            erased = await svc.erase_rows(user_id, rest, actor=user_id, reason=reason, acting=acting, finish_missing=retry)
            plan.note_erase(result=erased)
            if _physical_unconfirmed(erased):   # the TARGET stays (rejected): the repeat finds it, and its scrub covers the palace
                raise RuntimeError("physical erase did not confirm")
        done = await svc.erase_rows(user_id, [ref.id], actor=user_id, reason=reason, acting=acting, finish_missing=retry)
        plan.note_erase(result=done)
        if _physical_unconfirmed(done):         # the plan (when there is one) stays parked; the person is told, never "forgotten"
            raise RuntimeError("physical erase did not confirm")
        await _end_erase_note(svc, user_id, ref.id, noted)
    await plan.ok()
    logger.info("MEMORY_SPACE_FORGET user=%s rows=%d chain=%d", user_id, len(gone), len(chain))
    if status == "rejected" and len(gone) == 1 + len(chain) and not chain_new and not words_erased and not physical:
        return "gone"          # already forgotten earlier and nothing was left to remove
    return "forgotten"


async def _begin_erase_note(svc: Any, owner: str, gone: list, target: str, plan: Any) -> tuple:
    """``(retry, noted, ids)`` before a history forget's physical erases (``ids``: what this attempt took plus what an earlier attempt noted). With NO durable plan the ids about to go are noted BEFORE the
    first delete in a small file beside the store (``MemoryService.mark_scrub_pending``: ids only, no row or audit write - a forget
    that confirms leaves the store as main's does): an exception or crash part way (a row deleted before its audit trail, every row
    deleted before the scrub) would otherwise leave the person's repeat with no row to find. ``retry`` = an earlier forget of this
    ``target`` left its note: the repeat's erases run with ``finish_missing`` (clean the audit trail and scrub even for rows already
    gone). A repeat that finds the target itself gone does the same through :func:`_finish_marked`. With a plan, nothing is noted."""
    prior = list(await svc.scrub_pending_ids(owner, target)) if hasattr(svc, "scrub_pending_ids") else []
    ids = [*dict.fromkeys([*prior, *gone])]     # the repeat erases what it newly found AND what the earlier attempt noted
    noted = False
    if getattr(plan, "entry", None) is None and hasattr(svc, "mark_scrub_pending"):
        noted = await svc.mark_scrub_pending(owner, target, ids)
        if noted is False:  # (None = no store directory, a stand-in: nothing to note in) no lead for a repeat could be kept: nothing is deleted ("couldn't start the forget, try again")
            raise RuntimeError("could not note the erase before starting it")
    return bool(prior), bool(noted), ids


async def _end_erase_note(svc: Any, owner: str, target: str, noted: bool) -> None:
    """Every erase and scrub of the forget confirmed: its note of pending ids goes."""
    if noted:
        await svc.clear_scrub_pending(owner, target)


async def _finish_marked(svc: Any, owner: str, row_id: str, *, actor: str, acting: Any) -> bool:
    """The repeat of a forget whose target row is already gone: when an earlier forget's note of the ids it was erasing is still
    there, it did not finish. Erase them again with ``finish_missing`` (audit trail and scrub for rows already gone); RAISES while
    that does not confirm. False = nothing noted (really gone)."""
    ids = list(await svc.scrub_pending_ids(owner, row_id)) if hasattr(svc, "scrub_pending_ids") else []
    if not ids:
        return False
    if _physical_unconfirmed(await svc.erase_rows(owner, ids, actor=actor, reason="forgotten by request (finished)", acting=acting,
                                                  finish_missing=True)):
        raise RuntimeError("physical erase did not confirm")
    await svc.clear_scrub_pending(owner, row_id)
    return True


def _physical_unconfirmed(result: Any) -> bool:
    """True when an ``erase_rows`` answer says the physical scrub did not confirm (``physical.ok`` is False)."""
    phys = result.get("physical") if isinstance(result, dict) else None
    return isinstance(phys, dict) and phys.get("ok") is False


def _chain_words(chain: list) -> list:
    """The texts and quotes of the other rows taken (twins and history), for the parked words plan."""
    out = []
    for c in chain:
        out.extend(w for w in (c.text or "", str((c.metadata or {}).get("source_excerpt") or "")) if w)
    return out


def _chain_turns(rows: list) -> list:
    """The saved turn id of every other row taken, for the parked words plan: the replay erases each by id even when its row
    (and with it the only lead to that turn) is already gone."""
    return [t for t in (str((r.metadata or {}).get("user_turn_id") or "") for r in rows) if t]


def _explained_for(rid: str, ref: Any) -> "mp.Explained":
    """The row as a forget target WITH its provenance: an extracted memory's text ("User was scared of the thunder") is not the child's
    verbatim utterance, so the erase must also use the row's stored turn id and quote, or the words stay searchable."""
    meta = ref.metadata or {}
    return mp.Explained(seq=0, row_id=rid, ts=0.0, text=ref.text or "", quote=str(meta.get("source_excerpt") or ""),
                        turn_id=str(meta.get("user_turn_id") or ""))


def guardian_forget_open(meta: dict) -> bool:
    """True when a row is one a guardian's forget may act on: still approved, OR rejected BY an earlier guardian forget that did not
    finish (its twins / physical erase / verbatim words may remain), so the retry resumes every remaining step instead of the review
    route treating the already-rejected row as an ordinary reject and reporting success."""
    status = str((meta or {}).get("status") or "approved").lower()
    # a retired version (superseded / archived) is the member's words too: a forget by its id takes the whole history
    return (status == "approved" or status in RETIRED_STATUSES
            or (status == "rejected" and (meta or {}).get("review_note") == "guardian_forget"))


async def guardian_forget(owner: str, row_id: str, *, actor: str, svc: Any = None,
                          acting: "Optional[memory_actor.Acting]" = None) -> str:
    """An ADMIN forgets ONE approved row of ANOTHER member on their behalf - the grown-up's one step for a child, whose own
    screen and voice forget are refused ("ask a grown-up"). The same steps as :func:`forget_row` (the row AND the twins one
    utterance left, physical erase when on, the member's verbatim words), but every reject is the admin's
    (``origin="admin"``, operator class), never the member's own. ``'forgotten'`` | ``'gone'`` (absent, not ``owner``'s, or
    not approved). RAISES when a step could not finish; calling again finishes it. Minor-affect safety cell (c),
    docs/governance/emotional-safety-note.md section 4.1: a feeling must not survive the guardian's forget in a twin."""
    if acting is None:      # the admin route hands in the snapshot it took before its own lookups; only a direct call builds one here
        acting = memory_actor.member(actor)
    svc = svc or pa._svc_default()
    rid = str(row_id or "").strip()
    ref = await _read_target(svc, rid) if rid else None
    if ref is None and rid:
        return "forgotten" if await _finish_marked(svc, owner, rid, actor=actor, acting=acting) else "gone"
    if ref is None or not pa._owns(ref.metadata or {}, owner):
        return "gone"
    if not guardian_forget_open(ref.metadata or {}):
        return "gone"
    twins, chain = await history_of(owner, ref, svc=svc)   # every row and every twin's history, before anything changes
    import os_shadow
    await os_shadow.forget_for_erase(owner)
    plan = await pa._plan_forget(owner, [ref.id, *(tw.id for tw in twins), *(c.id for c in chain)], _explained_for(rid, ref),
                                 ref.text or "", *_chain_words([*twins, *chain]),
                                 turn_ids=_chain_turns([*twins, *chain]))   # PARK FIRST
    gone = []
    for row in (ref, *twins):
        if str((row.metadata or {}).get("status") or "").lower() == "rejected":
            gone.append(row.id)                  # this row's reject already landed (an earlier, unfinished attempt): go on to the rest
            continue
        if await svc.review(row.id, decision="reject", actor=actor, origin="admin", note="guardian_forget", acting=acting) is None:
            raise RuntimeError("memory store refused the guardian's forget")
        gone.append(row.id)
    gone.extend(await _reject_versions(owner, chain, svc, actor=actor, note="guardian_forget", acting=acting, origin="admin"))
    can_erase = False
    if hasattr(svc, "erase_rows"):
        from memory_service import physical_erase_enabled

        can_erase = physical_erase_enabled()
    for c in (*twins, *chain):      # EVERY row's words first (see forget_row's ORDER), then the rest of the rows, the target LAST
        await pa._erase_history_words(owner, _explained_for(c.id, c), c.text or "")
    await pa._erase_history_words(owner, _explained_for(rid, ref), ref.text or "")
    await pa._apply_parked_words(owner, plan)               # every parked words id applied before the plan is cleared
    if can_erase:
        retry, noted, taken = await _begin_erase_note(svc, owner, gone, ref.id, plan)      # see forget_row
        rest = [g for g in taken if g != ref.id]
        if rest:
            erased = await svc.erase_rows(owner, rest, actor=actor, reason="forgotten by a guardian", acting=acting, finish_missing=retry)
            plan.note_erase(result=erased)
            if _physical_unconfirmed(erased):   # the target stays (rejected): the repeat finds it
                raise RuntimeError("physical erase did not confirm")
        done = await svc.erase_rows(owner, [ref.id], actor=actor, reason="forgotten by a guardian", acting=acting, finish_missing=retry)
        plan.note_erase(result=done)
        if _physical_unconfirmed(done):
            raise RuntimeError("physical erase did not confirm")
        await _end_erase_note(svc, owner, ref.id, noted)
    await plan.ok()
    logger.info("MEMORY_SPACE_GUARDIAN_FORGET rows=%d", len(gone))
    return "forgotten"


async def correct_row(user_id: str, row_id: str, new_text: str, *, utterance: str = "", session_id: Optional[str] = None,
                      svc: Any = None, acting: "Optional[memory_actor.Acting]" = None) -> str:
    """Correct ONE of the caller's rows to ``new_text`` through the EXISTING correction path
    (``correction_apply.apply_row_correction``: ``MemoryService.review(edit)`` supersedes - the old row is kept as history with
    ``superseded_by_id``, the new one carries the correcting words as its evidence under the user-class writer). The twin rows the
    same utterance left are retired too (``provenance_answers.fix``'s rule), so the old value cannot come back through a sibling.

    ``'corrected'`` | ``'gone'`` (absent / someone else's / not approved - one answer, no oracle) | ``'protected'`` (a curated
    row, :func:`curated_locked`) | ``'off'`` (``ZOE_CORRECTION_APPLY`` is off) | ``'refused'`` (no change, an opt-out, or the
    store refused the edit - e.g. it names a forgotten entity). Raises when the store cannot be read, or when a twin could not be
    retired (the same call again finishes it: a superseded row whose successor already holds ``new_text`` retires the rest).

    ``acting``: the member's snapshot when an entry point of the SAME request already built one (the screen's route, a spoken fix
    finishing its twins): it is carried unchanged to every ask. Only a caller with none (a direct call) gets one built here, as
    the first statement.
    """
    if acting is None:
        acting = memory_actor.member(user_id)
    import correction_apply

    svc = svc or pa._svc_default()
    rid = str(row_id or "").strip()
    new = " ".join(str(new_text or "").split())[:TEXT_MAX_CHARS]
    if not rid:
        return "gone"
    ref = await asyncio.wait_for(svc.get(rid), pa.READ_BUDGET_S)
    if ref is None or not pa._owns(ref.metadata or {}, user_id):
        return "gone"
    status = str((ref.metadata or {}).get("status") or "approved").lower()
    if status == "superseded" and new:
        # a RETRY of this very correction whose twin retire did not finish: the successor already holds ``new`` - finish the twins
        succ_id = str((ref.metadata or {}).get("superseded_by_id") or "")
        succ = await asyncio.wait_for(svc.get(succ_id), pa.READ_BUDGET_S) if succ_id else None
        if (succ is not None and pa._owns(succ.metadata or {}, user_id)
                and " ".join((succ.text or "").split()) == new and correction_apply.enabled()):
            twins = [tw for tw in await pa.twins_of(user_id, ref, svc=svc, strict=True) if tw.id != succ_id]
            await retire_twins(user_id, twins, svc, acting=acting)
            logger.info("MEMORY_SPACE_CORRECT user=%s twins=%d (retry finished)", user_id, len(twins))
            return "corrected"
        return "gone"
    if status != "approved":
        return "gone"
    if await curated_locked(user_id, ref.metadata):
        return "protected"
    if not correction_apply.enabled():
        return "off"
    if not new:
        return "refused"
    twins = await pa.twins_of(user_id, ref, svc=svc, strict=True)     # a failed lookup stops us BEFORE the edit: retryable, no blind write
    res = await correction_apply.apply_row_correction(user_id, rid, new, utterance=utterance or new, session_id=session_id,
                                                      svc=svc, acting=acting)
    if res is None:
        return "refused"
    await retire_twins(user_id, twins, svc, acting=acting)
    logger.info("MEMORY_SPACE_CORRECT user=%s twins=%d", user_id, len(twins))
    return "corrected"


async def retire_twins(user_id: str, twins: list, svc: Any, *, acting: "memory_actor.Acting") -> None:
    """Reject every twin that still holds the old value. RAISES when one could not be retired (the store refused or failed): a
    correction is not acknowledged while a sibling still recalls the old value; calling :func:`correct_row` again with the same
    words finishes the remaining twins (its superseded-retry path)."""
    failed = 0
    for tw in twins:
        try:
            if await svc.review(tw.id, decision="reject", actor=user_id, note="superseded by a correction", acting=acting) is None:
                failed += 1
        except Exception as exc:  # noqa: BLE001 - counted; the caller hears "not finished"
            logger.warning("memory_space: twin retire failed (%s)", type(exc).__name__)
            failed += 1
    if failed:
        raise RuntimeError(f"memory store did not retire {failed} twin row(s) of a correction")
