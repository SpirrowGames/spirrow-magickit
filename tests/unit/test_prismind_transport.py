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


# --- a real socket (Linux CI) -------------------------------------------------

_HAS_PEERCRED = hasattr(socket, "SO_PEERCRED") and hasattr(socket, "AF_UNIX")


@pytest.mark.skipif(not _HAS_PEERCRED, reason="needs AF_UNIX + SO_PEERCRED (Linux)")
@pytest.mark.parametrize("offset,ok", [(0, True), (1, False)])
async def test_real_socket_peer_check(offset, ok):
    received = bytearray()

    async def handle(reader, writer):
        try:
            data = await reader.read(65536)
            received.extend(data)
            if data:
                writer.write(b"HTTP/1.1 200 OK\r\nContent-Length: 2\r\n\r\nok")
                await writer.drain()
        finally:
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
                    await asyncio.sleep(0.05)
                    assert bytes(received) == b""
        finally:
            server.close()
            await server.wait_closed()
