"""The stall-ledger receiver: ``StopLedgerStore`` and ``PUT /v1/stops/{host}``.

Thread spirrow-mindwire/T-unified-stop-watchdog. The sender is mindwire's stall
ledger, which PUTs its whole set of open stops every tick.

What is pinned here:

- the set is replaced whole, per host; an empty ``stops`` list is a valid
  report that clears the set and still refreshes ``received_at``;
- every malformed body is refused with 400 ``InvalidStopsPayload`` and stores
  nothing (the previous set survives);
- keys outside the contract are dropped;
- a store failure is 503 ``StopsStoreUnavailable``, not 500.
"""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from typing import Any

import httpx
import pytest

from magickit.core.stop_ledger import StopLedgerStore
from magickit.main import create_app
from magickit.web import stops as stops_module

HOST = "sg-tomtebo-01"
PATH = f"/v1/stops/{HOST}"
BASE = datetime(2026, 11, 30, 7, 0, 0, tzinfo=UTC)


def _stop(unit: str = "thread:spirrow-x/T-y", **kw: Any) -> dict[str, Any]:
    row = {
        "unit": unit,
        "since": "2026-11-29T01:00:00Z",
        "next": "Bohr",
        "reason": "no motion",
    }
    row.update(kw)
    return row


def _blind(**kw: Any) -> dict[str, Any]:
    row = {
        "source": "chatroom:spirrow-x",
        "outcome": "http_error",
        "since": "2026-11-30T06:00:00Z",
    }
    row.update(kw)
    return row


def _body(
    stops: list[Any] | None = None, blind: list[Any] | None = None, **kw: Any
) -> dict[str, Any]:
    body: dict[str, Any] = {
        "schema": 1,
        "generated_at": "2026-11-30T07:00:00Z",
        "stale_after_seconds": 2700,
        "stops": stops if stops is not None else [],
        "blind": blind if blind is not None else [],
    }
    body.update(kw)
    return body


def _iso(value: datetime) -> str:
    return value.isoformat(timespec="microseconds").replace("+00:00", "Z")


class _StepClock:
    def __init__(self) -> None:
        self.n = 0

    def __call__(self) -> datetime:
        value = BASE + timedelta(seconds=self.n)
        self.n += 1
        return value


@pytest.fixture
def stop_store(temp_db_path, monkeypatch) -> StopLedgerStore:
    store = StopLedgerStore(db_path=temp_db_path, clock=_StepClock())
    monkeypatch.setattr(stops_module, "_get_stop_ledger_store", lambda: store)
    return store


async def _put(path: str, body: Any) -> httpx.Response:
    app = create_app()
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://testserver"
    ) as client:
        return await client.put(path, json=body)


# --- store ----------------------------------------------------------------


@pytest.mark.asyncio
async def test_a_host_that_never_reported_is_absent(temp_db_path):
    assert await StopLedgerStore(temp_db_path).read_snapshot() == {}


@pytest.mark.asyncio
async def test_store_replaces_the_whole_set_per_host(temp_db_path):
    store = StopLedgerStore(temp_db_path, clock=_StepClock())
    first = await store.replace(
        HOST, _body([_stop("thread:p/T-A"), _stop("thread:p/T-B")], [_blind()])
    )
    await store.replace("other-host", _body([_stop("pr:o/r#1")]))
    second = await store.replace(HOST, _body([_stop("thread:p/T-B")]))

    assert first == {
        "host": HOST,
        "received_at": _iso(BASE),
        "stop_count": 2,
        "previous_stop_count": None,
    }
    assert second["previous_stop_count"] == 2
    assert second["received_at"] == _iso(BASE + timedelta(seconds=2))
    snap = await store.read_snapshot()
    assert [s["unit"] for s in snap[HOST]["stops"]] == ["thread:p/T-B"]
    assert snap[HOST]["blind"] == []
    assert snap[HOST]["stop_count"] == 1
    assert [s["unit"] for s in snap["other-host"]["stops"]] == ["pr:o/r#1"]


# --- PUT: success -----------------------------------------------------------


@pytest.mark.asyncio
async def test_put_stores_the_set_and_reports_counts(stop_store):
    resp = await _put(PATH, _body([_stop(), _stop("pr:o/r#5", next=None)], [_blind()]))

    assert resp.status_code == 200, resp.text
    assert resp.json() == {
        "host": HOST,
        "received_at": _iso(BASE),
        "stop_count": 2,
        "previous_stop_count": None,
    }
    snap = (await stop_store.read_snapshot())[HOST]
    assert snap["stale_after_seconds"] == 2700
    assert snap["generated_at"] == "2026-11-30T07:00:00Z"
    assert snap["stops"][1] == {
        "unit": "pr:o/r#5",
        "since": "2026-11-29T01:00:00Z",
        "next": None,
        "reason": "no motion",
    }
    assert snap["blind"] == [_blind()]


@pytest.mark.asyncio
async def test_put_replaces_all_and_an_empty_list_clears(stop_store):
    await _put(PATH, _body([_stop("thread:p/T-A"), _stop("thread:p/T-B")]))
    resp = await _put(PATH, _body([]))

    assert resp.status_code == 200, resp.text
    assert resp.json()["stop_count"] == 0
    assert resp.json()["previous_stop_count"] == 2
    snap = (await stop_store.read_snapshot())[HOST]
    assert snap["stops"] == []
    # The empty report still counts as a report: received_at moved on.
    assert snap["received_at"] == _iso(BASE + timedelta(seconds=1))


@pytest.mark.asyncio
async def test_unknown_keys_are_dropped(stop_store):
    resp = await _put(
        PATH,
        _body(
            [_stop(extra="x", operator_task="do it")],
            [_blind(detail="secret")],
            unknown_top="y",
        ),
    )

    assert resp.status_code == 200, resp.text
    snap = (await stop_store.read_snapshot())[HOST]
    assert set(snap["stops"][0]) == {"unit", "since", "next", "reason"}
    assert set(snap["blind"][0]) == {"source", "outcome", "since"}


@pytest.mark.asyncio
async def test_next_action_is_kept_when_sent(stop_store):
    """次の一手 (T-unified-stop-watchdog 追記): optional, stored as sent, on stops and blind."""
    resp = await _put(
        PATH,
        _body(
            [_stop(next_action="Takahito: Clear-Quarantine.ps1"), _stop("pr:o/r#1")],
            [_blind(next_action="tomtebo の直接セッション: magickit を確かめる")],
        ),
    )

    assert resp.status_code == 200, resp.text
    snap = (await stop_store.read_snapshot())[HOST]
    assert snap["stops"][0]["next_action"] == "Takahito: Clear-Quarantine.ps1"
    assert "next_action" not in snap["stops"][1]
    assert snap["blind"][0]["next_action"].startswith("tomtebo")


@pytest.mark.asyncio
@pytest.mark.parametrize("where", ["stop", "blind"])
async def test_a_non_string_next_action_is_400(stop_store, where):
    body = (
        _body([_stop(next_action=3)])
        if where == "stop"
        else _body([_stop()], [_blind(next_action=["x"])])
    )
    resp = await _put(PATH, body)
    assert resp.status_code == 400, resp.text
    assert "next_action must be a string" in resp.text


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "unit", ["thread:p/T-1", "pr:o/r#1", "quarantine:x", "conductor:y", "brand-new:z"]
)
async def test_unit_kinds_are_not_policed(stop_store, unit):
    """A new kind from the sender must not blank the watchdog with a 400."""
    resp = await _put(PATH, _body([_stop(unit)]))
    assert resp.status_code == 200, resp.text


@pytest.mark.asyncio
async def test_empty_reason_is_accepted(stop_store):
    resp = await _put(PATH, _body([_stop(reason="")]))
    assert resp.status_code == 200, resp.text


# --- PUT: every rejection path -------------------------------------------


_BAD_BODIES: list[tuple[str, Any]] = [
    ("not-an-object", [1, 2]),
    ("schema-missing", {k: v for k, v in _body().items() if k != "schema"}),
    ("schema-2", _body(schema=2)),
    ("schema-bool", _body(schema=True)),
    ("schema-string", _body(schema="1")),
    ("generated_at-missing", {k: v for k, v in _body().items() if k != "generated_at"}),
    ("generated_at-no-z", _body(generated_at="2026-11-30T07:00:00+00:00")),
    ("generated_at-garbage", _body(generated_at="yesterdayZ")),
    ("generated_at-number", _body(generated_at=12345)),
    ("stale-missing", {k: v for k, v in _body().items() if k != "stale_after_seconds"}),
    ("stale-zero", _body(stale_after_seconds=0)),
    ("stale-negative", _body(stale_after_seconds=-5)),
    ("stale-float", _body(stale_after_seconds=2700.0)),
    ("stale-bool", _body(stale_after_seconds=True)),
    ("stale-string", _body(stale_after_seconds="2700")),
    ("stops-missing", {k: v for k, v in _body().items() if k != "stops"}),
    ("stops-object", _body(stops={"unit": "x"})),
    ("blind-missing", {k: v for k, v in _body().items() if k != "blind"}),
    ("blind-null", {**_body(), "blind": None}),
    ("stop-not-object", _body(["thread:p/T-1"])),
    ("stop-unit-missing", _body([{k: v for k, v in _stop().items() if k != "unit"}])),
    ("stop-unit-empty", _body([_stop("")])),
    ("stop-unit-number", _body([_stop(7)])),
    ("stop-since-missing", _body([{k: v for k, v in _stop().items() if k != "since"}])),
    ("stop-since-no-z", _body([_stop(since="2026-11-29T01:00:00")])),
    ("stop-since-null", _body([_stop(since=None)])),
    ("stop-next-missing", _body([{k: v for k, v in _stop().items() if k != "next"}])),
    ("stop-next-number", _body([_stop(next=3)])),
    ("stop-next-list", _body([_stop(next=["Bohr"])])),
    ("stop-reason-missing", _body([{k: v for k, v in _stop().items() if k != "reason"}])),
    ("stop-reason-null", _body([_stop(reason=None)])),
    ("blind-not-object", _body([], ["chatroom:x"])),
    ("blind-source-missing", _body([], [{k: v for k, v in _blind().items() if k != "source"}])),
    ("blind-source-empty", _body([], [_blind(source="")])),
    ("blind-outcome-missing", _body([], [{k: v for k, v in _blind().items() if k != "outcome"}])),
    ("blind-outcome-number", _body([], [_blind(outcome=500)])),
    ("blind-since-bad", _body([], [_blind(since="2026-11-30")])),
    # A bad row after a good one: nothing from the body is stored.
    ("second-stop-bad", _body([_stop("thread:p/T-ok"), _stop(since="nope")])),
]


@pytest.mark.asyncio
@pytest.mark.parametrize("name,body", _BAD_BODIES, ids=[n for n, _ in _BAD_BODIES])
async def test_a_malformed_body_is_400_and_stores_nothing(stop_store, name, body):
    await stop_store.replace(HOST, _body([_stop("thread:p/T-prev")]))

    resp = await _put(PATH, body)

    assert resp.status_code == 400, (name, resp.text)
    payload = resp.json()
    assert payload["error_type"] == "InvalidStopsPayload"
    assert isinstance(payload["error"], str) and payload["error"]
    assert isinstance(payload["details"], dict)
    snap = (await stop_store.read_snapshot())[HOST]
    assert [s["unit"] for s in snap["stops"]] == ["thread:p/T-prev"]
    assert snap["received_at"] == _iso(BASE)  # not refreshed by the refused PUT


@pytest.mark.asyncio
@pytest.mark.parametrize("host", ["...", "a.b", "host_1", "SG-TOMTEBO-01"])
async def test_hosts_inside_the_alphabet_are_accepted(stop_store, host):
    resp = await _put(f"/v1/stops/{host}", _body())
    assert resp.status_code == 200, resp.text
    assert resp.json()["host"] == host


@pytest.mark.asyncio
@pytest.mark.parametrize("host", ["bad%20host", "a%2Bb", "host%3Ax", "%2E"])
async def test_hosts_outside_the_alphabet_are_refused(stop_store, host):
    resp = await _put(f"/v1/stops/{host}", _body())
    assert resp.status_code == 400, resp.text
    assert resp.json()["error_type"] == "InvalidStopsPayload"
    assert await stop_store.read_snapshot() == {}


@pytest.mark.asyncio
async def test_a_dot_dot_host_never_lands(stop_store):
    # The client or router may normalise "%2E%2E" away before the handler sees
    # it; whichever layer answers, nothing is stored under "..".
    resp = await _put("/v1/stops/%2E%2E", _body())
    assert resp.status_code in (400, 404, 405), resp.text
    assert await stop_store.read_snapshot() == {}


# --- PUT: store outage --------------------------------------------------------


@pytest.mark.asyncio
async def test_a_store_failure_is_503(temp_db_path, monkeypatch):
    class _Broken:
        async def replace(self, host, payload):
            raise RuntimeError("disk full")

    monkeypatch.setattr(stops_module, "_get_stop_ledger_store", lambda: _Broken())

    resp = await _put(PATH, _body([_stop()]))

    assert resp.status_code == 503
    assert resp.json() == {
        "error_type": "StopsStoreUnavailable",
        "error": "disk full",
        "details": {"host": HOST},
    }


@pytest.mark.asyncio
async def test_a_store_that_cannot_be_constructed_is_503(monkeypatch):
    def _boom():
        raise OSError("cannot create db directory")

    monkeypatch.setattr(stops_module, "_get_stop_ledger_store", _boom)

    resp = await _put(PATH, _body())

    assert resp.status_code == 503
    assert resp.json()["error_type"] == "StopsStoreUnavailable"
