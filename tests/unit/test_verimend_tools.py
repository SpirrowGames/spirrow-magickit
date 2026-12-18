"""verimend の status API を MCP から読む部分 (T-verimend-m4-b-service-health)。

- ``service_health`` の verimend 項目 (``GET /health``)。
- ``get_reconciliation_status`` (``GET /runs/latest``)。
- ``get_reconciliation_status`` が認証の要る instance にだけ登録されること。
  本番の ``create_mcp_server()`` を認証あり・なしの両方で通し、``list_tools()``
  が返す最終的な名前の集合で確かめる (Einstein msg-2784 Obj-2-2)。
"""

from __future__ import annotations

import importlib
import json
import secrets
import sys
from typing import Any
from unittest.mock import AsyncMock, MagicMock, patch

import httpx
import pytest
from fastmcp import Client

from magickit.config import Settings
from magickit.mcp.tools import health as health_tools
from magickit.mcp.tools import verimend as verimend_tools

URL = "http://verimend.test"


class FakeVerimend:
    def __init__(self) -> None:
        self.status = 200
        self.content: bytes | None = None
        self.body: Any = {"status": "ok", "service": "verimend", "version": "0"}
        self.raise_error: Exception | None = None
        self.requests: list[httpx.Request] = []

    def handler(self, request: httpx.Request) -> httpx.Response:
        self.requests.append(request)
        if self.raise_error is not None:
            raise self.raise_error
        if self.content is not None:
            return httpx.Response(self.status, content=self.content)
        return httpx.Response(self.status, json=self.body)


@pytest.fixture
def fake(monkeypatch: pytest.MonkeyPatch) -> FakeVerimend:
    fake = FakeVerimend()
    monkeypatch.setattr(verimend_tools, "_transport", httpx.MockTransport(fake.handler))
    return fake


def _settings(**kw: Any) -> Settings:
    kw.setdefault("board_verimend_url", URL)
    return Settings(**kw)


# --- service_health: the verimend item ------------------------------------------


@pytest.mark.asyncio
async def test_health_200_is_healthy(fake: FakeVerimend) -> None:
    result = await health_tools._check_verimend(_settings())
    assert result["status"] == "healthy"
    assert result["url"] == URL
    assert "response_time_ms" in result
    assert [r.url.path for r in fake.requests] == ["/health"]


@pytest.mark.asyncio
async def test_health_body_shape_is_not_relied_on(fake: FakeVerimend) -> None:
    fake.content = b"<html>up</html>"
    assert (await health_tools._check_verimend(_settings()))["status"] == "healthy"


@pytest.mark.asyncio
async def test_health_503_is_unhealthy(fake: FakeVerimend) -> None:
    fake.status = 503
    result = await health_tools._check_verimend(_settings())
    assert result["status"] == "unhealthy"
    assert result["error"] == "HTTP 503"


@pytest.mark.asyncio
async def test_health_connect_error_is_error(fake: FakeVerimend) -> None:
    fake.raise_error = httpx.ConnectError("refused")
    result = await health_tools._check_verimend(_settings())
    assert result["status"] == "error"
    assert result["url"] == URL


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("exc", "category"),
    [
        (httpx.ConnectError("refused secret-detail"), "connect_error"),
        (httpx.ReadTimeout("timed out secret-detail"), "timeout"),
        (httpx.RemoteProtocolError("bad secret-detail"), "http_error"),
        (RuntimeError("boom secret-detail"), "unexpected_error"),
    ],
    ids=["connect", "timeout", "http", "other"],
)
async def test_health_error_is_a_stable_category_without_exception_text(
    fake: FakeVerimend, exc: Exception, category: str
) -> None:
    """service_health is on the unauthenticated instance too (PR #184 gate Obj-1)."""
    fake.raise_error = exc
    result = await health_tools._check_verimend(_settings())
    assert result["status"] == "error"
    assert result["error"] == category
    assert "secret-detail" not in json.dumps(result)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("configured", "reported"),
    [
        ("http://user:pw@verimend.test:8118/base?token=t#frag", "http://verimend.test:8118/base"),
        ("http://user@verimend.test", "http://verimend.test"),
        ("http://[::1]:8118/", "http://[::1]:8118"),
    ],
    ids=["userinfo_query_fragment", "user_only", "ipv6"],
)
@pytest.mark.parametrize("status", [200, 503], ids=["healthy", "unhealthy"])
async def test_reported_url_drops_userinfo_query_and_fragment(
    fake: FakeVerimend, configured: str, reported: str, status: int
) -> None:
    fake.status = status
    health = await health_tools._check_verimend(_settings(board_verimend_url=configured))
    run = await verimend_tools.read_latest_run(_settings(board_verimend_url=configured))
    assert health["url"] == reported
    assert run["url"] == reported
    for out in (health, run):
        dumped = json.dumps(out)
        assert "pw" not in dumped and "user" not in dumped and "token" not in dumped
    # both requests were made, to the configured host and port: only the reported
    # URL is sanitized. (Paths, query and the Basic auth value are pinned by
    # test_requests_go_to_endpoint_path_and_keep_query_and_auth.)
    configured_parts = httpx.URL(configured)
    assert len(fake.requests) == 2
    for r in fake.requests:
        assert r.url.host == configured_parts.host
        assert r.url.port == configured_parts.port


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("configured", "prefix", "query", "auth"),
    [
        ("https://verimend.test/api?token=abc", "/api", b"token=abc", None),
        ("https://verimend.test/api/?token=a/b#frag", "/api", b"token=a/b", None),
        ("https://verimend.test?token=abc", "", b"token=abc", None),
        ("http://user:pw@verimend.test:8118/base/?t=1", "/base", b"t=1", ("user", "pw")),
        ("http://verimend.test:8118", "", b"", None),
    ],
    ids=["path_query", "trailing_slash_query_fragment", "query_only", "userinfo", "bare"],
)
async def test_requests_go_to_endpoint_path_and_keep_query_and_auth(
    fake: FakeVerimend,
    configured: str,
    prefix: str,
    query: bytes,
    auth: tuple[str, str] | None,
) -> None:
    """The endpoint goes on the path, not into the query (PR #184 gate round 3 Obj-1)."""
    await health_tools._check_verimend(_settings(board_verimend_url=configured))
    await verimend_tools.read_latest_run(_settings(board_verimend_url=configured))
    assert [r.url.path for r in fake.requests] == [f"{prefix}/health", f"{prefix}/runs/latest"]
    assert [r.url.query for r in fake.requests] == [query, query]
    assert all(r.url.fragment == "" for r in fake.requests)
    if auth is None:
        assert all("authorization" not in r.headers for r in fake.requests)
    else:
        expected = httpx.BasicAuth(*auth).auth_flow(httpx.Request("GET", "http://x")).__next__()
        for r in fake.requests:
            assert r.headers["authorization"] == expected.headers["authorization"]


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "configured",
    [
        "https:/user:password@verimend.test",
        "https:user:password@verimend.test",
        "user:password@verimend.test",
        "verimend.test/user:password",
        "ftp://user:password@verimend.test",
        "http:///user:password@x",
    ],
    ids=["one_slash", "no_slash", "no_scheme", "relative_path", "ftp", "empty_host"],
)
async def test_malformed_url_is_reported_as_unparseable(
    fake: FakeVerimend, configured: str
) -> None:
    """A malformed setting must not leak credentials through service_health (gate round 2 Obj-1)."""
    health = await health_tools._check_verimend(_settings(board_verimend_url=configured))
    run = await verimend_tools.read_latest_run(_settings(board_verimend_url=configured))
    assert health["url"] == "<unparseable>"
    assert run["url"] == "<unparseable>"
    for out in (health, run):
        assert "password" not in json.dumps(out)


@pytest.mark.asyncio
async def test_health_empty_url_is_disabled_and_reads_nothing(fake: FakeVerimend) -> None:
    result = await health_tools._check_verimend(_settings(board_verimend_url=""))
    assert result == {"status": "disabled", "reason": "board.verimend_url is empty"}
    assert fake.requests == []


def _registered_service_health() -> Any:
    registered: dict[str, Any] = {}

    def fake_tool(*args: Any, **kwargs: Any):
        def decorator(fn):
            registered[fn.__name__] = fn
            return fn

        return decorator

    mcp = MagicMock()
    mcp.tool = fake_tool
    health_tools.register_tools(mcp, Settings())
    return registered["service_health"]


async def _service_health(verimend_result: dict[str, Any]) -> dict[str, Any]:
    service_health = _registered_service_health()
    healthy = AsyncMock(return_value={"status": "healthy"})
    with (
        patch.object(health_tools, "_check_cognilens", healthy),
        patch.object(health_tools, "_check_prismind", healthy),
        patch.object(health_tools, "_check_lexora", healthy),
        patch.object(health_tools, "_check_conclair", healthy),
        patch.object(health_tools, "_check_github_mcp", healthy),
        patch.object(health_tools, "_check_verimend", AsyncMock(return_value=verimend_result)),
    ):
        return await service_health()


@pytest.mark.asyncio
async def test_verimend_down_alone_makes_the_whole_degraded() -> None:
    result = await _service_health({"status": "error", "error": "refused"})
    assert result["services"]["verimend"]["status"] == "error"
    assert result["status"] == "degraded"


@pytest.mark.asyncio
async def test_verimend_disabled_is_outside_the_ratio() -> None:
    result = await _service_health({"status": "disabled", "reason": "board.verimend_url is empty"})
    assert result["services"]["verimend"]["status"] == "disabled"
    assert result["status"] == "healthy"


# --- get_reconciliation_status ---------------------------------------------------


@pytest.mark.asyncio
async def test_status_returns_the_body_unchanged_with_unknown_fields(fake: FakeVerimend) -> None:
    body = {
        "id": 7,
        "status": "succeeded",
        "liveness": "dead",
        "abandoned": False,
        "started_at": "2026-12-15T00:00:00+00:00",
        "finished_at": "2026-12-15T01:00:00+00:00",
        "stats_summary": {"crawl": {"pages": 3}},
        "escalation": None,
        "a_field_added_later": {"x": 1},
    }
    fake.body = body
    result = await verimend_tools.read_latest_run(_settings())
    assert result == {"url": URL, "run": body}
    assert [r.url.path for r in fake.requests] == ["/runs/latest"]


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "content",
    [
        b"",
        b"<html>oops</html>",
        b'{"id": 7, "sta',
        b"null",
        b"[1, 2]",
        b'"text"',
        b'{"precision": NaN}',
        b'{"precision": Infinity}',
        b'{"precision": -Infinity}',
        b'{"precision": 1e400}',
        b'{"precision": -1e400}',
        b'{"nested": {"values": [1.5, 1e999]}}',
    ],
    ids=[
        "empty", "html", "truncated", "null", "list", "string", "nan", "inf", "neg_inf",
        "overflow", "neg_overflow", "nested_overflow",
    ],
)
async def test_status_200_that_is_not_a_json_object_is_malformed(
    fake: FakeVerimend, content: bytes
) -> None:
    fake.content = content
    assert await verimend_tools.read_latest_run(_settings()) == {"error": "malformed", "url": URL}


@pytest.mark.asyncio
async def test_status_404_is_http_status_not_zero_runs(fake: FakeVerimend) -> None:
    fake.status = 404
    fake.body = {"detail": "no run recorded"}
    assert await verimend_tools.read_latest_run(_settings()) == {
        "error": "http_status",
        "status_code": 404,
        "url": URL,
    }


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "exc",
    [httpx.ConnectError("refused secret-detail"), httpx.ReadTimeout("timed out secret-detail")],
    ids=["connect", "timeout"],
)
async def test_status_unreachable_carries_no_exception_text(
    fake: FakeVerimend, exc: Exception
) -> None:
    fake.raise_error = exc
    result = await verimend_tools.read_latest_run(_settings())
    assert result == {"error": "unreachable", "url": URL}
    assert "secret-detail" not in json.dumps(result)


@pytest.mark.asyncio
async def test_status_empty_url_is_not_configured(fake: FakeVerimend) -> None:
    result = await verimend_tools.read_latest_run(_settings(board_verimend_url=""))
    assert result == {"error": "not_configured"}
    assert fake.requests == []


# --- registration: only on the authenticated instance ----------------------------


def _set_auth_env(monkeypatch: pytest.MonkeyPatch, tmp_path: Any, *, authenticated: bool) -> None:
    monkeypatch.delenv("GITHUB_MCP_PAT", raising=False)
    if authenticated:
        monkeypatch.delenv("MAGICKIT_AUTH_DISABLED", raising=False)
        monkeypatch.setenv("GOOGLE_OAUTH_CLIENT_ID", "client-id")
        monkeypatch.setenv("GOOGLE_OAUTH_CLIENT_SECRET", "client-secret")
        monkeypatch.setenv("GOOGLE_OAUTH_BASE_URL", "http://localhost")
        monkeypatch.setenv("JWT_SIGNING_KEY", secrets.token_hex(32))
        monkeypatch.setenv("MAGICKIT_OAUTH_STORAGE_DIR", str(tmp_path / "oauth"))
        monkeypatch.setenv("MAGICKIT_CONCLAIR_PRINCIPAL_SOCKET", "")
        # T-oauth-principal-allowlist: the in-memory client carries no token,
        # so stand in a listed principal for the entry check; the allowlist
        # file itself is real and read on every request.
        allowlist = tmp_path / "oauth-principals"
        allowlist.write_text("google:someone@example.com" + "\n", encoding="utf-8")
        monkeypatch.setenv("MAGICKIT_OAUTH_PRINCIPALS_FILE", str(allowlist))
        from magickit.mcp import principal_allowlist

        monkeypatch.setattr(principal_allowlist, "current_principal", lambda: "google:someone@example.com")
    else:
        monkeypatch.setenv("MAGICKIT_AUTH_DISABLED", "1")


@pytest.mark.asyncio
@pytest.mark.parametrize("authenticated", [True, False], ids=["oauth", "auth_disabled"])
async def test_tool_exists_only_on_the_authenticated_instance(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Any, authenticated: bool
) -> None:
    """The production ``create_mcp_server()``; the final registered set is what is
    checked, so a second registration through a shared path would also fail this."""
    from magickit import config

    _set_auth_env(monkeypatch, tmp_path, authenticated=authenticated)
    import magickit

    config.get_settings.cache_clear()
    # Keep whatever server module an earlier test imported, and put it back
    # afterwards (module and package attribute), so later tests keep one
    # identity for magickit.mcp_server (PR #184 gate Obj-4).
    saved_module = sys.modules.pop("magickit.mcp_server", None)
    had_attr = hasattr(magickit, "mcp_server")
    saved_attr = getattr(magickit, "mcp_server", None)
    try:
        mcp = importlib.import_module("magickit.mcp_server").mcp
        assert (mcp.auth is not None) is authenticated
        async with Client(mcp) as c:
            names = {t.name for t in await c.list_tools()}
        assert "service_health" in names  # the server did build
        assert (verimend_tools.TOOL_NAME in names) is authenticated
    finally:
        sys.modules.pop("magickit.mcp_server", None)
        if saved_module is not None:
            sys.modules["magickit.mcp_server"] = saved_module
        if had_attr:
            magickit.mcp_server = saved_attr  # type: ignore[attr-defined]
        elif hasattr(magickit, "mcp_server"):
            delattr(magickit, "mcp_server")
        config.get_settings.cache_clear()
