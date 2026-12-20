"""Claim token on the executor pool (T-executor-pool-claim-token, ruling D).

A claim issues a token, answered once; heartbeat and complete must present
it; the store keeps only its hash, and no answer carries the hash or (other
than the claim's own top-level ``claim_token``) the token. 422s on the pool
router are redacted so a token sent in the wrong place is not echoed back.
Rows are compared by reading SQLite directly, as in ``test_executor_pool``.
"""

from __future__ import annotations

import hmac
import sqlite3
from pathlib import Path
from typing import Any

import httpx
import pytest

from magickit.executor_pool import store as store_module
from magickit.executor_pool.api import redact_validation_errors
from magickit.executor_pool.store import ExecutorPoolStore, hash_claim_token
from tests.unit.test_executor_pool import BASE, NO_TOKEN, Clock, Pool
from tests.unit.test_turn_request_idempotency import (
    _OLD_TABLE,
    IdemPool,
    _client,
)


@pytest.fixture
async def pool(monkeypatch, tmp_path: Path):
    db = str(tmp_path / "pool.db")
    clock = Clock()
    store = ExecutorPoolStore(db, clock=clock)
    async with await _client(monkeypatch, db, store) as client:
        yield IdemPool(client, store, clock, db)


async def _claimed(pool: Pool, thread: str = "T-1", executor: str = "ex-a") -> str:
    rid = await pool.queued(thread, executor)
    r = await pool.claim(rid, executor=executor)
    assert r.status_code == 200, r.text
    return rid


def _hash_in_db(pool: Pool, rid: str) -> str | None:
    return pool.rows("SELECT claim_token_hash FROM turn_requests WHERE id=?", rid)[0][0]


async def _post(pool: Pool, rid: str, op: str, body: dict[str, Any]) -> httpx.Response:
    return await pool.client.post(f"{BASE}/turn-requests/{rid}/{op}", json=body)


# --- issue ------------------------------------------------------------------


async def test_claim_answers_the_token_once_and_stores_only_its_hash(pool):
    rid = await pool.queued()
    r = await pool.claim(rid)
    body = r.json()
    token = body["claim_token"]
    assert isinstance(token, str) and len(token) >= 43  # 32 bytes, base64url
    assert set(body) == {"transitioned", "turn_request", "claim_token"}
    assert "claim_token" not in body["turn_request"]
    assert "claim_token_hash" not in body["turn_request"]
    assert _hash_in_db(pool, rid) == hash_claim_token(token)
    assert token not in str(pool.row(rid))


async def test_tokens_differ_per_claim(pool):
    a = await _claimed(pool, "T-a")
    b = await _claimed(pool, "T-b")
    assert pool.tokens[a] != pool.tokens[b]
    assert _hash_in_db(pool, a) != _hash_in_db(pool, b)


async def test_second_claim_issues_nothing_and_first_token_stays(pool):
    # No transition leads back to ``queued``, so a row is claimed once; a
    # repeat claim is 409, issues no token, and the first token still works.
    rid = await _claimed(pool)
    before = pool.row(rid)
    r = await pool.client.post(f"{BASE}/turn-requests/{rid}/claim", json={
        "executor": "ex-a", "instance_id": "inst-1", "identity": "Heisenberg",
        "claim_token_capable": True,
    })
    assert r.status_code == 409 and r.json() == {"transitioned": False}
    assert pool.row(rid) == before
    assert (await pool.heartbeat(rid)).status_code == 200


# --- check ------------------------------------------------------------------


@pytest.mark.parametrize("op", ["heartbeat", "complete"])
async def test_missing_or_wrong_token_is_refused_and_row_untouched(pool, op):
    rid = await _claimed(pool)
    before = pool.row(rid)
    pool.clock.advance(seconds=1)
    base = {"executor": "ex-a", "instance_id": "inst-1"}
    for body, status in (
        (base, 422),                                   # no token
        ({**base, "claim_token": ""}, 422),            # empty token
        ({**base, "claim_token": NO_TOKEN}, 409),      # wrong token
        ({**base, "claim_token": pool.tokens[rid] + "x"}, 409),
    ):
        r = await _post(pool, rid, op, body)
        assert r.status_code == status, (body, r.text)
        if status == 409:
            assert r.json() == {"transitioned": False}
    assert pool.row(rid) == before


async def test_correct_token_heartbeats_then_completes_with_completion_auth(pool):
    rid = await _claimed(pool)
    assert (await pool.heartbeat(rid)).status_code == 200
    r = await pool.complete(rid)
    assert r.status_code == 200
    tr = r.json()["turn_request"]
    assert tr["state"] == "done" and tr["completion_auth"] == "token"
    assert "claim_token_hash" not in tr
    assert _hash_in_db(pool, rid) is None


async def test_token_of_another_claim_is_refused(pool):
    a = await _claimed(pool, "T-a")
    b = await _claimed(pool, "T-b")
    before = (pool.row(a), pool.row(b))
    for op in (pool.heartbeat, pool.complete):
        r = await op(a, token=pool.tokens[b])
        assert r.status_code == 409 and r.json() == {"transitioned": False}
        r = await op(b, token=pool.tokens[a])
        assert r.status_code == 409 and r.json() == {"transitioned": False}
    assert (pool.row(a), pool.row(b)) == before


@pytest.mark.parametrize("end", ["done", "lost"])
async def test_old_token_on_a_terminal_row_is_refused(pool, end):
    rid = await _claimed(pool)
    if end == "done":
        assert (await pool.complete(rid)).status_code == 200
    else:
        assert (await pool.lost(rid)).status_code == 200
    assert _hash_in_db(pool, rid) is None
    before = pool.row(rid)
    for op in (pool.heartbeat, pool.complete):
        assert (await op(rid)).status_code == 409
    assert pool.row(rid) == before


async def test_row_claimed_before_tokens_is_refused_and_goes_lost(pool):
    await pool.store.list_turn_requests()  # create tables
    with sqlite3.connect(pool.db) as conn:
        conn.execute(
            "INSERT INTO turn_requests (id, project, thread_id, executor, tag,"
            " state, created_at, claimed_at, heartbeat_at, instance_id, identity)"
            " VALUES ('pre', 'proj', 'T-1', 'ex-a', 't', 'claimed', 'x', 'x',"
            " 'x', 'inst-1', 'id')")
    before = pool.row("pre")
    for op in (pool.heartbeat, pool.complete):
        r = await op("pre", token=NO_TOKEN)
        assert r.status_code == 409 and r.json() == {"transitioned": False}
    assert pool.row("pre") == before
    r = await pool.lost("pre")
    assert r.status_code == 200 and r.json()["turn_request"]["state"] == "lost"


# --- constant-time comparison ------------------------------------------------


async def test_compare_digest_is_called(pool, monkeypatch):
    real = hmac.compare_digest
    calls: list[tuple[Any, Any]] = []

    def spy(a: Any, b: Any) -> bool:
        calls.append((a, b))
        return real(a, b)

    monkeypatch.setattr(store_module.hmac, "compare_digest", spy)
    rid = await _claimed(pool)
    assert (await pool.heartbeat(rid)).status_code == 200
    stored = _hash_in_db(pool, rid)
    assert calls == [(stored, stored)]


@pytest.mark.parametrize("forced", [True, False])
async def test_outcome_follows_compare_digest(pool, monkeypatch, forced):
    """Checks that the store obeys the comparison's result, so a later
    switch to ``==`` (or ignoring the result) is caught. Forcing the result
    is a test device only; production always runs the real comparison."""
    rid = await _claimed(pool)
    monkeypatch.setattr(store_module.hmac, "compare_digest", lambda a, b: forced)
    token = NO_TOKEN if forced else pool.tokens[rid]
    r = await pool.complete(rid, token=token)
    assert r.status_code == (200 if forced else 409)


# --- nothing leaks ------------------------------------------------------------


async def test_no_response_carries_the_token_or_its_hash(pool):
    target = {"project": "proj", "thread_id": "T-1", "executor": "ex-a"}
    assert (await pool.create_id("req-1")).status_code == 201
    claim = await pool.claim("req-1")
    token = pool.tokens["req-1"]
    digest = hash_claim_token(token)
    assert claim.json()["claim_token"] == token
    claimed_answers = [
        claim.json()["turn_request"],
        (await pool.get("req-1")).json(),
        (await pool.client.get(f"{BASE}/turn-requests")).json(),
        (await pool.client.get(f"{BASE}/turn-requests?state=claimed")).json(),
        (await pool.create_id("req-1")).json(),
        (await pool.withdrawal("req-1")).json(),
        (await pool.heartbeat("req-1")).json(),
        (await pool.client.put(f"{BASE}/turn-requests/req-1/withdrawal",
                               json={**target, "executor": "ex-b"})).json(),
    ]
    done_answers = [
        (await pool.complete("req-1")).json(),
        (await pool.get("req-1")).json(),
        (await pool.ack("req-1")).json(),
        (await pool.client.get(f"{BASE}/turn-requests")).json(),
    ]
    for answer in claimed_answers + done_answers:
        text = str(answer)
        assert token not in text and digest not in text, text
        assert "claim_token_hash" not in text, text


# --- redacted 422 -------------------------------------------------------------


def _bodies(token: str) -> list[tuple[str, dict[str, Any]]]:
    good = {"executor": "ex-a", "instance_id": "inst-1", "claim_token": token}
    claim = {"executor": "ex-a", "instance_id": "inst-1", "identity": "H",
             "claim_token_capable": True}
    no_inst = {k: v for k, v in good.items() if k != "instance_id"}
    return [
        ("heartbeat", no_inst),                                   # missing field
        ("complete", no_inst),
        ("heartbeat", {**good, "unexpected": 1}),                 # unknown key
        ("complete", {**good, token: 1}),                         # token as key
        ("heartbeat", {"executor": "ex-a", "instance_id": "i", token: token}),
        ("claim", {**claim, token: True}),
        ("complete", {**good, "result": token}),                  # wrong type
        ("claim", {**claim, "claim_token_capable": token}),
        ("heartbeat", {**good, "executor": token + "!"}),         # pattern
        ("complete", {**good, "claim_token": [token]}),
    ]


async def test_422_never_echoes_the_token(pool):
    rid = await _claimed(pool)
    token = pool.tokens[rid]
    other = await pool.queued("T-2")
    before = pool.row(rid)
    for op, body in _bodies(token):
        target = other if op == "claim" else rid
        r = await _post(pool, target, op, body)
        assert r.status_code == 422, (op, body, r.text)
        assert token not in r.text, r.text
        for err in r.json()["detail"]:
            assert set(err) == {"type", "field"}, err
    r = await pool.complete(rid, inst="zombie")  # 409 with the right token
    assert r.status_code == 409 and token not in r.text
    assert pool.row(rid) == before


async def test_422_names_declared_fields_only(pool):
    rid = await _claimed(pool)
    r = await _post(pool, rid, "heartbeat",
                    {"executor": "ex-a", "claim_token": "t"})
    assert r.json() == {"detail": [{"type": "missing", "field": "instance_id"}]}
    r = await _post(pool, rid, "heartbeat", {"executor": "ex-a", "instance_id": "i",
                                             "claim_token": "t", "secret-key": 1})
    assert r.json() == {"detail": [{"type": "extra_forbidden", "field": None}]}
    # A nested declared name is kept; a dict key from the input is not.
    r = await pool.report(clones={"proj": {"clone_dirty": "yes"}})
    assert r.json() == {"detail": [{"type": "bool_type", "field": "clone_dirty"}]}
    r = await pool.report(clones={"my-secret-project": {"clone_dirty": False, "x": 1}})
    assert r.json() == {"detail": [{"type": "extra_forbidden", "field": None}]}
    assert "my-secret-project" not in r.text
    r = await pool.client.get(f"{BASE}/turn-requests?limit=0")
    assert r.json() == {"detail": [{"type": "greater_than_equal", "field": "limit"}]}


@pytest.mark.parametrize(
    "key", ["query", "body", "path", "header", "cookie", "request_id", "executor-x"])
async def test_unknown_key_named_like_a_declared_name_is_not_echoed(pool, key):
    """An unknown key spelt like a ``loc`` source or the route's own path
    parameter (``request_id``) is still the request's own key: field is null."""
    rid = await _claimed(pool)
    token = pool.tokens[rid]
    before = pool.row(rid)
    r = await _post(pool, rid, "heartbeat", {"executor": "ex-a", "instance_id": "i",
                                             "claim_token": token, key: 1})
    assert r.status_code == 422, r.text
    assert r.json() == {"detail": [{"type": "extra_forbidden", "field": None}]}
    assert pool.row(rid) == before


def test_redaction_nulls_extra_forbidden_even_for_a_declared_name():
    declared = frozenset({"body", "query", "a"})
    errors = [
        {"type": "extra_forbidden", "loc": ("body", "query"), "input": 1},
        {"type": "extra_forbidden", "loc": ("body", "a"), "input": 1},
        {"type": "missing", "loc": ("body", "a")},
    ]
    assert redact_validation_errors(errors, declared) == [
        {"type": "extra_forbidden", "field": None},
        {"type": "extra_forbidden", "field": None},
        {"type": "missing", "field": "a"},
    ]


def test_redaction_is_pure_and_keeps_type_and_declared_field_only():
    declared = frozenset({"body", "a"})
    errors = [
        {"type": "missing", "loc": ("body", "a"), "msg": "m", "input": {"s": 1}},
        {"type": "extra_forbidden", "loc": ("body", "s3cret"), "input": "s3cret",
         "ctx": {"x": 1}, "url": "u"},
        {"type": "int_type", "loc": ("body", "a", 0), "input": "v"},
        {"type": "json_invalid", "loc": ()},
    ]
    assert redact_validation_errors(errors, declared) == [
        {"type": "missing", "field": "a"},
        {"type": "extra_forbidden", "field": None},
        {"type": "int_type", "field": None},
        {"type": "json_invalid", "field": None},
    ]


# --- capability declaration ---------------------------------------------------

_MISSING = object()


@pytest.mark.parametrize("value", [_MISSING, False, None, 1, 1.0, "true"],
                         ids=["missing", "false", "null", "1", "1.0", "str-true"])
async def test_claim_without_capability_is_422_and_row_stays_queued(pool, value):
    rid = await pool.queued()
    before = pool.row(rid)
    body: dict[str, Any] = {"executor": "ex-a", "instance_id": "inst-1",
                            "identity": "Heisenberg"}
    if value is not _MISSING:
        body["claim_token_capable"] = value
    r = await _post(pool, rid, "claim", body)
    assert r.status_code == 422, r.text
    assert "claim_token" not in r.json()
    assert pool.row(rid) == before
    assert pool.rows("SELECT state FROM turn_requests WHERE id=?", rid) == [("queued",)]


async def test_claim_with_json_true_is_200_with_a_token(pool):
    rid = await pool.queued()
    r = await _post(pool, rid, "claim", {"executor": "ex-a", "instance_id": "i",
                                         "identity": "H", "claim_token_capable": True})
    assert r.status_code == 200 and r.json()["claim_token"]


# --- migration ----------------------------------------------------------------


async def test_old_done_stays_unauthenticated_and_old_claimed_is_refused(
    monkeypatch, tmp_path
):
    db = str(tmp_path / "old.db")
    with sqlite3.connect(db) as conn:
        conn.execute(_OLD_TABLE)
        conn.execute(
            "INSERT INTO turn_requests (id, project, thread_id, executor, tag,"
            " state, result, created_at, claimed_at, heartbeat_at, instance_id,"
            " identity, finished_at) VALUES ('old-done', 'proj', 'T-1', 'ex-a',"
            " 't', 'done', '{}', 'x', 'x', 'x', 'inst-1', 'id', 'x')")
        conn.execute(
            "INSERT INTO turn_requests (id, project, thread_id, executor, tag,"
            " state, created_at, claimed_at, heartbeat_at, instance_id, identity)"
            " VALUES ('old-claimed', 'proj', 'T-2', 'ex-a', 't', 'claimed', 'x',"
            " 'x', 'x', 'inst-1', 'id')")
    store = ExecutorPoolStore(db, clock=Clock())
    assert (await store.get_turn_request("old-done"))["completion_auth"] is None
    async with await _client(monkeypatch, db, store) as client:
        p = IdemPool(client, store, Clock(), db)
        got = (await p.get("old-done")).json()
        assert got["completion_auth"] is None and got["status"] == "completed"
        assert "claim_token_hash" not in got
        before = p.row("old-claimed")
        for op in (p.heartbeat, p.complete):
            assert (await op("old-claimed", token=NO_TOKEN)).status_code == 409
        assert p.row("old-claimed") == before
        assert (await p.lost("old-claimed")).json()["turn_request"]["state"] == "lost"
        acked = (await p.ack("old-done")).json()
        assert acked["completion_auth"] is None
    with sqlite3.connect(db) as conn:
        for sql in (
            "UPDATE turn_requests SET completion_auth = 'token' WHERE id = 'old-claimed'",
            "UPDATE turn_requests SET completion_auth = 'other' WHERE id = 'old-done'",
            f"UPDATE turn_requests SET claim_token_hash = '{'a' * 64}'"
            " WHERE id = 'old-done'",
        ):
            with pytest.raises(sqlite3.IntegrityError, match="CHECK"):
                conn.execute(sql)


async def test_new_database_checks_the_token_columns(pool):
    rid = await _claimed(pool)
    q = await pool.queued("T-2")
    with sqlite3.connect(pool.db) as conn:
        for sql, arg in (
            ("UPDATE turn_requests SET claim_token_hash = 'short' WHERE id = ?", rid),
            (f"UPDATE turn_requests SET claim_token_hash = '{'a' * 64}' WHERE id = ?", q),
            ("UPDATE turn_requests SET completion_auth = 'token' WHERE id = ?", rid),
        ):
            with pytest.raises(sqlite3.IntegrityError, match="CHECK"):
                conn.execute(sql, (arg,))


def _squash(sql: str) -> str:
    return " ".join(sql.split())


def _table_sql(db: str) -> str:
    with sqlite3.connect(db) as conn:
        return conn.execute(
            "SELECT sql FROM sqlite_master WHERE type='table' AND name='turn_requests'"
        ).fetchone()[0]


async def test_fresh_and_migrated_tables_declare_the_same_added_columns(tmp_path):
    """Both installation paths take the added columns' text from
    ``_ADDED_COLUMNS``; SQLite keeps an ``ADD COLUMN`` definition verbatim in
    the table's stored SQL, so each definition must appear in both."""
    fresh, old = str(tmp_path / "fresh.db"), str(tmp_path / "old.db")
    with sqlite3.connect(old) as conn:
        conn.execute(_OLD_TABLE)
    for db in (fresh, old):
        await ExecutorPoolStore(db, clock=Clock()).get_turn_request("none")
    # Whitespace is collapsed on both sides so a reflowed definition does not
    # fail this structural check; constraint behaviour itself is pinned by
    # the CHECK tests above (test_new_database_checks_the_token_columns and
    # the old-database migration test), which stay the primary evidence.
    fresh_sql, old_sql = _squash(_table_sql(fresh)), _squash(_table_sql(old))
    for _, ddl in store_module._ADDED_COLUMNS:
        assert _squash(ddl) in fresh_sql, ddl
        assert _squash(ddl) in old_sql, ddl
