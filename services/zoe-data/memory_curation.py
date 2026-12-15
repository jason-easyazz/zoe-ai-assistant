"""memory_curation - caregiver curation (memories-space P7; owner decisions D7 / D9 / D10, 2026-10-19).

A household admin adds and edits memories ABOUT a child ("Juno's teacher is Ms Lee", "swimming is on Tuesdays") from the desktop
or phone Memories page, so the child can ask Zoe later. The rules, each enforced here and pinned by ``tests/test_memory_curation.py``:

* **Who curates (D7).** Every ADULT ADMIN is the implicit curator of every CHILD: no grant row. "Admin" is the session role AND the
  authoritative ``auth_users`` role; "adult" and "child" come from the account (``manner_block._account_is_adult``, ``member_modes``),
  never the data-plane ``users`` mirror. A guest, a child, a non-admin adult, a panel (device token or kiosk credential) and a
  request without a session never curate.
* **Adults (D9).** A member own word wins: an admin curates another ADULT only in a category that adult opted in THEMSELF
  (``memory_curation_optins``, default none). D8 (carers acting without consent) is a legal question and is not built.
* **Authority (D9).** A curated row is written by the ``curator`` writer: class ``curated`` (``memory_authority``), above the
  member own passing statements and review UI. A contradicting remark of the child is held as a ``disputed`` note against it
  (``contradicts_id``) for the curator to keep or accept here. When an adult opts a category out again, its curated rows are
  released (restamped ``user_stated``: the adult word wins again); opting back in protects them again.
* **Sensitive (D10).** Health, medication and money are refused unless a curator turned that category on for the child (or the
  adult opted it in). The category is checked against the TEXT too (``restraint`` + ``provenance_answers.sensitive_classes``):
  "allergic to peanuts" filed under Routines is refused, not hidden. Feelings, family conflict and grief are never curated.
* **Provenance.** Every row carries ``curated_by`` / ``curated_by_name`` / ``curated_at`` / ``curated_via`` / ``curated_category``
  / ``curated_sensitive`` (first-class, ``memory_service.CURATED_KEYS``) beside the writer stamps. Every action is audited in
  ``memory_curation_audit`` BEFORE it runs (fail-closed) and again when it finished: ids and a category, never text.
* **Never on the wall (D11).** A sensitive curated row is private by category (``provenance_answers.sensitive_classes``), so the
  panel counts it and never shows or speaks it. The curation routes refuse a panel outright.
* **Guardian-stated, never inferred (person-centred memory D1 / D7, accepted 2026-11-03).** What a curator types or says is the
  guardian's own statement: written at once, approved, with provenance ``authority=user_stated`` (``memory_authority.authority_of``
  of the ``curated`` class) and the author the curator's VERIFIED identity (``curated_by``: the member session, or the curator's own
  voice session / fresh PIN at the panel - never the panel binding). Nothing here asks a model: the category, the "User ..."
  rewrite and the spoken parse are deterministic. A model-inferred fact about a child is never written through this module (it
  stays approve-before-write in the confirm queue), and no mood / feelings class is ever filed (``NEVER``).
* **Forgotten means forever.** A note that names something forgotten - in the member's ledger OR the curator's own (a forgotten
  child) - is refused (409) before anything is written; a ledger outage refuses too (503, the strict lookups of
  ``memory_forgotten``). The curator path is never an explicit re-teach (``memory_forgotten.EXPLICIT_RETEACH_WRITERS``): only the
  person's own verified re-teach lifts a forget.
* **Forget is audited.** A curator forget rejects the row through ``MemoryService.review`` (its audit row), then erases it for
  real when physical erase is on - the same steps as any forget. The child cannot forget or correct it (``memory_space``).

A curator sees ONLY the curated rows of the member and the notes held against them - never the other memories of the member.
Pure of HTTP: ``routers/memories_curation.py`` turns :class:`CurationRefused` into a status code. Flag ``ZOE_MEMORIES_CURATORS``
(default OFF): off = the routes answer 404 and nothing here runs.
"""
from __future__ import annotations

import memory_actor
import asyncio
import datetime
import hashlib
import logging
import re
import uuid
from dataclasses import dataclass, field
from typing import Any, Optional

import typed_env
from typed_env import env_bool

logger = logging.getLogger(__name__)

WRITER = "curator"
CATEGORIES = ("routines", "people", "school", "dates", "likes", "other")
SENSITIVE = ("health", "medication", "money")
ALL_CATEGORIES = CATEGORIES + SENSITIVE
LABELS = {"routines": "Routines", "people": "People", "school": "School", "dates": "Important dates", "likes": "Likes",
          "other": "Other", "health": "Health", "medication": "Medication", "money": "Money"}
#: classes a curator never files for someone else (feelings are the member own; conflict and grief are not notes; owner D10,
#: 2026-10-19). This is NOT an affect-off rule for anyone: the member's OWN affective memory (children included) is untouched
#: (emotional-safety-note section 4, owner decision 2026-11-03) - only a third party's note about their feelings is refused.
NEVER = frozenset({"affect", "family_conflict", "grief", "mood"})
TEXT_MAX = 280
ADMIN_ROLES = frozenset({"admin", "family-admin"})


def _admin_roles() -> frozenset:
    """The admin role set for ONE decision (one flag read): ``ADMIN_ROLES``, or the unified set when ``identity`` is listed in
    ``ZOE_PERMISSIONS`` (permissions P0, D17)."""
    if "identity" in typed_env.flag("ZOE_PERMISSIONS"):
        import permissions_identity

        return permissions_identity.ADMIN_ACCOUNT_ROLES
    return ADMIN_ROLES


class CurationRefused(Exception):
    """``status`` is the HTTP code, ``detail`` a safe sentence (never row text of anyone)."""

    def __init__(self, status: int, detail: str):
        super().__init__(detail)
        self.status, self.detail = status, detail


def enabled() -> bool:
    """``ZOE_MEMORIES_CURATORS`` - default OFF, read per call."""
    return env_bool("ZOE_MEMORIES_CURATORS", default=False)


def _require_enabled() -> None:
    """Flag-dark in the SERVICE layer too, not only at the routes: an internal caller with the flag off changes nothing."""
    if not enabled():
        raise CurationRefused(404, "Not Found")


def _now() -> str:
    return datetime.datetime.now(datetime.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


async def _rows(db, sql: str, params: tuple = ()) -> list:
    cur = await db.execute(sql, params)
    return list(await cur.fetchall())


# -- accounts ---------------------------------------------------------------------------------------

@dataclass
class Account:
    user_id: str
    name: str
    role: str
    kind: str            # "adult" | "child" | "" (unknown / guest / not a household member)

    @property
    def short(self) -> str:
        return (self.name or "").split(" ")[0] or self.user_id


async def account(db, user_id: str) -> Account:
    """The AUTHORITATIVE account: ``auth_users`` role + ``member_modes``. Unknown = kind "". Raises on a failed read."""
    import manner_block
    import persona_layer

    uid = (user_id or "").strip()
    got = await _rows(db, "SELECT role FROM auth_users WHERE user_id = ?", (uid,)) if uid else []
    if not got or manner_block.is_guest(uid):
        return Account(uid, "", "", "")
    role = str(got[0][0] or "").strip().lower()
    names = await _rows(db, "SELECT name FROM users WHERE id = ?", (uid,))
    name = str((names[0][0] if names else "") or "").strip()[:40] or uid
    if await manner_block._account_is_adult(uid, db=db):
        kind = "adult"
    else:
        member = await persona_layer.load_member_mode(uid, db=db)
        kind = "child" if (role == "child" or member.minor or member.mode in manner_block.MINOR_MODES) else ""
    return Account(uid, name, role, kind)


async def require_curator(db, user: dict) -> Account:
    """The curator behind an already-identified member session (``memory_space.require_member`` ran first): an adult admin."""
    me = await account(db, str(user.get("user_id") or ""))
    admins = _admin_roles()
    if str(user.get("role") or "") not in admins or me.role not in admins or me.kind != "adult":
        raise CurationRefused(403, "Only a grown-up household admin can add memories for someone.")
    return me


# -- opt-ins ----------------------------------------------------------------------------------------

async def live_optins(db, member_id: str) -> dict:
    """category -> who turned it on, for the live (not revoked) opt-ins of ``member_id``."""
    rows = await _rows(db, "SELECT category, opted_in_by FROM memory_curation_optins WHERE member_user_id = ? "
                           "AND revoked_at IS NULL", (member_id,))
    return {str(r[0]): str(r[1]) for r in rows}


@dataclass
class Policy:
    member: Account
    allowed: frozenset
    sensitive_on: frozenset = field(default_factory=frozenset)


async def policy(db, curator: Account, member_id: str) -> Policy:
    """What ``curator`` may curate for ``member_id``. A child: every ordinary category, plus the sensitive ones a curator turned
    on. An adult: only what that adult opted in THEMSELF. Refuses yourself, a non-member and an adult with no opt-in. The curator
    is re-read from the account here (never trusted from the caller's ``Account``), so a forged one curates nothing."""
    _require_enabled()
    real = await account(db, curator.user_id)
    if real.role not in _admin_roles() or real.kind != "adult":
        raise CurationRefused(403, "Only a grown-up household admin can add memories for someone.")
    if member_id == curator.user_id:
        raise CurationRefused(400, "These are your own memories: add them on your own Memories page.")
    member = await account(db, member_id)
    if member.kind not in ("adult", "child"):
        raise CurationRefused(404, "That is not someone in the household.")
    opts = await live_optins(db, member.user_id)
    if member.kind == "child":
        on = frozenset(c for c in SENSITIVE if c in opts)
        return Policy(member, frozenset(CATEGORIES) | on, on)
    own = frozenset(c for c, by in opts.items() if by == member.user_id and c in ALL_CATEGORIES)
    if not own:
        raise CurationRefused(403, f"{member.short} has not asked for help with any memories.")
    return Policy(member, own, frozenset(c for c in own if c in SENSITIVE))


def _sensitive_of(text: str) -> set:
    import provenance_answers as pa
    import restraint

    return set(restraint.classify(text)).union(pa.sensitive_classes(text))


def check_text(text: str, category: str, pol: Policy) -> tuple:
    """``(clean text, category, sensitive)`` or :class:`CurationRefused`. The category must be allowed, and the words must not be
    a sensitive class the category does not name (health words filed under Routines are refused, not hidden)."""
    clean = " ".join(str(text or "").split())[:TEXT_MAX]
    cat = str(category or "").strip().lower()
    if len(clean) < 3:
        raise CurationRefused(422, "Write the memory in a short sentence.")
    if cat not in ALL_CATEGORIES:
        raise CurationRefused(422, "Pick a category for this memory.")
    found = _sensitive_of(clean)
    if found.intersection(NEVER):
        raise CurationRefused(422, "Feelings, family arguments and grief are not something I keep notes about for someone else.")
    needs = set(c for c in ("health", "money") if c in found)
    if cat in SENSITIVE:
        needs.add("health" if cat == "medication" else cat)
    for need in sorted(needs):
        fits = cat in (("health", "medication") if need == "health" else (need,))
        if not fits:
            raise CurationRefused(422, f"That sounds like {LABELS[need].lower()} information. File it under {LABELS[need]}.")
    if cat not in pol.allowed:
        who = pol.member.short
        if pol.member.kind == "child":
            raise CurationRefused(403, f"{LABELS[cat]} notes for {who} are off. Turn them on first.")
        raise CurationRefused(403, f"{who} has not asked for help with {LABELS[cat].lower()}.")
    return clean, cat, cat in SENSITIVE


def _store_text(clean: str, member: Account) -> str:
    """The memory store convention ("User ..."): a sentence that starts with the member name names them as the user."""
    first = (member.name or "").split(" ")[0]
    if first and len(first) >= 2:
        m = re.match(rf"^{re.escape(first)}(’s|\x27s|s\x27)?\b", clean, re.IGNORECASE)
        if m:
            return ("User" + ("\x27s" if m.group(1) else "")) + clean[m.end():]
    return clean


def show_text(stored: str, member: Account) -> str:
    """The stored row as the curator reads it: "User" back to the member name."""
    first = (member.name or "").split(" ")[0] or "They"
    return re.sub(r"^User\b", first, stored or "")


# -- audit (fail-closed) ----------------------------------------------------------------------------

def row_ref(row_id: str) -> str:
    return hashlib.sha256(str(row_id or "").encode()).hexdigest()[:16] if row_id else ""


async def audit(db, *, actor: str, member: str, action: str, phase: str, category: str = "", row_id: str = "",
                ok: Optional[bool] = None) -> None:
    """One audit row: ids, an action word, a category and a hash of the row id - never text. RAISES when it cannot be written."""
    await db.execute("INSERT INTO memory_curation_audit (id, at, actor_user_id, member_user_id, action, category, row_ref, phase, ok) "
                     "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
                     (uuid.uuid4().hex, _now(), actor, member, action, category or None, row_ref(row_id) or None, phase,
                      None if ok is None else (1 if ok else 0)))
    await db.commit()


async def _audited(db, actor: str, member: str, action: str, category: str = "", row_id: str = "") -> None:
    try:
        await audit(db, actor=actor, member=member, action=action, phase="requested", category=category, row_id=row_id)
    except Exception as exc:  # noqa: BLE001
        logger.error("memory_curation: audit not writable (%s) - nothing changed", type(exc).__name__)
        raise CurationRefused(503, "The audit log is unavailable, so nothing was changed.")


async def _finished(db, actor: str, member: str, action: str, ok: bool, category: str = "", row_id: str = "") -> None:
    try:
        await audit(db, actor=actor, member=member, action=action, phase="finished", category=category, row_id=row_id, ok=ok)
    except Exception as exc:  # noqa: BLE001 - the change is made; the requested row already names it
        logger.warning("memory_curation: finished-audit not written (%s)", type(exc).__name__)


# -- rows -------------------------------------------------------------------------------------------

def _svc(svc: Any = None) -> Any:
    if svc is not None:
        return svc
    from memory_service import get_memory_service

    return get_memory_service()


def _is_curated(meta: dict, member_id: str) -> bool:
    return (str(meta.get("origin") or "") == WRITER
            and str(meta.get("user_id") or meta.get("wing") or "") == member_id)


def _view(ref: Any, member: Account) -> dict:
    md = ref.metadata or dict()
    return dict(id=ref.id, text=show_text(ref.text, member), category=str(md.get("curated_category") or "other"),
                sensitive=bool(md.get("curated_sensitive")), added_by=str(md.get("curated_by_name") or ""),
                added_at=str(md.get("curated_at") or ""))


async def _all_rows(svc: Any, user_id: str, status: str) -> list:
    """EVERY row of ``user_id`` in ``status`` - never a page: a curated note older than the newest N rows must stay reachable for
    edit / forget / held (a page limit applied BEFORE the curated filter silently hid it). A storage failure refuses (503) rather
    than reading as an empty list."""
    from memory_service import MemoryServiceError

    try:
        return list(await svc.list_all_by_status_strict(user_id=user_id, status=status))
    except MemoryServiceError as exc:
        logger.warning("memory_curation: rows not readable (%s) - nothing shown or changed", type(exc).__name__)
        raise CurationRefused(503, "I can't read the notes right now, so nothing was changed.")


async def curated_rows(pol: Policy, *, svc: Any = None, hidden: bool = False) -> list:
    """The curated rows of the member the curator may see and change: only in a category that is allowed NOW (a child sensitive
    category switched off again hides its notes until it is switched back on), and for an adult only the protected ones.
    ``hidden=True`` returns the others instead (counted on the page, never shown)."""
    import memory_authority as auth

    out = []
    for ref in await _all_rows(_svc(svc), pol.member.user_id, "approved"):
        md = ref.metadata or dict()
        if not _is_curated(md, pol.member.user_id):
            continue
        if pol.member.kind == "adult" and md.get("authority_class") != auth.CURATED:
            continue                                     # released to the adult (opted out): theirs, not the curator
        if (str(md.get("curated_category") or "other") in pol.allowed) != hidden:
            out.append(ref)
    return out


async def _one(pol: Policy, row_id: str, svc: Any) -> Any:
    rows = dict((r.id, r) for r in await curated_rows(pol, svc=svc))
    ref = rows.get(str(row_id or ""))
    if ref is None:
        raise CurationRefused(404, "That note is not there any more.")
    return ref


def _stamps(curator: Account, cat: str, sensitive: bool, via: str) -> dict:
    return dict(curated_by=curator.user_id, curated_by_name=curator.name, curated_at=_now(), curated_via=via,
                curated_category=cat, curated_sensitive=bool(sensitive))


FORGOTTEN_DETAIL = "That names something that was forgotten, so I won't add it back."


async def refuse_forgotten(curator: Account, member: Account, clean: str, stored: str) -> None:
    """Forgotten means forever: refuse a note naming anything the MEMBER forgot, or anything the CURATOR forgot (a forgotten child
    included), before a word is written. Strict lookups (``memory_forgotten``): an outage refuses rather than risk a resurrection."""
    import memory_forgotten
    from memory_tombstones import matching_tombstone

    # the curator's ledger is asked about the MEMBER too (their account name), so a note that never names a forgotten child is
    # still refused for that child
    checks = ((member.user_id, stored), (member.user_id, clean), (curator.user_id, clean),
              (curator.user_id, member.name), (curator.user_id, (member.name or "").split(" ")[0]))
    try:
        for uid, words in checks:
            if not words:
                continue
            if matching_tombstone(uid, words) or await memory_forgotten.matches(uid, words, near=True, strict=True):
                raise CurationRefused(409, FORGOTTEN_DETAIL)
    except CurationRefused:
        raise
    except Exception as exc:  # noqa: BLE001 - LedgerUnavailable or any read failure: fail closed
        logger.warning("memory_curation: forget ledger unavailable (%s) - nothing written", type(exc).__name__)
        raise CurationRefused(503, "I can't check what was forgotten right now, so nothing was added.")


# One lock per MEMBER serialises a curator's permission-check -> write with the member's own opt-in / opt-out (restamp + revoke): an
# opt-out that lands between a curator's policy read and its ingest would otherwise leave a ``curated`` note in a category that is
# now OFF - one the curator cannot reach through ``policy`` and the adult's own edit / forget refuse. In-process (zoe-data is one process).
_member_locks: dict = {}


def _member_lock(member_id: str) -> asyncio.Lock:
    return _member_locks.setdefault(str(member_id or ""), asyncio.Lock())


async def add(db, curator: Account, member_id: str, text: str, category: str, *, via: str = "desktop", svc: Any = None,
              acting: "Optional[memory_actor.Member]" = None) -> dict:
    if acting is None:      # ``by_voice`` hands in the snapshot it took before its own reads; only a direct call builds one HERE
        acting = memory_actor.member(curator.user_id)      # the erase stamps of when the curator asked, not of when the lock came free
    async with _member_lock(member_id):
        return await _add_locked(db, curator, member_id, text, category, via=via, svc=svc, acting=acting)


async def _add_locked(db, curator: Account, member_id: str, text: str, category: str, *, via: str, svc: Any,
                      acting: memory_actor.Member) -> dict:
    pol = await policy(db, curator, member_id)
    clean, cat, sensitive = check_text(text, category, pol)
    await refuse_forgotten(curator, pol.member, clean, _store_text(clean, pol.member))
    await _audited(db, curator.user_id, pol.member.user_id, "add", cat)
    ref = await _svc(svc).ingest(
        _store_text(clean, pol.member), user_id=pol.member.user_id, source=WRITER, origin=WRITER, memory_type="fact",
        confidence=0.95, status="approved", scope="personal", tags=["curated", "curated:" + cat],
        metadata=_stamps(curator, cat, sensitive, via), acting=acting)
    await _finished(db, curator.user_id, pol.member.user_id, "add", ref is not None, cat, getattr(ref, "id", ""))
    if ref is None or str((ref.metadata or dict()).get("status") or "") != "approved":
        raise CurationRefused(409, "I could not save that one.")
    logger.info("MEMORY_CURATED action=add member_kind=%s category=%s", pol.member.kind, cat)
    return _view(ref, pol.member)


async def edit(db, curator: Account, member_id: str, row_id: str, text: str, *, via: str = "desktop", svc: Any = None,
               acting: "Optional[memory_actor.Member]" = None) -> dict:
    if acting is None:      # a caller of the SAME request (``decide_held``: accept) hands in its own snapshot; only a direct call builds one
        acting = memory_actor.member(curator.user_id)
    async with _member_lock(member_id):
        return await _edit_locked(db, curator, member_id, row_id, text, via=via, svc=svc, acting=acting)


async def _edit_locked(db, curator: Account, member_id: str, row_id: str, text: str, *, via: str, svc: Any,
                       acting: memory_actor.Member) -> dict:
    pol = await policy(db, curator, member_id)
    old = await _one(pol, row_id, svc)
    clean, cat, sensitive = check_text(text, str((old.metadata or dict()).get("curated_category") or "other"), pol)
    await refuse_forgotten(curator, pol.member, clean, _store_text(clean, pol.member))
    await _audited(db, curator.user_id, pol.member.user_id, "edit", cat, old.id)
    ref = await _svc(svc).review(old.id, decision="edit", actor=curator.user_id, origin=WRITER,
                                 edits=_store_text(clean, pol.member), note="edited by a curator",
                                 metadata=_stamps(curator, cat, sensitive, via), acting=acting)
    await _finished(db, curator.user_id, pol.member.user_id, "edit", ref is not None, cat, old.id)
    if ref is None:
        raise CurationRefused(409, "I could not change that one.")
    return _view(ref, pol.member)


async def _rejected_curated(pol: Policy, row_id: str, svc: Any) -> Any:
    """A curated row already rejected by an earlier forget whose physical erase did not finish (retryable, never stranded)."""
    for ref in await _all_rows(_svc(svc), pol.member.user_id, "rejected"):
        md = ref.metadata or dict()
        if ref.id == str(row_id or "") and _is_curated(md, pol.member.user_id):
            # rejection alone does not prove a curator forget was interrupted: re-apply what ``curated_rows`` applies NOW - the
            # category must still be allowed, and an adult's released (opted-out) note is theirs, not the curator's
            import memory_authority as auth

            if pol.member.kind == "adult" and md.get("authority_class") != auth.CURATED:
                return None
            if str(md.get("curated_category") or "other") not in pol.allowed:
                return None
            return ref
    return None


async def _earlier_revisions(pol: Policy, ref: Any, svc: Any) -> list:
    """The ids of the earlier curated revisions of ``ref`` (an edit keeps the old text as a ``superseded`` row linked by
    ``supersedes_id``): forgetting the note must erase them too, or the old wording - medical text included - stays on disk.
    Only curated rows of this member; a cycle ends the walk."""
    prior = dict((r.id, r) for r in await _all_rows(svc, pol.member.user_id, "superseded")
                 if _is_curated(r.metadata or dict(), pol.member.user_id))
    out: list = []
    cur = str((ref.metadata or dict()).get("supersedes_id") or "")
    while cur in prior and cur not in out:
        out.append(cur)
        cur = str((prior[cur].metadata or dict()).get("supersedes_id") or "")
    return out


async def forget(db, curator: Account, member_id: str, row_id: str, *, svc: Any = None) -> None:
    """The audited forget: reject through ``MemoryService.review`` (its audit row), then erase for real when physical erase is on.
    A retry after a failed erase finds the already-rejected row and finishes the erase. Holds the member's lock (the one ``edit`` and
    the opt-out take) across lookup, rejection and erase: a concurrent edit cannot supersede the row between them, which would leave
    the approved successor standing behind a ``forgotten`` answer."""
    acting = memory_actor.member(curator.user_id)
    async with _member_lock(member_id):
        await _forget_locked(db, curator, member_id, row_id, svc=svc, acting=acting)


async def _forget_locked(db, curator: Account, member_id: str, row_id: str, *, svc: Any, acting: memory_actor.Member) -> None:
    from memory_service import physical_erase_enabled

    svc = _svc(svc)
    pol = await policy(db, curator, member_id)
    try:
        old = await _one(pol, row_id, svc)
        rejected = False
    except CurationRefused:
        old = await _rejected_curated(pol, row_id, svc)
        if old is None:
            raise
        rejected = True
    import os_shadow
    await os_shadow.forget_for_erase(pol.member.user_id)
    async def _plan_rows() -> list:      # the row AND its earlier (superseded) revisions: every id the erase below will take
        return [old.id, *await _earlier_revisions(pol, old, svc)]

    plan = await os_shadow.plan_erase(pol.member.user_id, rows=_plan_rows)    # PARK FIRST: durable before the row is hidden
    cat = str((old.metadata or dict()).get("curated_category") or "")
    await _audited(db, curator.user_id, pol.member.user_id, "forget", cat, old.id)
    ok = rejected or await svc.review(old.id, decision="reject", actor=curator.user_id, origin=WRITER,
                                      note="removed by a curator", acting=acting) is not None
    if ok and hasattr(svc, "erase_rows") and physical_erase_enabled():
        chain = await _earlier_revisions(pol, old, svc)
        erased = await svc.erase_rows(pol.member.user_id, [old.id, *chain], actor=curator.user_id,
                             reason="curated note removed by a curator", acting=acting)
        plan.note_erase(result=erased)
        phys = erased.get("physical") if isinstance(erased, dict) else None
        if isinstance(phys, dict) and phys.get("ok") is False:
            # the rows are gone but the physical scrub did not confirm: the words may still be on disk, so this is NOT "removed" (the
            # rule memory_space.forget_row keeps). The plan stays parked, so the shadow's replay finishes the scrub without a retry.
            await _finished(db, curator.user_id, pol.member.user_id, "forget", False, cat, old.id)
            raise CurationRefused(503, "I've hidden that one but couldn't finish erasing it just now. I'll finish it shortly.")
    if ok:
        await plan.ok()
    await _finished(db, curator.user_id, pol.member.user_id, "forget", ok, cat, old.id)
    if not ok:
        raise CurationRefused(409, "I could not remove that one.")


async def held(db, curator: Account, member_id: str, *, svc: Any = None) -> list:
    """Notes held against curated rows: what the member said that disagreed (``disputed``, ``contradicts_id`` a curated row)."""
    pol = await policy(db, curator, member_id)
    svc = _svc(svc)
    mine = dict((r.id, r) for r in await curated_rows(pol, svc=svc))
    # An accept that edited the curated row but did not close the held note leaves the note pointing at the SUPERSEDED row:
    # follow it to the row that replaced it, so the note stays visible and a retry can close it.
    succ = dict((r.id, str((r.metadata or dict()).get("superseded_by_id") or ""))
                for r in await _all_rows(svc, pol.member.user_id, "superseded")
                if _is_curated(r.metadata or dict(), pol.member.user_id))
    out = []
    for ref in await _all_rows(svc, pol.member.user_id, "disputed"):
        cid = str((ref.metadata or dict()).get("contradicts_id") or "")
        seen = set()
        while cid not in mine and cid in succ and cid not in seen:        # any number of failed accepts; a cycle ends it
            seen.add(cid)
            cid = succ[cid]
        against = mine.get(cid)
        if against is not None:
            out.append(dict(id=ref.id, text=show_text(ref.text, pol.member), against=_view(against, pol.member)))
    return out


async def decide_held(db, curator: Account, member_id: str, held_id: str, action: str, *, svc: Any = None) -> dict:
    """``keep``: the curated note stands, the held note is dismissed. ``accept``: the curated note becomes what the member said."""
    acting = memory_actor.member(curator.user_id)
    if action not in ("keep", "accept"):
        raise CurationRefused(422, "Choose keep or accept.")
    svc = _svc(svc)
    notes = dict((h["id"], h) for h in await held(db, curator, member_id, svc=svc))
    note = notes.get(str(held_id or ""))
    if note is None:
        raise CurationRefused(404, "That note is not there any more.")
    cat = note["against"]["category"]
    await _audited(db, curator.user_id, member_id, "held_" + action, cat, held_id)      # before anything changes
    out = dict(kept=True)
    if action == "accept":
        out = await edit(db, curator, member_id, note["against"]["id"], note["text"], svc=svc, acting=acting)
    ok = await svc.review(held_id, decision="reject", actor=curator.user_id, origin=WRITER,
                          note="held note: the curator chose " + action, acting=acting) is not None
    await _finished(db, curator.user_id, member_id, "held_" + action, ok, cat, held_id)
    if not ok:
        raise CurationRefused(409, "I could not close that note. Try again.")
    return out


# -- opt-in settings --------------------------------------------------------------------------------

async def _set_optin(db, member_id: str, category: str, on: bool, actor: str) -> bool:
    """Turn ``category`` on / off for ``member_id``. True when something changed."""
    live = await live_optins(db, member_id)
    if on == (category in live):
        return False
    now = _now()
    if on:
        await db.execute("INSERT INTO memory_curation_optins (member_user_id, category, opted_in_by, opted_in_at, revoked_at, revoked_by) "
                         "VALUES (?, ?, ?, ?, NULL, NULL) ON CONFLICT (member_user_id, category) DO UPDATE SET opted_in_by = ?, "
                         "opted_in_at = ?, revoked_at = NULL, revoked_by = NULL", (member_id, category, actor, now, actor, now))
    else:
        await db.execute("UPDATE memory_curation_optins SET revoked_at = ?, revoked_by = ? WHERE member_user_id = ? AND category = ?",
                         (now, actor, member_id, category))
    await db.commit()
    return True


def _category_list(keys) -> list:
    return [dict(key=c, label=LABELS[c], sensitive=c in SENSITIVE) for c in ALL_CATEGORIES if c in keys]


async def set_child_sensitive(db, curator: Account, child_id: str, category: str, on: bool) -> dict:
    """A curator turns a sensitive category on / off for a CHILD (D10: off by default)."""
    _require_enabled()
    cat = str(category or "").lower()
    if cat not in SENSITIVE:
        raise CurationRefused(422, "Only health, medication and money are switched on separately.")
    if child_id == curator.user_id:
        raise CurationRefused(400, "These are your own memories.")
    member = await account(db, child_id)
    if member.kind != "child":
        raise CurationRefused(403, "Only the person themself can turn this on for an adult.")
    action = "sensitive_on" if on else "sensitive_off"
    await _audited(db, curator.user_id, child_id, action, cat)
    changed = await _set_optin(db, child_id, cat, on, curator.user_id)
    await _finished(db, curator.user_id, child_id, action, True, cat)
    return dict(category=cat, on=on, changed=changed)


async def my_settings(db, user_id: str) -> dict:
    """The member own view: which categories are opted in (an adult may change them; a child sees what a grown-up turned on)."""
    _require_enabled()
    me = await account(db, user_id)
    if me.kind not in ("adult", "child"):
        raise CurationRefused(403, "Sign in to see this.")
    live = await live_optins(db, user_id)
    on = sorted(c for c, by in live.items() if me.kind == "child" or by == user_id)
    return dict(kind=me.kind, categories=_category_list(ALL_CATEGORIES), on=on, editable=me.kind == "adult")


async def set_my_optin(db, user_id: str, category: str, on: bool, *, svc: Any = None) -> dict:
    """An ADULT opts one of their own categories in to (or out of) curation. Out releases the curated rows of that category
    (restamped ``user_stated``: their own word wins again); back in protects them again."""
    acting = memory_actor.member(user_id)
    _require_enabled()
    cat = str(category or "").lower()
    if cat not in ALL_CATEGORIES:
        raise CurationRefused(422, "Pick a category.")
    me = await account(db, user_id)
    if me.kind != "adult":
        raise CurationRefused(403, "A grown-up in your household looks after this for you.")
    action = "optin" if on else "optout"
    await _audited(db, user_id, user_id, action, cat)
    svc = _svc(svc)
    # Exhaustive and fail-loud (a storage failure raises -> 503, nothing half-applied). An opt-OUT releases the rows BEFORE the
    # setting flips: a failure leaves the category on and the rows protected, never "off" with rows still locked. An opt-IN
    # flips the setting first, then protects.
    async def _restamp() -> int:
        rows = await svc.list_all_by_status_strict(user_id=user_id, status="approved")
        ids = [r.id for r in rows
               if _is_curated(r.metadata or dict(), user_id) and str((r.metadata or dict()).get("curated_category") or "") == cat]
        return await svc.set_curated_standing(user_id, ids, protect=on, actor=user_id, acting=acting) if ids else 0

    restamped = 0
    async with _member_lock(user_id):         # the whole restamp -> flip -> restamp is one step against a curator's add / edit
        if not on:
            restamped = await _restamp()
        changed = await _set_optin(db, user_id, cat, on, user_id)
        if on:
            restamped = await _restamp()
    await _finished(db, user_id, user_id, action, True, cat)
    return dict(category=cat, on=on, changed=changed, rows=restamped)


async def members_for(db, curator: Account) -> list:
    """The people ``curator`` may curate: every child, and every adult with at least one opt-in of their own. No memory content."""
    out = []
    for row in await _rows(db, "SELECT user_id FROM auth_users ORDER BY user_id"):
        uid = str(row[0] or "")
        if not uid or uid == curator.user_id:
            continue
        try:
            pol = await policy(db, curator, uid)
        except CurationRefused:
            continue
        out.append(dict(user_id=pol.member.user_id, name=pol.member.name, kind=pol.member.kind,
                        categories=_category_list(pol.allowed), sensitive_on=sorted(pol.sensitive_on),
                        sensitive_switchable=list(SENSITIVE) if pol.member.kind == "child" else []))
    return out


# -- by voice: the curator own verified session at the panel ----------------------------------------

_VOICE_RE = re.compile(
    r"^\W*(?:(?:hey|ok(?:ay)?|zoe)[\s,]+)*(?:please\s+)?(?:can\s+you\s+)?remember\s+(?:that\s+)?"
    r"(?P<name>[A-Za-z][A-Za-z-]{1,30})(?P<pos>’s|\x27s)?\s+(?P<rest>\S.{2,240}?)[\s.!?]*$", re.IGNORECASE | re.DOTALL)
#: words the name slot must never take ("remember that I ...", "remember to ...": the member own teach path, unchanged)
_NOT_A_NAME = frozenset(("i", "im", "me", "my", "we", "our", "us", "you", "your", "to", "the", "this", "it", "its", "that", "there",
                         "they", "he", "she", "his", "her", "a", "an", "when", "where", "what", "how", "if", "about", "everything"))
_SCHOOL_RE = re.compile(r"\b(?:school|teacher|class(?:room)?|homework|kindy|kindergarten|daycare|bus|uniform)\b", re.IGNORECASE)
_DATES_RE = re.compile(r"\b(?:birthday|anniversary|born\s+on|due\s+date)\b", re.IGNORECASE)
_MEDS_RE = re.compile(r"\b(?:medicines?|medications?|meds?|tablets?|pills?|prescriptions?|inhalers?|puffers?|ventolin|epipens?|doses?)\b", re.IGNORECASE)
SAVED_REPLY = "Okay, I\x27ll remember that for {name}."
AMBIGUOUS_REPLY = "I know more than one {name}. Add it on your phone, in Family memories."
OFF_RECORD_REPLY = "Okay, that's off the record, so I won't keep it."


def _off_record(speaker_id: str, text: str, sentence: str) -> bool:
    """Did the SPEAKER put this turn off the record? ``fast_tiers._provenance_tier`` claims the turn against the speaker's id, but the
    curated note is written under the MEMBER's id, so the ingest choke point (which checks the member's marks) would not see it:
    the curator path asks the speaker's marks itself, before anything is written. A cue in these very words counts too. Fails CLOSED
    (a broken check keeps nothing)."""
    try:
        import memory_provenance as mp

        if not mp.enabled():
            return False
        return bool(mp.parse_off_record(text) is not None or mp.is_off_record(speaker_id, text)
                    or mp.blocks_write(speaker_id, sentence, text))
    except Exception:  # noqa: BLE001
        logger.warning("memory_curation: off-the-record check failed - nothing written")
        return True


def parse_voice(text: str) -> Optional[tuple]:
    """``(name, sentence)`` for "remember that Juno\x27s swimming is on Tuesdays", else None. Pure."""
    m = _VOICE_RE.match(text or "")
    if not m or m.group("name").lower() in _NOT_A_NAME:
        return None
    name = m.group("name")
    return name, name + (m.group("pos") or "") + " " + m.group("rest").strip()


def guess_category(sentence: str, pol: Policy) -> str:
    """The category a spoken note goes under: medication / health / money by the words (refused unless opted in), else by topic.
    A medication word is ALWAYS medication: never downgraded to an enabled Health switch when Medication is off (no human picks
    the category on this path, so the per-member medication switch stays an independent wall). ``pol`` is unused on purpose."""
    import provenance_answers as pa

    if _MEDS_RE.search(sentence):
        return "medication"
    found = _sensitive_of(sentence)
    if "health" in found:
        return "health"
    if "money" in found:
        return "money"
    for cat, rx in (("school", _SCHOOL_RE), ("dates", _DATES_RE), ("routines", pa._ROUTINE_RE), ("likes", pa._PREF_RE),
                    ("people", pa._RELATION_RE)):
        if rx.search(sentence):
            return cat
    return "other"


async def by_voice(text: str, member_id: str, *, svc: Any = None) -> Optional[str]:
    """A curator says "remember that Juno\x27s swimming is on Tuesdays" in THEIR OWN verified panel session (the caller passes the
    turn identity, never the panel binding). The spoken reply, or None when this is not a curation turn (not the shape, the flag is
    off, the speaker is not an adult admin, or the name is none of the people they curate): the existing teach path then runs."""
    from db_compat import get_compat_db

    if not enabled():
        return None
    got = parse_voice(text)
    if got is None:
        return None
    name, sentence = got
    acting = memory_actor.member(member_id)      # the curator's snapshot from when they spoke: before the connection, the account and the people are read
    async with get_compat_db() as db:
        me = await account(db, member_id)
        if me.role not in _admin_roles() or me.kind != "adult":
            return None
        matches = [m for m in await members_for(db, me) if m["name"].split(" ")[0].lower() == name.lower()]
        if not matches:
            return None
        if len(matches) > 1:
            return AMBIGUOUS_REPLY.format(name=name)
        if _off_record(member_id, text, sentence):
            return OFF_RECORD_REPLY                      # the curator asked not to keep it: no note for anyone
        try:
            pol = await policy(db, me, matches[0]["user_id"])
            cat = guess_category(sentence, pol)
            if pol.member.kind == "adult" and cat not in pol.allowed:
                return None                              # not a category the adult opted in: their own word, untouched (D9)
            await add(db, me, pol.member.user_id, sentence, cat, via="voice", svc=svc, acting=acting)
        except CurationRefused as exc:
            return exc.detail
    return SAVED_REPLY.format(name=name)
