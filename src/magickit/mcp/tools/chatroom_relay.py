"""``chatroom_relay_post`` and the M-4 credential-scope middleware.

T-chatroom-relay-authenticated-post (design v3, msg-2276), changed by
T-chatroom-relay-post-project-qualified-target (design v1, Bohr; ruling
msg-365 via msg-4059): the tool is registered on both instances (OAuth and
tailnet) and no longer requires the relay credential; the M-4 middleware,
which confines the relay credential to its tools, stays on the
authenticated instance only. On the tailnet instance the caller is
unauthenticated and ``authenticated_principal`` is omitted.

Reader and fallback surface (OBL-CHATROOM-PRODUCER-READER-SURFACE): the
relayed report's reader is whoever acts next on the *target* thread. This
tool posts only through Conclair's relay route, which refuses a terminal
origin and answers every refusal (including a resolved target, should
Conclair refuse it) as an error envelope returned to the caller -- the
mindwire daemon -- which is the fallback surface (3): fail loudly to the
caller. Nothing here retries into another thread.
"""

from __future__ import annotations

from typing import Any

from fastmcp import FastMCP
from fastmcp.exceptions import ToolError
from fastmcp.server.dependencies import get_access_token
from fastmcp.server.middleware import Middleware, MiddlewareContext

from magickit.adapters.chatroom import ChatroomAdapter, PrincipalSurfaceUnavailable
from magickit.config import Settings
from magickit.core.chatroom_relay import (
    RELAY_TOOL_NAME,
    check_relay_request,
    check_relay_response,
    principal_from_access_token,
    relay_error,
)
from magickit.identity_claim.tools import RELAY_CLAIM_TOOLS
from magickit.utils.logging import get_logger

logger = get_logger(__name__)


def current_principal() -> str | None:
    """The verified principal of the current MCP request, or None.

    Read only from the verified access token; there is no argument path.
    """
    try:
        token = get_access_token()
    except Exception:  # no request context
        return None
    return principal_from_access_token(token)


def relay_scope_refusal(
    *, tool_name: str, principal: str | None, relay_principal: str
) -> str | None:
    """M-4: why this call is refused, or None to let it through.

    - The relay principal may call ``chatroom_relay_post`` and the claim
      tools in :data:`magickit.identity_claim.tools.RELAY_CLAIM_TOOLS`
      (T48 stage 2; ruling A msg-3744), and nothing else -- not
      ``identity_claim_list`` (github dispatch included: every tool goes
      through here).
    - Any other caller (including no principal) is not refused here; since
      msg-365 that includes ``chatroom_relay_post``.

    Pinned by tests/unit/test_chatroom_relay.py::test_scope_relay_principal_confined
    and ::test_scope_relay_tool_open_to_others, and for the claim tools by
    ::test_scope_relay_principal_may_call_claim_tools.
    """
    is_relay = bool(relay_principal) and principal == relay_principal
    if is_relay and tool_name != RELAY_TOOL_NAME and tool_name not in RELAY_CLAIM_TOOLS:
        return (f"the relay credential may only call {RELAY_TOOL_NAME} and "
                + ", ".join(sorted(RELAY_CLAIM_TOOLS)))
    return None


class RelayCredentialScopeMiddleware(Middleware):
    """Enforces ``relay_scope_refusal`` on every tool call (M-4).

    Resource reads and prompt fetches are refused to the relay principal too:
    its credential is for one tool, not for the rest of the server.

    Pinned through the production auth provider and a real HTTP request by
    tests/unit/test_chatroom_relay_auth_integration.py::test_relay_credential_reaches_relay_tool_only
    and ::test_ordinary_credential_keeps_everything_but_relay, and in isolation
    by tests/unit/test_chatroom_relay.py::test_middleware_enforces_scope.
    """

    def __init__(self, settings: Settings) -> None:
        self._relay_principal = settings.chatroom_relay_principal

    def _is_relay(self) -> bool:
        return bool(self._relay_principal) and current_principal() == self._relay_principal

    async def on_call_tool(self, context: MiddlewareContext, call_next):  # type: ignore[override]
        reason = relay_scope_refusal(
            tool_name=context.message.name,
            principal=current_principal(),
            relay_principal=self._relay_principal,
        )
        if reason is not None:
            logger.warning("relay credential scope refused", tool=context.message.name)
            raise ToolError(reason)
        return await call_next(context)

    async def on_read_resource(self, context: MiddlewareContext, call_next):  # type: ignore[override]
        if self._is_relay():
            raise ToolError("the relay credential may not read resources")
        return await call_next(context)

    async def on_get_prompt(self, context: MiddlewareContext, call_next):  # type: ignore[override]
        if self._is_relay():
            raise ToolError("the relay credential may not fetch prompts")
        return await call_next(context)


async def relay_post(
    settings: Settings,
    *,
    principal: str | None,
    origin_project: str,
    origin_thread: str,
    head_msg_id: str,
    persona: str,
    target: str,
    content: str,
    adapter: ChatroomAdapter | None = None,
) -> dict[str, Any]:
    """The tool body, separated from FastMCP for testing.

    ``principal`` is the verified principal or None (unauthenticated,
    e.g. the tailnet instance); None is sent as an absent
    ``authenticated_principal``. Pinned by
    tests/unit/test_chatroom_relay.py::test_relay_tool_unauthenticated_omits_principal.
    """
    refusal = check_relay_request(
        origin_project=origin_project,
        origin_thread=origin_thread,
        head_msg_id=head_msg_id,
        persona=persona,
        target=target,
        content=content,
    )
    if refusal is not None:
        return refusal
    own = adapter is None
    if adapter is None:
        adapter = ChatroomAdapter(
            base_url=settings.conclair_url,
            timeout=settings.conclair_timeout,
            principal_socket=settings.conclair_principal_socket or None,
        )
    try:
        out = await adapter.relay_post(
            origin_project=origin_project,
            origin_thread=origin_thread,
            head_msg_id=head_msg_id,
            persona=persona,
            target=target,
            content=content,
            authenticated_principal=principal,
        )
    except PrincipalSurfaceUnavailable as e:
        return relay_error("RelayPrincipalSurfaceUnavailable", str(e))
    finally:
        if own:
            await adapter.close()
    malformed = check_relay_response(out)
    return malformed if malformed is not None else out


def register_scope_middleware(mcp: FastMCP, settings: Settings) -> None:
    """Register the M-4 middleware. Call only on the authenticated instance."""
    mcp.add_middleware(RelayCredentialScopeMiddleware(settings))


def register_tools(mcp: FastMCP, settings: Settings) -> None:
    """Register ``chatroom_relay_post`` (both instances, since msg-365).

    Pinned by tests/unit/test_chatroom_relay_auth_integration.py::test_relay_credential_reaches_relay_tool_only
    and ::test_tailnet_instance_has_relay_tool_without_middleware.
    """

    @mcp.tool(name=RELAY_TOOL_NAME)
    async def chatroom_relay_post(
        origin_project: str,
        origin_thread: str,
        head_msg_id: str,
        persona: str,
        target: str,
        content: str,
    ) -> dict[str, Any]:
        """Relay a report from the origin thread into a thread it references.

        Used by the mindwire daemon. Conclair checks that the origin is not
        terminal, that ``head_msg_id`` is the origin's last non-relay message
        whose ``next_participant`` is ``persona``, that ``target`` (a thread
        id in the origin project, or ``<project>/<thread-id>``) was
        referenced by an authorized non-relay message, and that this
        (origin, head, target) was not relayed before. The message is posted as ``report``
        authored by ``persona`` with a server-built header.
        """
        return await relay_post(
            settings,
            principal=current_principal(),
            origin_project=origin_project,
            origin_thread=origin_thread,
            head_msg_id=head_msg_id,
            persona=persona,
            target=target,
            content=content,
        )
