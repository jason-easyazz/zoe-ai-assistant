"""The panel's "Check Zoe" page (flag-dark ``ZOE_CHECK_PAGE``; mounted via ``register(app)``, off = route ABSENT, 404).

  GET /api/check-zoe      {"sections": [...], "checks": [{id, section, state, sentence, fix}, ...], "attention": n}

Read-only. The checks and their fixed sentences live in ``../check_zoe.py``; a check that hangs or fails is reported as "I couldn't
check this" and never fails the page. WHO: an admin PERSON (``auth.is_admin_role`` on a real member session, never a device token
or panel principal bound to one) or THE PANEL itself in its strict registered form (``panel_principal.member_or_panel`` for a
non-member: the device token, the kiosk credential or a registered panel address, never over the public tunnel). Anyone else 403.
The payload holds states and fixed sentences only, so the panel showing it to whoever stands in front of it shows nothing private.
"""
from __future__ import annotations

import logging

from fastapi import APIRouter, Depends, FastAPI, HTTPException, Request

import check_zoe
from auth import get_current_user, is_admin_role

logger = logging.getLogger(__name__)
router = APIRouter(prefix="/api/check-zoe", tags=["check-zoe"])


async def require_admin_or_panel(request: Request, user: dict = Depends(get_current_user)) -> dict:
    import panel_principal as pp

    u = user or {}
    if pp.is_member(u):
        if is_admin_role(u.get("role")) and "device_token_role" not in u and not u.get("panel_id"):
            return user
    elif await pp.member_or_panel(request, u):
        return user
    raise HTTPException(status_code=403, detail="admin_or_panel")


@router.get("")
async def get_check_zoe(_caller: dict = Depends(require_admin_or_panel)) -> dict:
    return await check_zoe.run_checks()


def register(app: FastAPI) -> bool:
    """Mount iff ``ZOE_CHECK_PAGE`` is on. Off = the route is ABSENT (404), so the panel shows no menu entry."""
    if not check_zoe.enabled():
        return False
    app.include_router(router)
    logger.info("Check Zoe router registered (ZOE_CHECK_PAGE on)")
    return True
