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

import ast
import inspect
import json
import textwrap
from typing import Any

import pytest
from fastmcp import Client
from fastmcp.exceptions import ToolError

from magickit.adapters.prismind import PrismindAdapter
from magickit.mcp.tools import session as session_tools
from tests.unit.oauth_harness import (
    build_authed_mcp,
    fresh_mcp_server_module,
    mcp_client,
    mint,
    serving,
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
    monkeypatch.setenv("MAGICKIT_AUTH_DISABLED", "1")
    monkeypatch.delenv("GITHUB_MCP_PAT", raising=False)
    with fresh_mcp_server_module() as server_mod:
        mcp = server_mod.mcp
        assert mcp.auth is None
        yield mcp


@pytest.fixture
def oauth_mcp(monkeypatch: pytest.MonkeyPatch, tmp_path: Any) -> Any:
    """The production server as the 8114 unit builds it (OAuth, allowlist, M-4)."""
    yield from build_authed_mcp(monkeypatch, tmp_path)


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
    oauth_mcp: Any,
) -> None:
    """8114: an allowlisted ordinary principal passes the allowlist and M-4,
    and is refused by the tool itself, with zero Prismind calls."""
    async with serving(oauth_mcp) as app:
        token = await mint(oauth_mcp.auth, "g-human")
        async with mcp_client(app, token) as c:
            out = await c.call_tool("upsert_identity", PAYLOADS[payload])
    _assert_refused(out.data)
    assert prismind_calls == []


async def test_oauth_relay_principal_still_confined(
    prismind_calls: list[str],
    oauth_mcp: Any,
) -> None:
    """M-4 is unchanged: the relay credential is stopped by its confinement
    before the tool runs, not by the Q-2b refusal."""
    async with serving(oauth_mcp) as app:
        token = await mint(oauth_mcp.auth, "g-relay")
        async with mcp_client(app, token) as c:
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
    oauth_mcp: Any,
) -> None:
    async with serving(oauth_mcp) as app:
        token = await mint(oauth_mcp.auth, "g-human")
        async with mcp_client(app, token) as c:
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


def _upsert_identity_def() -> ast.AsyncFunctionDef:
    tree = ast.parse(textwrap.dedent(inspect.getsource(session_tools.register_tools)))
    found = [
        n for n in ast.walk(tree)
        if isinstance(n, ast.AsyncFunctionDef) and n.name == "upsert_identity"
    ]
    assert len(found) == 1
    return found[0]


def test_refusal_body_is_unconditional() -> None:
    """The tool body is exactly: docstring, one ``logger.warning`` call, and a
    ``return`` of a literal dict whose values are constants or the two
    module-level refusal constants. Anything else -- a branch, a setting or
    environment read, a call to a helper that could write -- fails here,
    wherever the function sits in the file and however it is formatted."""
    body = _upsert_identity_def().body
    assert len(body) == 3, [type(n).__name__ for n in body]
    doc, log, ret = body

    assert isinstance(doc, ast.Expr) and isinstance(doc.value, ast.Constant)

    assert isinstance(log, ast.Expr) and isinstance(log.value, ast.Call)
    func = log.value.func
    assert isinstance(func, ast.Attribute) and func.attr == "warning"
    assert isinstance(func.value, ast.Name) and func.value.id == "logger"
    # The only name the log call may read is the tool's own ``identity_name``
    # argument: any other name (``_settings``, a module global) would be a
    # read the refusal does not need.
    for arg in [*log.value.args, *(k.value for k in log.value.keywords)]:
        assert isinstance(arg, ast.Constant) or (
            isinstance(arg, ast.Name) and arg.id == "identity_name"
        ), ast.dump(arg)

    assert isinstance(ret, ast.Return) and isinstance(ret.value, ast.Dict)
    allowed = {"IDENTITY_WRITE_REFUSAL_MESSAGE", "IDENTITY_WRITE_REFUSAL_ERROR_TYPE"}
    for key, value in zip(ret.value.keys, ret.value.values, strict=True):
        assert isinstance(key, ast.Constant)
        assert isinstance(value, ast.Constant) or (
            isinstance(value, ast.Name) and value.id in allowed
        ), ast.dump(value)


async def test_published_description_carries_only_the_contract(
    tailnet_mcp: Any,
) -> None:
    """What an unauthenticated client listing tools reads (PR #211 gate
    round 1, finding 1): the refusal contract and the operator-route status,
    and none of the operational security detail kept in source comments."""
    async with Client(tailnet_mcp) as c:
        tools = {t.name: t for t in await c.list_tools()}
    desc = " ".join((tools["upsert_identity"].description or "").split())
    assert "T-identity-registration-operator-path" in desc
    assert "not operational yet" in desc
    for leak in (
        "TCP", "B32", "authenticates", "allowed_roles", "independence_class",
        "api-web", "8117", "8114", "8113", "tailnet", "production", "msg-",
    ):
        assert leak not in desc, leak
