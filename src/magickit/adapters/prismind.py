"""Adapter for Prismind knowledge management MCP service."""

import json
import re
import time
import uuid
from collections.abc import AsyncGenerator, Callable, Iterable, Mapping
from contextlib import asynccontextmanager
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any, Literal, TypedDict

import anyio
from mcp import ClientSession
from mcp.client.sse import sse_client
from pydantic import BaseModel

from magickit.adapters.mcp_base import MCPBaseAdapter, normalize_sse_url
from magickit.adapters.prismind_transport import (
    PrismindEndpoint,
    PrismindPeerMismatch,
    uds_client_factory,
)

if TYPE_CHECKING:
    from magickit.adapters.prismind_factory import PrismindCallAuth
from magickit.utils.logging import get_logger

logger = get_logger(__name__)


class PrismindCallError(RuntimeError):
    """Prismind did not give a usable answer (call failed or malformed reply)."""


# === Q-1: the principal over Prismind's socket ===
#
# T-magickit-asserts-prismind-principal r1-r6. In UDS mode every
# ``tools/call`` carries the principal Magickit itself authenticated, in
# ``_meta`` and never in the arguments; the checks below run before any
# socket is opened. TCP mode is unchanged.

#: The ``_meta`` key carrying the mapped Prismind user (r1 §3-4).
PRINCIPAL_META_KEY = "prismind/principal_user"
#: The ``_meta`` key carrying Magickit's ``uuid4`` request id (r1 §3-9, r2 Obj-1-13).
REQUEST_ID_META_KEY = "prismind/request_id"
#: The reserved namespace: never accepted from a caller (r1 §3-6).
RESERVED_PREFIX = "prismind/"

PrismindRefusalReason = Literal[
    "principal_required",
    "user_mismatch",
    "reserved_argument",
    "identity_write_refused",
    "batch_refused",
    "dynamic_call_refused",
]


class PrismindPrincipalRefused(Exception):
    """A Prismind call Magickit refused itself, before opening any socket."""

    def __init__(self, reason: PrismindRefusalReason, detail: str) -> None:
        super().__init__(f"{reason}: {detail}. Nothing was sent to Prismind.")
        self.reason: PrismindRefusalReason = reason


class PrismindDynamicCallRefused(PrismindPrincipalRefused, AttributeError):
    """``adapter.<undefined name>`` in UDS mode (r4 §2.2).

    Also an ``AttributeError``, so ``getattr(adapter, name, default)`` keeps
    its meaning.
    """


def uds_call_refusal(
    name: str, arguments: Mapping[str, Any], auth: "PrismindCallAuth | None"
) -> PrismindPrincipalRefused | None:
    """Why a UDS ``tools/call`` is refused, or None to send it.

    Run on the final arguments, in this order:

    - ``upsert_identity`` is refused (r1 §3-8);
    - an argument named ``_meta`` or starting with ``prismind/`` is refused
      (r2 Obj-1-4);
    - no principal is refused, for every tool (r2 Obj-1-3);
    - a ``user`` other than the mapped user is refused; an absent ``user``
      is allowed and Magickit adds none (r1 §3-5).

    Pinned by tests/unit/test_prismind_principal.py::test_refusal_reasons.
    """
    if name == "upsert_identity":
        return PrismindPrincipalRefused(
            "identity_write_refused",
            "identity writes are refused on Prismind's principal socket",
        )
    for key in arguments:
        if not isinstance(key, str):
            return PrismindPrincipalRefused(
                "reserved_argument", f"argument name {key!r} is not a string"
            )
        if key == "_meta" or key.startswith(RESERVED_PREFIX):
            return PrismindPrincipalRefused(
                "reserved_argument", f"argument {key!r} is in the reserved namespace"
            )
    if auth is None:
        return PrismindPrincipalRefused(
            "principal_required", "this call has no authenticated principal"
        )
    if "user" in arguments and arguments["user"] != auth.user:
        return PrismindPrincipalRefused(
            "user_mismatch", "the user argument differs from the authenticated user"
        )
    return None


#: The process's entry point for the ``prismind.call`` log, set once at
#: startup by ``create_mcp_server()`` / ``create_app()``. A label only: it is
#: never a source of authority.
_entry_point = "unset"


def set_prismind_entry_point(label: str) -> None:
    """Name this process's entry point in the ``prismind.call`` log."""
    global _entry_point
    _entry_point = label


def _log_call(
    outcome: Literal["attempted", "peer_mismatch", "refused_locally", "sent"] | None,
    *,
    tool: str,
    endpoint: PrismindEndpoint,
    auth: "PrismindCallAuth | None",
    request_id: str | None = None,
    reason: str | None = None,
) -> None:
    """One INFO ``prismind.call`` line. No token and no argument is logged.

    TCP mode logs the tool, the entry point and ``principal_kind=none``
    (r4 §2.3); UDS mode adds the request id and one of r2's four outcomes.
    Pinned by tests/unit/test_prismind_principal.py::test_log_never_carries_arguments.
    """
    fields: dict[str, Any] = {
        "tool": tool,
        "entry_point": _entry_point,
        "transport": endpoint.kind,
        "principal_kind": auth.principal_kind if auth is not None else "none",
    }
    if outcome is not None:
        fields["outcome"] = outcome
    if request_id is not None:
        fields["request_id"] = request_id
    if reason is not None:
        fields["reason"] = reason
    logger.info("prismind.call", **fields)


def _on_tools_call_written(request_id: str, callback: Callable[[], None]) -> Callable[[Any], None]:
    """A transport hook calling ``callback`` once the POST of *this* call's
    ``tools/call`` (matched by its ``_meta`` request id) was written.

    It is given every request the peer-checked transport wrote, after the
    last body byte (``prismind_transport._WrittenBody``), so ``sent`` is
    logged at the socket write: not for a request the SDK failed to
    serialize (tests/unit/test_prismind_principal.py::test_sent_not_logged_when_serialization_fails)
    nor for a tool POST whose socket was refused
    (tests/unit/test_prismind_uds_session.py::test_tool_post_refused_after_initialize_is_not_logged_sent).
    """

    def hook(request: Any) -> None:
        try:
            body = json.loads(request.content)
        except (ValueError, TypeError, AttributeError):
            return
        if not isinstance(body, dict) or body.get("method") != "tools/call":
            return
        meta = (body.get("params") or {}).get("_meta") or {}
        if isinstance(meta, dict) and meta.get(REQUEST_ID_META_KEY) == request_id:
            callback()

    return hook


def _is_peer_mismatch(exc: BaseException) -> bool:
    """Whether ``exc`` is, wraps or groups a :class:`PrismindPeerMismatch`."""
    seen: set[int] = set()
    stack: list[BaseException] = [exc]
    while stack:
        e = stack.pop()
        if id(e) in seen:
            continue
        seen.add(id(e))
        if isinstance(e, PrismindPeerMismatch):
            return True
        stack.extend(getattr(e, "exceptions", ()) or ())
        for linked in (e.__cause__, e.__context__):
            if linked is not None:
                stack.append(linked)
    return False


# === Opt-in categories ===
#
# A knowledge row whose category is opt-in (settings
# ``knowledge_opt_in_categories``, default ``voxel-mesh-inspection``) is
# returned only to a search that names that category. Chatroom
# spirrow-magickit T-knowledge-category-voxel-mesh-inspection-opt-in.
#
# Two layers, both decided here and nowhere else:
#
# - before ranking: when Prismind's ``search_knowledge`` takes
#   ``exclude_categories`` (prismind work "A" of that thread), the adapter
#   sends the opt-in categories other than the one asked for, so Prismind
#   drops them before it cuts the result to ``limit``;
# - after: every returned row is checked again with :func:`opt_in_drop`.
#   With an older Prismind this is the only layer, and a result can come
#   back with fewer than ``limit`` rows -- :class:`OptInPlan.status` says so
#   (``post_filter``).
#
# What these two layers do NOT prove: that Prismind's RAG server really
# applies the exclusion before its own cut. The unit tests stop at the
# arguments sent and the rows handled; the ranking side is Prismind's
# (and the RAG server's) to test.

OptInStatus = Literal["server", "post_filter", "none_needed", "not_applied"]

#: How long an answer to "does Prismind take exclude_categories" is reused
#: before asking again. Both answers expire: a "yes" too, so a Prismind
#: rolled back at the same URL is noticed by the next probe (gate objection
#: round 1 #2 on PR #178). A call that Prismind rejects *because of* that
#: argument drops the cached answer at once and is retried without it
#: (:meth:`PrismindAdapter._exclusion_rejected`).
_SCHEMA_TTL = 300.0
#: sse_url -> (supports exclude_categories, monotonic time of the answer)
_exclude_support_cache: dict[str, tuple[bool, float]] = {}

#: Validation refusals that name ``exclude_categories`` as the argument
#: refused: Python's ``TypeError`` ("unexpected keyword argument 'x'"),
#: jsonschema ("'x' was unexpected"), pydantic v2 ("x\n  Extra inputs are
#: not permitted") and v1 ("extra fields not permitted"), and the generic
#: "unknown / unexpected / unsupported argument: x". A failure that only
#: echoes the name (a timeout printing the call's arguments) matches none,
#: and neither does "invalid argument: x ...": that refuses a *value* of a
#: supported argument, not the argument (gate round 3 #1 on PR #178)
#: (``tests/unit/test_knowledge_opt_in.py::test_is_exclusion_rejection`` and
#: ``::test_is_not_exclusion_rejection``).
_EXCLUSION_REJECTION = re.compile(
    r"unexpected keyword argument\W{0,3}exclude_categories\b"
    r"|\bexclude_categories\W{0,3}(?:was|were) unexpected"
    r"|\bexclude_categories\W{0,3}\s*(?:extra inputs are not permitted"
    r"|extra fields not permitted)"
    r"|\b(?:unknown|unexpected|unrecognized|unsupported)"
    r" (?:argument|parameter|field|property|key)s?\W{0,3}exclude_categories\b",
    re.IGNORECASE,
)


def is_exclusion_rejection(error: str) -> bool:
    """Whether ``error`` is a validation refusal of ``exclude_categories``."""
    return bool(_EXCLUSION_REJECTION.search(error))


def _reply_error(reply: Any) -> str:
    """The error text of a delivered ``{"success": false, ...}`` reply.

    ``reply`` is a parsed dict or the JSON text Prismind sent. Anything that
    is not a negative reply gives ``""`` (never a rejection).
    """
    if isinstance(reply, str):
        try:
            reply = json.loads(reply)
        except json.JSONDecodeError:
            return ""
    if not isinstance(reply, dict) or reply.get("success") is not False:
        return ""
    return " ".join(
        str(reply[k]) for k in ("error", "message", "detail") if reply.get(k)
    )


def opt_in_drop(row_category: str, requested_category: str, opt_in: frozenset[str]) -> bool:
    """Whether a row must be left out of a search for ``requested_category``.

    True when the row's category is opt-in and is not the category asked
    for. A search for another category drops opt-in rows too, because
    Prismind before prismind#44 ignored the category whenever a project was
    set. A row with no category (``""``) is never dropped. Pinned by
    ``tests/unit/test_knowledge_opt_in.py::test_opt_in_drop`` and
    ``::test_split_keeps_rows_without_a_category_key``.
    """
    return bool(row_category) and row_category in opt_in and row_category != requested_category


def split_opt_in(
    rows: list[dict[str, Any]], requested_category: str, opt_in: frozenset[str]
) -> tuple[list[dict[str, Any]], int]:
    """Rows kept, and how many were dropped by :func:`opt_in_drop`."""
    kept: list[dict[str, Any]] = []
    dropped = 0
    for row in rows:
        category = row.get("category") if isinstance(row, dict) else None
        if isinstance(category, str) and opt_in_drop(category, requested_category, opt_in):
            dropped += 1
            continue
        kept.append(row)
    return kept, dropped


@dataclass(frozen=True)
class OptInPlan:
    """How one knowledge search handles the opt-in categories.

    ``status``:

    - ``server`` -- a non-empty ``exclude_categories`` was sent;
    - ``post_filter`` -- exclusion was needed but Prismind does not take
      ``exclude_categories``; rows are dropped after the cut, so the
      result may be short;
    - ``none_needed`` -- the opt-in categories other than the one asked
      for are none, so nothing was sent;
    - ``not_applied`` -- an internal count / copy / export read
      (``include_opt_in=True``); every row is returned.
    """

    status: OptInStatus
    exclude: tuple[str, ...]
    opt_in: frozenset[str]

    def arguments(self) -> dict[str, Any]:
        """Extra ``search_knowledge`` arguments. Never an empty list
        (``tests/unit/test_knowledge_opt_in.py::test_plan_never_sends_an_empty_list``)."""
        if self.status == "server" and self.exclude:
            return {"exclude_categories": list(self.exclude)}
        return {}

    def without_server(self) -> "OptInPlan":
        """The same plan with the exclusion moved after the cut
        (``post_filter``): used when Prismind rejected ``exclude_categories``."""
        if self.status != "server":
            return self
        return OptInPlan("post_filter", self.exclude, self.opt_in)

    def split(
        self, rows: list[dict[str, Any]], requested_category: str
    ) -> tuple[list[dict[str, Any]], int]:
        if self.status == "not_applied":
            return list(rows), 0
        return split_opt_in(rows, requested_category, self.opt_in)


class PrismindThreadUnsupportedError(RuntimeError):
    """The Prismind server does not declare ``thread`` on its session tools.

    Raised by the thread pre-check before any session tool is called, so a
    ``thread``-carrying call against an old server writes nothing (chatroom
    T-checkpoint-partition-has-no-thread-dimension msg-1871 §B2).  Pinned by
    ``tests/unit/test_session_thread_partition.py::TestM5ServerWithoutThread``.
    """


# Prismind session tools that must all declare ``thread`` before a
# ``thread``-carrying call is sent: the read side (``start_session``) and every
# save side Magickit reaches (msg-1871 §B2).  Checking all of them on every
# thread call means a server that supports only one side is refused whichever
# side the call itself uses.
THREAD_SESSION_TOOLS: tuple[str, ...] = (
    "start_session",
    "save_session",
    "end_session",
    "update_session_progress",
)

# ``thread_state`` values Prismind answers a thread-carrying start_session with
# (Prismind b1fe454 ``models/session.py`` THREAD_STATE_*).
THREAD_STATE_FOUND = "found"
THREAD_STATE_NONE = "none"
THREAD_STATE_UNREAD = "unread"


def validate_thread_partition(author: str, thread: str) -> str | None:
    """Return why ``(author, thread)`` cannot be sent, or ``None`` if it can.

    The same three shapes Prismind refuses (msg-1871 §B1): a whitespace-only
    thread, a thread containing ``:`` (the key separator), and a thread with
    no author.  An empty thread is always valid: it is the author-level call.
    """
    if not thread:
        return None
    if not thread.strip():
        return "thread is whitespace only"
    if ":" in thread:
        return f"thread must not contain ':' ({thread!r})"
    if not author:
        return "thread requires author"
    return None


def downstream_failure(response: Any) -> dict[str, Any] | None:
    """Return the diagnostic fields of a Prismind ``success: False`` answer.

    ``None`` when the response is not an explicit refusal.  The fields are
    carried per field and unchanged: ``error``, ``error_kind``,
    ``candidates`` and ``collisions`` (spirrow-prismind msg-213 (ii);
    chatroom msg-2449 B-Δ2 / msg-2451 M15).  ``Unknown tool`` arrives as
    ``{"success": False, "error": "Unknown tool: <name>"}`` (Prismind
    b1fe454 ``server.py``) and is caught here too.  Pinned by
    ``tests/unit/test_session_thread_partition.py::TestM15FailurePassThrough``.
    """
    if not isinstance(response, dict) or response.get("success") is not False:
        return None
    out: dict[str, Any] = {"error": response.get("error", "")}
    for key in ("error_kind", "candidates", "collisions"):
        if key in response:
            out[key] = response[key]
    return out


def check_partition(
    echo: Any,
    *,
    user: str,
    author: str,
    thread: str,
    user_explicit: bool = True,
) -> str | None:
    """Compare a Prismind ``partition`` echo with what the caller asked for.

    Returns ``None`` when the echo matches, else a message naming both sides.
    ``author`` and ``thread`` are always compared, verbatim: an echo whose
    author is Prismind's canonical form of what was sent is still a mismatch,
    because the adapter cannot tell a canonicalisation from a mix-up
    (msg-2449 B-Δ3).  ``user`` is compared only when the caller gave it
    explicitly; ``user_explicit`` defaults to ``True`` so a caller that
    forgets to say is compared (fail-closed, msg-1871 §B3).  Pinned by
    ``tests/unit/test_session_thread_partition.py::TestM9UserExplicit`` and
    ``::TestM16AuthorCanonicalisation``.
    """
    if not isinstance(echo, dict):
        return "Prismind response has no partition echo"
    mismatches = []
    if echo.get("author") != author:
        mismatches.append(f"author requested {author!r}, echoed {echo.get('author')!r}")
    if echo.get("thread") != thread:
        mismatches.append(f"thread requested {thread!r}, echoed {echo.get('thread')!r}")
    if user_explicit and echo.get("user") != user:
        mismatches.append(f"user requested {user!r}, echoed {echo.get('user')!r}")
    if mismatches:
        return "partition mismatch: " + "; ".join(mismatches)
    return None


# === Type Definitions ===


class SetupProjectResult(TypedDict, total=False):
    """Result from setup_project operation."""

    success: bool
    project_id: str
    name: str
    root_folder_id: str  # Google Drive folder ID (unique project identifier)
    spreadsheet_id: str
    message: str


class DocumentTypeInfo(TypedDict, total=False):
    """Document type information."""

    type_id: str
    name: str
    folder_name: str
    scope: str  # "global" or "project"
    description: str


def parse_list_identities(response: Any) -> list[str]:
    """Names out of a Prismind ``list_identities`` response, or raise.

    See :meth:`PrismindAdapter.list_identities` for the contract. Raises
    ``RuntimeError`` on any deviation instead of skipping the odd record: a
    dropped record would shrink the list the sender pushes to Conclair.
    Pinned by tests/unit/test_identity_registry_sender.py::test_prismind_list_identities_contract.

    The exception message names only a failure category and positions, never
    a response value, so an identity record cannot reach a log through it.
    Pinned by
    tests/unit/test_identity_registry_sender.py::test_list_identities_errors_carry_no_identity_value.
    """
    if not isinstance(response, dict):
        raise RuntimeError(
            f"list_identities unusable: response is {type(response).__name__}, not dict"
        )
    if response.get("success") is not True:
        raise RuntimeError("list_identities unusable: 'success' is not true")
    records = response.get("identities")
    if not isinstance(records, list):
        raise RuntimeError("list_identities unusable: 'identities' is not a list")
    names: list[str] = []
    for index, record in enumerate(records):
        name = record.get("identity_name") if isinstance(record, dict) else None
        if not isinstance(name, str):
            raise RuntimeError(
                f"list_identities unusable: record {index} has no string identity_name"
            )
        names.append(name)
    return names


class Document(BaseModel):
    """Document model from knowledge search."""

    id: str
    content: str
    metadata: dict[str, Any] = {}
    score: float = 0.0


def _refusal(recorded: PrismindPeerMismatch) -> PrismindPeerMismatch:
    """The error a refused socket ends the UDS session with.

    A new ``PrismindPeerMismatch`` caused by the recorded one, so the recorded
    one keeps its own cause (e.g. the credential-read ``OSError``) and is
    never given the SDK's wrapper -- which may contain it -- as its cause:
    the chain stays acyclic (pinned by
    tests/unit/test_prismind_uds_session.py::test_mismatch_is_raised_as_peer_mismatch_on_the_get
    and ::test_unreadable_peer_on_the_get_keeps_its_cause).
    """
    return PrismindPeerMismatch(str(recorded))


class PrismindAdapter(MCPBaseAdapter):
    """Adapter for Prismind MCP service.

    Provides methods for knowledge management, document operations,
    and project management via MCP tool calls.
    """

    def __init__(
        self,
        sse_url: str,
        timeout: float = 30.0,
        opt_in_categories: Iterable[str] | None = None,
        *,
        endpoint: PrismindEndpoint | None = None,
        auth: "PrismindCallAuth | None" = None,
    ) -> None:
        """Initialize the adapter.

        Args:
            sse_url: SSE endpoint URL of Prismind.
            timeout: Request timeout in seconds.
            opt_in_categories: Opt-in knowledge categories. ``None`` reads
                ``settings.knowledge_opt_in_categories`` on first use. The
                value is frozen once, so a generator is consumed once. A
                bare ``str`` raises ``TypeError`` instead of being split into
                characters
                (``tests/unit/test_knowledge_opt_in.py::test_adapter_refuses_a_bare_string``).
        """
        if isinstance(opt_in_categories, (str, bytes)):
            raise TypeError(
                "opt_in_categories must be an iterable of category names, "
                f"not a single string ({opt_in_categories!r})"
            )
        super().__init__(sse_url, timeout)
        # Q-1: built by adapters/prismind_factory.py. ``endpoint`` None means
        # a TCP adapter for ``sse_url`` (the pre-Q-1 shape, kept for tests).
        # Given both, they must name the same place: one endpoint authority
        # (pinned by tests/unit/test_prismind_factory.py::test_adapter_refuses_inconsistent_endpoint).
        if endpoint is not None and normalize_sse_url(endpoint.sse_url) != self.sse_url:
            raise ValueError(
                f"sse_url {self.sse_url!r} does not match endpoint {endpoint.display!r}"
            )
        self._endpoint: PrismindEndpoint = endpoint or PrismindEndpoint(
            kind="tcp", target=self.sse_url
        )
        self._auth = auth
        self._opt_in: frozenset[str] | None = (
            None
            if opt_in_categories is None
            else frozenset(c for c in opt_in_categories if c)
        )

    @property
    def endpoint(self) -> PrismindEndpoint:
        """The endpoint this adapter talks to."""
        return self._endpoint

    @property
    def auth(self) -> "PrismindCallAuth | None":
        """The immutable auth bound by the factory (None: no principal).

        In UDS mode :meth:`call_tool` sends it in ``_meta``.
        """
        return self._auth

    @asynccontextmanager
    async def _get_session(
        self, on_request_written: Callable[[Any], None] | None = None
    ) -> AsyncGenerator[ClientSession, None]:
        """A new MCP session; over the peer-checked UDS client in UDS mode.

        In UDS mode ``on_request_written`` is given to the transport, which
        calls it with each HTTP request whose body it wrote to the socket.

        A refused socket ends the session at once with ``PrismindPeerMismatch``.
        The pinned SDK's POST writer swallows a POST's error and leaves the
        session waiting, so the backend reports every refused socket here and
        the session's scope is cancelled (pinned by
        tests/unit/test_prismind_uds_session.py::test_mismatched_post_peer_sends_no_post
        and ::test_mismatch_is_raised_as_peer_mismatch_on_the_get).
        """
        if not self._endpoint.is_uds:
            async with super()._get_session() as session:
                yield session
            return
        refused: list[PrismindPeerMismatch] = []
        try:
            with anyio.CancelScope() as scope:

                def on_peer_mismatch(exc: PrismindPeerMismatch) -> None:
                    refused.append(exc)
                    scope.cancel()

                async with self._uds_streams(on_peer_mismatch, on_request_written) as (
                    read,
                    write,
                ):
                    async with ClientSession(read, write) as session:
                        await session.initialize()
                        yield session
        except BaseException:
            # Whatever the SDK wrapped it in, a refused socket surfaces as
            # PrismindPeerMismatch; anything else propagates untouched.
            if refused:
                raise _refusal(refused[0]) from refused[0]
            raise
        if refused:
            raise _refusal(refused[0]) from refused[0]

    @asynccontextmanager
    async def _uds_streams(
        self,
        on_peer_mismatch: Callable[[PrismindPeerMismatch], None],
        on_request_written: Callable[[Any], None] | None = None,
    ) -> AsyncGenerator[tuple[Any, Any], None]:
        """The read / write streams over the peer-checked socket (a test seam)."""
        async with sse_client(
            self._endpoint.sse_url,
            sse_read_timeout=self.timeout,
            httpx_client_factory=uds_client_factory(
                self._endpoint,
                on_peer_mismatch=on_peer_mismatch,
                on_request_written=on_request_written,
            ),
        ) as (read, write):
            yield read, write

    async def call_tool(self, name: str, arguments: dict[str, Any]) -> Any:
        """Call a Prismind tool; in UDS mode, with the bound principal.

        TCP mode: exactly :meth:`MCPBaseAdapter.call_tool`, no ``_meta``
        (tests/unit/test_prismind_principal.py::test_tcp_sends_no_meta).

        UDS mode (r3 Obj-2-2): :func:`uds_call_refusal` runs on the final
        arguments before a socket is opened; a refused call opens no
        connection at all (::test_wire_d_no_principal_opens_no_connection).
        A sent call carries ``_meta`` built here and nowhere else: the
        mapped user and a new ``uuid4`` request id (::test_wire_a_uncached_tool_call).
        Every adapter path -- the wrappers and ``call()`` -- ends here.
        """
        if not self._endpoint.is_uds:
            _log_call(None, tool=name, endpoint=self._endpoint, auth=None)
            return await super().call_tool(name, arguments)

        # One snapshot is both checked and sent: a caller mutating its dict
        # while the session opens changes neither (r1 Obj-1-1 on #202;
        # ::test_arguments_mutated_during_session_open_are_not_sent).
        arguments = dict(arguments)
        request_id = str(uuid.uuid4())
        auth = self._auth
        log = {"tool": name, "endpoint": self._endpoint, "auth": auth, "request_id": request_id}
        _log_call("attempted", **log)
        refusal = uds_call_refusal(name, arguments, auth)
        if refusal is not None:
            _log_call("refused_locally", reason=refusal.reason, **log)
            raise refusal
        assert auth is not None
        meta = {PRINCIPAL_META_KEY: auth.user, REQUEST_ID_META_KEY: request_id}
        try:
            written = _on_tools_call_written(request_id, lambda: _log_call("sent", **log))
            async with self._get_session(written) as session:
                result = await session.call_tool(name, arguments, meta=meta)
                return self._tool_result_content(name, result)
        except Exception as e:
            if _is_peer_mismatch(e):
                _log_call("peer_mismatch", **log)
            raise

    async def batch_call(
        self,
        operations: list[tuple[str, dict[str, Any]]],
        parallel: bool = True,
    ) -> list[Any]:
        """Refused in UDS mode, before anything is sent (r4 §2.2); TCP as before.

        Pinned by tests/unit/test_prismind_principal.py::test_uds_batch_refused_even_when_valid.
        """
        if self._endpoint.is_uds:
            for name, _ in operations:
                _log_call(
                    "refused_locally",
                    tool=name,
                    endpoint=self._endpoint,
                    auth=self._auth,
                    reason="batch_refused",
                )
            raise PrismindPrincipalRefused(
                "batch_refused", "batch_call is not available on Prismind's principal socket"
            )
        return await super().batch_call(operations, parallel)

    def __getattr__(self, name: str) -> Any:
        """Dynamic tool dispatch; refused in UDS mode (r4 §2.2).

        Pinned by tests/unit/test_prismind_principal.py::test_uds_getattr_refused.
        """
        if not name.startswith("_"):
            endpoint = self.__dict__.get("_endpoint")
            if endpoint is not None and endpoint.is_uds:
                _log_call(
                    "refused_locally",
                    tool=name,
                    endpoint=endpoint,
                    auth=self.__dict__.get("_auth"),
                    reason="dynamic_call_refused",
                )
                raise PrismindDynamicCallRefused(
                    "dynamic_call_refused",
                    f"{type(self).__name__} defines no method {name!r}",
                )
        return super().__getattr__(name)

    @property
    def opt_in_categories(self) -> frozenset[str]:
        """The opt-in categories this adapter applies."""
        if self._opt_in is None:
            from magickit.config import get_settings

            self._opt_in = frozenset(
                c for c in get_settings().knowledge_opt_in_categories if c
            )
        return self._opt_in

    async def _supports_exclude_categories(self) -> bool:
        """Whether Prismind's ``search_knowledge`` takes ``exclude_categories``.

        Read from the tool's inputSchema. A failed read counts as "no" and
        is not cached, so the search falls back to the after-cut filter
        (``tests/unit/test_knowledge_opt_in.py::test_probe_failure_is_a_no_that_is_not_kept``).
        Either answer is reused for ``_SCHEMA_TTL`` seconds and then asked
        again (``::test_probe_yes_is_kept_for_a_while_then_asked_again``,
        ``::test_probe_no_is_kept_for_a_while_then_asked_again``).
        """
        now = time.monotonic()
        cached = _exclude_support_cache.get(self.sse_url)
        if cached is not None:
            supported, at = cached
            if now - at < _SCHEMA_TTL:
                return supported
        try:
            schemas = await self.get_tool_schemas()
        except Exception as e:  # noqa: BLE001 - unknown = filter after the cut
            logger.warning("Prismind tool schema unavailable", error=str(e))
            return False
        supported = False
        for tool in schemas:
            if tool.get("name") != "search_knowledge":
                continue
            schema = tool.get("inputSchema") or {}
            properties = schema.get("properties") if isinstance(schema, dict) else None
            supported = isinstance(properties, dict) and "exclude_categories" in properties
            break
        _exclude_support_cache[self.sse_url] = (supported, now)
        return supported

    def _exclusion_rejected(self, plan: OptInPlan, error: str) -> bool:
        """Whether a search was Prismind refusing ``exclude_categories``.

        ``error`` is the failure text, from a failed call or from a delivered
        ``{"success": false, "error": ...}`` reply (:func:`_reply_error`;
        gate objection round 2 #1 on PR #178). True only when the plan sent
        the argument and the text is a validation refusal *of that argument*
        (:func:`is_exclusion_rejection`): an unrelated failure that merely
        echoes the argument name is not one (gate objection round 2 #2).
        Then the cached "yes" for this URL is dropped, and the caller retries
        once with :meth:`OptInPlan.without_server` (a Prismind rolled back
        at the same URL:
        ``tests/unit/test_knowledge_opt_in.py::test_rolled_back_prismind_is_retried_without_exclusion``,
        ``::test_tool_rolled_back_prismind_is_retried_without_exclusion``;
        echoed name, no retry and cache kept:
        ``::test_echoed_argument_in_other_failure_is_not_retried``,
        ``::test_tool_echoed_argument_in_other_failure_is_not_retried``).
        """
        if plan.status != "server" or not is_exclusion_rejection(error):
            return False
        _exclude_support_cache.pop(self.sse_url, None)
        logger.warning(
            "Prismind rejected exclude_categories; retrying with the after-cut filter"
        )
        return True

    async def search_knowledge_reply(
        self, arguments: dict[str, Any], requested_category: str
    ) -> tuple[dict[str, Any], OptInPlan]:
        """Run Prismind's ``search_knowledge`` for the ``knowledge_search`` tool.

        Adds the opt-in plan's arguments to ``arguments`` and returns the
        reply (as :meth:`call_knowledge_tool`) with the plan that produced
        it. The rows are not filtered here: the tool judges each row once.

        Raises:
            PrismindCallError: as :meth:`call_knowledge_tool`.
        """
        plan = await self.opt_in_plan(requested_category)
        try:
            reply = await self.call_knowledge_tool(
                "search_knowledge", {**arguments, **plan.arguments()}
            )
        except PrismindCallError as e:
            if not self._exclusion_rejected(plan, str(e)):
                raise
            reply = None
        if reply is not None and (
            reply["success"] or not self._exclusion_rejected(plan, _reply_error(reply))
        ):
            return reply, plan
        plan = plan.without_server()
        reply = await self.call_knowledge_tool(
            "search_knowledge", {**arguments, **plan.arguments()}
        )
        return reply, plan

    async def opt_in_plan(
        self, requested_category: str = "", include_opt_in: bool = False
    ) -> OptInPlan:
        """Decide how a knowledge search for ``requested_category`` handles opt-in rows.

        ``include_opt_in`` is for Magickit's own count / copy / export /
        orphan-detection reads only. It is a Python argument of this adapter
        and is not an argument of any MCP tool
        (``tests/unit/test_knowledge_opt_in.py::test_no_mcp_tool_takes_include_opt_in``;
        its five callers: ``::test_only_the_count_copy_export_and_orphan_reads_include_opt_in``).
        """
        opt_in = self.opt_in_categories
        if include_opt_in:
            return OptInPlan("not_applied", (), opt_in)
        exclude = tuple(sorted(opt_in - {requested_category}))
        if not exclude:
            return OptInPlan("none_needed", (), opt_in)
        if await self._supports_exclude_categories():
            return OptInPlan("server", exclude, opt_in)
        return OptInPlan("post_filter", exclude, opt_in)

    # Thread pre-check result, cached per adapter instance (msg-1871 §B2).
    # ``None`` = not checked yet.  The cache is never invalidated: after the
    # Prismind server is upgraded, the adapter must be recreated for the new
    # schema to be seen.  The session tools build one adapter per call, so in
    # practice the check runs once per tool call.
    _thread_supported: bool | None = None
    _thread_missing: tuple[str, ...] = ()

    async def ensure_thread_supported(self) -> None:
        """Refuse a ``thread``-carrying call unless Prismind declares ``thread``.

        Reads the ``inputSchema`` of every tool in :data:`THREAD_SESSION_TOOLS`
        (read side and save side) and raises
        :class:`PrismindThreadUnsupportedError` if any of them lacks a
        ``thread`` property.  It runs before the session tool is called, so a
        refused call writes nothing.  The answer is cached on this instance;
        recreate the adapter after a server upgrade.
        """
        if self._thread_supported is None:
            schemas = await self.get_tool_schemas()
            by_name = {s.get("name"): s for s in schemas if isinstance(s, dict)}
            missing = []
            for tool in THREAD_SESSION_TOOLS:
                schema = (by_name.get(tool) or {}).get("inputSchema") or {}
                props = schema.get("properties") if isinstance(schema, dict) else None
                if not isinstance(props, dict) or "thread" not in props:
                    missing.append(tool)
            self._thread_missing = tuple(missing)
            self._thread_supported = not missing
        if not self._thread_supported:
            raise PrismindThreadUnsupportedError(
                "Prismind does not support thread partitions: "
                f"no 'thread' in the inputSchema of {', '.join(self._thread_missing)}. "
                "Nothing was sent."
            )

    async def health_check(self) -> bool:
        """Check if Prismind service is healthy.

        Returns:
            True if the service is healthy, False otherwise.
        """
        try:
            tools = await self.list_tools()
            # Check if expected tools are available
            expected = {"search_knowledge", "add_knowledge", "list_projects"}
            return expected.issubset(set(tools))
        except Exception as e:
            logger.warning("Prismind health check failed", error=str(e))
            return False

    async def search(
        self,
        query: str,
        n: int = 5,
        filter_metadata: dict[str, Any] | None = None,
    ) -> list[Document]:
        """Search for relevant knowledge.

        Goes through :meth:`search_knowledge`, so the opt-in rule is applied
        in one place.

        Args:
            query: Search query.
            n: Number of results to return.
            filter_metadata: Optional metadata filter (category, tags, etc.).

        Returns:
            List of relevant documents.
        """
        filter_metadata = filter_metadata or {}
        rows = await self.search_knowledge(
            query,
            category=filter_metadata.get("category") or "",
            project=filter_metadata.get("project") or "",
            tags=filter_metadata.get("tags") or None,
            limit=n,
        )
        return self._parse_documents(rows)

    async def index(
        self,
        documents: list[dict[str, Any]],
        collection: str = "default",
    ) -> dict[str, Any]:
        """Index documents (add knowledge).

        Args:
            documents: Documents to index. Each should have 'content' and optionally 'metadata'.
            collection: Collection/category name.

        Returns:
            Indexing result with count and status.
        """
        results = []
        for doc in documents:
            arguments: dict[str, Any] = {
                "content": doc.get("content", ""),
                "category": collection,
            }
            if "metadata" in doc:
                if "tags" in doc["metadata"]:
                    arguments["tags"] = doc["metadata"]["tags"]
                if "source" in doc["metadata"]:
                    arguments["source"] = doc["metadata"]["source"]

            success, result = await self._call_tool_safe("add_knowledge", arguments)
            results.append({"success": success, "result": result})

        logger.info(
            "Indexed documents via MCP",
            count=len(documents),
            collection=collection,
        )

        return {
            "indexed": len([r for r in results if r["success"]]),
            "failed": len([r for r in results if not r["success"]]),
            "details": results,
        }

    async def get_context(
        self,
        query: str,
        max_tokens: int = 2000,
    ) -> str:
        """Get relevant context for a query.

        Args:
            query: Query to get context for.
            max_tokens: Maximum tokens to return.

        Returns:
            Concatenated relevant context.
        """
        documents = await self.search(query, n=5)

        # Concatenate document contents
        context_parts = []
        for doc in documents:
            context_parts.append(doc.content)

        context = "\n\n---\n\n".join(context_parts)

        # Truncate if too long (rough estimate: 4 chars per token)
        max_chars = max_tokens * 4
        if len(context) > max_chars:
            context = context[:max_chars] + "..."

        return context

    async def delete_knowledge(
        self,
        knowledge_id: str,
        project: str = "",
        user: str = "",
    ) -> dict[str, Any]:
        """Delete a knowledge entry.

        Args:
            knowledge_id: ID of the knowledge entry to delete.
            project: Project ID for validation (optional).
            user: User identifier for multi-user support.

        Returns:
            Dict with success status and message.
        """
        arguments: dict[str, Any] = {"knowledge_id": knowledge_id}
        if project:
            arguments["project"] = project
        if user:
            arguments["user"] = user

        logger.info(
            "Deleting knowledge via MCP",
            knowledge_id=knowledge_id,
            project=project,
        )

        success, result = await self._call_tool_safe("delete_knowledge", arguments)
        if not success:
            raise RuntimeError(f"delete_knowledge failed: {result}")

        return self._parse_json_result(result)

    async def call_knowledge_tool(
        self, name: str, arguments: dict[str, Any]
    ) -> dict[str, Any]:
        """Call a Prismind knowledge tool and return its reply as a dict.

        Unlike :meth:`search_knowledge` / :meth:`delete_knowledge`, a failure
        is never folded into an ordinary-looking value: those return
        ``[{"success": false, ...}]`` / ``{"success": false, ...}`` without
        raising, which let ``cleanup_documents`` count deletions that never
        happened (Prismind's ``delete_knowledge`` answered "name 'user' is
        not defined" on every call from 2026-02-04 to prismind#45).

        Args:
            name: Prismind tool name (``search_knowledge`` / ``add_knowledge`` /
                ``get_knowledge`` / ``delete_knowledge``).
            arguments: Tool arguments.

        Returns:
            The reply, which carries a boolean ``success``. The caller still
            has to read it: ``success: false`` is an answer, not an outage.

        Raises:
            PrismindCallError: the call failed, or the reply is not a JSON
                object with a boolean ``success``.
        """
        ok, result = await self._call_tool_safe(name, arguments)
        if not ok:
            raise PrismindCallError(f"{name}: {result}")
        parsed = self._parse_json_result(result)
        if not isinstance(parsed.get("success"), bool):
            raise PrismindCallError(f"{name}: unexpected reply {str(result)[:200]}")
        return parsed

    # === Helper methods ===

    def _parse_documents(self, result: Any) -> list[Document]:
        """Parse search result to Document list."""
        if result is None:
            return []

        data = self._parse_list_result(result)
        documents = []

        for item in data:
            if isinstance(item, dict):
                documents.append(
                    Document(
                        id=item.get("id", item.get("knowledge_id", "")),
                        content=item.get("content", ""),
                        metadata={
                            "category": item.get("category", ""),
                            "tags": item.get("tags", []),
                            "source": item.get("source", ""),
                        },
                        score=item.get("score", item.get("similarity", 0.0)),
                    )
                )

        return documents

    def _parse_json_result(self, result: Any) -> dict[str, Any]:
        """Parse tool result to dict."""
        if result is None:
            return {}
        if isinstance(result, dict):
            return result
        if isinstance(result, str):
            try:
                data = json.loads(result)
                if isinstance(data, dict):
                    return data
                return {"result": data}
            except json.JSONDecodeError:
                return {"result": result}
        return {"result": result}

    def _parse_list_result(self, result: Any) -> list[dict[str, Any]]:
        """Parse tool result to list."""
        if result is None:
            return []
        if isinstance(result, list):
            return result
        if isinstance(result, str):
            try:
                data = json.loads(result)
                if isinstance(data, list):
                    return data
                if isinstance(data, dict):
                    # Try common list keys
                    for key in ["results", "items", "documents", "knowledge", "projects"]:
                        if key in data and isinstance(data[key], list):
                            return data[key]
                    return [data]
                return [{"result": data}]
            except json.JSONDecodeError:
                return [{"result": result}]
        return [{"result": result}]

    # === Document Type Methods ===

    async def find_similar_document_type(
        self,
        type_query: str,
        threshold: float = 0.75,
        user: str = "",
    ) -> dict[str, Any]:
        """Find a document type semantically similar to the query.

        Uses RAG-based semantic search (BGE-M3 embeddings) for multilingual
        matching. For example, "api仕様" can match "api_spec".

        Args:
            type_query: Search query (type name, ID, or description)
            threshold: Minimum similarity score (0.0-1.0)
            user: User identifier for multi-user support

        Returns:
            Dict containing:
            - found: Whether a match was found
            - type_id: Matched type ID (if found)
            - name: Matched type name (if found)
            - folder_name: Matched type folder name (if found)
            - similarity: Similarity score (if found)
            - message: Status message
        """
        logger.info(
            "Finding similar document type",
            type_query=type_query,
            threshold=threshold,
        )

        arguments: dict[str, Any] = {"type_query": type_query, "threshold": threshold}
        if user:
            arguments["user"] = user

        success, result = await self._call_tool_safe(
            "find_similar_document_type",
            arguments,
        )

        if not success:
            logger.warning(
                "find_similar_document_type failed, returning not found",
                error=result,
            )
            return {
                "found": False,
                "type_id": "",
                "name": "",
                "folder_name": "",
                "similarity": 0.0,
                "message": f"Search failed: {result}",
            }

        return self._parse_json_result(result)

    # === Task Management Methods ===

    async def get_progress(
        self,
        project: str = "",
        phase: str = "",
        user: str = "",
    ) -> dict[str, Any]:
        """Get project progress with tasks.

        Args:
            project: Project ID (empty for current project)
            phase: Filter by specific phase (empty for all)
            user: User identifier for multi-user support

        Returns:
            Dict containing phases and tasks
        """
        arguments: dict[str, Any] = {}
        if user:
            arguments["user"] = user
        if project:
            arguments["project"] = project
        if phase:
            arguments["phase"] = phase

        logger.info("Getting progress via MCP", project=project, phase=phase)

        success, result = await self._call_tool_safe("get_progress", arguments)
        if not success:
            raise RuntimeError(f"get_progress failed: {result}")

        return self._parse_json_result(result)

    async def add_task(
        self,
        phase: str,
        task_id: str,
        name: str,
        description: str = "",
        project: str = "",
        priority: str = "medium",
        category: str = "",
        blocked_by: list[str] | None = None,
        user: str = "",
    ) -> dict[str, Any]:
        """Add a new task.

        Args:
            phase: Phase name (e.g., "Phase 2")
            task_id: Task ID (e.g., "T01")
            user: User identifier for multi-user support
            name: Task name
            description: Task description
            project: Project ID (empty for current)
            priority: Priority level (high/medium/low)
            category: Task category (bug/feature/refactor/design/test)
            blocked_by: List of task IDs this task depends on

        Returns:
            Dict with success status and message
        """
        arguments: dict[str, Any] = {
            "phase": phase,
            "task_id": task_id,
            "name": name,
        }
        if description:
            arguments["description"] = description
        if project:
            arguments["project"] = project
        if priority and priority != "medium":
            arguments["priority"] = priority
        if category:
            arguments["category"] = category
        if blocked_by:
            arguments["blocked_by"] = blocked_by
        if user:
            arguments["user"] = user

        logger.info(
            "Adding task via MCP",
            task_id=task_id,
            name=name,
            phase=phase,
            user=user,
        )

        success, result = await self._call_tool_safe("add_task", arguments)
        if not success:
            raise RuntimeError(f"add_task failed: {result}")

        return self._parse_json_result(result)

    async def start_task(
        self,
        task_id: str,
        phase: str = "",
        project: str = "",
        notes: str = "",
        user: str = "",
    ) -> dict[str, Any]:
        """Start a task (set status to in_progress).

        Args:
            task_id: Task ID
            phase: Phase name (required if task_id is ambiguous across phases)
            project: Project ID (empty for current)
            notes: Optional notes
            user: User identifier for multi-user support

        Returns:
            Dict with success status and message
        """
        arguments: dict[str, Any] = {"task_id": task_id}
        if phase:
            arguments["phase"] = phase
        if project:
            arguments["project"] = project
        if notes:
            arguments["notes"] = notes
        if user:
            arguments["user"] = user

        logger.info("Starting task via MCP", task_id=task_id)

        success, result = await self._call_tool_safe("start_task", arguments)
        if not success:
            raise RuntimeError(f"start_task failed: {result}")

        return self._parse_json_result(result)

    async def complete_task(
        self,
        task_id: str,
        phase: str = "",
        project: str = "",
        notes: str = "",
        user: str = "",
    ) -> dict[str, Any]:
        """Complete a task (set status to completed).

        Args:
            task_id: Task ID
            phase: Phase name (required if task_id is ambiguous across phases)
            project: Project ID (empty for current)
            notes: Completion notes
            user: User identifier for multi-user support

        Returns:
            Dict with success status and message
        """
        arguments: dict[str, Any] = {"task_id": task_id}
        if phase:
            arguments["phase"] = phase
        if project:
            arguments["project"] = project
        if notes:
            arguments["notes"] = notes
        if user:
            arguments["user"] = user

        logger.info("Completing task via MCP", task_id=task_id)

        success, result = await self._call_tool_safe("complete_task", arguments)
        if not success:
            raise RuntimeError(f"complete_task failed: {result}")

        return self._parse_json_result(result)

    async def block_task(
        self,
        task_id: str,
        reason: str,
        phase: str = "",
        project: str = "",
        user: str = "",
    ) -> dict[str, Any]:
        """Block a task with a reason.

        Args:
            task_id: Task ID
            reason: Reason for blocking
            phase: Phase name (required if task_id is ambiguous across phases)
            project: Project ID (empty for current)
            user: User identifier for multi-user support

        Returns:
            Dict with success status and message
        """
        arguments: dict[str, Any] = {
            "task_id": task_id,
            "reason": reason,
        }
        if phase:
            arguments["phase"] = phase
        if project:
            arguments["project"] = project
        if user:
            arguments["user"] = user

        logger.info("Blocking task via MCP", task_id=task_id, reason=reason)

        success, result = await self._call_tool_safe("block_task", arguments)
        if not success:
            raise RuntimeError(f"block_task failed: {result}")

        return self._parse_json_result(result)

    async def update_task_status(
        self,
        task_id: str,
        status: str,
        phase: str = "",
        project: str = "",
        notes: str = "",
        user: str = "",
    ) -> dict[str, Any]:
        """Update task status.

        Args:
            task_id: Task ID
            status: New status (not_started/in_progress/completed/blocked)
            phase: Phase name (required if task_id is ambiguous across phases)
            project: Project ID (empty for current)
            notes: Optional notes
            user: User identifier for multi-user support

        Returns:
            Dict with success status and message
        """
        arguments: dict[str, Any] = {
            "task_id": task_id,
            "status": status,
        }
        if phase:
            arguments["phase"] = phase
        if project:
            arguments["project"] = project
        if notes:
            arguments["notes"] = notes
        if user:
            arguments["user"] = user

        logger.info(
            "Updating task status via MCP",
            task_id=task_id,
            status=status,
        )

        success, result = await self._call_tool_safe("update_task_status", arguments)
        if not success:
            raise RuntimeError(f"update_task_status failed: {result}")

        return self._parse_json_result(result)

    async def search_knowledge(
        self,
        query: str,
        category: str = "",
        project: str = "",
        tags: list[str] | None = None,
        limit: int = 10,
        user: str = "",
        include_opt_in: bool = False,
    ) -> list[dict[str, Any]]:
        """Search knowledge base.

        Rows of an opt-in category (:meth:`opt_in_plan`) are left out unless
        ``category`` names that category.

        Args:
            query: Search query
            category: Filter by category
            project: Filter by project
            tags: Filter by tags
            limit: Maximum results
            user: User identifier for multi-user support
            include_opt_in: Return opt-in rows too. Only for Magickit's own
                count / copy / export / orphan-detection reads; not exposed
                by any MCP tool.

        Returns:
            List of matching knowledge entries
        """
        plan = await self.opt_in_plan(category, include_opt_in=include_opt_in)
        arguments: dict[str, Any] = {
            "query": query,
            "limit": limit,
        }
        if category:
            arguments["category"] = category
        if project:
            arguments["project"] = project
        if tags:
            arguments["tags"] = tags
        if user:
            arguments["user"] = user

        # Length only: search() and get_context() reach this method too, and
        # they logged no query text before (gate objection round 1 #3 on
        # PR #178).
        logger.info(
            "Searching knowledge via MCP",
            query_length=len(query),
            user=user,
            opt_in_exclusion=plan.status,
        )

        success, result = await self._call_tool_safe(
            "search_knowledge", {**arguments, **plan.arguments()}
        )
        if self._exclusion_rejected(
            plan, str(result) if not success else _reply_error(result)
        ):
            plan = plan.without_server()
            success, result = await self._call_tool_safe(
                "search_knowledge", {**arguments, **plan.arguments()}
            )
        if not success:
            raise RuntimeError(f"search_knowledge failed: {result}")

        rows, dropped = plan.split(self._parse_list_result(result), category)
        if dropped:
            logger.info(
                "Dropped opt-in knowledge rows",
                dropped=dropped,
                opt_in_exclusion=plan.status,
            )
        return rows

    async def add_knowledge(
        self,
        content: str,
        category: str = "",
        project: str = "",
        tags: list[str] | None = None,
        source: str = "",
        user: str = "",
    ) -> dict[str, Any]:
        """Add knowledge entry.

        Args:
            content: Knowledge content
            category: Category
            project: Project ID
            tags: Tags
            source: Source reference
            user: User identifier for multi-user support

        Returns:
            Dict with success status and knowledge_id
        """
        arguments: dict[str, Any] = {"content": content}
        if user:
            arguments["user"] = user
        if category:
            arguments["category"] = category
        if project:
            arguments["project"] = project
        if tags:
            arguments["tags"] = tags
        if source:
            arguments["source"] = source

        logger.info("Adding knowledge via MCP", content_length=len(content))

        success, result = await self._call_tool_safe("add_knowledge", arguments)
        if not success:
            raise RuntimeError(f"add_knowledge failed: {result}")

        return self._parse_json_result(result)

    # === Session management methods ===

    async def start_session(
        self,
        project: str = "",
        user: str = "",
        author: str = "",
        embodiment: str | None = None,
        thread: str = "",
    ) -> dict[str, Any]:
        """Start a session and load saved state.

        Args:
            project: Project ID (empty for current)
            user: User identifier for multi-user support
            author: Context author/role partition (empty for default context)
            embodiment: ADR-2026-05-29-12 self-declared runtime form,
                forwarded to SessionState. ``None`` skips the declaration.
            thread: Thread partition under ``author`` (empty for the
                author-level context).  Non-empty triggers
                :meth:`ensure_thread_supported` first.

        Returns:
            Dict with session context (project, current_phase, current_task, etc.)
        """
        arguments: dict[str, Any] = {}
        if project:
            arguments["project"] = project
        if user:
            arguments["user"] = user
        if author:
            arguments["author"] = author
        if embodiment is not None:
            arguments["embodiment"] = embodiment
        if thread:
            # Sent only when non-empty, and only after the server proved it
            # declares ``thread`` (msg-1871 §B1/§B2).
            await self.ensure_thread_supported()
            arguments["thread"] = thread

        logger.info("Starting session via MCP", project=project, user=user)

        success, result = await self._call_tool_safe("start_session", arguments)
        if not success:
            raise RuntimeError(f"start_session failed: {result}")

        return self._parse_json_result(result)

    async def end_session(
        self,
        summary: str = "",
        next_action: str = "",
        blockers: list[str] | None = None,
        notes: str = "",
        project: str = "",
        user: str = "",
        author: str = "",
        embodiment: str | None = None,
        thread: str = "",
    ) -> dict[str, Any]:
        """End the session and save state.

        Args:
            summary: Work summary for this session
            next_action: Recommended next action for next session
            blockers: List of blockers.  ``None`` (the default) means "not
                provided".  Any list -- ``[]`` included -- is sent, so ``[]``
                reaches the store as "no blockers" instead of being dropped
                (chatroom T-checkpoint-silent-partial-write msg-1188 §2 D3d-2).
            notes: Notes to pass to next session
            project: Project ID (uses current if empty)
            user: User identifier for multi-user support
            author: Context author/role partition (empty for default context)
            embodiment: ADR-2026-05-29-12 self-declared runtime form.
            thread: Thread partition under ``author`` (empty for the
                author-level context).  Non-empty triggers
                :meth:`ensure_thread_supported` first.

        Returns:
            Dict with success status and session duration
        """
        arguments: dict[str, Any] = {}
        if summary:
            arguments["summary"] = summary
        if next_action:
            arguments["next_action"] = next_action
        if blockers is not None:
            arguments["blockers"] = blockers
        if notes:
            arguments["notes"] = notes
        if project:
            arguments["project"] = project
        if user:
            arguments["user"] = user
        if author:
            arguments["author"] = author
        if embodiment is not None:
            arguments["embodiment"] = embodiment
        if thread:
            # Sent only when non-empty, and only after the server proved it
            # declares ``thread`` (msg-1871 §B1/§B2).
            await self.ensure_thread_supported()
            arguments["thread"] = thread

        logger.info("Ending session via MCP", project=project, user=user)

        success, result = await self._call_tool_safe("end_session", arguments)
        if not success:
            raise RuntimeError(f"end_session failed: {result}")

        return self._parse_json_result(result)

    async def save_session(
        self,
        summary: str = "",
        next_action: str = "",
        blockers: list[str] | None = None,
        notes: str = "",
        current_phase: str = "",
        current_task: str = "",
        project: str = "",
        user: str = "",
        author: str = "",
        embodiment: str | None = None,
        *,
        clear_next_action: bool = False,
        thread: str = "",
    ) -> dict[str, Any]:
        """Save session state without ending.

        Args:
            summary: Work summary
            next_action: What to do next.  ``""`` (the default) means "not
                provided": the key is not sent and the store keeps its
                value.  Omitting it never clears anything.
            blockers: List of blockers.  ``None`` (the default) means "not
                provided".  Any list -- ``[]`` included -- is sent, so
                ``[]`` reaches the store as "no blockers" instead of being
                dropped (msg-1063 §3, D2a-2).
            notes: Notes
            current_phase: Update current phase
            current_task: Update current task
            project: Project ID (uses current if empty)
            user: User identifier for multi-user support
            author: Context author/role partition (empty for default context)
            embodiment: ADR-2026-05-29-12 self-declared runtime form.
            clear_next_action: Keyword-only explicit clear request for
                ``next_action`` (chatroom T-checkpoint-silent-partial-write
                msg-1105 §2).  When ``True`` the adapter sends
                ``next_action=""``; ``next_action`` itself must then be
                ``""``, otherwise the input is contradictory and
                ``ValueError`` is raised.  A separate flag rather than a
                ``None`` value, so an omitted argument and a clear can
                never be confused.
            thread: Thread partition under ``author`` (empty for the
                author-level context).  Non-empty triggers
                :meth:`ensure_thread_supported` first.

        Returns:
            Dict with success status

        Raises:
            ValueError: ``clear_next_action=True`` with a non-empty
                ``next_action``.
        """
        if clear_next_action and next_action != "":
            raise ValueError(
                "save_session: clear_next_action=True contradicts a non-empty "
                f"next_action ({next_action!r})"
            )
        arguments: dict[str, Any] = {}
        if summary:
            arguments["summary"] = summary
        if clear_next_action:
            # The clear is sent as "" and not as JSON null.  Prismind 3fbde90
            # server.py:1865 dispatches with ``args.get("next_action")``, so a
            # null and a missing key both arrive as ``None``, and
            # session_tools.py:346 (``next_action if next_action is not None
            # else existing``) keeps the old value: a null clear is a silent
            # no-op.  ``""`` passes ``is not None`` and is stored, and it is
            # Prismind's own "no value" form (msg-1103 §2/§3).
            arguments["next_action"] = ""
        elif next_action:
            arguments["next_action"] = next_action
        if blockers is not None:
            arguments["blockers"] = blockers
        if notes:
            arguments["notes"] = notes
        if current_phase:
            arguments["current_phase"] = current_phase
        if current_task:
            arguments["current_task"] = current_task
        if project:
            arguments["project"] = project
        if user:
            arguments["user"] = user
        if author:
            arguments["author"] = author
        if embodiment is not None:
            arguments["embodiment"] = embodiment
        if thread:
            # Sent only when non-empty, and only after the server proved it
            # declares ``thread`` (msg-1871 §B1/§B2).
            await self.ensure_thread_supported()
            arguments["thread"] = thread

        logger.info("Saving session via MCP", project=project, user=user)

        success, result = await self._call_tool_safe("save_session", arguments)
        if not success:
            raise RuntimeError(f"save_session failed: {result}")

        return self._parse_json_result(result)

    async def update_progress(
        self,
        current_phase: str = "",
        current_task: str = "",
        completed_task: str = "",
        blockers: list[str] | None = None,
        project: str = "",
        user: str = "",
        author: str = "",
        embodiment: str | None = None,
        thread: str = "",
    ) -> dict[str, Any]:
        """Update progress in the session.

        Args:
            current_phase: New current phase
            current_task: New current task
            completed_task: Task that was just completed
            blockers: Updated blockers
            project: Project ID (uses current if empty)
            user: User identifier for multi-user support
            author: Context author/role partition (empty for default context)
            embodiment: ADR-2026-05-29-12 self-declared runtime form.
            thread: Thread partition under ``author`` (empty for the
                author-level context).  Non-empty triggers
                :meth:`ensure_thread_supported` first.

        Returns:
            Dict with success status
        """
        arguments: dict[str, Any] = {}
        if current_phase:
            arguments["current_phase"] = current_phase
        if current_task:
            arguments["current_task"] = current_task
        if completed_task:
            arguments["completed_task"] = completed_task
        if blockers is not None:
            arguments["blockers"] = blockers
        if project:
            arguments["project"] = project
        if user:
            arguments["user"] = user
        if author:
            arguments["author"] = author
        if embodiment is not None:
            arguments["embodiment"] = embodiment
        if thread:
            # Sent only when non-empty, and only after the server proved it
            # declares ``thread`` (msg-1871 §B1/§B2).
            await self.ensure_thread_supported()
            arguments["thread"] = thread

        logger.info(
            "Updating progress via MCP",
            project=project,
            current_phase=current_phase,
            current_task=current_task,
        )

        # Prismind's tool is ``update_session_progress``; it has no
        # ``update_progress`` alias, and calling that name answered
        # ``Unknown tool`` (spirrow-prismind msg-213 (i), D-2).
        success, result = await self._call_tool_safe(
            "update_session_progress", arguments
        )
        if not success:
            raise RuntimeError(f"update_session_progress failed: {result}")

        return self._parse_json_result(result)

    async def list_context_authors(
        self,
        project: str,
        user: str = "",
    ) -> dict[str, Any]:
        """List the distinct context authors saved for a project.

        Each entry carries an ``identity`` object (or null) joined from the
        cross-project identity record (see ``upsert_identity``), so callers
        see ``allowed_roles`` without a second lookup.

        Args:
            project: Project ID to inspect
            user: Optional user filter (empty for all users)

        Returns:
            Dict with success status and an ``authors`` list
        """
        arguments: dict[str, Any] = {"project": project}
        if user:
            arguments["user"] = user

        logger.info("Listing context authors via MCP", project=project, user=user)

        success, result = await self._call_tool_safe("list_context_authors", arguments)
        if not success:
            raise RuntimeError(f"list_context_authors failed: {result}")

        return self._parse_json_result(result)

    async def get_identity(
        self,
        identity_name: str,
        user: str = "",
    ) -> dict[str, Any]:
        """Look up one identity record by name (cross-project, read-only).

        Backs Magickit's role × allowed_roles gate. Deliberately does NOT go
        through ``list_context_authors``: that call is project-scoped and
        enumerates saved session state, so an identity registered but never
        checkpointed in the queried project is simply absent from it. Reading
        the gate's input from there would report such an actor as
        "unregistered" and skip the check — measured on 2026-08-02,
        ``list_context_authors("spirrow-magickit")`` returns Bohr / Heisenberg
        / "" while ``Einstein`` and ``human`` are registered identities that do
        not appear.

        Args:
            identity_name: Stable identity slug (same value as the chatroom
                ``author`` / ``owner`` string).
            user: Owning user. Empty defers to Prismind's configured
                ``user_name`` — the same fallback ``upsert_identity`` applies,
                so a record registered without an explicit user is readable
                without one.

        Returns:
            ``{"success": bool, "found": bool, "identity": dict | None,
            "message": str}``. ``success=True, found=False`` is a well-formed
            "not registered" answer; ``success=False`` (or an ``error_type``
            envelope) means the lookup could not be performed and callers must
            NOT treat it as a permissive verdict.

            The shape is load-bearing, not descriptive: the gate's permissive
            branch is selected by ``found`` being *present and false*. A
            success response that omits it is treated as an unusable lookup,
            not as "not registered" -- so a Prismind that stops emitting the
            field fails closed instead of silently disarming the gate.

            The nested record is part of that shape: ``identity`` carries
            ``allowed_roles`` as ``list[str]`` (``IdentityInfo.to_dict``
            emits it unconditionally), and the gate compares against it
            directly. A non-list value is an unusable lookup rather than
            something to coerce -- a bare ``"naysayer"`` iterates to its
            characters, which would grant the role ``"n"``. An explicit
            ``[]`` is a legal record value ("no allowed roles"), not a
            violation.

        Raises:
            RuntimeError: transport-level failure (connection / timeout).
        """
        if not identity_name:
            raise ValueError("identity_name is required")

        arguments: dict[str, Any] = {"identity_name": identity_name}
        if user:
            arguments["user"] = user

        success, result = await self._call_tool_safe("get_identity", arguments)
        if not success:
            raise RuntimeError(f"get_identity failed: {result}")

        return self._parse_json_result(result)

    async def list_identities(self) -> list[str]:
        """Every registered identity name (Prismind ``list_identities``).

        Used only by ``core.identity_registry_sender`` (T-chatroom-ops-pass-
        identity PR-A1), over the loopback MCP endpoint. Not relayed to any
        MCP tool of Magickit (ruling msg-3052: no OAuth relay in this PR).

        Contract consumed (to be provided by spirrow-prismind PR-0, fixed in
        T-chatroom-ops-pass-identity msg-3196 Obj-9-1):
        ``{"success": true, "identities": [{"identity_name": "<name>"}, ...]}``.
        Each element is an object whose only required key is
        ``identity_name: str``; PR-0 returns that key alone (ruling msg-3052).
        Any other key is ignored -- not read, not logged -- and a list of bare
        strings (``["Bohr"]``) is outside the contract and refused. Pinned by
        tests/unit/test_identity_registry_sender.py::test_list_identities_name_only_record_contract.

        Fail-closed: anything else -- ``success`` not ``True``, a missing or
        non-list ``identities``, a record without a string ``identity_name``
        -- raises, so the sender never pushes a partial list. Pinned by
        tests/unit/test_identity_registry_sender.py::test_prismind_list_identities_contract.

        Raises:
            RuntimeError: transport failure or a response outside the contract.
        """
        success, result = await self._call_tool_safe("list_identities", {})
        if not success:
            # The transport error text is not echoed (it may quote a response).
            raise RuntimeError("list_identities failed: tool call error")
        return parse_list_identities(self._parse_json_result(result))

    async def upsert_identity(
        self,
        identity_name: str,
        independence_class: str,
        allowed_roles: list[str] | None = None,
        keep_allowed_roles: bool = False,
        persona_description: str | None = None,
        user: str = "",
    ) -> dict[str, Any]:
        """Create or update an identity record on Prismind.

        Identity records live in a cross-project key space
        (``prismind:identity:{user}:{identity_name}``) and carry
        ``allowed_roles`` / ``independence_class`` / ``persona_description``
        so the actor declaration survives across projects and contexts.
        ``identity_name`` is the same value ``SessionState.author`` uses;
        the record is joined onto each entry returned by
        ``list_context_authors``.

        Required-field semantics (see Prismind ``upsert_identity`` for the
        full contract): ``independence_class`` is required on every upsert
        (re-declared, not preserved). ``allowed_roles`` is required unless
        ``keep_allowed_roles=True`` (mutually exclusive with passing a list).
        ``persona_description`` preserves existing on ``None``.

        ``embodiment`` is no longer a parameter here and is never forwarded
        (T-adr12-step3-embodiment-column-drop, step G2'). ADR-2026-05-29-12
        moved the runtime form off the identity record onto the five APIs
        (checkpoint / resume / chatroom_*); this adapter stopped writing it
        before Prismind drops the field (G1), so no window exists in which
        Magickit sends an argument Prismind no longer accepts.

        Args:
            identity_name: Stable identity slug (e.g. "Heisenberg").
            independence_class: Required. "main-chain" | "independent" | "human".
            allowed_roles: Required unless ``keep_allowed_roles=True``.
            keep_allowed_roles: Preserve existing list (mutually exclusive
                with ``allowed_roles``; only valid on update).
            persona_description: Optional human-readable note. ``None``
                preserves existing value.
            user: Owning user (empty defers to the upstream's configured user).

        Returns:
            Dict with success status, the persisted identity, a ``created``
            flag, and a status message.
        """
        # r1 §3-8: refused on Prismind's principal socket, before anything
        # else (tests/unit/test_prismind_principal.py::test_uds_upsert_identity_refused).
        if self._endpoint.is_uds:
            refusal = uds_call_refusal("upsert_identity", {}, self._auth)
            assert refusal is not None
            _log_call(
                "refused_locally",
                tool="upsert_identity",
                endpoint=self._endpoint,
                auth=self._auth,
                reason=refusal.reason,
            )
            raise refusal
        # Early raises for the required fields identity_name and
        # independence_class.
        if not identity_name:
            raise ValueError("identity_name is required")
        if not independence_class:
            raise ValueError(
                "independence_class is required (one of INDEPENDENCE_CLASS_VALUES)"
            )

        arguments: dict[str, Any] = {
            "identity_name": identity_name,
            "independence_class": independence_class,
        }
        if allowed_roles is not None:
            arguments["allowed_roles"] = list(allowed_roles)
        if keep_allowed_roles:
            arguments["keep_allowed_roles"] = True
        if persona_description is not None:
            arguments["persona_description"] = persona_description
        if user:
            arguments["user"] = user

        logger.info(
            "Upserting identity via MCP",
            identity_name=identity_name,
            independence_class=independence_class,
            allowed_roles=allowed_roles,
            keep_allowed_roles=keep_allowed_roles,
        )

        success, result = await self._call_tool_safe("upsert_identity", arguments)
        if not success:
            raise RuntimeError(f"upsert_identity failed: {result}")

        return self._parse_json_result(result)

    # === Project Management Methods ===

    async def setup_project(
        self,
        project: str,
        name: str,
        force: bool = False,
        user: str = "",
    ) -> SetupProjectResult:
        """Setup a new project in Prismind.

        Args:
            project: Project identifier.
            name: Display name for the project.
            force: If True, skip similar project check.
            user: User identifier for multi-user support.

        Returns:
            SetupProjectResult containing project info including root_folder_id.
        """
        arguments: dict[str, Any] = {
            "project": project,
            "name": name,
        }
        if force:
            arguments["force"] = force
        if user:
            arguments["user"] = user

        logger.info(
            "Setting up project via MCP",
            project=project,
            name=name,
        )

        success, result = await self._call_tool_safe("setup_project", arguments)
        if not success:
            raise RuntimeError(f"setup_project failed: {result}")

        return self._parse_json_result(result)  # type: ignore[return-value]

    async def update_project(
        self,
        project: str,
        **kwargs: Any,
    ) -> dict[str, Any]:
        """Update project metadata.

        Args:
            project: Project identifier.
            **kwargs: Fields to update (name, categories, phases, template,
                     status, description, project_uid, etc.)

        Returns:
            Dict with success status and message.
        """
        arguments: dict[str, Any] = {"project": project}
        arguments.update(kwargs)

        logger.info(
            "Updating project via MCP",
            project=project,
            fields=list(kwargs.keys()),
        )

        success, result = await self._call_tool_safe("update_project", arguments)
        if not success:
            raise RuntimeError(f"update_project failed: {result}")

        return self._parse_json_result(result)

    async def delete_project(
        self,
        project: str,
        confirm: bool = False,
        delete_drive_folder: bool = False,
        user: str = "",
    ) -> dict[str, Any]:
        """Delete a project.

        Args:
            project: Project identifier.
            confirm: Must be True for permanent deletion.
            delete_drive_folder: If True, also delete Google Drive folder.
            user: User identifier for multi-user support.

        Returns:
            Dict with success status and deletion details.
        """
        arguments: dict[str, Any] = {
            "project": project,
            "confirm": confirm,
        }
        if delete_drive_folder:
            arguments["delete_drive_folder"] = delete_drive_folder
        if user:
            arguments["user"] = user

        logger.info(
            "Deleting project via MCP",
            project=project,
            confirm=confirm,
        )

        success, result = await self._call_tool_safe("delete_project", arguments)
        if not success:
            raise RuntimeError(f"delete_project failed: {result}")

        return self._parse_json_result(result)

    async def list_projects(
        self,
        include_archived: bool = False,
        user: str = "",
    ) -> list[dict[str, Any]]:
        """List all projects.

        Args:
            include_archived: If True, include archived projects.
            user: User identifier for multi-user support.

        Returns:
            List of project info dicts.
        """
        arguments: dict[str, Any] = {}
        if include_archived:
            arguments["include_archived"] = include_archived
        if user:
            arguments["user"] = user

        logger.info(
            "Listing projects via MCP",
            include_archived=include_archived,
        )

        success, result = await self._call_tool_safe("list_projects", arguments)
        if not success:
            raise RuntimeError(f"list_projects failed: {result}")

        return self._parse_list_result(result)

    # === Document Management Methods ===

    async def create_document(
        self,
        doc_type: str,
        name: str,
        content: str,
        phase_task: str,
        project: str = "",
        feature: str = "",
        keywords: list[str] | None = None,
        auto_register_type: bool = False,
        user: str = "",
    ) -> dict[str, Any]:
        """Create a document in Prismind.

        Args:
            doc_type: Document type (e.g., "design", "api_spec").
            name: Document name.
            content: Document content.
            phase_task: Phase-task identifier (e.g., "phase1-task2").
            project: Project identifier.
            feature: Feature name.
            keywords: Search keywords.
            auto_register_type: If True, auto-register unknown type.
            user: User identifier for multi-user support.

        Returns:
            Dict with doc_id, doc_url, and status.
        """
        arguments: dict[str, Any] = {
            "doc_type": doc_type,
            "name": name,
            "content": content,
            "phase_task": phase_task,
        }
        if project:
            arguments["project"] = project
        if feature:
            arguments["feature"] = feature
        if keywords:
            arguments["keywords"] = keywords
        if auto_register_type:
            arguments["auto_register_type"] = auto_register_type
        if user:
            arguments["user"] = user

        logger.info(
            "Creating document via MCP",
            doc_type=doc_type,
            name=name,
            project=project,
        )

        success, result = await self._call_tool_safe("create_document", arguments)
        if not success:
            raise RuntimeError(f"create_document failed: {result}")

        return self._parse_json_result(result)

    async def update_document(
        self,
        doc_id: str,
        content: str | None = None,
        append: bool = False,
        doc_type: str | None = None,
        phase_task: str | None = None,
        feature: str | None = None,
        project: str = "",
        user: str = "",
    ) -> dict[str, Any]:
        """Update a document in Prismind.

        Args:
            doc_id: Document ID.
            content: New content (None to keep existing).
            append: If True, append content. If False, replace.
            doc_type: New document type (moves to corresponding folder).
            phase_task: New phase-task value.
            feature: New feature value.
            project: Project identifier.
            user: User identifier for multi-user support.

        Returns:
            Dict with success, doc_id, updated_fields, message.
        """
        arguments: dict[str, Any] = {"doc_id": doc_id}
        if content is not None:
            arguments["content"] = content
        if append:
            arguments["append"] = append
        if doc_type:
            arguments["doc_type"] = doc_type
        if phase_task:
            arguments["phase_task"] = phase_task
        if feature:
            arguments["feature"] = feature
        if project:
            arguments["project"] = project
        if user:
            arguments["user"] = user

        logger.info(
            "Updating document via MCP",
            doc_id=doc_id,
            project=project,
        )

        success, result = await self._call_tool_safe("update_document", arguments)
        if not success:
            raise RuntimeError(f"update_document failed: {result}")

        return self._parse_json_result(result)

    async def get_document(
        self,
        doc_id: str | None = None,
        query: str | None = None,
        doc_type: str | None = None,
        project: str = "",
        user: str = "",
    ) -> dict[str, Any] | None:
        """Get a document by ID or query.

        Args:
            doc_id: Document ID (preferred).
            query: Search query (if doc_id not provided).
            doc_type: Filter by document type.
            project: Project identifier.
            user: User identifier for multi-user support.

        Returns:
            Document dict or None if not found.
        """
        arguments: dict[str, Any] = {}
        if doc_id:
            arguments["doc_id"] = doc_id
        if query:
            arguments["query"] = query
        if doc_type:
            arguments["doc_type"] = doc_type
        if project:
            arguments["project"] = project
        if user:
            arguments["user"] = user

        logger.info(
            "Getting document via MCP",
            doc_id=doc_id,
            query=query,
        )

        success, result = await self._call_tool_safe("get_document", arguments)
        if not success:
            return None

        parsed = self._parse_json_result(result)
        if parsed.get("success") is False:
            return None
        return parsed

    async def search_documents(
        self,
        query: str | None = None,
        doc_type: str | None = None,
        project: str = "",
        phase_task: str = "",
        limit: int = 10,
        user: str = "",
    ) -> list[dict[str, Any]]:
        """Search documents.

        Args:
            query: Search query.
            doc_type: Filter by document type.
            project: Project identifier.
            phase_task: Filter by phase-task ID.
            limit: Maximum results.
            user: User identifier for multi-user support.

        Returns:
            List of matching documents.
        """
        arguments: dict[str, Any] = {"limit": limit}
        if query:
            arguments["query"] = query
        if doc_type:
            arguments["doc_type"] = doc_type
        if project:
            arguments["project"] = project
        if phase_task:
            arguments["phase_task"] = phase_task
        if user:
            arguments["user"] = user

        logger.info(
            "Searching documents via MCP",
            query=query[:50] if query else None,
            doc_type=doc_type,
        )

        success, result = await self._call_tool_safe("search_documents", arguments)
        if not success:
            raise RuntimeError(f"search_documents failed: {result}")

        return self._parse_list_result(result)

    async def delete_document(
        self,
        doc_id: str,
        project: str = "",
        delete_drive_file: bool = False,
        permanent: bool = False,
        user: str = "",
    ) -> dict[str, Any]:
        """Delete a document.

        Args:
            doc_id: Document ID.
            project: Project identifier.
            delete_drive_file: If True, also delete from Google Drive.
            permanent: If True, permanent delete (no trash).
            user: User identifier for multi-user support.

        Returns:
            Dict with success status.
        """
        arguments: dict[str, Any] = {"doc_id": doc_id}
        if project:
            arguments["project"] = project
        if delete_drive_file:
            arguments["delete_drive_file"] = delete_drive_file
        if permanent:
            arguments["permanent"] = permanent
        if user:
            arguments["user"] = user

        logger.info(
            "Deleting document via MCP",
            doc_id=doc_id,
            permanent=permanent,
        )

        success, result = await self._call_tool_safe("delete_document", arguments)
        if not success:
            raise RuntimeError(f"delete_document failed: {result}")

        return self._parse_json_result(result)

    # === Document Type Management Methods ===

    async def list_document_types(
        self,
        user: str = "",
    ) -> list[dict[str, Any]]:
        """List all document types (global + project).

        Args:
            user: User identifier for multi-user support.

        Returns:
            List of document type info dicts.
        """
        arguments: dict[str, Any] = {}
        if user:
            arguments["user"] = user

        logger.info("Listing document types via MCP")

        success, result = await self._call_tool_safe("list_document_types", arguments)
        if not success:
            raise RuntimeError(f"list_document_types failed: {result}")

        parsed = self._parse_json_result(result)
        return parsed.get("document_types", [])

    async def register_document_type(
        self,
        type_id: str,
        name: str,
        folder_name: str,
        scope: str = "global",
        description: str = "",
        create_folder: bool = True,
        user: str = "",
    ) -> dict[str, Any]:
        """Register a new document type.

        Args:
            type_id: Type identifier (e.g., "api_spec").
            name: Display name (e.g., "API Specification").
            folder_name: Folder name in Google Drive (English, PascalCase).
            scope: "global" for all projects or "project" for current only.
            description: Type description.
            create_folder: If True, create folder in Drive.
            user: User identifier for multi-user support.

        Returns:
            Dict with success status and type info.
        """
        arguments: dict[str, Any] = {
            "type_id": type_id,
            "name": name,
            "folder_name": folder_name,
            "scope": scope,
        }
        if description:
            arguments["description"] = description
        if not create_folder:
            arguments["create_folder"] = create_folder
        if user:
            arguments["user"] = user

        logger.info(
            "Registering document type via MCP",
            type_id=type_id,
            scope=scope,
        )

        success, result = await self._call_tool_safe(
            "register_document_type", arguments
        )
        if not success:
            raise RuntimeError(f"register_document_type failed: {result}")

        return self._parse_json_result(result)

    async def delete_document_type(
        self,
        type_id: str,
        scope: str = "global",
        user: str = "",
    ) -> dict[str, Any]:
        """Delete a document type.

        Args:
            type_id: Type identifier.
            scope: "global" or "project".
            user: User identifier for multi-user support.

        Returns:
            Dict with success status.
        """
        arguments: dict[str, Any] = {
            "type_id": type_id,
            "scope": scope,
        }
        if user:
            arguments["user"] = user

        logger.info(
            "Deleting document type via MCP",
            type_id=type_id,
            scope=scope,
        )

        success, result = await self._call_tool_safe(
            "delete_document_type", arguments
        )
        if not success:
            raise RuntimeError(f"delete_document_type failed: {result}")

        return self._parse_json_result(result)

    # === Catalog Search Methods ===

    async def search_catalog(
        self,
        query: str,
        doc_type: str | None = None,
        project: str = "",
        limit: int = 10,
        user: str = "",
    ) -> list[dict[str, Any]]:
        """Search the document catalog.

        Args:
            query: Search query.
            doc_type: Filter by document type.
            project: Project identifier.
            limit: Maximum results.
            user: User identifier for multi-user support.

        Returns:
            List of matching catalog entries.
        """
        arguments: dict[str, Any] = {
            "query": query,
            "limit": limit,
        }
        if doc_type:
            arguments["doc_type"] = doc_type
        if project:
            arguments["project"] = project
        if user:
            arguments["user"] = user

        logger.info(
            "Searching catalog via MCP",
            query=query[:50],
        )

        success, result = await self._call_tool_safe("search_catalog", arguments)
        if not success:
            raise RuntimeError(f"search_catalog failed: {result}")

        return self._parse_list_result(result)
