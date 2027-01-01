"""T-chatroom-relay-authenticated-post: Magickit side of the relay contract."""

from __future__ import annotations

import inspect
import json
from types import SimpleNamespace
from typing import Any

import httpx
import pytest
from fastmcp import Client, FastMCP
from fastmcp.exceptions import ToolError
from mcp.shared.exceptions import McpError

from magickit.adapters.chatroom import ChatroomAdapter, PrincipalSurfaceUnavailable
from magickit.config import Settings
from magickit.core import chatroom_relay as core
from magickit.mcp.tools import chatroom_relay as tool

RELAY = "google:relay@example.com"


def _settings(**kw: Any) -> Settings:
    base = {"chatroom_relay_principal": RELAY, "conclair_principal_socket": ""}
    base.update(kw)
    return Settings(**base)


def _token(email: str | None, verified: Any = True) -> SimpleNamespace:
    return SimpleNamespace(
        claims={"email": email, "google_user_data": {"verified_email": verified}}
    )


# --- identifiers (Obj-1-5 / Obj-2-1) ---------------------------------------

BAD_SUFFIXES = ["\n", "\r\n", "\r"]


@pytest.mark.parametrize("kind,good", [("name", "T-example"), ("head", "msg-12")])
def test_identifier_accepts_plain(kind: str, good: str) -> None:
    assert core.identifier_representable(good, kind=kind)


@pytest.mark.parametrize("kind,base", [("name", "T-example"), ("head", "msg-12")])
@pytest.mark.parametrize(
    "mutate",
    [
        lambda b: b + "\n",
        lambda b: b + "\r\n",
        lambda b: b[:3] + "\n" + b[3:],
        lambda b: b + "-->",
        lambda b: b + " x",
        lambda b: b + "١",  # Arabic-Indic digit one
        lambda b: "",
    ],
)
def test_identifier_rejects_line_breaks_and_lookalikes(kind: str, base: str, mutate: Any) -> None:
    assert not core.identifier_representable(mutate(base), kind=kind)


def test_identifier_rejects_non_str() -> None:
    assert not core.identifier_representable(None, kind="name")
    assert not core.identifier_representable(12, kind="head")


def test_name_length_bound() -> None:
    assert core.identifier_representable("a" * 200, kind="name")
    assert not core.identifier_representable("a" * 201, kind="name")


# --- request checks ----------------------------------------------------------

def _req(**kw: Any) -> dict[str, Any]:
    base = dict(
        origin_project="spirrow-magickit",
        origin_thread="T-origin",
        head_msg_id="msg-7",
        persona="Bohr",
        target="T-target",
        content="hello",
    )
    base.update(kw)
    return base


def test_request_check_passes_plain() -> None:
    assert core.check_relay_request(**_req()) is None


@pytest.mark.parametrize(
    "field", ["origin_project", "origin_thread", "head_msg_id", "persona", "target"]
)
@pytest.mark.parametrize("suffix", ["\n", "\r\n", " -->"])
def test_request_check_identifier_each_field(field: str, suffix: str) -> None:
    req = _req()
    req[field] = req[field] + suffix
    err = core.check_relay_request(**req)
    assert err is not None
    assert err["error_type"] == "RelayIdentifierNotRepresentable"
    assert err["details"]["field"] == field


@pytest.mark.parametrize("persona", ["bohr", "BOHR", "Heisenberg", "Einstein", "Bohr_"])
def test_request_check_persona_exact_bohr_only(persona: str) -> None:
    err = core.check_relay_request(**_req(persona=persona))
    assert err is not None and err["error_type"] == "RelayRoleNotAllowed"


@pytest.mark.parametrize("content", ["x mindwire:relay y", "<!-- MindWire:Relay -->"])
def test_request_check_marker_case_insensitive(content: str) -> None:
    err = core.check_relay_request(**_req(content=content))
    assert err is not None and err["error_type"] == "RelayMarkerInBody"


# --- target grammar (X-1 / X-3) ----------------------------------------------

@pytest.mark.parametrize(
    "target",
    ["T-target", "spirrow-conclair/T-target", "a/b", "p" * 200 + "/T-x",
     "spirrow.x_y-z/" + "t" * 200],
)
def test_target_grammar(target: str) -> None:
    assert core.target_representable(target)
    assert core.check_relay_request(**_req(target=target)) is None


@pytest.mark.parametrize(
    "target",
    ["/T-x", "p/", "/", "p/a/b", "p//b", "-p/T-x", ".p/T-x", "p q/T-x",
     "p" * 201 + "/T-x", "p/" + "t" * 201, "p/T-x\n", "p\n/T-x", "p/T-x\r",
     "p/T-x -->", "", "p/\u0661", None, 3],
)
def test_target_grammar_refuses(target: Any) -> None:
    assert not core.target_representable(target)
    if isinstance(target, str):
        err = core.check_relay_request(**_req(target=target))
        assert err is not None
        assert err["error_type"] == "RelayIdentifierNotRepresentable"
        assert err["details"]["field"] == "target"


# --- response check (X-9) -----------------------------------------------------

# Shared rejection examples with mindwire #754's response check (advisory 3):
# missing, not a str, trailing newline, non-ASCII digits, other shapes.
MALFORMED_SUCCESS = [
    {},
    # gate round 1 advisory 4: an error_type that is not a non-empty str is
    # not a refusal, so it cannot carry a success past the msg_id check.
    {"error_type": None, "ok": True},
    {"error_type": "", "ok": True},
    {"error_type": 1, "ok": True},
    {"target": "T-x"},
    {"msg_id": None},
    {"msg_id": 9},
    {"msg_id": ["msg-9"]},
    {"msg_id": ""},
    {"msg_id": "msg-9\n"},
    {"msg_id": "msg-9\r"},
    {"msg_id": " msg-9"},
    {"msg_id": "msg-"},
    {"msg_id": "msg-\u0669"},
    {"msg_id": "MSG-9"},
    {"msg_id": "msg-9a"},
    {"msg_id": "m-9"},
    None,
    "msg-9",
    ["msg-9"],
]


@pytest.mark.parametrize("out", MALFORMED_SUCCESS)
def test_response_check_refuses_malformed(out: Any) -> None:
    err = core.check_relay_response(out)
    assert err is not None and err["error_type"] == "RelayResponseMalformed"


@pytest.mark.parametrize(
    "out",
    [{"msg_id": "msg-9"}, {"msg_id": "msg-0012", "target": "p/T"},
     {"error_type": "RelayStaleHead", "error": "stale"}],
)
def test_response_check_passes_good_and_errors(out: Any) -> None:
    assert core.check_relay_response(out) is None


# --- principal ---------------------------------------------------------------

def test_principal_requires_verified_email() -> None:
    assert core.principal_from_access_token(_token("a@b.c")) == "google:a@b.c"
    assert core.principal_from_access_token(_token("a@b.c", verified=False)) is None
    assert core.principal_from_access_token(_token("a@b.c", verified="true")) is None
    assert core.principal_from_access_token(_token(None)) is None
    assert core.principal_from_access_token(_token("  ")) is None
    assert core.principal_from_access_token(None) is None
    assert core.principal_from_access_token(SimpleNamespace(claims=None)) is None


# --- M-4 scope ---------------------------------------------------------------

@pytest.mark.parametrize(
    "name",
    ["chatroom_post_message", "chatroom_get_thread", "github", "deploy_approve",
     "identity_claim_list"],
)
def test_scope_relay_principal_confined(name: str) -> None:
    assert tool.relay_scope_refusal(tool_name=name, principal=RELAY, relay_principal=RELAY)
    assert (
        tool.relay_scope_refusal(
            tool_name=core.RELAY_TOOL_NAME, principal=RELAY, relay_principal=RELAY
        )
        is None
    )


@pytest.mark.parametrize(
    "name", ["identity_claim", "identity_claim_lookup", "identity_heartbeat",
             "identity_release"]
)
def test_scope_relay_principal_may_call_claim_tools(name: str) -> None:
    from magickit.identity_claim.tools import RELAY_CLAIM_TOOLS

    assert name in RELAY_CLAIM_TOOLS and len(RELAY_CLAIM_TOOLS) == 4
    assert tool.relay_scope_refusal(tool_name=name, principal=RELAY, relay_principal=RELAY) is None
    # Other callers keep every claim tool, as before.
    for other in (None, "google:someone@example.com"):
        assert tool.relay_scope_refusal(
            tool_name=name, principal=other, relay_principal=RELAY) is None


@pytest.mark.parametrize("principal", [None, "google:someone@example.com"])
@pytest.mark.parametrize("configured", ["", RELAY])
def test_scope_relay_tool_open_to_others(principal: str | None, configured: str) -> None:
    """msg-365: the relay tool is no longer refused to other callers."""
    for name in (core.RELAY_TOOL_NAME, "chatroom_post_message"):
        assert tool.relay_scope_refusal(
            tool_name=name, principal=principal, relay_principal=configured
        ) is None


async def test_middleware_enforces_scope(monkeypatch: pytest.MonkeyPatch) -> None:
    mcp = FastMCP("t")

    @mcp.tool()
    def other() -> str:
        return "ok"

    @mcp.resource("test://r")
    def res() -> str:
        return "resource-ok"

    @mcp.prompt()
    def pr() -> str:
        return "prompt-ok"

    tool.register_scope_middleware(mcp, _settings())
    tool.register_tools(mcp, _settings())
    state: dict[str, str | None] = {"p": RELAY}
    monkeypatch.setattr(tool, "current_principal", lambda: state["p"])

    async with Client(mcp) as c:
        # relay principal: tools other than the relay, resources and prompts
        with pytest.raises(ToolError):
            await c.call_tool("other", {})
        with pytest.raises(McpError, match="may not read resources"):
            await c.read_resource("test://r")
        with pytest.raises(McpError, match="may not fetch prompts"):
            await c.get_prompt("pr")
        # ordinary principal and no principal keep all three and, since
        # msg-365, the relay tool too (it reaches the unset principal surface)
        for p in ("google:human@example.com", None):
            state["p"] = p
            assert (await c.call_tool("other", {})).data == "ok"
            assert (await c.read_resource("test://r"))[0].text == "resource-ok"
            assert (await c.get_prompt("pr")).messages[0].content.text == "prompt-ok"
            out = (await c.call_tool(core.RELAY_TOOL_NAME, _req())).data
            assert out["error_type"] == "RelayPrincipalSurfaceUnavailable"


# --- adapter routing -----------------------------------------------------------

def _recorder() -> tuple[list[httpx.Request], httpx.MockTransport]:
    seen: list[httpx.Request] = []

    def handler(req: httpx.Request) -> httpx.Response:
        seen.append(req)
        return httpx.Response(200, json={"msg_id": "msg-9"})

    return seen, httpx.MockTransport(handler)


async def test_write_routing_by_principal() -> None:
    tcp_seen, tcp = _recorder()
    uds_seen, uds = _recorder()
    a = ChatroomAdapter("http://tcp", principal_transport=uds)
    a._client = httpx.AsyncClient(transport=tcp, base_url="http://tcp")
    kw = dict(project="p", thread_id="T-1", type="report", author="Bohr", content="c")

    await a.post_message(**kw)
    assert len(tcp_seen) == 1 and not uds_seen
    assert "authenticated_principal" not in json.loads(tcp_seen[0].content)

    await a.post_message(**kw, authenticated_principal="google:x@y.z")
    assert len(tcp_seen) == 1 and len(uds_seen) == 1
    body = json.loads(uds_seen[0].content)
    assert body["authenticated_principal"] == "google:x@y.z"
    # ADR-09 D-4: the principal is never written into author.
    assert body["author"] == "Bohr"

    await a.open_thread(
        project="p", thread_id="T-2", title="t", owner="Bohr", propose_content="c",
        authenticated_principal="google:x@y.z",
    )
    await a.close_thread(
        project="p", thread_id="T-2", summary_content="s", author="Bohr",
        authenticated_principal="google:x@y.z",
    )
    assert len(uds_seen) == 3 and len(tcp_seen) == 1
    await a.close()


async def test_principal_write_without_socket_refused() -> None:
    tcp_seen, tcp = _recorder()
    a = ChatroomAdapter("http://tcp")
    a._client = httpx.AsyncClient(transport=tcp, base_url="http://tcp")
    out = await a.post_message(
        project="p", thread_id="T-1", type="report", author="Bohr", content="c",
        authenticated_principal="google:x@y.z",
    )
    assert out["error_type"] == "PrincipalSurfaceUnavailable"
    out = await a.open_thread(
        project="p", thread_id="T-2", title="t", owner="Bohr", propose_content="c",
        authenticated_principal="tailnet:x@y.z",
    )
    assert out["error_type"] == "PrincipalSurfaceUnavailable"
    out = await a.close_thread(
        project="p", thread_id="T-2", summary_content="s", author="Bohr",
        authenticated_principal="tailnet:x@y.z",
    )
    assert out["error_type"] == "PrincipalSurfaceUnavailable"
    with pytest.raises(PrincipalSurfaceUnavailable):
        await a.relay_post(**_relay_adapter_kw())
    assert not tcp_seen
    await a.close()


def _relay_adapter_kw() -> dict[str, Any]:
    r = _req()
    return {**r, "authenticated_principal": RELAY}


async def test_relay_post_wire_contract() -> None:
    uds_seen, uds = _recorder()
    a = ChatroomAdapter("http://tcp", principal_transport=uds)
    await a.relay_post(**_relay_adapter_kw())
    (req,) = uds_seen
    assert req.method == "POST"
    assert req.url.path == "/v1/projects/spirrow-magickit/threads/T-origin/relay"
    assert json.loads(req.content) == {
        "head_msg_id": "msg-7",
        "persona": "Bohr",
        "target": "T-target",
        "content": "hello",
        "authenticated_principal": RELAY,
    }
    await a.close()


async def test_relay_post_wire_contract_without_principal() -> None:
    uds_seen, uds = _recorder()
    a = ChatroomAdapter("http://tcp", principal_transport=uds)
    await a.relay_post(**{**_relay_adapter_kw(), "authenticated_principal": None,
                          "target": "spirrow-conclair/T-target"})
    (req,) = uds_seen
    assert req.url.path == "/v1/projects/spirrow-magickit/threads/T-origin/relay"
    body = json.loads(req.content)
    assert "authenticated_principal" not in body
    assert body["target"] == "spirrow-conclair/T-target"
    await a.close()


# --- tool body -------------------------------------------------------------------

async def test_relay_tool_refuses_before_conclair() -> None:
    uds_seen, uds = _recorder()
    a = ChatroomAdapter("http://tcp", principal_transport=uds)
    s = _settings()
    for req, expected in [
        (_req(persona="Heisenberg"), "RelayRoleNotAllowed"),
        (_req(target="T-x\n"), "RelayIdentifierNotRepresentable"),
        (_req(target="p/a/b"), "RelayIdentifierNotRepresentable"),
        (_req(content="mindwire:relay"), "RelayMarkerInBody"),
    ]:
        out = await tool.relay_post(s, principal=RELAY, adapter=a, **req)
        assert out["error_type"] == expected
    assert not uds_seen
    # msg-365: no principal check -- any principal, or none, and an empty
    # chatroom_relay_principal all reach Conclair.
    for settings, principal in [
        (s, RELAY),
        (s, "google:other@example.com"),
        (_settings(chatroom_relay_principal=""), RELAY),
    ]:
        out = await tool.relay_post(settings, principal=principal, adapter=a, **_req())
        assert out == {"msg_id": "msg-9"}
    assert len(uds_seen) == 3
    assert all(json.loads(r.content)["authenticated_principal"] for r in uds_seen)
    await a.close()


async def test_relay_tool_unauthenticated_omits_principal() -> None:
    uds_seen, uds = _recorder()
    a = ChatroomAdapter("http://tcp", principal_transport=uds)
    out = await tool.relay_post(
        _settings(), principal=None, adapter=a, **_req(target="spirrow-conclair/T-target")
    )
    assert out == {"msg_id": "msg-9"}
    (req,) = uds_seen
    assert "authenticated_principal" not in json.loads(req.content)
    await a.close()


@pytest.mark.parametrize("answer", [{"ok": True}, {"msg_id": "msg-9\n"}, {"msg_id": 9}])
async def test_relay_tool_malformed_success_is_an_error(answer: Any) -> None:
    def handler(req: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json=answer)

    a = ChatroomAdapter("http://tcp", principal_transport=httpx.MockTransport(handler))
    out = await tool.relay_post(_settings(), principal=RELAY, adapter=a, **_req())
    assert out["error_type"] == "RelayResponseMalformed"
    await a.close()


async def test_relay_tool_without_socket_reports() -> None:
    out = await tool.relay_post(_settings(), principal=RELAY, **_req())
    assert out["error_type"] == "RelayPrincipalSurfaceUnavailable"


async def test_relay_conclair_refusal_passes_through() -> None:
    def handler(req: httpx.Request) -> httpx.Response:
        return httpx.Response(409, json={"error_type": "RelayStaleHead", "error": "stale"})

    a = ChatroomAdapter("http://tcp", principal_transport=httpx.MockTransport(handler))
    out = await tool.relay_post(_settings(), principal=RELAY, adapter=a, **_req())
    assert out["error_type"] == "RelayStaleHead"
    await a.close()


def test_tool_has_no_principal_argument() -> None:
    """The principal is never taken from an argument (v3 Obj-1-8 invariant)."""
    mcp = FastMCP("t")
    tool.register_tools(mcp, _settings())
    # That the tool reads the principal from the request's token is checked
    # at runtime in test_chatroom_relay_auth_integration.py.
    params = inspect.signature(tool.relay_post).parameters
    assert "principal" in params  # internal seam only; the MCP tool below has none
    import asyncio

    t = asyncio.run(mcp.get_tool(core.RELAY_TOOL_NAME))
    assert "principal" not in t.parameters["properties"]
    assert "authenticated_principal" not in t.parameters["properties"]


# Registration is checked at runtime against the production server in
# tests/unit/test_chatroom_relay_auth_integration.py
# (::test_relay_credential_reaches_relay_tool_only and
# ::test_tailnet_instance_has_relay_tool_without_middleware).


# --- principal on the existing write paths (M-2) -------------------------------

def test_current_principal_none_without_token(monkeypatch: pytest.MonkeyPatch) -> None:
    """The tailnet instance has no access token, so its writes carry none."""
    monkeypatch.setattr(tool, "get_access_token", lambda: None)
    assert tool.current_principal() is None
    monkeypatch.setattr(tool, "get_access_token", lambda: _token("a@b.c"))
    assert tool.current_principal() == "google:a@b.c"


def test_mcp_adapter_factory_carries_socket(monkeypatch: pytest.MonkeyPatch) -> None:
    """The adapter every MCP chatroom write uses is built with the configured
    principal socket, and with none when it is unset. That each write hands it
    the token-derived principal is checked at runtime in
    tests/unit/test_chatroom_relay_auth_integration.py::test_mcp_writes_forward_token_principal.
    """
    from magickit.mcp.tools import chatroom as ch

    monkeypatch.setattr(ch, "_settings", _settings(conclair_principal_socket="/run/c.sock"))
    assert ch._adapter().principal_socket == "/run/c.sock"
    monkeypatch.setattr(ch, "_settings", _settings())
    assert ch._adapter().principal_socket is None


def test_dashboard_principal() -> None:
    from starlette.requests import Request

    from magickit.web.identity import dashboard_principal

    def req(headers: dict[str, str]) -> Request:
        raw = [(k.lower().encode(), v.encode()) for k, v in headers.items()]
        return Request({"type": "http", "headers": raw})

    assert dashboard_principal(req({"Tailscale-User-Login": "Someone@Example.com"})) == (
        "tailnet:someone@example.com"
    )
    assert dashboard_principal(req({})) is None
    assert dashboard_principal(req({"Tailscale-User-Login": "  "})) is None


@pytest.mark.parametrize(
    "headers,expected",
    [({"Tailscale-User-Login": "someone@example.com"}, "tailnet:someone@example.com"), ({}, None)],
)
async def test_dashboard_close_forwards_principal(headers: dict[str, str], expected: Any) -> None:
    from unittest.mock import AsyncMock, patch

    from magickit.main import create_app
    from magickit.mcp.tools import chatroom as chatroom_tools

    chatroom_tools.configure(Settings())
    adapter = AsyncMock()
    adapter.close_thread.return_value = {"thread": {"status": "resolved"}}
    gate = AsyncMock(return_value=chatroom_tools._RoleDecision(error=None, role=None))
    policy = AsyncMock(return_value={"action": "proceed", "content": "done"})
    try:
        with (
            patch.object(chatroom_tools, "_check_close_permitted", gate),
            patch.object(chatroom_tools, "_enforce_close_policies", policy),
            patch.object(chatroom_tools, "_adapter", return_value=adapter),
        ):
            async with httpx.AsyncClient(
                transport=httpx.ASGITransport(app=create_app()), base_url="http://testserver"
            ) as client:
                await client.post(
                    "/ui/projects/p/threads/T-x/close",
                    data={"author": "human", "summary_content": "done",
                          "authenticated_principal": "tailnet:forged@evil.example"},
                    headers=headers,
                )
    finally:
        chatroom_tools._settings = None
    kwargs = adapter.close_thread.call_args.kwargs
    # The form field is ignored: the principal comes from the proxy header only.
    assert kwargs["authenticated_principal"] == expected
    assert kwargs["author"] == "human"
