"""T-chatroom-relay-authenticated-post: relay authorization and M-4 confinement
through the *configured* authentication provider and a real request context.

PR #161 gate round 1 (Obj 1 / Obj 2). The unit tests in
``test_chatroom_relay.py`` construct the claims layout themselves and replace
``current_principal()``; nothing there proves that the provider Magickit
actually configures delivers a verified email through FastMCP's request
context to the middleware and the tool. This module does, end to end:

- the server is the production one: ``magickit.mcp_server`` is imported with
  OAuth configured (``MAGICKIT_AUTH_DISABLED`` unset), so the auth provider is
  the ``GoogleProvider`` built by ``_build_auth_provider()`` and every tool,
  including ``chatroom_relay_post`` and the middleware, is registered by the
  production ``create_mcp_server()``;
- requests go over the streamable-HTTP ASGI app with a Bearer token, so the
  token passes FastMCP's ``BearerAuthBackend`` -> ``OAuthProxy.load_access_token``
  (JWT signature + JTI swap) -> ``GoogleTokenVerifier.verify_token`` and the
  resulting ``AccessToken`` is what ``get_access_token()`` returns;
- the only thing faked is Google itself: the tokeninfo / userinfo endpoints
  are answered by an ``httpx.MockTransport`` with the documented response
  shapes, and the FastMCP tokens are minted into the provider's own stores
  the way ``OAuthProxy.exchange_authorization_code`` does it.
"""

from __future__ import annotations

import importlib
import sys
from typing import Any

import httpx
import pytest
from fastmcp import Client
from fastmcp.exceptions import ToolError
from mcp.shared.exceptions import McpError

from magickit.core.chatroom_relay import RELAY_TOOL_NAME
from tests.unit.oauth_harness import (
    ALLOWLIST_NAME,
    HUMAN_EMAIL,
    RELAY,
    build_authed_mcp,
)
from tests.unit.oauth_harness import mcp_client as _client
from tests.unit.oauth_harness import mint as _mint
from tests.unit.oauth_harness import serving as _serving

# The harness moved to tests/unit/oauth_harness.py (PR #211 gate round 1);
# these names stay importable from here for the suites that still do.
__all__ = ["ALLOWLIST_NAME", "HUMAN_EMAIL", "RELAY", "_client", "_mint", "_serving"]


@pytest.fixture
def authed_mcp(monkeypatch: pytest.MonkeyPatch, tmp_path: Any) -> Any:
    """The production server, built with OAuth on and the relay configured."""
    yield from build_authed_mcp(monkeypatch, tmp_path)


_RELAY_ARGS = {
    "origin_project": "spirrow-magickit",
    "origin_thread": "T-origin",
    "head_msg_id": "msg-7",
    "persona": "Bohr",
    "target": "T-target",
    "content": "report",
}


async def test_unauthenticated_request_is_refused(authed_mcp: Any) -> None:
    async with _serving(authed_mcp) as app:
        token = await _mint(authed_mcp.auth, "g-human")
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app), base_url="http://localhost"
        ) as c:
            body = {"jsonrpc": "2.0", "id": 1, "method": "tools/list"}
            assert (await c.post("/mcp", json=body)).status_code == 401
            forged = token[:-4] + ("AAAA" if not token.endswith("AAAA") else "BBBB")
            r = await c.post("/mcp", json=body, headers={"authorization": f"Bearer {forged}"})
            assert r.status_code == 401


async def test_relay_credential_reaches_relay_tool_only(authed_mcp: Any) -> None:
    async with _serving(authed_mcp) as app:
        token = await _mint(authed_mcp.auth, "g-relay")
        async with _client(app, token) as c:
            # Registered by the production create_mcp_server() on this
            # (authenticated) instance.
            assert RELAY_TOOL_NAME in {t.name for t in await c.list_tools()}

            # The relay tool runs: the call got past the request checks to the
            # principal surface, unset here.
            out = await c.call_tool(RELAY_TOOL_NAME, _RELAY_ARGS)
            assert out.data["error_type"] == "RelayPrincipalSurfaceUnavailable"

            # M-4: every other capability is refused to this credential.
            with pytest.raises(ToolError, match="may only call"):
                await c.call_tool("whoami", {})
            with pytest.raises(ToolError, match="may only call"):
                await c.call_tool("chatroom_post_message", {})
            with pytest.raises(McpError, match="may not read resources"):
                await c.read_resource("test://relay-confinement")
            with pytest.raises(McpError, match="may not fetch prompts"):
                await c.get_prompt("probe_prompt")


async def test_ordinary_credential_keeps_everything_and_may_relay(authed_mcp: Any) -> None:
    async with _serving(authed_mcp) as app:
        token = await _mint(authed_mcp.auth, "g-human")
        async with _client(app, token) as c:
            assert (await c.call_tool("whoami", {})).data == f"google:{HUMAN_EMAIL}"
            res = await c.read_resource("test://relay-confinement")
            assert res[0].text == "resource-ok"
            prompt = await c.get_prompt("probe_prompt")
            assert prompt.messages[0].content.text == "prompt-ok"
            out = (await c.call_tool(RELAY_TOOL_NAME, _RELAY_ARGS)).data
            # msg-365: no longer refused to other callers; the call reaches
            # the principal surface (unset here).
            assert out["error_type"] == "RelayPrincipalSurfaceUnavailable"


async def test_unverified_email_is_no_principal(authed_mcp: Any) -> None:
    """Google reporting the relay email as unverified yields no principal.

    Since T-oauth-principal-allowlist a request with no principal is refused
    at the server entry (fail-closed), before any tool runs: the session
    cannot even initialize, so nothing is relayed or attributed.
    """
    async with _serving(authed_mcp) as app:
        token = await _mint(authed_mcp.auth, "g-relay-unverified")
        with pytest.raises(McpError, match="principal is not allowed"):
            async with _client(app, token):
                pass


async def test_tailnet_instance_has_relay_tool_without_middleware(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """msg-365 at runtime: the production server built with
    MAGICKIT_AUTH_DISABLED=1 registers the relay tool (the conductor calls
    it over the tailnet) but not the M-4 middleware, and the call goes out
    with no authenticated_principal."""
    from magickit import config
    from magickit.mcp.tools import chatroom_relay as relay_tool
    from magickit.mcp.tools.chatroom_relay import RelayCredentialScopeMiddleware

    monkeypatch.setenv("MAGICKIT_AUTH_DISABLED", "1")
    monkeypatch.delenv("GITHUB_MCP_PAT", raising=False)
    monkeypatch.setenv("MAGICKIT_CHATROOM_RELAY_PRINCIPAL", RELAY)
    config.get_settings.cache_clear()
    sys.modules.pop("magickit.mcp_server", None)
    seen: list[dict[str, Any]] = []

    class _Adapter:
        def __init__(self, **_: Any) -> None:
            pass

        async def relay_post(self, **kw: Any) -> dict[str, Any]:
            seen.append(kw)
            return {"msg_id": "msg-11", "target": kw["target"]}

        async def close(self) -> None:
            return None

    monkeypatch.setattr(relay_tool, "ChatroomAdapter", _Adapter)
    try:
        mcp = importlib.import_module("magickit.mcp_server").mcp
        assert mcp.auth is None
        async with Client(mcp) as c:
            names = {t.name for t in await c.list_tools()}
            assert RELAY_TOOL_NAME in names
            assert "chatroom_post_message" in names  # the server did build
            args = {**_RELAY_ARGS, "target": "spirrow-conclair/T-target"}
            out = (await c.call_tool(RELAY_TOOL_NAME, args)).data
        assert out["msg_id"] == "msg-11"
        (kw,) = seen
        assert kw["authenticated_principal"] is None
        assert kw["target"] == "spirrow-conclair/T-target"
        assert not any(isinstance(m, RelayCredentialScopeMiddleware) for m in mcp.middleware)
    finally:
        sys.modules.pop("magickit.mcp_server", None)
        config.get_settings.cache_clear()


class _RecordingAdapter:
    """Stands in for Conclair; records what each write was handed."""

    def __init__(self, seen: list[tuple[str, Any]]) -> None:
        self._seen = seen

    def _rec(self, name: str) -> Any:
        async def call(**kw: Any) -> dict[str, Any]:
            self._seen.append((name, kw.get("authenticated_principal", "<absent>")))
            return {"msg_id": "msg-1"}

        return call

    def __getattr__(self, name: str) -> Any:
        if name in ("open_thread", "post_message", "close_thread"):
            return self._rec(name)
        raise AttributeError(name)

    async def close(self) -> None:
        return None


@pytest.mark.parametrize("upstream,expected", [("g-human", f"google:{HUMAN_EMAIL}")])
async def test_mcp_writes_forward_token_principal(
    authed_mcp: Any, monkeypatch: pytest.MonkeyPatch, upstream: str, expected: Any
) -> None:
    """M-2 at runtime: open / post / close called over the authenticated
    instance hand Conclair the principal derived from the request's token.
    (An unverified email no longer reaches a tool at all: the principal
    allowlist refuses it at the entry -- see test_unverified_email_is_no_principal.)

    The Prismind-backed gates in front of the adapter are stubbed to
    "proceed"; they are not what this test is about.
    """
    from magickit.mcp.tools import chatroom as ch

    seen: list[tuple[str, Any]] = []
    monkeypatch.setattr(ch, "_adapter", lambda: _RecordingAdapter(seen))

    async def _none(*a: Any, **kw: Any) -> None:
        return None

    async def _permit(*a: Any, **kw: Any) -> Any:
        return ch._RoleDecision(None, None)

    async def _allow(*a: Any, body_content: str, **kw: Any) -> dict[str, Any]:
        return {
            "action": "allow",
            "content": body_content,
            "owner_override": False,
            "owner_override_reason": None,
            "close_sanction": None,
        }

    monkeypatch.setattr(ch, "_check_owner_exists", _none)
    monkeypatch.setattr(ch, "_check_role_allowed", _permit)
    monkeypatch.setattr(ch, "_check_close_permitted", _permit)
    monkeypatch.setattr(ch, "_enforce_close_policies", _allow)

    common = {"project": "spirrow-magickit", "thread_id": "T-x"}
    async with _serving(authed_mcp) as app:
        token = await _mint(authed_mcp.auth, upstream)
        async with _client(app, token) as c:
            await c.call_tool(
                "chatroom_open_thread",
                {**common, "title": "t", "owner": "Bohr", "propose_content": "p"},
            )
            await c.call_tool(
                "chatroom_post_message",
                {**common, "msg_type": "report", "author": "Bohr", "content": "c"},
            )
            await c.call_tool(
                "chatroom_close_thread",
                {
                    **common,
                    "summary_content": "s",
                    "author": "Bohr",
                    "embodiment": "claude-code",
                },
            )
    assert seen == [
        ("open_thread", expected),
        ("post_message", expected),
        ("close_thread", expected),
    ]


@pytest.mark.parametrize("upstream,expected", [("g-human", f"google:{HUMAN_EMAIL}")])
async def test_codepyxis_public_writes_carry_the_token_principal(
    authed_mcp: Any, monkeypatch: pytest.MonkeyPatch, upstream: str, expected: Any
) -> None:
    """spirrow-codepyxis T-codepyxis-v1 stage 3 (magickit PR #189 gate round 1
    Obj-3): a CodePyxis write over the authenticated instance sends the
    principal derived from the request's real token, through the real
    ``current_principal()``. (An unverified email yields no principal and is
    now refused at the entry by the principal allowlist, before any tool.)

    Only CodePyxis (its socket) and the identity registry are faked.
    """
    from magickit.mcp.tools import chatroom as ch
    from magickit.mcp.tools import codepyxis as cp

    sent: list[httpx.Request] = []

    def codepyxis(request: httpx.Request) -> httpx.Response:
        sent.append(request)
        return httpx.Response(201, json={"id": "F-9", "state": "draft"})

    async def registered(name: str) -> Any:
        return ch._IdentityLookup(unavailable_reason=None, found=True, allowed_roles=("proposer",))

    monkeypatch.setattr(cp, "_transport", httpx.MockTransport(codepyxis))
    monkeypatch.setattr(ch, "_lookup_identity", registered)
    args = {
        "identity": "Bohr",
        "role": "proposer",
        "embodiment": "web_ai_chat",
        "question": "q",
        "conclusion": "c",
        "sources": ["ue"],
    }
    async with _serving(authed_mcp) as app:
        token = await _mint(authed_mcp.auth, upstream)
        async with _client(app, token) as c:
            out = (await c.call_tool("codepyxis_add_finding", args)).data
    assert out == {"id": "F-9", "state": "draft"}
    assert [r.headers[cp.ENTRY_HEADER] for r in sent] == ["public"]
    assert [r.headers[cp.PRINCIPAL_HEADER] for r in sent] == [expected]


_DECISION_TOOLS = {
    "decision_inbox_list": {},
    "decision_card_get": {"project": "spirrow-magickit", "thread_id": "T-x"},
}


async def test_relay_credential_refused_decision_inbox_tools(
    authed_mcp: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    """T-duet-secretary-decision-api PR-1 (ruling A msg-3047): M-4 unchanged.

    The relay credential is refused both read-only decision tools with the M-4
    wording; an ordinary OAuth principal reaches them.
    """
    from magickit.web import decision_inbox_api

    async def fake_list(*_a: Any, **_kw: Any) -> dict[str, Any]:
        return {"ok": True, "items": [], "partial": False, "notices": []}

    async def fake_get(*_a: Any, **_kw: Any) -> dict[str, Any]:
        return {"ok": False, "error_type": "not_in_inbox", "message": "x"}

    monkeypatch.setattr(decision_inbox_api, "inbox_list", fake_list)
    monkeypatch.setattr(decision_inbox_api, "card_get", fake_get)

    from magickit.mcp.tools import decision_inbox

    logs: list[dict[str, Any]] = []

    class _Recorder:
        def info(self, event: str, **kw: Any) -> None:
            logs.append({"event": event, **kw})

    monkeypatch.setattr(decision_inbox, "logger", _Recorder())
    async with _serving(authed_mcp) as app:
        relay = await _mint(authed_mcp.auth, "g-relay")
        async with _client(app, relay) as c:
            for name, args in _DECISION_TOOLS.items():
                with pytest.raises(ToolError, match="may only call"):
                    await c.call_tool(name, args)
        human = await _mint(authed_mcp.auth, "g-human")
        async with _client(app, human) as c:
            names = {t.name for t in await c.list_tools()}
            assert set(_DECISION_TOOLS) <= names
            assert (await c.call_tool("decision_inbox_list", {})).data["ok"] is True
            got = await c.call_tool("decision_card_get", _DECISION_TOOLS["decision_card_get"])
            assert got.data["error_type"] == "not_in_inbox"
    # PR #197 gate round 2 Obj-2-7: each call records the verified principal and
    # the OAuth client_id (the parent thread's measurement of which client Duet is).
    reads = [e for e in logs if e["event"] == "decision inbox read"]
    assert [e["tool"] for e in reads] == ["decision_inbox_list", "decision_card_get"]
    for e in reads:
        assert e["principal"] == f"google:{HUMAN_EMAIL}"
        # The verified token's client_id: under OAuthProxy the upstream OAuth
        # client (the harness's GOOGLE_OAUTH_CLIENT_ID), not the MCP client
        # registered with the proxy ("mcp-client") -- see the tool module docstring.
        assert e["client_id"] == "client-id"


@pytest.fixture
def claim_mcp(monkeypatch: pytest.MonkeyPatch, tmp_path: Any) -> Any:
    """The production server with the identity-claim tools on (T48 stage 2).

    Only Prismind's identity check is faked, and the claim store is pointed
    at a temp SQLite file; the principal comes from the real token.
    """
    from magickit.identity_claim import tools as claim_tools
    from magickit.identity_claim.store import IdentityClaimStore

    async def registered(identity: str) -> tuple[str, str]:
        return "registered", ""

    db = str(tmp_path / "claims.db")
    monkeypatch.setenv("MAGICKIT_IDENTITY_CLAIM_ENABLED", "1")
    monkeypatch.setattr(claim_tools, "_verify_identity", registered)
    monkeypatch.setattr(claim_tools, "_make_store", lambda settings: IdentityClaimStore(db))
    yield from build_authed_mcp(monkeypatch, tmp_path)


async def test_19_relay_credential_reaches_the_claim_tools(claim_mcp: Any) -> None:
    """T48 stage 2 test 19 (M-4 extension, ruling A msg-3744): through the
    production auth provider, the relay credential calls the 4 claim tools
    but not ``identity_claim_list``; an ordinary credential keeps every claim
    tool and can enumerate the relay's claim through ``identity_claim_list``,
    but cannot fetch it through the owner-only lookup or release it, and still
    may not relay."""
    claim_args = {
        "project": "spirrow-magickit",
        "identity": "Heisenberg",
        "thread_id": "T-1",
        "executor": "ex-1",
        "request_id": "r-relay-1",
    }
    async with _serving(claim_mcp) as app:
        relay_token = await _mint(claim_mcp.auth, "g-relay")
        human_token = await _mint(claim_mcp.auth, "g-human")
        async with _client(app, relay_token) as c:
            claimed = (await c.call_tool("identity_claim", claim_args)).data
            assert claimed["state"] == "active" and claimed["owner_bound"] is True
            claim_id = claimed["claim_id"]
            looked = (await c.call_tool(
                "identity_claim_lookup", {"request_id": "r-relay-1"})).data
            assert looked["found"] is True and looked["claim_id"] == claim_id
            beat = (await c.call_tool("identity_heartbeat", {"claim_id": claim_id})).data
            assert beat["ok"] is True
            with pytest.raises(ToolError, match="may only call"):
                await c.call_tool("identity_claim_list", {})
            with pytest.raises(ToolError, match="may only call"):
                await c.call_tool("chatroom_post_message", {})

        async with _client(app, human_token) as c:
            listed = (await c.call_tool("identity_claim_list", {})).data
            assert [r["claim_id"] for r in listed["claims"]] == [claim_id]
            assert "relay@example.com" not in repr(listed)
            other = (await c.call_tool(
                "identity_claim_lookup", {"request_id": "r-relay-1"})).data
            assert other["error"] == "not_owner" and "claim_id" not in other
            refused = (await c.call_tool(
                "identity_release", {"claim_id": claim_id, "reason": "x"})).data
            assert refused["error"] == "not_owner"
            out = (await c.call_tool(RELAY_TOOL_NAME, _RELAY_ARGS)).data
            # msg-365: no longer refused to other callers; the call reaches
            # the principal surface (unset here).
            assert out["error_type"] == "RelayPrincipalSurfaceUnavailable"

        async with _client(app, relay_token) as c:
            released = (await c.call_tool(
                "identity_release", {"claim_id": claim_id, "reason": "turn ended"})).data
            assert released == {"ok": True, "state": "released", "claim_id": claim_id}


class _RelayRecordingAdapter:
    """Stands in for Conclair's relay surface; records what relay_post got."""

    def __init__(self, seen: list[Any]) -> None:
        self._seen = seen

    async def relay_post(self, **kw: Any) -> dict[str, Any]:
        self._seen.append(kw.get("authenticated_principal", "<absent>"))
        return {"msg_id": "msg-12", "target": kw["target"]}

    async def close(self) -> None:
        return None


@pytest.mark.parametrize(
    "upstream,expected", [("g-human", f"google:{HUMAN_EMAIL}"), ("g-relay", RELAY)]
)
async def test_relay_tool_forwards_exact_token_principal(
    authed_mcp: Any, monkeypatch: pytest.MonkeyPatch, upstream: str, expected: str
) -> None:
    """Gate round 1 finding 2 / X-5a: through the registered MCP tool on the
    authenticated instance, relay_post is handed exactly the principal derived
    from the request's token, for an ordinary and for the relay credential.
    (An unverified identity cannot invoke the tool at all: the entry refuses
    it -- test_unverified_email_is_no_principal.)"""
    from magickit.mcp.tools import chatroom_relay as relay_tool

    seen: list[Any] = []
    monkeypatch.setattr(relay_tool, "ChatroomAdapter", lambda **_: _RelayRecordingAdapter(seen))
    async with _serving(authed_mcp) as app:
        token = await _mint(authed_mcp.auth, upstream)
        async with _client(app, token) as c:
            out = (await c.call_tool(RELAY_TOOL_NAME, _RELAY_ARGS)).data
    assert out["msg_id"] == "msg-12"
    assert seen == [expected]
