"""A composed card on the panel for a spoken answer that has no built screen (``ZOE_PANEL_COMPOSE``, default off).

Owner (2026-11-28): "I don't want to retire our own cards, but I want zoe to be able to create and display information
requested dynamically for scenarios we haven't built interfaces for". Record: ``docs/knowledge/panel-composed-cards.md``.

The order is fixed and decided in code (:func:`decide`), never by a model:

1. BUILT FIRST. A turn the router sent to a built domain, or one a fast tier answered, never reaches here with a card:
   the caller hands over what the router said and anything other than chat is refused.
2. COMPOSED SECOND. Only a brain answer that would otherwise be plain text on the Ask surface, and only when a cheap
   deterministic pre-check (:func:`structure`) finds something worth drawing: steps, a schedule, a comparison, a list of
   three or more things, a few numbers.
3. TEXT LAST. Chit-chat, a clarifying question, an unclear turn, and anything in a sensitive class while the viewer is
   not a verified member all stay text. So does every failure: timeout, an invalid tree, a tree too big for the panel.

Where composing runs (``ZOE_PANEL_COMPOSE``):

* ``local`` - :func:`compose_local` turns the reply's own words into catalogue primitives in this process. No model
  call, so it costs the voice brain nothing and the card can only show what was said.
* ``model`` - ``ui_compose.compose_card`` with a decline option in the grammar, on the llama-server named by
  ``ZOE_PANEL_COMPOSE_URL`` and nowhere else. Unset means no model composing at all (the text stays). A URL that is the
  voice brain's server (or the router sidecar's) is REFUSED (:func:`endpoint`): composing there holds the
  conversation's one slot for 5 to 12 s and can make the next voice turn re-prefill its whole prompt (measured in the
  record). The compose is cancelled the moment the panel's next turn starts.

Never on the voice turn's critical path: :func:`offer` is called after the reply text is complete and the panel has been
told the turn is done, and only creates a task. The card goes out as one ``panel_card`` frame on that panel's own channel
(``voice_session.send_to_panel``; never the 'all' fallback), carrying the turn it belongs to. A card whose turn is no
longer the panel's latest is dropped here, and the page drops it again if a new turn has begun on screen.

With the flag off nothing here runs: no task, no frame, no state.
"""
from __future__ import annotations

import asyncio
import hashlib
import logging
import ipaddress
import re
import socket
import time
from typing import Any, Optional

from card_contract import CardContractError
from typed_env import env_str, flag
from ui_catalog import validate_component_tree

logger = logging.getLogger(__name__)

ENV = "ZOE_PANEL_COMPOSE"                   # off (default) | local | model
ENV_BUDGET_S = "ZOE_PANEL_COMPOSE_BUDGET_S"  # hard wall-clock budget for the compose step
ENV_URL = "ZOE_PANEL_COMPOSE_URL"           # model mode: the composer's llama-server; never the voice brain's
FRAME = "panel_card"

# Bounds for the 1280x720 panel: a card is a glance, and it must fit without a scroll trap.
MAX_ROWS = 8            # ListRow + Step
MAX_OPTIONS = 3
MAX_STATS = 4
MAX_ACTIONS = 2
MAX_NODES = 28
MAX_DEPTH = 4
MAX_FIELD_CHARS = 160   # any one string prop
MAX_BODY_CHARS = 320    # a Text node
MAX_TOTAL_CHARS = 900
MAX_QUERY_CHARS = 80
_MIN_REPLY_CHARS = 30
_MAX_REPLY_CHARS = 1200

_latest: dict[str, str] = {}                  # panel -> the newest turn seen
_tasks: dict[str, "asyncio.Task"] = {}        # panel -> the compose in flight (at most one)
STATS: dict[str, int] = {}


def mode() -> str:
    return str(flag(ENV))


def enabled() -> bool:
    return mode() != "off"


def budget_s() -> float:
    return max(0.2, float(flag(ENV_BUDGET_S)))


# The servers on the voice turn's own path. Their registered defaults are always included, so an unset variable can
# never make the brain's port look free.
_VOICE_SERVER_ENVS = ("GEMMA_SERVER_URL", "ZOE_BRAIN_BASE_URL", "ZOE_LLAMA_URL", "LLAMA_SERVER_URL",
                      "ZOE_ROUTER_SIDECAR_URL")
_VOICE_SERVER_DEFAULTS = ("http://127.0.0.1:11434", "http://127.0.0.1:11436")
_LOCAL = "<this machine>"                   # not a valid hostname, so no real name can collide with it
_LOOPBACK = frozenset({"localhost", "127.0.0.1", "::1", "0.0.0.0", "::", "ip6-localhost", "ip6-loopback"})


_OWN_TTL_S = 60.0
_own_cache: list = [0.0, None]                 # [monotonic expiry, frozenset of own addresses]; a failed read is never stored
_own_refresh: list = [None]                    # the one table read in flight (a task on the running loop), or None


def _own_fresh() -> Optional[frozenset]:
    own = _own_cache[1]
    return own if own is not None and time.monotonic() < _own_cache[0] else None


def _own_addresses() -> frozenset:
    """This machine's own addresses from the cache. Never reads a file: the kernel tables are read OFF the event loop
    (:func:`refresh_own_addresses`, a worker thread), at most once per ``_OWN_TTL_S`` (monotonic clock). When the cache
    is empty or expired this starts that read in the background and raises ``LookupError``, so the caller fails closed
    until the read lands. A read that raises is not cached, so the next miss tries again."""
    own = _own_fresh()
    if own is not None:
        return own
    _kick_own_refresh()
    raise LookupError("own addresses not read yet")


async def refresh_own_addresses() -> None:
    """Read the kernel tables in a worker thread and cache the answer for ``_OWN_TTL_S``. Never raises; a failed read
    leaves the cache as it was (empty or expired), so lookups keep failing closed and the next miss reads again."""
    if _own_fresh() is not None:
        return
    try:
        own = frozenset(await asyncio.to_thread(_read_own_addresses))
    except asyncio.CancelledError:
        raise
    except Exception as exc:  # noqa: BLE001 - unreadable: stay uncached, callers fail closed
        logger.debug("panel compose: own addresses unreadable (fail closed): %s", type(exc).__name__)
        return
    _own_cache[0], _own_cache[1] = time.monotonic() + _OWN_TTL_S, own


def _kick_own_refresh() -> Optional["asyncio.Task"]:
    """Start (once) the background table read on the running loop; ``None`` when there is no loop or nothing to do."""
    task = _own_refresh[0]
    if task is not None and not task.done():
        return task
    if _own_fresh() is not None:
        return None
    try:
        loop = asyncio.get_running_loop()
    except RuntimeError:
        return None                             # no loop: nothing can read off-loop here, so the lookup fails closed
    task = loop.create_task(refresh_own_addresses())
    _own_refresh[0] = task
    return task


async def ensure_own_addresses() -> None:
    """Wait (off the loop) for a fresh table read when the cache is empty or expired. Shared with any read already in
    flight; cancelling the caller does not cancel that read."""
    task = _kick_own_refresh()
    if task is not None:
        await asyncio.shield(task)


def _read_own_addresses() -> set:
    """This machine's own addresses, read from the kernel's tables (``/proc/net/fib_trie`` LOCAL host routes for v4,
    ``/proc/net/if_inet6`` for v6): stdlib file reads only, no socket opened and nothing on the network."""
    own: set = set()
    with open("/proc/net/fib_trie", encoding="ascii") as fh:
        last = ""
        for line in fh:
            part = line.strip()
            if part.startswith("|-- "):
                last = part[4:]
            elif part == "/32 host LOCAL" and last:
                own.add(ipaddress.IPv4Address(last))
    try:
        with open("/proc/net/if_inet6", encoding="ascii") as fh:
            for line in fh:
                hexaddr = (line.split() or [""])[0]
                if len(hexaddr) == 32:
                    own.add(ipaddress.IPv6Address(int(hexaddr, 16)))
    except FileNotFoundError:
        pass                                    # a kernel without IPv6
    return own


def _owns_address(ip: "ipaddress.IPv4Address | ipaddress.IPv6Address") -> bool:
    """True when ``ip`` is one of this machine's own addresses (:func:`_own_addresses`). If the tables cannot be read, or
    have not been read yet, the answer is True, which folds the address into "this machine" and so can only make ``endpoint`` refuse more, never
    less."""
    try:
        return ip in _own_addresses()
    except Exception:  # noqa: BLE001 - unreadable: fail toward refusing the composer
        return True


def _literal_ip(host: str) -> "ipaddress.IPv4Address | ipaddress.IPv6Address | None":
    """The address a host string spells (including ``127.1``, ``0x7f.1``, a decimal form and ``::ffff:a.b.c.d``), or
    ``None`` when it is a name. Purely syntactic: nothing is resolved."""
    try:
        ip = ipaddress.ip_address(host.split("%", 1)[0])
    except ValueError:
        try:
            ip = ipaddress.IPv4Address(socket.inet_ntoa(socket.inet_aton(host)))
        except (OSError, ValueError):
            return None
    if ip.version == 6 and ip.ipv4_mapped is not None:
        return ip.ipv4_mapped
    return ip


def _is_local_host(host: str) -> bool:
    """Loopback names and addresses, this machine's hostname, or an address it owns."""
    if host in _LOOPBACK or host.endswith(".localhost"):
        return True
    own = socket.gethostname().lower()
    if own and (host == own or host.startswith(own + ".")):
        return True
    ip = _literal_ip(host)
    return ip is not None and (ip.is_loopback or ip.is_unspecified or _owns_address(ip))


def _server_key(url: str) -> Optional[tuple[str, int]]:
    """``(host, port)`` of a server URL, every local address folded into ``_LOCAL`` and a literal address written in its
    one canonical form; ``None`` when unreadable."""
    from urllib.parse import urlsplit

    raw = (url or "").strip()
    if not raw:
        return None
    try:
        parts = urlsplit(raw if "://" in raw else "http://" + raw)
        host = (parts.hostname or "").lower().rstrip(".")
        port = parts.port or (443 if parts.scheme == "https" else 80)
    except ValueError:
        return None
    if not host:
        return None
    if _is_local_host(host):
        return _LOCAL, port
    ip = _literal_ip(host)
    # One spelling per address (``0xc0.0.2.1``, ``::ffff:192.0.2.1`` and ``192.0.2.1`` are one server), so a literal
    # address is compared by value, never by how it was written.
    return (str(ip) if ip is not None else host), port


def _provably_distinct(a: str, b: str) -> bool:
    """True only when two normalised hosts are known, without a lookup, to be different machines: both are literal
    addresses (or this machine) and they differ. A name might be either, so it is never provably distinct."""
    def known(h: str) -> bool:
        return h == _LOCAL or _literal_ip(h) is not None

    return a != b and known(a) and known(b)


def voice_servers() -> set[tuple[str, int]]:
    keys = {_server_key(u) for u in _VOICE_SERVER_DEFAULTS}
    keys |= {_server_key(env_str(name, "")) for name in _VOICE_SERVER_ENVS}
    keys.discard(None)
    return keys  # type: ignore[return-value]


def endpoint() -> tuple[str, str]:
    """``(url, "")`` for the panel's model composer, or ``("", reason)`` when there is none it may use.

    ``no_endpoint``: ``ZOE_PANEL_COMPOSE_URL`` is unset. ``voice_brain``: it names a server on the voice turn's path
    (the brain or the router sidecar), or cannot be read; composing there takes the conversation's slot.
    """
    url = str(flag(ENV_URL) or "").strip()
    if not url:
        return "", "no_endpoint"
    key = _server_key(url)
    if key is None or key in voice_servers():
        return "", "voice_brain"
    host, port = key
    # A name is not resolved here (a lookup would block the loop). So on a voice server's port, the composer is allowed
    # only when it is provably another machine; a name on EITHER side (the composer's or the brain's) fails closed.
    if any(vp == port and not _provably_distinct(host, vh) for vh, vp in voice_servers()):
        return "", "voice_brain"
    return url, ""


def reset() -> None:
    """Tests only."""
    for t in list(_tasks.values()):
        t.cancel()
    _latest.clear()
    _tasks.clear()
    STATS.clear()
    _own_cache[0], _own_cache[1] = 0.0, None
    task = _own_refresh[0]
    if task is not None and not task.done():
        task.cancel()
    _own_refresh[0] = None


def _count(outcome: str) -> None:
    STATS[outcome] = STATS.get(outcome, 0) + 1


def _utt_tag(text: str) -> str:
    """A digest for the log: what the household said is never written to the service log."""
    return hashlib.sha256((text or "").encode("utf-8")).hexdigest()[:10]


# ── the structure pre-check and the local composer ───────────────────────────
# English-only fallbacks, like the restraint lexicon's word lists: punctuation, digits and clock times carry most of
# the signal; the small word lists below only name step order, a choice and where a list starts.

_SENT_RX = re.compile(r"(?<=[.!?])\s+(?=[\"'(A-Z0-9])")
_STEP_RX = re.compile(
    r"^(?:first(?:ly)?|second(?:ly)?|third(?:ly)?|then|next|after that|once that is done|finally|lastly|last"
    r"|step \d+|\d+[.)])[,:]?\s+", re.I)
# A time is read whole or not at all: "7.30am" is one time (never "30am"), and a candidate that starts or ends inside a
# longer dotted / coloned run ("10:30:15", "12.03.2026", "1.2.3") is no time, so that clause stays text.
_CLOCK_RX = re.compile(
    r"(?<![\d.:/\-])\b(?:\d{1,2}(?:[:.]\d{2})?\s?(?:a\.?m\.?|p\.?m\.?)|\d{1,2}:\d{2}|noon|midnight)(?![\w]|[:.]\d)", re.I)
# A number after a minus sign, a dash or a slash (-20, 5-10, 1/2), or inside a dotted / coloned run (7.30.15, 12.03.2026,
# 10:30, 1.2.3), is not read at all: the card would show part of it, so that sentence stays text (and without two clean
# values there is no card).
_NUM_RX = re.compile(
    r"(?<![\w.:/\-\u2212\u2013])(\$\s?\d[\d,]*(?:\.\d+)?|\d[\d,]*(?:\.\d+)?)(?![/\d]|[.:]\d)"
    r"(\s?%|\s?°\s?[CF]?|\s(?:[a-zA-Z]{2,14})(?![\w]))?")
_CHOICE_RX = re.compile(r"\b(?:or|vs\.?|versus|compare[ds]?|comparison|difference between|better|cheaper|faster)\b", re.I)
_LEAD_RX = re.compile(
    r"^(.*?\b(?:need|needs|are|is|include|includes|including|have|has|pack|bring|get|buy|like|of|with|for|try))\s+(.+)$",
    re.I)
_LINK_TAIL_RX = re.compile(r"\s+(?:is|are|was|were|takes?|costs?|has|have|lasts?|runs?|weighs?|at|about|around|for|of)$",
                           re.I)
_LEAD_FILL_RX = re.compile(r"^(?:and|but|while|whereas|so|also)\s+", re.I)
_NOT_AN_ITEM = frozenset("and but so because i it she he they we you that this there then which who if when".split())
_AT_RX = re.compile(r"\s*\b(?:at|from|by|around)\s*$", re.I)


def _sentences(text: str) -> list[str]:
    return [s.strip() for s in _SENT_RX.split((text or "").strip()) if s.strip()]


def _clean(s: str) -> str:
    s = re.sub(r"\s+", " ", (s or "").strip())
    s = s.rstrip(" .;,:")
    return s[:1].upper() + s[1:] if s else s


def _fit(text: str, bound: int) -> str:
    """The reply's own words, whole. Over the panel's bound = no card (``structure`` reads the raise as "no card"):
    the card replaces the answer, so a sliced field would silently drop the end of it."""
    if len(text) > bound:
        raise ValueError("reply field over the panel bound")
    return text


def _text(role: str, text: str) -> dict:
    return {"component": "Text", "role": role, "text": text}


def _card(heard: str, tone: str, lead: list[str], body: list[dict], tail: list[str]) -> dict:
    kids: list[dict] = []
    if _clean(heard):
        kids.append(_text("kicker", _clean(heard)[:MAX_FIELD_CHARS]))
    if lead:
        kids.append(_text("title", _fit(_clean(" ".join(lead)), MAX_FIELD_CHARS)))
    kids.extend(body)
    if tail:
        kids.append(_text("caption", _fit(" ".join(tail), MAX_BODY_CHARS)))
    return {"component": "Stack", "tone": tone, "gap": "md", "children": kids}


def _steps(heard: str, sents: list[str]) -> Optional[dict]:
    marked = [i for i, s in enumerate(sents) if _STEP_RX.match(s)]
    if len(marked) < 2:
        return None
    first, last = marked[0], marked[-1]
    run = sents[first:last + 1]
    if len(run) < 2 or len(run) > MAX_ROWS:
        return None
    steps = [{"component": "Step", "title": _fit(_clean(_STEP_RX.sub("", s, count=1)), MAX_FIELD_CHARS)} for s in run]
    if any(not st["title"] for st in steps):
        return None
    return _card(heard, "cool", sents[:first], [{"component": "Steps", "children": steps}], sents[last + 1:])


def _clock_text(raw: str) -> str:
    raw = raw.strip()
    return raw if re.search(r"[ap]\.m\.$", raw, re.I) else raw.rstrip(".")


def _schedule(heard: str, sents: list[str]) -> Optional[dict]:
    clauses: list[str] = []
    for s in sents:
        clauses.extend(c.strip() for c in re.split(r";\s+|,\s+(?:and\s+)?then\s+|,\s+and\s+(?=[^,]*\d)", s) if c.strip())
    rows, lead, tail = [], [], []
    for c in clauses:
        times = _CLOCK_RX.findall(c)
        if len(times) != 1:
            (tail if rows else lead).append(c if c[-1:] in ".!?" else c + ".")
            continue
        m = _CLOCK_RX.search(c)
        before, after = _AT_RX.sub("", c[:m.start()]), c[m.end():]
        title = _clean(_LEAD_FILL_RX.sub("", (before + " " + after).strip()))
        if not title:
            return None
        rows.append({"component": "ListRow", "icon": "clock", "title": _fit(title, MAX_FIELD_CHARS), "detail": _clock_text(m.group(0))})
    if len(rows) < 2 or len(rows) > MAX_ROWS:
        return None
    return _card(heard, "cool", lead, rows, tail)


def _value(m: "re.Match") -> str:
    return re.sub(r"\s+", " ", (m.group(1) + (m.group(2) or "")).strip())


def _compare(heard: str, sents: list[str]) -> Optional[dict]:
    if not _CHOICE_RX.search(heard or "") or not (2 <= len(sents) <= MAX_OPTIONS + 1):
        return None
    opts, tail = [], []
    for s in sents:
        m = _NUM_RX.search(s)
        if m is None or not m.group(2) and not m.group(1).startswith("$"):
            tail.append(s)
            continue
        label = _clean(_LINK_TAIL_RX.sub("", _LEAD_FILL_RX.sub("", s[:m.start()].strip())))
        if not label or len(label.split()) > 5 or tail:
            return None
        opt = {"component": "Option", "label": label, "value": _value(m)}
        rest = _clean(_LEAD_FILL_RX.sub("", s[m.end():].strip()))
        if rest:
            opt["caption"] = _fit(rest, MAX_FIELD_CHARS)
        opts.append(opt)
    if not (2 <= len(opts) <= MAX_OPTIONS):
        return None
    for opt, tone in zip(opts, ("warm", "cool", "mint")):
        opt["tone"] = tone
    return _card(heard, "violet", [], [{"component": "Compare", "children": opts}], tail)


_IN_VALUE_SEP_RX = {sep: re.compile(rf"(?<!\d){sep}|{sep}(?!\d)") for sep in (",", ":")}


def _list(heard: str, sents: list[str]) -> Optional[dict]:
    for i, s in enumerate(sents):
        if s.endswith("?") or "," not in s:
            continue
        body = s.rstrip(".!")
        lead_txt = ""
        # A comma or colon with a digit on BOTH sides is inside a value (1,000 / 1,000,000 / a decimal 1,5 / 10:30), never
        # a list or lead separator: splitting there would put a fragment of a number on the card.
        lead_split = _IN_VALUE_SEP_RX[":"].split(body, maxsplit=1)
        if len(lead_split) == 2:
            lead_txt, body = lead_split
        chunks = [c.strip() for c in _IN_VALUE_SEP_RX[","].split(body) if c.strip()]
        if len(chunks) < 2:
            continue
        last = re.split(r"\s+(?:and|or)\s+", chunks[-1])
        if re.match(r"^(?:and|or)\s+", chunks[-1], re.I):
            chunks[-1] = re.sub(r"^(?:and|or)\s+", "", chunks[-1], flags=re.I)
        elif len(last) == 2:
            chunks[-1:] = last
        else:
            continue            # no closing "and"/"or": a sentence with commas, not a list
        if not lead_txt:
            m = _LEAD_RX.match(chunks[0])
            if m:
                lead_txt, chunks[0] = m.group(1), m.group(2)
            else:
                width = min(4, max(len(c.split()) for c in chunks[1:]))
                words = chunks[0].split()
                if len(words) > width:
                    lead_txt, chunks[0] = " ".join(words[:-width]), " ".join(words[-width:])
        items = [_clean(c) for c in chunks]
        if not (3 <= len(items) <= MAX_ROWS) or any(not it or len(it.split()) > 4 for it in items):
            continue
        if any(it.split()[0].lower() in _NOT_AN_ITEM for it in items) or (s.count(",") < 2 and not lead_txt.strip()):
            continue            # clauses of a sentence ("..., but it rains and ..."), not things
        rows = [{"component": "ListRow", "title": _fit(it, MAX_FIELD_CHARS)} for it in items]
        lead = sents[:i] + ([lead_txt.strip() + ":"] if lead_txt.strip() else [])
        return _card(heard, "mint", lead, rows, sents[i + 1:])
    return None


def _numbers(heard: str, sents: list[str]) -> Optional[dict]:
    stats, tail = [], []
    for s in sents:
        ms = [m for m in _NUM_RX.finditer(s) if m.group(2) or m.group(1).startswith("$")]
        if len(ms) != 1 or _CLOCK_RX.search(s):
            tail.append(s)
            continue
        m = ms[0]
        label = _clean(_LINK_TAIL_RX.sub("", _LEAD_FILL_RX.sub("", s[:m.start()].strip())) + " " + s[m.end():].strip())
        if not label:
            return None
        stats.append({"component": "Stat", "value": _value(m), "label": _fit(label, MAX_FIELD_CHARS)})
    if not (2 <= len(stats) <= MAX_STATS):
        return None
    return _card(heard, "sunny", [], [{"component": "Grid", "columns": len(stats), "children": stats}], tail)


_SHAPES = (("steps", _steps), ("schedule", _schedule), ("compare", _compare), ("list", _list), ("numbers", _numbers))


def structure(heard: str, reply: str) -> tuple[str, Optional[dict]]:
    """The deterministic pre-check: ``(shape, tree)`` for a reply worth drawing, ``("", None)`` otherwise. Pure."""
    reply = (reply or "").strip()
    if not (_MIN_REPLY_CHARS <= len(reply) <= _MAX_REPLY_CHARS):
        return "", None
    sents = _sentences(reply)
    for name, build in _SHAPES:
        try:
            tree = build(heard or "", sents)
        except Exception:  # noqa: BLE001 - a heuristic that trips is "no card", never a broken turn
            tree = None
        if tree is not None:
            return name, tree
    return "", None


def compose_local(heard: str, reply: str) -> Optional[dict]:
    """The reply's own words as a catalogue tree, or ``None``. No model call."""
    return structure(heard, reply)[1]


# ── the gate ─────────────────────────────────────────────────────────────────

def _sensitive(heard: str, reply: str) -> bool:
    try:
        import restraint

        return bool(restraint.classify(heard)) or bool(restraint.classify(reply))
    except Exception:  # noqa: BLE001 - cannot tell = treat as private
        return True


# A brain turn that ran a tool is a built domain's business (it changed a list, a light, a reminder) unless every tool
# it started only looks something up.
LOOKUP_TOOL_PREFIXES = ("web", "search", "browse", "lookup", "wiki", "fetch")


def decide(*, heard: str, reply: str, routed: Any, viewer_verified: bool, degraded: bool = False,
           tools: Any = (), privacy: bool = True) -> tuple[bool, str]:
    """May this turn get a composed card? ``(yes, reason)``. Pure apart from the lexicon read; never raises.

    ``privacy=False`` leaves out the private-answer check (the lexicon read, which can load files on a cold cache):
    ``offer`` runs on the voice loop, so ``_run`` makes that check off the loop (``asyncio.to_thread``) instead."""
    if str(routed or "chat").strip().lower() != "chat":
        return False, "built"                   # a built screen or card owns this domain
    if any(not str(t or "").strip().lower().startswith(LOOKUP_TOOL_PREFIXES) for t in (tools or ())):
        return False, "built"
    if degraded or len((heard or "").split()) < 2:
        return False, "unclear"
    sents = _sentences(reply or "")
    if not sents:
        return False, "empty"
    if all(s.endswith("?") for s in sents):
        return False, "clarifying"              # Zoe is asking, not answering
    if not structure(heard, reply)[0]:
        return False, "plain"                   # chit-chat and prose stay text
    if privacy and not viewer_verified and _sensitive(heard, reply):
        return False, "private"
    return True, "ok"


# ── panel bounds ─────────────────────────────────────────────────────────────

def fit_panel(tree: dict) -> dict:
    """The catalogue-valid ``tree`` if it also fits the panel; raises ``CardContractError`` otherwise (text stays).

    A card is read-only: an ActionButton may only carry a phrase to say (``query``), never an intent or a route.
    """
    tree = validate_component_tree(tree)
    n = {"nodes": 0, "rows": 0, "options": 0, "stats": 0, "actions": 0, "chars": 0}

    def walk(node: dict, depth: int) -> None:
        if depth > MAX_DEPTH:
            raise CardContractError("card too deep for the panel")
        n["nodes"] += 1
        name = node["component"]
        if name in ("ListRow", "Step"):
            n["rows"] += 1
        elif name == "Option":
            n["options"] += 1
        elif name in ("Stat", "Hero"):
            n["stats"] += 1
        elif name == "ActionButton":
            n["actions"] += 1
            act = node["action"]
            if set(act) - {"label", "kind", "query"} or not act.get("query"):
                raise CardContractError("a panel card button may only say a phrase")
            if len(act["query"]) > MAX_QUERY_CHARS or len(act["label"]) > 40:
                raise CardContractError("panel card button text too long")
        for key, val in node.items():
            if key in ("component", "children", "action") or not isinstance(val, str):
                continue
            if len(val) > (MAX_BODY_CHARS if name == "Text" else MAX_FIELD_CHARS):
                raise CardContractError("panel card text too long")
            n["chars"] += len(val)
        for child in node.get("children") or []:
            walk(child, depth + 1)

    walk(tree, 1)
    if (n["nodes"] > MAX_NODES or n["rows"] > MAX_ROWS or n["options"] > MAX_OPTIONS or n["stats"] > MAX_STATS
            or n["actions"] > MAX_ACTIONS or n["chars"] > MAX_TOTAL_CHARS):
        raise CardContractError("card too big for the panel")
    return tree


# ── the late action ──────────────────────────────────────────────────────────

def note_turn(panel_id: str, turn_key: str) -> None:
    """A new turn started on ``panel_id``: any card still being composed OR SENT for the previous one is abandoned.

    The cancel is what keeps an old card from landing after the newer turn: ``_run``'s newest-turn check is followed by
    an awaited fan-out, and a check alone cannot stop a send already past it. So the cancel comes first, before anything
    else here that could fail and skip it."""
    try:
        if not enabled() or not panel_id:
            return
        _latest[panel_id] = str(turn_key)
        task = _tasks.pop(panel_id, None)
        if task is not None and not task.done():
            task.cancel()                       # mid-compose or mid-send; model mode: also frees the composer's slot
            _count("cancelled")
        if mode() == "model":
            _kick_own_refresh()                 # warm the address cache off the loop before this turn's offer asks
    except Exception as exc:  # noqa: BLE001 - never a reason for a turn to fail
        logger.debug("panel compose note_turn failed (non-fatal): %s", exc)


def abandon(panel_id: str) -> None:
    """A turn reached ``panel_id`` by a path that may answer before ``note_turn`` (a canned fast path, an empty or dropped
    turn): any card still composing or sending for the previous turn loses, and no card already offered can pass the
    newest-turn check. Reads no flag: with the feature off nothing was ever recorded here, so there is nothing to do."""
    try:
        if panel_id in _latest:
            _latest[panel_id] = ""              # matches no turn key: a late card for the old turn is stale
        task = _tasks.pop(panel_id, None) if _tasks else None
        if task is not None and not task.done():
            task.cancel()
            _count("cancelled")
    except Exception as exc:  # noqa: BLE001 - never a reason for a turn to fail
        logger.debug("panel compose abandon failed (non-fatal): %s", exc)


async def _compose(how: str, heard: str, reply: str) -> Optional[dict]:
    if how == "model":
        await ensure_own_addresses()            # a fresh table read, off the loop, before the authoritative check
        url, why = endpoint()                   # checked again at the call itself: the voice brain is never asked
        if not url:
            raise PermissionError(why)
        import ui_compose

        card = await ui_compose.compose_card(heard, reply, may_decline=True, base_url=url)
        return ((card or {}).get("props") or {}).get("tree")
    return compose_local(heard, reply)


async def _run(how: str, panel_id: str, turn_key: str, heard: str, reply: str, viewer_verified: bool = True) -> str:
    """Compose, bound, and send one card. Returns the outcome (also counted). Never raises."""
    outcome = "error"
    try:
        if not viewer_verified and await asyncio.to_thread(_sensitive, heard, reply):
            outcome = "private"                 # the lexicon is read off the voice loop; a newer turn cancels this await
            return outcome
        if _latest.get(panel_id) != turn_key:
            outcome = "stale"                   # a newer turn started while the private check ran
            return outcome
        try:
            tree = await asyncio.wait_for(_compose(how, heard, reply), timeout=budget_s())
        except asyncio.TimeoutError:
            outcome = "timeout"
            return outcome
        if not tree:
            outcome = "declined"
            return outcome
        try:
            tree = fit_panel(tree)
        except CardContractError as exc:
            logger.info("PANEL_COMPOSE rejected turn=%s: %s", turn_key, str(exc)[:120])
            outcome = "invalid"
            return outcome
        if _latest.get(panel_id) != turn_key:
            outcome = "stale"                   # a newer turn started while this was composing
            return outcome
        import voice_session

        sent = await voice_session.send_to_panel(
            panel_id, FRAME, {"panel_id": panel_id, "turn": turn_key, "engine": how, "tree": tree})
        outcome = "sent" if sent else "undelivered"
        return outcome
    except asyncio.CancelledError:
        outcome = "cancelled_run"
        raise
    except Exception as exc:  # noqa: BLE001 - a card is an addition to the answer, never a condition of it
        logger.info("PANEL_COMPOSE failed (text stays): %s", type(exc).__name__)
        return outcome
    finally:
        _count(outcome)
        if _tasks.get(panel_id) is asyncio.current_task():
            _tasks.pop(panel_id, None)


def offer(*, panel_id: str, turn_key: str, heard: str, reply: str, routed: Any, viewer_verified: bool,
          degraded: bool = False, tools: Any = ()) -> Optional["asyncio.Task"]:
    """Called once the reply is complete and the panel knows the turn is done. Returns the compose task or ``None``.

    Synchronous and cheap: with the flag off it returns at the first line; otherwise it runs the pure gate and, on a yes,
    creates one task. Never raises.
    """
    try:
        how = mode()
        if how == "off" or not panel_id or not turn_key:
            return None
        if how == "model":
            _url, refused = endpoint()
            if refused:                         # no composer it may use: text stays, nothing runs
                _count(refused)
                return None
        if _latest.get(panel_id) != str(turn_key):
            _count("stale")
            return None
        ok, why = decide(heard=heard, reply=reply, routed=routed, viewer_verified=viewer_verified, degraded=degraded,
                         tools=tools, privacy=False)     # the private check runs in _run, off the loop
        logger.info("PANEL_COMPOSE turn=%s heard=%s decision=%s engine=%s", turn_key, _utt_tag(heard), why, how)
        if not ok:
            _count(why)
            return None
        task = asyncio.get_running_loop().create_task(_run(how, panel_id, str(turn_key), heard, reply, bool(viewer_verified)))
        _tasks[panel_id] = task
        return task
    except Exception as exc:  # noqa: BLE001
        logger.debug("panel compose offer failed (non-fatal): %s", exc)
        return None
