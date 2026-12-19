"""Q-1: the principal Magickit asserts over Prismind's socket.

T-magickit-asserts-prismind-principal r1-r6 (msg-3118 .. msg-3129). The
wire tests drive the real SDK ``ClientSession`` (the adapter's own session
code, including ``initialize``) against a real low-level MCP server over
memory streams, recording every message the client puts on the wire. Only
the socket under the session is replaced (``PrismindAdapter._uds_streams``);
the socket and its peer check are covered by ``test_prismind_transport.py``.
"""

from __future__ import annotations

import asyncio
import uuid
from contextlib import asynccontextmanager
from typing import Any

import anyio
import httpx
import pytest
from fastmcp import Client, FastMCP
from fastmcp.exceptions import ToolError
from mcp import ClientSession
from mcp import types
from mcp.server.lowlevel import Server
from mcp.shared.memory import create_client_server_memory_streams
from pydantic_core import PydanticSerializationError

from magickit.adapters import prismind as prismind_mod
from magickit.adapters.mcp_base import MCPBaseAdapter
from magickit.adapters.prismind import (
    PRINCIPAL_META_KEY,
    REQUEST_ID_META_KEY,
    PrismindAdapter,
    PrismindDynamicCallRefused,
    PrismindPrincipalRefused,
    uds_call_refusal,
)
from magickit.adapters.prismind_factory import PrismindCallAuth
from magickit.adapters.prismind_transport import PrismindEndpoint, PrismindPeerMismatch
from magickit.mcp.prismind_meta_guard import PrismindReservedMetaMiddleware

UDS = PrismindEndpoint(kind="uds", target="/run/spirrow-prismind/principal.sock", peer_uid=999)
TOOLS = ("echo", "fail", "search_knowledge", "add_knowledge", "list_projects")


def _auth(user: str) -> PrismindCallAuth:
    return PrismindCallAuth(principal=f"google:{user}@example.com", principal_kind="oauth", user=user)


def _uds(auth: PrismindCallAuth | None) -> PrismindAdapter:
    return PrismindAdapter(sse_url="http://prismind", endpoint=UDS, auth=auth)


def _tcp() -> PrismindAdapter:
    return PrismindAdapter(sse_url="http://localhost:8112")


class _TapWrite:
    """The client's write stream, recording each message before it leaves."""

    def __init__(self, inner: Any, record: list, calls: list, written: Any = None) -> None:
        self._inner = inner
        self._record = record
        self._calls = calls
        self._written = written

    async def send(self, item: Any) -> None:
        root = item.message.root
        method = getattr(root, "method", None)
        if method is not None:
            params = getattr(root, "params", None) or {}
            self._record.append((method, params.get("_meta")))
            if method == "tools/call":
                # One message's own arguments and _meta, kept as a pair.
                self._calls.append((params.get("arguments") or {}, params.get("_meta")))
        await self._inner.send(item)
        if self._written is not None:
            # Stands in for the transport: the POST sse_client would write.
            body = item.message.model_dump(by_alias=True, mode="json", exclude_none=True)
            self._written(httpx.Request("POST", "http://prismind/messages/", json=body))

    async def aclose(self) -> None:
        await self._inner.aclose()

    async def __aenter__(self) -> "_TapWrite":
        await self._inner.__aenter__()
        return self

    async def __aexit__(self, *exc: Any) -> Any:
        return await self._inner.__aexit__(*exc)

    def __getattr__(self, name: str) -> Any:
        return getattr(self._inner, name)


class FakePrismind:
    """A real low-level MCP server; records the wire, connections and tool calls."""

    def __init__(self) -> None:
        self.wire: list[tuple[str, dict[str, Any] | None]] = []
        self.calls: list[tuple[dict[str, Any], dict[str, Any] | None]] = []
        self.connections = 0
        self.tool_calls: list[tuple[str, dict[str, Any]]] = []
        server: Server = Server("fake-prismind")

        @server.list_tools()
        async def _list() -> list[types.Tool]:
            return [
                types.Tool(name=n, description=n, inputSchema={"type": "object"})
                for n in TOOLS
            ]

        @server.call_tool(validate_input=False)
        async def _call(name: str, arguments: dict[str, Any]) -> list[types.TextContent]:
            self.tool_calls.append((name, dict(arguments)))
            if name == "fail":
                # The low-level server answers a raised error with
                # CallToolResult(isError=True) -- Obj-6-1's fixture kind.
                raise ValueError("tool failed")
            return [types.TextContent(type="text", text='{"success": true}')]

        self.server = server

    def methods(self) -> list[str]:
        return [m for m, _ in self.wire]

    @asynccontextmanager
    async def streams(self, written: Any = None):
        """Stands in for ``_uds_streams`` / one connection."""
        self.connections += 1
        async with create_client_server_memory_streams() as (client, server_streams):
            async with anyio.create_task_group() as tg:
                tg.start_soon(
                    lambda: self.server.run(
                        server_streams[0],
                        server_streams[1],
                        self.server.create_initialization_options(),
                        raise_exceptions=True,
                    )
                )
                yield client[0], _TapWrite(client[1], self.wire, self.calls, written)
                tg.cancel_scope.cancel()

    @asynccontextmanager
    async def session(self, _adapter: Any = None):
        """Stands in for ``MCPBaseAdapter._get_session`` (TCP)."""
        async with self.streams() as (read, write):
            async with ClientSession(read, write) as session:
                await session.initialize()
                yield session


@pytest.fixture
def fake(monkeypatch) -> FakePrismind:
    f = FakePrismind()
    monkeypatch.setattr(PrismindAdapter, "_uds_streams", lambda self, hook, written=None: f.streams(written))
    monkeypatch.setattr(MCPBaseAdapter, "_get_session", lambda self: f.session(self))
    return f


@pytest.fixture
def log(monkeypatch) -> list[dict[str, Any]]:
    lines: list[dict[str, Any]] = []

    def info(event: str, **kw: Any) -> None:
        if event == "prismind.call":
            lines.append(kw)

    monkeypatch.setattr(prismind_mod.logger, "info", info)
    return lines


def _no_prismind_keys(meta: dict[str, Any] | None) -> bool:
    return not any(k.startswith("prismind/") for k in (meta or {}))


# --- the check itself -------------------------------------------------------


@pytest.mark.parametrize(
    ("name", "arguments", "auth", "reason"),
    [
        ("upsert_identity", {"user": "alice"}, _auth("alice"), "identity_write_refused"),
        ("echo", {"_meta": {"x": 1}}, _auth("alice"), "reserved_argument"),
        ("echo", {PRINCIPAL_META_KEY: "alice"}, _auth("alice"), "reserved_argument"),
        ("echo", {"prismind/anything": 1}, _auth("alice"), "reserved_argument"),
        ("echo", {}, None, "principal_required"),
        ("list_projects", {}, None, "principal_required"),
        ("echo", {"user": "mallory"}, _auth("alice"), "user_mismatch"),
        ("echo", {"user": ""}, _auth("alice"), "user_mismatch"),
        ("echo", {"user": "alice"}, _auth("alice"), None),
        ("echo", {"project": "p"}, _auth("alice"), None),
    ],
)
def test_refusal_reasons(name, arguments, auth, reason):
    refusal = uds_call_refusal(name, arguments, auth)
    assert (refusal.reason if refusal else None) == reason


def test_non_string_argument_name_is_named_as_such():
    refusal = uds_call_refusal("echo", {1: "x"}, _auth("alice"))
    assert refusal is not None and refusal.reason == "reserved_argument"
    assert "is not a string" in str(refusal)


# --- wire transcripts (r6 Obj-5-1 (a)-(e)) -----------------------------------


async def test_wire_a_uncached_tool_call(fake):
    await _uds(_auth("alice")).call_tool("echo", {"user": "alice", "q": "x"})
    assert fake.methods() == [
        "initialize",
        "notifications/initialized",
        "tools/call",
        "tools/list",
    ]
    for method, meta in fake.wire:
        if method == "tools/call":
            assert meta[PRINCIPAL_META_KEY] == "alice"
            uuid.UUID(meta[REQUEST_ID_META_KEY])
            assert set(meta) == {PRINCIPAL_META_KEY, REQUEST_ID_META_KEY}
        else:
            assert _no_prismind_keys(meta), method
    assert fake.tool_calls == [("echo", {"user": "alice", "q": "x"})]


async def test_wire_b_health_check(fake):
    assert await _uds(None).health_check() is True
    assert fake.methods() == ["initialize", "notifications/initialized", "tools/list"]
    assert all(_no_prismind_keys(meta) for _, meta in fake.wire)


async def test_wire_c_capability_probe(fake):
    schemas = await _uds(None).get_tool_schemas()
    assert {s["name"] for s in schemas} == set(TOOLS)
    assert fake.methods() == ["initialize", "notifications/initialized", "tools/list"]
    assert all(_no_prismind_keys(meta) for _, meta in fake.wire)


async def test_wire_d_no_principal_opens_no_connection(fake, log):
    adapter = _uds(None)
    with pytest.raises(PrismindPrincipalRefused) as e:
        await adapter.call_tool("echo", {})
    assert e.value.reason == "principal_required"
    # A wrapper (``_call_tool_safe``) refuses the same way.
    with pytest.raises(RuntimeError, match="principal_required"):
        await adapter.get_progress(project="p")
    assert fake.connections == 0
    assert fake.wire == [] and fake.tool_calls == []
    assert [line["outcome"] for line in log] == [
        "attempted",
        "refused_locally",
        "attempted",
        "refused_locally",
    ]


async def test_wire_e_is_error_result_fetches_no_schema(fake):
    result = await _uds(_auth("alice")).call_tool("fail", {})
    assert result["error_type"] == "UpstreamValidationError"
    assert fake.methods() == ["initialize", "notifications/initialized", "tools/call"]
    assert fake.wire[2][1][PRINCIPAL_META_KEY] == "alice"


# --- injection (r2 Obj-1-7 (a)-(c)) ------------------------------------------


async def test_injection_a_correct_user_forged_meta(fake):
    adapter = _uds(_auth("alice"))
    for args in (
        {"user": "alice", "_meta": {PRINCIPAL_META_KEY: "victim"}},
        {"user": "alice", PRINCIPAL_META_KEY: "victim"},
    ):
        with pytest.raises(PrismindPrincipalRefused) as e:
            await adapter.call_tool("echo", args)
        assert e.value.reason == "reserved_argument"
    assert fake.connections == 0 and fake.tool_calls == []


async def test_injection_b_forged_user(fake):
    with pytest.raises(PrismindPrincipalRefused) as e:
        await _uds(_auth("alice")).call_tool("get_identity", {"user": "victim"})
    assert e.value.reason == "user_mismatch"
    assert fake.connections == 0 and fake.tool_calls == []


async def test_injection_c_legitimate_call_carries_only_built_meta(fake):
    await _uds(_auth("alice")).call_tool("echo", {"user": "alice"})
    calls = [(m, meta) for m, meta in fake.wire if m == "tools/call"]
    assert len(calls) == 1
    meta = calls[0][1]
    assert set(meta) == {PRINCIPAL_META_KEY, REQUEST_ID_META_KEY}
    assert meta[PRINCIPAL_META_KEY] == "alice"
    assert fake.tool_calls == [("echo", {"user": "alice"})]


# --- concurrency (r2 Obj-1-8) -------------------------------------------------


async def test_concurrent_principals_then_unauthenticated(fake):
    a, b = _uds(_auth("alice")), _uds(_auth("bob"))
    await asyncio.gather(
        *(a.call_tool("echo", {"n": i, "who": "alice"}) for i in range(3)),
        *(b.call_tool("echo", {"n": i, "who": "bob"}) for i in range(3)),
    )
    connections = fake.connections
    with pytest.raises(PrismindPrincipalRefused):
        await _uds(None).call_tool("echo", {"who": "nobody"})
    assert fake.connections == connections
    # The memory server sees each tools/call with its own _meta; pair each
    # wire tools/call with the tool call the server ran, in order per session.
    sent = [meta for m, meta in fake.wire if m == "tools/call"]
    assert len(sent) == 6
    ran = [args["who"] for _, args in fake.tool_calls]
    assert sorted(ran) == ["alice"] * 3 + ["bob"] * 3
    assert len({meta[REQUEST_ID_META_KEY] for meta in sent}) == 6
    # r1 Obj-1-3 on #202: each request's own arguments and principal match.
    assert len(fake.calls) == 6
    for args, meta in fake.calls:
        assert args["who"] == meta[PRINCIPAL_META_KEY]


async def test_each_session_carries_its_own_principal(fake, monkeypatch):
    """Per connection, the principal on the wire is that adapter's own."""
    per_conn: list[list[tuple[str, dict[str, Any] | None]]] = []
    original = fake.streams

    @asynccontextmanager
    async def streams(written):
        fake.wire = []
        per_conn.append(fake.wire)
        async with original(written) as rw:
            yield rw

    monkeypatch.setattr(PrismindAdapter, "_uds_streams", lambda self, hook, written=None: streams(written))
    for user in ("alice", "bob", "alice"):
        await _uds(_auth(user)).call_tool("echo", {"user": user})
    users = [
        meta[PRINCIPAL_META_KEY]
        for conn in per_conn
        for m, meta in conn
        if m == "tools/call"
    ]
    assert users == ["alice", "bob", "alice"]


async def test_arguments_mutated_during_session_open_are_not_sent(fake, monkeypatch):
    """r1 Obj-1-1 on #202: the checked snapshot is what is sent."""
    args: dict[str, Any] = {"user": "alice"}

    @asynccontextmanager
    async def mutating(written):
        args["user"] = "victim"
        args["prismind/principal_user"] = "victim"
        async with fake.streams(written) as rw:
            yield rw

    monkeypatch.setattr(PrismindAdapter, "_uds_streams", lambda self, hook, written=None: mutating(written))
    await _uds(_auth("alice")).call_tool("echo", args)
    assert fake.tool_calls == [("echo", {"user": "alice"})]
    assert [a for a, _ in fake.calls] == [{"user": "alice"}]


async def test_sent_not_logged_when_serialization_fails(fake, log):
    """r1 Obj-1-2 on #202: ``sent`` only once the tools/call was written.

    The session initialized, and the failure is the tools/call's own
    serialization error (r2 advisory on #202), not some earlier failure.
    """
    with pytest.raises(Exception) as excinfo:
        await _uds(_auth("alice")).call_tool("echo", {"x": object()})
    leaves: list[BaseException] = []
    stack: list[BaseException] = [excinfo.value]
    while stack:
        e = stack.pop()
        subs = getattr(e, "exceptions", None)
        stack.extend(subs) if subs else leaves.append(e)
    assert [type(e) for e in leaves] == [PydanticSerializationError]
    assert fake.methods() == ["initialize", "notifications/initialized"]
    assert [line["outcome"] for line in log] == ["attempted"]
    assert fake.calls == [] and fake.tool_calls == []


# --- TCP mode and other adapters (r2 Obj-1-6, r3 Obj-2-2) ---------------------


async def test_tcp_sends_no_meta(fake, log):
    await _tcp().call_tool("echo", {"user": "anyone", "_meta": "kept-as-before"})
    calls = [meta for m, meta in fake.wire if m == "tools/call"]
    assert calls == [None]
    assert fake.tool_calls == [("echo", {"user": "anyone", "_meta": "kept-as-before"})]
    assert log == [
        {"tool": "echo", "entry_point": prismind_mod._entry_point, "transport": "tcp", "principal_kind": "none"}
    ]


async def test_tcp_batch_and_getattr_as_before(fake):
    adapter = _tcp()
    results = await adapter.batch_call([("echo", {"n": 1}), ("echo", {"n": 2})])
    assert results == ['{"success": true}', '{"success": true}']
    assert await adapter.echo(n=3) == '{"success": true}'


class _OtherAdapter(MCPBaseAdapter):
    async def health_check(self) -> bool:
        return True


async def test_other_adapter_still_passes_meta_argument(fake):
    await _OtherAdapter("http://other").call_tool("echo", {"_meta": {"k": 1}})
    assert fake.tool_calls == [("echo", {"_meta": {"k": 1}})]


# --- dynamic paths and identity writes (r4 §2.2, r1 §3-8) ---------------------


async def test_uds_batch_refused_even_when_valid(fake):
    with pytest.raises(PrismindPrincipalRefused) as e:
        await _uds(_auth("alice")).batch_call(
            [("echo", {"user": "alice"}), ("list_projects", {})]
        )
    assert e.value.reason == "batch_refused"
    assert fake.connections == 0 and fake.tool_calls == []


async def test_uds_getattr_refused(fake):
    adapter = _uds(_auth("alice"))
    with pytest.raises(PrismindDynamicCallRefused):
        adapter.not_a_prismind_method  # noqa: B018
    assert getattr(adapter, "not_a_prismind_method", None) is None
    # ``call()`` stays and goes through the checked call_tool.
    await adapter.call("echo", user="alice")
    with pytest.raises(PrismindPrincipalRefused):
        await adapter.call("echo", user="mallory")
    assert fake.tool_calls == [("echo", {"user": "alice"})]


async def test_uds_upsert_identity_refused(fake, log):
    adapter = _uds(_auth("alice"))
    with pytest.raises(PrismindPrincipalRefused) as e:
        await adapter.upsert_identity("Heisenberg", "main-chain", ["implementer"], user="alice")
    assert e.value.reason == "identity_write_refused"
    assert [(x["outcome"], x["reason"]) for x in log] == [("refused_locally", "identity_write_refused")]
    with pytest.raises(PrismindPrincipalRefused):
        await adapter.call_tool("upsert_identity", {"identity_name": "x"})
    assert fake.connections == 0 and fake.tool_calls == []


# --- the evidence log (r2 Obj-1-13, r4 §2.3) ----------------------------------


async def test_log_never_carries_arguments(fake, log):
    secret = "s3cret-argument-value"
    await _uds(_auth("alice")).call_tool("echo", {"user": "alice", "q": secret})
    with pytest.raises(PrismindPrincipalRefused):
        await _uds(_auth("alice")).call_tool("echo", {"user": secret})
    assert [line["outcome"] for line in log] == [
        "attempted",
        "sent",
        "attempted",
        "refused_locally",
    ]
    assert log[3]["reason"] == "user_mismatch"
    assert len({line["request_id"] for line in log[:2]}) == 1
    sent_id = log[1]["request_id"]
    assert [meta[REQUEST_ID_META_KEY] for m, meta in fake.wire if m == "tools/call"] == [sent_id]
    for line in log:
        assert secret not in repr(line)
        assert set(line) <= {
            "tool", "entry_point", "transport", "principal_kind", "outcome", "request_id", "reason"
        }
        assert line["principal_kind"] == "oauth"


async def test_peer_mismatch_logged_and_raised(monkeypatch, log):
    """The backend reports the refused socket through #204's hook; the
    session raises a fresh ``PrismindPeerMismatch`` and the call logs it."""

    @asynccontextmanager
    async def mismatched(hook):
        try:
            raise PrismindPeerMismatch("peer uid 1000 is not 999")
        except PrismindPeerMismatch as e:
            hook(e)
            raise ExceptionGroup("sse", [e]) from None
        yield  # pragma: no cover

    monkeypatch.setattr(PrismindAdapter, "_uds_streams", lambda self, hook, written=None: mismatched(hook))
    with pytest.raises(PrismindPeerMismatch):
        await _uds(_auth("alice")).call_tool("echo", {})
    # The socket failed before a session existed, so nothing was "sent".
    assert [line["outcome"] for line in log] == ["attempted", "peer_mismatch"]


# --- inbound reserved _meta (r1 §3-6) -----------------------------------------


def _server(ran: list[str]) -> FastMCP:
    mcp = FastMCP("t")
    mcp.add_middleware(PrismindReservedMetaMiddleware())

    @mcp.tool
    def ping() -> str:
        ran.append("ping")
        return "pong"

    return mcp


async def test_inbound_reserved_meta_refused():
    ran: list[str] = []
    async with Client(_server(ran)) as client:
        with pytest.raises(ToolError, match="reserved_meta"):
            await client.call_tool("ping", {}, meta={PRINCIPAL_META_KEY: "victim"})
        with pytest.raises(ToolError, match="reserved_meta"):
            await client.call_tool("ping", {}, meta={"prismind/request_id": "x"})
    assert ran == []


async def test_inbound_other_meta_allowed():
    ran: list[str] = []
    async with Client(_server(ran)) as client:
        await client.call_tool("ping", {}, meta={"other/key": 1})
        await client.call_tool("ping", {})
    assert ran == ["ping", "ping"]
