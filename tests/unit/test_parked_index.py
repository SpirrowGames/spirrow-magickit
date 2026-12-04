"""The parked index receiver: ``ParkedIndexStore`` and ``PUT /v1/decisions/{project}/parked``.

Thread T-board-parked-index-intake-and-human-wait-sections (Bohr msg-1820 /
v2 msg-1822). The contract is spirrow-mindwire's msg-10170 r2; the sender is
spirrow-mindwire PR #617 (``deploy/lib/BoardParkedSync.ps1``).

What is pinned here:

- the set is replaced whole, per project, in one transaction (M3), and a
  failure in the middle leaves the previous set and ``received_at`` intact;
- ``read_snapshot`` never pairs one generation's ``received_at`` with
  another generation's rows, under real concurrent readers and a writer on
  separate connections (Einstein msg-1821 obj 1, and the go that followed v2);
- the HTTP layer refuses any malformed body with 400 and stores nothing, and
  drops keys outside the contract (D2': ``operator_task`` never lands).
"""

from __future__ import annotations

import asyncio
import sqlite3
import time
from datetime import datetime, timedelta, timezone
from typing import Any

import httpx
import pytest

from magickit.config import Settings
from magickit.core.parked_index import ParkedIndexStore
from magickit.main import create_app
from magickit.mcp.tools import chatroom as chatroom_tools
from magickit.web import decisions as decisions_module

PROJECT = "spirrow-mindwire"
PATH = f"/v1/decisions/{PROJECT}/parked"
BASE = datetime(2026, 11, 29, 0, 0, 0, tzinfo=timezone.utc)


def _row(thread_id: str, head: str = "msg-1", **kw: Any) -> dict[str, Any]:
    row = {
        "thread_id": thread_id,
        "head_msg_id": head,
        "lane": "decision",
        "last_msg_at": "2026-11-28T10:00:00Z",
        "protocol_violation": False,
    }
    row.update(kw)
    return row


def _body(rows: list[dict[str, Any]] | None = None, **kw: Any) -> dict[str, Any]:
    body = {
        "schema": 1,
        "generated_at": "2026-11-29T00:00:00Z",
        "stale_after_seconds": 16200,
        "scope": "sweep-candidates",
        "rows": rows if rows is not None else [],
    }
    body.update(kw)
    return body


def _iso(value: datetime) -> str:
    return value.isoformat(timespec="microseconds").replace("+00:00", "Z")


class _StepClock:
    """Each call returns BASE + n seconds: one distinct ``received_at`` per replace."""

    def __init__(self) -> None:
        self.n = 0

    def __call__(self) -> datetime:
        value = BASE + timedelta(seconds=self.n)
        self.n += 1
        return value


@pytest.fixture
def parked_store(temp_db_path, monkeypatch) -> ParkedIndexStore:
    store = ParkedIndexStore(db_path=temp_db_path)
    monkeypatch.setattr(decisions_module, "_get_parked_index_store", lambda: store)
    return store


@pytest.fixture(autouse=True)
def _configured():
    chatroom_tools.configure(Settings())
    yield
    chatroom_tools._settings = None


async def _put(path: str, body: Any) -> httpx.Response:
    app = create_app()
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://testserver"
    ) as client:
        return await client.put(path, json=body)


# --- store ----------------------------------------------------------------


@pytest.mark.asyncio
async def test_never_received_project_is_absent_from_the_snapshot(temp_db_path):
    """Absent = 未同期. The board tells it apart from an empty set by the key."""
    assert await ParkedIndexStore(temp_db_path).read_snapshot() == {}


@pytest.mark.asyncio
async def test_an_empty_set_is_a_received_project_with_no_rows(temp_db_path):
    store = ParkedIndexStore(temp_db_path, clock=_StepClock())
    result = await store.replace(PROJECT, _body([]))

    assert result == {
        "project": PROJECT,
        "received_at": _iso(BASE),
        "row_count": 0,
        "previous_row_count": None,
    }
    snap = await store.read_snapshot()
    assert snap[PROJECT]["rows"] == []
    assert snap[PROJECT]["row_count"] == 0
    assert snap[PROJECT]["received_at"] == _iso(BASE)
    assert snap[PROJECT]["stale_after_seconds"] == 16200


@pytest.mark.asyncio
async def test_m3_replacement_leaves_no_row_of_a_vanished_thread(temp_db_path):
    store = ParkedIndexStore(temp_db_path)
    await store.replace(PROJECT, _body([_row("T-A"), _row("T-B")]))
    result = await store.replace(PROJECT, _body([_row("T-B", head="msg-2")]))

    assert result["previous_row_count"] == 2
    rows = (await store.read_snapshot())[PROJECT]["rows"]
    assert [(r["thread_id"], r["head_msg_id"]) for r in rows] == [("T-B", "msg-2")]


@pytest.mark.asyncio
async def test_replacing_one_project_does_not_touch_another(temp_db_path):
    store = ParkedIndexStore(temp_db_path)
    await store.replace("p1", _body([_row("T-A")]))
    await store.replace("p2", _body([_row("T-B")]))
    await store.replace("p1", _body([]))

    snap = await store.read_snapshot()
    assert snap["p1"]["rows"] == []
    assert [r["thread_id"] for r in snap["p2"]["rows"]] == ["T-B"]


@pytest.mark.asyncio
async def test_a_failure_mid_transaction_keeps_the_previous_set_and_received_at(
    temp_db_path,
):
    """Fault injected after the DELETE: the duplicate key fails the 2nd INSERT.

    The HTTP layer refuses duplicates before the store, so this body can only
    reach the store directly -- which is exactly what makes it a mid-transaction
    fault rather than a validation one.
    """
    store = ParkedIndexStore(temp_db_path, clock=_StepClock())
    await store.replace(PROJECT, _body([_row("T-A"), _row("T-B")]))
    before = await store.read_snapshot()

    with pytest.raises(sqlite3.IntegrityError):
        await store.replace(PROJECT, _body([_row("T-C"), _row("T-C")]))

    assert await store.read_snapshot() == before


@pytest.mark.asyncio
async def test_protocol_violation_round_trips_as_a_bool(temp_db_path):
    store = ParkedIndexStore(temp_db_path)
    await store.replace(
        PROJECT,
        _body([_row("T-A", protocol_violation=True), _row("T-B", last_msg_at=None)]),
    )
    rows = {r["thread_id"]: r for r in (await store.read_snapshot())[PROJECT]["rows"]}
    assert rows["T-A"]["protocol_violation"] is True
    assert rows["T-B"]["protocol_violation"] is False
    assert rows["T-B"]["last_msg_at"] is None


@pytest.mark.asyncio
async def test_snapshot_never_mixes_generations_under_concurrent_replace(temp_db_path):
    """Einstein msg-1821 obj 1 / the v2 go: a reader racing a writer.

    The writer cycles {A,B,C} -> {} -> {A}; every generation gets a distinct
    ``received_at`` (step clock) and a distinct ``head_msg_id``, so a row from
    the wrong generation cannot look right. The expected rows for every
    ``received_at`` are computed **before** the run, so a reader that lands
    between a commit and the writer's return still has something to check
    against.

    Each store call opens its own aiosqlite connection (its own thread), so the
    readers and the writer are separate connections really running at the same
    time; the timing intervals recorded below prove the overlap happened rather
    than assuming it.

    The writer is paced by the readers: after each replace it waits for one
    read to finish before starting the next. Left unpaced, the writer can
    retake the lock so quickly that every reader sits in SQLite's busy handler
    until all 90 generations are written, and then sees only the last one
    (CI, Python 3.11, 2026-12-01: ``assert 1 >= 3``). That is a test that
    raced nothing, not a store defect. The other readers are still mid-read
    when the next replace starts, so the overlap stays real.
    """
    generations = 90
    shapes = (("T-A", "T-B", "T-C"), (), ("T-A",))
    payloads: list[dict[str, Any]] = []
    expected: dict[str, frozenset[tuple[str, str]]] = {}
    for gen in range(generations):
        threads = shapes[gen % len(shapes)]
        rows = [_row(t, head=f"msg-{gen}") for t in threads]
        payloads.append(_body(rows, generated_at=_iso(BASE)))
        expected[_iso(BASE + timedelta(seconds=gen))] = frozenset(
            (t, f"msg-{gen}") for t in threads
        )

    writer = ParkedIndexStore(temp_db_path, clock=_StepClock())
    reader = ParkedIndexStore(temp_db_path)
    write_spans: list[tuple[float, float]] = []
    read_spans: list[tuple[float, float]] = []
    seen_generations: set[str] = set()
    violations: list[str] = []
    done = asyncio.Event()
    read_finished = asyncio.Event()

    async def write() -> None:
        try:
            for payload in payloads:
                start = time.perf_counter()
                await writer.replace(PROJECT, payload)
                write_spans.append((start, time.perf_counter()))
                read_finished.clear()
                await asyncio.wait_for(read_finished.wait(), timeout=30)
        finally:
            done.set()  # also on failure, so the readers stop

    async def read() -> None:
        while not done.is_set():
            start = time.perf_counter()
            snap = await reader.read_snapshot()
            read_spans.append((start, time.perf_counter()))
            read_finished.set()
            entry = snap.get(PROJECT)
            if entry is None:
                continue  # before the first commit
            received = entry["received_at"]
            seen_generations.add(received)
            got = frozenset((r["thread_id"], r["head_msg_id"]) for r in entry["rows"])
            if received not in expected:
                violations.append(f"unknown received_at {received}")
            elif got != expected[received]:
                violations.append(
                    f"{received}: rows {sorted(got)} != {sorted(expected[received])}"
                )
            if len(entry["rows"]) != entry["row_count"]:
                violations.append(
                    f"{received}: {len(entry['rows'])} rows, row_count {entry['row_count']}"
                )

    await asyncio.gather(write(), read(), read(), read())

    assert violations == []
    assert len(write_spans) == generations
    # The race really happened: readers saw several generations, and at least
    # one read was in flight while a replace was.
    assert len(seen_generations) >= 3
    overlapping = sum(
        1
        for rs, re_ in read_spans
        if any(rs < we and ws < re_ for ws, we in write_spans)
    )
    assert overlapping > 0


# --- PUT endpoint -----------------------------------------------------------


@pytest.mark.asyncio
async def test_put_replaces_and_reports(parked_store):
    first = await _put(PATH, _body([_row("T-A"), _row("T-B")]))
    assert first.status_code == 200
    assert first.json()["row_count"] == 2
    assert first.json()["previous_row_count"] is None
    assert first.json()["project"] == PROJECT

    second = await _put(PATH, _body([]))
    assert second.status_code == 200
    assert second.json()["row_count"] == 0
    assert second.json()["previous_row_count"] == 2
    assert (await parked_store.read_snapshot())[PROJECT]["rows"] == []


@pytest.mark.asyncio
async def test_put_accepts_the_body_the_sender_builds(parked_store):
    """The literal shape of New-ParkedIndexBody in PR #617 (seconds-precision Z, 16200)."""
    body = {
        "schema": 1,
        "generated_at": "2026-11-29T01:22:03Z",
        "stale_after_seconds": 16200,
        "scope": "sweep-candidates",
        "rows": [
            {
                "thread_id": "T-x",
                "head_msg_id": "msg-10",
                "lane": "operator_work",
                "last_msg_at": None,
                "protocol_violation": False,
            }
        ],
    }
    resp = await _put(PATH, body)
    assert resp.status_code == 200, resp.text


@pytest.mark.asyncio
async def test_put_drops_keys_outside_the_contract(parked_store, temp_db_path):
    """D2': operator_task / body text sent by mistake have nowhere to land."""
    body = _body(
        [_row("T-A", operator_task="SECRET-TASK", content="SECRET-BODY")],
        ask="SECRET-ASK",
    )
    resp = await _put(PATH, body)
    assert resp.status_code == 200

    row = (await parked_store.read_snapshot())[PROJECT]["rows"][0]
    assert set(row) == {"thread_id", "head_msg_id", "lane", "last_msg_at", "protocol_violation"}
    conn = sqlite3.connect(temp_db_path)
    try:
        dump = "\n".join(conn.iterdump())
    finally:
        conn.close()
    assert "SECRET" not in dump


_BAD_BODIES = [
    pytest.param([], id="body-not-object"),
    pytest.param(_body(schema=2), id="schema-2"),
    pytest.param(_body(schema=True), id="schema-bool"),
    pytest.param(_body(scope="everything"), id="scope"),
    pytest.param(_body(stale_after_seconds=0), id="stale-zero"),
    pytest.param(_body(stale_after_seconds="16200"), id="stale-str"),
    pytest.param(_body(stale_after_seconds=True), id="stale-bool"),
    pytest.param(_body(stale_after_seconds=1.5), id="stale-float"),
    pytest.param(_body(generated_at="2026-11-29T00:00:00"), id="generated-no-z"),
    pytest.param(_body(generated_at="yesterday Z"), id="generated-garbage"),
    pytest.param(_body(generated_at=None), id="generated-missing"),
    pytest.param(_body(rows=None) | {"rows": None}, id="rows-null"),
    pytest.param(_body(rows=[_row("T-A"), _row("T-A")]), id="duplicate-thread"),
    pytest.param(_body(rows=["T-A"]), id="row-not-object"),
    pytest.param(_body(rows=[_row("")]), id="thread-empty"),
    pytest.param(_body(rows=[_row("T-A", head="")]), id="head-empty"),
    # PR #129 gate round 2: ids the board links cannot represent.
    pytest.param(_body(rows=[_row("..")]), id="thread-dotdot"),
    pytest.param(_body(rows=[_row(".")]), id="thread-dot"),
    pytest.param(_body(rows=[_row("a/b")]), id="thread-slash"),
    pytest.param(_body(rows=[_row("T#1")]), id="thread-hash"),
    pytest.param(_body(rows=[_row("x?y")]), id="thread-query"),
    pytest.param(_body(rows=[_row("a%2Fb")]), id="thread-percent"),
    pytest.param(_body(rows=[_row("sp ace")]), id="thread-space"),
    pytest.param(_body(rows=[_row("a\\b")]), id="thread-backslash"),
    pytest.param(_body(rows=[_row("スレッド")]), id="thread-non-ascii"),
    pytest.param(_body(rows=[_row("T-A", lane=None)]), id="lane-null"),
    pytest.param(_body(rows=[_row("T-A", last_msg_at=5)]), id="last-msg-at-int"),
    pytest.param(
        _body(rows=[{k: v for k, v in _row("T-A").items() if k != "last_msg_at"}]),
        id="last-msg-at-missing",
    ),
    pytest.param(_body(rows=[_row("T-A", protocol_violation="true")]), id="pv-string"),
    pytest.param(_body(rows=[_row("T-A", protocol_violation=1)]), id="pv-int"),
    pytest.param(
        _body(rows=[{k: v for k, v in _row("T-A").items() if k != "protocol_violation"}]),
        id="pv-missing",
    ),
]


@pytest.mark.asyncio
@pytest.mark.parametrize("bad", _BAD_BODIES)
async def test_put_refuses_a_malformed_body_and_stores_nothing(parked_store, bad):
    ok = await _put(PATH, _body([_row("T-keep")]))
    assert ok.status_code == 200
    before = await parked_store.read_snapshot()

    resp = await _put(PATH, bad)

    assert resp.status_code == 400
    assert resp.json()["error_type"] == "InvalidParkedIndexPayload"
    assert await parked_store.read_snapshot() == before


@pytest.mark.asyncio
@pytest.mark.parametrize("project", ["a%23b", "a%3Fb", "%2E%2E", "a%20b"])
async def test_put_refuses_a_project_the_board_links_cannot_represent(
    parked_store, project
):
    resp = await _put(f"/v1/decisions/{project}/parked", _body([]))
    assert resp.status_code == 400
    assert resp.json()["error_type"] == "InvalidParkedIndexPayload"
    assert await parked_store.read_snapshot() == {}


@pytest.mark.asyncio
async def test_put_reports_a_store_outage_as_503(monkeypatch):
    class _Broken:
        async def replace(self, project, payload):
            raise RuntimeError("disk gone")

    monkeypatch.setattr(decisions_module, "_get_parked_index_store", lambda: _Broken())
    resp = await _put(PATH, _body([]))
    assert resp.status_code == 503
    assert resp.json()["error_type"] == "ParkedIndexStoreUnavailable"


@pytest.mark.asyncio
async def test_put_reports_a_store_construction_failure_as_503(monkeypatch):
    """PR #129 gate round 1, objection 2: the factory itself raising (e.g. the
    db directory cannot be created) is the same outage, not an unhandled 500."""

    def _factory():
        raise PermissionError("cannot create db directory")

    monkeypatch.setattr(decisions_module, "_get_parked_index_store", _factory)
    resp = await _put(PATH, _body([]))
    assert resp.status_code == 503
    assert resp.json()["error_type"] == "ParkedIndexStoreUnavailable"
    assert "cannot create db directory" in resp.json()["error"]


@pytest.mark.asyncio
async def test_put_reports_a_real_unwritable_db_parent_as_503(tmp_path, monkeypatch):
    """The real ``ParkedIndexStore`` constructor, with a db parent that is a file."""
    blocker = tmp_path / "not-a-dir"
    blocker.write_text("x")
    monkeypatch.setattr(
        decisions_module,
        "_get_parked_index_store",
        lambda: ParkedIndexStore(db_path=str(blocker / "sub" / "magickit.db")),
    )
    resp = await _put(PATH, _body([]))
    assert resp.status_code == 503
    assert resp.json()["error_type"] == "ParkedIndexStoreUnavailable"


def test_parked_route_does_not_collide_with_the_material_route():
    from tests.route_table import route_table

    table = route_table(create_app())
    assert table[("PUT", "/v1/decisions/{project}/parked")] == [
        "magickit.web.decisions.put_parked_index"
    ]
    assert table[("PUT", "/v1/decisions/{project}/{thread_id}/material")] == [
        "magickit.web.decisions.put_decision_material"
    ]
    # No read-back GET (Einstein msg-1821 obj 2).
    assert ("GET", "/v1/decisions/{project}/parked") not in table
