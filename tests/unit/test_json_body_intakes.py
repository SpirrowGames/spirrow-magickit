"""Body reading and the ``stale_after_seconds`` bound of the two whole-set PUTs.

Thread T-main-stops-and-stop-ledger-watch-defects (Bohr msg-1950 §2 §3,
msg-1952). Both ``PUT /v1/stops/{host}`` and ``PUT
/v1/decisions/{project}/parked`` promise 400 for every malformed body and keep
the previous set. Pinned here, for both endpoints:

- a missing body, a JSON ``null``, broken JSON, and a JSON object sent as
  ``text/plain`` are each 400 with the endpoint's ``error_type`` (no longer
  FastAPI's 422), and the previous set survives;
- nesting deeper than the decoder's recursion limit, and the non-finite
  numbers ``NaN`` / ``Infinity`` / ``-Infinity`` / ``1e999``, are 400 too
  (they were 500: RecursionError, and a non-finite float in the error
  envelope);
- ``application/json; charset=utf-8`` and ``application/*+json`` are read;
- ``stale_after_seconds = 2**63 - 1`` (SQLite INTEGER max) is stored, and the
  board and the stale watcher read it back without raising;
- ``2**63`` is 400 with ``details.max``, the store is never called, and the
  previous set survives (it used to overflow in the SQLite bind -> 503).
"""

from __future__ import annotations

import json
from typing import Any
from unittest.mock import patch

import httpx
import pytest

from magickit.config import Settings
from magickit.core.parked_index import ParkedIndexStore
from magickit.core.stop_ledger import StopLedgerStore
from magickit.core.stop_ledger_watch import StopLedgerStaleWatcher
from magickit.main import create_app
from magickit.mcp.tools import chatroom as chatroom_tools
from magickit.web import decisions as decisions_module
from magickit.web import stops as stops_module
from magickit.web import stops_view
from magickit.web.json_body import SQLITE_INT_MAX
from tests.unit.test_board import _adapter, _collect, _no_deploys, _settings

HOST = "sg-tomtebo-01"
PROJECT = "spirrow-mindwire"


def _stops_body(stale: Any = 2700, unit: str = "thread:p/T-prev") -> dict[str, Any]:
    return {
        "schema": 1,
        "generated_at": "2026-11-30T07:00:00Z",
        "stale_after_seconds": stale,
        "stops": [{"unit": unit, "since": "2026-11-29T01:00:00Z", "next": None, "reason": "r"}],
        "blind": [],
    }


def _parked_body(stale: Any = 16200, thread: str = "T-prev") -> dict[str, Any]:
    return {
        "schema": 1,
        "scope": "sweep-candidates",
        "generated_at": "2026-11-29T00:00:00Z",
        "stale_after_seconds": stale,
        "rows": [
            {
                "thread_id": thread,
                "head_msg_id": "msg-1",
                "lane": "decision",
                "last_msg_at": "2026-11-28T10:00:00Z",
                "protocol_violation": False,
            }
        ],
    }


class _Endpoint:
    def __init__(self, path: str, error_type: str, body, store, key: str, items: str) -> None:
        self.path = path
        self.error_type = error_type
        self.body = body
        self.store = store
        self.key = key
        self.items = items

    async def snapshot(self) -> Any:
        return (await self.store.read_snapshot()).get(self.key)


@pytest.fixture(autouse=True)
def _configured():
    chatroom_tools.configure(Settings())
    yield
    chatroom_tools._settings = None


@pytest.fixture(params=["stops", "parked"])
def endpoint(request, temp_db_path, monkeypatch) -> _Endpoint:
    if request.param == "stops":
        store = StopLedgerStore(db_path=temp_db_path)
        monkeypatch.setattr(stops_module, "_get_stop_ledger_store", lambda: store)
        return _Endpoint(
            f"/v1/stops/{HOST}", "InvalidStopsPayload", _stops_body, store, HOST, "stops"
        )
    pstore = ParkedIndexStore(db_path=temp_db_path)
    monkeypatch.setattr(decisions_module, "_get_parked_index_store", lambda: pstore)
    return _Endpoint(
        f"/v1/decisions/{PROJECT}/parked",
        "InvalidParkedIndexPayload",
        _parked_body,
        pstore,
        PROJECT,
        "rows",
    )


async def _put(path: str, *, content: bytes | None = None, headers=None, json_body=None):
    app = create_app()
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://testserver"
    ) as client:
        if json_body is not None:
            return await client.put(path, json=json_body)
        return await client.put(path, content=content, headers=headers or {})


_JSON = {"content-type": "application/json"}

_BAD_RAW: list[tuple[str, bytes | None, dict[str, str]]] = [
    ("no-body", None, {}),
    ("no-body-json-type", None, _JSON),
    ("null", b"null", _JSON),
    ("broken-json", b'{"schema": 1,', _JSON),
    ("not-utf8", b"\xff\xfe{", _JSON),
    ("array", b"[1, 2]", _JSON),
    # Deeper than the decoder's recursion limit: RecursionError, not 500.
    ("deep-nesting", b'{"a": ' + b"[" * 200_000 + b"]" * 200_000 + b"}", _JSON),
]


@pytest.mark.asyncio
@pytest.mark.parametrize("name,content,headers", _BAD_RAW, ids=[n for n, _, _ in _BAD_RAW])
async def test_a_malformed_body_is_400_not_422_and_keeps_the_set(
    endpoint: _Endpoint, name, content, headers
):
    assert (await _put(endpoint.path, json_body=endpoint.body())).status_code == 200
    before = await endpoint.snapshot()

    resp = await _put(endpoint.path, content=content, headers=headers)

    assert resp.status_code == 400, (name, resp.text)
    assert resp.json()["error_type"] == endpoint.error_type
    assert await endpoint.snapshot() == before


@pytest.mark.asyncio
@pytest.mark.parametrize("literal", ["NaN", "Infinity", "-Infinity", "1e999"])
async def test_nonfinite_numbers_are_400_and_keep_the_set(endpoint: _Endpoint, literal):
    # An otherwise valid payload whose stale_after_seconds is a non-finite
    # number: Python's decoder would accept it, and echoing it into the 400
    # envelope's details made JSONResponse raise (500).
    assert (await _put(endpoint.path, json_body=endpoint.body())).status_code == 200
    before = await endpoint.snapshot()
    raw = json.dumps(endpoint.body(stale="__STALE__")).replace('"__STALE__"', literal)

    resp = await _put(endpoint.path, content=raw.encode(), headers=_JSON)

    assert resp.status_code == 400, (literal, resp.text)
    assert resp.json()["error_type"] == endpoint.error_type
    assert resp.json()["error"] == "request body must be valid JSON"
    assert await endpoint.snapshot() == before


@pytest.mark.asyncio
async def test_a_json_object_sent_as_text_plain_is_400_and_keeps_the_set(endpoint: _Endpoint):
    assert (await _put(endpoint.path, json_body=endpoint.body())).status_code == 200
    before = await endpoint.snapshot()

    resp = await _put(
        endpoint.path,
        # The same valid object: had it been stored, received_at would move.
        content=json.dumps(endpoint.body()).encode(),
        headers={"content-type": "text/plain"},
    )

    assert resp.status_code == 400, resp.text
    assert resp.json()["error_type"] == endpoint.error_type
    assert resp.json()["error"] == "Content-Type must be application/json"
    assert await endpoint.snapshot() == before


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "content_type",
    ["application/json; charset=utf-8", "application/vnd.mindwire+json", None],
    ids=["json-charset", "plus-json", "no-header"],
)
async def test_json_content_types_are_read(endpoint: _Endpoint, content_type):
    headers = {} if content_type is None else {"content-type": content_type}
    resp = await _put(
        endpoint.path, content=json.dumps(endpoint.body()).encode(), headers=headers
    )
    assert resp.status_code == 200, resp.text
    assert len((await endpoint.snapshot())[endpoint.items]) == 1


@pytest.mark.asyncio
async def test_stale_after_over_sqlite_max_is_400_and_never_reaches_the_store(
    endpoint: _Endpoint, monkeypatch
):
    assert (await _put(endpoint.path, json_body=endpoint.body())).status_code == 200
    before = await endpoint.snapshot()
    calls: list[Any] = []

    async def spy(*args: Any, **kw: Any) -> Any:
        calls.append(args)
        raise AssertionError("the store must not be called")

    monkeypatch.setattr(endpoint.store, "replace", spy)

    resp = await _put(endpoint.path, json_body=endpoint.body(SQLITE_INT_MAX + 1))

    assert resp.status_code == 400, resp.text
    payload = resp.json()
    assert payload["error_type"] == endpoint.error_type
    assert payload["details"]["max"] == SQLITE_INT_MAX
    assert calls == []
    assert await endpoint.snapshot() == before


@pytest.mark.asyncio
async def test_stale_after_at_sqlite_max_is_stored_and_read_back(endpoint: _Endpoint):
    resp = await _put(endpoint.path, json_body=endpoint.body(SQLITE_INT_MAX))

    assert resp.status_code == 200, resp.text
    assert (await endpoint.snapshot())["stale_after_seconds"] == SQLITE_INT_MAX


@pytest.mark.asyncio
async def test_sqlite_max_flows_through_the_board_and_the_watcher(
    temp_db_path, monkeypatch
):
    """The downstream readers of the stored value (board, watcher) do not raise."""
    _no_deploys(monkeypatch)
    stop_store = StopLedgerStore(db_path=temp_db_path)
    parked_store = ParkedIndexStore(db_path=temp_db_path)
    monkeypatch.setattr(stops_module, "_get_stop_ledger_store", lambda: stop_store)
    monkeypatch.setattr(decisions_module, "_get_parked_index_store", lambda: parked_store)

    resp = await _put(f"/v1/stops/{HOST}", json_body=_stops_body(SQLITE_INT_MAX))
    assert resp.status_code == 200
    assert (
        await _put(f"/v1/decisions/{PROJECT}/parked", json_body=_parked_body(SQLITE_INT_MAX))
    ).status_code == 200

    # 停止ページ (stall ledger の読み手) と受信箱 (parked index の読み手)。
    # #139 で板の停止欄・人待ち欄はこの 2 つに移った。
    settings = _settings(temp_db_path)
    with patch.object(stops_view, "ChatroomAdapter", return_value=_adapter()):
        page = await stops_view.collect(settings)
    host = next(h for h in page["hosts"] if h.host == HOST)
    assert host.stale is False
    assert [s.stale for s in page["sources"]] == [False]

    context = await _collect(_adapter(), settings)
    assert not any("同期が止まっています" in n for n in context["notices"])

    sent: list[str] = []

    async def sender(text: str) -> bool:
        sent.append(text)
        return True

    assert await StopLedgerStaleWatcher(stop_store, sender).run_cycle() == []
    assert sent == []
