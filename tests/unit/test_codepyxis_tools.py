"""CodePyxis through Magickit (spirrow-codepyxis T-codepyxis-v1 stage 3).

- The seven tools: reads pass CodePyxis's body through; writes check the actor
  (human refused, role checked against the registry, unregistered refused) and
  name the entry they came through, with the verified principal on ``public``.
- Nothing a caller sends can change the request path.
- Failures come back as values with fixed categories.
- ``service_health``'s codepyxis item, over a real Unix socket too.
- Both production instances register all seven and send their own entry.
"""

from __future__ import annotations

import asyncio
import importlib
import json
import secrets
import sys
from pathlib import Path
from typing import Any
from unittest.mock import AsyncMock, MagicMock, patch

import httpx
import pytest
from fastmcp import Client, FastMCP

from magickit.config import Settings
from magickit.mcp.tools import chatroom as chatroom_tools
from magickit.mcp.tools import codepyxis
from magickit.mcp.tools import health as health_tools

SOCKET = "/run/codepyxis-test/codepyxis.sock"
PRINCIPAL = "google:someone@example.com"
REGISTRY = {
    "Bohr": ("proposer", "reviewer"),
    "Fermi": ("proposer", "reviewer"),
    "Einstein": ("naysayer",),
}
EVIDENCE = [
    {
        "source": "ue",
        "commit": "5.7.3",
        "path": "Engine/Source/Runtime/AIModule/Classes/BehaviorTree/BehaviorTree.h",
        "line_start": 15,
        "line_end": 27,
        "quote": "UCLASS(BlueprintType)",
    }
]


class FakeCodePyxis:
    def __init__(self) -> None:
        self.requests: list[httpx.Request] = []
        self.status = 200
        self.body: Any = {"ok": True, "added_later": [1, 2]}
        self.content: bytes | None = None
        self.raise_error: Exception | None = None

    def handler(self, request: httpx.Request) -> httpx.Response:
        self.requests.append(request)
        if self.raise_error is not None:
            raise self.raise_error
        if self.content is not None:
            return httpx.Response(self.status, content=self.content)
        return httpx.Response(self.status, json=self.body)

    @property
    def last(self) -> httpx.Request:
        assert self.requests, "no request reached CodePyxis"
        return self.requests[-1]

    def last_json(self) -> dict[str, Any]:
        return json.loads(self.last.content)


@pytest.fixture
def fake(monkeypatch: pytest.MonkeyPatch) -> FakeCodePyxis:
    fake = FakeCodePyxis()
    monkeypatch.setattr(codepyxis, "_transport", httpx.MockTransport(fake.handler))
    return fake


@pytest.fixture
def lookups(monkeypatch: pytest.MonkeyPatch) -> list[str]:
    """The identity registry the chatroom's role gate reads, as a table."""
    asked: list[str] = []

    async def lookup(name: str) -> chatroom_tools._IdentityLookup:
        asked.append(name)
        if name in REGISTRY:
            return chatroom_tools._IdentityLookup(
                unavailable_reason=None, found=True, allowed_roles=REGISTRY[name]
            )
        return chatroom_tools._IdentityLookup(unavailable_reason=None, found=False, allowed_roles=())

    monkeypatch.setattr(chatroom_tools, "_lookup_identity", lookup)
    return asked


@pytest.fixture
def principal(monkeypatch: pytest.MonkeyPatch) -> dict[str, str | None]:
    state: dict[str, str | None] = {"p": PRINCIPAL}
    monkeypatch.setattr(codepyxis, "current_principal", lambda: state["p"])
    return state


def _server(entry: str, **kw: Any) -> FastMCP:
    kw.setdefault("codepyxis_socket", SOCKET)
    mcp = FastMCP("test")
    codepyxis.register_tools(mcp, Settings(**kw), entry=entry)
    return mcp


async def _call(mcp: FastMCP, name: str, args: dict[str, Any]) -> dict[str, Any]:
    async with Client(mcp) as c:
        return (await c.call_tool(name, args)).data


def _actor(identity: str = "Bohr", role: str = "proposer") -> dict[str, str]:
    return {"identity": identity, "role": role, "embodiment": "web_ai_chat"}


ADD = {**_actor(), "question": "Where does a BT live?", "conclusion": "Two layers.", "evidence": EVIDENCE}
VERIFY = {**_actor("Fermi", "reviewer"), "finding_id": "F-1", "verdict": "verified", "note": "read it"}
FLAG = {**_actor("Fermi", "reviewer"), "finding_id": "F-1", "action": "raise", "reason": "stale?"}
WRITES = [("codepyxis_add_finding", ADD), ("codepyxis_verify_finding", VERIFY), ("codepyxis_flag_finding", FLAG)]


# --- reads ---------------------------------------------------------------------


@pytest.mark.asyncio
@pytest.mark.parametrize("entry", codepyxis.ENTRIES)
async def test_reads_pass_the_body_through_unchanged(fake: FakeCodePyxis, entry: str) -> None:
    mcp = _server(entry)
    out = await _call(
        mcp,
        "codepyxis_search",
        {"q": "UpdateAsset", "source": ["ue", "box3d"], "state": ["verified"], "version": "5.7.3", "limit": 5},
    )
    assert out == {"ok": True, "added_later": [1, 2]}
    req = fake.last
    assert (req.method, req.url.path) == ("GET", "/search")
    assert req.url.params.get_list("source") == ["ue", "box3d"]
    assert req.url.params.get_list("state") == ["verified"]
    assert req.url.params["q"] == "UpdateAsset"
    assert req.url.params["version"] == "5.7.3"
    assert req.url.params["limit"] == "5"
    assert req.url.params["verified_only"] == "false"

    await _call(mcp, "codepyxis_get_finding", {"finding_id": "F-12", "public_safe": True})
    assert (fake.last.url.path, fake.last.url.params["public_safe"]) == ("/findings/F-12", "true")
    await _call(mcp, "codepyxis_list_sources", {})
    assert fake.last.url.path == "/sources"
    await _call(mcp, "codepyxis_list_review_queue", {"limit": 7})
    assert (fake.last.url.path, fake.last.url.params["limit"]) == ("/review-queue", "7")
    # Reads name no entry: CodePyxis records writes, not reads.
    assert all(codepyxis.ENTRY_HEADER not in r.headers for r in fake.requests)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "finding_id", ["F-1/../../admin/sources", "1", "F-0", "F-01", "../x", "F-1?x=1", "F-1\n", "F-1#a", "f-1"]
)
@pytest.mark.parametrize(
    ("tool", "args"),
    [("codepyxis_get_finding", {}), ("codepyxis_verify_finding", VERIFY), ("codepyxis_flag_finding", FLAG)],
)
async def test_a_finding_id_other_than_F_n_is_refused_before_any_request(
    fake: FakeCodePyxis, lookups: list[str], principal: dict, finding_id: str, tool: str, args: dict
) -> None:
    out = await _call(_server("public"), tool, {**args, "finding_id": finding_id})
    assert out["error_type"] == "InvalidFindingId"
    assert fake.requests == []


# --- writes --------------------------------------------------------------------


@pytest.mark.asyncio
async def test_public_writes_carry_the_entry_and_the_verified_principal(
    fake: FakeCodePyxis, lookups: list[str], principal: dict
) -> None:
    mcp = _server("public")
    out = await _call(mcp, "codepyxis_add_finding", ADD)
    assert out == {"ok": True, "added_later": [1, 2]}
    req = fake.last
    assert (req.method, req.url.path) == ("POST", "/findings")
    assert req.headers[codepyxis.ENTRY_HEADER] == "public"
    assert req.headers[codepyxis.PRINCIPAL_HEADER] == PRINCIPAL
    assert fake.last_json() == {
        "question": "Where does a BT live?",
        "conclusion": "Two layers.",
        "evidence": EVIDENCE,
        "sources": [],
        "tags": [],
        "actor": _actor(),
    }

    await _call(mcp, "codepyxis_verify_finding", VERIFY)
    assert fake.last.url.path == "/findings/F-1/verify"
    assert fake.last_json() == {
        "verdict": "verified",
        "note": "read it",
        "evidence": [],
        "actor": _actor("Fermi", "reviewer"),
    }
    await _call(mcp, "codepyxis_flag_finding", {**FLAG, "action": "resolve", "reason": None, "dispute_id": 3})
    assert fake.last.url.path == "/findings/F-1/flag"
    assert fake.last_json() == {"action": "resolve", "dispute_id": 3, "actor": _actor("Fermi", "reviewer")}
    assert [r.headers[codepyxis.ENTRY_HEADER] for r in fake.requests] == ["public"] * 3
    assert [r.headers[codepyxis.PRINCIPAL_HEADER] for r in fake.requests] == [PRINCIPAL] * 3


@pytest.mark.asyncio
@pytest.mark.parametrize(("tool", "args"), WRITES)
async def test_tailnet_writes_name_the_tailnet_and_never_a_principal(
    fake: FakeCodePyxis, lookups: list[str], principal: dict, tool: str, args: dict
) -> None:
    # Even if a principal were somehow readable, the unauthenticated entry
    # does not pass one on: it authenticated no one.
    out = await _call(_server("tailnet"), tool, args)
    assert out == {"ok": True, "added_later": [1, 2]}
    assert fake.last.headers[codepyxis.ENTRY_HEADER] == "tailnet"
    assert codepyxis.PRINCIPAL_HEADER not in fake.last.headers


@pytest.mark.asyncio
@pytest.mark.parametrize(("tool", "args"), WRITES)
async def test_a_public_write_without_a_verified_principal_is_refused(
    fake: FakeCodePyxis, lookups: list[str], principal: dict, tool: str, args: dict
) -> None:
    principal["p"] = None
    out = await _call(_server("public"), tool, args)
    assert out["error_type"] == "PrincipalUnavailable"
    assert fake.requests == []


@pytest.mark.asyncio
@pytest.mark.parametrize("entry", codepyxis.ENTRIES)
@pytest.mark.parametrize("identity", ["human", "Human", " HUMAN "])
@pytest.mark.parametrize(("tool", "args"), WRITES)
async def test_human_never_writes_through_magickit(
    fake: FakeCodePyxis, lookups: list[str], principal: dict, entry: str, identity: str, tool: str, args: dict
) -> None:
    out = await _call(_server(entry), tool, {**args, "identity": identity, "role": "human"})
    assert out["error_type"] == "HumanWritesAreCliOnly"
    assert fake.requests == []
    assert lookups == []  # refused before the registry is asked


@pytest.mark.asyncio
@pytest.mark.parametrize(("tool", "args"), WRITES)
async def test_the_role_must_be_one_the_identity_may_take(
    fake: FakeCodePyxis, lookups: list[str], principal: dict, tool: str, args: dict
) -> None:
    out = await _call(_server("public"), tool, {**args, "identity": "Einstein", "role": "proposer"})
    assert out["error_type"] == "RoleNotAllowed"
    assert fake.requests == []
    # A role reserved for human is refused for anyone else, as in the chatroom.
    out = await _call(_server("public"), tool, {**args, "identity": "Bohr", "role": "human"})
    assert "error_type" in out
    assert fake.requests == []


@pytest.mark.asyncio
@pytest.mark.parametrize(("tool", "args"), WRITES)
async def test_an_identity_the_registry_does_not_know_is_refused(
    fake: FakeCodePyxis, lookups: list[str], principal: dict, tool: str, args: dict
) -> None:
    # Unlike a chatroom post (which drops the unchecked role and goes on),
    # CodePyxis stores the role, so the write stops here.
    out = await _call(_server("tailnet"), tool, {**args, "identity": "Nobody"})
    assert out["error_type"] == "IdentityNotRegistered"
    assert fake.requests == []
    assert lookups == ["Nobody"]


@pytest.mark.asyncio
@pytest.mark.parametrize(("tool", "args"), WRITES)
async def test_an_unreadable_registry_refuses_the_write(
    fake: FakeCodePyxis, principal: dict, monkeypatch: pytest.MonkeyPatch, tool: str, args: dict
) -> None:
    async def down(name: str) -> chatroom_tools._IdentityLookup:
        return chatroom_tools._IdentityLookup(unavailable_reason="prismind: timeout", found=False, allowed_roles=())

    monkeypatch.setattr(chatroom_tools, "_lookup_identity", down)
    out = await _call(_server("public"), tool, args)
    assert out["error_type"] == "RoleValidationUnavailableError"
    assert fake.requests == []


@pytest.mark.asyncio
@pytest.mark.parametrize("field", ["identity", "role", "embodiment"])
@pytest.mark.parametrize("value", ["", "   "])
async def test_an_empty_actor_field_is_refused(
    fake: FakeCodePyxis, lookups: list[str], principal: dict, field: str, value: str
) -> None:
    out = await _call(_server("public"), "codepyxis_add_finding", {**ADD, field: value})
    assert out["error_type"] == "ActorRequired"
    assert fake.requests == []


# --- failures --------------------------------------------------------------------


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("status", "body", "content", "expected_body"),
    [
        (403, {"error": "Forbidden", "message": "no", "details": {}}, None, {"error": "Forbidden", "message": "no", "details": {}}),
        (422, {"detail": [{"loc": ["body", "question"]}]}, None, {"detail": [{"loc": ["body", "question"]}]}),
        (500, None, b"<html>oops</html>", None),
        (500, None, b'"internal failure"', "internal failure"),
    ],
    ids=["store_error", "validation", "not_json", "json_string"],
)
async def test_a_refusal_comes_back_with_its_status_and_body(
    fake: FakeCodePyxis, lookups: list[str], principal: dict, status: int, body: Any, content: Any, expected_body: Any
) -> None:
    # Any decoded JSON value passes through as it was, a string included; a
    # body that does not decode as JSON becomes null (gate rounds 1-2 Obj-2).
    # A JSON / non-JSON rule, not a filter.
    fake.status, fake.body, fake.content = status, body, content
    out = await _call(_server("public"), "codepyxis_add_finding", ADD)
    assert out == {"error_type": "CodePyxisRefused", "status": status, "body": expected_body}


@pytest.mark.asyncio
async def test_a_success_that_is_not_a_json_object_is_malformed(fake: FakeCodePyxis) -> None:
    fake.body = ["not", "an", "object"]
    out = await _call(_server("tailnet"), "codepyxis_list_sources", {})
    assert out["error_type"] == "CodePyxisMalformed"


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
async def test_an_unreachable_socket_is_a_category_without_exception_text(
    fake: FakeCodePyxis, exc: Exception, category: str
) -> None:
    fake.raise_error = exc
    out = await _call(_server("tailnet"), "codepyxis_search", {"q": "x"})
    assert out == {"error_type": "CodePyxisUnavailable", "error": category}
    result = await codepyxis.check_health(Settings(codepyxis_socket=SOCKET))
    assert (result["status"], result["error"]) == ("error", category)
    assert "secret-detail" not in json.dumps(result)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("tool", "args"),
    [
        ("codepyxis_search", {"q": "x"}),
        ("codepyxis_get_finding", {"finding_id": "F-0"}),
        ("codepyxis_list_sources", {}),
        ("codepyxis_list_review_queue", {}),
        ("codepyxis_add_finding", ADD),
        ("codepyxis_add_finding", {**ADD, "identity": ""}),
        ("codepyxis_verify_finding", {**VERIFY, "finding_id": "F-0"}),
        ("codepyxis_flag_finding", FLAG),
    ],
)
async def test_an_empty_socket_answers_first(
    fake: FakeCodePyxis, principal: dict, monkeypatch: pytest.MonkeyPatch, tool: str, args: dict
) -> None:
    # Before the arguments, the registry and the principal (PR #189 gate
    # round 1 Obj-1): a disabled CodePyxis does not depend on Prismind.
    asked: list[str] = []

    async def down(name: str) -> chatroom_tools._IdentityLookup:
        asked.append(name)
        return chatroom_tools._IdentityLookup(unavailable_reason="prismind: timeout", found=False, allowed_roles=())

    monkeypatch.setattr(chatroom_tools, "_lookup_identity", down)
    principal["p"] = None
    out = await _call(_server("public", codepyxis_socket=""), tool, args)
    assert out["error_type"] == "CodePyxisNotConfigured"
    assert fake.requests == []
    assert asked == []
    assert (await codepyxis.check_health(Settings(codepyxis_socket="")))["status"] == "disabled"


def test_an_unknown_entry_is_refused_at_registration() -> None:
    with pytest.raises(ValueError, match="entry"):
        codepyxis.register_tools(FastMCP("t"), Settings(codepyxis_socket=SOCKET), entry="cli")


# --- service_health -----------------------------------------------------------------


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("status", "body", "expected"),
    [(200, {"status": "ok"}, "healthy"), (200, {"status": "degraded"}, "unhealthy"), (503, {"status": "ok"}, "unhealthy")],
    ids=["ok", "degraded", "503"],
)
async def test_health_is_healthy_only_for_200_and_ok(
    fake: FakeCodePyxis, status: int, body: dict, expected: str
) -> None:
    fake.status, fake.body = status, body
    result = await health_tools._check_codepyxis(Settings(codepyxis_socket=SOCKET))
    assert result["status"] == expected
    assert result["socket"] == SOCKET
    assert [r.url.path for r in fake.requests] == ["/health"]


@pytest.mark.asyncio
@pytest.mark.skipif(
    not hasattr(asyncio, "start_unix_server"),
    reason="no AF_UNIX server in asyncio on this platform (Windows); production is Linux",
)
async def test_health_over_a_real_unix_socket(tmp_path: Path) -> None:
    """The production transport (``uds=``), against a socket that answers HTTP."""
    path = str(tmp_path / "cpx.sock")
    seen: list[bytes] = []

    async def answer(reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        seen.append(await reader.readuntil(b"\r\n\r\n"))
        body = b'{"status": "ok", "service": "codepyxis"}'
        writer.write(
            b"HTTP/1.1 200 OK\r\nContent-Type: application/json\r\nContent-Length: "
            + str(len(body)).encode()
            + b"\r\nConnection: close\r\n\r\n"
            + body
        )
        await writer.drain()
        writer.close()

    server = await asyncio.start_unix_server(answer, path=path)
    try:
        assert codepyxis._transport is None
        result = await codepyxis.check_health(Settings(codepyxis_socket=path))
    finally:
        server.close()
        await server.wait_closed()
    assert result["status"] == "healthy", result
    assert seen and seen[0].startswith(b"GET /health HTTP/1.1")
    missing = await codepyxis.check_health(Settings(codepyxis_socket=str(tmp_path / "absent.sock")))
    assert (missing["status"], missing["error"]) == ("error", "connect_error")


def _registered_service_health():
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


async def _service_health(codepyxis_result: dict[str, Any]) -> dict[str, Any]:
    service_health = _registered_service_health()
    healthy = AsyncMock(return_value={"status": "healthy"})
    with (
        patch.object(health_tools, "_check_cognilens", healthy),
        patch.object(health_tools, "_check_prismind", healthy),
        patch.object(health_tools, "_check_lexora", healthy),
        patch.object(health_tools, "_check_conclair", healthy),
        patch.object(health_tools, "_check_github_mcp", healthy),
        patch.object(health_tools, "_check_verimend", healthy),
        patch.object(health_tools, "_check_codepyxis", AsyncMock(return_value=codepyxis_result)),
    ):
        return await service_health()


@pytest.mark.asyncio
async def test_codepyxis_down_alone_makes_the_whole_degraded() -> None:
    result = await _service_health({"status": "error", "error": "connect_error"})
    assert result["services"]["codepyxis"]["status"] == "error"
    assert result["status"] == "degraded"


@pytest.mark.asyncio
async def test_codepyxis_disabled_is_outside_the_ratio() -> None:
    result = await _service_health({"status": "disabled", "reason": "codepyxis.socket is empty"})
    assert result["services"]["codepyxis"]["status"] == "disabled"
    assert result["status"] == "healthy"


# --- configuration ------------------------------------------------------------------


def test_the_yaml_block_sets_the_socket(tmp_path: Path) -> None:
    cfg = tmp_path / "c.yaml"
    cfg.write_text('codepyxis:\n  socket: "/run/x/x.sock"\n  timeout: 7.5\n', encoding="utf-8")
    s = Settings.from_yaml(cfg)
    assert (s.codepyxis_socket, s.codepyxis_timeout) == ("/run/x/x.sock", 7.5)
    cfg.write_text("codepyxis:\n  socket: null\n", encoding="utf-8")
    assert Settings.from_yaml(cfg).codepyxis_socket == ""
    assert Settings().codepyxis_socket == ""


def test_the_shipped_config_points_at_the_production_socket() -> None:
    shipped = Path(__file__).resolve().parents[2] / "config" / "magickit_config.yaml"
    assert Settings.from_yaml(shipped).codepyxis_socket == "/run/codepyxis/codepyxis.sock"


# --- the production server, both instances -----------------------------------------


def _set_auth_env(monkeypatch: pytest.MonkeyPatch, tmp_path: Path, *, authenticated: bool) -> None:
    monkeypatch.delenv("GITHUB_MCP_PAT", raising=False)
    monkeypatch.setenv("MAGICKIT_CODEPYXIS_SOCKET", SOCKET)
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
        allowlist.write_text(PRINCIPAL + "\n", encoding="utf-8")
        monkeypatch.setenv("MAGICKIT_OAUTH_PRINCIPALS_FILE", str(allowlist))
        from magickit.mcp import principal_allowlist

        monkeypatch.setattr(principal_allowlist, "current_principal", lambda: PRINCIPAL)
    else:
        monkeypatch.setenv("MAGICKIT_AUTH_DISABLED", "1")


@pytest.mark.asyncio
@pytest.mark.parametrize(("authenticated", "entry"), [(True, "public"), (False, "tailnet")], ids=["oauth", "auth_disabled"])
async def test_both_instances_have_the_seven_tools_and_send_their_own_entry(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    fake: FakeCodePyxis,
    lookups: list[str],
    principal: dict,
    authenticated: bool,
    entry: str,
) -> None:
    """The production ``create_mcp_server()``, as test_verimend_tools does it."""
    from magickit import config

    _set_auth_env(monkeypatch, tmp_path, authenticated=authenticated)
    import magickit

    config.get_settings.cache_clear()
    saved_module = sys.modules.pop("magickit.mcp_server", None)
    had_attr = hasattr(magickit, "mcp_server")
    saved_attr = getattr(magickit, "mcp_server", None)
    try:
        mcp = importlib.import_module("magickit.mcp_server").mcp
        assert (mcp.auth is not None) is authenticated
        async with Client(mcp) as c:
            names = {t.name for t in await c.list_tools()}
            assert set(codepyxis.TOOL_NAMES) <= names
            out = (await c.call_tool("codepyxis_add_finding", ADD)).data
        assert out == {"ok": True, "added_later": [1, 2]}, out
        assert fake.last.headers[codepyxis.ENTRY_HEADER] == entry
        assert (codepyxis.PRINCIPAL_HEADER in fake.last.headers) is authenticated
    finally:
        sys.modules.pop("magickit.mcp_server", None)
        if saved_module is not None:
            sys.modules["magickit.mcp_server"] = saved_module
        if had_attr:
            magickit.mcp_server = saved_attr  # type: ignore[attr-defined]
        elif hasattr(magickit, "mcp_server"):
            delattr(magickit, "mcp_server")
        config.get_settings.cache_clear()
