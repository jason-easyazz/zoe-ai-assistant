"""
Chat proxy router: bridges the Zoe UI (REST+SSE) to the active agent backend.

Tiered architecture (Jetson + Pi):
- Tier 0: Intent router — regex-matched commands (lists, calendar, HA control)
  handled directly in <5ms without any LLM.
- Tier 1: the local brain (brain_dispatch: Flue / zoe-core / legacy zoe_agent) on
  Gemma 4 E4B-QAT with memory, HA control and tools. True SSE streaming.
  Always active; the OpenClaw / Hermes lanes are retired and removed.
"""
import asyncio
import contextlib
import concurrent.futures
import contextvars
import json
import logging
import re
import subprocess
import time
import uuid
import os
from collections import OrderedDict
from pathlib import Path
from typing import Optional
from fastapi import APIRouter, Request, Depends
from fastapi.responses import StreamingResponse
import conversation_handle as _conv
import kernel_door
import local_text_logs
import lookup_door
import panel_principal
import untrusted_content
import user_erase_gate as _erase_gate
import voice_phrases
from intent_router import climate_veto_exemption, detect_intent, detect_and_extract_intent, execute_intent, Intent
from intent_router import in_conversation as _in_conversation
from intent_router import settled_on_reply as _settled_on_reply
from intent_router import is_settled_on_question as _is_settled_on_question
from typed_env import flag as _typed_flag
from browser_broker import create_default_browser_broker
from conversation_context import ConversationContext as _CC
from conversation_context import bind_turn as _bind_device_turn

# Bounded via _bounded_lru_set below: these module-level maps are keyed by
# session_id with no other eviction (sessions are pruned WITHIN a session but
# never removed), so without a cap they grow for the life of the process.
_CHAT_CONTEXTS: "OrderedDict[str, _CC]" = OrderedDict()
_MAX_CHAT_CONTEXT_SESSIONS = int(os.environ.get("ZOE_CHAT_CONTEXT_MAX_SESSIONS", "2000"))


def _bounded_lru_set(store: "OrderedDict[str, object]", key: str, value: object, *, max_size: int) -> None:
    """Insert/update key in an OrderedDict-backed store, evicting the
    least-recently-touched entries once over max_size.

    Keeps long-lived in-memory session maps (chat context, frustration
    tracker) from growing unbounded across the process lifetime.
    """
    store[key] = value
    store.move_to_end(key)
    while len(store) > max_size:
        store.popitem(last=False)

# Intent → touch panel navigation map (page + optional form to open).
# Panel navigation targets are the ESTATE surfaces (home.html?domain=… opens
# the matching in-estate screen) — the per-domain legacy pages (calendar.html,
# lists.html, weather.html, cooking.html, …) are retired panel chrome and kept
# only for desktop/reference (operator report 2026-07-13: "certain links or
# buttons take me back to the old interfaces"). notes/journal/recipes have no
# estate surface yet → no navigation (reply renders as chat/toast).
_INTENT_PANEL_NAV = {
    "calendar_create":   ("/touch/home.html?domain=calendar", "new_event"),
    "calendar_show":     ("/touch/home.html?domain=calendar", None),
    "note_create":       (None,                   None),
    "journal_create":    (None,                   None),
    "weather":           ("/touch/home.html?domain=weather",  None),
    "list_add":          ("/touch/home.html?domain=lists",    "new_list_item"),
    "list_show":         ("/touch/home.html?domain=lists",    None),
    "timer_create":      ("/touch/home.html?domain=timers",   "new_timer"),
    "reminder_create":   (None,                   None),  # handled as toast
    # "Set up music" → the panel's Browse → Sources card (Connect = phone QR).
    "music_setup":       ("/touch/home.html?domain=music_sources", None),
}

# Intents that show a full-screen interactive action-form overlay on the touch panel
# instead of navigating to a detail page. The overlay appears in-place and allows
# voice + touch editing before a Confirm/Cancel decision.
_ACTION_FORM_INTENTS: frozenset[str] = frozenset({
    "calendar_create",
    "list_add",
    "list_show",
    "timer_create",
})


def _normalized_list_items(slots: dict) -> list[str]:
    try:
        from card_service import list_items

        return list_items(slots)
    except ImportError as exc:
        logging.getLogger(__name__).debug("list item normalizer import failed: %s", exc)
        raw_items = slots.get("items")
        if isinstance(raw_items, list):
            candidates = raw_items
        elif raw_items:
            candidates = [raw_items]
        elif slots.get("item") or slots.get("text"):
            candidates = [slots.get("item") or slots.get("text")]
        else:
            candidates = []
        return [item for item in (str(value or "").strip() for value in candidates) if item]


def _intent_card_data(intent) -> dict:
    """Build show_card data payload from intent slots for Google Home-style card."""
    slots = intent.slots or {}
    name = intent.name
    if name == "calendar_create":
        payload = {
            "type": "calendar",
            "data": {
                "action": "Event added",
                "title": slots.get("title") or slots.get("event") or "",
                "date": slots.get("date") or "",
                "time": slots.get("time") or "",
            },
        }
        try:
            from card_service import card_service

            payload["card"] = card_service.build_calendar_event_editor_card(slots)
        except Exception as exc:
            logger.debug("calendar_create card contract build failed: %s", exc)
        return payload
    if name == "calendar_show":
        payload = {
            "type": "calendar",
            "data": {
                "action": "Showing calendar",
                "qualifier": slots.get("qualifier") or "today",
            },
        }
        try:
            from card_service import card_service

            payload["card"] = card_service.build_calendar_timeline_card(slots)
        except Exception as exc:
            logger.debug("calendar_show card contract build failed: %s", exc)
        return payload
    if name == "list_add":
        items = _normalized_list_items(slots)
        item = items[0] if items else ""
        list_name = slots.get("list_name") or slots.get("list_type") or "Shopping"
        payload = {
            "type": "list",
            "data": {
                "list_name": list_name,
                "item": item,
            },
        }
        try:
            from card_service import card_service

            payload["card"] = card_service.build_shopping_item_editor_card(
                {**slots, "list_name": list_name, "item": item}
            )
        except Exception as exc:
            logger.debug("list_add card contract build failed: %s", exc)
        return payload
    if name == "list_show":
        items = _normalized_list_items(slots)
        list_name = slots.get("list_name") or slots.get("list_type") or "Shopping"
        payload = {
            "type": "list",
            "data": {
                "list_name": list_name,
                "items": items,
            },
        }
        try:
            from card_service import card_service

            payload["card"] = card_service.build_shopping_list_card(
                {**slots, "list_name": list_name, "items": items}
            )
        except Exception as exc:
            logger.debug("list_show card contract build failed: %s", exc)
        return payload
    if name == "timer_create":
        return {
            "type": "timer",
            "data": {
                "minutes": slots.get("minutes") or slots.get("duration") or "",
                "label": slots.get("label") or "",
            },
        }
    if name == "weather":
        return {
            "type": "weather",
            "data": {"summary": "Fetching weather…"},
        }
    # Generic answer card for all other navigation intents
    return {
        "type": "answer",
        "data": {"text": ""},
    }


def _intent_action_form_payload(intent, panel_id: str | None = None) -> dict | None:
    """Build a panel_show_action_form payload for intents that show an in-place overlay.

    Returns None for intents that don't have a form template.
    """
    import datetime
    from intent_router import _parse_date, _parse_time

    slots = intent.slots or {}
    name = intent.name

    if name == "calendar_create":
        date_raw = slots.get("date", "")
        time_raw = slots.get("time", "")
        parsed_date = (_parse_date(date_raw) if date_raw else None) or datetime.date.today().isoformat()
        parsed_time = (_parse_time(time_raw) if time_raw else "") or ""
        return {
            "panel_type": "calendar_event",
            "title": "New Calendar Event",
            "data": {
                "title": slots.get("title") or slots.get("event") or "",
                "date": parsed_date,
                "time": parsed_time,
                "duration": slots.get("duration") or "",
                "category": slots.get("category") or "general",
                "location": slots.get("location") or "",
                "notes": slots.get("notes") or "",
            },
            **({"panel_id": panel_id} if panel_id else {}),
        }

    if name in ("list_add", "list_show"):
        items = _normalized_list_items(slots)
        item = items[0] if items else ""
        return {
            "panel_type": "shopping_list",
            "title": f"{slots.get('list_name') or slots.get('list_type') or 'Shopping'} List",
            "data": {
                "list_name": slots.get("list_name") or slots.get("list_type") or "Shopping",
                "items": items,
                "item": item,
            },
            **({"panel_id": panel_id} if panel_id else {}),
        }

    if name == "timer_create":
        return {
            "panel_type": "timer",
            "title": "New Timer",
            "data": {
                "minutes": slots.get("minutes") or slots.get("duration") or 5,
                "label": slots.get("label") or "Timer",
            },
            **({"panel_id": panel_id} if panel_id else {}),
        }

    return None


async def _broadcast_intent_nav(intent, panel_id: str | None = None) -> None:
    """Broadcast UI actions to the touch panel when an intent is detected.

    For action-form intents (calendar_create, list_add/show, timer_create), a full-screen
    interactive form overlay is shown instead of navigating to a detail page.
    For all other intents, the classic panel_navigate + panel_open_form flow runs.
    A show_card is always emitted so the dashboard overlay shows intent-specific info.

    Every frame goes to the turn's OWN panel channel (``push.panel_channel``); a turn with no usable
    panel id reaches nobody. ``panel_id`` stays in the payloads for the executor's own check.
    """
    nav = _INTENT_PANEL_NAV.get(intent.name)
    if not nav:
        return
    page, form = nav
    try:
        from push import broadcaster, panel_channel

        _channel = panel_channel(panel_id)

        # ── Action-form intents: show a full-screen interactive overlay ─────
        if intent.name in _ACTION_FORM_INTENTS:
            form_payload = _intent_action_form_payload(intent, panel_id=panel_id)
            if form_payload:
                await broadcaster.broadcast(_channel, "ui_action", {
                    "action": {
                        "id": f"intent_action_form_{intent.name}",
                        "action_type": "panel_show_action_form",
                        "payload": form_payload,
                    }
                })
                # Also emit show_card for the dashboard bar.
                card = _intent_card_data(intent)
                card_payload: dict = {"type": card["type"], "data": card["data"]}
                if card.get("card"):
                    card_payload["card"] = card["card"]
                if panel_id:
                    card_payload["panel_id"] = panel_id
                await broadcaster.broadcast(_channel, "ui_action", {
                    "action": {
                        "id": f"intent_card_{intent.name}",
                        "action_type": "show_card",
                        "payload": card_payload,
                    }
                })
                return

        # ── Default: navigate to page + open form + show card ────────────────
        if page:
            nav_payload: dict = {"url": page, "label": f"Opening {page.split('/')[-1]}"}
            if panel_id:
                nav_payload["panel_id"] = panel_id
            await broadcaster.broadcast(_channel, "ui_action", {
                "action": {
                    "id": f"intent_nav_{intent.name}",
                    "action_type": "panel_navigate",
                    "payload": nav_payload,
                }
            })
        if form:
            await asyncio.sleep(0.4)  # Brief delay so page loads before form opens.
            form_payload_nav: dict = {"form": form, "prefill": intent.slots}
            if panel_id:
                form_payload_nav["panel_id"] = panel_id
            await broadcaster.broadcast(_channel, "ui_action", {
                "action": {
                    "id": f"intent_form_{intent.name}",
                    "action_type": "panel_open_form",
                    "payload": form_payload_nav,
                }
            })
        card = _intent_card_data(intent)
        card_payload_nav: dict = {"type": card["type"], "data": card["data"]}
        if card.get("card"):
            card_payload_nav["card"] = card["card"]
        if panel_id:
            card_payload_nav["panel_id"] = panel_id
        await broadcaster.broadcast(_channel, "ui_action", {
            "action": {
                "id": f"intent_card_{intent.name}",
                "action_type": "show_card",
                "payload": card_payload_nav,
            }
        })
    except Exception as exc:
        logger.warning("_broadcast_intent_nav failed (non-fatal): %s", exc)
from zoe_agent import (
    _mempalace_load_user_facts, _mempalace_add, _fire_memory_capture,
)
# Brain-lane selection has ONE source of truth (brain_dispatch.py) — every voice
# path already routes through it. Aliased so every internal call site and every
# test target name in this module stays unchanged.
from brain_dispatch import (
    use_core_brain,
    use_flue_brain as _use_flue_brain,
    brain_streaming as _brain_streaming,
    brain_oneshot as _brain_oneshot,
)
from auth import resolve_chat_caller
from user_rows import ensure_user_row
from database import get_db
from db_pool import get_db_ctx
from ui_orchestrator import enqueue_ui_action
from research_evidence import (
    build_package,
    classify_query,
    default_source_for_query,
    fetch_web_fallback,
    missing_brief_fields,
    package_needs_web_fallback,
    refused_outcome,
)
from risk_policy import is_whatsapp_connect_request
from chat_session_title import derive_session_title, title_is_weak
from session_continuity import mint as mint_session_id, resolve_session_id
import traffic_class
from ag_ui_stream import AgRunRecorder, iter_text_message_chunks, new_run_ids
from ag_ui.core import (
    CustomEvent,
    EventType,
    RunErrorEvent,
    RunFinishedEvent,
    RunStartedEvent,
    StateSnapshotEvent,
    StepFinishedEvent,
    StepStartedEvent,
    TextMessageChunkEvent,
    TextMessageEndEvent,
    TextMessageStartEvent,
    ToolCallArgsEvent,
    ToolCallEndEvent,
    ToolCallResultEvent,
    ToolCallStartEvent,
)
from ag_ui.encoder import EventEncoder

# W4-C2: SSE/AG-UI protocol mechanics moved verbatim to chat_stream_protocol.py.
# These re-exports are PERMANENT API — tests and callers import/monkeypatch these
# names on routers.chat (the voice_tts re-export contract, applied to chat).
from chat_stream_protocol import (
    brain_tool_sentinel_events,
    brain_tool_card_events,
    _iter_openclaw_heartbeats,
    _cancel_if_pending,
    _BUILDER_INTENTS,
    _detect_preview_urls,
    _synthesize_builder_actions,
    _sanitize_builder_reply,
    _extract_ui_actions,
    _map_ui_payload_to_action,
    _queue_ui_actions_background,
    _stream_openclaw_assistant_ag,
)

logger = logging.getLogger(__name__)
router = APIRouter(prefix="/api/chat", tags=["chat"])

# Intents that show a generative UI form in the chat instead of silently executing.
# The form is pre-filled from extracted slots; the user confirms before the API call is made.
_FORM_INTENTS: frozenset[str] = frozenset({
    "calendar_create",
    "note_create",
    "journal_create",
    "list_add",
    "reminder_create",
    "timer_create",
})


def _shows_form(intent_name: str, slots: dict) -> bool:
    """A recurring reminder skips the form and executes directly: the reminder
    form carries only title/date/time, so confirming it would silently store a
    one-off (and an unsupported recurrence has no title to pre-fill). The direct
    executor's reply states the schedule, or why nothing was set."""
    if intent_name == "reminder_create" and (slots.get("recurrence") or slots.get("unsupported_recurrence")):
        return False
    if intent_name == "reminder_create" and slots.get("date_unclear"):
        # "the 3rd of December" said on the 7th: the executor ASKS whether next year is meant and writes nothing; the form
        # would default the day to today.
        return False
    if intent_name == "list_add" and (not str(slots.get("list_type") or "").strip() or slots.get("list_phrase")):
        # A list the user NAMED ("my pharmacy list", "the christmas shopping list"): the direct executor adds to that list
        # or ASKS which list - a form defaulting to the type's list must never stand in for it (QA 2026-11-06).
        return False
    return intent_name in _FORM_INTENTS


# ── Typed creates: an honest reply, and (flag) the write itself for a client with no form ─────────────────────────────────
# A form-intent turn used to answer with a blurb ("Here's your note - add your content and save it.") and write nothing. Only
# the desktop chat page renders those forms; the panel's ask box, the dashboard orb and any API client saw a reply that read
# like the job was in hand, and nothing was ever saved (live 2026-12-07, demo account). Two parts:
#   * ALWAYS: the reply says plainly that nothing is saved yet, and what is still needed (``_form_reply``).
#   * ``ZOE_CHAT_TYPED_DIRECT_WRITES`` (default OFF = the form, as before): a COMPLETE note / journal / list / reminder / timer
#     create from a client that cannot render the form is executed by ``execute_intent`` - the same executors, kernel doors and
#     write receipts as the voice lane - and the reply is the executor's ("Saved your note."). A calendar create always keeps
#     the form: a typed event is never written without a confirm (see "a bare day word never creates an event").
_TYPED_DIRECT_WRITE_INTENTS: frozenset[str] = frozenset({
    "note_create",
    "journal_create",
    "list_add",
    "reminder_create",
    "timer_create",
})

# intent -> (what it is, what "done" is, the form's button)
_FORM_WORDS: dict[str, tuple[str, str, str]] = {
    "calendar_create": ("event", "on your calendar", "Create Event"),
    "note_create":     ("note", "saved", "Save Note"),
    "journal_create":  ("journal entry", "saved", "Save Entry"),
    "list_add":        ("list item", "on your list", "Add Item"),
    "reminder_create": ("reminder", "set", "Set Reminder"),
    "timer_create":    ("timer", "started", "Start Timer"),
}


def _client_renders_forms(body: object) -> bool:
    """Does the client that sent this chat request render the create forms (``zoe.ui_component`` ``*_form``)? The desktop chat
    page does, and says so with ``context.mode == "main_chat"`` (it is the only client sending that); any other client may opt
    in with ``"ui_forms": true``. Everything else - the panel's ask box, the orb, the API, a bridge - cannot."""
    if not isinstance(body, dict):
        return False
    if body.get("ui_forms") is True:
        return True
    ctx = body.get("context")
    return isinstance(ctx, dict) and ctx.get("mode") == "main_chat"


def _form_needs(intent_name: str, slots: dict, said: str = "") -> str:
    """What a create still needs before it could be saved, in words; "" when the words already carry it all."""
    slots = slots or {}
    if intent_name == "note_create":
        return "" if str(slots.get("content") or "").strip() else "what the note should say"
    if intent_name == "journal_create":
        return "" if str(slots.get("content") or "").strip() else "what to write in it"
    if intent_name == "list_add":
        return "" if _normalized_list_items(slots) else "what to add"
    if intent_name == "reminder_create":
        if not str(slots.get("title") or "").strip():
            return "what to remind you about"
        # "When" was SAID only if there is a time, or a day other than today: the simple reminder parser fills in today's date
        # when none was said, and that default must not make "remind me to call the plumber" look complete (review 2026-12-08).
        if slots.get("time"):
            return ""
        day = str(slots.get("date") or "").strip()
        if day and day != _today_iso():
            return ""
        # today's date: SAID ("remind me today to ...") or only the parser's default? The member's own word decides.
        # ... and only OUTSIDE the thing to be reminded about: "remind me to review today's notes" names no day
        # (review 2026-12-08), so the title's own words are set aside first, and a possessive "today's" never counts.
        return "" if (day and _said_today(said, str(slots.get("title") or ""))) else "when to remind you"
    if intent_name == "timer_create":
        try:
            ok = float(slots.get("minutes") or slots.get("duration") or 0) > 0
        except (TypeError, ValueError):
            ok = False
        # The parser fills in 5 minutes when no length was said, and that default must not start a timer from a bare
        # "set a timer" (review 2026-12-08, the same class as the default date above): with the member's words in hand,
        # a length counts only if they said one.
        if ok and str(said or "").strip() and not _said_a_length(said):
            ok = False
        return "" if ok else "how long the timer is for"
    if intent_name == "calendar_create":
        if not str(slots.get("title") or slots.get("event") or "").strip():
            return "what the event is"
        return "" if str(slots.get("date") or "").strip() else "which day it's on"
    return ""


_DAY_WORDS = (r"today|tonight|this (?:morning|afternoon|evening)|"
              r"(?:on )?(?:the )?\d{1,2}(?:st|nd|rd|th)\b|"
              r"(?:mon|tues|wednes|thurs|fri|satur|sun)day|"
              r"january|february|march|april|may|june|july|august|september|october|november|december")


def _said_today(said: str, title: str = "") -> bool:
    """Did the member SAY a day that turned out to be today? "today" / "tonight" / "this evening", or a day named another way
    ("on the 21st", "on Friday", a month) that the parser resolved to today's date (review 2026-12-08: "remind me to pay rent
    on the 21st", said on the 21st, must not be asked when). Never the possessive "today's", and never a word inside the
    reminder's own title."""
    if not _typed_direct_writes_on():
        # Flag off: the form's wording is exactly what it was before the wider day words: the title is set aside as typed
        # (no space folding) and only the word "today" counts.
        words = str(said or "")
        title = str(title or "").strip()
        if title:
            words = re.sub(re.escape(title), " ", words, flags=re.IGNORECASE)
        return bool(re.search(r"\btoday\b(?!['\u2019]s)", words, flags=re.IGNORECASE))
    # The parser collapses runs of spaces inside the title; the utterance may still hold them ("ring  May"). Both are
    # brought to single spaces first, or the title would not be found and its own words would count as a said day.
    words = re.sub(r"\s+", " ", str(said or "")).strip()
    title = re.sub(r"\s+", " ", str(title or "")).strip()
    if title:
        words = re.sub(re.escape(title), " ", words, flags=re.IGNORECASE)
    words = re.sub(r"\btoday['\u2019]s\b", " ", words, flags=re.IGNORECASE)
    return bool(re.search(r"\b(?:" + _DAY_WORDS + r")\b", words, flags=re.IGNORECASE))


_LENGTH_UNITS = r"(?:minutes?|mins?|hours?|hrs?|seconds?|secs?)"


def _said_a_length(said: str) -> bool:
    """Did the member say how long? A number (digits, or a spoken number word the timer parser reads) NEXT TO a unit
    ("5 minutes", "a twenty five minute timer"), or a bare number closing a "for ..." ("set a timer for ten"). A number that is
    part of a name ("a timer called room 2") is not a length (review 2026-12-08)."""
    from intent_router import _TIMER_MINUTES_PAT

    words = str(said or "")
    num = r"(?<![A-Za-z])" + _TIMER_MINUTES_PAT
    if not _typed_direct_writes_on():
        # Flag off: the form's wording is exactly what it was before the unit rule (any number counts as a length).
        return bool(re.search(num + r"(?![A-Za-z])", words, flags=re.IGNORECASE))
    if re.search(num + r"[\s-]*" + _LENGTH_UNITS + r"\b", words, flags=re.IGNORECASE):
        return True
    return bool(re.search(r"\bfor\s+" + _TIMER_MINUTES_PAT + r"\s*[.!?]?\s*$", words, flags=re.IGNORECASE))


def _today_iso() -> str:
    """Today's date as the reminder parser writes its default: the HOUSEHOLD date (ZOE_TIMEZONE), the one
    ``intent_router._extract_simple_reminder_slots`` fills in. Never the box's own date, or on a host in another zone the
    parser's default would look like a day the member said."""
    from proactive.triggers.reminder_scan import zoe_now

    return zoe_now().date().isoformat()


def _typed_direct_writes_on() -> bool:
    from typed_env import env_bool

    return env_bool("ZOE_CHAT_TYPED_DIRECT_WRITES", False)


def _typed_create_writes_now(intent_name: str, slots: dict, *, renders_forms: bool, said: str = "") -> bool:
    """True when this form-intent turn is executed instead of shown as a form (``ZOE_CHAT_TYPED_DIRECT_WRITES``): a complete
    non-calendar create from a client that cannot render the form."""
    return (intent_name in _TYPED_DIRECT_WRITE_INTENTS and not renders_forms
            and not _form_needs(intent_name, slots, said) and _typed_direct_writes_on())


def _form_reply(intent_name: str, slots: dict, *, renders_forms: bool, said: str = "") -> str:
    """The reply that goes with a create shown as a form. It never says or implies the thing is done: nothing is written until
    the form is confirmed, and a client that cannot show the form is told where it can be confirmed."""
    noun, state, button = _FORM_WORDS.get(intent_name, ("request", "saved", "Save"))
    needs = _form_needs(intent_name, slots, said)
    if needs:
        where = " Fill it in on the form, then press " + button + "." if renders_forms else " Say it again with that included."
        return f"Nothing's {state} yet: I still need {needs}.{where}"
    if renders_forms:
        return f"Here's your {noun}. It isn't {state} yet: check it, then press {button}."
    return f"That {noun} isn't {state} yet: it needs confirming on the form in Zoe's chat page."


# Long-running intents that should route through the Multica board when available.
# These get an AG-UI approval card before being queued; the raw user message is used
# as the board issue description.
_MULTICA_BOARD_INTENTS: frozenset[str] = frozenset({
    "extend_capability",
})


def _build_calendar_form_props(slots: dict) -> dict:
    import datetime
    from intent_router import _parse_date, _parse_time
    date_raw = slots.get("date", "")
    time_raw = slots.get("time", "")
    parsed_date = (_parse_date(date_raw) if date_raw else None) or datetime.date.today().isoformat()
    return {
        "title":    slots.get("title", ""),
        "date":     parsed_date,
        "time":     _parse_time(time_raw) or "" if time_raw else "",
        "category": slots.get("category", "general"),
    }


def _build_note_form_props(slots: dict) -> dict:
    return {
        "title":   slots.get("title", ""),
        "content": slots.get("content", ""),
    }


def _build_journal_form_props(slots: dict) -> dict:
    import datetime
    return {
        "content": slots.get("content", ""),
        "date":    datetime.date.today().isoformat(),
    }


def _build_list_add_form_props(slots: dict) -> dict:
    return {
        "item":      slots.get("item", ""),
        "list_type": slots.get("list_type", "shopping"),
    }


def _build_reminder_form_props(slots: dict) -> dict:
    import datetime
    from intent_router import _parse_date
    date_raw = slots.get("date", "")
    parsed_date = (_parse_date(date_raw) if date_raw else None) or datetime.date.today().isoformat()
    return {
        "title": slots.get("title", ""),
        "date":  parsed_date,
        "time":  slots.get("time", ""),   # already HH:MM from intent_router._parse_time
    }


def _build_timer_form_props(slots: dict) -> dict:
    return {
        "minutes": int(slots.get("minutes", 5)),
        "label":   slots.get("label", "Timer"),
    }


_FORM_COMPONENT_MAP: dict[str, tuple[str, callable]] = {
    "calendar_create": ("calendar_event_form", _build_calendar_form_props),
    "note_create":     ("note_create_form",    _build_note_form_props),
    "journal_create":  ("journal_create_form", _build_journal_form_props),
    "list_add":        ("list_add_form",       _build_list_add_form_props),
    "reminder_create": ("reminder_create_form", _build_reminder_form_props),
    "timer_create":    ("timer_create_form",   _build_timer_form_props),
}

# Hand-off sentinels the legacy zoe_agent brain can still emit (its escalate_to_*
# tools are never offered live, but stay defined). OpenClaw / Hermes are removed, so a
# sentinel is answered honestly in place, never streamed raw or handed anywhere.
_ESCALATION_MARKERS = ("__ESCALATE__:", "__ESCALATE_BG__:", "__ESCALATE_HERMES__:")
_NO_HANDOFF_REPLY = "I can't hand that off to another agent, so I haven't started it."
_MEMORY_AUTO_INGEST = os.environ.get("MEMORY_AUTO_INGEST", "false").lower() == "true"
# B3 (2026-10-18): the HERMES_FAST_PATH / JETSON_AGENT_MODE env gates are gone. On
# the only host that exists (the Jetson) they resolved to Zoe-Agent mode, so the
# constant is pinned there; the OpenClaw/Hermes lanes they selected against are
# deleted, so the local brain is the only lane.
_USE_ZOE_AGENT = True

# Production cutover: the brain is now zoe-core (Pi full-agent on local Gemma).
# Defaults ON. ZOE_USE_CORE_BRAIN=false falls back to the legacy zoe_agent brain
# during the validation window (removed once every avenue is proven).
# Import-time SNAPSHOT of the canonical parser: this must stay a module constant
# (it feeds the _USE_LOCAL_BRAIN lane-entry gate below, which tests monkeypatch
# as a constant), but it now shares use_core_brain()'s parse so the lane gate and
# the dispatch functions can never disagree on what the env means.
_USE_ZOE_CORE = use_core_brain()
# "Use a local brain" = either the new zoe-core (Pi) or the legacy zoe_agent. Always
# True: there is no other lane (OpenClaw / Hermes were removed).
_USE_LOCAL_BRAIN = _USE_ZOE_AGENT or _USE_ZOE_CORE
# The zoe-core Pi brain pulls memory itself every turn via the memory.ts extension
# (/api/memories/for-prompt), so also passing db_memory_context into the brain
# prompt double-injects the same facts (extra prefill). Default OFF (deduped);
# set ZOE_CHAT_INJECT_DB_MEMORY=1 to restore the old double-injection if needed.
_CHAT_INJECT_DB_MEMORY = os.environ.get("ZOE_CHAT_INJECT_DB_MEMORY", "0").strip().lower() in ("1", "true", "yes", "on")


# Hard wall-clock budget for the flag-gated compose step inside the chat
# stream. compose_card has its own HTTP timeout, but that can still hold the
# stream's RUN_FINISHED for many seconds when the model server is slow — this
# budget caps the wait as seen by the stream, whatever the cause.
_COMPOSE_STREAM_BUDGET_S = float(os.environ.get("ZOE_COMPOSE_STREAM_BUDGET_S", "6"))


async def maybe_compose_event(user_message, answer_text, *, user_id, emitted_domains):
    """Flag-gated generative-UI step: returns the zoe.ui_component CustomEvent
    carrying a composed card, or None (flag off / a domain card already emitted /
    compose failed / budget exceeded). Never raises; bounded by
    _COMPOSE_STREAM_BUDGET_S so the stream can never hang on composition."""
    try:
        from ui_compose import compose_card, compose_enabled

        if not compose_enabled() or emitted_domains:
            return None
        composed = await asyncio.wait_for(
            compose_card(user_message, answer_text, user_id=user_id),
            timeout=_COMPOSE_STREAM_BUDGET_S,
        )
        if not composed:
            return None
        return CustomEvent(
            name="zoe.ui_component",
            value={"type": "compose", "data": {"action": "Composed view"}, "card": composed},
        )
    except asyncio.TimeoutError:
        logger.info("compose skipped: exceeded stream budget %.1fs", _COMPOSE_STREAM_BUDGET_S)
        return None
    except Exception as exc:  # noqa: BLE001 — additive, never break the turn
        logger.debug("compose hook failed (non-fatal): %s", exc)
        return None


# Tier-1.5 intent fast path. Was OPENCLAW_ALL_TOOLS_ENABLED (default on, never set
# off live); a module constant now so tests can still switch it off. The old
# OPENCLAW_GUARDED_AUTO risk-gate was already unreachable (it required
# `not _USE_ZOE_AGENT`) and is deleted with its two call sites.
_INTENT_FAST_PATH_ENABLED = True
_WHATSAPP_FLOW_ENABLED = os.environ.get("WHATSAPP_FLOW_ENABLED", "true").lower() == "true"

_BROWSER_BROKER = create_default_browser_broker()

# ── Frustration signal detection ──────────────────────────────────────────────
# Lightweight in-memory tracker: session_id → list of (normalized_msg, ts) tuples
# Not persisted — session-scoped only. Proposals written via evolution_notice.
_frustration_tracker: "OrderedDict[str, list[tuple[str, float]]]" = OrderedDict()
_FRUSTRATION_WINDOW_S = 1800  # 30 minute session window
_FRUSTRATION_THRESHOLD = 3    # same message N times = frustration signal
_MAX_FRUSTRATION_SESSIONS = int(os.environ.get("ZOE_FRUSTRATION_MAX_SESSIONS", "2000"))


def _chat_pi_context_turns(context: object | None) -> str:
    if context is None:
        return ""
    last_text = str(getattr(context, "last_text", "") or "").strip()
    last_intent = str(getattr(context, "last_intent", "") or "").strip()
    if not last_text:
        return ""
    return f"previous={last_text!r}; previous_intent={last_intent}"


async def _run_chat_pi_hybrid_lane(
    message_for_processing: str,
    *,
    user_id: str,
    session_id: str,
    context: object | None = None,
    panel_id: str | None = None,
) -> dict:
    """Run the production Pi hybrid lane once and persist accepted chat output."""
    try:
        from pi_hybrid_production import (
            PiHybridProductionConfig,
            pi_hybrid_production_eligible,
            processing_cue_packet,
            try_pi_hybrid_production,
        )

        config = PiHybridProductionConfig.from_env()
        eligible, reason = pi_hybrid_production_eligible(message_for_processing, config=config)
        if not eligible:
            if config.enabled:
                logger.debug("Pi hybrid production skipped: %s", reason)
            return {"attempted": False, "reason": reason, "config_enabled": config.enabled}

        cue = await processing_cue_packet(text=message_for_processing)
        decision = await try_pi_hybrid_production(
            message_for_processing,
            user_id=user_id,
            context_turns=_chat_pi_context_turns(context),
            config=config,
        )
        response_text = str(decision.get("response_text") or "")
        action_form = decision.get("action_form") if isinstance(decision.get("action_form"), dict) else None
        accepted = bool(decision.get("accepted") and (response_text or action_form))
        payload = {
            "attempted": True,
            "cue": cue,
            "decision": decision,
            "accepted": accepted,
            "response_text": response_text,
            "action_form": action_form,
        }
        if not accepted:
            return payload

        intent_name = str(decision.get("intent") or "pi_hybrid")
        if action_form and panel_id and intent_name in _INTENT_PANEL_NAV:
            try:
                from intent_router import Intent

                asyncio.ensure_future(_broadcast_intent_nav(
                    Intent(intent_name, dict(action_form.get("prefill") or {}), 1.0),
                    panel_id=panel_id,
                ))
            except Exception as exc:
                logger.debug("Pi hybrid action form broadcast skipped: %s", exc)
            asyncio.ensure_future(_persist_memory_candidates(user_id, session_id, message_for_processing, response_text))
        if response_text:
            await _save_chat_message(session_id, "assistant", response_text, user_id=user_id)
        return payload
    except Exception as exc:
        logger.debug("Pi hybrid production path failed open to Zoe route: %s", exc)
        return {"attempted": False, "reason": "exception", "error": exc.__class__.__name__}


def _normalize_for_frustration(text: str) -> str:
    """Strip punctuation and lowercase for cosine similarity comparison."""
    return re.sub(r'[^\w\s]', '', text.lower().strip())


def _check_frustration(session_id: str, user_id: str, message: str) -> None:
    """Check if user has sent similar messages repeatedly. Fire-and-forget via asyncio."""
    import asyncio as _asyncio
    norm = _normalize_for_frustration(message)
    if len(norm) < 10:
        return  # too short to be meaningful

    now = time.time()
    entries = [
        (m, t) for m, t in _frustration_tracker.get(session_id, [])
        if now - t < _FRUSTRATION_WINDOW_S
    ]
    entries.append((norm, now))
    _bounded_lru_set(_frustration_tracker, session_id, entries, max_size=_MAX_FRUSTRATION_SESSIONS)

    # Count similar entries (simple: exact match after normalization)
    similar = sum(1 for m, _ in entries if m == norm)
    if similar >= _FRUSTRATION_THRESHOLD:
        async def _record():
            try:
                from evolution_notice import record_frustration_signal  # type: ignore[import]
                await record_frustration_signal(user_id, norm, session_id, similar)
            except Exception:
                pass
        _asyncio.ensure_future(_record())


# Off-loop runner for the panel_status ssh reachability probe (AGENTS.md fork
# rule: never fork on the event loop thread — same pattern as
# tts_waterfall._spawn_tts_cli / kanban_adapter._spawn_cli).
_SSH_PROBE_POOL = concurrent.futures.ThreadPoolExecutor(
    max_workers=2, thread_name_prefix="ssh-probe"
)
_SSH_PROBE_WAIT_GRACE_S = 5.0


async def _spawn_ssh_probe(
    args: list[str], *, timeout: float
) -> "subprocess.CompletedProcess[bytes]":
    """Run a short-lived reachability CLI off the event loop, bounded even if fork() wedges."""
    loop = asyncio.get_running_loop()

    def _blocking() -> "subprocess.CompletedProcess[bytes]":
        return subprocess.run(args, capture_output=True, timeout=timeout, check=False)

    return await asyncio.wait_for(
        loop.run_in_executor(_SSH_PROBE_POOL, _blocking),
        timeout=timeout + _SSH_PROBE_WAIT_GRACE_S,
    )


async def _build_panel_intent_card(intent, db, user_id: str) -> str:
    """Build an AG-UI markdown status card for touch panel intents."""
    import httpx as _httpx

    if intent.name == "panel_list":
        cur = await db.execute(
            "SELECT panel_id, name, location, ip_address, is_active, last_seen_at FROM panels ORDER BY created_at DESC"
        )
        rows = await cur.fetchall()
        if not rows:
            return (
                "**Touch Panels** — none registered yet.\n\n"
                "To set up your first panel, say **\"set up touch panel\"** or scan the QR code on the panel screen."
            )
        lines = ["**Touch Panels**\n"]
        for r in rows:
            dot = "🟢" if r["is_active"] else "🔴"
            ip = r["ip_address"] or "unknown IP"
            last = r["last_seen_at"] or "never"
            name = r["name"] or r["panel_id"]
            loc = f" · {r['location']}" if r["location"] else ""
            lines.append(f"{dot} **{name}** (`{r['panel_id']}`){loc} — {ip} · last seen {last}")
        lines.append("\n[Manage panels](/settings.html#touch-panels)")
        return "\n".join(lines)

    elif intent.name == "panel_status":
        cur = await db.execute(
            "SELECT panel_id, name, ip_address, last_seen_at, ssh_user, ssh_port FROM panels WHERE is_active = 1 ORDER BY created_at DESC LIMIT 5"
        )
        rows = await cur.fetchall()
        if not rows:
            return "No active panels registered. Say **\"set up touch panel\"** to add one."
        lines = ["**Panel Status**\n"]
        for r in rows:
            ip = r["ip_address"]
            reachable = None
            if ip:
                try:
                    # Off-loop spawn (AGENTS.md fork rule): run-to-completion
                    # subprocess.run in a small dedicated pool — never a fork on
                    # the event loop thread. run()'s own timeout kills+reaps a
                    # stalled ssh child in the worker thread; the coroutine-side
                    # wait_for still bounds this turn even if the fork itself
                    # wedges (run()'s timeout only starts once Popen returns).
                    result = await _spawn_ssh_probe(
                        [
                            "ssh", "-o", "ConnectTimeout=4", "-o", "StrictHostKeyChecking=no",
                            "-o", "BatchMode=yes", "-p", str(r["ssh_port"] or 22),
                            f"{r['ssh_user'] or 'pi'}@{ip}", "echo ok",
                        ],
                        timeout=6.0,
                    )
                    reachable = result.returncode == 0
                except Exception:
                    reachable = False
            ssh_dot = ("🟢 SSH ok" if reachable else "🔴 SSH unreachable") if reachable is not None else "⚪ no IP"
            lines.append(f"**{r['name'] or r['panel_id']}** · {ip or 'no IP'} · {ssh_dot} · last seen {r['last_seen_at'] or 'never'}")
        return "\n".join(lines)

    elif intent.name == "panel_setup":
        return (
            "**Set up a new touch panel**\n\n"
            "1. Power on the Raspberry Pi (fresh image)\n"
            "2. A WiFi hotspot named **ZoeTouch-Setup-XXXX** will appear\n"
            "3. Connect your phone to that hotspot\n"
            "4. Select your home WiFi and tap **Connect**\n"
            "5. The panel will auto-update, then show a **QR code**\n"
            "6. Scan the QR code with your phone — confirm the name/location\n"
            "7. Your panel is live!\n\n"
            "Or enter a 6-character code here: say **\"connect panel XXXXXX\"**\n\n"
            "[Manage panels](/settings.html#touch-panels)"
        )

    elif intent.name == "panel_confirm_code":
        code = (intent.slots or {}).get("code", "").upper()
        if not code:
            return "What's the 6-character code shown on the panel screen?"
        # Look up the code in DB and confirm it
        row = await (await db.execute(
            "SELECT code, device_id, status, expires_at FROM panel_provision_codes WHERE code = ?",
            (code,),
        )).fetchone()
        if not row:
            return f"Code **{code}** wasn't found. Make sure the panel is showing the code and hasn't expired."
        if row["status"] == "expired":
            return f"Code **{code}** has expired. The panel will generate a new code — scan the updated QR."
        if row["status"] == "confirmed":
            return f"Code **{code}** was already confirmed. The panel should be connecting now."
        return (
            f"Code **{code}** found. Open this link on your phone to name and confirm the panel:\n\n"
            f"[Pair panel →](/touch/pair.html?code={code})"
        )

    return "I couldn't build a panel card for that intent."


# Per-session concurrency guard: only one OpenClaw turn runs per session at a time.
# If a second request arrives for the same session while one is running, it waits
# up to _SESSION_LOCK_TIMEOUT_S before being rejected to avoid duplicate responses.
_SESSION_LOCKS: dict[str, asyncio.Lock] = {}
_SESSION_LOCK_TIMEOUT_S = float(os.environ.get("ZOE_SESSION_LOCK_TIMEOUT_S", "5"))


def _get_session_lock(session_id: str) -> asyncio.Lock:
    if session_id not in _SESSION_LOCKS:
        _SESSION_LOCKS[session_id] = asyncio.Lock()
    return _SESSION_LOCKS[session_id]

@_conv.accessor
async def _persist_ag_ui_run(session_id: str, run_id: str, events: list) -> None:
    """Best-effort persistence of the wire-format event list for debugging / future resume. ``session_id``: a verified
    ``conversation_handle`` (a bare id writes nothing)."""
    if not events:
        return
    try:
        session_id = _conv.require(session_id)
        # get_db_ctx, not `async for db in get_db()`: exiting the generator
        # early leaks the pooled connection (#953 / the 2026-07-03 pool drain).
        async with get_db_ctx() as db:
            await db.execute(
                """INSERT INTO chat_ag_ui_runs (id, session_id, run_id, events)
                   VALUES (?, ?, ?, ?)""",
                (uuid.uuid4().hex[:16], session_id, run_id, json.dumps(events)),
            )
            await db.commit()
    except Exception as e:
        logger.warning("chat_ag_ui_runs persist failed (non-fatal): %s", e)


def _extract_memory_candidates(user_message: str, assistant_response: str):
    """Back-compat shim: legacy dict shape over the unified extractor.

    Kept so in-tree tests and any external callers that still expect the
    pre-consolidation dict contract keep working. New code should call
    ``memory_extractor.extract_candidates`` directly, which returns typed
    ``MemoryCandidate`` dataclasses.
    """
    from memory_extractor import extract_candidates

    return [
        {
            "memory_type": c.memory_type,
            "title": c.title or c.memory_type.title(),
            "content": c.text,
            "entity_type": c.entity_type,
            "entity_id": c.entity_id,
            "confidence": c.confidence,
            "source_type": "chat",
            "source_excerpt": c.source_excerpt,
            "visibility": "personal",
            "provenance": {"session_id": None},
        }
        for c in extract_candidates(user_message, assistant_response)
    ]


# The member's erase generation is read HERE, when the turn queues this task (``ensure_future(_persist_memory_candidates(...))``):
# every memory write the passes below make is dropped if the member is erased after that (``user_erase_gate.scheduled``).
@_erase_gate.scheduled_at_call("user_id")
async def _persist_memory_candidates(user_id: str, session_id: str, user_message: str, assistant_response: str,
                                     *, calendar_reask: bool = False, forget_claimed: bool = False):
    """Single post-turn memory hook.

    Runs two passes in parallel:
    1. Regex extraction  — zero-latency, catches explicit patterns immediately.
    2. LLM turn digest   — background Gemma call, catches nuanced facts the
                           regex misses (relationships, pets, life events, etc.)
                           within seconds rather than waiting for the 3am batch.

    Scheduled with ``asyncio.ensure_future`` (the turn returns first), so the
    ONLY completion signal is ``memory_capture_stats`` — started before any
    early return, completed in ``finally`` — read via
    ``GET /api/memories/capture-status`` (internal token). Harness contract:
    ``scripts/perf/samantha_bar.py`` waits on it before scoring S7.

    ``forget_claimed``: the forget route owned the turn (``DispatchResult.forget_claimed``). Its forget is finished: nothing below reads
    the words, so no second forget runs and nothing is captured.
    """
    if not forget_claimed:
        try:  # the struggle detector (this task already runs after the reply; a bounded put_nowait that never raises)
            import struggle_detector

            # the voice-mode lane appends the spoken-reply instructions to the message it processes: observe the user's words only
            _words = user_message or ""
            try:
                from routers.voice_tts import _VOICE_SYSTEM_PROMPT_SUFFIX as _vsfx
                _words = _words.split("\n" + _vsfx)[0]
            except Exception:  # noqa: BLE001
                pass
            struggle_detector.observe("chat", _words, assistant_response, user_id, session_id)
        except Exception:  # noqa: BLE001
            pass
    try:  # a person's turn just completed on this lane (fast paths never enter the brain slot): the passes below are post-turn
        import brain_slot_guard

        brain_slot_guard.note_turn_completed()
    except Exception:  # noqa: BLE001
        pass
    import memory_capture_stats

    try:
        memory_capture_stats.started(user_id)
    except Exception as exc:  # noqa: BLE001 - a counter: it never stops the hook (the owner's own retraction runs below)
        logger.warning("memory capture start not counted (%s)", type(exc).__name__)
    ok = False
    try:
        # The impl swallows extractor/digest exceptions (it must never crash the
        # turn) and reports them as False — a failed capture is COMPLETED but
        # FAILED, never a success, so a waiter (S7) cannot pass on it.
        # Every write this capture makes (and every task it spawns) carries THIS turn (turn_forget.capture_scope): a
        # "forget that" on the next turn refuses whatever of it has not landed yet.
        import turn_forget as _tf

        with _tf.capture_scope(user_id, _capture_words(user_message)):
            # the keyword is passed only when set: every other turn calls the implementation exactly as before
            ok = bool(await _persist_memory_candidates_impl(
                user_id, session_id, user_message, assistant_response, **({"calendar_reask": True} if calendar_reask else {}),
                **({"forget_claimed": True} if forget_claimed else {})))
    finally:
        memory_capture_stats.completed(user_id, ok=ok)


def _turn_task_class(message: str) -> str:
    """``classify_query``, except that a forget instruction is never research: "forget everything I told you about the best flights
    to compare" gets the forget route, not a research brief (whose path skips the fast tiers and ends at the brain)."""
    try:
        import forget_route

        if forget_route.decide(message) is not None:
            return "general"
    except Exception:  # noqa: BLE001
        pass
    return classify_query(message)


async def _forget_first(message: str, user_id: str, session_id: str, channel: str):
    """The forget route's result when the member's own words are a forget instruction, else None. Both typed lanes ask it FIRST: before the
    capabilities text, the WhatsApp flow (which replaces the words), the research brief, the fast-path switch and the brain. Fenced
    third-party text is never a command. Never raises."""
    try:
        import forget_route

        fenced = untrusted_content.untrusted_source_in(message)
        offers = forget_route.offers_on()
        if offers:      # the yes, no or "the second one" to what a forget just asked; any other turn ends that question
            import forget_offer

            if fenced:
                forget_offer.drop(session_id)
            elif await forget_offer.heard(session_id, message):
                answered = await forget_offer.answer(session_id, message, user_id, session_id=session_id)
                if answered is not None:
                    return answered
        if fenced or forget_route.decide(message) is None:
            return None
        import fast_tiers

        with forget_offer.may_ask(session_id, spoken=False) if offers else contextlib.nullcontext():
            return (await fast_tiers.resolve(message, user_id, session_id, channel=channel)
                    or await forget_route.answer(message, user_id, lane=channel))
    except Exception as exc:  # noqa: BLE001 - never breaks a turn
        logger.warning("chat forget route failed (non-fatal): %s", type(exc).__name__)
        return None


def _capture_words(user_message: str) -> str:
    """The user's own words of a turn (the voice-mode lane appends its spoken-reply instructions to the message)."""
    words = user_message or ""
    try:
        from routers.voice_tts import _VOICE_SYSTEM_PROMPT_SUFFIX as _vsfx
        words = words.split("\n" + _vsfx)[0]
    except Exception:  # noqa: BLE001
        pass
    return words


# The moment this turn's user message was saved (``ZOE_MEMORY_IMPLICIT_SUPERSEDE`` on), or ``None`` = the flag is off for this turn.
# Set ONCE per turn by ``_mark_turn_at`` (the turn's only read of the flag); tasks scheduled from the turn inherit it, and the turn
# digest stamps its rows with it (``run_turn_digest(turn_at=, implicit_on=)``). Unset (a memory pass run outside a chat turn) = the
# memory pass reads the flag itself, once.
_TURN_AT_UNSET = object()
_TURN_AT: contextvars.ContextVar = contextvars.ContextVar("zoe_chat_turn_at", default=_TURN_AT_UNSET)


def _mark_turn_at() -> None:
    """The turn's one flag read: on, note when the user's message was saved; off, record the answer and nothing else (no clock read)."""
    _TURN_AT.set(time.time() if _typed_flag("ZOE_MEMORY_IMPLICIT_SUPERSEDE") else None)


async def _persist_memory_candidates_impl(user_id: str, session_id: str, user_message: str,
                                          assistant_response: str, *, calendar_reask: bool = False,
                                          forget_claimed: bool = False) -> bool:
    """True when every memory pass ran cleanly (or there was nothing to capture);
    False when any pass raised — logged here, counted by the wrapper."""
    # FIRST, before anything reads the words: a turn the forget route owned is a finished forget. "no, don't remember that! forget that"
    # took the note Zoe had just named, and the raw words then read as a retraction further down: the turn before it went as well.
    if forget_claimed:
        return True
    # Nobody identified (the guest session or any other sentinel - "guest" only used to be checked): no durable memory pass
    # runs, for anyone (user_filters.is_unidentified; the same wall as the voice lane and MemoryService.ingest).
    from user_filters import is_unidentified as _is_unidentified

    if _is_unidentified(user_id):
        logger.info("GUEST_MEMORY_DISCARD lane=chat passes=all")
        return True
    # A reply the HOLD tier wrote (hold_the_fact: "I've got your dentist appointment down as Friday, and
    # that's what you told me...") means the owner's contradicting claim was NOT accepted this turn: mining
    # it would store the very value Zoe just declined to adopt, behind the reply's back. The confirmed
    # update is made by the tier itself, through MemoryService.review, not by an extractor.
    try:
        from hold_the_fact import is_own_reply as _htf_own_reply
        if _htf_own_reply(assistant_response):
            return True
    except Exception:
        pass  # never let the guard break extraction itself
    # "No, Friday" right after a calendar answer was answered by re-reading the calendar for Friday (fast_tiers' calendar
    # re-ask): the words name the day to look at, never a fact about the person, so nothing of the turn is mined. The turn itself
    # says so when it SCHEDULES this task (``calendar_reask``): the answer belongs to that one turn, however late this runs and
    # whatever the member's later turns were - nothing is looked up by reply text, session or time.
    if calendar_reask:
        return True
    # BM5: an off-the-record turn reaches no extractor, no digest, no person extractor, no suggestion detector (the audit
    # line is written where the turn was marked; nothing here logs the words).
    try:
        import memory_provenance as _mp

        if _mp.is_off_record(user_id, user_message):
            logger.info("OFF_RECORD user=%s skipped=memory_passes lane=chat", user_id)
            return True
    except Exception:  # noqa: BLE001
        pass
    # A memory COMMAND ("forget everything about Delia", "forget that") is an
    # instruction, not a fact — mining it minted junk rows ("Gift idea for
    # everything about: Delia", live repro 2026-07-13) that resurrected the
    # just-forgotten entity into the recall packet. Skip every extractor pass.
    try:
        from intent_router import _FORGET_ENTITY_RE, _FORGET_LAST_RE
        t = (user_message or "").strip()
        if _FORGET_LAST_RE.match(t) or _FORGET_ENTITY_RE.match(t):
            return True
        import forget_topic as _ft_cap
        if _ft_cap.parse(_capture_words(t).strip()) is not None:
            return True          # a topic forget is an instruction, never a fact, and never "forget the previous turn"
        # A short retraction of the PREVIOUS turn that another lane answered ("actually no, don't remember that, forget
        # that please. its not a real plan" reached the brain, QA round 3b): the owner still asked, so that turn is
        # retracted here - its rows and its capture still in flight - exactly as the forget intent does (idempotent: after
        # the intent ran this finds the turn already forgotten). Nothing of this turn is mined either.
        import memory_quality as _mq
        import turn_forget as _tf

        _own = _capture_words(t).strip()
        if _tf.is_forget_turn(_own) and len(_own.split()) <= _mq.FORGET_MAX_WORDS:
            try:
                from intent_router import _execute_forget_last
                await _execute_forget_last(user_id)
            except Exception as exc:  # noqa: BLE001 - a retraction that failed is a failed capture, never words to mine
                logger.warning("post-turn retraction failed (%s)", type(exc).__name__)
                return False
            return True
        import forget_route as _fr
        if _fr.decide(_own) is not None:
            return True          # the polite and target-less forms the anchored patterns above do not read ("could you forget ...")
    except Exception:
        pass  # never let the guard break extraction itself
    # The mirror case: an EXPLICIT "remember/note that …" utterance clears any
    # forget tombstone whose name it mentions — regardless of which lane
    # answered the turn (the semantic router sometimes sends a re-teach to the
    # note/brain lane, whose mined extraction would otherwise be shadow-dropped
    # and the re-teach silently lost; live repro 2026-07-13).
    try:
        from memory_tombstones import clear_matching as _tomb_clear, is_explicit_teach
        if is_explicit_teach(user_message):
            _tomb_clear(user_id, user_message)
    except Exception:
        pass
    try:
        from memory_extractor import extract_and_ingest
        from memory_digest import run_turn_digest
        from person_extractor import process_text as _person_extract
        from person_extractor_llm import process_text_llm as _person_extract_llm
        from latent_intent_detector import detect_and_store as _detect_suggestions

        # The turn's own answer (set at arrival, inherited by this task): no second flag read. Outside a chat turn nothing marked it,
        # so the pass reads the flag once itself and stamps "now".
        _marked = _TURN_AT.get()
        if _marked is _TURN_AT_UNSET:
            _marked = time.time() if _typed_flag("ZOE_MEMORY_IMPLICIT_SUPERSEDE") else None
        _turn_kw = {"implicit_on": _marked is not None, **({"turn_at": _marked} if _marked is not None else {})}

        _mx_results = await asyncio.gather(
            extract_and_ingest(
                user_message,
                assistant_response,
                user_id=user_id,
                session_id=session_id,
                source="chat_regex",
                auto_approve=_MEMORY_AUTO_INGEST,
            ),
            run_turn_digest(
                user_id,
                user_message,
                assistant_response,
                session_id=session_id,
                source="turn_digest",
                # the turn's one answer goes down: the digest reads the flag NOT at all; off adds only ``implicit_on=False``
                **_turn_kw,
            ),
            # USER MESSAGE ONLY — never mine the assistant reply for facts.
            # Feeding f"{user_message}\n{assistant_response}" here stored Zoe's
            # own sentences ("... but I don't have a specific favorite recipe
            # noted for you right now.") as approved user memories, which then
            # surfaced in the recall packet and reinforced the wrong answer
            # (poisoned-store bug, 2026-07-07). Pinned by
            # tests/test_memory_extractor_purity.py.
            _person_extract(
                user_message,
                user_id=user_id,
                source="conversation",
                session_id=session_id,
            ),
            _person_extract_llm(
                user_message,
                user_id=user_id,
                source="conversation",
                session_id=session_id,
            ),
            return_exceptions=True,
        )
        # QA review F3 (silent fact loss): with return_exceptions=True and the
        # results discarded, a dying extractor vanished without a trace — whole
        # turns' facts were lost while the reply claimed "I'll remember that".
        # Name-and-shame each failed pass at WARNING so loss is visible in ops.
        clean = True
        for _mx_name, _mx_res in zip(
            ("extract_and_ingest", "run_turn_digest", "person_extract", "person_extract_llm"),
            _mx_results,
        ):
            if isinstance(_mx_res, BaseException):
                clean = False
                logger.warning(
                    "memory pass %s FAILED for user=%s (fact loss possible): %s",
                    _mx_name, user_id, _mx_res,
                )
                try:  # QA review F13: make silent fact loss countable in ops
                    from memory_metrics import memory_async_extract_fail_count
                    memory_async_extract_fail_count.labels(
                        lane="chat", pass_name=_mx_name).inc()
                except Exception:
                    pass
        # Latent-intent detection stays asynchronous (it can await Gemma), but it
        # WRITES (pending_suggestions), so it is tracked under the same per-user
        # in_flight accounting: started here, completed in its own finally. A
        # waiter (harness teardown) therefore sees in_flight == 0 only once this
        # write has landed or failed — never while it could still race a delete.
        asyncio.ensure_future(_tracked_suggestions(user_id, _detect_suggestions(
            user_message,
            user_id=user_id,
            session_id=session_id,
        )))
        return clean
    except Exception as e:
        logger.warning("Memory candidate persistence failed: %s", e)
        return False


async def _tracked_suggestions(user_id: str, coro) -> None:
    """Await the latent-suggestions writer under memory_capture_stats accounting."""
    import memory_capture_stats

    memory_capture_stats.started(user_id)
    ok = False
    try:
        await coro
        ok = True
    except asyncio.CancelledError:
        raise
    except Exception as exc:  # noqa: BLE001 — logged, counted, never propagates
        logger.warning("latent intent detection failed: %s", exc)
    finally:
        memory_capture_stats.completed(user_id, ok=ok)


def _sitting_kw(user: dict) -> dict:
    """``{"sitting": ...}`` for an accountless caller (``auth.resolve_chat_caller``), else ``{}`` (a signed-in account's call is
    exactly main's)."""
    return {"sitting": user.get("chat_sitting") or ""} if user.get("chat_accountless") else {}


# A refused conversation says which kind of refusal it is, and nothing about the conversation itself: a fixed code a client can
# act on (an expired sitting: drop the stored id and start afresh), never its owner, title or history.
CONVERSATION_EXPIRED = "conversation_expired"
NOT_YOUR_CONVERSATION = "Not your chat session"


def _sitting_verdict(row, sitting: str) -> str | None:
    """None when the stored conversation belongs to THIS accountless sitting and is still live; ``CONVERSATION_EXPIRED`` when it is
    this sitting's but its last activity is outside the sitting window (``session_continuity.window``); otherwise
    ``NOT_YOUR_CONVERSATION``. Anything unreadable is not this sitting's (fail closed)."""
    import hmac
    from datetime import datetime, timezone

    from session_continuity import parse_ts, window

    try:
        meta = json.loads(row["metadata"] or "{}")
    except (TypeError, ValueError, KeyError, IndexError):
        return NOT_YOUR_CONVERSATION
    bound = meta.get("sitting") if isinstance(meta, dict) else None
    if not (isinstance(bound, str) and bound and sitting and hmac.compare_digest(bound, sitting)):
        return NOT_YOUR_CONVERSATION
    ts = parse_ts(row["updated_at"])
    return None if ts is not None and datetime.now(timezone.utc) - ts <= window() else CONVERSATION_EXPIRED


def _conversation_verdict(row, user_id: str, sitting: str | None) -> str | None:
    """None when ``row`` (a ``chat_sessions`` row, read AFTER any insert) is this caller's to continue, else the refusal.

    A caller without an account (``user_filters.is_unidentified``: every accountless principal is filed under one) must prove
    its sitting: an omitted or empty ``sitting`` is a refusal, never "any". Only an account continues on owner alone."""
    from user_filters import is_unidentified

    if not row or row["user_id"] != user_id:
        return NOT_YOUR_CONVERSATION
    if sitting is None and is_unidentified(user_id):
        return NOT_YOUR_CONVERSATION
    return None if sitting is None else _sitting_verdict(row, sitting)


async def _ensure_user_and_chat_session(session_id: str, user_id: str, *, sitting: str | None = None) -> "_conv.ConversationHandle":
    """THE way a turn obtains its conversation: get or create, then VERIFY - every route that creates or resumes one goes through
    here (the chat send and stream, the voice lane, the A2A stream through ``locked_chat_stream``).

    The row is created if missing (``INSERT ... ON CONFLICT DO NOTHING``; the UI sends client session ids before
    ``POST /sessions/``) and is then ALWAYS read back and checked, whichever branch ran: a concurrent request may have created the
    same id first, so "I just inserted it" is never trusted. It must be the caller's (``user_id``) and, for an accountless caller
    (``sitting``, ``_sitting_kw``), bound to its sitting (server-written ``chat_sessions.metadata.sitting``) and still live.
    Otherwise 403 with a fixed code (``CONVERSATION_EXPIRED`` for this sitting's own expired conversation,
    ``NOT_YOUR_CONVERSATION`` for anything else), before anything is read or written in it. A caller without an account with no
    ``sitting`` is always refused. Returns the verified ``conversation_handle`` - the only thing the history readers and turn
    writers accept."""
    from fastapi import HTTPException

    select = "SELECT user_id, updated_at, metadata FROM chat_sessions WHERE id = ?"
    # get_db_ctx, not `async for db in get_db()`: exiting the generator
    # early leaks the pooled connection (#953 / the 2026-07-03 pool drain).
    async with get_db_ctx() as db:
        row = await (await db.execute(select, (session_id,))).fetchone()
        if not row:
            await ensure_user_row(db, user_id)
            if sitting is None:
                await db.execute(
                    "INSERT INTO chat_sessions (id, user_id, title) VALUES (?, ?, ?) ON CONFLICT DO NOTHING",
                    (session_id, user_id, "New Chat"),
                )
            else:
                await db.execute(
                    "INSERT INTO chat_sessions (id, user_id, title, metadata) VALUES (?, ?, ?, ?) ON CONFLICT DO NOTHING",
                    (session_id, user_id, "New Chat", json.dumps({"sitting": sitting})),
                )
            await db.commit()
            row = await (await db.execute(select, (session_id,))).fetchone()      # whoever won the insert
        verdict = _conversation_verdict(row, user_id, sitting)
        if verdict:
            raise HTTPException(status_code=403, detail=verdict)
        await ensure_user_row(db, user_id)
        await db.commit()
    return _conv.verified(session_id, user_id, "owner" if sitting is None else "owner+sitting")


def _turn_conversation(conv, session_id: str):
    """The turn's conversation after ``_ensure_user_and_chat_session``: its verified handle. (A test double of that function may
    return nothing; the bare id it leaves is refused by every guarded reader and writer.)"""
    return conv if isinstance(conv, _conv.ConversationHandle) else session_id


@_conv.accessor
async def _load_chat_history(session_id, limit: int = 12) -> list[dict]:
    """The conversation's last ``limit`` turns, oldest first, for a chat turn's brain context. ``session_id``: a verified
    ``conversation_handle``; a bare id is refused (``UnverifiedConversation``) before any read."""
    session_id = _conv.require(session_id)
    # get_db_ctx, not `async for db in get_db()`: exiting the generator
    # early leaks the pooled connection (#953 / the 2026-07-03 pool drain).
    async with get_db_ctx() as db:
        rows = await db.execute(
            "SELECT role, content FROM chat_messages WHERE session_id = ? ORDER BY created_at DESC LIMIT ?",
            (session_id, int(limit)),
        )
        rows = await rows.fetchall()
    return [{"role": r[0], "content": r[1]} for r in reversed(rows)]


@_conv.accessor
async def _save_chat_message(
    session_id: str, role: str, content: str, user_id: str | None = None,
    *, truncated: bool = False, speaker_verified: bool | None = None, count_turn: bool = True, message_id: str | None = None,
) -> bool:
    """Persist a single chat turn to chat_messages.

    Returns True only when the row was actually committed (False for empty
    content or a swallowed DB failure), so callers can decide whether the
    reply still needs a recovery save. The insert is idempotent on ``message_id``
    (primary key, ``ON CONFLICT DO NOTHING``): a second writer of the same id
    gets True for the row the first one committed, and writes nothing.

    Mirrors the OpenClaw gateway pattern: the caller sends only the new message;
    the server owns the transcript. Zoe Agent reads this table for conversation
    history on the next turn, enabling proper follow-on context.

    When `user_id` is supplied (and is a real, non-guest identity) it is recorded
    into `chat_messages.metadata` as JSON {"user_id": ...}. Auth happens per-turn
    but `chat_sessions.user_id` stays 'guest', so idle consolidation reads this
    per-turn user to know whose memory to write. Guest/empty users are not stored.
    """
    clean_content = (content or "").strip()
    if not clean_content:
        return False
    try:
        session_id = _conv.require(session_id)       # a turn is written only into a verified conversation
    except _conv.UnverifiedConversation:
        logger.warning("CHAT_SAVE_REFUSED unverified conversation role=%s", role)
        return False
    meta: dict = {}
    if user_id and user_id not in ("guest", "voice-daemon", ""):
        meta["user_id"] = user_id
    if truncated:
        # Flags a partial reply persisted after a mid-stream failure (P3-A): the
        # tokens the user saw before the brain raised, saved so history isn't lost.
        meta["truncated"] = True
    if speaker_verified is False:
        # The voice speaker gate's REJECTION travels with the row, so a later pass that reads chat_messages (the exact-words
        # catch-up) cannot reclassify a turn the gate refused as the owner's own words. Only a rejection is recorded:
        # no verdict / verified leaves the metadata exactly as before.
        meta["speaker_verified"] = False
    # BM5 (ZOE_MEMORY_PROVENANCE_ANSWERS): number the user's turn (so "why did you say that?" can find the reply before it) and
    # claim an off-the-record turn at its FIRST sight. An off-the-record user turn - and the reply to it, which can restate it -
    # is saved flagged `off_record`, so the readers that rebuild memory from this table at night (digest, idle consolidation, the
    # exact-words catch-up, the pronoun-anchor lookback) leave it out. The row is still stored: it is the conversation's history.
    try:
        import memory_provenance as _mp

        if user_id and role == "user":
            if count_turn:   # the voice lane has two writers of one user row (arrival + recovery, ONE id): only the first counts
                _mp.note_user_turn(user_id, clean_content, session_id)
                try:   # what "forget that" points at: the owner's previous TURN, never the newest memory write (turn_forget)
                    import turn_forget as _tf

                    _tf.note_user_turn(user_id, clean_content)
                except Exception:  # noqa: BLE001
                    pass
            if _mp.claim_turn(user_id, clean_content):
                meta["off_record"] = True
            else:
                # A FORGET COMMAND is an instruction, never a fact: the transcript readers (idle consolidation, the nightly digest,
                # the fast-path context, exact words) must never mine it or hand it back - a topic forget writes no ledger entry,
                # so "forget that I told you about my brother" itself was re-mined into a row about the brother (QA round 10a).
                import turn_forget as _tf_cmd

                _own_words = _capture_words(clean_content)
                if _tf_cmd.is_forget_instruction(_own_words) or _tf_cmd.claimed(_own_words):
                    meta["off_record"] = True
        elif user_id and role == "assistant" and _mp.reply_is_off_record(user_id):
            meta["off_record"] = True
    except Exception:  # noqa: BLE001 - bookkeeping must never lose a saved turn
        pass
    # P-2: the turn's traffic class (household | harness | probe | ci), server-derived (traffic_class.py), so a
    # reader of this table can tell the household's turns from the harness that was 97% of them (2026-10-19).
    meta["traffic_class"] = traffic_class.current()
    metadata = json.dumps(meta) if meta else None
    # Use the context-managed pool acquire (deterministic release). The bare
    # `async for db in get_db(): ... break` form leaves the generator suspended
    # at the yield when broken out of, so the connection isn't returned to the
    # pool until GC — under fire-and-forget concurrency that produced the
    # asyncpg "another operation is in progress" errors that dropped saves.
    try:
        from db_pool import get_db_ctx
        async with get_db_ctx() as db:
            await db.execute(
                "INSERT INTO chat_messages (id, session_id, role, content, metadata) "
                "VALUES (?, ?, ?, ?, ?) ON CONFLICT DO NOTHING",
                ((message_id or uuid.uuid4().hex), session_id, role, clean_content, metadata),
            )
            await _touch_chat_session(db, session_id=session_id, content=clean_content)
            await db.commit()
        return True
    except Exception as _sme:
        # Warning, not debug: a dropped save means the reply the user saw is
        # missing from history, and callers use the False return to recover.
        logger.warning(
            "_save_chat_message failed (%s turn for session %s dropped): %s",
            role, session_id, _sme,
        )
        return False


@_conv.accessor
async def _touch_chat_session(db, *, session_id: str, content: str, user_id: str | None = None) -> None:
    """Refresh session recency and promote weak titles from the saved turn. ``session_id``: a verified ``conversation_handle``."""
    session_id = _conv.require(session_id)
    where = "id = ? AND user_id = ?" if user_id else "id = ?"
    params = (session_id, user_id) if user_id else (session_id,)
    title_row = await db.execute_fetchall(
        f"SELECT title FROM chat_sessions WHERE {where}",
        params,
    )
    if not title_row:
        return
    current_title = dict(title_row[0]).get("title") or "New Chat"
    new_title = derive_session_title(content) if content.strip() and title_is_weak(current_title) else None
    if new_title:
        await db.execute(
            f"UPDATE chat_sessions SET updated_at = NOW()::text, title = ? WHERE {where}",
            (new_title, *params),
        )
    else:
        await db.execute(
            f"UPDATE chat_sessions SET updated_at = NOW()::text WHERE {where}",
            params,
        )


INTENT_LABELS = {
    "list_add": "Shopping List",
    "list_show": "Shopping List",
    "list_remove": "Shopping List",
    "calendar_create": "Calendar",
    "calendar_show": "Calendar",
    "reminder_create": "Reminders",
    "reminder_list": "Reminders",
    "people_create": "Contacts",
    "people_search": "Contacts",
    "note_create": "Notes",
    "note_search": "Notes",
    "note_list": "Notes",
    "weather": "Weather",
    "journal_create": "Journal",
    "journal_streak": "Journal",
    "journal_prompt": "Journal",
    "transaction_create": "Transactions",
    "transaction_summary": "Transactions",
    "daily_briefing": "Daily Briefing",
    # New intents (ZOE-42, ZOE-15, ZOE-9, ZOE-10, ZOE-13)
    "greeting": "Greeting",
    "smart_home": "Smart Home",
    "calculate": "Calculator",
    "set_volume": "Volume",
}


_APPROVE_RE = re.compile(r"^/approve\s+([a-zA-Z0-9_-]{8,})\s*(.*)$")

def _research_followup_prompt(missing: list[str]) -> str:
    questions = {
        "location": "What location should I search in?",
        "budget": "What budget or price range should I use?",
        "timeframe": "What date or timeframe should I target?",
    }
    prompts = [questions[m] for m in missing if m in questions]
    if not prompts:
        return ""
    return "Before I start research, I need a bit more detail: " + " ".join(prompts)


async def _capture_research_screenshot(
    *,
    query: str,
    candidate_source: str,
    user_id: str,
    session_id: str,
) -> tuple[str, str]:
    """Capture a screenshot for research evidence using broker-backed browser control."""
    navigate_to = (candidate_source or "").strip() or default_source_for_query(query)
    try:
        plan = _BROWSER_BROKER.plan_action(
            action="capture_screenshot",
            params={
                "navigate_to": navigate_to,
                "timeout_s": 15.0,
                "screenshot_timeout_s": 20.0,
            },
            user_id=user_id,
            session_id=f"chat:{session_id}",
            action_class="read_only_research",
            requested_surface="zoeCloak",
        )
        result = await _BROWSER_BROKER.execute(plan)
        image_b64 = str(result.get("image_base64") or "").strip()
        if result.get("ok") and image_b64:
            return image_b64, navigate_to
    except Exception as exc:
        logger.debug("research screenshot capture failed (non-fatal): %s", exc)
    return "", navigate_to


async def _build_research_package(
    *,
    query: str,
    response_text: str,
    backend: str,
    user_id: str,
    session_id: str,
) -> dict:
    """Build research package and attach screenshot evidence when possible."""
    fallback_rows: list[dict] = []
    web_lookup: dict = {}
    refused = False
    pkg = build_package(query=query, response_text=response_text, backend=backend)
    if package_needs_web_fallback(pkg):
        # B10.0: the outcome says WHY rows may be empty (blocked / error / off /
        # nothing found) so the package is honest instead of placeholder-shaped.
        lookup_door.begin()      # ZOE_OS_LOOKUPS=kernel: this request's one record per class is made before the thread hop
        try:
            outcome = await asyncio.to_thread(fetch_web_fallback, query)
        except kernel_door.Refused as exc:      # the Zoe OS lookups door said no (a caller the roster does not name): nothing
            outcome = refused_outcome(exc)      # was sent; the package says so and the turn goes on, as for any failed lookup
            refused = True
        fallback_rows = outcome.results
        web_lookup = outcome.as_dict()
        pkg = build_package(
            query=query,
            response_text=response_text,
            backend=backend,
            web_fallback_results=fallback_rows,
            web_lookup=web_lookup,
        )
    source = (pkg.get("sources") or [""])[0]
    if refused:      # FINAL for this turn's research: no screenshot either (the browser is another way out of the box)
        return pkg
    if not source:
        # Nothing to photograph: the lookup was off / blocked / errored / empty
        # AND the reply cited no source of its own. `_capture_research_screenshot`
        # would otherwise fall back to a duckduckgo.com search URL — so `off`
        # would still send the query out, and a search-page capture would be
        # shown as "evidence" beside the failure message. A source the reply
        # itself cites is still captured regardless of the lookup outcome: that
        # outcome governs the honest row, not evidence the reply already has.
        return pkg
    image_b64, screenshot_url = await _capture_research_screenshot(
        query=query,
        candidate_source=str(source or ""),
        user_id=user_id,
        session_id=session_id,
    )
    if image_b64:
        pkg = build_package(
            query=query,
            response_text=response_text,
            backend=backend,
            screenshot_b64=image_b64,
            screenshot_url=screenshot_url,
            web_fallback_results=fallback_rows,
            web_lookup=web_lookup,
        )
    return pkg


def _extract_approval_token(message: str):
    m = _APPROVE_RE.match((message or "").strip())
    if not m:
        return None, message
    token = m.group(1)
    rest = (m.group(2) or "").strip()
    return token, rest or message


async def _resolve_approval(user_id: str, approval_id: str) -> dict | None:
    # get_db_ctx, not `async for db in get_db()`: exiting the generator
    # early leaks the pooled connection (#953 / the 2026-07-03 pool drain).
    async with get_db_ctx() as db:
        rows = await db.execute_fetchall(
            """SELECT * FROM openclaw_approvals
               WHERE id = ? AND user_id = ? AND status = 'pending'
               ORDER BY created_at DESC LIMIT 1""",
            (approval_id, user_id),
        )
        if not rows:
            return None
        row = dict(rows[0])
        await db.execute(
            "UPDATE openclaw_approvals SET status='approved', resolved_at=NOW()::text WHERE id = ?",
            (approval_id,),
        )
        await db.commit()
        return row
    return None


def _settled_on_enabled() -> bool:
    """ZOE_REMINDER_CORRECTION, read only AFTER ``_is_settled_on_question`` matched at both fast-tier call sites: a turn of any
    other shape never gets here, and a shaped turn with the flag off pays this one read and nothing else (no import, no await)."""
    try:
        return bool(_typed_flag("ZOE_REMINDER_CORRECTION"))
    except Exception:  # noqa: BLE001 - main's turn
        return False


async def _settled_on(message: str, user: dict):
    """The fast-tier result for "what did we settle on?" (an object with ``reply``), or None. Recognition and the answer are
    ``intent_router.settled_on_reply``'s (ZOE_REMINDER_CORRECTION); this only presents it. Never raises."""
    reply = await _settled_on_reply(message, user)
    if not reply:
        return None
    from types import SimpleNamespace

    return SimpleNamespace(reply=reply, tier="settled", ui=None)


def _bind_reminder_turn(user_id: str, session_id: str, client_msg_id: str | None) -> None:
    """Name this chat turn for a retry-stable reminder request id (reminder_turn_id); no client_msg_id = no id (main's create)."""
    try:
        from reminder_turn_id import bind_turn
        bind_turn("chat", user_id, session_id, client_msg_id or "")
    except Exception:  # noqa: BLE001
        pass


async def chat_stream_generator(
    message: str,
    session_id: str,
    user: dict,
    *,
    req_panel_id: str | None = None,
    channel: str = "chat",
    client_msg_id: str | None = None,
    ui_forms: bool = False,
):
    # ui_forms: the client renders the create forms (_client_renders_forms) - only then is "confirm it on the form" an answer
    user_id = user["user_id"]
    _bind_reminder_turn(user_id, session_id, client_msg_id)
    _bind_device_turn(user_id, session_id)      # "it" = the device last controlled for this person in THIS chat (#3035)
    session_id = _turn_conversation(await _ensure_user_and_chat_session(session_id, user_id, **_sitting_kw(user)), session_id)
    # Persist user turn immediately — enables history for Zoe Agent on the NEXT request
    _mark_turn_at()
    await _save_chat_message(session_id, "user", message, user_id=user_id)
    # Frustration signal detection (non-blocking, session-scoped)
    _check_frustration(session_id, user_id, message)
    enc = EventEncoder()
    recorder = AgRunRecorder()
    run_id, assistant_message_id = new_run_ids()
    # The chat page rates a streamed reply by ``assistant_message_id`` before it ever reloads history, so the FIRST assistant
    # row this run saves is stored under that id (one id end to end: page, chat_messages, the failure-capture outcome row).
    _mid_box = [assistant_message_id]

    def _claim_mid() -> str | None:
        return _mid_box.pop() if _mid_box else None

    run_mode = "chat"
    # P3-A: accumulate brain tokens at generator scope so the error path can
    # recover the partial the user already saw. `persisted_assistant` guards
    # against double-saving once the normal-path save has been scheduled.
    full_response = ""
    persisted_assistant = False

    def emit(ev):
        return recorder.emit(enc, ev)

    try:
        yield emit(RunStartedEvent(type=EventType.RUN_STARTED, thread_id=session_id, run_id=run_id))
        yield emit(
            CustomEvent(
                name="zoe.run_meta",
                value={
                    "runId": run_id,
                    "sessionId": session_id,
                    "mode": run_mode,
                },
            )
        )
        yield emit(
            CustomEvent(
                name="zoe.session",
                value={"sessionId": session_id, "messageId": assistant_message_id},
            )
        )

        approval_token, message_for_processing = _extract_approval_token(message)
        if approval_token:
            approved = await _resolve_approval(user_id, approval_token)
            if not approved:
                yield emit(
                    RunErrorEvent(
                        type=EventType.RUN_ERROR,
                        message="Approval token is invalid or already used.",
                        code="approval_invalid",
                    )
                )
                return
            message_for_processing = approved.get("request_text") or message_for_processing
            yield emit(
                CustomEvent(
                    name="zoe.run_log",
                    value={"level": "info", "message": "Approval accepted. Executing requested action."},
                )
            )

        # A new early return above this line must be listed in tests/test_forget_first.py, with the reason it may come before a forget.
        _forgot = await _forget_first(message_for_processing, user_id, session_id, channel)
        lc = "" if _forgot is not None else message_for_processing.lower().strip()
        task_class = _turn_task_class(message_for_processing)
        response_text = ""
        if task_class == "research":
            missing = missing_brief_fields(message_for_processing)
            if missing:
                followup = _research_followup_prompt(missing)
                yield emit(
                    TextMessageStartEvent(
                        type=EventType.TEXT_MESSAGE_START,
                        message_id=assistant_message_id,
                        role="assistant",
                    )
                )
                async for line in iter_text_message_chunks(enc, recorder, assistant_message_id, followup):
                    yield line
                yield emit(
                    TextMessageEndEvent(
                        type=EventType.TEXT_MESSAGE_END,
                        message_id=assistant_message_id,
                    )
                )
                yield emit(
                    RunFinishedEvent(type=EventType.RUN_FINISHED, thread_id=session_id, run_id=run_id)
                )
                await _save_chat_message(session_id, "assistant", followup, user_id=user_id, message_id=_claim_mid())
                return
        if "what can you do right now" in lc or lc in {"/capabilities", "capabilities", "tools"}:
            try:
                caps_text = __import__("agent_sync").read_capabilities_snapshot(12000)
            except Exception:
                caps_text = "Zoe's tools include calendar, lists, reminders, notes, memory, music and smart home."
            capabilities_text = f"Zoe capabilities:\n\n{caps_text}"
            yield emit(
                TextMessageStartEvent(
                    type=EventType.TEXT_MESSAGE_START,
                    message_id=assistant_message_id,
                    role="assistant",
                )
            )
            async for line in iter_text_message_chunks(enc, recorder, assistant_message_id, capabilities_text):
                yield line
            yield emit(TextMessageEndEvent(type=EventType.TEXT_MESSAGE_END, message_id=assistant_message_id))
            yield emit(RunFinishedEvent(type=EventType.RUN_FINISHED, thread_id=session_id, run_id=run_id))
            await _save_chat_message(session_id, "assistant", capabilities_text, user_id=user_id, message_id=_claim_mid())
            return

        if _forgot is None and _WHATSAPP_FLOW_ENABLED and is_whatsapp_connect_request(message_for_processing) \
                and not untrusted_content.untrusted_source_in(message_for_processing):
            yield emit(
                CustomEvent(
                    name="zoe.run_log",
                    value={"level": "info", "message": "Starting WhatsApp connect flow preflight..."},
                )
            )
            flow_text = (
                "Starting WhatsApp connection workflow.\n"
                "1) Preflight checks\n"
                "2) Credential/session validation\n"
                "3) QR/session handshake\n"
                "4) Webhook and test message validation\n"
                "I'll ask before any write or sign-in step."
            )
            yield emit(TextMessageStartEvent(type=EventType.TEXT_MESSAGE_START, message_id=assistant_message_id, role="assistant"))
            async for line in iter_text_message_chunks(enc, recorder, assistant_message_id, flow_text):
                yield line
            yield emit(TextMessageEndEvent(type=EventType.TEXT_MESSAGE_END, message_id=assistant_message_id))
            message_for_processing = (
                "Connect WhatsApp integration for user with full guided flow: "
                "preflight checks, credential/session validation, qr/session setup, webhook test, "
                "and remediation steps. Use guarded execution and ask for confirmation before any write/auth step."
            )

        use_intent_fast_path = _INTENT_FAST_PATH_ENABLED or _forgot is not None
        if task_class == "research":
            # Research requests must flow through the evidence path, not terse intent handlers.
            use_intent_fast_path = False
        if untrusted_content.untrusted_source_in(message_for_processing):
            # Someone else's words, fenced by the producer (a forwarded Telegram message): never run a command written
            # inside the quote here - only the brain answers it, and it refuses writes for this turn (untrusted_content.py).
            use_intent_fast_path = False

        _chat_ctx = _CHAT_CONTEXTS.get(session_id) or _CC()
        if use_intent_fast_path:
            # Tier-1.5 channel-agnostic fast path (the SAME core voice uses): answer
            # calendar / lists / weather / time / people / memory sub-second instead
            # of the Pi-hybrid/brain lane below. Threshold-gated in expert_dispatch —
            # only confident matches short-circuit; otherwise None → hybrid unchanged.
            try:
                import fast_tiers as _fast_path
                _fp_res = _forgot or (await _settled_on(message_for_processing, user) if _is_settled_on_question(message_for_processing) and _settled_on_enabled() else None) or await _fast_path.resolve(
                    message_for_processing, user_id, session_id,
                    channel=channel,
                )
            except Exception as _fp_exc:  # never let the fast path break a turn
                logger.debug("chat_stream fast_path resolve failed (non-fatal): %s", _fp_exc)
                _fp_res = None
            if _fp_res is not None and getattr(_fp_res, "reply", ""):
                _fp_reply = _fp_res.reply
                yield emit(TextMessageStartEvent(
                    type=EventType.TEXT_MESSAGE_START,
                    message_id=assistant_message_id,
                    role="assistant",
                ))
                async for line in iter_text_message_chunks(enc, recorder, assistant_message_id, _fp_reply):
                    yield line
                yield emit(TextMessageEndEvent(
                    type=EventType.TEXT_MESSAGE_END,
                    message_id=assistant_message_id,
                ))
                # A pull's one-tap "was that welcome?" row (proactive.pull.welcome_component).
                _fp_comp = (getattr(_fp_res, "ui", None) or {}).get("zoe_component")
                if _fp_comp:
                    yield emit(CustomEvent(name="zoe.component", value=_fp_comp))
                asyncio.ensure_future(_persist_memory_candidates(user_id, session_id, message_for_processing, _fp_reply,
                                                                 calendar_reask=getattr(_fp_res, "tier", "") == "calendar_reask",
                                                                 forget_claimed=getattr(_fp_res, "forget_claimed", False)))
                asyncio.ensure_future(_save_chat_message(session_id, "assistant", _fp_reply, user_id=user_id, message_id=_claim_mid()))
                yield emit(RunFinishedEvent(type=EventType.RUN_FINISHED, thread_id=session_id, run_id=run_id))
                return
            _pi_hybrid = await _run_chat_pi_hybrid_lane(
                message_for_processing,
                user_id=user_id,
                session_id=session_id,
                context=_chat_ctx,
                panel_id=req_panel_id,
            )
            if _pi_hybrid.get("attempted"):
                _pi_cue = _pi_hybrid.get("cue") or {}
                if _pi_cue.get("available"):
                    yield emit(CustomEvent(name="zoe.pi_hybrid_cue", value={
                        "text": _pi_cue.get("text") or "",
                        "event": _pi_cue.get("event"),
                        "source": "pi_hybrid_production",
                    }))
                yield emit(StateSnapshotEvent(
                    type=EventType.STATE_SNAPSHOT,
                    snapshot={
                        "status": "generating",
                        "phase": "pi_hybrid",
                        "model": "Zoe",
                        "detail": _pi_cue.get("text") or "Checking...",
                    },
                ))
                _pi_decision = _pi_hybrid.get("decision") or {}
                yield emit(CustomEvent(name="zoe.pi_hybrid_decision", value={
                    "accepted": _pi_decision.get("accepted"),
                    "reason": _pi_decision.get("reason"),
                    "intent": _pi_decision.get("intent"),
                    "intent_group": _pi_decision.get("intent_group"),
                    "agreement_kind": _pi_decision.get("agreement_kind"),
                    "production_route_change": _pi_decision.get("production_route_change"),
                    "lab_result": _pi_decision.get("lab_result"),
                    "execution_scope": _pi_decision.get("execution_scope"),
                    "action_form": _pi_hybrid.get("action_form"),
                }))
                if _pi_hybrid.get("accepted"):
                    action_form = _pi_hybrid.get("action_form") or {}
                    if action_form:
                        component = action_form.get("component")
                        prefill = action_form.get("prefill") or {}
                        if component:
                            yield emit(CustomEvent(
                                name="zoe.ui_component",
                                value={"component": component, "props": prefill},
                            ))
                    response_text = str(_pi_hybrid.get("response_text") or "")
                    yield emit(TextMessageStartEvent(
                        type=EventType.TEXT_MESSAGE_START,
                        message_id=assistant_message_id,
                        role="assistant",
                    ))
                    async for line in iter_text_message_chunks(enc, recorder, assistant_message_id, response_text):
                        yield line
                    yield emit(TextMessageEndEvent(type=EventType.TEXT_MESSAGE_END, message_id=assistant_message_id))
                    yield emit(RunFinishedEvent(type=EventType.RUN_FINISHED, thread_id=session_id, run_id=run_id))
                    return
        intent = await detect_and_extract_intent(
            message_for_processing, user_id, context=_chat_ctx, session_id=session_id
        ) if use_intent_fast_path else None
        # The router head is the authority over a keyword claim (INTENT_GATE):
        # "who is flying in on Thursday…" must reach the brain + recall packet,
        # not the contacts lookup (Samantha bar S1). A veto also skips Tier 0.5.
        _intent_vetoed = False
        if intent is not None:
            import fast_tiers as _ft_gate
            if not _ft_gate.keyword_intent_allowed(intent.name, message_for_processing, lane="chat"):
                # (a plain air-con on / off the resolver puts on a climate unit is not vetoed: intent_router.climate_veto_exemption)
                intent = await climate_veto_exemption(intent, message_for_processing)
                _intent_vetoed = intent is None
        if intent:
            _chat_ctx.activate(intent.name, getattr(intent, "slots", {}), message_for_processing)
            _bounded_lru_set(_CHAT_CONTEXTS, session_id, _chat_ctx, max_size=_MAX_CHAT_CONTEXT_SESSIONS)

        # Tier 0.5: LLM classifier for short missed utterances
        _tier05_hint: Optional[Intent] = None
        # "Which device?" for a bare "turn it off" is the LAST claim: the classifier below still gets the turn first, as on main
        _asks_which = intent is not None and bool((getattr(intent, "slots", None) or {}).get("ask_which"))
        if (intent is None or _asks_which) and not _intent_vetoed and use_intent_fast_path and len(message_for_processing.split()) <= 20:
            try:
                from intent_classifier_llm import (
                    classify_intent_with_context as _classify,
                    CONFIDENCE_EXECUTE_THRESHOLD,
                    CONFIDENCE_HINT_THRESHOLD,
                )
                _classified = await _classify(message_for_processing, context=_chat_ctx, timeout=2.0)
                if _classified and _classified.confidence >= CONFIDENCE_EXECUTE_THRESHOLD:
                    # the detector's own rule for an intent found in a conversation (intent_router.in_conversation): it carries
                    # this chat's id, so a reminder it makes is filed under THIS chat, and any other intent ends "cancel that"
                    intent = _in_conversation(_classified, user_id, session_id)
                    _chat_ctx.activate(intent.name, getattr(intent, "slots", {}), message_for_processing)
                    _bounded_lru_set(_CHAT_CONTEXTS, session_id, _chat_ctx, max_size=_MAX_CHAT_CONTEXT_SESSIONS)
                    logger.info("Tier 0.5 hit: %s confidence=%.2f", intent.name, intent.confidence)
                elif _classified and _classified.confidence >= CONFIDENCE_HINT_THRESHOLD and not _asks_which:
                    _tier05_hint = _classified
                    logger.info("Tier 0.5 hint: %s confidence=%.2f", _classified.name, _classified.confidence)
            except Exception as _e:
                logger.debug("Tier 0.5 classifier failed (non-fatal): %s", _e)

        if intent:
            # Slot NAMES only: the values are the member's own words (a reminder's title, a note's text, what to cancel).
            logger.info("Intent matched: %s slots=%s", intent.name, sorted(getattr(intent, "slots", None) or {}))
            logger.info("intent_outcome=matched intent=%s", intent.name)
            # Panel navigation is intentionally NOT fired from the web chat path.
            # _broadcast_intent_nav is preserved for voice and touch-panel request paths.

            label = INTENT_LABELS.get(intent.name, intent.name)
            tool_call_id = uuid.uuid4().hex[:12]
            tool_name = f"zoe-data.{intent.name}"

            yield emit(StepStartedEvent(type=EventType.STEP_STARTED, step_name=label))
            yield emit(
                ToolCallStartEvent(
                    type=EventType.TOOL_CALL_START,
                    tool_call_id=tool_call_id,
                    tool_call_name=tool_name,
                    parent_message_id=assistant_message_id,
                )
            )
            slots = getattr(intent, "slots", None) or {}
            yield emit(
                ToolCallArgsEvent(
                    type=EventType.TOOL_CALL_ARGS,
                    tool_call_id=tool_call_id,
                    delta=json.dumps(slots),
                )
            )
            yield emit(ToolCallEndEvent(type=EventType.TOOL_CALL_END, tool_call_id=tool_call_id))

            # ── Form-based intents: show a generative UI tile instead of silently executing ──
            if _shows_form(intent.name, slots) and _typed_create_writes_now(intent.name, slots, renders_forms=ui_forms, said=message):
                # ZOE_CHAT_TYPED_DIRECT_WRITES: a complete create from a client with no form runs the executor below
                # (execute_intent - the voice lane's executors and kernel doors), never a form nobody can confirm.
                logger.info("intent_outcome=matched_direct_write intent=%s", intent.name)
                # (a typed timer's store is already loaded: main.py's lifespan awaits skybridge_service.preload_timers(), which
                # reads the snapshot on a worker thread before the app serves; nothing here reads a file on the loop)
            elif _shows_form(intent.name, slots):
                logger.info("intent_outcome=matched_form intent=%s", intent.name)
                _comp_name, _prop_builder = _FORM_COMPONENT_MAP[intent.name]
                _form_props = _prop_builder(slots)
                yield emit(
                    ToolCallResultEvent(
                        type=EventType.TOOL_CALL_RESULT,
                        message_id=assistant_message_id,
                        tool_call_id=tool_call_id,
                        content=json.dumps({"status": "form_shown", "component": _comp_name}),
                        role="tool",
                    )
                )
                yield emit(StepFinishedEvent(type=EventType.STEP_FINISHED, step_name=label))
                yield emit(
                    CustomEvent(
                        name="zoe.ui_component",
                        value={"component": _comp_name, "props": _form_props},
                    )
                )
                # Never a promise: the text says nothing is saved yet, and what is still needed (_form_reply).
                _blurb = _form_reply(intent.name, slots, renders_forms=ui_forms, said=message)
                yield emit(TextMessageStartEvent(type=EventType.TEXT_MESSAGE_START, message_id=assistant_message_id, role="assistant"))
                async for line in iter_text_message_chunks(enc, recorder, assistant_message_id, _blurb):
                    yield line
                yield emit(TextMessageEndEvent(type=EventType.TEXT_MESSAGE_END, message_id=assistant_message_id))
                asyncio.ensure_future(_save_chat_message(session_id, "assistant", _blurb, user_id=user_id, message_id=_claim_mid()))
                return  # skip the standard execute_intent path

            # ── Touch Panel intents: AG-UI status cards ───────────────────────
            if intent.name in ("panel_setup", "panel_status", "panel_list", "panel_confirm_code"):
                logger.info("intent_outcome=panel_%s", intent.name)
                try:
                    panel_card_md = await _build_panel_intent_card(intent, db, user_id)
                except Exception as _pe:
                    logger.warning("panel intent card error: %s", _pe)
                    panel_card_md = "I had trouble fetching panel status. Check `/api/panels` for details."
                yield emit(TextMessageStartEvent(type=EventType.TEXT_MESSAGE_START, message_id=assistant_message_id, role="assistant"))
                async for line in iter_text_message_chunks(enc, recorder, assistant_message_id, panel_card_md):
                    yield line
                yield emit(TextMessageEndEvent(type=EventType.TEXT_MESSAGE_END, message_id=assistant_message_id))
                yield emit(RunFinishedEvent(type=EventType.RUN_FINISHED, thread_id=session_id, run_id=run_id))
                asyncio.ensure_future(_save_chat_message(session_id, "assistant", panel_card_md, user_id=user_id, message_id=_claim_mid()))
                return

            # ── Multica board routing for long-running intents ────────────────
            # Board-routed intents get an AG-UI approval card; the raw user_text is the board issue description.
            if intent.name in _MULTICA_BOARD_INTENTS:
                try:
                    from multica_client import MULClient  # type: ignore[import]
                    _mul = MULClient()
                    if _mul.is_configured():
                        import uuid as _uuid2
                        _board_task_id = _uuid2.uuid4().hex[:12]
                        _card_text = (
                            f"**Task ready for board**\n\n"
                            f"**{message_for_processing[:80]}**\n\n"
                            f"Est. 5–15 min · Will appear on the Multica board.\n\n"
                            f"[Start now](/api/agent/board/approve?task_id={_board_task_id}) | "
                            f"[Review first](/api/agent/board/review?task_id={_board_task_id})"
                        )
                        yield emit(TextMessageStartEvent(type=EventType.TEXT_MESSAGE_START, message_id=assistant_message_id, role="assistant"))
                        async for line in iter_text_message_chunks(enc, recorder, assistant_message_id, _card_text):
                            yield line
                        yield emit(TextMessageEndEvent(type=EventType.TEXT_MESSAGE_END, message_id=assistant_message_id))
                        yield emit(RunFinishedEvent(type=EventType.RUN_FINISHED, thread_id=session_id, run_id=run_id))
                        asyncio.ensure_future(_save_chat_message(session_id, "assistant", _card_text, user_id=user_id, message_id=_claim_mid()))
                        return
                except ImportError:
                    pass  # Multica not installed — fall through to standard OpenClaw path
                except Exception as _mul_exc:
                    logger.warning("Multica board routing failed, falling through: %s", _mul_exc)

            result = await execute_intent(intent, user_id)

            if result:
                logger.info("intent_outcome=matched_exec_ok intent=%s", intent.name)
                body = result if len(result) <= 12000 else result[:12000] + "…"
                yield emit(
                    ToolCallResultEvent(
                        type=EventType.TOOL_CALL_RESULT,
                        message_id=assistant_message_id,
                        tool_call_id=tool_call_id,
                        content=body,
                        role="tool",
                    )
                )
                yield emit(StepFinishedEvent(type=EventType.STEP_FINISHED, step_name=label))
                yield emit(
                    TextMessageStartEvent(
                        type=EventType.TEXT_MESSAGE_START,
                        message_id=assistant_message_id,
                        role="assistant",
                    )
                )
                async for line in iter_text_message_chunks(enc, recorder, assistant_message_id, result):
                    yield line
                yield emit(
                    TextMessageEndEvent(
                        type=EventType.TEXT_MESSAGE_END,
                        message_id=assistant_message_id,
                    )
                )
                asyncio.ensure_future(_persist_memory_candidates(user_id, session_id, message_for_processing, result))
                asyncio.ensure_future(_save_chat_message(session_id, "assistant", result, user_id=user_id, message_id=_claim_mid()))
            else:
                logger.warning("Intent %s execution failed, falling back to LLM", intent.name)
                logger.info("intent_outcome=matched_exec_failed intent=%s fallback=zoe_agent", intent.name)
                _tc_status = {"status": "failed", "tool": tool_name}
                yield emit(
                    ToolCallResultEvent(
                        type=EventType.TOOL_CALL_RESULT,
                        message_id=assistant_message_id,
                        tool_call_id=tool_call_id,
                        content=json.dumps(_tc_status),
                        role="tool",
                    )
                )
                yield emit(StepFinishedEvent(type=EventType.STEP_FINISHED, step_name=label))
                yield emit(
                    StateSnapshotEvent(
                        type=EventType.STATE_SNAPSHOT,
                        snapshot={
                            "status": "generating",
                            "phase": "zoe_agent",
                            "model": "Zoe",
                            "detail": "Thinking…",
                        },
                    )
                )
                task = asyncio.create_task(
                    _brain_oneshot(message_for_processing, session_id, user_id)
                )
                try:
                    async for hb in _iter_openclaw_heartbeats(emit, task, phase_label="Zoe"):
                        yield hb
                    response_text = await task
                finally:
                    await _cancel_if_pending(task)
                if (response_text or "").startswith(_ESCALATION_MARKERS):
                    response_text = _NO_HANDOFF_REPLY  # nothing to escalate to (see _ESCALATION_MARKERS)
                _, actions = _extract_ui_actions(response_text)
                if actions:
                    asyncio.ensure_future(_queue_ui_actions_background(actions, user_id, session_id))
                asyncio.ensure_future(_persist_memory_candidates(user_id, session_id, message_for_processing, response_text))
                if response_text:
                    asyncio.ensure_future(_save_chat_message(session_id, "assistant", response_text, user_id=user_id, message_id=_claim_mid()))
                async for line in _stream_openclaw_assistant_ag(
                    enc, recorder, assistant_message_id, response_text,
                    intent_name=intent.name if intent else None,
                ):
                    yield line
        else:
            logger.info("intent_outcome=no_match fast_path=%s", bool(use_intent_fast_path))
            if _USE_LOCAL_BRAIN:
                # ── Zoe Agent: Gemma 4 E4B-QAT with MemPalace + tools — true SSE streaming ──
                tier_label = "Jetson"
                yield emit(
                    StateSnapshotEvent(
                        type=EventType.STATE_SNAPSHOT,
                        snapshot={
                            "status": "generating",
                            "phase": "zoe_agent",
                            "model": "Zoe",
                            "detail": "Thinking…",
                        },
                    )
                )
                yield emit(
                    CustomEvent(
                        name="zoe.run_log",
                        value={"level": "info", "message": f"{tier_label} Agent streaming…"},
                    )
                )
                yield recorder.emit(
                    enc,
                    TextMessageStartEvent(
                        type=EventType.TEXT_MESSAGE_START,
                        message_id=assistant_message_id,
                        role="assistant",
                    ),
                )
                full_response = ""
                # Load recent conversation history so Zoe Agent has context for follow-ups ("yes", etc.)
                prior_history: list[dict] = []
                try:
                    prior_history = await _load_chat_history(session_id, limit=12)
                    # A write-claim guard replacement line ("I didn't manage to add that…") in the history teaches a brain
                    # "tools fail": the neutral marker instead (claim_correction, ZOE_WRITE_CLAIM_CORRECTION; off = unchanged).
                    import claim_correction as _cc

                    prior_history = [dict(h, content=_cc.history_safe(h["content"])) if h["role"] == "assistant" else h
                                     for h in prior_history]
                except Exception as _he:
                    logger.debug("history load failed (non-fatal): %s", _he)
                # Zoe Agent loads MemPalace facts internally. We also load a copy here
                # so that if Pi escalates to OpenClaw, the context prefix isn't blank.
                pi_db_memory = await _mempalace_load_user_facts(user_id)
                # Load user portrait (synthesized narrative understanding of the user).
                # Fast SQLite key-lookup — non-fatal if table not yet populated.
                pi_portrait = ""
                try:
                    from user_portrait import load_portrait  # type: ignore[import]
                    pi_portrait = await load_portrait(user_id) or ""
                except Exception as _pe:
                    logger.debug("chat: portrait load failed (non-fatal): %s", _pe)
                expanded_msg = message_for_processing
                if _tier05_hint is not None:
                    expanded_msg = (
                        f"[Intent hint: {_tier05_hint.name}, confidence {_tier05_hint.confidence:.2f}, "
                        f"slots {_tier05_hint.slots}] "
                    ) + expanded_msg
                # Tracks tool_call_id → tool name across the brain stream so the
                # result/finish events can re-use the name the start event paired
                # with (the brain's result sentinel may omit it).
                _brain_tool_names: dict[str, str] = {}
                # Wave A: UI domains already carded this turn (dedupe repeat calls).
                _brain_card_domains: set[str] = set()
                async for chunk in _brain_streaming(
                    expanded_msg,
                    session_id,
                    user_id,
                    history=prior_history or None,
                    # Deduped by default: the memory.ts extension already injects the
                    # for-prompt packet, so don't double-inject the same facts here.
                    db_memory_context=(pi_db_memory or None) if _CHAT_INJECT_DB_MEMORY else None,
                    portrait=pi_portrait or None,
                ):
                    if chunk.startswith(_ESCALATION_MARKERS):
                        # Nothing to escalate to (OpenClaw / Hermes are gone): say so
                        # in this message instead of streaming the raw sentinel.
                        full_response += _NO_HANDOFF_REPLY
                        yield recorder.emit(
                            enc,
                            TextMessageChunkEvent(
                                type=EventType.TEXT_MESSAGE_CHUNK,
                                message_id=assistant_message_id,
                                role="assistant",
                                delta=_NO_HANDOFF_REPLY,
                            ),
                        )
                        break
                    if chunk.startswith("__SEARCH_START__:"):
                        # Web search is about to execute — immediately stream a status line
                        # so the user sees activity instead of silence during the search delay.
                        _sq = chunk[len("__SEARCH_START__:"):]
                        _search_notice = (
                            f"Searching the web for *{_sq}*…\n\n" if _sq
                            else "Searching the web…\n\n"
                        )
                        full_response += _search_notice
                        yield recorder.emit(
                            enc,
                            TextMessageChunkEvent(
                                type=EventType.TEXT_MESSAGE_CHUNK,
                                message_id=assistant_message_id,
                                role="assistant",
                                delta=_search_notice,
                            ),
                        )
                        continue
                    if chunk.startswith("__DEEP_RESEARCH_START__:"):
                        # Deep research (~60s) — stream a context-aware status so the
                        # user knows what's happening and doesn't see a blank screen.
                        _dq = chunk[len("__DEEP_RESEARCH_START__:"):]
                        _dq_l = _dq.lower()
                        if re.search(r'\b(price|prices|cheap|cheapest|cost|buy|stock)\b', _dq_l):
                            _action = "Comparing prices across local stores"
                        elif re.search(r'\b(event|concert|festival|show|movie|cinema|gig|market|what.?s on)\b', _dq_l):
                            _action = "Checking what's on"
                        elif re.search(r'\b(restaurant|cafe|coffee|pizza|eat|food|pub|bar|takeaway)\b', _dq_l):
                            _action = "Finding local dining options"
                        elif re.search(r'\b(plumber|electrician|mechanic|dentist|doctor|pharmacy|vet|tradie|tradesman|cleaner|handyman)\b', _dq_l):
                            _action = "Finding local service providers"
                        elif re.search(r'\b(hotel|motel|airbnb|accommodation|stay)\b', _dq_l):
                            _action = "Checking accommodation"
                        elif re.search(r'\b(flight|flights|bus|train|timetable|schedule)\b', _dq_l):
                            _action = "Checking transport options"
                        elif re.search(r'\b(job|jobs|work|hiring|vacancy)\b', _dq_l):
                            _action = "Searching job listings"
                        else:
                            _action = "Researching"
                        # Extract a capitalised location from the query for the message
                        _loc_m = re.search(r'\b([A-Z][a-z]+(?:\s+[A-Z][a-z]+)*)\b', _dq)
                        _loc_part = f" in {_loc_m.group(1)}" if _loc_m else ""
                        _dr_notice = f"{_action}{_loc_part} — visiting multiple sources, this takes ~60s…\n\n"
                        full_response += _dr_notice
                        yield recorder.emit(
                            enc,
                            TextMessageChunkEvent(
                                type=EventType.TEXT_MESSAGE_CHUNK,
                                message_id=assistant_message_id,
                                role="assistant",
                                delta=_dr_notice,
                            ),
                        )
                        continue
                    if chunk.startswith("__THINKING__:"):
                        # Tool activity hint — emit as a transient state snapshot (not message text)
                        _thinking_tool = chunk[len("__THINKING__:"):]
                        _tool_label = _thinking_tool.replace("_", " ").title()
                        yield emit(StateSnapshotEvent(
                            type=EventType.STATE_SNAPSHOT,
                            snapshot={"status": "generating", "phase": "tool", "detail": f"Using {_tool_label}…"},
                        ))
                        continue
                    if chunk.startswith("__UI__:"):
                        # Zoe Agent visual tool — emit via the same zoe.ui_component CUSTOM
                        # event used by every other component path in chat.py. The frontend
                        # handler for this event mounts to messageGroup (not contentEl) so
                        # components survive RUN_FINISHED. The test also detects this event.
                        try:
                            comp = json.loads(chunk[7:])
                            yield emit(CustomEvent(name="zoe.ui_component", value=comp))
                        except Exception as _uie:
                            logger.debug("__UI__ parse error (non-fatal): %s", _uie)
                        continue
                    if chunk.startswith("__TOOL__:"):
                        # Brain tool activity — map the sentinel phases the Pi brain
                        # surfaces (start/args/result) onto canonical AG-UI tool/step
                        # events so the chat UI can show "what Zoe is doing". Shared
                        # with the contract test via brain_tool_sentinel_events().
                        for _tool_ev in brain_tool_sentinel_events(
                            chunk,
                            assistant_message_id=assistant_message_id,
                            tool_names=_brain_tool_names,
                        ):
                            yield emit(_tool_ev)
                        # Wave A: also surface the data-filled card for UI-domain
                        # tool results (calendar/lists/weather), reusing the proven
                        # {type, data, card} zoe.ui_component render path.
                        async for _card_ev in brain_tool_card_events(
                            chunk,
                            user_id=user_id,
                            tool_names=_brain_tool_names,
                            emitted_domains=_brain_card_domains,
                        ):
                            yield emit(_card_ev)
                        continue
                    full_response += chunk
                    yield recorder.emit(
                        enc,
                        TextMessageChunkEvent(
                            type=EventType.TEXT_MESSAGE_CHUNK,
                            message_id=assistant_message_id,
                            role="assistant",
                            delta=chunk,
                        ),
                    )
                # ── Generative UI (PR-B, flag-gated): if the brain answered with
                # text only (no domain card was emitted this turn) compose a card
                # from the answer via the catalog grammar. Runs AFTER the full text
                # has streamed (never delays tokens) and is bounded by a hard
                # stream budget so a slow/down model server can never hold
                # RUN_FINISHED hostage; any failure = simply no card.
                if full_response.strip():
                    _compose_ev = await maybe_compose_event(
                        message_for_processing,
                        full_response,
                        user_id=user_id,
                        emitted_domains=_brain_card_domains,
                    )
                    if _compose_ev is not None:
                        yield emit(_compose_ev)
                _brain_text = full_response
                # Anticipation (ZOE_ANTICIPATION, default off = None with no I/O): at most ONE
                # "By the way - ..." offer from the member's own calendar, appended to a reply
                # they asked for (never unprompted), plus its Yes/No card below.
                _anticipated = None
                if full_response.strip():
                    try:
                        import anticipation as _anticipation
                        _anticipated = await asyncio.wait_for(
                            _anticipation.pick_for_turn(user_id, session_id), timeout=_anticipation.PICK_BUDGET_S)
                    except Exception as _ant_exc:
                        logger.debug("anticipation offer skipped (non-fatal): %s", type(_ant_exc).__name__)
                    if _anticipated is not None:
                        _ant_delta = "\n\n" + _anticipated.text
                        full_response += _ant_delta
                        yield recorder.emit(
                            enc,
                            TextMessageChunkEvent(
                                type=EventType.TEXT_MESSAGE_CHUNK,
                                message_id=assistant_message_id,
                                role="assistant",
                                delta=_ant_delta,
                            ),
                        )
                response_text = full_response
                yield recorder.emit(
                    enc,
                    TextMessageEndEvent(
                        type=EventType.TEXT_MESSAGE_END,
                        message_id=assistant_message_id,
                    ),
                )
                # Save cards show prior-turn suggestions; current-turn detection runs
                # in the background via _persist_memory_candidates (one-turn lag).
                try:
                    from pending_suggestions import list_active, ui_components_for_suggestions
                    for _scomp in ui_components_for_suggestions(
                        await list_active(user_id, session_id)
                    ):
                        yield emit(CustomEvent(name="zoe.ui_component", value=_scomp))
                except Exception as _psc:
                    logger.debug("pending suggestion cards (non-fatal): %s", _psc)
                if _anticipated is not None:
                    yield emit(CustomEvent(name="zoe.ui_component", value=_anticipation.card(_anticipated)))
                # Memory candidates come from the brain's own words, never Zoe's anticipation line.
                asyncio.ensure_future(_persist_memory_candidates(user_id, session_id, message_for_processing, _brain_text))
                # Persist assistant reply so Zoe Agent has context on the next turn.
                # Awaited (not fire-and-forget) so `persisted_assistant` reflects
                # whether the row actually landed: marking it persisted while the
                # scheduled save could still fail would make the error handler skip
                # the truncated-partial fallback and silently lose the reply.
                if response_text:
                    persisted_assistant = await _save_chat_message(
                        session_id, "assistant", response_text, user_id=user_id, message_id=_claim_mid()
                    )
                    if not persisted_assistant:
                        raise RuntimeError("assistant reply save failed")


        if task_class == "research":
            backend = "zoeAgent"
            pkg = await _build_research_package(
                query=message_for_processing,
                response_text=response_text,
                backend=backend,
                user_id=user_id,
                session_id=session_id,
            )
            yield emit(
                CustomEvent(
                    name="zoe.ui_component",
                    value={"component": "research_evidence", "props": pkg},
                )
            )

        yield emit(
            RunFinishedEvent(type=EventType.RUN_FINISHED, thread_id=session_id, run_id=run_id)
        )
    except Exception as e:
        logger.exception("Error in chat stream: %s", e)
        # P3-A: if the brain streamed tokens before failing, the user already saw
        # them. Don't drop that partial — persist it (flagged truncated) so the
        # next turn's history matches the screen. Skip if the normal save already
        # ran (persisted_assistant) to avoid a duplicate row. CancelledError is a
        # BaseException and never reaches here, so the cancellation path is intact.
        if full_response.strip() and not persisted_assistant:
            try:
                await _save_chat_message(
                    session_id, "assistant", full_response, user_id=user_id, truncated=True, message_id=_claim_mid()
                )
            except Exception:
                logger.debug("partial persist on error failed (non-fatal)", exc_info=True)
        yield emit(
            RunErrorEvent(
                type=EventType.RUN_ERROR,
                message=voice_phrases.say("turn_failed"),
                code="internal_error",
            )
        )
    finally:
        await _persist_ag_ui_run(session_id, run_id, recorder.events)


async def locked_chat_stream(
    message: str,
    session_id: str,
    user: dict,
    **kwargs,
):
    """`chat_stream_generator` under the per-session lock — the ONLY supported entry.

    The lock is not merely a duplicate-response guard. `chat_stream_generator`
    persists the current user row (chat.py:1617) and then, later in the SAME
    generator, loads the window it replays to the brain
    (`ORDER BY created_at DESC LIMIT 12`, reversed). The seam's disclosure seeding
    (`services/zoe-core/extensions/abilities.ts`, `currentTurnIsReplayed`) rests on
    the POSITIONAL consequence of that ordering: the current turn is the last entry
    of the replayed history, so the clock is rolled back by one and the turn is
    counted once instead of twice.

    That invariant holds only if no other turn on the same session can persist a row
    BETWEEN this turn's persist and its load. Two overlapping requests interleaved as
    persist(A) -> persist(B) -> load + reply + persist-assistant(A) -> load(B) leave
    B's replayed window ending on an ASSISTANT row; the roll-back does not fire and
    B's turn is counted twice, so every seeded domain decays a turn early. The lock
    must therefore span the WHOLE generator — from before the persist to after the
    last row it writes — which is why it is acquired here and released in a `finally`
    around full consumption, never around the call site alone.

    On contention the caller gets a `session_busy` RUN_ERROR after
    `_SESSION_LOCK_TIMEOUT_S` instead of a second, interleaved run.
    """
    lock = _get_session_lock(session_id)
    try:
        acquired = await asyncio.wait_for(lock.acquire(), timeout=_SESSION_LOCK_TIMEOUT_S)
    except asyncio.TimeoutError:
        acquired = False
    if not acquired:
        logger.warning("session %s concurrency timeout — rejecting duplicate request", session_id)
        enc = EventEncoder()
        yield enc.encode(
            RunErrorEvent(
                type=EventType.RUN_ERROR,
                message="Another request is already in progress for this session. Please wait.",
                code="session_busy",
            )
        )
        return
    try:
        async for chunk in chat_stream_generator(message, session_id, user, **kwargs):
            yield chunk
    finally:
        lock.release()


async def _safe_load_portrait(user_id: str) -> str:
    """Load portrait for context injection; returns '' on any error or missing table."""
    try:
        from user_portrait import load_portrait  # type: ignore[import]
        return await load_portrait(user_id) or ""
    except Exception:
        return ""


def _resolve_channel(body: dict) -> str:
    """Normalize the optional per-channel tag from a chat request body.

    Phase 1 (additive): a channel may identify itself via an optional `channel`
    field (e.g. "telegram") so `fast_tiers.resolve()` can select its
    CHANNEL_PROFILES entry. Only a KNOWN channel is honored — a missing, blank,
    non-string (the body is raw JSON, so `channel` could be `123`/`true`/an
    object), or unknown/typo'd value resolves to "chat", the historical hardcoded
    default. This keeps web/voice/touch byte-identical to before the field
    existed, never 500s on a malformed field, and ensures an unrecognized channel
    can't silently widen behaviour (an unknown tag yields an empty profile whose
    writes default to allowed — falling back to "chat" keeps writes deferred).
    """
    raw = body.get("channel")
    if not isinstance(raw, str):
        return "chat"
    channel = raw.strip().lower()
    if not channel:
        return "chat"
    try:
        import fast_tiers as _ft

        known = channel in _ft.CHANNEL_PROFILES
    except Exception:
        known = channel == "chat"
    return channel if known else "chat"


@router.post("/")
async def chat(request: Request, user: dict = Depends(resolve_chat_caller), stream: bool = True):
    body = await request.json()
    # The turn's erase epoch, read where typed words enter this process - or the one a messaging bridge carries back from the
    # transcription of a voice note (``erase_token``; any other value only makes the turn's writes refuse). Every erasable write
    # of the turn checks its append against it. In memory only.
    local_text_logs.begin_turn(body.get("erase_token") if isinstance(body, dict) else None)
    message = body.get("message", "")
    user_id = user["user_id"]
    req_panel_id: str | None = body.get("panel_id") or None
    # Optional per-channel tag (Phase 1: additive) — see _resolve_channel.
    req_channel: str = _resolve_channel(body)
    is_voice_mode = request.headers.get("X-Voice-Mode", "").lower() in ("true", "1", "yes")
    voice_max_tokens = int(body.get("max_tokens", 0)) if is_voice_mode else 0

    if not message:
        return {"error": "No message provided"}

    # Anyone AT THE PANEL may use the household list (a fridge list). The verdict rides this request's context so the intent
    # executors can tell a panel guest from an anonymous LAN caller (who still touches no list).
    await panel_principal.mark_if_panel(request, user)
    # Home control (2026-10-18): only a member or the panel drives the house from a chat turn (panel_principal).
    await panel_principal.record_turn_home_control(request, user)

    # An explicit session_id is used as-is. With none (the estate ask-box sends none) the
    # user's last ask_ session within ZOE_STICKY_SESSION_MINUTES continues (never a web_
    # desktop session, never one whose turn is in flight), else a fresh ask_<8hex> —
    # session_continuity (ZOE_STICKY_SESSION, default ON).
    # An accountless caller never inherits a stored conversation by stickiness ("" is a shared identity: always a fresh id);
    # it carries on only by resending its own sitting's id, which _ensure_user_and_chat_session checks.
    session_id = await resolve_session_id(
        body, "" if user.get("chat_accountless") else user_id, channel=req_channel,
        busy=lambda sid: _get_session_lock(sid).locked(),
    )
    traffic_class.refine_for_session(session_id)   # a QA/demo-minted session is not household traffic (only ever demotes)
    session_id = _turn_conversation(await _ensure_user_and_chat_session(session_id, user_id, **_sitting_kw(user)), session_id)

    # an id the client minted ONCE for this message and resends on a retry: a retried reminder create is then the same request
    _client_msg_id = body.get("client_msg_id") if isinstance(body.get("client_msg_id"), str) else None
    if stream:
        # Wrap the generator with a per-session lock so parallel SSE connections
        # for the same session don't interleave long-running agent calls — and so
        # the persist-then-load turn-count invariant holds (see locked_chat_stream).
        return StreamingResponse(
            locked_chat_stream(
                message,
                session_id,
                user,
                req_panel_id=req_panel_id,
                channel=req_channel,
                client_msg_id=_client_msg_id,
                ui_forms=_client_renders_forms(body),
            ),
            media_type="text/event-stream",
            headers={
                "Cache-Control": "no-cache, no-transform",
                "Connection": "keep-alive",
                "X-Accel-Buffering": "no",
            },
        )
    else:
        # Serialise NON-streaming turns per session exactly as locked_chat_stream does for
        # streams (persist-then-load invariant). An id-less request that the resolver pointed at
        # a session whose turn is in flight (its busy probe raced the other request's acquire)
        # takes a fresh ask_ session instead; check-then-acquire below has no await between, so
        # it is atomic on the event loop. An explicit id waits like the stream path, then
        # answers session_busy.
        lock = _get_session_lock(session_id)
        if lock.locked() and session_id != body.get("session_id"):
            session_id = mint_session_id()
            session_id = _turn_conversation(await _ensure_user_and_chat_session(session_id, user_id, **_sitting_kw(user)),
                                            session_id)
            lock = _get_session_lock(session_id)
        try:
            await asyncio.wait_for(lock.acquire(), timeout=_SESSION_LOCK_TIMEOUT_S)
        except asyncio.TimeoutError:
            logger.warning("session %s concurrency timeout - rejecting duplicate non-stream request", session_id)
            return {
                "error": "Another request is already in progress for this session. Please wait.",
                "code": "session_busy",
                "session_id": session_id,
            }
        try:
            approval_token, message_for_processing = _extract_approval_token(message)
            _bind_reminder_turn(user_id, session_id, _client_msg_id)
            _bind_device_turn(user_id, session_id)      # "it" = the device last controlled for this person in THIS chat (#3035)
            # Persist the user turn on the non-stream path as well. The stream
            # path does this inside chat_stream_generator; without this the
            # nightly digest would see an empty chat_messages table for any
            # voice / CLI clients that opt out of SSE.
            if message:
                _mark_turn_at()
                await _save_chat_message(session_id, "user", message, user_id=user_id)
            if approval_token:
                approved = await _resolve_approval(user_id, approval_token)
                if not approved:
                    return {"error": "Invalid approval token", "session_id": session_id}
                message_for_processing = approved.get("request_text") or message_for_processing

            # A new early return above this line must be listed in tests/test_forget_first.py (see the stream path).
            _forgot = await _forget_first(message_for_processing, user_id, session_id, req_channel)
            lc = "" if _forgot is not None else message_for_processing.lower().strip()
            task_class = _turn_task_class(message_for_processing)
            if task_class == "research":
                missing = missing_brief_fields(message_for_processing)
                if missing:
                    followup = _research_followup_prompt(missing)
                    await _save_chat_message(session_id, "assistant", followup, user_id=user_id)
                    return {
                        "response": followup,
                        "session_id": session_id,
                        "ui_components": [
                            {
                                "component": "status",
                                "props": {
                                    "level": "info",
                                    "message": "Research brief incomplete - waiting for constraints.",
                                },
                            }
                        ],
                    }
            if "what can you do right now" in lc or lc in {"/capabilities", "capabilities", "tools"}:
                try:
                    caps_text = __import__("agent_sync").read_capabilities_snapshot(12000)
                except Exception:
                    caps_text = "Zoe's tools include calendar, lists, reminders, notes, memory, music and smart home."
                capabilities_text = "Zoe capabilities:\n\n" + caps_text
                await _save_chat_message(session_id, "assistant", capabilities_text, user_id=user_id)
                return {"response": capabilities_text, "session_id": session_id}

            use_intent_fast_path = _INTENT_FAST_PATH_ENABLED or _forgot is not None
            if task_class == "research":
                # Keep research prompts on the evidence-producing flow.
                use_intent_fast_path = False
            if untrusted_content.untrusted_source_in(message_for_processing):
                use_intent_fast_path = False  # fenced third-party text: the brain only (see the stream path)

            if use_intent_fast_path:
                # Tier-1.5 channel-agnostic fast path (the SAME core voice uses): answer
                # calendar / lists / weather / time / people / memory sub-second instead
                # of paying ~5s for the Pi-hybrid/brain lane below. Threshold-gated inside
                # expert_dispatch, so only confident matches short-circuit; everything else
                # returns None and falls through to the hybrid lane unchanged. Non-fatal.
                # Keep ONLY resolve() inside the try so a fast-path miss/error falls
                # through to the hybrid lane. The success branch is OUTSIDE the try:
                # if persistence raises it must NOT be swallowed (that would re-run the
                # turn on the brain and return a different reply than we injected).
                _fp_res = None
                try:
                    import fast_tiers as _fast_path
                    _fp_res = _forgot or (await _settled_on(message_for_processing, user) if _is_settled_on_question(message_for_processing) and _settled_on_enabled() else None) or await _fast_path.resolve(
                        message_for_processing, user_id, session_id,
                        channel=req_channel,
                    )
                except Exception as _fp_exc:  # never let the fast path break a turn
                    logger.debug("chat fast_path resolve failed (non-fatal): %s", _fp_exc)
                    _fp_res = None
                if _fp_res is not None and getattr(_fp_res, "reply", ""):
                    _fp_reply = _fp_res.reply
                    asyncio.ensure_future(
                        _persist_memory_candidates(
                            user_id, session_id, message_for_processing, _fp_reply,
                            calendar_reask=getattr(_fp_res, "tier", "") == "calendar_reask",
                            forget_claimed=getattr(_fp_res, "forget_claimed", False),
                        )
                    )
                    await _save_chat_message(session_id, "assistant", _fp_reply, user_id=user_id)
                    return {"response": _fp_reply, "session_id": session_id}
                _pi_hybrid = await _run_chat_pi_hybrid_lane(
                    message_for_processing,
                    user_id=user_id,
                    session_id=session_id,
                    context=_CHAT_CONTEXTS.get(session_id),
                    panel_id=req_panel_id,
                )
                if _pi_hybrid.get("accepted"):
                    _pi_cue = _pi_hybrid.get("cue") or {}
                    _pi_decision = _pi_hybrid.get("decision") or {}
                    return {
                        "response": _pi_hybrid.get("response_text") or "",
                        "session_id": session_id,
                        "processing_cue": {
                            "available": bool(_pi_cue.get("available")),
                            "text": _pi_cue.get("text") or "",
                            "event": _pi_cue.get("event"),
                        },
                        "pi_hybrid": {
                            "accepted": True,
                            "reason": _pi_decision.get("reason"),
                            "intent": _pi_decision.get("intent"),
                            "intent_group": _pi_decision.get("intent_group"),
                            "agreement_kind": _pi_decision.get("agreement_kind"),
                            "execution_scope": _pi_decision.get("execution_scope"),
                            "action_form": _pi_hybrid.get("action_form"),
                        },
                    }

            intent = await detect_and_extract_intent(message_for_processing, user_id, session_id=session_id) if use_intent_fast_path else None
            # The router head is the authority over a keyword claim (INTENT_GATE) —
            # Samantha bar S1 was answered here by the "who is <X>" contacts lookup.
            if intent is not None:
                import fast_tiers as _ft_gate
                if not _ft_gate.keyword_intent_allowed(intent.name, message_for_processing, lane="chat"):
                    intent = await climate_veto_exemption(intent, message_for_processing)
            # Save original message before appending voice suffix; run_zoe_agent needs the
            # clean text so _check_fast_response (greetings/acks) still matches correctly.
            _original_message_for_agent = message_for_processing
            # Apply voice mode suffix AFTER intent detection so regex anchors ($) still match.
            if is_voice_mode and message_for_processing:
                try:
                    from routers.voice_tts import _VOICE_SYSTEM_PROMPT_SUFFIX  # type: ignore
                    message_for_processing = message_for_processing + "\n" + _VOICE_SYSTEM_PROMPT_SUFFIX
                except ImportError:
                    pass
            if intent:
                # Fire intent navigation to the touch panel immediately (non-blocking).
                # This is the fix for _broadcast_intent_nav being dead code — it is now called
                # on every non-streaming request that has a panel_id (i.e. voice commands).
                if req_panel_id and intent.name in _INTENT_PANEL_NAV:
                    asyncio.ensure_future(_broadcast_intent_nav(intent, panel_id=req_panel_id))
                result = await execute_intent(intent, user_id)
                if result:
                    asyncio.ensure_future(_persist_memory_candidates(user_id, session_id, message_for_processing, result))
                    await _save_chat_message(session_id, "assistant", result, user_id=user_id)
                    return {"response": result, "session_id": session_id}
            if _WHATSAPP_FLOW_ENABLED and is_whatsapp_connect_request(message_for_processing) \
                and not untrusted_content.untrusted_source_in(message_for_processing):
                message_for_processing = (
                    "Connect WhatsApp integration for user with full guided flow: preflight checks, "
                    "credential/session validation, qr/session setup, webhook test, remediation."
                )

            response_text = ""
            try:
                # The local brain takes the portrait directly; it pulls facts + recall itself
                # through the memory.ts extension's /api/memories/for-prompt packet.
                ns_portrait = await _safe_load_portrait(user_id)
                # Use original (pre-suffix) message for agent so fast-path checks work
                _agent_msg = _original_message_for_agent if is_voice_mode else message_for_processing
                expanded_msg = _agent_msg
                response_text = await _brain_oneshot(
                    expanded_msg, session_id, user_id,
                    portrait=ns_portrait,
                    db_memory_context=None,
                    max_tokens_override=voice_max_tokens,
                    voice_mode=is_voice_mode,
                )
                if response_text.startswith(_ESCALATION_MARKERS):
                    response_text = _NO_HANDOFF_REPLY  # nothing to escalate to (see the stream path)
            except Exception as exc:
                if task_class != "research":
                    raise
                logger.exception("research execution failed; using deterministic fallback: %s", exc)
                response_text = (
                    "I could not complete live browsing just now, so I prepared a deterministic "
                    "research brief with source links and evidence placeholders."
                )
            # Never hand the user a blank turn. Under heavy concurrent load the local
            # brain can occasionally return no text (Pi-RPC subprocess thrash); surface
            # a graceful retry prompt instead of an empty response. Skip for research
            # tasks — those have their own evidence-package flow below and must not feed
            # a retry string into _build_research_package.
            if task_class != "research" and not (response_text or "").strip():
                logger.warning("chat non-stream: empty brain response, using fallback (session=%s)", session_id)
                response_text = voice_phrases.say("brain_empty", session_id)
            clean_text, actions = _extract_ui_actions(response_text)
            resp = {"response": clean_text, "session_id": session_id}
            ui_commands = [a for a in actions if "command" in a]
            ui_components = [a for a in actions if "component" in a]
            if ui_commands:
                resp["ui_commands"] = ui_commands
            if ui_components:
                resp["ui_components"] = ui_components
            if task_class == "research":
                pkg = await _build_research_package(
                    query=message_for_processing,
                    response_text=response_text,
                    backend="zoeAgent",
                    user_id=user_id,
                    session_id=session_id,
                )
                resp.setdefault("ui_components", [])
                resp["ui_components"].append({"component": "research_evidence", "props": pkg})
                if req_panel_id:
                    # Push a touch-optimized report card automatically for research tasks.
                    # get_db_ctx, not `async for db in get_db()`: exiting the generator
                    # early leaks the pooled connection (#953 / the 2026-07-03 pool drain).
                    async with get_db_ctx() as db:
                        try:
                            await enqueue_ui_action(
                                db,
                                user_id=user_id,
                                action_type="panel_show_research_report",
                                payload={"package": pkg, "panel_id": req_panel_id},
                                requested_by="chat",
                                panel_id=req_panel_id,
                                chat_session_id=session_id,
                                idempotency_key=f"{session_id}:research:{uuid.uuid4().hex[:8]}",
                            )
                            await db.commit()
                        except Exception as exc:
                            # Non-fatal: research response should still return in chat
                            # even if panel action delivery fails.
                            logger.warning("research panel push skipped: %s", exc)
            if actions:
                asyncio.ensure_future(_queue_ui_actions_background(actions, user_id, session_id))
            asyncio.ensure_future(_persist_memory_candidates(user_id, session_id, message_for_processing, response_text))
            if response_text:
                await _save_chat_message(session_id, "assistant", response_text, user_id=user_id)
            return resp
        finally:
            lock.release()


# A caller without an account (auth.resolve_chat_caller) owns no listable or readable conversation: the only one it may reach is
# the one its sitting is in right now, and only by carrying on through POST /api/chat/ (_ensure_user_and_chat_session).
_ACCOUNTLESS_REFUSAL = "Sign in to see or change saved conversations"

# Fields a client may put in a saved row's metadata that name WHO spoke. Only the server records that (the conversation's owner),
# so they are dropped from every client-saved row.
_CLIENT_IDENTITY_KEYS = frozenset({
    "user_id", "speaker", "speaker_id", "speaker_verified", "author", "author_id", "author_user_id", "owner", "owner_id",
    "member_id", "wing", "acting_user", "on_behalf_of",
})


def _without_identity(value):
    """``value`` with every :data:`_CLIENT_IDENTITY_KEYS` key removed at ANY depth (dicts inside dicts or lists)."""
    if isinstance(value, dict):
        return {k: _without_identity(v) for k, v in value.items() if str(k).strip().lower() not in _CLIENT_IDENTITY_KEYS}
    if isinstance(value, list):
        return [_without_identity(v) for v in value]
    return value


def _refuse_accountless(user: dict) -> None:
    if user.get("chat_accountless"):
        from fastapi import HTTPException

        raise HTTPException(status_code=403, detail=_ACCOUNTLESS_REFUSAL)


@router.get("/sessions/")
async def list_sessions(user: dict = Depends(resolve_chat_caller)):
    if user.get("chat_accountless"):
        return {"sessions": [], "count": 0}
    user_id = user["user_id"]
    # get_db_ctx, not `async for db in get_db()`: exiting the generator
    # early leaks the pooled connection (#953 / the 2026-07-03 pool drain).
    async with get_db_ctx() as db:
        rows = await db.execute_fetchall(
            """SELECT s.id, s.title, s.created_at, s.updated_at,
                      (SELECT COUNT(*) FROM chat_messages WHERE session_id = s.id) AS message_count
               FROM chat_sessions s WHERE s.user_id = ? ORDER BY s.updated_at DESC LIMIT 50""",
            (user_id,),
        )
        sessions = [dict(r) for r in rows]
        return {"sessions": sessions, "count": len(sessions)}


@router.post("/sessions/")
async def create_session(request: Request, user: dict = Depends(resolve_chat_caller)):
    _refuse_accountless(user)
    body = await request.json()
    session_id = f"web_{uuid.uuid4().hex[:8]}"
    user_id = user["user_id"]
    title = body.get("title", "New Chat")
    async for db in get_db():
        await ensure_user_row(db, user_id)      # chat_sessions.user_id references users(id): a caller's first conversation
        await db.execute(
            "INSERT INTO chat_sessions (id, user_id, title) VALUES (?, ?, ?)",
            (session_id, user_id, title),
        )
        await db.commit()
    return {"session_id": session_id, "title": title, "created_at": "now"}


@router.get("/sessions/{session_id}/messages/")
async def get_session_messages(session_id: str, user: dict = Depends(resolve_chat_caller)):
    _refuse_accountless(user)
    user_id = user["user_id"]
    # get_db_ctx, not `async for db in get_db()`: exiting the generator
    # early leaks the pooled connection (#953 / the 2026-07-03 pool drain).
    async with get_db_ctx() as db:
        owner = await db.execute_fetchall(
            "SELECT id FROM chat_sessions WHERE id = ? AND user_id = ?", (session_id, user_id)
        )
        if not owner:
            return {"messages": [], "count": 0}
        rows = await db.execute_fetchall(
            "SELECT id, role, content, metadata, created_at FROM chat_messages WHERE session_id = ? ORDER BY created_at ASC",
            (session_id,),
        )
        messages = [dict(r) for r in rows]
        return {"messages": messages, "count": len(messages)}


@router.post("/sessions/{session_id}/messages/")
async def save_message(session_id: str, request: Request, user: dict = Depends(resolve_chat_caller)):
    _refuse_accountless(user)
    user_id = user["user_id"]
    body = await request.json()
    msg_id = uuid.uuid4().hex[:12]
    role = body.get("role", "user")
    content = body.get("content", "")
    client_meta = body.get("metadata")
    # The traffic class is the SERVER's (traffic_class.py): every row carries it and a client cannot claim one
    # (a harness-minted session id only ever demotes it). A dict keeps its keys (its own traffic_class overwritten); any other shape is kept under "client".
    if isinstance(client_meta, dict):
        # who wrote the row is the server's to record (the conversation's owner), never the client's
        meta = _without_identity(client_meta)
    elif client_meta in (None, "", [], {}):
        meta = {}
    else:
        meta = {"client": _without_identity(client_meta)}
    meta["traffic_class"] = traffic_class.refine_for_session(session_id)
    metadata = json.dumps(meta)
    from fastapi import HTTPException

    try:   # the one get-or-create-then-verify (a member's refusal keeps main's answer shape)
        session_id = _turn_conversation(await _ensure_user_and_chat_session(session_id, user_id), session_id)
    except HTTPException:
        return {"status": "error", "message": "Session not found"}
    # get_db_ctx, not `async for db in get_db()`: exiting the generator
    # early leaks the pooled connection (#953 / the 2026-07-03 pool drain).
    async with get_db_ctx() as db:
        await db.execute(
            "INSERT INTO chat_messages (id, session_id, role, content, metadata) VALUES (?, ?, ?, ?, ?)",
            (msg_id, _conv.require(session_id), role, content, metadata),
        )

        await _touch_chat_session(db, session_id=session_id, user_id=user_id, content=content)
        await db.commit()
    return {"status": "ok", "id": msg_id}


@router.delete("/sessions/{session_id}")
async def delete_session(session_id: str, user: dict = Depends(resolve_chat_caller)):
    _refuse_accountless(user)
    user_id = user["user_id"]
    # get_db_ctx, not `async for db in get_db()`: exiting the generator
    # early leaks the pooled connection (#953 / the 2026-07-03 pool drain).
    async with get_db_ctx() as db:
        owner = await db.execute_fetchall(
            "SELECT id FROM chat_sessions WHERE id = ? AND user_id = ?", (session_id, user_id)
        )
        if not owner:
            return {"status": "error", "message": "Session not found"}
        await db.execute("DELETE FROM chat_messages WHERE session_id = ?", (session_id,))
        await db.execute("DELETE FROM chat_sessions WHERE id = ? AND user_id = ?", (session_id, user_id))
        await db.commit()
    return {"status": "ok"}


@router.get("/capabilities")
async def chat_capabilities(user: dict = Depends(resolve_chat_caller)):
    try:
        caps_text = __import__("agent_sync").read_capabilities_snapshot()
    except Exception:
        caps_text = ""
    return {"ok": True, "agent": "zoe", "capabilities_markdown": caps_text}


@router.get("/approvals/pending")
async def pending_approvals(limit: int = 20, user: dict = Depends(resolve_chat_caller)):
    if user.get("chat_accountless"):
        return {"items": [], "count": 0}
    user_id = user["user_id"]
    # get_db_ctx, not `async for db in get_db()`: exiting the generator
    # early leaks the pooled connection (#953 / the 2026-07-03 pool drain).
    async with get_db_ctx() as db:
        rows = await db.execute_fetchall(
            """SELECT id, session_id, request_text, risk_level, reason, created_at
               FROM openclaw_approvals
               WHERE user_id = ? AND status = 'pending'
               ORDER BY created_at DESC
               LIMIT ?""",
            (user_id, limit),
        )
        return {"items": [dict(r) for r in rows], "count": len(rows)}


@router.post("/feedback/{interaction_id}")
async def submit_feedback(interaction_id: str, request: Request, feedback_type: str = "thumbs_up", user: dict = Depends(resolve_chat_caller)):
    user_id = user["user_id"]
    body = {}
    try:
        body = await request.json()
    except Exception:
        pass
    corrected = body.get("corrected_response")
    # ONE writer of chat_feedback, shared with the spoken/typed "that was wrong" / "good answer" tier (conversation_feedback).
    from conversation_feedback import record_feedback

    await record_feedback(user_id, interaction_id, feedback_type, corrected)
    logger.info(f"Feedback {feedback_type} from {user_id} on {interaction_id}")
    if feedback_type in ("thumbs_down", "correction"):
        # failure capture (ZOE_STRUGGLE_OUTCOMES, default off = returns at once): queued for the struggle detector's worker, which marks
        # the rated turn's outcome row failed (a put_nowait; never raises)
        import struggle_detector

        struggle_detector.observe_feedback(user_id, interaction_id, feedback_type)
    messages = {
        "thumbs_up": "Thanks — glad that helped.",
        "thumbs_down": "Thanks — we'll use that to improve.",
        "correction": "Thanks — noted for learning.",
    }
    return {
        "status": "ok",
        "feedback_type": feedback_type,
        "message": messages.get(feedback_type, "Feedback saved."),
    }


# ── Background task results (read side only; there is no executor) ───────────

@router.get("/tasks/pending")
async def get_pending_tasks(user: dict = Depends(resolve_chat_caller)):
    """Return completed background tasks not yet shown to the user."""
    if user.get("chat_accountless"):
        return {"tasks": [], "user_name": ""}
    from background_runner import get_pending_tasks as _get
    user_id = user["user_id"]
    # Inject display name from user dict for personalised "Hey Jason!" message
    user_name = user.get("username") or user.get("display_name") or ""
    tasks = await _get(user_id)
    return {"tasks": tasks, "user_name": user_name}
