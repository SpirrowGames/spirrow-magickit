"""ADR-2026-10-09-23 unit 4 dependency: idempotent turn requests.

Caller-chosen ids on create, the tombstone-leaving withdrawal
(``PUT .../withdrawal``), ``GET .../{id}`` with ``status``, and ``ack``.
Races use a sync point: one transaction is held open inside its ``BEGIN
IMMEDIATE`` until the competing call has entered the store's transaction
helper. What the test fixes is the order -- the holder commits first, the
competitor reads the holder's committed result -- not that the competitor
was already blocked on SQLite's lock when the holder was released.
"""

from __future__ import annotations

import asyncio
import sqlite3
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Any

import httpx
import pytest

from magickit.executor_pool import api as api_module
from magickit.executor_pool.store import ExecutorPoolStore, PoolConflictError
from tests.unit.test_executor_pool import BASE, Clock, Pool, _app

TARGET = {"project": "proj", "thread_id": "T-1", "executor": "ex-a"}


class IdemPool(Pool):
    async def create_id(self, rid: str, **over: Any) -> httpx.Response:
        body: dict[str, Any] = {"id": rid, **TARGET, "tag": "executor/v1.0.0"}
        body.update(over)
        return await self.client.post(f"{BASE}/turn-requests", json=body)

    async def withdrawal(self, rid: str, **over: Any) -> httpx.Response:
        return await self.client.put(
            f"{BASE}/turn-requests/{rid}/withdrawal", json={**TARGET, **over}
        )

    async def get(self, rid: str) -> httpx.Response:
        return await self.client.get(f"{BASE}/turn-requests/{rid}")

    async def ack(self, rid: str) -> httpx.Response:
        return await self.client.post(f"{BASE}/turn-requests/{rid}/ack")

    def count(self, rid: str) -> int:
        return self.rows("SELECT COUNT(*) FROM turn_requests WHERE id = ?", rid)[0][0]


async def _client(monkeypatch, db: str, store: ExecutorPoolStore):
    monkeypatch.setattr(api_module, "_get_store", lambda: store)
    app = _app(monkeypatch, enabled=True, db=db)
    return httpx.AsyncClient(transport=httpx.ASGITransport(app=app),
                             base_url="http://testserver")


@pytest.fixture
async def pool(monkeypatch, tmp_path: Path):
    db = str(tmp_path / "pool.db")
    clock = Clock()
    store = ExecutorPoolStore(db, clock=clock)
    async with await _client(monkeypatch, db, store) as client:
        yield IdemPool(client, store, clock, db)


# --- create with a caller-chosen id ----------------------------------------


async def test_create_with_id_is_201_then_200_with_the_same_row(pool):
    r1 = await pool.create_id("req-1")
    assert r1.status_code == 201, r1.text
    assert r1.json()["id"] == "req-1" and r1.json()["created"] is True
    assert r1.json()["status"] == "pending"
    r2 = await pool.create_id("req-1")
    assert r2.status_code == 200
    assert r2.json()["created"] is False
    assert {k: v for k, v in r2.json().items() if k != "created"} == {
        k: v for k, v in r1.json().items() if k != "created"}
    assert pool.count("req-1") == 1


async def test_concurrent_creates_of_one_id_make_one_row(pool):
    rs = await asyncio.gather(*(pool.create_id("req-c") for _ in range(8)))
    assert sorted(r.status_code for r in rs) == [200] * 7 + [201]
    assert pool.count("req-c") == 1


async def test_replay_returns_the_row_as_it_stands_now(pool):
    await pool.create_id("req-1")
    assert (await pool.claim("req-1")).status_code == 200
    r = await pool.create_id("req-1")
    assert r.status_code == 200 and r.json()["state"] == "claimed"
    assert (await pool.complete("req-1")).status_code == 200
    r = await pool.create_id("req-1")
    assert r.json()["state"] == "done" and r.json()["status"] == "completed"
    assert r.json()["result"] == {"ok": True}


async def test_replay_is_judged_before_occupancy_and_reservation(pool):
    await pool.create_id("req-1")
    assert (await pool.reserve()).status_code == 201  # rejects req-1
    r = await pool.create_id("req-1")
    assert r.status_code == 200 and r.json()["state"] == "rejected"
    assert (await pool.release()).status_code == 200
    await pool.create_id("req-2", thread_id="T-2")
    # req-2 occupies T-2; its own replay is not thread_occupied.
    assert (await pool.create_id("req-2", thread_id="T-2")).status_code == 200
    # A different id on the occupied thread still is.
    r = await pool.create_id("req-3", thread_id="T-2")
    assert r.status_code == 409 and r.json() == {"error": "thread_occupied"}
    assert pool.count("req-3") == 0


@pytest.mark.parametrize("over", [
    {"project": "other"}, {"thread_id": "T-9"}, {"executor": "ex-b"},
    {"tag": "executor/v2.0.0"}, {"payload": {"k": 1}},
])
async def test_same_id_other_content_is_mismatch_and_row_untouched(pool, over):
    await pool.create_id("req-1")
    before = pool.row("req-1")
    pool.clock.advance(seconds=1)
    r = await pool.create_id("req-1", **over)
    assert r.status_code == 409 and r.json() == {"error": "request_id_mismatch"}
    assert pool.row("req-1") == before


async def test_payload_key_order_is_not_a_mismatch(pool):
    await pool.create_id("req-1", payload={"a": 1, "b": 2})
    assert (await pool.create_id("req-1", payload={"b": 2, "a": 1})).status_code == 200


@pytest.mark.parametrize("bad", ["", "a b", "x" * 65, "a/b", "é"])
async def test_malformed_id_is_422_and_nothing_written(pool, bad):
    await pool.store.list_turn_requests()
    assert (await pool.create_id(bad)).status_code == 422
    assert pool.rows("SELECT * FROM turn_requests") == []
    with pytest.raises(ValueError):
        await pool.store.create_turn_request(**TARGET, tag="t", payload={},
                                             request_id=bad)


async def test_create_without_id_is_unchanged(pool):
    r = await pool.create()
    assert r.status_code == 201 and len(r.json()["id"]) == 32
    assert r.json()["created"] is True


# --- withdrawal ------------------------------------------------------------


async def test_withdrawal_of_unknown_id_leaves_a_tombstone(pool):
    r = await pool.withdrawal("req-1")
    assert r.status_code == 200, r.text
    body = r.json()
    assert body["outcome"] == "withdrawn"
    row = body["turn_request"]
    assert (row["state"], row["origin"], row["tag"], row["payload"]) == (
        "withdrawn", "withdraw", "", {})
    assert row["finished_at"] is not None


async def test_create_after_tombstone_returns_it_and_does_not_occupy(pool):
    await pool.withdrawal("req-1")
    before = pool.row("req-1")
    r = await pool.create_id("req-1", payload={"anything": True})
    assert r.status_code == 200
    assert r.json()["state"] == "withdrawn" and r.json()["created"] is False
    assert pool.row("req-1") == before
    # The thread is free: the tombstone never entered the occupancy index.
    assert (await pool.create_id("req-2")).status_code == 201


async def test_create_after_tombstone_for_another_target_is_mismatch(pool):
    await pool.withdrawal("req-1")
    r = await pool.create_id("req-1", thread_id="T-9")
    assert r.status_code == 409 and r.json() == {"error": "request_id_mismatch"}


async def _to(pool: IdemPool, state: str) -> None:
    await pool.create_id("req-1")
    if state in ("claimed", "done", "lost"):
        await pool.claim("req-1")
    if state == "done":
        await pool.complete("req-1")
    if state == "lost":
        await pool.lost("req-1")
    if state == "rejected":
        await pool.reject("req-1")
    if state == "withdrawn":
        await pool.withdraw("req-1")


@pytest.mark.parametrize("state,outcome,after", [
    ("queued", "withdrawn", "withdrawn"),
    ("withdrawn", "withdrawn", "withdrawn"),
    ("rejected", "withdrawn", "rejected"),
    ("claimed", "claimed", "claimed"),
    ("done", "completed", "done"),
    ("lost", "completed", "lost"),
])
async def test_withdrawal_outcome_per_state_and_repeats_write_nothing(
    pool, state, outcome, after
):
    await _to(pool, state)
    r = await pool.withdrawal("req-1")
    assert r.status_code == 200
    assert r.json()["outcome"] == outcome
    assert r.json()["turn_request"]["state"] == after
    settled = pool.row("req-1")
    pool.clock.advance(seconds=1)
    for _ in range(2):
        r = await pool.withdrawal("req-1")
        assert r.json()["outcome"] == outcome
    assert pool.row("req-1") == settled


async def test_withdrawal_outcome_follows_claimed_to_completed(pool):
    await _to(pool, "claimed")
    assert (await pool.withdrawal("req-1")).json()["outcome"] == "claimed"
    await pool.complete("req-1")
    assert (await pool.withdrawal("req-1")).json()["outcome"] == "completed"


@pytest.mark.parametrize("over", [
    {"project": "other"}, {"thread_id": "T-9"}, {"executor": "ex-b"},
])
@pytest.mark.parametrize("state", ["queued", "tombstone"])
async def test_withdrawal_for_another_target_is_mismatch_and_row_untouched(
    pool, over, state
):
    if state == "queued":
        await pool.create_id("req-1")
    else:
        await pool.withdrawal("req-1")
    before = pool.row("req-1")
    pool.clock.advance(seconds=1)
    r = await pool.withdrawal("req-1", **over)
    assert r.status_code == 409 and r.json() == {"error": "request_id_mismatch"}
    assert pool.row("req-1") == before


async def test_withdrawal_validates_id_and_body(pool):
    assert (await pool.withdrawal("a b")).status_code in (404, 422)
    assert (await pool.withdrawal("x" * 65)).status_code == 422
    r = await pool.client.put(f"{BASE}/turn-requests/req-1/withdrawal",
                              json={"project": "proj", "thread_id": "T-1"})
    assert r.status_code == 422


async def test_legacy_withdraw_is_unchanged(pool):
    assert (await pool.withdraw("nope")).json() == {"transitioned": False}
    assert pool.count("nope") == 0


# --- races, with a sync point ---------------------------------------------


class GatedStore(ExecutorPoolStore):
    """Once ``armed``, the next transaction stops right after ``BEGIN
    IMMEDIATE`` -- holding the write lock -- until ``release`` is set.
    ``contending`` is set by any other transaction just before it opens its
    connection and issues its own ``BEGIN IMMEDIATE`` while the holder is
    held; it cannot read or write until the holder has committed."""

    def __init__(self, *a: Any, **kw: Any) -> None:
        super().__init__(*a, **kw)
        self.entered = asyncio.Event()
        self.contending = asyncio.Event()
        self.release = asyncio.Event()
        self.armed = False

    @asynccontextmanager
    async def _tx(self):
        if self.entered.is_set() and not self.release.is_set():
            self.contending.set()
        async with super()._tx() as (conn, now):
            if self.armed:
                self.armed = False
                self.entered.set()
                await self.release.wait()
            yield conn, now


@pytest.fixture
async def gated(monkeypatch, tmp_path: Path):
    db = str(tmp_path / "pool.db")
    clock = Clock()
    store = GatedStore(db, clock=clock)
    async with await _client(monkeypatch, db, store) as client:
        yield IdemPool(client, store, clock, db)


async def _race(pool: IdemPool, first, second):
    pool.store.armed = True
    a = asyncio.create_task(first())
    await pool.store.entered.wait()        # first holds the write lock
    b = asyncio.create_task(second())
    await pool.store.contending.wait()     # second is about to BEGIN IMMEDIATE
    assert not b.done()                    # ...and has read nothing yet
    pool.store.release.set()
    return await a, await b


async def test_race_create_then_withdrawal(gated):
    rc, rw = await _race(gated, lambda: gated.create_id("req-1"),
                         lambda: gated.withdrawal("req-1"))
    assert rc.status_code == 201
    assert rw.json()["outcome"] == "withdrawn"
    assert rw.json()["turn_request"]["origin"] == "create"
    assert gated.rows("SELECT state, origin FROM turn_requests") == [
        ("withdrawn", "create")]


async def test_race_withdrawal_then_create(gated):
    rw, rc = await _race(gated, lambda: gated.withdrawal("req-1"),
                         lambda: gated.create_id("req-1"))
    assert rw.json()["outcome"] == "withdrawn"
    assert rc.status_code == 200 and rc.json()["state"] == "withdrawn"
    assert rc.json()["origin"] == "withdraw"
    assert gated.count("req-1") == 1


async def test_race_claim_then_withdrawal(gated):
    await gated.create_id("req-1")
    rc, rw = await _race(gated, lambda: gated.claim("req-1"),
                         lambda: gated.withdrawal("req-1"))
    assert rc.status_code == 200
    assert rw.json()["outcome"] == "claimed"
    assert gated.rows("SELECT state FROM turn_requests") == [("claimed",)]


async def test_race_withdrawal_then_claim(gated):
    await gated.create_id("req-1")
    rw, rc = await _race(gated, lambda: gated.withdrawal("req-1"),
                         lambda: gated.claim("req-1"))
    assert rw.json()["outcome"] == "withdrawn"
    assert rc.status_code == 409 and rc.json() == {"transitioned": False}
    assert gated.rows("SELECT state FROM turn_requests") == [("withdrawn",)]


class MissFirstRead(ExecutorPoolStore):
    """The first ``_find`` answers ``None`` although the row exists: the
    primary-key collision path behind it is then the one that judges."""

    miss = True

    async def _find(self, conn, request_id):
        if self.miss:
            self.miss = False
            return None
        return await super()._find(conn, request_id)


async def test_primary_key_collision_on_create_is_judged_as_replay(tmp_path):
    store = MissFirstRead(str(tmp_path / "p.db"))
    store.miss = False
    first = await store.create_turn_request(**TARGET, tag="t", payload={},
                                            request_id="req-1")
    store.miss = True
    again = await store.create_turn_request(**TARGET, tag="t", payload={},
                                            request_id="req-1")
    assert again["created"] is False and again["id"] == first["id"]
    store.miss = True
    with pytest.raises(PoolConflictError, match="request_id_mismatch"):
        await store.create_turn_request(**TARGET, tag="other", payload={},
                                        request_id="req-1")


async def test_primary_key_collision_on_create_after_tombstone(tmp_path):
    store = MissFirstRead(str(tmp_path / "p.db"))
    store.miss = False
    await store.withdraw_idempotent("req-1", **TARGET)
    store.miss = True
    got = await store.create_turn_request(**TARGET, tag="t", payload={"x": 1},
                                          request_id="req-1")
    assert got["state"] == "withdrawn" and got["created"] is False


async def test_primary_key_collision_on_tombstone_insert(tmp_path):
    store = MissFirstRead(str(tmp_path / "p.db"))
    store.miss = False
    await store.create_turn_request(**TARGET, tag="t", payload={}, request_id="req-1")
    store.miss = True
    got = await store.withdraw_idempotent("req-1", **TARGET)
    assert got["outcome"] == "withdrawn"
    assert got["turn_request"]["origin"] == "create"
    store.miss = True
    with pytest.raises(PoolConflictError, match="request_id_mismatch"):
        await store.withdraw_idempotent("req-1", **{**TARGET, "executor": "ex-b"})


# --- get / status / ack ----------------------------------------------------


async def test_get_one_row_with_status(pool):
    assert (await pool.get("nope")).status_code == 404
    await pool.create_id("req-1")
    assert (await pool.get("req-1")).json()["status"] == "pending"
    await pool.claim("req-1")
    assert (await pool.get("req-1")).json()["status"] == "claimed"
    await pool.complete("req-1")
    got = (await pool.get("req-1")).json()
    assert got["status"] == "completed" and got["result"] == {"ok": True}
    await pool.ack("req-1")
    assert (await pool.get("req-1")).json()["status"] == "acked"


@pytest.mark.parametrize("state", ["rejected", "withdrawn", "lost"])
async def test_other_states_keep_their_name_as_status(pool, state):
    await _to(pool, state)
    assert (await pool.get("req-1")).json()["status"] == state


async def test_ack_drops_the_result_keeps_the_row_and_repeats(pool):
    await _to(pool, "done")
    r = await pool.ack("req-1")
    assert r.status_code == 200
    assert r.json()["result"] is None and r.json()["status"] == "acked"
    assert r.json()["acked_at"] is not None
    settled = pool.row("req-1")
    pool.clock.advance(seconds=1)
    r2 = await pool.ack("req-1")
    assert r2.status_code == 200 and r2.json() == r.json()
    assert pool.row("req-1") == settled


@pytest.mark.parametrize("state", ["queued", "claimed", "rejected", "withdrawn", "lost"])
async def test_ack_of_a_request_not_done_is_409(pool, state):
    await _to(pool, state)
    before = pool.row("req-1")
    r = await pool.ack("req-1")
    assert r.status_code == 409 and r.json() == {"error": "not_completed"}
    assert pool.row("req-1") == before


async def test_ack_of_unknown_id_is_404(pool):
    assert (await pool.ack("nope")).status_code == 404


async def test_off_new_paths_are_404(monkeypatch, tmp_path):
    def _boom():
        raise AssertionError("store constructed with the pool off")

    monkeypatch.setattr(api_module, "_get_store", _boom)
    app = _app(monkeypatch, enabled=False, db=str(tmp_path / "off.db"))
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app),
                                 base_url="http://testserver") as client:
        for call in (client.get(f"{BASE}/turn-requests/x"),
                     client.put(f"{BASE}/turn-requests/x/withdrawal", json={}),
                     client.post(f"{BASE}/turn-requests/x/ack")):
            assert (await call).status_code == 404


# --- migration -------------------------------------------------------------

_OLD_TABLE = """
    CREATE TABLE turn_requests (
        id TEXT PRIMARY KEY, project TEXT NOT NULL, thread_id TEXT NOT NULL,
        executor TEXT NOT NULL, tag TEXT NOT NULL,
        payload TEXT NOT NULL DEFAULT '{}',
        state TEXT NOT NULL CHECK (state IN
            ('queued','claimed','done','rejected','withdrawn','lost')),
        reject_reason TEXT, result TEXT, created_at TEXT NOT NULL,
        claimed_at TEXT, heartbeat_at TEXT, instance_id TEXT, identity TEXT,
        finished_at TEXT
    )
"""


async def test_old_database_is_migrated_and_new_checks_hold(tmp_path):
    db = str(tmp_path / "old.db")
    with sqlite3.connect(db) as conn:
        conn.execute(_OLD_TABLE)
        conn.execute(
            "INSERT INTO turn_requests (id, project, thread_id, executor, tag,"
            " state, result, created_at, claimed_at, heartbeat_at, instance_id,"
            " identity, finished_at) VALUES ('old', 'proj', 'T-1', 'ex-a', 't',"
            " 'done', '{\"ok\": 1}', 'x', 'x', 'x', 'i', 'id', 'x')")
        conn.execute(
            "INSERT INTO turn_requests (id, project, thread_id, executor, tag,"
            " state, created_at) VALUES ('q', 'proj', 'T-2', 'ex-a', 't',"
            " 'queued', 'x')")
    store = ExecutorPoolStore(db)
    old = await store.get_turn_request("old")
    assert (old["origin"], old["acked_at"], old["status"]) == ("create", None, "completed")
    # A second store on the same file finds the columns and adds nothing.
    assert (await ExecutorPoolStore(db).get_turn_request("q"))["status"] == "pending"
    acked = await store.ack("old")
    assert acked["status"] == "acked" and acked["result"] is None
    with sqlite3.connect(db) as conn:
        with pytest.raises(sqlite3.IntegrityError, match="CHECK"):
            conn.execute("UPDATE turn_requests SET acked_at = 'x' WHERE id = 'q'")
        with pytest.raises(sqlite3.IntegrityError, match="CHECK"):
            conn.execute("UPDATE turn_requests SET origin = 'other' WHERE id = 'q'")


async def test_new_database_has_the_same_checks(pool):
    await pool.create_id("req-1")
    with sqlite3.connect(pool.db) as conn:
        with pytest.raises(sqlite3.IntegrityError, match="CHECK"):
            conn.execute("UPDATE turn_requests SET acked_at = 'x' WHERE id = 'req-1'")
        with pytest.raises(sqlite3.IntegrityError, match="CHECK"):
            conn.execute("UPDATE turn_requests SET origin = 'x' WHERE id = 'req-1'")
