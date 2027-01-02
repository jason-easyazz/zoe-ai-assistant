"""Saving an open panel form (calendar event / shopping list), for the Done button and for a spoken "save it".

Two rules, one place (``routers/ui_actions.confirm_action_form`` and the form branch of ``routers/voice_tts.voice_command``):

* **Never "saved" when nothing was.** ``save`` answers ``(ok, words)``. The executors answer None when a write fails
  (an unreadable date, the store down); that, or an exception, is ``ok=False`` with words that say so, and the caller
  keeps the form open. ``words`` are always the executor's own: an executor may also answer with a refusal or a question.
* **Only the person a form was made for saves it** (#3148; ``ZOE_FORM_OWNER_ONLY``, default off, read by each CALLER: off =
  ``refusal`` is never called). A household can let a role save other people's forms: the ``ui_actions`` /
  ``save_others_form`` cell of the role capability matrix (admin, ``PUT /api/system/capability-matrix/{role}``), false for
  every role by default. The saved item then belongs to whoever pressed Done.
"""
from __future__ import annotations

import logging
from dataclasses import dataclass
from typing import Any, Mapping, Optional

from panel_form_state import get_active_form

logger = logging.getLogger(__name__)

NOT_YOURS = "Only the person who asked can save this"
NOT_YOURS_SPOKEN = "Only the person who asked can save this, so I've left it open for them."
UNKNOWN_VOICE_SPOKEN = "I didn't recognise that voice, so I haven't saved it. If it's yours, tap the button on the screen."


@dataclass
class _FormIntent:
    name: str
    slots: dict


async def save(panel_type: str, data: Mapping[str, Any], user_id: str) -> tuple[bool, str]:
    """Write the form for ``user_id``: ``(True, what the executor said)``, or ``(False, what could not be saved)``. Never raises."""
    if panel_type == "calendar_event":
        said = await _run(_FormIntent("calendar_create", dict(data)), user_id)
        return (True, said) if said else (False, "I couldn't save that event. Please check the date and try again.")
    if panel_type == "shopping_list":
        # new_item: the panel was prefilled with the list as it stands, so only that item is new
        items = [data["new_item"]] if data.get("new_item") else (data.get("items") or [data.get("item")])
        items = [text for text in (str(i or "").strip() for i in items) if text]
        if not items:
            return True, "There was nothing to add, so the list hasn't changed."
        name = data.get("list_name") or "shopping"
        said, failed = [], []
        for item in items:
            line = await _run(_FormIntent("list_add", {"item": item, "list_name": name, "list_type": name}), user_id)
            said.append(line) if line else failed.append(item)
        if failed:
            said.append(f"I couldn't add {', '.join(failed)} just now. Please try again.")
        return not failed, "; ".join(said)
    return False, "I can't save this kind of form, so nothing was saved."


async def _run(intent: _FormIntent, user_id: str) -> Optional[str]:
    try:
        from intent_router import execute_intent

        return await execute_intent(intent, user_id)
    except Exception as exc:  # noqa: BLE001 - a failed write is said as one, never as saved
        logger.warning("panel form %s failed: %s", intent.name, type(exc).__name__)   # class only: an error can quote the item
        return None


async def refusal(panel_id: Optional[str], user: Mapping[str, Any], *, db=None) -> bool:
    """Must this save be refused because the live form was made for another member?

    No live form (expired, restarted), one with no owner, or a guest's: not refused here (``confirm_is_misattributed`` keeps its
    own guest rule). A nobody is refused whatever the setting says; an unreadable setting is the default (refused)."""
    from panel_item_card import _is_guest

    owner = str(((get_active_form(panel_id) if panel_id else None) or {}).get("owner_user_id") or "").strip()
    caller = str((user or {}).get("user_id") or "").strip()
    if _is_guest(owner) or caller == owner:
        return False
    if _is_guest(caller):
        return True
    try:
        from guest_policy import get_matrix_for_role, role_from_user

        role = role_from_user(user)
        if db is not None:
            matrix = await get_matrix_for_role(db, role)
        else:
            from db_pool import get_db_ctx      # a spoken turn outlives its request's connection

            async with get_db_ctx() as conn:
                matrix = await get_matrix_for_role(conn, role)
        return matrix["features"]["ui_actions"]["save_others_form"] is not True
    except Exception as exc:  # noqa: BLE001
        logger.warning("panel form setting unreadable (%s): the default stands", type(exc).__name__)
        return True


async def spoken_refusal(panel_id: str, user_id: str, *, unknown_voice: bool) -> Optional[str]:
    """The sentence that refuses a spoken save, or None. ``unknown_voice``: the speaker gate REJECTED this voice, so a member
    who is signed in at the panel is not taken to be the one speaking."""
    speaker = {"user_id": "guest", "role": "guest"} if unknown_voice else {"user_id": user_id, "role": "user"}
    if not await refusal(panel_id, speaker):
        return None
    return UNKNOWN_VOICE_SPOKEN if unknown_voice else NOT_YOURS_SPOKEN
