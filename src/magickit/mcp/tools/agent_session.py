"""``session_declare`` — write one agent-session declaration to Conclair (T45 PR2).

The only writer of Conclair's ``agent_sessions`` table
(``PUT /v1/agent_sessions/{cc_session_uuid}``, T45 PR1). The arguments map
one-to-one onto Conclair's ``DeclareAgentSessionRequest``; this module adds
input refusal before I/O and a closed return envelope that PR3 (mindwire's
caller) branches on. Design: chatroom spirrow-magickit/
T-T45-pr2-magickit-session-declare-request msg-1847, revised by msg-1849 /
1851 / 1853 / 1855 / 1857.

Return contract (for calls that pass input validation)
------------------------------------------------------
Every normal return carries ``status``, one of exactly five values:

* ``declared`` — 2xx. ``session`` is Conclair's ``AgentSession``, filtered as
  described under "Non-exposure" below; ``redacted_fields`` lists the fields
  that filter nulled.
* ``conflict`` — 409 ``ChatroomSessionConflictError``. ``field`` / ``reason``
  come from Conclair's ``details``. ``reason`` is not narrowed to the known
  set (``session_id_mismatch`` / ``immutable`` / ``already_set``): an unknown
  identifier-shaped reason passes through, so a name Conclair adds later does
  not silently fall into ``upstream_error``. ``session_id_mismatch`` does not
  say whether the id was omitted or different; Conclair does not either.
* ``upstream_error`` — any other HTTP error (422, 5xx, non-JSON).
* ``unreachable`` — the connection was never established
  (``ConnectError`` / ``ConnectTimeout``). Nothing was written.
* ``outcome_unknown`` — any other transport failure (read/write timeout,
  protocol error). Conclair may have committed the write. Resend the same
  declaration to find out: ``start`` / ``declare`` with the same values
  succeed again. A resent ``end`` that answers ``conflict`` /
  ``already_set`` cannot tell whether the earlier attempt was ours.

``conflict`` is a normal answer, not an MCP error. Input refusal is the only
``ToolError`` (isError), and it is outside this envelope.

Input refusal (``ToolError``, nothing sent)
-------------------------------------------
(a) ``source="loop"`` without a non-blank ``mindwire_session_id``;
(b) ``ended_at`` / ``end_reason`` with ``kind != "end"``;
(c) ``""`` / whitespace-only in a write-once text column (the 9 columns in
    ``_NONBLANK_COLUMNS``) — such a value could never be corrected;
(d) blank ``cc_session_uuid`` / ``project`` (part of (c)).
Calling contract: leave an unknown value out (or null); never send ``""``.
Length, datetime syntax and enum checks are Conclair's 422.

Non-exposure
------------
The private value is ``mindwire_session_id``. The requirement is: **a value
Conclair reflects back is never put on the public surface** (return value or
log). A fixed word of this envelope that happens to equal the id is not a
violation, so constants are never filtered. By origin:

* Magickit's own words (``status``, ``success``, fixed ``error`` texts,
  ``http_status``) and Conclair's closed constants (known reasons and error
  types, request field names, ``board_state.state``, ``source``) are kept.
* Fields whose value the caller sent and Conclair returned unchanged (S1,
  ``_ECHO_FIELDS``, plus ``started_at`` / ``ended_at`` compared as instants)
  are the caller's own values and are kept even if equal to the id.
* Every other upstream value (S2) is nulled — and listed in
  ``redacted_fields`` — when it contains the id as a substring, or, for
  timestamps, when the id itself parses as the same instant. A short id can
  null an unrelated value; that false positive is on the safe side and never
  changes ``status``.
* Error paths forward no upstream free text: identifiers must match a short
  identifier shape and must not contain the id, else they read
  ``unrecognized``; ``field`` / ``loc`` keep only request field names.

The log line carries ``kind``, ``project``, ``source``, the first 8
characters of ``cc_session_uuid`` and the resulting ``status`` — never
``mindwire_session_id`` or ``transcript_path``.
"""

from __future__ import annotations

import re
from datetime import datetime
from typing import Any

import httpx
from fastmcp import FastMCP
from fastmcp.exceptions import ToolError

from magickit.adapters.chatroom import ChatroomAdapter
from magickit.config import Settings
from magickit.utils.logging import get_logger

logger = get_logger(__name__)

_settings: Settings | None = None

STATUSES = ("declared", "conflict", "upstream_error", "unreachable", "outcome_unknown")

_CONFLICT_ERROR_TYPE = "ChatroomSessionConflictError"
_KNOWN_REASONS = frozenset({"session_id_mismatch", "immutable", "already_set"})
_KNOWN_ERROR_TYPES = frozenset({_CONFLICT_ERROR_TYPE, "ValidationError"})
_REQUEST_FIELDS = frozenset(
    {
        "kind", "project", "source", "identity", "instance_id", "embodiment",
        "host", "transcript_path", "mindwire_session_id", "thread_id",
        "started_at", "ended_at", "end_reason",
    }
)
_LOC_NAMES = _REQUEST_FIELDS | {"body", "path", "cc_session_uuid"}
_REASON_SHAPE = re.compile(r"[a-z][a-z0-9_]{0,63}")
_ERROR_TYPE_SHAPE = re.compile(r"[A-Za-z][A-Za-z0-9_]{0,63}")
_UNRECOGNIZED = "unrecognized"

_NONBLANK_COLUMNS = (
    "cc_session_uuid", "project", "mindwire_session_id", "identity",
    "instance_id", "embodiment", "host", "thread_id", "transcript_path",
)
#: S1: text fields whose returned value is the caller's own when it equals
#: what was sent.
_ECHO_FIELDS = (
    "cc_session_uuid", "project", "identity", "instance_id", "embodiment",
    "host", "thread_id", "transcript_path",
)
_SENT_TIME_FIELDS = ("started_at", "ended_at")
_SOURCES = frozenset({"loop", "hook"})
_BOARD_STATES = frozenset({"unobserved", "declared", "terminated"})


def _adapter() -> ChatroomAdapter:
    if _settings is None:
        raise RuntimeError("Settings not initialized")
    return ChatroomAdapter(base_url=_settings.conclair_url, timeout=_settings.conclair_timeout)


def configure(settings: Settings) -> None:
    global _settings
    _settings = settings


def _reject(why: str) -> ToolError:
    return ToolError(f"session_declare rejected: {why}. Nothing was written.")


def _validate(args: dict[str, Any]) -> None:
    for name in _NONBLANK_COLUMNS:
        value = args[name]
        if value is not None and not value.strip():
            raise _reject(f"{name} is empty or whitespace-only; omit it (null) instead")
    if args["source"] == "loop" and args["mindwire_session_id"] is None:
        raise _reject("source='loop' requires mindwire_session_id")
    if args["kind"] != "end" and (args["ended_at"] is not None or args["end_reason"] is not None):
        raise _reject("ended_at / end_reason are accepted only when kind='end'")


# --- non-exposure filters ---------------------------------------------------


def _parse_instant(value: Any) -> datetime | None:
    if not isinstance(value, str):
        return None
    try:
        return datetime.fromisoformat(value)
    except ValueError:
        return None


def _member(value: Any, known: frozenset[str]) -> bool:
    """Set membership that tolerates any JSON value (lists/objects are unhashable).

    Pinned by tests/unit/test_session_declare.py::test_non_string_json_values_stay_in_the_envelope.
    """
    return isinstance(value, str) and value in known


def _safe_ident(value: Any, known: frozenset[str], shape: re.Pattern[str], secret: str | None) -> str | None:
    """An upstream identifier: known constant, or a short identifier free of the id."""
    if value is None:
        return None
    if _member(value, known):
        return value
    if not isinstance(value, str) or not shape.fullmatch(value):
        return _UNRECOGNIZED
    if secret and secret in value:
        return _UNRECOGNIZED
    return value


def _safe_loc(loc: Any) -> list[Any]:
    if not isinstance(loc, (list, tuple)):
        return []
    return [p for p in loc if (isinstance(p, int) and not isinstance(p, bool)) or _member(p, _LOC_NAMES)]


class _SessionFilter:
    """Builds the public ``session`` of a ``declared`` answer field by field."""

    def __init__(self, sent: dict[str, Any], secret: str | None) -> None:
        self.sent = sent
        self.secret = secret
        self.redacted: list[str] = []

    def free(self, name: str, value: Any) -> str | None:
        """S2: an upstream free string."""
        if value is None:
            return None
        if not isinstance(value, str) or (self.secret and self.secret in value):
            self.redacted.append(name)
            return None
        return value

    def echo(self, name: str, value: Any) -> str | None:
        sent = self.sent.get(name)
        if sent is not None and value == sent:
            return sent
        return self.free(name, value)

    def instant(self, name: str, value: Any) -> str | None:
        sent = self.sent.get(name)
        got = _parse_instant(value)
        if sent is not None and got is not None and got == _parse_instant(sent):
            return sent
        if value is None:
            return None
        secret_at = _parse_instant(self.secret)
        if (
            not isinstance(value, str)
            or (self.secret and self.secret in value)
            or (secret_at is not None and got is not None and got == secret_at)
        ):
            self.redacted.append(name)
            return None
        return value if got is not None else None  # S3: unparseable -> null

    def session(self, raw: dict[str, Any]) -> dict[str, Any]:
        out: dict[str, Any] = {name: self.echo(name, raw.get(name)) for name in _ECHO_FIELDS}
        source = raw.get("source")
        out["source"] = source if _member(source, _SOURCES) else _UNRECOGNIZED
        for name in ("started_at", "last_declared_at", "ended_at"):
            out[name] = self.instant(name, raw.get(name))
        out["end_reason"] = self.free("end_reason", raw.get("end_reason"))
        board = raw.get("board_state")
        board = board if isinstance(board, dict) else {}
        state = board.get("state")
        out["board_state"] = {
            "state": state if _member(state, _BOARD_STATES) else _UNRECOGNIZED,
            "reason": self.free("board_state.reason", board.get("reason")),
        }
        return out


# --- envelope ---------------------------------------------------------------


def _envelope(http_status: int, payload: Any, sent: dict[str, Any], secret: str | None) -> dict[str, Any]:
    if 200 <= http_status < 300 and isinstance(payload, dict):
        flt = _SessionFilter(sent, secret)
        session = flt.session(payload)
        return {
            "success": True,
            "status": "declared",
            "session": session,
            "redacted_fields": flt.redacted,
        }
    body = payload if isinstance(payload, dict) else {}
    details = body.get("details") if isinstance(body.get("details"), dict) else {}
    if http_status == 409 and body.get("error_type") == _CONFLICT_ERROR_TYPE:
        field = details.get("field") if _member(details.get("field"), _REQUEST_FIELDS) else None
        reason = _safe_ident(details.get("reason"), _KNOWN_REASONS, _REASON_SHAPE, secret)
        where = f"agent_sessions.{field}" if field else "agent_sessions"
        return {
            "success": False,
            "status": "conflict",
            "field": field,
            "reason": reason,
            "error": f"{where}: write refused ({reason})",
        }
    error_type = _safe_ident(body.get("error_type"), _KNOWN_ERROR_TYPES, _ERROR_TYPE_SHAPE, secret)
    safe_details: dict[str, Any] | None = None
    if error_type == "ValidationError":
        errors = details.get("errors") if isinstance(details.get("errors"), list) else []
        safe_details = {
            "errors": [
                {
                    "loc": _safe_loc(e.get("loc")),
                    "type": _safe_ident(e.get("type"), frozenset(), _REASON_SHAPE, secret),
                }
                for e in errors
                if isinstance(e, dict)
            ]
        }
    if 200 <= http_status < 300:
        error = f"Conclair answered HTTP {http_status} with an unreadable body"
    else:
        error = f"Conclair refused the declaration (HTTP {http_status})"
    return {
        "success": False,
        "status": "upstream_error",
        "http_status": http_status,
        "error_type": error_type,
        "error": error,
        "details": safe_details,
    }


def _transport_envelope(exc: httpx.HTTPError) -> dict[str, Any]:
    if isinstance(exc, (httpx.ConnectError, httpx.ConnectTimeout)):
        return {
            "success": False,
            "status": "unreachable",
            "error": f"Conclair could not be reached ({type(exc).__name__}); nothing was written",
        }
    return {
        "success": False,
        "status": "outcome_unknown",
        "error": (
            f"Conclair did not answer ({type(exc).__name__}); the declaration may or may "
            "not have been written. Resend the same declaration to find out."
        ),
    }


async def declare(**args: Any) -> dict[str, Any]:
    """The body of ``session_declare`` (separate so tests call it directly)."""
    _validate(args)
    secret = args["mindwire_session_id"]
    cc_session_uuid = args["cc_session_uuid"]
    body = {k: v for k, v in args.items() if k != "cc_session_uuid" and v is not None}
    adapter = _adapter()
    try:
        http_status, payload = await adapter.declare_agent_session(cc_session_uuid, body)
        result = _envelope(http_status, payload, args, secret)
    except httpx.HTTPError as exc:
        result = _transport_envelope(exc)
    finally:
        await adapter.close()
    logger.info(
        "session_declare",
        kind=args["kind"],
        project=args["project"],
        source=args["source"],
        cc_session_uuid_prefix=cc_session_uuid[:8],
        status=result["status"],
    )
    return result


def register_tools(mcp: FastMCP, settings: Settings) -> None:
    """Register the ``session_declare`` MCP tool."""
    configure(settings)

    @mcp.tool()
    async def session_declare(
        kind: str,
        cc_session_uuid: str,
        project: str,
        source: str,
        mindwire_session_id: str | None = None,
        identity: str | None = None,
        instance_id: str | None = None,
        embodiment: str | None = None,
        host: str | None = None,
        transcript_path: str | None = None,
        thread_id: str | None = None,
        started_at: str | None = None,
        ended_at: str | None = None,
        end_reason: str | None = None,
    ) -> dict[str, Any]:
        """Declare an agent session (start / end / declare) to Conclair's board.

        USE THIS WHEN: a loop turn or a Claude Code hook starts, refreshes or
        ends a session. Columns are write-once; a contradicting write answers
        ``status: "conflict"`` and writes nothing.

        Args:
            kind: ``start`` | ``end`` | ``declare``.
            cc_session_uuid: the Claude Code session uuid (row key).
            project: chatroom project.
            source: ``loop`` | ``hook``. ``loop`` requires
                ``mindwire_session_id``, and an end write must repeat it.
            mindwire_session_id: private; never returned or logged.
            identity / instance_id / embodiment / host / transcript_path /
                thread_id: optional; omit (null) when unknown, never ``""``.
            started_at / ended_at: ISO8601. ``ended_at`` / ``end_reason``
                only with ``kind="end"``.

        Returns:
            ``status`` ∈ declared / conflict / upstream_error / unreachable /
            outcome_unknown (see the module docstring). ``outcome_unknown``
            means resend to find out. Invalid input raises an MCP error and
            sends nothing.
        """
        return await declare(
            kind=kind,
            cc_session_uuid=cc_session_uuid,
            project=project,
            source=source,
            mindwire_session_id=mindwire_session_id,
            identity=identity,
            instance_id=instance_id,
            embodiment=embodiment,
            host=host,
            transcript_path=transcript_path,
            thread_id=thread_id,
            started_at=started_at,
            ended_at=ended_at,
            end_reason=end_reason,
        )
