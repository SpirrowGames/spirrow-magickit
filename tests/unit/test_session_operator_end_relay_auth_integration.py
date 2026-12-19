"""Stage 1 operator_end relay through the real OAuth request context.

Same harness as tests/unit/test_chatroom_relay_auth_integration.py (#161): the
production server with OAuth on, a real Bearer token through FastMCP's auth
stack, only Google faked. The production server registers no operator_end
tool (stage 1); this test adds a test-only probe tool that calls the internal
``relay_operator_end`` with its default ``principal_source``, so the principal
in the UDS body is the one ``current_principal()`` reads from the request.
"""

from __future__ import annotations

import json
from typing import Any

import httpx

from magickit.adapters.chatroom import ChatroomAdapter
from magickit.core.session_operator_end import relay_operator_end
from tests.unit.test_chatroom_relay_auth_integration import (  # noqa: F401
    HUMAN_EMAIL,
    RELAY,
    _client,
    _mint,
    _serving,
    authed_mcp,
)

UUID = "11111111-2222-3333-4444-555555555555"
_FORBIDDEN_NAMES = {"session_operator_end", "relay_operator_end", "operator_end"}


async def test_oauth_instance_registers_no_operator_end_tool(authed_mcp: Any) -> None:  # noqa: F811
    async with _serving(authed_mcp) as app:
        token = await _mint(authed_mcp.auth, "g-human")
        async with _client(app, token) as c:
            names = {t.name for t in await c.list_tools()}
    assert "whoami" in names  # the listing is real
    assert not names & _FORBIDDEN_NAMES


async def test_google_principal_from_request_reaches_uds_body(authed_mcp: Any) -> None:  # noqa: F811
    seen: list[httpx.Request] = []

    def uds(req: httpx.Request) -> httpx.Response:
        seen.append(req)
        return httpx.Response(200, json={"result": "ended", "audit_id": "a-1"})

    adapter = ChatroomAdapter("http://tcp", principal_transport=httpx.MockTransport(uds))

    @authed_mcp.tool()
    async def probe_operator_end_test_only() -> dict[str, Any]:
        """Test-only caller of the internal function (not in production)."""
        return await relay_operator_end(
            UUID, {"probe": True}, "msg-170", "sgadmin",
            adapter=adapter, relay_principal=RELAY,
        )

    async with _serving(authed_mcp) as app:
        token = await _mint(authed_mcp.auth, "g-human")
        async with _client(app, token) as c:
            out = (await c.call_tool("probe_operator_end_test_only", {})).data
    assert out["outcome"] == "upstream_response"
    assert len(seen) == 1
    body = json.loads(seen[0].content)
    assert body["authenticated_principal"] == f"google:{HUMAN_EMAIL}"
