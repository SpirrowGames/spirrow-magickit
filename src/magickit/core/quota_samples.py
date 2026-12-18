"""``quota_samples``: the observed remaining-quota time series (stage 1).

Thread: spirrow-magickit/T-quota-samples-codex-collector (msg-2950), child of
spirrow-mindwire/T-quota-aware-backend-swap-claude-codex. The design is the
parent's msg-12338 / msg-12340 / msg-12342 / msg-12345 / msg-12347 /
msg-12512 and this thread's msg-2950.

**What it holds**: one row per (quota target, window, source event). The
columns are fixed by msg-2950 (with Bohr's correction in msg-12673):
``quota_target`` / ``window`` / ``used_percent`` / ``resets_at`` /
``observed_at`` / ``collected_at`` / ``received_at`` / ``source`` / ``host`` /
``result_code``, plus ``event_hash`` for the unique key
``(quota_target, window, event_hash)`` (msg-12340 Obj-2-1).

**Only allowed items are stored** (msg-12338 Obj-1-7): numbers, UTC times,
logical names, enum reason codes. There is no free-text column, and
:func:`validate_sample` refuses a value that is not one of those shapes, so an
exception string, a raw log line or a path cannot reach the table through this
module. Pinned by ``tests/unit/test_quota_samples.py::
test_table_has_exactly_the_allowed_columns`` and ``::
test_validate_refuses_values_outside_the_allowed_shapes``.

**Writer**: only the in-process Codex collector
(:mod:`magickit.core.quota_codex_collector`) calls :meth:`QuotaSampleStore.
insert_samples`. There is no HTTP route and no MCP tool for it (msg-12347
Obj-5-2); the outside entry points wait on check 5.

Same SQLite file as the other stores (``settings.db_path``).
"""

from __future__ import annotations

import json
import math
import re
from collections.abc import Callable, Iterable
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import aiosqlite

from magickit.utils.logging import get_logger

logger = get_logger(__name__)

#: The two windows stage 1 records (msg-12345 §2: ``five_hour`` / ``seven_day``
#: only; Codex primary = 5h, secondary = 7d per msg-12336 §1.1). The single
#: definition: the daily report iterates :data:`WINDOW_ORDER`, the validator
#: checks :data:`WINDOWS`.
WINDOW_ORDER: tuple[str, ...] = ("5h", "7d")
WINDOWS: frozenset[str] = frozenset(WINDOW_ORDER)

#: Where a sample came from (msg-12336 §1.2).
SOURCES: frozenset[str] = frozenset({"codex_rollout", "sdk_event", "statusline"})

#: Reason codes (msg-12338 Obj-1-7 / Obj-1-17). ``ok`` is the only code the
#: daily report counts.
RESULT_CODES: frozenset[str] = frozenset(
    {"ok", "no_field", "json_invalid", "schema_mismatch", "file_unreadable", "timeout"}
)

#: A quota target label: a lowercase letter first, then lowercase letters,
#: digits and ``-``. No ``.``, ``:``, ``/`` or ``@``, so a DNS name, an IP
#: address, a path or an account address cannot be one. Pinned by
#: ``tests/unit/test_quota_samples.py::test_labels_refuse_identifiers``.
_LABEL = re.compile(r"^[a-z][a-z0-9-]{0,31}$")

#: The approved ``host`` labels (stage 1 collects on the services host only,
#: msg-2950 "広げないもの"). An explicit set, not a pattern: a short real host
#: name would fit any pattern a label fits, so only listed labels are accepted.
APPROVED_HOSTS: frozenset[str] = frozenset({"services"})


def is_quota_target_label(value: object) -> bool:
    """Whether ``value`` is an acceptable ``quota_target`` label."""
    return isinstance(value, str) and _LABEL.fullmatch(value) is not None


def is_approved_host(value: object) -> bool:
    """Whether ``value`` is one of :data:`APPROVED_HOSTS`."""
    return isinstance(value, str) and value in APPROVED_HOSTS
_EVENT_HASH = re.compile(r"^[0-9a-f]{64}$")

#: The table's columns, in order. The single source for the CREATE statement
#: and for the allowed-columns test.
COLUMNS: tuple[str, ...] = (
    "quota_target",
    "window",
    "event_hash",
    "used_percent",
    "resets_at",
    "observed_at",
    "collected_at",
    "received_at",
    "source",
    "host",
    "result_code",
)


class QuotaSampleRejectedError(ValueError):
    """A sample carried a value outside the allowed shapes. Nothing is written."""


def _iso_z(value: datetime) -> str:
    """UTC ISO-8601 to the second (msg-12338 Obj-1-2)."""
    return value.astimezone(UTC).replace(microsecond=0).isoformat().replace("+00:00", "Z")


def _iso_us(value: datetime) -> str:
    """UTC ISO-8601 to the microsecond: lease expiries only, never a sample column."""
    return value.astimezone(UTC).isoformat().replace("+00:00", "Z")


def parse_iso_z(value: str | None) -> datetime | None:
    """Read back a stored time. ``None`` stays ``None``."""
    if value is None:
        return None
    return datetime.fromisoformat(value.replace("Z", "+00:00")).astimezone(UTC)


@dataclass(frozen=True)
class QuotaSample:
    """One observation. Every field is one of the allowed shapes."""

    quota_target: str
    window: str
    event_hash: str
    used_percent: float | None
    resets_at: datetime | None
    observed_at: datetime | None
    collected_at: datetime
    received_at: datetime | None
    source: str
    host: str
    result_code: str


def _is_utc_time(value: object) -> bool:
    return (
        isinstance(value, datetime)
        and value.tzinfo is not None
        and value.utcoffset() == timedelta(0)
    )


def validate_sample(sample: QuotaSample) -> None:
    """Refuse anything that is not a number, a UTC time, a logical name or an enum.

    Raises:
        QuotaSampleRejectedError: naming the field, never echoing its value (the
            value is exactly what must not travel).
    """
    if not is_quota_target_label(sample.quota_target):
        raise QuotaSampleRejectedError("quota_target is not a logical name")
    if not is_approved_host(sample.host):
        raise QuotaSampleRejectedError("host is not an approved logical name")
    if sample.window not in WINDOWS:
        raise QuotaSampleRejectedError("window is not an allowed window")
    if sample.source not in SOURCES:
        raise QuotaSampleRejectedError("source is not an allowed source")
    if sample.result_code not in RESULT_CODES:
        raise QuotaSampleRejectedError("result_code is not an allowed code")
    if not isinstance(sample.event_hash, str) or not _EVENT_HASH.fullmatch(sample.event_hash):
        raise QuotaSampleRejectedError("event_hash is not a sha256 hex digest")
    pct = sample.used_percent
    if pct is not None:
        if isinstance(pct, bool) or not isinstance(pct, (int, float)):
            raise QuotaSampleRejectedError("used_percent is not a number")
        if not math.isfinite(float(pct)):
            raise QuotaSampleRejectedError("used_percent is not finite")
        if not 0.0 <= float(pct) <= 100.0:
            raise QuotaSampleRejectedError("used_percent is outside 0..100")
    if not _is_utc_time(sample.collected_at):
        raise QuotaSampleRejectedError("collected_at is not a UTC time")
    for name in ("resets_at", "observed_at", "received_at"):
        value = getattr(sample, name)
        if value is not None and not _is_utc_time(value):
            raise QuotaSampleRejectedError(f"{name} is not a UTC time")
    if sample.result_code == "ok" and pct is None:
        raise QuotaSampleRejectedError("an ok sample carries used_percent")


class QuotaSampleStore:
    """SQLite storage for ``quota_samples``, the collector lock and daily reports.

    One connection per call, like :class:`magickit.core.stop_ledger.StopLedgerStore`.
    """

    def __init__(self, db_path: str, *, clock: Callable[[], datetime] | None = None) -> None:
        self.db_path = db_path
        self._clock = clock or (lambda: datetime.now(UTC))
        Path(self.db_path).parent.mkdir(parents=True, exist_ok=True)

    def _connect(self) -> aiosqlite.Connection:
        return aiosqlite.connect(self.db_path, isolation_level=None)

    async def _create_tables(self, conn: aiosqlite.Connection) -> None:
        await conn.execute(
            """
            CREATE TABLE IF NOT EXISTS quota_samples (
                quota_target TEXT NOT NULL,
                window       TEXT NOT NULL,
                event_hash   TEXT NOT NULL,
                used_percent REAL,
                resets_at    TEXT,
                observed_at  TEXT,
                collected_at TEXT NOT NULL,
                received_at  TEXT,
                source       TEXT NOT NULL,
                host         TEXT NOT NULL,
                result_code  TEXT NOT NULL,
                UNIQUE (quota_target, window, event_hash)
            )
            """
        )
        # The report's only read filters and orders by observed_at alone.
        await conn.execute(
            "CREATE INDEX IF NOT EXISTS quota_samples_by_observed_at "
            "ON quota_samples (observed_at)"
        )
        # The collector's lease. A lease, not a held connection, so a crashed
        # process does not keep the lock forever.
        await conn.execute(
            """
            CREATE TABLE IF NOT EXISTS quota_collector_lock (
                name       TEXT PRIMARY KEY,
                holder     TEXT NOT NULL,
                expires_at TEXT NOT NULL
            )
            """
        )
        await conn.execute(
            """
            CREATE TABLE IF NOT EXISTS quota_daily_reports (
                report_date  TEXT PRIMARY KEY,
                generated_at TEXT NOT NULL,
                body_json    TEXT NOT NULL
            )
            """
        )

    async def insert_samples(self, samples: Iterable[QuotaSample]) -> int:
        """Insert samples in one transaction; a re-collected event is ignored.

        Every sample is validated before anything is written, so one bad sample
        writes nothing.

        Returns:
            The number of rows actually inserted (duplicates are not counted).
        """
        batch = list(samples)
        for sample in batch:
            validate_sample(sample)
        inserted = 0
        async with self._connect() as conn:
            await self._create_tables(conn)
            await conn.execute("BEGIN IMMEDIATE")
            try:
                for s in batch:
                    cursor = await conn.execute(
                        f"INSERT OR IGNORE INTO quota_samples ({', '.join(COLUMNS)}) "
                        f"VALUES ({', '.join('?' for _ in COLUMNS)})",
                        (
                            s.quota_target,
                            s.window,
                            s.event_hash,
                            None if s.used_percent is None else float(s.used_percent),
                            None if s.resets_at is None else _iso_z(s.resets_at),
                            None if s.observed_at is None else _iso_z(s.observed_at),
                            _iso_z(s.collected_at),
                            None if s.received_at is None else _iso_z(s.received_at),
                            s.source,
                            s.host,
                            s.result_code,
                        ),
                    )
                    inserted += cursor.rowcount if cursor.rowcount > 0 else 0
                await conn.execute("COMMIT")
            except BaseException:
                await conn.execute("ROLLBACK")
                raise
        return inserted

    async def fetch_samples(
        self, *, observed_from: datetime, observed_to: datetime
    ) -> list[dict[str, Any]]:
        """Rows whose ``observed_at`` is in ``[observed_from, observed_to]``.

        Rows with ``observed_at`` null (C1, msg-12347 Obj-5-3) are never
        returned: they are outside the formal count by design.
        """
        async with self._connect() as conn:
            conn.row_factory = aiosqlite.Row
            await self._create_tables(conn)
            cursor = await conn.execute(
                f"SELECT {', '.join(COLUMNS)} FROM quota_samples "
                "WHERE observed_at IS NOT NULL AND observed_at >= ? AND observed_at <= ? "
                "ORDER BY observed_at",
                (_iso_z(observed_from), _iso_z(observed_to)),
            )
            rows = await cursor.fetchall()
        return [dict(row) for row in rows]

    async def count_samples(self) -> int:
        """Total rows (tests and the run log use it)."""
        async with self._connect() as conn:
            await self._create_tables(conn)
            cursor = await conn.execute("SELECT COUNT(*) FROM quota_samples")
            row = await cursor.fetchone()
        return int(row[0]) if row else 0

    async def try_acquire_lock(self, name: str, holder: str, *, lease: timedelta) -> bool:
        """Take the named lease if it is free or expired. ``False`` = someone holds it.

        The clock is read after ``BEGIN IMMEDIATE`` has the write lock, so time
        spent waiting for SQLite does not eat the lease, and the expiry is kept
        to the microsecond. Pinned by ``tests/unit/test_quota_samples.py::
        test_lock_expiry_counts_from_after_the_write_lock_wait``.
        """
        async with self._connect() as conn:
            await self._create_tables(conn)
            await conn.execute("BEGIN IMMEDIATE")
            try:
                now = self._clock()
                cursor = await conn.execute(
                    "SELECT expires_at FROM quota_collector_lock WHERE name = ?", (name,)
                )
                row = await cursor.fetchone()
                if row is not None and parse_iso_z(row[0]) > now:  # type: ignore[operator]
                    await conn.execute("ROLLBACK")
                    return False
                await conn.execute(
                    "INSERT OR REPLACE INTO quota_collector_lock (name, holder, expires_at) "
                    "VALUES (?, ?, ?)",
                    (name, holder, _iso_us(now + lease)),
                )
                await conn.execute("COMMIT")
            except BaseException:
                await conn.execute("ROLLBACK")
                raise
        return True

    async def renew_lock(self, name: str, holder: str, *, lease: timedelta) -> bool:
        """Push the lease's expiry to ``now + lease`` if ``holder`` still holds it."""
        async with self._connect() as conn:
            await self._create_tables(conn)
            await conn.execute("BEGIN IMMEDIATE")
            try:
                now = self._clock()
                cursor = await conn.execute(
                    "UPDATE quota_collector_lock SET expires_at = ? "
                    "WHERE name = ? AND holder = ?",
                    (_iso_us(now + lease), name, holder),
                )
                await conn.execute("COMMIT")
            except BaseException:
                await conn.execute("ROLLBACK")
                raise
        return cursor.rowcount > 0

    async def lock_expiry(self, name: str) -> datetime | None:
        """The named lease's expiry, or ``None`` when nobody holds it (tests use it)."""
        async with self._connect() as conn:
            await self._create_tables(conn)
            cursor = await conn.execute(
                "SELECT expires_at FROM quota_collector_lock WHERE name = ?", (name,)
            )
            row = await cursor.fetchone()
        return None if row is None else parse_iso_z(row[0])

    async def release_lock(self, name: str, holder: str) -> None:
        """Release the lease if ``holder`` still holds it."""
        async with self._connect() as conn:
            await self._create_tables(conn)
            await conn.execute(
                "DELETE FROM quota_collector_lock WHERE name = ? AND holder = ?",
                (name, holder),
            )

    async def has_report(self, report_date: str) -> bool:
        """Whether the daily report for ``report_date`` (``YYYY-MM-DD``) exists."""
        async with self._connect() as conn:
            await self._create_tables(conn)
            cursor = await conn.execute(
                "SELECT 1 FROM quota_daily_reports WHERE report_date = ?", (report_date,)
            )
            return await cursor.fetchone() is not None

    async def save_report(self, report_date: str, body: dict[str, Any]) -> bool:
        """Store a daily report once. Returns ``False`` if it already existed."""
        async with self._connect() as conn:
            await self._create_tables(conn)
            cursor = await conn.execute(
                "INSERT OR IGNORE INTO quota_daily_reports (report_date, generated_at, body_json) "
                "VALUES (?, ?, ?)",
                (report_date, _iso_z(self._clock()), json.dumps(body, sort_keys=True)),
            )
            return cursor.rowcount > 0

    async def read_report(self, report_date: str) -> dict[str, Any] | None:
        """The stored report body, or ``None``."""
        async with self._connect() as conn:
            await self._create_tables(conn)
            cursor = await conn.execute(
                "SELECT body_json FROM quota_daily_reports WHERE report_date = ?",
                (report_date,),
            )
            row = await cursor.fetchone()
        return None if row is None else json.loads(row[0])


__all__ = [
    "APPROVED_HOSTS",
    "COLUMNS",
    "QuotaSample",
    "QuotaSampleRejectedError",
    "QuotaSampleStore",
    "RESULT_CODES",
    "SOURCES",
    "WINDOWS",
    "WINDOW_ORDER",
    "is_approved_host",
    "is_quota_target_label",
    "parse_iso_z",
    "validate_sample",
]
