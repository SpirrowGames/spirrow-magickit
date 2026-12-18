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

import contextlib
import importlib
import secrets
import sys
import time
from collections.abc import AsyncIterator
from types import SimpleNamespace
from typing import Any

import httpx
import pytest
from fastmcp import Client
from fastmcp.client.transports import StreamableHttpTransport
from fastmcp.exceptions import ToolError
from fastmcp.server.auth.oauth_proxy import JTIMapping, UpstreamTokenSet
from mcp.shared.exceptions import McpError

from magickit.core.chatroom_relay import RELAY_TOOL_NAME

RELAY_EMAIL = "relay@example.com"
HUMAN_EMAIL = "human@example.com"
RELAY = f"google:{RELAY_EMAIL}"
SCOPES = ["openid", "https://www.googleapis.com/auth/userinfo.email"]

# upstream Google access token -> (email, verified_email)
_GOOGLE_USERS: dict[str, tuple[str, bool]] = {
    "g-relay": (RELAY_EMAIL, True),
    "g-human": (HUMAN_EMAIL, True),
    "g-relay-unverified": (RELAY_EMAIL, False),
}


def _google_handler(request: httpx.Request) -> httpx.Response:
    """Google's tokeninfo / userinfo, in the shapes GoogleTokenVerifier reads."""
    if request.url.path == "/oauth2/v1/tokeninfo":
        token = request.url.params.get("access_token", "")
    elif request.url.path == "/oauth2/v2/userinfo":
        token = request.headers.get("authorization", "").removeprefix("Bearer ")
    else:
        return httpx.Response(404)
    user = _GOOGLE_USERS.get(token)
    if user is None:
        return httpx.Response(400, json={"error": "invalid_token"})
    email, verified = user
    if request.url.path == "/oauth2/v1/tokeninfo":
        return httpx.Response(
            200,
            json={
                "audience": "client-id",
                "user_id": "1",
                "scope": " ".join(SCOPES),
                "expires_in": 3600,
                "email": email,
                "verified_email": verified,
            },
        )
    return httpx.Response(200, json={"id": "1", "email": email, "verified_email": verified})


@pytest.fixture
def authed_mcp(monkeypatch: pytest.MonkeyPatch, tmp_path: Any) -> Any:
    """The production server, built with OAuth on and the relay configured."""
    monkeypatch.delenv("MAGICKIT_AUTH_DISABLED", raising=False)
    monkeypatch.delenv("GITHUB_MCP_PAT", raising=False)
    monkeypatch.setenv("GOOGLE_OAUTH_CLIENT_ID", "client-id")
    monkeypatch.setenv("GOOGLE_OAUTH_CLIENT_SECRET", "client-secret")
    monkeypatch.setenv("GOOGLE_OAUTH_BASE_URL", "http://localhost")
    monkeypatch.setenv("JWT_SIGNING_KEY", secrets.token_hex(32))
    monkeypatch.setenv("MAGICKIT_OAUTH_STORAGE_DIR", str(tmp_path / "oauth"))
    monkeypatch.setenv("MAGICKIT_CHATROOM_RELAY_PRINCIPAL", RELAY)
    monkeypatch.setenv("MAGICKIT_CONCLAIR_PRINCIPAL_SOCKET", "")

    from fastmcp.server.auth.providers import google as google_mod

    real_client = httpx.AsyncClient

    class _GoogleClient(real_client):  # type: ignore[misc, valid-type]
        def __init__(self, *a: Any, **kw: Any) -> None:
            kw["transport"] = httpx.MockTransport(_google_handler)
            super().__init__(*a, **kw)

    # Scoped to the google provider module: ``google_mod.httpx`` is the shared
    # httpx module, so patching its attribute would fake every client.
    monkeypatch.setattr(
        google_mod,
        "httpx",
        SimpleNamespace(AsyncClient=_GoogleClient, RequestError=httpx.RequestError),
    )

    from magickit import config

    config.get_settings.cache_clear()
    sys.modules.pop("magickit.mcp_server", None)
    try:
        server_mod = importlib.import_module("magickit.mcp_server")
        mcp = server_mod.mcp
        from fastmcp.server.auth.providers.google import GoogleProvider

        assert isinstance(mcp.auth, GoogleProvider)

        @mcp.tool()
        def whoami() -> str | None:
            """Test-only ordinary tool reporting the request's principal."""
            from magickit.mcp.tools.chatroom_relay import current_principal

            return current_principal()

        @mcp.resource("test://relay-confinement")
        def probe_resource() -> str:
            return "resource-ok"

        @mcp.prompt()
        def probe_prompt() -> str:
            return "prompt-ok"

        yield mcp
    finally:
        sys.modules.pop("magickit.mcp_server", None)
        config.get_settings.cache_clear()


async def _mint(provider: Any, upstream_token: str) -> str:
    """Issue a FastMCP access token bound to ``upstream_token``.

    The same three store writes ``OAuthProxy.exchange_authorization_code``
    performs after the Google callback; the token is then validated by the
    provider's real ``load_access_token`` on every request.
    """
    jti = secrets.token_urlsafe(16)
    upstream_id = secrets.token_urlsafe(16)
    now = time.time()
    await provider._upstream_token_store.put(
        key=upstream_id,
        value=UpstreamTokenSet(
            upstream_token_id=upstream_id,
            access_token=upstream_token,
            refresh_token=None,
            refresh_token_expires_at=None,
            expires_at=now + 3600,
            token_type="Bearer",
            scope=" ".join(SCOPES),
            client_id="mcp-client",
            created_at=now,
        ),
        ttl=3600,
    )
    await provider._jti_mapping_store.put(
        key=jti,
        value=JTIMapping(jti=jti, upstream_token_id=upstream_id, created_at=now),
        ttl=3600,
    )
    return provider.jwt_issuer.issue_access_token(
        client_id="mcp-client", scopes=SCOPES, jti=jti, expires_in=3600
    )


def _client(app: Any, token: str) -> Client:
    """A real MCP client speaking streamable HTTP to ``app`` with a Bearer."""
    def factory(**kw: Any) -> httpx.AsyncClient:
        kw.pop("transport", None)
        return httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app), base_url="http://localhost", **kw
        )

    return Client(
        StreamableHttpTransport(
            "http://localhost/mcp", auth=token, httpx_client_factory=factory
        )
    )


@contextlib.asynccontextmanager
async def _serving(mcp: Any) -> AsyncIterator[Any]:
    """The streamable-HTTP app, as ``mcp_server.main`` runs it (stateless)."""
    asgi = mcp.http_app(stateless_http=True)
    async with asgi.router.lifespan_context(asgi):
        yield asgi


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

            # The relay tool runs: the token-derived principal equalled the
            # configured one, so the call got past check_relay_principal and
            # the request checks to the principal surface, unset here.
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


async def test_ordinary_credential_keeps_everything_but_relay(authed_mcp: Any) -> None:
    async with _serving(authed_mcp) as app:
        token = await _mint(authed_mcp.auth, "g-human")
        async with _client(app, token) as c:
            assert (await c.call_tool("whoami", {})).data == f"google:{HUMAN_EMAIL}"
            res = await c.read_resource("test://relay-confinement")
            assert res[0].text == "resource-ok"
            prompt = await c.get_prompt("probe_prompt")
            assert prompt.messages[0].content.text == "prompt-ok"
            with pytest.raises(ToolError, match="requires the relay credential"):
                await c.call_tool(RELAY_TOOL_NAME, _RELAY_ARGS)


async def test_unverified_email_is_no_principal(authed_mcp: Any) -> None:
    """Google reporting the relay email as unverified yields no principal:
    the relay is refused and nothing is attributed."""
    async with _serving(authed_mcp) as app:
        token = await _mint(authed_mcp.auth, "g-relay-unverified")
        async with _client(app, token) as c:
            assert (await c.call_tool("whoami", {})).data is None
            with pytest.raises(ToolError, match="requires the relay credential"):
                await c.call_tool(RELAY_TOOL_NAME, _RELAY_ARGS)


async def test_tailnet_instance_has_no_relay_tool(monkeypatch: pytest.MonkeyPatch) -> None:
    """M-1 at runtime: the production server built with
    MAGICKIT_AUTH_DISABLED=1 registers neither the tool nor the middleware."""
    from magickit import config
    from magickit.mcp.tools.chatroom_relay import RelayCredentialScopeMiddleware

    monkeypatch.setenv("MAGICKIT_AUTH_DISABLED", "1")
    monkeypatch.delenv("GITHUB_MCP_PAT", raising=False)
    monkeypatch.setenv("MAGICKIT_CHATROOM_RELAY_PRINCIPAL", RELAY)
    config.get_settings.cache_clear()
    sys.modules.pop("magickit.mcp_server", None)
    try:
        mcp = importlib.import_module("magickit.mcp_server").mcp
        assert mcp.auth is None
        async with Client(mcp) as c:
            names = {t.name for t in await c.list_tools()}
        assert RELAY_TOOL_NAME not in names
        assert "chatroom_post_message" in names  # the server did build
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


@pytest.mark.parametrize(
    "upstream,expected", [("g-human", f"google:{HUMAN_EMAIL}"), ("g-relay-unverified", None)]
)
async def test_mcp_writes_forward_token_principal(
    authed_mcp: Any, monkeypatch: pytest.MonkeyPatch, upstream: str, expected: Any
) -> None:
    """M-2 at runtime: open / post / close called over the authenticated
    instance hand Conclair the principal derived from the request's token
    (None when Google does not report the email verified).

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


@pytest.mark.parametrize(
    "upstream,expected", [("g-human", f"google:{HUMAN_EMAIL}"), ("g-relay-unverified", None)]
)
async def test_codepyxis_public_writes_carry_the_token_principal(
    authed_mcp: Any, monkeypatch: pytest.MonkeyPatch, upstream: str, expected: Any
) -> None:
    """spirrow-codepyxis T-codepyxis-v1 stage 3 (magickit PR #189 gate round 1
    Obj-3): a CodePyxis write over the authenticated instance sends the
    principal derived from the request's real token, through the real
    ``current_principal()``. An unverified email yields no principal, and the
    write is refused before anything reaches CodePyxis.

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
    if expected is None:
        assert out["error_type"] == "PrincipalUnavailable"
        assert sent == []
    else:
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
