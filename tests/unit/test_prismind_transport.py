"""Prismind UDS transport: endpoint resolution and the per-socket peer check.

T-magickit-asserts-prismind-principal Q-1 (r1 §3-1/§3-3, r2 Obj-1-5/1-6).
"""

from __future__ import annotations

import asyncio
import os
import socket
import tempfile

import httpcore
import httpx
import pytest

from magickit.adapters import prismind_transport as pt
from magickit.adapters.prismind_transport import (
    PeerCheckedBackend,
    PeerCheckedUDSTransport,
    PrismindConfigError,
    PrismindEndpoint,
    PrismindPeerMismatch,
    resolve_prismind_endpoint,
    uds_client_factory,
)


def _resolve(**kw):
    base = dict(
        prismind_endpoint="",
        prismind_url="http://localhost:8112",
        prismind_url_explicit=False,
        prismind_peer_uid=None,
        own_uid=1000,
    )
    base.update(kw)
    return resolve_prismind_endpoint(**base)


# --- resolution (r2 Obj-1-6) ----------------------------------------------


def test_resolve_unset_is_tcp_from_url():
    ep = _resolve(prismind_url_explicit=True)
    assert ep == PrismindEndpoint(kind="tcp", target="http://localhost:8112")
    assert ep.sse_url == "http://localhost:8112"


def test_resolve_tcp_same_as_url_ok():
    ep = _resolve(prismind_endpoint="tcp:http://localhost:8112", prismind_url_explicit=True)
    assert ep.kind == "tcp"


def test_resolve_tcp_conflicting_with_url_refused():
    with pytest.raises(PrismindConfigError):
        _resolve(prismind_endpoint="tcp:http://other:1", prismind_url_explicit=True)


def test_resolve_uds_with_explicit_url_refused():
    with pytest.raises(PrismindConfigError):
        _resolve(
            prismind_endpoint="uds:/run/p.sock",
            prismind_url_explicit=True,
            prismind_peer_uid=999,
        )


def test_resolve_uds_ok():
    ep = _resolve(prismind_endpoint="uds:/run/p.sock", prismind_peer_uid=999)
    assert ep == PrismindEndpoint(kind="uds", target="/run/p.sock", peer_uid=999)
    assert ep.sse_url == "http://prismind/sse"


@pytest.mark.parametrize("uid", [None, 0, 1000])
def test_resolve_uds_peer_uid_missing_root_or_self_refused(uid):
    with pytest.raises(PrismindConfigError):
        _resolve(prismind_endpoint="uds:/run/p.sock", prismind_peer_uid=uid)


@pytest.mark.parametrize("uid", [-1, -2, 2**32 - 1, 2**32, True])
def test_resolve_uds_peer_uid_outside_unsigned_range_refused(uid):
    """uid_t is unsigned; negative values and (uid_t)-1 are not uids."""
    with pytest.raises(PrismindConfigError):
        _resolve(prismind_endpoint="uds:/run/p.sock", prismind_peer_uid=uid)


@pytest.mark.parametrize("uid", [2**31 - 1, 2**31, 2**32 - 2])
def test_resolve_uds_peer_uid_high_unsigned_ok(uid):
    ep = _resolve(prismind_endpoint="uds:/run/p.sock", prismind_peer_uid=uid)
    assert ep.peer_uid == uid


def test_resolve_uds_own_high_uid_refused():
    """The own-uid exclusion holds above the signed boundary too."""
    with pytest.raises(PrismindConfigError):
        _resolve(
            prismind_endpoint="uds:/run/p.sock",
            prismind_peer_uid=2**32 - 2,
            own_uid=2**32 - 2,
        )


@pytest.mark.parametrize(
    "raw",
    [
        "uds:",
        "uds:relative.sock",
        "http://x",
        "unix:/a",
        "tcp:not-a-url",
        "tcp:ftp://example.com",
        "tcp:http://",
        "tcp:http://host:notaport",
        "tcp:http://host:70000",
    ],
)
def test_resolve_malformed_refused(raw):
    with pytest.raises(PrismindConfigError):
        _resolve(prismind_endpoint=raw, prismind_peer_uid=999)


# --- the backend ------------------------------------------------------------


class _FakeStream(httpcore.AsyncNetworkStream):
    """In-memory socket stream that answers each request with a canned reply."""

    def __init__(self, sock: object | None = object()) -> None:
        self.sock = sock
        self.written = b""
        self.closed = False
        self._pending = b""

    async def read(self, max_bytes: int, timeout: float | None = None) -> bytes:
        while not self._pending:
            await asyncio.sleep(0)
        out, self._pending = self._pending[:max_bytes], self._pending[max_bytes:]
        return out

    async def write(self, buffer: bytes, timeout: float | None = None) -> None:
        self.written += buffer
        if b"\r\n\r\n" in self.written and not self._pending:
            self._pending = b"HTTP/1.1 200 OK\r\nContent-Length: 5\r\n\r\nhello"

    async def aclose(self) -> None:
        self.closed = True

    def get_extra_info(self, info: str):
        if info == "socket":
            return self.sock
        return None


class _FakeInner(httpcore.AsyncNetworkBackend):
    def __init__(self, sock: object | None = object()) -> None:
        self.streams: list[_FakeStream] = []
        self._sock = sock
        self.tcp_calls = 0

    async def connect_unix_socket(self, path, timeout=None, socket_options=None):
        s = _FakeStream(self._sock)
        self.streams.append(s)
        return s

    async def connect_tcp(self, *a, **kw):  # pragma: no cover - must not be reached
        self.tcp_calls += 1
        raise AssertionError("tcp")

    async def sleep(self, seconds):
        await asyncio.sleep(seconds)


async def test_backend_refuses_tcp():
    inner = _FakeInner()
    backend = PeerCheckedBackend(999, inner=inner, uid_reader=lambda s: 999)
    with pytest.raises(PrismindPeerMismatch):
        await backend.connect_tcp("localhost", 8112)
    assert inner.tcp_calls == 0


async def test_backend_mismatch_closes_before_any_write():
    inner = _FakeInner()
    backend = PeerCheckedBackend(999, inner=inner, uid_reader=lambda s: 1234)
    with pytest.raises(PrismindPeerMismatch):
        await backend.connect_unix_socket("/run/p.sock")
    (stream,) = inner.streams
    assert stream.closed and stream.written == b""


async def test_backend_unreadable_peer_fails_closed():
    inner = _FakeInner(sock=None)
    backend = PeerCheckedBackend(999, inner=inner, uid_reader=lambda s: 999)
    with pytest.raises(PrismindPeerMismatch):
        await backend.connect_unix_socket("/run/p.sock")
    assert inner.streams[0].closed


async def test_backend_match_returns_open_stream():
    inner = _FakeInner()
    backend = PeerCheckedBackend(999, inner=inner, uid_reader=lambda s: 999)
    stream = await backend.connect_unix_socket("/run/p.sock")
    assert stream is inner.streams[0] and not stream.closed


class _CredSock:
    def __init__(self, raw: bytes) -> None:
        self.raw = raw

    def getsockopt(self, level, opt, size):
        assert size == len(self.raw)
        return self.raw


@pytest.mark.parametrize("uid", [999, 2**31 - 1, 2**31, 2**32 - 2])
def test_read_peer_uid_decodes_uid_unsigned(monkeypatch, uid):
    """A uid above 2**31 is read as itself, never as a negative number."""
    import struct

    monkeypatch.setattr(socket, "SO_PEERCRED", 17, raising=False)
    sock = _CredSock(struct.pack("iII", 4242, uid, 7))
    assert pt.read_peer_uid(sock) == uid  # type: ignore[arg-type]


class _ErrSock:
    def getsockopt(self, level, opt, size):
        raise OSError(107, "Transport endpoint is not connected")


@pytest.mark.parametrize(
    "sock,cause",
    [(_ErrSock(), OSError), (_CredSock(b"\x00" * 12), None), (None, None)],
    ids=["getsockopt-oserror", "full-buffer", "short-buffer"],
)
def test_read_peer_uid_unreadable_raises_peer_mismatch(monkeypatch, sock, cause):
    """getsockopt errors and short buffers are peer-check failures (gate #204 obj 3)."""
    import struct

    monkeypatch.setattr(socket, "SO_PEERCRED", 17, raising=False)
    if sock is None:  # a short credential buffer: struct.error on unpack

        class _Short:
            def getsockopt(self, level, opt, size):
                return b"\x01\x02"

        sock, cause = _Short(), struct.error
    elif cause is None:  # a full buffer decodes; this row is the control
        assert pt.read_peer_uid(sock) == 0
        return
    with pytest.raises(PrismindPeerMismatch) as excinfo:
        pt.read_peer_uid(sock)  # type: ignore[arg-type]
    assert isinstance(excinfo.value.__cause__, cause)


async def test_backend_reader_error_becomes_peer_mismatch_and_closes():
    def reader(sock):
        raise OSError("boom")

    inner = _FakeInner()
    seen: list[PrismindPeerMismatch] = []
    backend = PeerCheckedBackend(999, inner=inner, uid_reader=reader, on_peer_mismatch=seen.append)
    with pytest.raises(PrismindPeerMismatch) as excinfo:
        await backend.connect_unix_socket("/run/p.sock")
    assert isinstance(excinfo.value.__cause__, OSError)
    assert inner.streams[0].closed and inner.streams[0].written == b""
    assert seen == [excinfo.value]


class _CloseFailsStream(_FakeStream):
    async def aclose(self) -> None:
        self.closed = True
        raise OSError("close failed")


class _CloseFailsInner(_FakeInner):
    async def connect_unix_socket(self, path, timeout=None, socket_options=None):
        s = _CloseFailsStream(self._sock)
        self.streams.append(s)
        return s


@pytest.mark.parametrize("reader_uid", [1234, None])
async def test_backend_mismatch_reported_when_close_fails(reader_uid):
    """A failing close of the refused socket neither hides the refusal nor
    skips the mismatch hook (PR-gate round 2 objection 1)."""

    def reader(sock):
        if reader_uid is None:
            raise OSError("no creds")
        return reader_uid

    inner = _CloseFailsInner()
    seen: list[PrismindPeerMismatch] = []
    backend = PeerCheckedBackend(999, inner=inner, uid_reader=reader, on_peer_mismatch=seen.append)
    with pytest.raises(PrismindPeerMismatch) as excinfo:
        await backend.connect_unix_socket("/run/p.sock")
    assert seen == [excinfo.value]
    assert inner.streams[0].closed and inner.streams[0].written == b""


async def test_backend_reports_each_refused_socket_and_no_accepted_one():
    uids = iter([999, 1234])
    inner = _FakeInner()
    seen: list[PrismindPeerMismatch] = []
    backend = PeerCheckedBackend(
        999, inner=inner, uid_reader=lambda s: next(uids), on_peer_mismatch=seen.append
    )
    await backend.connect_unix_socket("/run/p.sock")
    assert seen == []
    with pytest.raises(PrismindPeerMismatch):
        await backend.connect_unix_socket("/run/p.sock")
    assert len(seen) == 1


def test_read_peer_uid_without_so_peercred_fails_closed(monkeypatch):
    monkeypatch.delattr(socket, "SO_PEERCRED", raising=False)
    with pytest.raises(PrismindPeerMismatch):
        pt.read_peer_uid(object())  # type: ignore[arg-type]


# --- the transport and client factory ---------------------------------------


def _client(monkeypatch, uid_seen: int, inner: _FakeInner) -> httpx.AsyncClient:
    ep = PrismindEndpoint(kind="uds", target="/run/p.sock", peer_uid=999)
    monkeypatch.setattr(pt, "read_peer_uid", lambda s: uid_seen)
    return uds_client_factory(ep, inner=inner)()


async def test_transport_always_wraps_inner_in_peer_check(monkeypatch):
    """An unchecked inner backend cannot replace the check (gate obj 3)."""
    inner = _FakeInner()
    async with _client(monkeypatch, 1234, inner) as client:
        with pytest.raises(PrismindPeerMismatch):
            await client.get("http://prismind/sse")
    assert len(inner.streams) == 1 and inner.streams[0].closed
    assert inner.streams[0].written == b""


def test_factory_client_does_not_follow_redirects_or_read_env(monkeypatch):
    client = _client(monkeypatch, 999, _FakeInner())
    assert client.follow_redirects is False
    assert client._trust_env is False  # noqa: SLF001 - pinning the flag


def test_factory_refuses_tcp_endpoint():
    with pytest.raises(PrismindConfigError):
        uds_client_factory(PrismindEndpoint(kind="tcp", target="http://x"))


async def test_transport_mismatch_sends_nothing(monkeypatch):
    inner = _FakeInner()
    async with _client(monkeypatch, 1234, inner) as client:
        with pytest.raises(PrismindPeerMismatch):
            await client.get("http://prismind/sse")
    assert all(s.written == b"" for s in inner.streams)


async def test_transport_checks_every_new_socket(monkeypatch):
    """A GET held open and a POST alongside it open two sockets; both checked."""
    inner = _FakeInner()
    checked: list[object] = []

    def reader(sock):
        checked.append(sock)
        return 999

    monkeypatch.setattr(pt, "read_peer_uid", reader)
    ep = PrismindEndpoint(kind="uds", target="/run/p.sock", peer_uid=999)
    async with uds_client_factory(ep, inner=inner)() as client:
        async with client.stream("GET", "http://prismind/sse") as held:
            assert held.status_code == 200
            resp = await client.post("http://prismind/messages/", content=b"{}")
            assert resp.text == "hello"
    assert len(inner.streams) == 2
    assert len(checked) == 2


class _BodyWriteFailsStream(_FakeStream):
    """A peer-accepted socket whose write of the request body fails."""

    def __init__(self, marker: bytes) -> None:
        super().__init__()
        self.marker = marker
        self.failed = False

    async def write(self, buffer: bytes, timeout: float | None = None) -> None:
        if self.marker in buffer:
            self.failed = True
            raise httpcore.WriteError("body write failed")
        await super().write(buffer, timeout)

    async def read(self, max_bytes: int, timeout: float | None = None) -> bytes:
        if self.failed:
            raise httpcore.ReadError("connection lost")
        return await super().read(max_bytes, timeout)


class _BodyWriteFailsInner(_FakeInner):
    def __init__(self, marker: bytes) -> None:
        super().__init__()
        self.marker = marker

    async def connect_unix_socket(self, path, timeout=None, socket_options=None):
        s = _BodyWriteFailsStream(self.marker)
        self.streams.append(s)
        return s


def _written_client(monkeypatch, inner, written: list[bytes]) -> httpx.AsyncClient:
    monkeypatch.setattr(pt, "read_peer_uid", lambda s: 999)
    transport = PeerCheckedUDSTransport(
        "/run/p.sock",
        999,
        inner=inner,
        on_request_written=lambda request: written.append(request.content),
    )
    return httpx.AsyncClient(transport=transport)


async def test_request_written_not_called_when_body_write_fails(monkeypatch):
    """Peer check passes, headers go out, the body write fails: no written callback.

    Runs the real httpcore request path, so a callback fired before the body
    chunk is written (rather than after httpcore resumes the iterator) reds here
    (gate #202 round 3).
    """
    marker = b"TOOLS-CALL-BODY"
    inner = _BodyWriteFailsInner(marker)
    written: list[bytes] = []
    async with _written_client(monkeypatch, inner, written) as client:
        with pytest.raises(httpx.TransportError):
            await client.post("http://prismind/messages/", content=marker)
    (stream,) = inner.streams
    assert stream.failed  # the peer was accepted and the body write was attempted
    assert b"POST /messages/" in stream.written  # the headers did go out
    assert written == []


async def test_request_written_called_once_after_body_write(monkeypatch):
    """The same path with a body write that succeeds fires the callback once."""
    marker = b"TOOLS-CALL-BODY"
    inner = _FakeInner()
    written: list[bytes] = []
    async with _written_client(monkeypatch, inner, written) as client:
        resp = await client.post("http://prismind/messages/", content=marker)
        assert resp.text == "hello"
    assert written == [marker]
    assert inner.streams[0].written.endswith(marker)


# --- httpcore -> httpx exception translation (gate #204 obj 6) -----------------


def test_exception_map_matches_httpx_own_map():
    """Our hand-kept map must equal httpx's; an upgrade that changes either reds here."""
    from httpx._transports.default import _load_httpcore_exceptions

    assert dict(pt._HTTPCORE_TO_HTTPX) == _load_httpcore_exceptions()  # noqa: SLF001


class _RaisingPool:
    def __init__(self, exc: Exception) -> None:
        self.exc = exc

    async def handle_async_request(self, request):
        raise self.exc

    async def aclose(self) -> None:
        pass


@pytest.mark.parametrize(
    "core,mapped",
    [
        (httpcore.ConnectError, httpx.ConnectError),
        (httpcore.ConnectTimeout, httpx.ConnectTimeout),
        (httpcore.RemoteProtocolError, httpx.RemoteProtocolError),
    ],
)
async def test_connection_errors_are_mapped(core, mapped):
    transport = PeerCheckedUDSTransport("/run/p.sock", 999, inner=_FakeInner())
    transport._pool = _RaisingPool(core("x"))  # noqa: SLF001
    async with httpx.AsyncClient(transport=transport) as client:
        with pytest.raises(mapped):
            await client.get("http://prismind/x")


@pytest.mark.parametrize(
    "core,mapped",
    [(httpcore.ReadError, httpx.ReadError), (httpcore.ReadTimeout, httpx.ReadTimeout)],
)
async def test_streaming_errors_are_mapped(core, mapped):
    async def body():
        yield b"a"
        raise core("x")

    stream = pt._ResponseStream(body())  # noqa: SLF001
    with pytest.raises(mapped):
        async for _ in stream:
            pass


# --- a real socket (Linux CI) -------------------------------------------------

_HAS_PEERCRED = hasattr(socket, "SO_PEERCRED") and hasattr(socket, "AF_UNIX")


@pytest.mark.skipif(not _HAS_PEERCRED, reason="needs AF_UNIX + SO_PEERCRED (Linux)")
@pytest.mark.parametrize("offset,ok", [(0, True), (1, False)])
async def test_real_socket_peer_check(offset, ok):
    received = bytearray()
    handled = asyncio.Event()  # set once the handler saw data or EOF

    async def handle(reader, writer):
        try:
            data = await reader.read(65536)
            received.extend(data)
            if data:
                writer.write(b"HTTP/1.1 200 OK\r\nContent-Length: 2\r\n\r\nok")
                await writer.drain()
        finally:
            handled.set()
            writer.close()

    with tempfile.TemporaryDirectory() as d:
        path = os.path.join(d, "p.sock")
        server = await asyncio.start_unix_server(handle, path=path)
        try:
            expected = os.getuid() + offset
            transport = PeerCheckedUDSTransport(path, expected)
            async with httpx.AsyncClient(transport=transport) as client:
                if ok:
                    r = await client.get("http://prismind/x")
                    assert r.text == "ok"
                else:
                    with pytest.raises(PrismindPeerMismatch):
                        await client.get("http://prismind/x")
                    await asyncio.wait_for(handled.wait(), 5)
                    assert bytes(received) == b""
        finally:
            server.close()
            await server.wait_closed()
