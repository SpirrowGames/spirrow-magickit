"""Confinement of the sweeper credential to the system-alert self-close.

Design spirrow-magickit T-system-alert-self-close-carve-out v0.3 step 2, as
amended by v0.4 (msg-3328, Obj-2-1 / Obj-2-2) and v0.5 (msg-3330, Obj-3-1).

A principal listed in ``system_alert_self_close.confined_principals`` is
confined in two stages, the same shape as the relay credential's M-4
confinement (``magickit.mcp.tools.chatroom_relay``):

1. Here, on every tool call, resource read and prompt fetch: the confined
   principal may call ``chatroom_close_thread`` and nothing else. Pinned
   through the production auth provider and a real HTTP request by
   tests/unit/test_confined_principal_auth_integration.py::test_confined_credential_reaches_close_only.
2. Inside ``chatroom_close_thread``: only a close the self-close carve-out
   admitted goes through; every other close by this principal is refused
   (``chatroom._confined_close_refusal``). Pinned by
   tests/unit/test_confined_principal.py::test_a_confined_caller_cannot_take_an_ordinary_close.

The confinement reads only ``confined_principals``. It does not depend on
``enabled`` or on ``principals``, so disabling the carve-out or dropping a
binding never turns the credential back into an ordinary one. Pinned by
tests/unit/test_confined_principal_auth_integration.py::test_confinement_holds_with_the_carve_out_disabled.

Not covered, the same as the relay confinement: ``tools/list``,
``resources/list``, ``prompts/list``, ``ping``, notifications,
``logging/setLevel`` and ``completion/complete``. The three listings are
returned unfiltered, so a confined caller can read every tool's name,
description and input schema, every resource's URI, name, description and
MIME type, and every prompt's name, description and argument definitions.
They carry no data from Conclair or Prismind. The OAuth principal
allowlist still gates the eight ``on_request`` methods in front of this
(``magickit.mcp.principal_allowlist``).

Registered by ``create_mcp_server()`` on the OAuth instance only. On the
tailnet instance there is never a verified principal, so nothing could
match it there.
"""

from __future__ import annotations

from typing import Any

from fastmcp.exceptions import ToolError
from fastmcp.server.middleware import Middleware, MiddlewareContext

from magickit.config import Settings
from magickit.utils.logging import get_logger

logger = get_logger(__name__)

#: The one tool a confined principal may call.
CONFINED_TOOL_NAME = "chatroom_close_thread"


def current_principal() -> str | None:
    """The verified principal of the current request (indirection for tests)."""
    from magickit.mcp.tools.chatroom_relay import current_principal as _cp

    return _cp()


def is_confined(principal: str | None, confined: frozenset[str] | list[str]) -> bool:
    """Whether ``principal`` is a confined one. No principal never is."""
    return principal is not None and principal in confined


def caller_is_confined(settings: Settings | None, principal: str | None) -> bool:
    """Whether ``principal`` is confined under ``settings``, read live.

    The one representation both stages use: the middleware below and
    ``chatroom._caller_is_confined`` both call this on the settings object
    they hold, so an in-process change of ``confined_principals`` reaches
    both stages at once. Pinned by
    tests/unit/test_confined_principal.py::test_both_stages_read_the_same_live_setting.
    """
    if settings is None:
        return False
    return is_confined(principal, settings.system_alert_self_close_confined_principals)


def confined_scope_refusal(
    *, tool_name: str, principal: str | None, confined: frozenset[str] | list[str]
) -> str | None:
    """Why this tool call is refused, or None to let it through.

    Pinned by tests/unit/test_confined_principal.py::test_scope_refusal.
    """
    if is_confined(principal, confined) and tool_name != CONFINED_TOOL_NAME:
        return f"the confined credential may only call {CONFINED_TOOL_NAME}"
    return None


class ConfinedCredentialScopeMiddleware(Middleware):
    """Enforces ``confined_scope_refusal`` on tools, resources and prompts."""

    def __init__(self, settings: Settings) -> None:
        self._settings = settings

    def _is_confined(self) -> bool:
        return caller_is_confined(self._settings, current_principal())

    async def on_call_tool(self, context: MiddlewareContext, call_next):  # type: ignore[override]
        # Membership is decided by caller_is_confined, the same function the
        # close-side stage uses; confined_scope_refusal only adds the tool name.
        reason = (
            confined_scope_refusal(
                tool_name=context.message.name,
                principal=current_principal(),
                confined=self._settings.system_alert_self_close_confined_principals,
            )
            if self._is_confined()
            else None
        )
        if reason is not None:
            logger.warning("confined credential scope refused", tool=context.message.name)
            raise ToolError(reason)
        return await call_next(context)

    async def on_read_resource(self, context: MiddlewareContext, call_next):  # type: ignore[override]
        if self._is_confined():
            raise ToolError("the confined credential may not read resources")
        return await call_next(context)

    async def on_get_prompt(self, context: MiddlewareContext, call_next):  # type: ignore[override]
        if self._is_confined():
            raise ToolError("the confined credential may not fetch prompts")
        return await call_next(context)


def install(mcp: Any, settings: Settings) -> None:
    """Add the middleware. OAuth instance only."""
    mcp.add_middleware(ConfinedCredentialScopeMiddleware(settings))
