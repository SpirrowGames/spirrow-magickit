"""``session_declare`` (T45 PR2): input refusal, the 5-status envelope, non-exposure.

Design: spirrow-magickit/T-T45-pr2-magickit-session-declare-request msg-1847,
revised by msg-1849 / 1851 / 1853 / 1855 / 1857 (approved msg after 1857).
Conclair is replaced by ``httpx.MockTransport``, so the adapter's real request
code runs.
"""

from __future__ import annotations

import json
from typing import Any, Callable
from unittest.mock import MagicMock

import httpx
import pytest
from fastmcp.exceptions import ToolError

from magickit.adapters.chatroom import ChatroomAdapter
from magickit.config import Settings
from magickit.mcp.tools import agent_session as tools

BASE_URL = "http://conclair.test"
SECRET = "msid_secret_9f3a"
UUID = "0123456789abcdef-uuid"


def _session(**over: Any) -> dict[str, Any]:
    row = {
        "cc_session_uuid": UUID,
        "project": "spirrow-magickit",
        "identity": None,
        "instance_id": None,
        "embodiment": None,
        "host": "h1",
        "transcript_path": "/t/x.jsonl",
        "thread_id": None,
        "source": "loop",
        "started_at": "2026-11-30T01:00:00Z",
        "last_declared_at": "2026-11-30T01:05:00Z",
        "ended_at": None,
        "end_reason": None,
        "board_state": {"state": "unobserved", "reason": "identity_undeclared"},
    }
    row.update(over)
    return row


class _Conclair:
    """Routes the adapter through a MockTransport and records the requests."""

    def __init__(self, handler: Callable[[httpx.Request], httpx.Response]) -> None:
        self.requests: list[httpx.Request] = []

        def record(request: httpx.Request) -> httpx.Response:
            self.requests.append(request)
            return handler(request)

        self.transport = httpx.MockTransport(record)


@pytest.fixture
def log(monkeypatch: pytest.MonkeyPatch) -> MagicMock:
    fake = MagicMock()
    monkeypatch.setattr(tools, "logger", fake)
    return fake


def _install(monkeypatch: pytest.MonkeyPatch, handler: Callable[[httpx.Request], httpx.Response]) -> _Conclair:
    conclair = _Conclair(handler)

    def make() -> ChatroomAdapter:
        adapter = ChatroomAdapter(base_url=BASE_URL, timeout=5.0)
        adapter._client = httpx.AsyncClient(base_url=BASE_URL, transport=conclair.transport)
        return adapter

    monkeypatch.setattr(tools, "_adapter", make)
    return conclair


def _reply(status: int, body: Any = None, *, text: str | None = None) -> Callable[[httpx.Request], httpx.Response]:
    if text is not None:
        return lambda _r: httpx.Response(status, text=text)
    return lambda _r: httpx.Response(status, json=body)


def _raise(exc: type[httpx.HTTPError]) -> Callable[[httpx.Request], httpx.Response]:
    def handler(request: httpx.Request) -> httpx.Response:
        raise exc("boom", request=request)

    return handler


def _args(**over: Any) -> dict[str, Any]:
    base: dict[str, Any] = {name: None for name in (
        "mindwire_session_id", "identity", "instance_id", "embodiment", "host",
        "transcript_path", "thread_id", "started_at", "ended_at", "end_reason",
    )}
    base.update(
        kind="start", cc_session_uuid=UUID, project="spirrow-magickit", source="loop",
        mindwire_session_id=SECRET, host="h1", transcript_path="/t/x.jsonl",
    )
    base.update(over)
    return base


def _assert_hidden(result: dict[str, Any], log: MagicMock, secret: str = SECRET) -> None:
    assert secret not in json.dumps(result)
    assert secret not in repr(log.mock_calls)


# ---- wiring ----------------------------------------------------------------


def test_tool_is_registered() -> None:
    registered: dict[str, Any] = {}

    def fake_tool(*_a: Any, **_k: Any):
        def deco(fn):
            registered[fn.__name__] = fn
            return fn
        return deco

    mcp = MagicMock()
    mcp.tool = fake_tool
    tools.register_tools(mcp, Settings(conclair_url=BASE_URL, conclair_timeout=5.0))
    assert set(registered) == {"session_declare", "session_list"}


async def test_put_goes_to_the_uuid_path_with_the_given_fields(monkeypatch, log) -> None:
    conclair = _install(monkeypatch, _reply(200, _session()))
    await tools.declare(**_args(identity="Heisenberg"))
    (req,) = conclair.requests
    assert (req.method, req.url.path) == ("PUT", f"/v1/agent_sessions/{UUID}")
    assert json.loads(req.content) == {
        "kind": "start", "project": "spirrow-magickit", "source": "loop",
        "mindwire_session_id": SECRET, "host": "h1", "transcript_path": "/t/x.jsonl",
        "identity": "Heisenberg",
    }


# ---- input refusal (no I/O) ------------------------------------------------


@pytest.mark.parametrize(
    "over",
    [
        {"mindwire_session_id": None},                       # (a)
        {"mindwire_session_id": "  "},                       # (a)/(c)
        {"kind": "declare", "ended_at": "2026-11-30T02:00:00Z"},  # (b)
        {"kind": "start", "end_reason": "done"},             # (b)
        {"identity": ""},                                    # (c)
        {"transcript_path": " \t"},                          # (c)
        {"cc_session_uuid": ""},                             # (d)
        {"project": "   "},                                  # (d)
    ],
)
async def test_invalid_input_raises_and_sends_nothing(monkeypatch, log, over) -> None:
    conclair = _install(monkeypatch, _reply(200, _session()))
    with pytest.raises(ToolError, match=r"^session_declare rejected: .*Nothing was written\.$"):
        await tools.declare(**_args(**over))
    assert conclair.requests == []


async def test_hook_without_id_and_blank_end_reason_are_left_to_conclair(monkeypatch, log) -> None:
    # Only the 9 write-once text columns are blank-checked; end_reason is not.
    conclair = _install(monkeypatch, _reply(200, _session(source="hook")))
    out = await tools.declare(**_args(source="hook", mindwire_session_id=None, kind="end", end_reason=""))
    assert out["status"] == "declared" and len(conclair.requests) == 1


# ---- the five statuses -----------------------------------------------------


async def test_declared_returns_the_session(monkeypatch, log) -> None:
    _install(monkeypatch, _reply(200, _session()))
    out = await tools.declare(**_args())
    assert out == {"success": True, "status": "declared", "session": _session(), "redacted_fields": []}
    _assert_hidden(out, log)


@pytest.mark.parametrize("reason", ["session_id_mismatch", "immutable", "already_set", "brand_new"])
async def test_conflict_reasons_pass_through(monkeypatch, log, reason) -> None:
    body = {"error_type": "ChatroomSessionConflictError", "error": "upstream text",
            "details": {"field": "host", "reason": reason}}
    _install(monkeypatch, _reply(409, body))
    out = await tools.declare(**_args())
    assert out == {"success": False, "status": "conflict", "field": "host", "reason": reason,
                   "error": f"agent_sessions.host: write refused ({reason})"}


async def test_other_409_is_upstream_error_without_its_details(monkeypatch, log) -> None:
    body = {"error_type": "ChatroomIntegrityError", "error": "x",
            "details": {"orig": f"violates constraint ({SECRET})"}}
    _install(monkeypatch, _reply(409, body))
    out = await tools.declare(**_args())
    assert out == {"success": False, "status": "upstream_error", "http_status": 409,
                   "error_type": "ChatroomIntegrityError",
                   "error": "Conclair refused the declaration (HTTP 409)", "details": None}
    _assert_hidden(out, log)


async def test_422_keeps_only_loc_and_type(monkeypatch, log) -> None:
    body = {"error_type": "ValidationError", "error": f"bad {SECRET}", "details": {"errors": [
        {"loc": ["body", "mindwire_session_id"], "type": "string_too_long",
         "msg": f"too long: {SECRET}", "input": SECRET, "ctx": {"max_length": 200}, "url": "u"},
    ]}}
    _install(monkeypatch, _reply(422, body))
    out = await tools.declare(**_args())
    assert out["status"] == "upstream_error" and out["http_status"] == 422
    assert out["details"] == {"errors": [{"loc": ["body", "mindwire_session_id"], "type": "string_too_long"}]}
    _assert_hidden(out, log)


async def test_non_json_5xx_is_upstream_error(monkeypatch, log) -> None:
    _install(monkeypatch, _reply(500, text=f"<html>Internal error {SECRET}</html>"))
    out = await tools.declare(**_args())
    assert out == {"success": False, "status": "upstream_error", "http_status": 500, "error_type": None,
                   "error": "Conclair refused the declaration (HTTP 500)", "details": None}
    _assert_hidden(out, log)


@pytest.mark.parametrize("exc", [httpx.ConnectError, httpx.ConnectTimeout])
async def test_no_connection_is_unreachable(monkeypatch, log, exc) -> None:
    _install(monkeypatch, _raise(exc))
    out = await tools.declare(**_args())
    assert out["status"] == "unreachable" and out["success"] is False


@pytest.mark.parametrize("exc", [httpx.ReadTimeout, httpx.WriteTimeout, httpx.RemoteProtocolError])
async def test_failure_after_connecting_is_outcome_unknown(monkeypatch, log, exc) -> None:
    # e.g. Conclair committed, then the response timed out.
    _install(monkeypatch, _raise(exc))
    out = await tools.declare(**_args())
    assert out["status"] == "outcome_unknown" and "Resend" in out["error"]


@pytest.mark.parametrize("code", [422, 500])
async def test_http_errors_are_never_classified_as_transport(monkeypatch, log, code) -> None:
    _install(monkeypatch, _reply(code, {"error_type": "ChatroomDBError", "error": "x"}))
    assert (await tools.declare(**_args()))["status"] == "upstream_error"


# ---- reflection on error paths ---------------------------------------------


@pytest.mark.parametrize(
    "body",
    [
        {"error_type": "ChatroomSessionConflictError", "details": {"field": "host", "reason": f"x_{SECRET}_y"}},
        {"error_type": "ChatroomSessionConflictError", "details": {"field": SECRET, "reason": "immutable"}},
        {"error_type": f"E{SECRET}", "error": "x"},
        {"error_type": "ValidationError", "details": {"errors": [{"loc": ["body", SECRET], "type": SECRET}]}},
        {"error_type": "ChatroomSessionConflictError", "error": SECRET, "details": {"reason": "free text here"}},
    ],
)
async def test_reflected_id_never_reaches_an_error_envelope(monkeypatch, log, body) -> None:
    _install(monkeypatch, _reply(409 if "Conflict" in body["error_type"] else 422, body))
    out = await tools.declare(**_args())
    _assert_hidden(out, log)
    assert out["status"] in tools.STATUSES


async def test_unknown_reason_containing_the_id_becomes_unrecognized(monkeypatch, log) -> None:
    body = {"error_type": "ChatroomSessionConflictError", "details": {"field": "host", "reason": f"x_{SECRET}_y"}}
    _install(monkeypatch, _reply(409, body))
    out = await tools.declare(**_args())
    assert (out["status"], out["reason"]) == ("conflict", "unrecognized")


# ---- short ids never break fixed words -------------------------------------


@pytest.mark.parametrize(
    ("handler", "status"),
    [
        (_reply(200, _session(project="a", transcript_path="a")), "declared"),
        (_reply(409, {"error_type": "ChatroomSessionConflictError",
                      "details": {"field": "ended_at", "reason": "already_set"}}), "conflict"),
        (_reply(500, {"error_type": "ChatroomDBError"}), "upstream_error"),
        (_raise(httpx.ConnectError), "unreachable"),
        (_raise(httpx.ReadTimeout), "outcome_unknown"),
    ],
)
async def test_short_id_keeps_every_status_and_known_reason(monkeypatch, log, handler, status) -> None:
    _install(monkeypatch, handler)
    out = await tools.declare(**_args(mindwire_session_id="a", project="a", transcript_path="a"))
    assert out["status"] == status
    if status == "conflict":
        assert out["reason"] == "already_set"
    if status == "declared":
        assert out["success"] is True
        assert (out["session"]["project"], out["session"]["transcript_path"]) == ("a", "a")


# ---- success-path field filter (S1 / S2 / S3) ------------------------------


async def test_changed_host_with_embedded_id_is_redacted(monkeypatch, log) -> None:
    _install(monkeypatch, _reply(200, _session(host=f"x_{SECRET}_y")))
    out = await tools.declare(**_args(host="h"))
    assert out["session"]["host"] is None and out["redacted_fields"] == ["host"]
    _assert_hidden(out, log)


async def test_stored_transcript_path_with_id_is_redacted_when_not_sent(monkeypatch, log) -> None:
    _install(monkeypatch, _reply(200, _session(transcript_path=f"/t/{SECRET}.jsonl")))
    out = await tools.declare(**_args(transcript_path=None))
    assert out["redacted_fields"] == ["transcript_path"]
    _assert_hidden(out, log)


async def test_board_reason_end_reason_and_unknown_keys(monkeypatch, log) -> None:
    raw = _session(end_reason=SECRET, board_state={"state": "declared", "reason": f"r {SECRET}"},
                   mindwire_session_id=SECRET, extra=SECRET)
    _install(monkeypatch, _reply(200, raw))
    out = await tools.declare(**_args())
    assert out["redacted_fields"] == ["end_reason", "board_state.reason"]
    assert out["session"]["board_state"] == {"state": "declared", "reason": None}
    assert "extra" not in out["session"] and "mindwire_session_id" not in out["session"]
    _assert_hidden(out, log)


async def test_out_of_shape_state_source_and_time_are_narrowed(monkeypatch, log) -> None:
    raw = _session(board_state={"state": "alive", "reason": None}, source="cron", last_declared_at="yesterday")
    _install(monkeypatch, _reply(200, raw))
    out = await tools.declare(**_args())
    s = out["session"]
    assert (s["board_state"]["state"], s["source"], s["last_declared_at"]) == ("unrecognized", "unrecognized", None)


ISO_ID = "2026-11-30T00:00:00Z"


@pytest.mark.parametrize("reflected", [ISO_ID, "2026-11-30T00:00:00+00:00"])
async def test_iso_shaped_id_reflected_into_a_timestamp_is_redacted(monkeypatch, log, reflected) -> None:
    _install(monkeypatch, _reply(200, _session(last_declared_at=reflected)))
    out = await tools.declare(**_args(mindwire_session_id=ISO_ID))
    assert out["session"]["last_declared_at"] is None and out["redacted_fields"] == ["last_declared_at"]


async def test_sent_start_time_equal_to_iso_id_is_kept(monkeypatch, log) -> None:
    _install(monkeypatch, _reply(200, _session(started_at="2026-11-30T00:00:00+00:00")))
    out = await tools.declare(**_args(mindwire_session_id=ISO_ID, started_at=ISO_ID))
    assert out["session"]["started_at"] == ISO_ID and out["redacted_fields"] == []


async def test_ordinary_times_pass_with_a_non_time_id(monkeypatch, log) -> None:
    _install(monkeypatch, _reply(200, _session()))
    out = await tools.declare(**_args())
    assert (out["session"]["started_at"], out["session"]["last_declared_at"]) == (
        "2026-11-30T01:00:00Z", "2026-11-30T01:05:00Z")


# ---- log -------------------------------------------------------------------


async def test_log_line_carries_only_the_allowed_fields(monkeypatch, log) -> None:
    _install(monkeypatch, _reply(200, _session()))
    await tools.declare(**_args())
    (call,) = log.info.call_args_list
    assert call.kwargs == {"kind": "start", "project": "spirrow-magickit", "source": "loop",
                           "cc_session_uuid_prefix": UUID[:8], "status": "declared"}
    assert "/t/x.jsonl" not in repr(log.mock_calls)


# ---- non-string JSON values in membership positions (PR-gate msg-1862) -------


_ODD = [[], {}, [SECRET], {"k": SECRET}]


@pytest.mark.parametrize("odd", _ODD)
async def test_non_string_json_values_stay_in_the_envelope(monkeypatch, log, odd) -> None:
    # conflict: details.field / details.reason
    _install(monkeypatch, _reply(409, {"error_type": "ChatroomSessionConflictError",
                                       "details": {"field": odd, "reason": odd}}))
    out = await tools.declare(**_args())
    assert (out["status"], out["field"], out["reason"]) == ("conflict", None, "unrecognized")
    _assert_hidden(out, log)

    # validation: loc parts / type / error_type
    _install(monkeypatch, _reply(422, {"error_type": "ValidationError", "details": {
        "errors": [{"loc": ["body", odd, 0, "host"], "type": odd}]}}))
    out = await tools.declare(**_args())
    assert out["status"] == "upstream_error"
    assert out["details"]["errors"] == [{"loc": ["body", 0, "host"], "type": "unrecognized"}]
    _assert_hidden(out, log)

    _install(monkeypatch, _reply(500, {"error_type": odd}))
    out = await tools.declare(**_args())
    assert (out["status"], out["error_type"]) == ("upstream_error", "unrecognized")
    _assert_hidden(out, log)

    # success: source / board_state.state
    _install(monkeypatch, _reply(200, _session(source=odd, board_state={"state": odd, "reason": None})))
    out = await tools.declare(**_args())
    assert out["status"] == "declared"
    assert (out["session"]["source"], out["session"]["board_state"]["state"]) == ("unrecognized", "unrecognized")
    _assert_hidden(out, log)
