"""Prismind connection: endpoint resolution and the peer-checked UDS transport.

T-magickit-asserts-prismind-principal, Q-1 (design r1 §3-1/§3-3, r2
Obj-1-5/Obj-1-6, r4 §2.1). Two endpoint kinds exist and exactly one is in
force:

- ``tcp:<url>`` -- today's behaviour, unchanged. No principal is ever sent.
- ``uds:<path>`` -- Prismind's principal socket. Every socket is checked with
  ``SO_PEERCRED`` before a single byte is written, and there is no TCP
  fallback of any kind.

Why a backend and not a transport hook: in the pinned SDK (``mcp`` 1.25.0)
``sse_client`` uses one httpx client for the GET and every POST, and the
httpcore pool may open a second socket for a POST while the GET holds the
first. Every new socket -- including connect retries -- goes through
``network_backend.connect_unix_socket`` (httpcore 1.0.9,
``_async/connection.py``), and the request is written only after that call
returns. So the check sits there, and it covers every socket the pool opens
(Q-0 §1, msg-3124).
"""

from __future__ import annotations

import os
import socket
import struct
import typing
from collections.abc import Callable, Iterable
from dataclasses import dataclass
from typing import Any, Literal
from urllib.parse import urlsplit

import anyio
import httpcore
import httpx

from magickit.utils.logging import get_logger

logger = get_logger(__name__)

#: Host placeholder used in URLs sent over the UDS. The socket path decides
#: where the bytes go; the host only has to be the same on the GET and on the
#: endpoint the server announces, which the SDK already enforces.
UDS_BASE_URL = "http://prismind"

#: The largest uid a peer can have. Linux ``uid_t`` is an unsigned 32-bit
#: integer and ``(uid_t)-1`` (4294967295) is the "no uid" sentinel, so a
#: configured peer uid must lie in ``1..UID_MAX`` (0 is refused separately).
UID_MAX = 2**32 - 2


class PrismindConfigError(ValueError):
    """The Prismind endpoint settings are inconsistent; startup must stop."""


class PrismindPeerMismatch(ConnectionError):
    """The socket's peer is not the configured Prismind uid (or can't be read).

    Raised before anything is written on the socket. Never retried and never
    answered by falling back to another endpoint.
    """


@dataclass(frozen=True)
class PrismindEndpoint:
    """The one Prismind endpoint this process talks to."""

    kind: Literal["tcp", "uds"]
    target: str  # the URL (tcp) or the socket path (uds)
    peer_uid: int | None = None  # required for uds

    @property
    def is_uds(self) -> bool:
        return self.kind == "uds"

    @property
    def display(self) -> str:
        """For health output and logs: the URL (tcp) or ``uds:<path>``."""
        return self.target if not self.is_uds else f"uds:{self.target}"

    @property
    def sse_url(self) -> str:
        """The URL handed to ``sse_client``."""
        if self.is_uds:
            return f"{UDS_BASE_URL}/sse"
        return self.target


def resolve_prismind_endpoint(
    *,
    prismind_endpoint: str,
    prismind_url: str,
    prismind_url_explicit: bool,
    prismind_peer_uid: int | None,
    own_uid: int | None = None,
) -> PrismindEndpoint:
    """Resolve the endpoint from settings. The only place legacy config is read.

    r2 Obj-1-6:
    - ``prismind_endpoint`` unset -> ``tcp:<prismind_url>`` (today's config
      keeps working unchanged);
    - ``prismind_endpoint`` set and ``prismind_url`` explicitly set to
      something different -> refused (a uds endpoint with any explicit url is
      a conflict, because in UDS mode the url is read nowhere);
    - ``uds`` needs ``prismind_peer_uid``, which may be neither 0 nor this
      process's own uid.

    Pinned by tests/unit/test_prismind_transport.py::test_resolve_* .
    """
    raw = (prismind_endpoint or "").strip()
    if not raw:
        return PrismindEndpoint(kind="tcp", target=prismind_url)

    kind, sep, target = raw.partition(":")
    if not sep or kind not in ("tcp", "uds") or not target:
        raise PrismindConfigError(
            f"prismind_endpoint must be 'tcp:<url>' or 'uds:<path>', got {raw!r}"
        )

    if kind == "tcp":
        _check_tcp_target(target)
        if prismind_url_explicit and prismind_url != target:
            raise PrismindConfigError(
                "prismind_endpoint and prismind_url are both set and differ; "
                "set only prismind_endpoint"
            )
        return PrismindEndpoint(kind="tcp", target=target)

    if prismind_url_explicit:
        raise PrismindConfigError(
            "prismind_endpoint is uds but prismind_url is also set; in UDS mode "
            "prismind_url is not read, so remove it"
        )
    if not target.startswith("/"):  # a POSIX socket path, also on dev hosts
        raise PrismindConfigError(f"uds path must be absolute, got {target!r}")
    if prismind_peer_uid is None:
        raise PrismindConfigError("prismind_peer_uid is required in UDS mode")
    if own_uid is None:
        getuid = getattr(os, "getuid", None)
        own_uid = getuid() if getuid is not None else None
    if (
        isinstance(prismind_peer_uid, bool)
        or not isinstance(prismind_peer_uid, int)
        or not 0 <= prismind_peer_uid <= UID_MAX
    ):
        raise PrismindConfigError(
            f"prismind_peer_uid must be an integer uid in 1..{UID_MAX}, "
            f"got {prismind_peer_uid!r}"
        )
    if prismind_peer_uid == 0:
        raise PrismindConfigError("prismind_peer_uid must not be 0")
    if own_uid is not None and prismind_peer_uid == own_uid:
        raise PrismindConfigError(
            "prismind_peer_uid must not be Magickit's own uid"
        )
    return PrismindEndpoint(kind="uds", target=target, peer_uid=prismind_peer_uid)


def _check_tcp_target(target: str) -> None:
    """An explicit ``tcp:`` target must be an absolute http(s) URL.

    It needs a host and, if a port is given, a valid one. Pinned by
    tests/unit/test_prismind_transport.py::test_resolve_malformed_refused.
    """
    try:
        parts = urlsplit(target)
        parts.port  # noqa: B018 - raises ValueError on an invalid port
    except ValueError as exc:
        raise PrismindConfigError(f"tcp target is not a valid URL: {target!r}") from exc
    if parts.scheme not in ("http", "https") or not parts.hostname:
        raise PrismindConfigError(
            f"tcp target must be an absolute http(s) URL with a host, got {target!r}"
        )


#: Linux ``struct ucred``: ``pid_t`` is signed, ``uid_t`` and ``gid_t`` are
#: unsigned 32-bit integers.
_UCRED = struct.Struct("iII")


def read_peer_uid(sock: socket.socket) -> int:
    """Return the uid of the process at the other end of a Unix socket.

    The uid is decoded unsigned, as ``uid_t`` is (pinned by
    tests/unit/test_prismind_transport.py::test_read_peer_uid_decodes_uid_unsigned).
    Fails closed: a ``getsockopt`` error or a short credential buffer, and a
    platform without ``SO_PEERCRED``, all raise
    ``PrismindPeerMismatch`` instead of skipping the check.
    Pinned by tests/unit/test_prismind_transport.py::test_read_peer_uid_without_so_peercred_fails_closed.
    """
    opt = getattr(socket, "SO_PEERCRED", None)
    if opt is None:
        raise PrismindPeerMismatch("SO_PEERCRED is not available on this platform")
    try:
        creds = sock.getsockopt(socket.SOL_SOCKET, opt, _UCRED.size)
        _pid, uid, _gid = _UCRED.unpack(creds)
    except (OSError, struct.error) as exc:
        # Unreadable credentials are a failed peer check, not a socket error
        # (pinned by tests/unit/test_prismind_transport.py::test_read_peer_uid_unreadable_raises_peer_mismatch).
        raise PrismindPeerMismatch(
            f"cannot read the peer credentials of the Prismind socket: {exc}"
        ) from exc
    return uid


def _default_inner_backend() -> httpcore.AsyncNetworkBackend:
    """The backend that opens the raw sockets ``PeerCheckedBackend`` checks."""
    from httpcore._backends.auto import AutoBackend

    return AutoBackend()


async def _close_quietly(stream: httpcore.AsyncNetworkStream, path: str) -> None:
    """Close a socket that is being refused; a close error is logged only.

    The close is shielded against cancellation from an enclosing AnyIO
    scope: for example, the session scope that the adapter's mismatch hook
    cancels when *another* socket of the same session is refused. This
    socket's own hook runs only after the close attempt (see the ``finally``
    in ``connect_unix_socket``), so it is not what the shield is for.
    """
    try:
        with anyio.CancelScope(shield=True):
            await stream.aclose()
    except Exception as close_exc:
        logger.warning("prismind.refused_socket_close_failed", path=path, error=str(close_exc))


class PeerCheckedBackend(httpcore.AsyncNetworkBackend):
    """A network backend that only opens peer-checked Unix sockets.

    ``connect_unix_socket`` reads the peer uid from the raw socket and closes
    the socket with ``PrismindPeerMismatch`` on any mismatch, before the
    caller can write to it. ``connect_tcp`` always refuses: this backend is
    never a way to reach Prismind over TCP.
    Pinned by tests/unit/test_prismind_transport.py::test_backend_refuses_tcp,
    ::test_backend_mismatch_closes_before_any_write,
    ::test_backend_unreadable_peer_fails_closed and
    ::test_transport_checks_every_new_socket (the real-socket variant,
    ::test_real_socket_peer_check, runs where SO_PEERCRED exists).
    """

    def __init__(
        self,
        expected_uid: int,
        *,
        inner: httpcore.AsyncNetworkBackend | None = None,
        uid_reader: Callable[[socket.socket], int] | None = None,
        on_peer_mismatch: Callable[[PrismindPeerMismatch], None] | None = None,
    ) -> None:
        self._expected_uid = expected_uid
        # Told about every refused socket. The SDK's POST writer swallows
        # errors, so this is how a session learns its POST socket was refused.
        self._on_peer_mismatch = on_peer_mismatch
        self._inner = inner if inner is not None else _default_inner_backend()
        # ``uid_reader`` is for this class's own unit tests; None reads the
        # real SO_PEERCRED through the module-level ``read_peer_uid``.
        self._uid_reader = uid_reader

    async def connect_tcp(
        self,
        host: str,
        port: int,
        timeout: float | None = None,
        local_address: str | None = None,
        socket_options: Iterable[Any] | None = None,
    ) -> httpcore.AsyncNetworkStream:
        raise PrismindPeerMismatch("TCP is not allowed on the Prismind principal transport")

    async def connect_unix_socket(
        self,
        path: str,
        timeout: float | None = None,
        socket_options: Iterable[Any] | None = None,
    ) -> httpcore.AsyncNetworkStream:
        stream = await self._inner.connect_unix_socket(
            path, timeout=timeout, socket_options=socket_options
        )
        try:
            sock = stream.get_extra_info("socket")
            if sock is None:
                raise PrismindPeerMismatch("cannot read the peer of the Prismind socket")
            reader = self._uid_reader if self._uid_reader is not None else read_peer_uid
            try:
                uid = reader(sock)
            except PrismindPeerMismatch:
                raise
            except Exception as exc:
                raise PrismindPeerMismatch(
                    f"cannot read the peer of the Prismind socket: {exc}"
                ) from exc
            if uid != self._expected_uid:
                raise PrismindPeerMismatch(
                    f"Prismind socket peer uid {uid} != expected {self._expected_uid}"
                )
        except PrismindPeerMismatch as exc:
            # The refusal is reported and raised even when closing the
            # refused socket fails: the close error is logged, never raised
            # in its place (pinned by
            # tests/unit/test_prismind_transport.py::test_backend_mismatch_reported_when_close_fails).
            logger.warning("prismind.peer_mismatch", path=path)
            try:
                await _close_quietly(stream, path)
            finally:
                if self._on_peer_mismatch is not None:
                    self._on_peer_mismatch(exc)
            raise
        except BaseException:
            await _close_quietly(stream, path)
            raise
        return stream

    async def sleep(self, seconds: float) -> None:
        await self._inner.sleep(seconds)


_HTTPCORE_TO_HTTPX: tuple[tuple[type[Exception], type[httpx.TransportError]], ...] = (
    (httpcore.ConnectTimeout, httpx.ConnectTimeout),
    (httpcore.ReadTimeout, httpx.ReadTimeout),
    (httpcore.WriteTimeout, httpx.WriteTimeout),
    (httpcore.PoolTimeout, httpx.PoolTimeout),
    (httpcore.TimeoutException, httpx.TimeoutException),
    (httpcore.ConnectError, httpx.ConnectError),
    (httpcore.ReadError, httpx.ReadError),
    (httpcore.WriteError, httpx.WriteError),
    (httpcore.NetworkError, httpx.NetworkError),
    (httpcore.RemoteProtocolError, httpx.RemoteProtocolError),
    (httpcore.LocalProtocolError, httpx.LocalProtocolError),
    (httpcore.ProtocolError, httpx.ProtocolError),
    (httpcore.ProxyError, httpx.ProxyError),
    (httpcore.UnsupportedProtocol, httpx.UnsupportedProtocol),
)
"""Kept equal to httpx's own map (pinned by
tests/unit/test_prismind_transport.py::test_exception_map_matches_httpx_own_map),
so an httpx/httpcore upgrade that changes it fails that test."""


def _map_exc(exc: Exception) -> Exception:
    for core, mapped in _HTTPCORE_TO_HTTPX:
        if isinstance(exc, core):
            return mapped(str(exc))
    return exc


class _ResponseStream(httpx.AsyncByteStream):
    def __init__(self, inner: typing.AsyncIterable[bytes]) -> None:
        self._inner = inner

    async def __aiter__(self) -> typing.AsyncIterator[bytes]:
        try:
            async for part in self._inner:
                yield part
        except httpcore.TimeoutException as exc:
            raise _map_exc(exc) from exc
        except (httpcore.NetworkError, httpcore.ProtocolError) as exc:
            raise _map_exc(exc) from exc

    async def aclose(self) -> None:
        aclose = getattr(self._inner, "aclose", None)
        if aclose is not None:
            await aclose()


class _WrittenBody:
    """A request body that calls ``on_written`` once httpcore has written all of it.

    httpcore asks for the next chunk only after the previous one was
    written to the socket, so the end of iteration is the write boundary: a
    socket refused at connect never reaches it
    (tests/unit/test_prismind_uds_session.py::test_tool_post_refused_after_initialize_is_not_logged_sent),
    and neither does a peer-accepted socket whose body write fails
    (tests/unit/test_prismind_transport.py::test_request_written_not_called_when_body_write_fails).
    """

    def __init__(self, inner: typing.AsyncIterable[bytes], on_written: Callable[[], None]) -> None:
        self._inner = inner
        self._on_written = on_written

    async def __aiter__(self) -> typing.AsyncIterator[bytes]:
        async for part in self._inner:
            yield part
        self._on_written()


class PeerCheckedUDSTransport(httpx.AsyncBaseTransport):
    """httpx transport over Prismind's socket, built on ``PeerCheckedBackend``.

    Built directly over ``httpcore.AsyncConnectionPool`` so no private httpx
    attribute is replaced (r4 §2.1). No proxy, no TLS, no TCP.

    The pool's backend is always a ``PeerCheckedBackend`` for
    ``expected_uid``: ``inner`` only replaces the backend that opens the raw
    sockets, and it is wrapped, never used in place of the check (pinned by
    tests/unit/test_prismind_transport.py::test_transport_always_wraps_inner_in_peer_check).
    """

    def __init__(
        self,
        path: str,
        expected_uid: int,
        *,
        inner: httpcore.AsyncNetworkBackend | None = None,
        on_peer_mismatch: Callable[[PrismindPeerMismatch], None] | None = None,
        on_request_written: Callable[[httpx.Request], None] | None = None,
    ) -> None:
        self._on_request_written = on_request_written
        self._pool = httpcore.AsyncConnectionPool(
            uds=path,
            network_backend=PeerCheckedBackend(
                expected_uid, inner=inner, on_peer_mismatch=on_peer_mismatch
            ),
            retries=0,
        )

    async def handle_async_request(self, request: httpx.Request) -> httpx.Response:
        assert isinstance(request.stream, httpx.AsyncByteStream)
        content: typing.AsyncIterable[bytes] = request.stream
        hook = self._on_request_written
        if hook is not None:
            content = _WrittenBody(content, lambda: hook(request))
        req = httpcore.Request(
            method=request.method,
            url=httpcore.URL(
                scheme=request.url.raw_scheme,
                host=request.url.raw_host,
                port=request.url.port,
                target=request.url.raw_path,
            ),
            headers=request.headers.raw,
            content=content,
            extensions=request.extensions,
        )
        try:
            resp = await self._pool.handle_async_request(req)
        except PrismindPeerMismatch:
            raise
        except Exception as exc:
            mapped = _map_exc(exc)
            if mapped is exc:
                raise
            raise mapped from exc
        assert isinstance(resp.stream, typing.AsyncIterable)
        return httpx.Response(
            status_code=resp.status,
            headers=resp.headers,
            stream=_ResponseStream(resp.stream),
            extensions=resp.extensions,
        )

    async def aclose(self) -> None:
        await self._pool.aclose()


def uds_client_factory(
    endpoint: PrismindEndpoint,
    *,
    inner: httpcore.AsyncNetworkBackend | None = None,
    on_peer_mismatch: Callable[[PrismindPeerMismatch], None] | None = None,
    on_request_written: Callable[[httpx.Request], None] | None = None,
) -> Callable[..., httpx.AsyncClient]:
    """An ``McpHttpClientFactory`` for ``sse_client`` in UDS mode.

    Every client it builds uses the peer-checked transport, does not follow
    redirects, and ignores proxy settings from the environment
    (r2 Obj-1-5). ``inner`` is passed to the transport, which wraps it in
    the peer check. ``on_peer_mismatch`` is called for every refused socket,
    ``on_request_written`` for every request whose body was written.
    Pinned by tests/unit/test_prismind_transport.py::test_factory_client_does_not_follow_redirects_or_read_env.
    """
    if not endpoint.is_uds or endpoint.peer_uid is None:
        raise PrismindConfigError("uds_client_factory needs a uds endpoint with a peer uid")

    def factory(
        headers: dict[str, str] | None = None,
        timeout: httpx.Timeout | None = None,
        auth: httpx.Auth | None = None,
    ) -> httpx.AsyncClient:
        assert endpoint.peer_uid is not None
        return httpx.AsyncClient(
            transport=PeerCheckedUDSTransport(
                endpoint.target,
                endpoint.peer_uid,
                inner=inner,
                on_peer_mismatch=on_peer_mismatch,
                on_request_written=on_request_written,
            ),
            headers=headers,
            timeout=timeout if timeout is not None else httpx.Timeout(30.0),
            auth=auth,
            follow_redirects=False,
            trust_env=False,
        )

    return factory
