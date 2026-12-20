# ruff: noqa: F811  (pytest fixture imported from the relay integration module)
"""Q-2b of T-magickit-asserts-prismind-principal (Bohr msg-3370, Einstein round 18).

``upsert_identity`` refuses every call on both MCP entry points -- the
tailnet instance (8117, ``MAGICKIT_AUTH_DISABLED=1``) and the OAuth instance
(8114) -- before any Prismind call, whatever the payload. Both servers here
are the production ``magickit.mcp_server`` module, reached through a real MCP
client; the OAuth one through streamable HTTP with a minted token, so its
allowlist and the M-4 relay confinement run as in production.

"Zero Prismind calls" is counted at the bottom of every Prismind path in this
process: ``PrismindAdapter.call_tool`` (every wrapper and ``call()`` ends
there) and ``PrismindAdapter.batch_call``, plus the adapter factory the
session tools use.
"""

from __future__ import annotations

import importlib
import inspect
import json
import sys
from typing import Any

import pytest
from fastmcp import Client
from fastmcp.exceptions import ToolError

from magickit.adapters.prismind import PrismindAdapter
from magickit.mcp.tools import session as session_tools
from tests.unit.test_chatroom_relay_auth_integration import (  # noqa: F401  (fixture)
    _client,
    _mint,
    _serving,
    authed_mcp,
)

_RECORD = {
    "identity_name": "Bohr",
    "user": "u",
    "allowed_roles": ["proposer"],
    "independence_class": "main-chain",
}

#: The three payload classes of msg-3370's test list.
PAYLOADS = {
    # A create: a name no record exists for, full field set.
    "create": {
        "identity_name": "NewPersona",
        "independence_class": "main-chain",
        "allowed_roles": ["proposer"],
        "persona_description": "new",
    },
    # No protected field: keep the roles, change only the description.
    "no_protected_fields": {
        "identity_name": "Bohr",
        "independence_class": "main-chain",
        "keep_allowed_roles": True,
        "persona_description": "updated",
    },
    # Protected fields: product_owner and independence_class=human.
    "protected_fields": {
        "identity_name": "Fermi",
        "independence_class": "human",
        "allowed_roles": ["proposer", "product_owner"],
    },
}


@pytest.fixture
def prismind_calls(monkeypatch: pytest.MonkeyPatch) -> list[str]:
    """Every Prismind tool call and adapter construction in this process."""
    seen: list[str] = []

    async def call_tool(self: Any, name: str, arguments: dict[str, Any]) -> Any:
        seen.append(name)
        if name == "get_identity":
            return json.dumps({"success": True, "found": True, "identity": _RECORD})
        return json.dumps({"success": True})

    async def batch_call(self: Any, operations: Any, parallel: bool = True) -> Any:
        seen.append("batch_call")
        return []

    real_factory = session_tools.prismind_adapter

    def factory(*a: Any, **kw: Any) -> Any:
        seen.append("adapter_built")
        return real_factory(*a, **kw)

    monkeypatch.setattr(PrismindAdapter, "call_tool", call_tool)
    monkeypatch.setattr(PrismindAdapter, "batch_call", batch_call)
    monkeypatch.setattr(session_tools, "prismind_adapter", factory)
    return seen


@pytest.fixture
def tailnet_mcp(monkeypatch: pytest.MonkeyPatch) -> Any:
    """The production server as the 8117 unit builds it (no auth)."""
    from magickit import config

    monkeypatch.setenv("MAGICKIT_AUTH_DISABLED", "1")
    monkeypatch.delenv("GITHUB_MCP_PAT", raising=False)
    config.get_settings.cache_clear()
    sys.modules.pop("magickit.mcp_server", None)
    try:
        mcp = importlib.import_module("magickit.mcp_server").mcp
        assert mcp.auth is None
        yield mcp
    finally:
        sys.modules.pop("magickit.mcp_server", None)
        config.get_settings.cache_clear()


def _assert_refused(data: dict[str, Any]) -> None:
    assert data["success"] is False
    assert data["identity"] is None
    assert data["created"] is False
    assert data["error_type"] == "identity_write_not_available"
    assert data["message"] == session_tools.IDENTITY_WRITE_REFUSAL_MESSAGE


@pytest.mark.parametrize("payload", sorted(PAYLOADS))
async def test_refused_on_tailnet_entry_point_with_no_prismind_call(
    payload: str,
    prismind_calls: list[str],
    tailnet_mcp: Any,
) -> None:
    """8117: every payload class is refused and Prismind is never called."""
    async with Client(tailnet_mcp) as c:
        out = await c.call_tool("upsert_identity", PAYLOADS[payload])
    _assert_refused(out.data)
    assert prismind_calls == []


@pytest.mark.parametrize("payload", sorted(PAYLOADS))
async def test_refused_on_oauth_entry_point_with_no_prismind_call(
    payload: str,
    prismind_calls: list[str],
    authed_mcp: Any,  # noqa: F811
) -> None:
    """8114: an allowlisted ordinary principal passes the allowlist and M-4,
    and is refused by the tool itself, with zero Prismind calls."""
    async with _serving(authed_mcp) as app:
        token = await _mint(authed_mcp.auth, "g-human")
        async with _client(app, token) as c:
            out = await c.call_tool("upsert_identity", PAYLOADS[payload])
    _assert_refused(out.data)
    assert prismind_calls == []


async def test_oauth_relay_principal_still_confined(
    prismind_calls: list[str],
    authed_mcp: Any,  # noqa: F811
) -> None:
    """M-4 is unchanged: the relay credential is stopped by its confinement
    before the tool runs, not by the Q-2b refusal."""
    async with _serving(authed_mcp) as app:
        token = await _mint(authed_mcp.auth, "g-relay")
        async with _client(app, token) as c:
            with pytest.raises(ToolError, match="may only call"):
                await c.call_tool("upsert_identity", PAYLOADS["protected_fields"])
    assert prismind_calls == []


async def test_get_identity_unchanged_on_tailnet_entry_point(
    prismind_calls: list[str],
    tailnet_mcp: Any,
) -> None:
    """``get_identity`` still reaches Prismind and reports the record."""
    async with Client(tailnet_mcp) as c:
        out = await c.call_tool("get_identity", {"identity_name": "Bohr"})
    assert out.data["status"] == "found"
    assert prismind_calls == ["adapter_built", "get_identity"]


async def test_get_identity_unchanged_on_oauth_entry_point(
    prismind_calls: list[str],
    authed_mcp: Any,  # noqa: F811
) -> None:
    async with _serving(authed_mcp) as app:
        token = await _mint(authed_mcp.auth, "g-human")
        async with _client(app, token) as c:
            out = await c.call_tool("get_identity", {"identity_name": "Bohr"})
    assert out.data["status"] == "found"
    assert prismind_calls == ["adapter_built", "get_identity"]


def test_refusal_text() -> None:
    """Names the operator-path thread as the tracking destination, says the
    route is not operational, names no script as a working route, and
    promises no automatic end."""
    msg = session_tools.IDENTITY_WRITE_REFUSAL_MESSAGE
    assert "T-identity-registration-operator-path" in msg
    assert "not operational yet" in msg
    assert "register_identities" not in msg
    for word in ("until", "temporar", "expire", "resume"):
        assert word not in msg.lower(), word


def test_refusal_has_no_setting_that_disables_it() -> None:
    """The tool body reads no setting, environment variable or flag: the
    refusal is the whole body, with nothing to branch on."""
    src = inspect.getsource(session_tools.register_tools)
    start = src.index("async def upsert_identity(")
    end = src.index("async def get_identity(")
    body = src[start:end]
    code = body[body.index('"""', body.index('"""') + 3) + 3 :]
    for token in ("_settings", "settings.", "environ", "getenv", " if ", "prismind"):
        assert token not in code, token
