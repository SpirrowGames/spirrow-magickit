"""A factory-built UDS adapter driven through a real MCP SSE session.

T-magickit-asserts-prismind-principal Q-1, PR gate round 1 objection 4: the
adapter's UDS ``_get_session`` branch is exercised end to end -- the real SDK
``sse_client`` (endpoint announcement, initialize POST, tool call) and the
real low-level MCP server over ``SseServerTransport`` -- through the
peer-checked transport.

What is substituted, and only this: the raw sockets. This suite must also
run on hosts without ``AF_UNIX``, so the backend that opens the raw socket
(``prismind_transport._default_inner_backend``) dials a loopback TCP server
instead of the Unix socket path, and the peer uid is read through a stub of
``prismind_transport.read_peer_uid``. ``PeerCheckedBackend`` itself, the
transport, the client factory and the adapter are the shipped ones; the
real ``SO_PEERCRED`` read is covered by
tests/unit/test_prismind_transport.py::test_real_socket_peer_check.
"""

from __future__ import annotations

import asyncio
import socket

import httpcore
import mcp.types as types
import pytest
import uvicorn
from mcp.server.lowlevel import Server
from mcp.server.sse import SseServerTransport
from starlette.applications import Starlette
from starlette.responses import Response
from starlette.routing import Mount, Route

from magickit.adapters import mcp_base as mcp_base_mod
from magickit.adapters import prismind as prismind_mod
from magickit.adapters import prismind_transport as pt
from magickit.adapters.prismind import PRINCIPAL_META_KEY, REQUEST_ID_META_KEY
from magickit.adapters.prismind_factory import call_auth_for_principal, prismind_adapter
from magickit.adapters.prismind_transport import PrismindPeerMismatch
from magickit.config import Settings

SOCK_PATH = "/run/prismind/principal.sock"
PEER_UID = 4242


def _app(posts: list[bytes], metas: list[dict]) -> Starlette:
    server: Server = Server("fake-prismind")

    @server.list_tools()
    async def _list_tools() -> list[types.Tool]:
        return [types.Tool(name="echo", description="", inputSchema={"type": "object"})]

    @server.call_tool()
    async def _call_tool(name: str, arguments: dict) -> list[types.TextContent]:
        meta = server.request_context.meta
        metas.append(meta.model_dump(exclude_none=True) if meta is not None else {})
        return [types.TextContent(type="text", text="pong")]

    sse = SseServerTransport("/messages/")

    async def handle_sse(request):
        async with sse.connect_sse(request.scope, request.receive, request._send) as (r, w):
            await server.run(r, w, server.create_initialization_options())
        return Response()

    async def handle_post(scope, receive, send):
        posts.append(b"post")

        async def send_and_close(message):
            # Every POST gets its own socket, so each one is peer-checked
            # (the tool POST included, not only the first).
            if message["type"] == "http.response.start":
                message = {**message, "headers": [*message.get("headers", []), (b"connection", b"close")]}
            await send(message)

        await sse.handle_post_message(scope, receive, send_and_close)

    return Starlette(
        routes=[
            Route("/sse", endpoint=handle_sse, methods=["GET"]),
            Mount("/messages/", app=handle_post),
        ]
    )


class _LoopbackInner(httpcore.AsyncNetworkBackend):
    """Opens each "Unix socket" as a loopback TCP connection to the fixture."""

    def __init__(self, port: int) -> None:
        from httpcore._backends.auto import AutoBackend

        self._real = AutoBackend()
        self._port = port
        self.unix_paths: list[str] = []
        self.tcp_requests = 0

    async def connect_unix_socket(self, path, timeout=None, socket_options=None):
        self.unix_paths.append(path)
        return await self._real.connect_tcp("127.0.0.1", self._port, timeout=timeout)

    async def connect_tcp(self, *a, **kw):  # pragma: no cover - must not be reached
        self.tcp_requests += 1
        raise AssertionError("the adapter asked for a TCP connection")

    async def sleep(self, seconds):
        await self._real.sleep(seconds)


@pytest.fixture
async def fixture_server():
    posts: list[bytes] = []
    #: The ``_meta`` of every ``tools/call`` the fixture server received.
    metas: list[dict] = []
    sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    sock.bind(("127.0.0.1", 0))
    port = sock.getsockname()[1]
    config = uvicorn.Config(
        _app(posts, metas), log_level="warning", lifespan="off", timeout_graceful_shutdown=1
    )
    srv = uvicorn.Server(config)
    task = asyncio.create_task(srv.serve(sockets=[sock]))
    for _ in range(500):
        if srv.started:
            break
        await asyncio.sleep(0.01)
    assert srv.started
    try:
        yield port, posts, metas
    finally:
        srv.should_exit = True
        await asyncio.wait_for(task, 10)
        sock.close()


@pytest.fixture
def log(monkeypatch) -> list[str]:
    outcomes: list[str] = []

    def info(event: str, **kw) -> None:
        if event == "prismind.call":
            outcomes.append(kw.get("outcome"))

    monkeypatch.setattr(prismind_mod.logger, "info", info)
    return outcomes


def _uds_adapter(monkeypatch, port: int, uids: list[int]):
    inner = _LoopbackInner(port)
    monkeypatch.setattr(pt, "_default_inner_backend", lambda: inner)
    seen: list[int] = []

    def reader(sock) -> int:
        uid = uids[min(len(seen), len(uids) - 1)]
        seen.append(uid)
        return uid

    monkeypatch.setattr(pt, "read_peer_uid", reader)
    settings = Settings(
        prismind_endpoint=f"uds:{SOCK_PATH}", prismind_peer_uid=PEER_UID, prismind_timeout=3
    )
    # #202: a UDS call without a principal is refused before any socket, so
    # the session runs with a bound principal.
    auth = call_auth_for_principal("google:a@example.com", {"google:a@example.com": "alice"})
    adapter = prismind_adapter(settings, auth)
    assert adapter.endpoint.is_uds
    return adapter, inner, seen


async def test_factory_built_uds_adapter_runs_a_session_over_checked_sockets(
    monkeypatch, fixture_server
):
    port, posts, metas = fixture_server
    adapter, inner, seen = _uds_adapter(monkeypatch, port, [PEER_UID])

    result = await asyncio.wait_for(adapter.call_tool("echo", {}), 15)

    assert result == "pong"
    # The SSE GET and at least one POST, each on its own socket, all opened
    # through the Unix-socket path and all peer-checked; never TCP.
    assert len(inner.unix_paths) >= 2
    assert set(inner.unix_paths) == {SOCK_PATH}
    assert len(seen) == len(inner.unix_paths)
    assert inner.tcp_requests == 0
    assert posts  # initialize, initialized and tools/call arrived as POSTs
    # #202: over the real SSE transport the server sees the principal in
    # ``_meta`` and nothing else Magickit did not build.
    assert len(metas) == 1
    assert metas[0][PRINCIPAL_META_KEY] == "alice"
    assert set(metas[0]) == {PRINCIPAL_META_KEY, REQUEST_ID_META_KEY}


async def test_sent_logged_once_after_the_tool_post_is_written(monkeypatch, fixture_server, log):
    port, _posts, metas = fixture_server
    adapter, _inner, _seen = _uds_adapter(monkeypatch, port, [PEER_UID])

    await asyncio.wait_for(adapter.call_tool("echo", {}), 15)

    assert log == ["attempted", "sent"]
    assert len(metas) == 1


async def test_tool_post_refused_after_initialize_is_not_logged_sent(
    monkeypatch, fixture_server, log
):
    """r2 Obj-2-1 on #202: initialize succeeds, then the tools/call POST's
    own socket fails the peer check. No tool-request byte left Magickit, so
    the log has no ``sent``."""
    port, posts, metas = fixture_server
    adapter, inner, seen = _uds_adapter(monkeypatch, port, [PEER_UID])

    def reader(sock) -> int:
        # initialize and notifications/initialized arrived: refuse the next socket.
        uid = 1234 if len(posts) >= 2 else PEER_UID
        seen.append(uid)
        return uid

    monkeypatch.setattr(pt, "read_peer_uid", reader)

    with pytest.raises(PrismindPeerMismatch):
        await asyncio.wait_for(adapter.call_tool("echo", {}), 15)

    assert len(posts) == 2  # the session initialized; the tool POST never arrived
    assert seen[-1] == 1234
    assert metas == []
    assert log == ["attempted", "peer_mismatch"]
    assert inner.tcp_requests == 0


def _links(exc: BaseException) -> list[BaseException]:
    out = list(getattr(exc, "exceptions", ()))
    out += [e for e in (exc.__cause__, exc.__context__) if e is not None]
    return out


def _assert_acyclic(exc: BaseException) -> None:
    """No exception reaches itself through causes, contexts or group members."""
    on_path: set[int] = set()

    def visit(e: BaseException) -> None:
        assert id(e) not in on_path, f"cyclic exception graph at {e!r}"
        on_path.add(id(e))
        for sub in _links(e):
            visit(sub)
        on_path.discard(id(e))

    visit(exc)


def _chain(exc: BaseException):
    """Every exception reachable from ``exc``; call _assert_acyclic first."""
    yield exc
    for sub in _links(exc):
        yield from _chain(sub)


async def test_mismatched_post_peer_sends_no_post(monkeypatch, fixture_server):
    """The GET's socket passes; the POST's socket has the wrong peer.

    The session ends with ``PrismindPeerMismatch`` itself -- not the test's
    watchdog timeout, not a cancellation, and well before the 3 s
    ``sse_read_timeout`` (the SDK's POST writer swallows the error; the
    adapter's mismatch hook is what ends the session).
    """
    port, posts, _ = fixture_server
    adapter, inner, seen = _uds_adapter(monkeypatch, port, [PEER_UID, 1234])

    loop = asyncio.get_running_loop()
    started = loop.time()
    with pytest.raises(PrismindPeerMismatch) as excinfo:
        await asyncio.wait_for(adapter.call_tool("echo", {}), 15)
    elapsed = loop.time() - started

    assert "1234" in str(excinfo.value)
    _assert_acyclic(excinfo.value)
    assert not any(
        isinstance(e, (TimeoutError, asyncio.CancelledError)) for e in _chain(excinfo.value)
    )
    assert elapsed < 2.5
    assert seen[:2] == [PEER_UID, 1234]  # the POST socket was checked and refused
    assert posts == []  # not one POST reached the server
    assert inner.tcp_requests == 0


async def test_mismatch_is_raised_as_peer_mismatch_on_the_get(monkeypatch, fixture_server):
    port, posts, _ = fixture_server
    adapter, inner, _seen = _uds_adapter(monkeypatch, port, [1234])

    with pytest.raises(PrismindPeerMismatch) as excinfo:
        await asyncio.wait_for(adapter.call_tool("echo", {}), 15)

    _assert_acyclic(excinfo.value)
    assert "1234" in str(excinfo.value)
    assert posts == []
    assert inner.tcp_requests == 0


async def test_unreadable_peer_on_the_get_keeps_its_cause(monkeypatch, fixture_server):
    """A credential read that fails on the GET ends the session with
    PrismindPeerMismatch whose chain still reaches the original OSError,
    and the chain is acyclic (PR-gate round 2 objection 2)."""
    port, posts, _ = fixture_server
    adapter, inner, _seen = _uds_adapter(monkeypatch, port, [PEER_UID])

    def reader(sock) -> int:
        raise OSError("SO_PEERCRED unavailable")

    monkeypatch.setattr(pt, "read_peer_uid", reader)

    with pytest.raises(PrismindPeerMismatch) as excinfo:
        await asyncio.wait_for(adapter.call_tool("echo", {}), 15)

    _assert_acyclic(excinfo.value)
    causes = []
    e: BaseException | None = excinfo.value
    while e is not None:
        causes.append(e)
        e = e.__cause__
    assert any(isinstance(c, OSError) and "SO_PEERCRED" in str(c) for c in causes)
    assert posts == []
    assert inner.tcp_requests == 0


def _group_leaves(exc: BaseException) -> list[BaseException]:
    """The non-group exceptions reached by unwrapping exception groups only.

    Causes and contexts are not followed: a leaf is what was actually raised,
    so ``RuntimeError("cleanup failed") from error`` is a RuntimeError leaf.
    """
    if isinstance(exc, BaseExceptionGroup):
        out: list[BaseException] = []
        for sub in exc.exceptions:
            out += _group_leaves(sub)
        return out
    return [exc]


class _FailingUnixInner(httpcore.AsyncNetworkBackend):
    """Every "Unix socket" connect fails with the injected error."""

    def __init__(self, error: OSError) -> None:
        self._error = error
        self.unix_paths: list[str] = []
        self.tcp_requests = 0

    async def connect_unix_socket(self, path, timeout=None, socket_options=None):
        self.unix_paths.append(path)
        raise self._error

    async def connect_tcp(self, *a, **kw):  # pragma: no cover - must not be reached
        self.tcp_requests += 1
        raise AssertionError("the adapter asked for a TCP connection")

    async def sleep(self, seconds):
        await asyncio.sleep(seconds)


@pytest.mark.parametrize(
    "error",
    [
        FileNotFoundError(2, "No such file or directory", SOCK_PATH),
        ConnectionRefusedError(111, "Connection refused"),
    ],
    ids=["socket_missing", "connection_refused"],
)
async def test_failed_uds_connect_does_not_fall_back_to_tcp(monkeypatch, error):
    """Q-2d: the UDS connect itself fails, and no TCP connection follows.

    T-magickit-asserts-prismind-principal msg-3070 forbids a TCP fallback.
    Both TCP routes are watched (round 28 Obj-28-1): the inner backend's
    ``connect_tcp`` (a TCP dial inside the UDS transport) and the base
    adapter's TCP ``sse_client`` (a separate TCP client built after the
    failure). The injected error must be what ended the call (Obj-28-2): the
    outward exception is the injected error itself, or exception groups
    whose every leaf is that same object (anyio's task group wraps it), so
    a refusal before any connect, or a different exception raised after it
    (``RuntimeError(...) from error`` included), fails the leaf check
    (PR #220 gate round 1). Retrying the same UDS endpoint is not
    forbidden, so only "at least one UDS attempt, every one to SOCK_PATH"
    is asserted (Obj-28-3).
    """
    inner = _FailingUnixInner(error)
    monkeypatch.setattr(pt, "_default_inner_backend", lambda: inner)
    monkeypatch.setattr(pt, "read_peer_uid", lambda sock: PEER_UID)
    tcp_clients: list[str] = []

    def tcp_sse_client(url, *a, **kw):
        tcp_clients.append(url)
        raise AssertionError("the adapter built a TCP client")

    monkeypatch.setattr(mcp_base_mod, "sse_client", tcp_sse_client)
    settings = Settings(
        prismind_endpoint=f"uds:{SOCK_PATH}", prismind_peer_uid=PEER_UID, prismind_timeout=3
    )
    auth = call_auth_for_principal("google:a@example.com", {"google:a@example.com": "alice"})
    adapter = prismind_adapter(settings, auth)
    assert adapter.endpoint.is_uds

    with pytest.raises(BaseException) as excinfo:
        await asyncio.wait_for(adapter.call_tool("echo", {}), 15)

    _assert_acyclic(excinfo.value)
    leaves = _group_leaves(excinfo.value)
    assert leaves and all(leaf is error for leaf in leaves), excinfo.value
    assert inner.unix_paths and all(path == SOCK_PATH for path in inner.unix_paths)
    assert inner.tcp_requests == 0
    assert tcp_clients == []
