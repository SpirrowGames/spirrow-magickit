"""HTTP ``GET /api/tierc-rules`` and MCP ``get_tierc_rules`` (msg-2476 §5 T4, T6, T10, T12)."""

from __future__ import annotations

from pathlib import Path

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from fastmcp import Client, FastMCP

from magickit.auth.middleware import AuthMiddleware
from magickit.config import Settings
from magickit.mcp.tools import tierc_rules as tool
from magickit.web import tierc_rules as web
from tests.unit.test_tierc_rules_source import RULES_PATH, V1, Docs, _git


def _settings(docs_dir: str, **kw: str) -> Settings:
    return Settings(tierc_docs_dir=docs_dir, **kw)


def _client(monkeypatch, settings: Settings, *, auth_enabled: bool = False) -> TestClient:
    monkeypatch.setattr(web, "get_settings", lambda: settings)
    app = FastAPI()
    app.state.auth_enabled = auth_enabled
    app.include_router(web.router)
    return TestClient(app)


async def _mcp_call(settings: Settings, **args: str) -> dict:
    mcp = FastMCP(name="t")
    tool.register_tools(mcp, settings)
    async with Client(mcp) as c:
        out = await c.call_tool("get_tierc_rules", args)
    return out.structured_content


@pytest.fixture
def docs(tmp_path: Path) -> Docs:
    d = Docs(tmp_path / "repos")
    d.commit(V1)
    d.clone_checkout()
    return d


# T12 / T1 over the wire -----------------------------------------------------


async def test_mcp_and_http_return_the_same_body(docs: Docs, monkeypatch) -> None:
    s = _settings(str(docs.checkout))
    http = _client(monkeypatch, s).get("/api/tierc-rules")
    assert http.status_code == 200
    mcp = await _mcp_call(s)
    assert http.json() == mcp
    assert mcp["content"] == V1
    assert mcp["path"] == RULES_PATH
    assert mcp["commit_sha"] == _git(docs.checkout, "rev-parse", "origin/main")


async def test_past_commit_over_both(docs: Docs, monkeypatch) -> None:
    c1 = _git(docs.checkout, "rev-parse", "origin/main")
    docs.commit("v2\n")
    docs.sync()
    s = _settings(str(docs.checkout))
    http = _client(monkeypatch, s).get("/api/tierc-rules", params={"commit": c1})
    assert http.status_code == 200
    assert http.json()["content"] == V1
    assert (await _mcp_call(s, commit=c1))["content"] == V1


# T4 / T9 over the wire ------------------------------------------------------


async def test_unavailable_is_503_and_mcp_error(monkeypatch) -> None:
    s = _settings("")
    r = _client(monkeypatch, s).get("/api/tierc-rules")
    assert r.status_code == 503
    assert r.json() == {"error_type": "TierCRulesUnavailable", "error": "not_configured"}
    assert await _mcp_call(s) == {"error_type": "TierCRulesUnavailable", "error": "not_configured"}


async def test_commit_rejections(docs: Docs, monkeypatch) -> None:
    s = _settings(str(docs.checkout))
    c = _client(monkeypatch, s)
    r = c.get("/api/tierc-rules", params={"commit": "abc1234"})
    assert (r.status_code, r.json()["error"]) == (400, "malformed_commit")
    r = c.get("/api/tierc-rules", params={"commit": "0" * 40})
    assert (r.status_code, r.json()["error"]) == (404, "commit_not_on_ref")
    out = await _mcp_call(s, commit="0" * 40)
    assert out == {"error_type": "TierCRulesCommitRejected", "error": "commit_not_on_ref"}


# T10 over the wire ----------------------------------------------------------


async def test_error_responses_carry_no_host_values(tmp_path: Path, monkeypatch) -> None:
    s = _settings(str(tmp_path / "HOSTPATH-marker"), tierc_docs_ref="REFMARKER/main")
    r = _client(monkeypatch, s).get("/api/tierc-rules")
    assert r.status_code == 503
    out = await _mcp_call(s)
    for text in (r.text, repr(out)):
        assert "HOSTPATH-marker" not in text
        assert "REFMARKER" not in text
        assert str(tmp_path) not in text


# T6 -------------------------------------------------------------------------


def test_http_requires_auth(docs: Docs, monkeypatch) -> None:
    c = _client(monkeypatch, _settings(str(docs.checkout)), auth_enabled=True)
    r = c.get("/api/tierc-rules")
    assert r.status_code == 401
    assert "content" not in r.text


def test_path_is_not_public() -> None:
    mw = AuthMiddleware.__new__(AuthMiddleware)
    assert not mw._is_public_path("/api/tierc-rules")
    assert "/api/tierc-rules" not in AuthMiddleware.PUBLIC_PATHS


def test_route_is_mounted_in_the_app() -> None:
    from magickit.main import create_app

    paths = {getattr(r, "path", None) for r in create_app().routes}
    assert "/api/tierc-rules" in paths


def test_docstring_carries_the_client_guidance() -> None:
    mcp = FastMCP(name="t")
    tool.register_tools(mcp, Settings())
    import asyncio

    tools = asyncio.run(mcp.get_tools())
    desc = tools["get_tierc_rules"].description or ""
    assert "Do not summarise or copy the rules" in desc
    assert "(commit_sha, sha256)" in desc
