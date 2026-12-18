"""``quota_samples`` storage: allowed columns, allowed values, idempotent inserts.

Thread T-quota-samples-codex-collector (msg-2950 "許可していない項目を保存しない",
"2 つの枠を同時に登録し、再収集しても重複しないこと").
"""

from __future__ import annotations

import dataclasses
import sqlite3
from datetime import UTC, datetime, timedelta, timezone
from pathlib import Path

import pytest

from magickit.core.quota_samples import (
    COLUMNS,
    QuotaSample,
    QuotaSampleRejectedError,
    QuotaSampleStore,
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
