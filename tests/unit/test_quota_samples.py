"""``quota_samples`` storage: allowed columns, allowed values, idempotent inserts.

Thread T-quota-samples-codex-collector (msg-2950 "許可していない項目を保存しない",
"2 つの枠を同時に登録し、再収集しても重複しないこと").
"""

from __future__ import annotations

import asyncio
import dataclasses
import sqlite3
import threading
import time
from datetime import UTC, datetime, timedelta, timezone
from pathlib import Path

import pytest

from magickit.core.quota_samples import (
    APPROVED_HOSTS,
    COLUMNS,
    QuotaSample,
    QuotaSampleRejectedError,
    QuotaSampleStore,
    is_approved_host,
    is_quota_target_label,
    validate_sample,
)

T0 = datetime(2026, 12, 17, 12, 0, tzinfo=UTC)
HASH = "a" * 64


def _sample(**overrides: object) -> QuotaSample:
    base = QuotaSample(
        quota_target="codex-pro-main",
        window="5h",
        event_hash=HASH,
        used_percent=42.0,
        resets_at=T0 + timedelta(hours=3),
        observed_at=T0,
        collected_at=T0 + timedelta(minutes=1),
        received_at=None,
        source="codex_rollout",
        host="services",
        result_code="ok",
    )
    return dataclasses.replace(base, **overrides)  # type: ignore[arg-type]


async def test_table_has_exactly_the_allowed_columns(tmp_path: Path) -> None:
    db = tmp_path / "m.db"
    store = QuotaSampleStore(str(db))
    await store.insert_samples([_sample()])
    with sqlite3.connect(db) as conn:
        cols = [row[1] for row in conn.execute("PRAGMA table_info(quota_samples)")]
    assert tuple(cols) == COLUMNS
    assert set(cols) == {
        "quota_target", "window", "event_hash", "used_percent", "resets_at",
        "observed_at", "collected_at", "received_at", "source", "host", "result_code",
    }


@pytest.mark.parametrize(
    "overrides",
    [
        {"quota_target": "Codex Pro <someone@example.com>"},
        {"host": "/home/user/.codex"},
        {"host": "Sg-Server"},
        {"window": "seven_day_opus"},
        {"source": "auth_json"},
        {"result_code": "Traceback (most recent call last)"},
        {"event_hash": "not-a-hash"},
        {"used_percent": "42"},
        {"used_percent": True},
        {"used_percent": 100.5},
        {"used_percent": -1.0},
        {"observed_at": datetime(2026, 12, 17, 12, 0)},  # naive
        {"collected_at": datetime(2026, 12, 17, 21, 0, tzinfo=timezone(timedelta(hours=9)))},
        {"used_percent": None},  # ok without a value
        {"used_percent": float("nan")},
        {"host": "production.internal.example"},
        {"host": "192.168.1.10"},
        {"quota_target": "192.168.1.10"},
        {"quota_target": "codex.pro.main"},
    ],
)
async def test_validate_refuses_values_outside_the_allowed_shapes(
    tmp_path: Path, overrides: dict[str, object]
) -> None:
    bad = _sample(**overrides)
    with pytest.raises(QuotaSampleRejectedError) as info:
        validate_sample(bad)
    # The refusal names the field, never echoes the value.
    for value in overrides.values():
        if isinstance(value, str) and len(value) > 3:
            assert value not in str(info.value)
    store = QuotaSampleStore(str(tmp_path / "m.db"))
    with pytest.raises(QuotaSampleRejectedError):
        await store.insert_samples([_sample(event_hash="b" * 64), bad])
    assert await store.count_samples() == 0  # one bad sample writes nothing


async def test_two_windows_from_one_event_both_register_and_recollect_once(
    tmp_path: Path,
) -> None:
    store = QuotaSampleStore(str(tmp_path / "m.db"))
    pair = [_sample(window="5h"), _sample(window="7d", used_percent=10.0)]
    assert await store.insert_samples(pair) == 2
    assert await store.insert_samples(pair) == 0
    assert await store.count_samples() == 2


async def test_c1_rows_with_null_observed_at_are_never_fetched(tmp_path: Path) -> None:
    store = QuotaSampleStore(str(tmp_path / "m.db"))
    await store.insert_samples(
        [
            _sample(),
            _sample(
                event_hash="c" * 64,
                observed_at=None,
                received_at=T0,
                source="sdk_event",
                result_code="schema_mismatch",
                used_percent=None,
                quota_target="claude-max-main",
            ),
        ]
    )
    rows = await store.fetch_samples(
        observed_from=T0 - timedelta(days=1), observed_to=T0 + timedelta(days=1)
    )
    assert [r["quota_target"] for r in rows] == ["codex-pro-main"]


async def test_lock_is_exclusive_until_released_or_expired(tmp_path: Path) -> None:
    now = [T0]
    store = QuotaSampleStore(str(tmp_path / "m.db"), clock=lambda: now[0])
    lease = timedelta(minutes=10)
    assert await store.try_acquire_lock("x", "a", lease=lease)
    assert not await store.try_acquire_lock("x", "b", lease=lease)
    await store.release_lock("x", "b")  # not the holder: no effect
    assert not await store.try_acquire_lock("x", "b", lease=lease)
    await store.release_lock("x", "a")
    assert await store.try_acquire_lock("x", "b", lease=lease)
    now[0] = T0 + timedelta(minutes=11)  # b crashed; the lease expired
    assert await store.try_acquire_lock("x", "c", lease=lease)


@pytest.mark.parametrize(
    "value",
    [
        "production.internal.example", "192.168.1.10", "fe80::1", "someone@example.com",
        "/home/user/.codex", "Codex-Pro", "1abc", "", "x" * 40, None, 7,
    ],
)
def test_labels_refuse_identifiers(value: object) -> None:
    assert not is_quota_target_label(value)
    assert not is_approved_host(value)


def test_labels_accept_the_stage1_names() -> None:
    assert is_quota_target_label("codex-pro-main")
    assert is_quota_target_label("claude-max-main")
    assert APPROVED_HOSTS == frozenset({"services"})
    assert is_approved_host("services") and not is_approved_host("sg-server")


async def test_lock_expiry_counts_from_after_the_write_lock_wait(tmp_path: Path) -> None:
    """A lease is timed from when SQLite granted the write lock, not from before the wait."""
    db = tmp_path / "m.db"
    store = QuotaSampleStore(str(db))
    await store.count_samples()  # create the tables
    blocker = sqlite3.connect(db, isolation_level=None, check_same_thread=False)
    blocker.execute("BEGIN IMMEDIATE")
    released_at: list[datetime] = []

    def _release_later() -> None:
        time.sleep(1.0)
        released_at.append(datetime.now(UTC))
        blocker.execute("COMMIT")

    thread = threading.Thread(target=_release_later)
    thread.start()
    try:
        assert await store.try_acquire_lock("x", "a", lease=timedelta(milliseconds=500))
    finally:
        thread.join()
        blocker.close()
    expiry = await store.lock_expiry("x")
    assert expiry is not None
    # Timed from before the wait, it would already be ~0.5 s in the past here.
    assert expiry > released_at[0]


async def test_renew_extends_only_the_holders_lease(tmp_path: Path) -> None:
    now = [T0]
    store = QuotaSampleStore(str(tmp_path / "m.db"), clock=lambda: now[0])
    lease = timedelta(minutes=10)
    assert await store.try_acquire_lock("x", "a", lease=lease)
    now[0] = T0 + timedelta(minutes=8)
    assert not await store.renew_lock("x", "b", lease=lease)
    assert await store.renew_lock("x", "a", lease=lease)
    now[0] = T0 + timedelta(minutes=15)  # past the first expiry, inside the renewed one
    assert not await store.try_acquire_lock("x", "b", lease=lease)
    assert await store.lock_expiry("x") == T0 + timedelta(minutes=18)
    await asyncio.sleep(0)


async def test_samples_are_indexed_by_observed_at(tmp_path: Path) -> None:
    db = tmp_path / "m.db"
    await QuotaSampleStore(str(db)).count_samples()
    with sqlite3.connect(db) as conn:
        plan = " ".join(
            str(r[-1]) for r in conn.execute(
                "EXPLAIN QUERY PLAN SELECT * FROM quota_samples WHERE observed_at IS NOT NULL "
                "AND observed_at >= 'a' AND observed_at <= 'b' ORDER BY observed_at"
            )
        )
    assert "quota_samples_by_observed_at" in plan
