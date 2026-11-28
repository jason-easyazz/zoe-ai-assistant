"""The ONE sender of commands to Home Assistant: every member-driven change to a light, switch, scene, cover, lock, climate
or media player in the house leaves zoe-data through ``send``.

Nothing about the house is stored in Zoe. A command is a POST to the Home Assistant bridge (``ZOE_HA_BRIDGE_URL``): the device
command path with ``{"entity_id", "action", "data"}``, or the scene path with ``{"scene_id"}``. Four entry points send one: the
spoken / Skybridge resolver (``smart_home_service``), the panel's control route (``routers/ha_control``), the brain's
``ha_control`` tool (``zoe_agent``) and music played through a house media player (``intent_router``). Each keeps its own
checks, its own timeout and its own handling of a failure: this function only sends, exactly as each of them sent it.

READS of the house (entity lists, states) are not commands and do not come through here.

The Zoe OS home door (``ZOE_OS_HOME=kernel``; ``action_doors``) sits here: the one place a command leaves. Flag off: a flag read.
"""
from __future__ import annotations

import asyncio
from typing import Any, Optional

import httpx

#: the bridge's two command paths (closed: ``send`` takes nothing else)
DEVICE, SCENE = "/devices/control", "/scenes/activate"
PATHS = (DEVICE, SCENE)


_ASK_HERE = object()      # ``send(asked=...)`` not given: this send asks for itself


def quiet(body: dict) -> bool:
    """Is this device command QUIET (``action_doors.HOME_QUIET``: turning a light or a media player off)? A spoken command for
    several devices sends these FIRST, before any other device is asked about: the kernel can neither delay nor refuse them.
    Only called with the door on."""
    import action_doors

    return action_doors.home_verb(DEVICE, body)[0] in action_doors.HOME_QUIET


async def ask_all(bodies) -> list:
    """Ask the home door about EVERY device command (its body) of one spoken command before any of them is sent (a command
    that names several devices; its QUIET commands are not among them, they have already gone): one refusal raises it and
    nothing of these is sent, and the asks already allowed are closed ``failed``. Each answer is then handed to that
    command's ``send(asked=...)``. Only called with the door on."""
    import action_doors

    asked: list = []
    try:
        for body in bodies:
            verb, entity = action_doors.home_verb(DEVICE, body)
            asked.append(await action_doors.before("home", verb, entity, quiet=verb in action_doors.HOME_QUIET,
                                                   secure=action_doors.home_secure(verb), refused=action_doors.HomeRefused))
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


async def send(base_url: str, path: str, body: dict, *, timeout: Any = None, client: Optional[Any] = None, asked: Any = _ASK_HERE):
    """POST one command to the bridge and hand back the ``httpx`` response. Raises what ``httpx`` raises (a caller that must
    never raise catches it, as it always did). ``client``: the caller's own open client (music through the house keeps one).
    ``asked``: this command's answer from ``ask_all`` (it is not asked again)."""
    if path not in PATHS:
        raise ValueError("not a Home Assistant command path")
    import os_shadow

    if not os_shadow.area_on("home"):      # the door off (the default): the flag read, then main's send exactly; nothing classified
        if client is not None:
            return await client.post(f"{base_url}{path}", json=body)
        async with httpx.AsyncClient(timeout=timeout) as c:
            return await c.post(f"{base_url}{path}", json=body)
    import action_doors

    if asked is _ASK_HERE:
        verb, entity = action_doors.home_verb(path, body)
        asked = await action_doors.before("home", verb, entity, quiet=verb in action_doors.HOME_QUIET,
                                          secure=action_doors.home_secure(verb), refused=action_doors.HomeRefused)
    try:
        if client is not None:
            r = await client.post(f"{base_url}{path}", json=body)
        else:
            async with httpx.AsyncClient(timeout=timeout) as c:
                r = await c.post(f"{base_url}{path}", json=body)
    except BaseException as exc:
        # A send that timed out after the request left, or was cancelled mid-flight, MAY have landed: it is not reported
        # ``failed``. The ask stays open and the kernel closes it ``uncertain`` (its word for "never told", at its next start).
        if not isinstance(exc, (httpx.ReadTimeout, httpx.WriteTimeout, asyncio.CancelledError)):
            action_doors.after(asked, False)
        raise
    action_doors.after(asked, getattr(r, "status_code", 500) < 400)
    return r
