"""auth_handoff — ONE engine for "connect an app or account: QR on the panel, finish on the phone".

VISION principle 8 (B7.5): the panel shows a QR, the person finishes on their
phone, and the panel card reflects completion LIVE. Each provider flow keeps its
own phone page and its own phone token; this module owns what they used to lack
or copy: the handoff record, its status, the panel's QR, the Telegram "send to my
phone" link, and the live push back to the panel.

    start(kind, …)      → the record + an opaque single-use QR handle (setup_qr)
    status(id)          → pending | awaiting_phone | completing | done | error
    send_to_phone(id)   → the phone link to the member's linked Telegram chat
    complete(id, …)     → a provider flow reports its outcome
    mark_ref / complete_ref — the same, addressed by the provider token's nonce
                          (the phone endpoints only ever hold the token)

Rules that are load-bearing:
  * The phone URL carries the provider token in its ``#fragment`` and lives in
    PROCESS MEMORY ONLY (``_LINKS``). It is never persisted, broadcast, logged or
    returned to the panel; the panel gets the QR by handle. After a restart the
    QR / send-to-phone for an in-flight handoff honestly reports "start again".
  * ``done`` is final, and so is an expiry. Any other ``error`` (a cancelled or
    failed sign-in) can be superseded while the link is still valid, because the
    person may simply retry on the phone with the same token.
  * Status never moves backwards (a phone reload must not undo "completing").
  * Bookkeeping never breaks a provider flow: ``mark_ref``/``complete_ref``
    swallow and log every failure.
"""
from __future__ import annotations

import asyncio
import base64
import hashlib
import hmac
import importlib
import ipaddress
import json
import logging
import os
import secrets
import time
from typing import Any, Awaitable, Callable, Optional

import setup_qr
from typed_env import env_str

logger = logging.getLogger(__name__)

STATUSES = ("pending", "awaiting_phone", "completing", "done", "error")
_RANK = {s: i for i, s in enumerate(STATUSES)}
_KEEP_S = 24 * 3600  # finished rows are swept after a day
_EXPIRED_DETAIL = "This link expired — start again."

# ── one-time signed tokens: the ONE copy of the mechanics (was three) ─────────
# ``music_setup``, ``smart_home_setup`` and ``telegram_link`` each carried their
# own HMAC + base64 + single-use ledger. They are now thin adapters over these,
# with their wire formats unchanged (pinned by tests/test_handoff_token_dedupe.py).


def b64(data: bytes) -> str:
    return base64.urlsafe_b64encode(data).rstrip(b"=").decode()


def b64d(s: str) -> bytes:
    return base64.urlsafe_b64decode(s + "=" * (-len(s) % 4))


class SingleUseLedger:
    """In-process single-use bookkeeping: keys RESERVED by an in-flight
    redemption (``pending``) or SPENT for good (``spent``), each with its expiry
    so the ledger self-cleans. zoe-data is one process and TTLs are short."""

    def __init__(self) -> None:
        self.pending: dict[Any, float] = {}
        self.spent: dict[Any, float] = {}

    def prune(self, now: float) -> None:
        for store in (self.pending, self.spent):
            for key in [k for k, exp in store.items() if exp < now]:
                store.pop(key, None)

    def claimed(self, key: Any) -> bool:
        return key in self.pending or key in self.spent

    def reserve(self, key: Any, exp: float) -> None:
        self.pending[key] = exp

    def spend(self, key: Any, exp: float) -> None:
        self.pending.pop(key, None)
        self.spent[key] = exp

    def release(self, key: Any) -> None:
        self.pending.pop(key, None)


class SignedTokens:
    """``<b64url JSON claims>.<b64url HMAC-SHA256>`` — short-TTL, single-use.

    The key comes from ``read_secret()`` (the flow's own env var, read by the
    ADAPTER so the flag inventory still sees it), else ``ZOE_INTERNAL_TOKEN``,
    else a per-process random written back to ``secret_env`` (tokens then die
    with the process — fail safe, never a predictable or empty key)."""

    def __init__(self, secret_env: str, read_secret: Callable[[], Optional[str]]) -> None:
        self.secret_env = secret_env
        self.read_secret = read_secret
        self.ledger = SingleUseLedger()

    def _secret(self) -> bytes:
        s = self.read_secret() or os.environ.get("ZOE_INTERNAL_TOKEN") or ""
        if not s:
            s = secrets.token_hex(32)
            os.environ[self.secret_env] = s
        return s.encode()

    def _sign(self, body: str) -> str:
        return b64(hmac.new(self._secret(), body.encode(), hashlib.sha256).digest())

    def mint(self, claims: dict[str, Any], ttl_s: int) -> str:
        payload = {**claims, "exp": int(time.time()) + int(ttl_s), "n": secrets.token_urlsafe(9)}
        body = b64(json.dumps(payload, separators=(",", ":")).encode())
        return f"{body}.{self._sign(body)}"

    def verify(self, token: str) -> Optional[dict[str, Any]]:
        """Signature + TTL + not yet spent. Does NOT consume."""
        try:
            body, sig = str(token).split(".", 1)
            if not hmac.compare_digest(sig, self._sign(body)):
                return None
            payload = json.loads(b64d(body))
        except Exception:
            return None
        if int(payload.get("exp", 0)) < int(time.time()):
            return None
        self.ledger.prune(time.time())
        if self.ledger.claimed(str(payload.get("n"))):
            return None
        return payload

    def consume(self, token: str) -> Optional[dict[str, Any]]:
        """Verify AND spend (single use). A second consume returns None."""
        payload = self.verify(token)
        if payload is None:
            return None
        self.ledger.spend(str(payload.get("n")), float(payload.get("exp", time.time())))
        return payload


# kind -> (module, function) returning {"token", "ref", "path", "ttl"} for a new
# phone link. Explicit table, no import-time registration.
_KINDS: dict[str, tuple[str, str]] = {"music": ("music_setup", "handoff_link")}

_LINKS: dict[str, tuple[str, float]] = {}  # handoff id -> (phone URL, expiry); token-bearing, memory only
_BG: set[asyncio.Task] = set()

OnDone = Callable[[bool, str], Awaitable[None]]


class HandoffError(ValueError):
    """A caller error (unknown kind, no member) — the route maps it to 400."""


def _db_ctx():
    from database import get_db_ctx  # late: keeps the module importable without a pool

    return get_db_ctx()


def phone_base_url(request: Any) -> str:
    """The LAN origin the phone will open — the host the panel loaded from (same
    Wi-Fi), or ``ZOE_PUBLIC_URL``. Never a hardcoded IP."""
    override = os.environ.get("ZOE_PUBLIC_URL", "").strip()
    if override:
        return override.rstrip("/")
    host = request.headers.get("x-forwarded-host") or request.headers.get("host") or ""
    scheme = request.headers.get("x-forwarded-proto") or request.url.scheme or "https"
    if host:
        return f"{scheme}://{host}".rstrip("/")
    return str(request.base_url).rstrip("/")


_LAN_NAME_SUFFIXES = (".local", ".lan", ".home.arpa", ".internal", ".localdomain")


def _is_lan_host(hostport: str) -> bool:
    """A private / loopback / link-local IP literal, a dotless name, a ``.local``-style name, or a name the operator listed in
    ``ZOE_LAN_HOSTS`` (comma list, for a LAN host whose name looks public). Anything else - a public hostname, a public IP - is
    not the LAN, whoever put it in the ``Host`` header."""
    from urllib.parse import urlsplit

    try:
        host = (urlsplit("//" + hostport.strip()).hostname or "").lower().rstrip(".")
    except ValueError:
        return False
    if not host:
        return False
    try:
        ip = ipaddress.ip_address(host)
        return bool(ip.is_private or ip.is_loopback or ip.is_link_local)
    except ValueError:
        pass
    extra = {h.strip().lower().rstrip(".") for h in os.environ.get("ZOE_LAN_HOSTS", "").split(",") if h.strip()}
    return "." not in host or host.endswith(_LAN_NAME_SUFFIXES) or host in extra


def lan_base_url(request: Any) -> Optional[str]:
    """The LAN origin a phone on the same Wi-Fi will open, taken ONLY from the ``Host`` the panel itself loaded the page from.

    Unlike ``phone_base_url`` it never reads ``ZOE_PUBLIC_URL`` or the client-suppliable ``X-Forwarded-Host``, and it returns
    ``None`` unless that host IS a LAN host (``_is_lan_host``) and the request did not cross the Cloudflare tunnel (whose Host is the
    tunnel's name): a QR that grants a capability must not encode a public origin, so no configuration or request shape - a forged
    ``Host``, a non-Cloudflare tunnel that preserves the public name - makes this return one. The caller refuses on ``None``."""
    import panel_kiosk_credential

    if panel_kiosk_credential.via_public_tunnel(request):
        return None
    host = (request.headers.get("host") or "").strip()
    scheme = (request.headers.get("x-forwarded-proto") or request.url.scheme or "https").strip().lower()
    if not host:
        base = str(request.base_url).rstrip("/")
        scheme, _, host = base.partition("://")
    if scheme not in ("http", "https") or not _is_lan_host(host):
        return None
    return f"{scheme}://{host}".rstrip("/")


def _view(row: Any) -> dict[str, Any]:
    """The public, secret-free shape — the only thing a panel ever sees."""
    exp = float(row["expires_at"])
    return {"id": row["id"], "kind": row["kind"], "provider": row["provider"],
            "status": row["status"], "detail": row["detail"] or "", "reason": row["reason"] or "",
            "expires_at": exp, "expires_in": max(0, int(exp - time.time()))}


async def _row(db: Any, handoff_id: str) -> Any:
    cur = await db.execute("SELECT * FROM auth_handoffs WHERE id = ?", (str(handoff_id or ""),))
    return await cur.fetchone()


async def start(kind: str, *, actor_user: dict, panel_id: str, provider: str,
                base_url: str) -> dict[str, Any]:
    """Mint a handoff for ``actor_user`` on ``panel_id``. Returns the public view
    plus ``qr_handle``/``qr_path`` and (engine-internal) ``phone_url``."""
    if kind not in _KINDS:
        raise HandoffError("unknown kind")
    user_id = str((actor_user or {}).get("user_id") or "")
    if not user_id or user_id == "guest" or (actor_user or {}).get("role") in (None, "guest"):
        raise HandoffError("a signed-in member is required")
    panel_id = str(panel_id or "").strip()
    if not panel_id:
        raise HandoffError("panel_id required")
    mod, fn = _KINDS[kind]
    link = getattr(importlib.import_module(mod), fn)(provider, user_id)
    handoff_id = secrets.token_urlsafe(12)
    now = time.time()
    async with _db_ctx() as db:
        await db.execute("DELETE FROM auth_handoffs WHERE expires_at < ?", (now - _KEEP_S,))
        # Expire every lapsed, unfinished row now (status() only did it on read, so
        # an unread `pending` row stayed pending until swept a day later). Same
        # condition and outcome as status(); no broadcast - nobody is watching it.
        await db.execute(
            """UPDATE auth_handoffs SET status = 'error', detail = ?, reason = 'expired', updated_at = ?
               WHERE status != 'done' AND reason != 'expired' AND expires_at < ?""",
            (_EXPIRED_DETAIL, now, now))
        await db.execute(
            """INSERT INTO auth_handoffs (id, kind, provider, ref, user_id, panel_id, status,
                   detail, reason, created_at, updated_at, expires_at)
               VALUES (?, ?, ?, ?, ?, ?, 'pending', '', '', ?, ?, ?)""",
            (handoff_id, kind, provider, str(link["ref"]), user_id, panel_id, now, now,
             now + float(link["ttl"])))
        await db.commit()
        row = await _row(db, handoff_id)
    for stale in [k for k, (_, exp) in _LINKS.items() if exp < now]:
        _LINKS.pop(stale, None)
    phone_url = f"{base_url.rstrip('/')}{link['path']}"
    _LINKS[handoff_id] = (phone_url, now + float(link["ttl"]))
    handle = setup_qr.issue("handoff", handoff_id=handoff_id)
    return {**_view(row), "qr_handle": handle, "qr_path": f"/api/handoff/{handoff_id}/qr/{handle}",
            "phone_url": phone_url,
            "channels": ["qr"] + (["telegram"] if await telegram_available(user_id) else [])}


def _allowed(current: str, reason: str, new: str, new_reason: str) -> bool:
    if current == "done" or (current == "error" and reason == "expired"):
        return False  # final
    if current == "error":  # a retry on the phone (same valid link), or its expiry
        return new in ("completing", "done") or new_reason == "expired"
    return _RANK[new] >= _RANK[current]  # forward only (same status = detail update)


async def _transition(handoff_id: str, new: str, detail: str = "", reason: str = "") -> Optional[dict]:
    """Apply one status change; broadcast it. Returns the new view, or None when
    the record is unknown or the change is not allowed."""
    if new not in _RANK:
        raise HandoffError(f"bad status {new!r}")
    async with _db_ctx() as db:
        row = await _row(db, handoff_id)
        if row is None or not _allowed(row["status"], row["reason"] or "", new, reason):
            return None
        if new == row["status"] and detail == (row["detail"] or "") and reason == (row["reason"] or ""):
            return _view(row)  # no change, no broadcast
        # Conditional on the state just read: a concurrent transition that got
        # there first wins, and this one is refused rather than overwriting it.
        cur = await db.execute(
            """UPDATE auth_handoffs SET status = ?, detail = ?, reason = ?, updated_at = ?
               WHERE id = ? AND status = ? AND reason = ?""",
            (new, detail[:200], reason[:40], time.time(), handoff_id, row["status"], row["reason"]))
        await db.commit()
        if cur.rowcount == 0:
            return None
        row = await _row(db, handoff_id)
    view = _view(row)
    if new == "done" or reason == "expired":
        _LINKS.pop(handoff_id, None)  # the link is spent; nothing may re-send it
    await _notify_panel(row["panel_id"], view, wake=new in ("done", "error"))
    return view


async def status(handoff_id: str) -> Optional[dict[str, Any]]:
    """The current public view, expiring a stale non-final record on read."""
    async with _db_ctx() as db:
        row = await _row(db, handoff_id)
    if row is None:
        return None
    if row["status"] != "done" and (row["reason"] or "") != "expired" and float(row["expires_at"]) < time.time():
        return await _transition(handoff_id, "error", _EXPIRED_DETAIL, "expired") or _view(row)
    return _view(row)


async def owner_of(handoff_id: str) -> Optional[str]:
    async with _db_ctx() as db:
        row = await _row(db, handoff_id)
    return row["user_id"] if row is not None else None


async def complete(handoff_id: str, outcome: dict[str, Any]) -> Optional[dict[str, Any]]:
    """A provider flow reports its outcome: ``{"ok": bool, "detail": str}``."""
    ok = bool((outcome or {}).get("ok"))
    detail = str((outcome or {}).get("detail") or ("Connected" if ok else "That didn't work — please try again."))
    return await _transition(handoff_id, "done" if ok else "error", detail, "" if ok else "failed")


async def _id_for_ref(kind: str, ref: Any) -> Optional[str]:
    if not ref:
        return None
    async with _db_ctx() as db:
        cur = await db.execute("SELECT id FROM auth_handoffs WHERE kind = ? AND ref = ?", (kind, str(ref)))
        row = await cur.fetchone()
    return row["id"] if row is not None else None


async def mark_ref(kind: str, ref: Any, new: str, detail: str = "") -> None:
    """Best-effort progress by provider-token nonce (never raises)."""
    try:
        hid = await _id_for_ref(kind, ref)
        if hid:
            await _transition(hid, new, detail)
    except Exception as exc:  # noqa: BLE001 — bookkeeping must never break the flow
        logger.info("auth_handoff: mark %s/%s -> %s skipped: %s", kind, str(ref)[:6], new, exc)


async def complete_ref(kind: str, ref: Any, outcome: dict[str, Any]) -> None:
    """Best-effort completion by provider-token nonce (never raises)."""
    try:
        hid = await _id_for_ref(kind, ref)
        if hid:
            await complete(hid, outcome)
    except Exception as exc:  # noqa: BLE001
        logger.info("auth_handoff: complete %s/%s skipped: %s", kind, str(ref)[:6], exc)


def reporter(kind: str, ref: Any, name: str = "") -> OnDone:
    """An ``on_done(ok, detail)`` callback a background provider flow can call."""
    async def _done(ok: bool, detail: str) -> None:
        await complete_ref(kind, ref, {"ok": ok, "detail": (f"{name} is connected" if ok and name
                                                             else detail)})
    return _done


def qr_url(handoff_id: str, handle: str) -> Optional[str]:
    """Redeem a single-use QR handle for ``handoff_id`` → the phone URL to encode."""
    held = setup_qr.redeem("handoff", handle)
    if held is None or held.get("handoff_id") != handoff_id:
        return None
    return _link(handoff_id)


def _link(handoff_id: str) -> Optional[str]:
    held = _LINKS.get(handoff_id)
    return held[0] if held is not None and held[1] >= time.time() else None


# ── the panel: live push + best-effort wake ───────────────────────────────────

async def _notify_panel(panel_id: str, view: dict[str, Any], *, wake: bool) -> None:
    try:
        from push import broadcaster

        await broadcaster.broadcast_to_panel(panel_id, "ui_action", {
            "panel_id": panel_id,
            # A ``push_`` id: delivered by either panel push path, never acked into
            # the ui-action ledger (it is not a ledger action).
            "action": {"id": f"push_handoff_{view['id']}_{time.time_ns()}", "action_type": "handoff_update",
                       "panel_id": panel_id, "payload": view}},
            # the secret-free view (status, provider, a status sentence; no member id or words): like the PIN prompt it also
            # reaches a socket that connected as this panel's alias, on its own channel only
            transient=True)
    except Exception as exc:  # noqa: BLE001 — the card also polls as a fallback
        logger.warning("auth_handoff: panel broadcast failed (%s): %s", panel_id, exc)
    if wake:
        task = asyncio.create_task(_wake_panel(panel_id))
        _BG.add(task)
        task.add_done_callback(_BG.discard)


async def _wake_panel(panel_id: str) -> None:
    """Brighten a dozing panel so the result is visible (panel agent ``/wake``)."""
    try:
        import httpx
        from agent_safety import is_allowed_panel_host

        host = os.environ.get("ZOE_PI_HOST", "192.168.1.61")
        async with _db_ctx() as db:
            cur = await db.execute("SELECT pi_host FROM display_preferences WHERE device_id = ?", (panel_id,))
            row = await cur.fetchone()
        if row is not None and row["pi_host"]:
            host = row["pi_host"]
        if not is_allowed_panel_host(host):
            logger.info("auth_handoff: wake skipped — %r is not an allowed panel host", host)
            return
        port = int(os.environ.get("ZOE_PANEL_AGENT_PORT", "8765"))
        async with httpx.AsyncClient(timeout=2.0) as c:
            await c.post(f"http://{host}:{port}/wake", json={"hold_s": 20})
    except Exception as exc:  # noqa: BLE001 — best effort; the push already landed
        logger.info("auth_handoff: panel %s wake unreachable: %s", panel_id, exc)


# ── send to my phone (Telegram) ───────────────────────────────────────────────
# Tried in order: (1) the flue-zoe-telegram bot over loopback (``ZOE_TELEGRAM_NOTIFY_URL``,
# default below, ``off`` disables; ``Bearer ZOE_INTERNAL_TOKEN``) - it sends with the token of
# the bot the member LINKED with, and a bot can only message someone who started it;
# (2) the Bot API with a held token, ``ZOE_TELEGRAM_BOT_TOKEN`` else ``TELEGRAM_BOT_TOKEN`` (the
# live env's name). No token is ever logged: the API URL embeds it, so failures log type/status.
_DEFAULT_NOTIFY_URL = "http://127.0.0.1:3582/internal/notify"


def _bot_token() -> str:
    # One literal env_str read per name (typed_env), so the flag inventory lists both.
    return env_str("ZOE_TELEGRAM_BOT_TOKEN") or env_str("TELEGRAM_BOT_TOKEN")


def _notify_url() -> str:
    """The bot's loopback notify route, or "" when it cannot be used (disabled, or no shared secret)."""
    raw = env_str("ZOE_TELEGRAM_NOTIFY_URL")
    if raw.lower() in ("off", "0", "false", "none") or not env_str("ZOE_INTERNAL_TOKEN"):
        return ""
    return raw or _DEFAULT_NOTIFY_URL


def _channel_configured() -> bool:
    return bool(_notify_url()) or bool(_bot_token())


async def _telegram_chat(user_id: str) -> Optional[str]:
    """The member's linked Telegram id (a private chat id), set by telegram_link."""
    from user_prefs import read_prefs

    async with _db_ctx() as db:
        prefs = await read_prefs(db, user_id)
    tid = prefs.get("telegram_id")
    return tid if isinstance(tid, str) and tid.isdigit() else None


async def telegram_available(user_id: str) -> bool:
    try:
        return _channel_configured() and bool(await _telegram_chat(user_id))
    except Exception as exc:  # noqa: BLE001
        logger.info("auth_handoff: telegram availability unknown: %s", exc)
        return False


async def _telegram_send_via_bot(chat_id: str, text: str, url: str) -> bool:
    """Ask the Telegram channel process to send (it holds the linked bot's token)."""
    import httpx

    body = {"telegram_id": chat_id, "text": text, "url": url, "label": "Open on this phone"}
    headers = {"Authorization": f"Bearer {env_str('ZOE_INTERNAL_TOKEN')}"}
    async with httpx.AsyncClient(timeout=8.0) as c:
        r = await c.post(_notify_url(), json=body, headers=headers)
    if r.status_code != 200:
        logger.info("auth_handoff: the telegram channel refused the notify (HTTP %s)", r.status_code)
    return r.status_code == 200


async def _telegram_send_direct(chat_id: str, text: str, url: str) -> bool:
    """Bot API sendMessage with a link button; plain text if Telegram refuses the
    button (it rejects some LAN hostnames as button URLs)."""
    import httpx

    api = f"https://api.telegram.org/bot{_bot_token()}/sendMessage"
    body = {"chat_id": chat_id, "text": text, "disable_web_page_preview": True,
            "reply_markup": {"inline_keyboard": [[{"text": "Open on this phone", "url": url}]]}}
    async with httpx.AsyncClient(timeout=8.0) as c:
        r = await c.post(api, json=body)
        if r.status_code == 400:
            body.pop("reply_markup")
            body["text"] = f"{text}\n{url}"
            r = await c.post(api, json=body)
    if r.status_code != 200:
        logger.info("auth_handoff: the Telegram Bot API refused the send (HTTP %s)", r.status_code)
    return r.status_code == 200


async def _telegram_send(chat_id: str, text: str, url: str) -> bool:
    """The bot's loopback route first, then the Bot API directly. Never raises; never logs a secret."""
    if _notify_url():
        try:
            if await _telegram_send_via_bot(chat_id, text, url):
                return True
        except Exception as exc:  # noqa: BLE001 - the channel is down: fall through to the direct path
            logger.info("auth_handoff: telegram channel unreachable (%s)", type(exc).__name__)
    if _bot_token():
        try:
            return await _telegram_send_direct(chat_id, text, url)
        except Exception as exc:  # noqa: BLE001 - type only: an httpx error can carry the token-bearing URL
            logger.info("auth_handoff: telegram send failed (%s)", type(exc).__name__)
    return False


async def send_to_phone(handoff_id: str) -> dict[str, Any]:
    """Deliver the phone link to the owner's linked Telegram chat. Returns
    ``{"ok", "status": "sent"|"unavailable"|"failed", "detail"}``."""
    import message_door
    stamps_at = message_door.stamps_now()      # ZOE_OS_MESSAGES=kernel: taken before anything is awaited (None while off)
    async with _db_ctx() as db:
        row = await _row(db, handoff_id)
    if row is None or row["status"] == "done" or float(row["expires_at"]) < time.time():
        return {"ok": False, "status": "unavailable", "detail": "This link has finished — start again."}
    url = _link(handoff_id)
    chat = await _telegram_chat(row["user_id"]) if _channel_configured() else None
    if not url or not chat:
        return {"ok": False, "status": "unavailable",
                "detail": "Scan the code instead." if url else "Start again to get a fresh link."}
    what = str(row["provider"] or "your account")
    try:      # the member's own phone: the Zoe OS kernel is asked first (door off: nothing); a refusal sends nothing
        asked = await message_door.ask(message_door.TELEGRAM, row["user_id"], recipient=row["user_id"], stamps_at=stamps_at)
    except message_door.MessageRefused as exc:
        return {"ok": False, "status": "unavailable", "detail": exc.line()}
    try:
        sent = await _telegram_send(chat, f"Tap to finish connecting {what} to Zoe (home Wi-Fi only; "
                                          f"expires in {max(1, int(float(row['expires_at']) - time.time()) // 60)} min).",
                                    url)
    except Exception as exc:  # noqa: BLE001 - type only: an httpx error can carry the token-bearing URL
        logger.info("auth_handoff: telegram send failed (%s)", type(exc).__name__)
        sent = False
    except BaseException:      # cancelled mid-send: the allowed ask is closed ``failed``, never left open (as the intercom does)
        message_door.sent(asked, False)
        raise
    message_door.sent(asked, bool(sent))
    if not sent:
        return {"ok": False, "status": "failed", "detail": "Couldn't reach Telegram — scan the code instead."}
    await _transition(handoff_id, row["status"], "Sent to your phone — open it there.")
    return {"ok": True, "status": "sent", "detail": "Sent to your phone"}
