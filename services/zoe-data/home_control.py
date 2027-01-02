"""The ONE sender of commands to Home Assistant: every member-driven change to a light, switch, scene, cover, lock, climate
or media player in the house leaves zoe-data through ``send``.

Nothing about the house is stored in Zoe. A command is a POST to the Home Assistant bridge (``ZOE_HA_BRIDGE_URL``): the device
command path with ``{"entity_id", "action", "data"}``, or the scene path with ``{"scene_id"}``. Four entry points send one: the
spoken / Skybridge resolver (``smart_home_service``), the panel's control route (``routers/ha_control``), the brain's
``ha_control`` tool (``zoe_agent``) and music played through a house media player (``intent_router``). Each keeps its own
timeout and its own handling of a failure.

WHO MAY SEND WHAT IS DECIDED HERE, so no sender can skip it. Before anything else, on whatever any flag says, ``send`` asks the
adults-only check (``home_opening.refused``: unlocking and opening, a command that names no target, a (domain, service) pair
that is not listed, a scene or script that opens something or cannot be read) and raises ``home_opening.Refused`` when it says
no: nothing is sent. Each sender says who its caller is (``user`` / ``request``; default: the caller of this turn) and which
lane it is (``via``, for the log), and answers that refusal in its own words.

READS of the house (entity lists, states) are not commands and do not come through here.

The Zoe OS home door (``ZOE_OS_HOME=kernel``; ``action_doors``) sits here too, AFTER that check: the kernel decides by the
household's two levels, and both must agree before anything is sent. Flag off: a flag read.
"""
from __future__ import annotations

import asyncio
from typing import Any, Optional

import httpx

from typed_env import flag

#: the bridge's two command paths (closed: ``send`` takes nothing else)
DEVICE, SCENE = "/devices/control", "/scenes/activate"
PATHS = (DEVICE, SCENE)


def command_of(path: str, body: dict) -> tuple:
    """``(entity id, service, data)`` of a bridge command, as the adults-only check and the door read it: the scene path runs
    its scene."""
    if path == SCENE:
        return body.get("scene_id"), "turn_on", None
    return body.get("entity_id"), body.get("action"), body.get("data")


_ASK_HERE = object()      # ``send(asked=...)`` not given: this send asks for itself


async def quiet(body: dict) -> bool:
    """Is this device command QUIET (``action_doors.home_quiet``: turning off a light or a media player that a restricted
    person may turn off)? A spoken command for several devices sends these FIRST, before any other device is asked about: the
    kernel can neither delay nor refuse them. Only called with the door on."""
    import action_doors

    verb, target = await action_doors.home_command(DEVICE, body)
    return action_doors.home_quiet(verb, target)


async def ask_all(bodies, *, user: Any = "turn", request: Any = None, via: str = "") -> list:
    """Ask about EVERY device command (its body) of one spoken command before any of them is sent (a command that names
    several devices). First the adults-only check for each (``home_opening.Refused``), then, with the door on, the kernel for
    each: one refusal raises it and nothing is sent, and the asks already allowed are closed ``failed``. Each answer is then
    handed to that command's ``send(asked=...)``. Flag off: no kernel call, each answer is None."""
    import home_opening
    import os_shadow

    bodies = list(bodies)
    for body in bodies:
        entity_id, action, data = command_of(DEVICE, body)
        if await home_opening.refused(entity_id, action, data, user=user, request=request, via=via):
            raise home_opening.Refused()
    if not os_shadow.area_on("home"):
        return [None for _ in bodies]
    import action_doors

    asked: list = []
    try:
        for body in bodies:
            asked.append(await action_doors.before_home(DEVICE, body, user=user, request=request))
    except BaseException:
        unsent(asked)
        raise
    return asked


def unsent(asked) -> None:
    """Asks made ahead (``ask_all``) whose command was never sent: closed ``failed``. Nothing to close (the door off: no ask was
    ever made, or each was handed to its send): returns at once and touches nothing of the door, not even its import."""
    pending = [one for one in asked if one is not None]
    if not pending:
        return
    import action_doors

    for one in pending:
        action_doors.after(one, False)


async def send(base_url: str, path: str, body: dict, *, timeout: Any = None, client: Optional[Any] = None,
               user: Any = "turn", request: Any = None, via: str = "", asked: Any = _ASK_HERE):
    """POST one command to the bridge and hand back the ``httpx`` response. Raises ``home_opening.Refused`` (adults only: nothing
    sent), ``kernel_door.Refused`` (the kernel's door, when on: nothing sent) and what ``httpx`` raises (a caller that must
    never raise catches it, as it always did). ``client``: the caller's own open client (music through the house keeps one).
    ``asked``: this command's answer from ``ask_all`` (the kernel is not asked again; the adults-only check still runs)."""
    if path not in PATHS:
        raise ValueError("not a Home Assistant command path")
    import home_opening

    entity_id, action, data = command_of(path, body)
    if await home_opening.refused(entity_id, action, data, user=user, request=request, via=via):
        if asked is not _ASK_HERE:
            unsent([asked])
        raise home_opening.Refused()
    import os_shadow

    if not os_shadow.area_on("home"):      # the door off (the default): the flag read, then main's send exactly; nothing classified
        if flag("ZOE_HOME_KEEP_TRYING"):      # LAST before the post: it replaces a command waiting for this device, or is that command
            import home_keep_trying

            home_keep_trying.sending(entity_id)
        if client is not None:
            return await client.post(f"{base_url}{path}", json=body)
        async with httpx.AsyncClient(timeout=timeout) as c:
            return await c.post(f"{base_url}{path}", json=body)
    import action_doors

    if asked is _ASK_HERE:
        asked = await action_doors.before_home(path, body, user=user, request=request)
    try:
        if flag("ZOE_HOME_KEEP_TRYING"):      # as above; what it raises (out of time) closes the ask ``failed``
            import home_keep_trying

            home_keep_trying.sending(entity_id)
        if client is not None:
            r = await client.post(f"{base_url}{path}", json=body)
        else:
            async with httpx.AsyncClient(timeout=timeout) as c:
                r = await c.post(f"{base_url}{path}", json=body)
    except BaseException as exc:
        # A send that timed out after the request left, or was cancelled mid-flight, MAY have landed: it is not reported
        # ``failed``. The ask stays open and the kernel closes it ``uncertain`` (its word for "never told", at its next start).
        if not (action_doors.may_have_landed(exc) or isinstance(exc, asyncio.CancelledError)):
            action_doors.after(asked, False)
        raise
    action_doors.after(asked, getattr(r, "status_code", 500) < 400)
    return r
