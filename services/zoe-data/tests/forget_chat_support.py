"""The typed forget as CHAT runs it, for forget tests (#3156).

``routers/chat`` saves the user's message BEFORE the intent runs, and the save notes it in ``turn_forget`` - the forget request
included. A harness that calls the detector and the executor alone never has the request among the member's recent turns, and so
could not see a forget match its own request."""
from __future__ import annotations

import asyncio

import intent_router
import turn_forget


async def chat_forgets(text: str, user: str) -> str:
    """Note ``text`` as the member's turn (what ``_save_chat_message`` does), then detect and execute it. A forget only."""
    turn_forget.note_user_turn(user, text)
    intent = intent_router.detect_intent(text, log_miss=False, user_id=user)
    assert intent is not None and intent.name == "memory_forget_entity", intent
    return await intent_router.execute_intent(intent, user)


def chat_says(text: str, user: str) -> str:
    """``chat_forgets``, for a test with no event loop of its own."""
    return asyncio.run(chat_forgets(text, user))
