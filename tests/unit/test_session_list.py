"""``session_list`` (T45 PR2b): read-only list of Conclair's agent sessions.

Design: spirrow-magickit/T-T45-pr2-magickit-session-declare-request msg-1891
(L1-L8), L5 revised by msg-1893, approved msg-1894. Conclair is replaced by
``httpx.MockTransport``, so the adapter's real request code runs. Test
numbers in comments refer to L8 items 1-8.
"""

from __future__ import annotations

import json
from typing import Any, Callable
from unittest.mock import MagicMock

import httpx
import pytest
from fastmcp.exceptions import ToolError

from magickit.adapters.chatroom import ChatroomAdapter
from magickit.mcp.tools import agent_session as tools

BASE_URL = "http://conclair.test"
PROJECT = "spirrow-magickit"


def _row(n: int = 1, **over: Any) -> dict[str, Any]:
    """A full Conclair ``AgentSession`` (more keys than the five we keep)."""
    row = {
        "cc_session_uuid": f"uuid-{n}",
        "project": PROJECT,
        "identity": "heisenberg",
        "instance_id": "inst-1",
        "embodiment": "loop",
        "host": "host-a",
        "transcript_path": f"/t/{n}.jsonl",
        "thread_id": f"T-{n}",
        "source": "loop",
        "started_at": "2026-11-30T01:00:00Z",
        "last_declared_at": "2026-11-30T01:05:00Z",
        "ended_at": None,
        "end_reason": None,
        "board_state": {"state": "declared", "reason": None},
    }
    row.update(over)
    return row


def _five(row: dict[str, Any]) -> dict[str, Any]:
    return {k: row[k] for k in ("cc_session_uuid", "thread_id", "identity", "ended_at", "source")}


class _Conclair:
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


# ---- L1: input refusal -------------------------------------------------------


@pytest.mark.parametrize(
    "project, identity",
    [("", None), ("   ", None), (PROJECT, ""), (PROJECT, " \t")],
)
async def test_blank_input_raises_and_sends_nothing(monkeypatch, log, project, identity) -> None:
    conclair = _install(monkeypatch, _reply(200, {"items": []}))
    with pytest.raises(ToolError, match="Nothing was sent"):
        await tools.list_sessions(project=project, identity=identity)
    assert conclair.requests == []


async def test_request_carries_project_and_optional_identity(monkeypatch, log) -> None:
    conclair = _install(monkeypatch, _reply(200, {"items": []}))
    await tools.list_sessions(project=PROJECT)
    await tools.list_sessions(project=PROJECT, identity="heisenberg")
    first, second = conclair.requests
    assert first.method == "GET" and first.url.path == "/v1/agent_sessions"
    assert dict(first.url.params) == {"project": PROJECT}
    assert dict(second.url.params) == {"project": PROJECT, "identity": "heisenberg"}


# ---- L8-1 / L8-2: pass-through and projection ---------------------------------


@pytest.mark.parametrize("count", [0, 1, 3])
async def test_rows_pass_through_in_order_and_count(monkeypatch, log, count) -> None:
    # Deliberately not sorted by uuid, and with a duplicate key pair, to show
    # that nothing is sorted or de-duplicated.
    rows = [_row(n, thread_id="T-same") for n in (3, 1, 2)][:count]
    _install(monkeypatch, _reply(200, {"items": rows}))
    result = await tools.list_sessions(project=PROJECT)
    assert result == {"success": True, "status": "listed", "items": [_five(r) for r in rows]}


async def test_identity_filtered_answer_is_passed_through(monkeypatch, log) -> None:
    rows = [_row(2, identity="bohr"), _row(1, identity="bohr", ended_at="2026-11-30T02:00:00+00:00")]
    _install(monkeypatch, _reply(200, {"items": rows}))
    result = await tools.list_sessions(project=PROJECT, identity="bohr")
    assert result["items"] == [_five(r) for r in rows]


async def test_rows_are_cut_to_the_five_keys(monkeypatch, log) -> None:
    raw = _row(1, extra_key="surprise", transcript_path="/secret/path.jsonl")
    _install(monkeypatch, _reply(200, {"items": [raw], "next": "cursor"}))
    result = await tools.list_sessions(project=PROJECT)
    assert list(result["items"][0]) == ["cc_session_uuid", "thread_id", "identity", "ended_at", "source"]
    dumped = json.dumps(result)
    assert "surprise" not in dumped and "/secret/" not in dumped and "host-a" not in dumped


async def test_null_thread_identity_and_ended_at_and_hook_source_are_readable(monkeypatch, log) -> None:
    row = _row(1, thread_id=None, identity=None, ended_at=None, source="hook")
    _install(monkeypatch, _reply(200, {"items": [row]}))
    result = await tools.list_sessions(project=PROJECT)
    assert result["status"] == "listed" and result["items"] == [_five(row)]


# ---- L8-3 / L4: fail-closed shape ---------------------------------------------


@pytest.mark.parametrize(
    "body",
    [
        {"items": {"0": _row()}},
        {"items": None},
        {},
        [_row()],
        "items",
    ],
    ids=["items-object", "items-null", "items-missing", "top-level-list", "top-level-string"],
)
async def test_items_not_a_list_is_upstream_error(monkeypatch, log, body) -> None:
    _install(monkeypatch, _reply(200, body))
    result = await tools.list_sessions(project=PROJECT)
    assert result["status"] == "upstream_error"
    assert result["http_status"] == 200
    assert "items" not in result


async def test_non_json_2xx_is_upstream_error(monkeypatch, log) -> None:
    _install(monkeypatch, _reply(200, text="<html>ok</html>"))
    result = await tools.list_sessions(project=PROJECT)
    assert result["status"] == "upstream_error" and "<html>" not in json.dumps(result)


def _missing(key: str) -> dict[str, Any]:
    row = _row(2)
    del row[key]
    return row


@pytest.mark.parametrize(
    "bad",
    [
        "not-a-dict",
        ["uuid-2"],
        None,
        _missing("cc_session_uuid"),
        _missing("thread_id"),
        _missing("identity"),
        _missing("ended_at"),
        _missing("source"),
        _row(2, cc_session_uuid=None),
        _row(2, cc_session_uuid=7),
        _row(2, thread_id=[]),
        _row(2, identity={"k": "v"}),
        _row(2, source=[]),
        _row(2, source={}),
        _row(2, source=["loop"]),
        _row(2, source="cron"),
        _row(2, source=None),
        _row(2, ended_at="yesterday"),
        _row(2, ended_at=[]),
        _row(2, ended_at=12345),
    ],
)
async def test_one_malformed_row_fails_the_whole_list(monkeypatch, log, bad) -> None:
    _install(monkeypatch, _reply(200, {"items": [_row(1), bad, _row(3)]}))
    result = await tools.list_sessions(project=PROJECT)
    assert result["status"] == "upstream_error"
    assert result["success"] is False
    assert "items" not in result
    assert "uuid-1" not in json.dumps(result)


# ---- L8-4 / L8-8: no answer ----------------------------------------------------


@pytest.mark.parametrize("exc", [httpx.ConnectError, httpx.ReadTimeout, httpx.ConnectTimeout, httpx.RemoteProtocolError])
async def test_transport_errors_are_unreachable(monkeypatch, log, exc) -> None:
    assert issubclass(exc, httpx.TransportError)
    _install(monkeypatch, _raise(exc))
    result = await tools.list_sessions(project=PROJECT)
    assert result["status"] == "unreachable"
    assert result["status"] in tools.LIST_STATUSES


# ---- L8-5 / L8-6: error answers through adapter -> tool ------------------------


async def test_422_keeps_only_allow_listed_items(monkeypatch, log) -> None:
    body = {
        "error_type": "ValidationError",
        "error": "free text from upstream",
        "details": {"errors": [
            {"loc": ["query", "project", "<script>", 0, {"x": 1}, True], "type": "string_too_long",
             "msg": "free text", "input": "x" * 300},
        ]},
    }
    _install(monkeypatch, _reply(422, body))
    result = await tools.list_sessions(project=PROJECT)
    assert result == {
        "success": False,
        "status": "upstream_error",
        "http_status": 422,
        "error_type": "ValidationError",
        "error": "Conclair refused the list request (HTTP 422)",
        "details": {"errors": [{"loc": ["query", "project", 0], "type": "string_too_long"}]},
    }


async def test_500_keeps_only_allow_listed_items(monkeypatch, log) -> None:
    body = {"error_type": "ChatroomDBError", "error": "connection string postgres://u:p@h", "details": {"q": "SELECT"}}
    _install(monkeypatch, _reply(500, body))
    result = await tools.list_sessions(project=PROJECT)
    assert result == {
        "success": False,
        "status": "upstream_error",
        "http_status": 500,
        "error_type": "ChatroomDBError",
        "error": "Conclair refused the list request (HTTP 500)",
        "details": None,
    }


async def test_non_json_5xx_forwards_no_text(monkeypatch, log) -> None:
    _install(monkeypatch, _reply(503, text="<html>gateway trace</html>"))
    result = await tools.list_sessions(project=PROJECT)
    assert result["status"] == "upstream_error" and result["http_status"] == 503
    assert "gateway" not in json.dumps(result)


@pytest.mark.parametrize("code", [400, 404, 409, 422, 500, 502])
async def test_error_answers_are_never_unreachable(monkeypatch, log, code) -> None:
    _install(monkeypatch, _reply(code, {"error_type": "X", "error": "x"}))
    result = await tools.list_sessions(project=PROJECT)
    assert result["status"] == "upstream_error" and result["http_status"] == code


# ---- L8-7: HTTPStatusError reaching the tool -----------------------------------


async def test_http_status_error_is_upstream_error(monkeypatch, log) -> None:
    request = httpx.Request("GET", f"{BASE_URL}/v1/agent_sessions")
    response = httpx.Response(500, json={"error_type": "ChatroomDBError", "error": "x"}, request=request)

    class Raising:
        async def list_agent_sessions(self, project: str, identity: str | None) -> tuple[int, Any]:
            raise httpx.HTTPStatusError("500", request=request, response=response)

        async def close(self) -> None:
            return None

    monkeypatch.setattr(tools, "_adapter", Raising)
    result = await tools.list_sessions(project=PROJECT)
    assert result["status"] == "upstream_error"
    assert result["http_status"] == 500
    assert result["error_type"] == "ChatroomDBError"


async def test_other_http_error_is_upstream_error(monkeypatch, log) -> None:
    request = httpx.Request("GET", f"{BASE_URL}/v1/agent_sessions")

    class Raising:
        async def list_agent_sessions(self, project: str, identity: str | None) -> tuple[int, Any]:
            raise httpx.TooManyRedirects("loop", request=request)

        async def close(self) -> None:
            return None

    monkeypatch.setattr(tools, "_adapter", Raising)
    result = await tools.list_sessions(project=PROJECT)
    assert result["status"] == "upstream_error" and result["http_status"] is None


# ---- L7: log -------------------------------------------------------------------


async def test_log_line_carries_only_the_allowed_fields(monkeypatch, log) -> None:
    _install(monkeypatch, _reply(200, {"items": [_row(1), _row(2)]}))
    await tools.list_sessions(project=PROJECT, identity="heisenberg")
    log.info.assert_called_once_with(
        "session_list", project=PROJECT, identity_given=True, count=2, status="listed"
    )
    assert "heisenberg" not in repr(log.mock_calls)
    assert "uuid-1" not in repr(log.mock_calls)


async def test_log_line_on_failure_has_no_count(monkeypatch, log) -> None:
    _install(monkeypatch, _raise(httpx.ConnectError))
    await tools.list_sessions(project=PROJECT)
    log.info.assert_called_once_with(
        "session_list", project=PROJECT, identity_given=False, count=None, status="unreachable"
    )
