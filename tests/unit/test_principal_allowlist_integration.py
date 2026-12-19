# ruff: noqa: F811  (pytest fixture imported from the relay integration module)
"""T-oauth-principal-allowlist (design v6 msg-3064) through the production
server, the production ``GoogleProvider`` and real streamable-HTTP requests
(stateless, as ``mcp_server.main`` runs it).

The server, the fake Google and the token minting are the ones of
test_chatroom_relay_auth_integration.py; its ``authed_mcp`` fixture writes the
allowlist file to ``tmp_path / ALLOWLIST_NAME`` listing the human and the relay
principal, and these tests rewrite that file between requests.

Guaranteed methods (D-2 / Obj-1-2): ``initialize`` plus the seven below.
"""

from __future__ import annotations

import importlib
import sys
from collections.abc import Awaitable, Callable
from pathlib import Path
from typing import Any

import pytest
from fastmcp import Client
from mcp.shared.exceptions import McpError

from magickit.core.chatroom_relay import RELAY_TOOL_NAME
from magickit.mcp.principal_allowlist import REFUSAL_MESSAGE, PrincipalAllowlistMiddleware
from tests.unit.test_chatroom_relay_auth_integration import (  # noqa: F401  (fixture)
    _RELAY_ARGS,
    ALLOWLIST_NAME,
    HUMAN_EMAIL,
    RELAY,
    _client,
    _mint,
    _serving,
    authed_mcp,
)

HUMAN = f"google:{HUMAN_EMAIL}"


@pytest.fixture
def probes(authed_mcp: Any) -> dict[str, int]:  # noqa: F811
    """Adds a counted tool, a resource template and keeps the fixture's
    resource / prompt. The counters are the downstream handlers' call counts."""
    counts = {"side_effect": 0, "template": 0}

    @authed_mcp.tool()
    def side_effect() -> int:
        """Test-only: stands for a tool that changes something."""
        counts["side_effect"] += 1
        return counts["side_effect"]

    @authed_mcp.resource("test://item/{name}")
    def item(name: str) -> str:
        counts["template"] += 1
        return f"item-{name}"

    return counts


def _allow(tmp_path: Path, *principals: str) -> None:
    (tmp_path / ALLOWLIST_NAME).write_text("".join(p + "\n" for p in principals), encoding="utf-8")


def _seven(c: Client) -> dict[str, Callable[[], Awaitable[Any]]]:
    """The seven post-initialize methods the allowlist guarantees."""
    return {
        "tools/list": lambda: c.list_tools(),
        "tools/call": lambda: c.call_tool_mcp("side_effect", {}),
        "resources/list": lambda: c.list_resources(),
        "resources/read": lambda: c.read_resource("test://relay-confinement"),
        "resources/templates/list": lambda: c.list_resource_templates(),
        "prompts/list": lambda: c.list_prompts(),
        "prompts/get": lambda: c.get_prompt("probe_prompt"),
    }


async def _assert_refused(name: str, call: Callable[[], Awaitable[Any]]) -> None:
    """The allowlist's own refusal, not some other error.

    FastMCP 2.14.3 hands an ``McpError`` raised in middleware on ``tools/call``
    back as an ``isError`` tool result; every other method answers with a
    JSON-RPC error (``McpError`` on the client). Both carry REFUSAL_MESSAGE.
    """
    if name == "tools/call":
        result = await call()
        assert result.isError, name
        assert REFUSAL_MESSAGE in result.content[0].text, name
        return
    with pytest.raises(McpError, match=REFUSAL_MESSAGE):
        await call()


async def test_listed_principal_initializes(authed_mcp: Any, probes: dict[str, int]) -> None:  # noqa: F811
    """Obj-2-2 (a): the positive case -- the principal is available at
    ``initialize`` and a listed one gets a normal answer."""
    async with _serving(authed_mcp) as app:
        token = await _mint(authed_mcp.auth, "g-human")
        async with _client(app, token) as c:
            assert c.initialize_result is not None
            assert c.initialize_result.serverInfo.name == "magickit"


async def test_unlisted_principal_cannot_initialize(
    authed_mcp: Any,
    probes: dict[str, int],
    tmp_path: Path,  # noqa: F811
) -> None:
    """Obj-2-2 (b)."""
    _allow(tmp_path, RELAY)
    async with _serving(authed_mcp) as app:
        token = await _mint(authed_mcp.auth, "g-human")
        with pytest.raises(McpError, match=REFUSAL_MESSAGE):
            async with _client(app, token):
                pass


async def test_removed_principal_refused_same_token(
    authed_mcp: Any,
    probes: dict[str, int],
    tmp_path: Path,  # noqa: F811
) -> None:
    """Obj-2-2 (c)(d): every method succeeds while listed; after the line is
    removed the same token gets the allowlist's own error on each, and the
    downstream handlers run zero more times."""
    async with _serving(authed_mcp) as app:
        token = await _mint(authed_mcp.auth, "g-human")
        async with _client(app, token) as c:
            for name, call in _seven(c).items():
                out = await call()  # raises if refused
                if name == "tools/call":
                    assert not out.isError
            res = await c.read_resource("test://item/x")
            assert res[0].text == "item-x"
            assert probes == {"side_effect": 1, "template": 1}

            _allow(tmp_path, RELAY)
            before = dict(probes)
            for name, call in _seven(c).items():
                await _assert_refused(name, call)
            with pytest.raises(McpError, match=REFUSAL_MESSAGE):
                await c.read_resource("test://item/y")
            assert probes == before  # increments: zero

            # Put back: the same token works again (no cache either way).
            _allow(tmp_path, HUMAN, RELAY)
            assert (await c.call_tool("side_effect", {})).data == 2


async def test_empty_allowlist_refuses_everyone(
    authed_mcp: Any,
    probes: dict[str, int],
    tmp_path: Path,  # noqa: F811
) -> None:
    (tmp_path / ALLOWLIST_NAME).write_text("# emergency stop\n", encoding="utf-8")
    async with _serving(authed_mcp) as app:
        for upstream in ("g-human", "g-relay"):
            token = await _mint(authed_mcp.auth, upstream)
            with pytest.raises(McpError, match=REFUSAL_MESSAGE):
                async with _client(app, token):
                    pass
    assert probes == {"side_effect": 0, "template": 0}


async def test_relay_listed_reaches_relay_only_and_removed_is_refused(
    authed_mcp: Any,
    probes: dict[str, int],
    tmp_path: Path,  # noqa: F811
) -> None:
    """D-4 item 4: M-4 is unchanged for a listed relay; unlisted, the relay
    credential is refused at the entry like anyone else."""
    async with _serving(authed_mcp) as app:
        token = await _mint(authed_mcp.auth, "g-relay")
        async with _client(app, token) as c:
            out = await c.call_tool(RELAY_TOOL_NAME, _RELAY_ARGS)
            assert out.data["error_type"] == "RelayPrincipalSurfaceUnavailable"
            result = await c.call_tool_mcp("side_effect", {})
            assert result.isError and "may only call" in result.content[0].text

            _allow(tmp_path, HUMAN)
            await _assert_refused(
                "tools/call", lambda: c.call_tool_mcp(RELAY_TOOL_NAME, _RELAY_ARGS)
            )
            await _assert_refused("tools/list", lambda: c.list_tools())
    assert probes["side_effect"] == 0


async def test_completion_capability_is_not_offered(
    authed_mcp: Any,
    probes: dict[str, int],  # noqa: F811
) -> None:
    """Obj-1-2: ``completion/complete`` is outside the guarantee only because
    no completion handler exists. If one is added this fails, and the scope
    of the allowlist has to be reconsidered."""
    async with _serving(authed_mcp) as app:
        token = await _mint(authed_mcp.auth, "g-human")
        async with _client(app, token) as c:
            assert c.initialize_result is not None
            assert c.initialize_result.capabilities.completions is None


async def test_middleware_is_outermost(authed_mcp: Any) -> None:  # noqa: F811
    assert isinstance(authed_mcp.middleware[0], PrincipalAllowlistMiddleware)
    assert sum(isinstance(m, PrincipalAllowlistMiddleware) for m in authed_mcp.middleware) == 1


async def test_tailnet_instance_has_no_allowlist(monkeypatch: pytest.MonkeyPatch) -> None:
    """D-4 item 5: MAGICKIT_AUTH_DISABLED=1 keeps the tailnet boundary only."""
    from magickit import config

    monkeypatch.setenv("MAGICKIT_AUTH_DISABLED", "1")
    monkeypatch.delenv("GITHUB_MCP_PAT", raising=False)
    monkeypatch.delenv("MAGICKIT_OAUTH_PRINCIPALS_FILE", raising=False)
    config.get_settings.cache_clear()
    sys.modules.pop("magickit.mcp_server", None)
    try:
        mcp = importlib.import_module("magickit.mcp_server").mcp
        assert mcp.auth is None
        assert not any(isinstance(m, PrincipalAllowlistMiddleware) for m in mcp.middleware)
        async with Client(mcp) as c:
            assert "chatroom_post_message" in {t.name for t in await c.list_tools()}
    finally:
        sys.modules.pop("magickit.mcp_server", None)
        config.get_settings.cache_clear()
