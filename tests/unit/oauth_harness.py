"""Shared OAuth harness for integration tests of the OAuth MCP instance (8114).

The production ``magickit.mcp_server`` built with OAuth on, a fake Google
(tokeninfo / userinfo through an ``httpx.MockTransport``), FastMCP tokens
minted into the provider's own stores, and a real MCP client over the
streamable-HTTP ASGI app. Extracted from
``test_chatroom_relay_auth_integration.py`` (PR #211 gate round 1, advisory
5) so suites depend on this module, not on another test module's privates.

``build_authed_mcp`` is a plain generator, not a fixture: each suite wraps it
in its own fixture, so no fixture is imported across modules.
"""

from __future__ import annotations

import contextlib
import importlib
import secrets
import sys
import time
from collections.abc import AsyncIterator, Iterator
from types import SimpleNamespace
from typing import Any

import httpx
import pytest
from fastmcp import Client
from fastmcp.client.transports import StreamableHttpTransport
from fastmcp.server.auth.oauth_proxy import JTIMapping, UpstreamTokenSet

SERVER_MODULE = "magickit.mcp_server"


@contextlib.contextmanager
def fresh_mcp_server_module() -> Iterator[Any]:
    """Import ``magickit.mcp_server`` afresh and put everything back after.

    Importing a submodule also binds it as an attribute of its parent
    package, so dropping only the ``sys.modules`` entry would leave
    ``magickit.mcp_server`` pointing at this test's server (PR #211 gate
    round 1, advisory 4). Both the ``sys.modules`` entry and the parent
    attribute are saved before and restored after.
    """
    import magickit
    from magickit import config

    missing = object()
    prev_module = sys.modules.pop(SERVER_MODULE, missing)
    prev_attr = magickit.__dict__.get("mcp_server", missing)
    config.get_settings.cache_clear()
    try:
        yield importlib.import_module(SERVER_MODULE)
    finally:
        if prev_module is missing:
            sys.modules.pop(SERVER_MODULE, None)
        else:
            sys.modules[SERVER_MODULE] = prev_module
        if prev_attr is missing:
            magickit.__dict__.pop("mcp_server", None)
        else:
            magickit.mcp_server = prev_attr
        config.get_settings.cache_clear()


RELAY_EMAIL = "relay@example.com"
HUMAN_EMAIL = "human@example.com"
RELAY = f"google:{RELAY_EMAIL}"
ALLOWLIST_NAME = "oauth-principals"
SCOPES = ["openid", "https://www.googleapis.com/auth/userinfo.email"]

# upstream Google access token -> (email, verified_email)
_GOOGLE_USERS: dict[str, tuple[str, bool]] = {
    "g-relay": (RELAY_EMAIL, True),
    "g-human": (HUMAN_EMAIL, True),
    "g-relay-unverified": (RELAY_EMAIL, False),
}


def google_handler(request: httpx.Request) -> httpx.Response:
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


def build_authed_mcp(monkeypatch: pytest.MonkeyPatch, tmp_path: Any) -> Iterator[Any]:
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
    # T-oauth-principal-allowlist: the OAuth instance refuses every principal
    # not in this file; both test principals are listed here.
    allowlist = tmp_path / ALLOWLIST_NAME
    allowlist.write_text(f"google:{HUMAN_EMAIL}\n{RELAY}\n", encoding="utf-8")
    monkeypatch.setenv("MAGICKIT_OAUTH_PRINCIPALS_FILE", str(allowlist))

    from fastmcp.server.auth.providers import google as google_mod

    real_client = httpx.AsyncClient

    class _GoogleClient(real_client):  # type: ignore[misc, valid-type]
        def __init__(self, *a: Any, **kw: Any) -> None:
            kw["transport"] = httpx.MockTransport(google_handler)
            super().__init__(*a, **kw)

    # Scoped to the google provider module: ``google_mod.httpx`` is the shared
    # httpx module, so patching its attribute would fake every client.
    monkeypatch.setattr(
        google_mod,
        "httpx",
        SimpleNamespace(AsyncClient=_GoogleClient, RequestError=httpx.RequestError),
    )

    with fresh_mcp_server_module() as server_mod:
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


async def mint(provider: Any, upstream_token: str) -> str:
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


def mcp_client(app: Any, token: str) -> Client:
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
async def serving(mcp: Any) -> AsyncIterator[Any]:
    """The streamable-HTTP app, as ``mcp_server.main`` runs it (stateless)."""
    asgi = mcp.http_app(stateless_http=True)
    async with asgi.router.lifespan_context(asgi):
        yield asgi
