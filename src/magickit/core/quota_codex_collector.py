"""Codex rollout collector: the latest rate-limit value per window into ``quota_samples``.

Thread: spirrow-magickit/T-quota-samples-codex-collector (msg-2950). Design:
spirrow-mindwire msg-12338 Obj-1-3, msg-12340 Obj-2-2 / Obj-2-7, msg-12342
Obj-3-3, msg-12347 Obj-5-2 / Obj-5-5 / Obj-5-8, msg-12514 Obj-7-1.

**What it reads**: ``rollout-*.jsonl`` files under the configured Codex
sessions directory whose last modification is within 8 days (7-day window +
1 day). Nothing else -- not ``auth.json``, not the usage endpoint. Each run
reads every such file in full (no cursor, no offset state), keeps only
complete lines (a line not yet ended by ``\\n`` is being written and is
skipped), and takes the **latest valid** rate-limit event per window.

**What it writes**: at most one row per window per run, through
:class:`~magickit.core.quota_samples.QuotaSampleStore`, by a function call in
this process. There is no HTTP or MCP entry point and no loopback call.
Duplicates are refused by the unique key, so a restart neither duplicates nor
needs state. It does lose events between runs (the latest-value sample, msg-12340
Obj-2-2) -- the daily report says so.

**Isolation from Magickit's own work** (msg-12347 Obj-5-5):

- it runs only in the ``main.py`` FastAPI process, never in ``mcp_server.py``
  (the MCP units), so an MCP response never waits on it. Pinned by
  ``tests/unit/test_quota_codex_collector.py::test_mcp_server_does_not_start_the_collector``;
- the file scan runs in a worker thread (``asyncio.to_thread``), so the event
  loop serving HTTP keeps running while a scan is slow. Pinned by
  ``tests/unit/test_quota_codex_collector.py::test_slow_scan_does_not_block_the_event_loop``;
- one run has a time limit; the scan checks the same deadline itself and stops.
  Pinned by ``::test_run_past_the_time_limit_ends_as_timeout``;
- every failure (unreadable file, corrupt lines, DB write failure, timeout)
  ends the run with an outcome; the loop carries on. Pinned by
  ``::test_db_write_failure_ends_as_failed_and_the_loop_continues``.

**Run log** (msg-2950, msg-12514 Obj-7-1): every run logs files scanned,
bytes, duration and the outcome -- ``completed`` / ``failed`` / ``aborted`` /
``timeout``. A clean scan that found no event is ``completed`` with
``observations=0``, not a failure. No path, line or exception text is logged:
only counts and reason codes.

**INV-0**: with ``quota_observe.codex_mode`` absent or ``off`` (the default),
or no sessions directory configured, :func:`start_quota_observe` starts
nothing, scans nothing and writes nothing. Pinned by
``::test_inv0_without_config_nothing_starts_scans_or_writes``.

**Modes**: ``once`` runs exactly one collection at startup, inside the service
(the first manual run after deploy, msg-2950 "有効化と配備"); ``scheduled``
runs every interval and writes the daily report. Turning ``scheduled`` on is a
human decision after the first run, under the conditions of msg-2950 /
msg-2959 / msg-2961 -- this code does not decide it.
"""

from __future__ import annotations

import asyncio
import hashlib
import json
import os
import re
import time
import uuid
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

from magickit.core.quota_samples import QuotaSample, QuotaSampleStore
from magickit.utils.logging import get_logger

logger = get_logger(__name__)

#: Only files modified within this span are scanned (msg-12340 Obj-2-7). It is
#: a scan range, not a validity rule: freshness is the daily report's 30 min.
SCAN_MAX_AGE = timedelta(days=8)

#: Codex's window lengths in minutes, when the event states them.
_WINDOW_BY_MINUTES: dict[int, str] = {300: "5h", 10080: "7d"}
#: When the event does not state a length: primary = 5h, secondary = 7d
#: (msg-12336 §1.1).
_WINDOW_BY_SLOT: dict[str, str] = {"primary": "5h", "secondary": "7d"}

_ROLLOUT_NAME = re.compile(r"^rollout-.*\.jsonl$")
LOCK_NAME = "codex_rollout"
OUTCOMES = ("completed", "failed", "aborted", "timeout")


class ScanTimeoutError(Exception):
    """The scan reached the run's deadline."""


@dataclass
class _Candidate:
    observed_at: datetime
    order: tuple[str, int]
    used_percent: float
    resets_at: datetime
    event_hash: str


@dataclass
class ScanResult:
    """Counts only. Never a path, a line or an error message."""

    files_scanned: int = 0
    bytes_scanned: int = 0
    files_unreadable: int = 0
    walk_errors: int = 0
    lines_json_invalid: int = 0
    events_seen: int = 0
    events_schema_mismatch: int = 0
    events_no_field: int = 0
    partial_lines_skipped: int = 0
    latest: dict[str, _Candidate] = field(default_factory=dict)


def _parse_time(value: object) -> datetime | None:
    if not isinstance(value, str):
        return None
    try:
        parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError:
        return None
    if parsed.tzinfo is None:
        return None
    return parsed.astimezone(UTC).replace(microsecond=0)


def _number(value: object) -> float | None:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    return float(value)


def _event_hash(file_id: str, offset: int, observed_at: datetime) -> str:
    """Hash of (file id, line start offset, observed_at) -- msg-12338 Obj-1-3."""
    raw = f"{file_id}\0{offset}\0{observed_at.isoformat()}".encode()
    return hashlib.sha256(raw).hexdigest()


def _rate_limits(record: object) -> dict[str, Any] | None:
    """The ``rate_limits`` object of a rollout record, wherever Codex put it."""
    if not isinstance(record, dict):
        return None
    payload = record.get("payload")
    for holder in (payload, record):
        if isinstance(holder, dict):
            limits = holder.get("rate_limits")
            if isinstance(limits, dict):
                return limits
            info = holder.get("info")
            if isinstance(info, dict) and isinstance(info.get("rate_limits"), dict):
                return info["rate_limits"]
    return None


def _consider_line(
    result: ScanResult, file_id: str, offset: int, line: bytes
) -> None:
    if b"rate_limits" not in line:
        return  # cheap pre-filter: most lines are not rate-limit events
    try:
        record = json.loads(line)
    except (ValueError, UnicodeDecodeError):
        result.lines_json_invalid += 1
        return
    limits = _rate_limits(record)
    if limits is None:
        return
    result.events_seen += 1
    observed_at = _parse_time(record.get("timestamp") if isinstance(record, dict) else None)
    if observed_at is None:
        result.events_no_field += 1
        return
    for slot in ("primary", "secondary"):
        entry = limits.get(slot)
        if entry is None:
            continue
        if not isinstance(entry, dict):
            result.events_schema_mismatch += 1
            continue
        minutes = entry.get("window_minutes")
        if minutes is None:
            window = _WINDOW_BY_SLOT[slot]
        else:
            m = _number(minutes)
            window = _WINDOW_BY_MINUTES.get(int(m)) if m is not None else None
            if window is None:
                continue  # a window stage 1 does not record
        if "used_percent" not in entry:
            result.events_no_field += 1
            continue
        pct = _number(entry.get("used_percent"))
        if pct is None or not 0.0 <= pct <= 100.0:
            result.events_schema_mismatch += 1
            continue
        resets_at: datetime | None = None
        if "resets_at" in entry:
            secs = _number(entry.get("resets_at"))
            if secs is not None:
                resets_at = datetime.fromtimestamp(int(secs), UTC)
        elif "resets_in_seconds" in entry:
            secs = _number(entry.get("resets_in_seconds"))
            if secs is not None:
                resets_at = observed_at + timedelta(seconds=int(secs))
        else:
            result.events_no_field += 1
            continue
        if resets_at is None:
            result.events_schema_mismatch += 1
            continue
        cand = _Candidate(
            observed_at=observed_at,
            order=(file_id, offset),
            used_percent=pct,
            resets_at=resets_at,
            event_hash=_event_hash(file_id, offset, observed_at),
        )
        prev = result.latest.get(window)
        if prev is None or (cand.observed_at, cand.order) > (prev.observed_at, prev.order):
            result.latest[window] = cand


def scan_sessions(sessions_dir: Path, *, now: datetime, deadline: float) -> ScanResult:
    """Read every recent rollout file in full and keep the latest event per window.

    Blocking; meant for a worker thread. ``deadline`` is a ``time.monotonic()``
    value: past it, :class:`ScanTimeoutError` is raised.
    """
    result = ScanResult()
    cutoff = (now - SCAN_MAX_AGE).timestamp()

    def _on_walk_error(_err: OSError) -> None:
        result.walk_errors += 1

    if not sessions_dir.is_dir():
        result.walk_errors += 1
        return result
    for root, dirs, files in os.walk(sessions_dir, onerror=_on_walk_error):
        dirs.sort()
        for name in sorted(files):
            if time.monotonic() > deadline:
                raise ScanTimeoutError
            if not _ROLLOUT_NAME.match(name):
                continue
            path = Path(root) / name
            try:
                st = path.stat()
            except OSError:
                result.files_unreadable += 1
                continue
            if not path.is_file() or st.st_mtime < cutoff:
                continue
            file_id = path.relative_to(sessions_dir).as_posix()
            try:
                with path.open("rb") as fh:
                    data = fh.read()
            except OSError:
                result.files_unreadable += 1
                continue
            result.files_scanned += 1
            result.bytes_scanned += len(data)
            end = data.rfind(b"\n")
            if end + 1 < len(data):
                result.partial_lines_skipped += 1  # being written: not read
            offset = 0
            while offset <= end:
                if time.monotonic() > deadline:
                    raise ScanTimeoutError
                nl = data.index(b"\n", offset)
                line = data[offset:nl]
                if line.strip():
                    _consider_line(result, file_id, offset, line)
                offset = nl + 1
    return result


@dataclass(frozen=True)
class CollectorConfig:
    """What one collector needs. Built only when the feature is configured."""

    sessions_dir: Path
    quota_target: str
    host: str
    run_timeout_seconds: float


@dataclass
class RunReport:
    """The run log's fields (counts and codes only)."""

    outcome: str
    observations: int = 0
    inserted: int = 0
    files_scanned: int = 0
    bytes_scanned: int = 0
    duration_seconds: float = 0.0
    files_unreadable: int = 0
    walk_errors: int = 0
    lines_json_invalid: int = 0
    events_seen: int = 0
    events_schema_mismatch: int = 0
    events_no_field: int = 0
    partial_lines_skipped: int = 0
    error_type: str | None = None

    def log_fields(self) -> dict[str, Any]:
        return {k: v for k, v in self.__dict__.items() if v is not None}


ScanFn = Callable[..., ScanResult]


class CodexRolloutCollector:
    """One collection run, guarded by a lease lock and a time limit."""

    def __init__(
        self,
        config: CollectorConfig,
        store: QuotaSampleStore,
        *,
        clock: Callable[[], datetime] | None = None,
        scan: ScanFn = scan_sessions,
    ) -> None:
        self.config = config
        self.store = store
        self._clock = clock or (lambda: datetime.now(UTC))
        self._scan = scan
        self._holder = uuid.uuid4().hex

    async def run_once(self) -> RunReport | None:
        """Run one collection. ``None`` = skipped because the lock was held."""
        lease = timedelta(seconds=self.config.run_timeout_seconds * 2)
        if not await self.store.try_acquire_lock(LOCK_NAME, self._holder, lease=lease):
            logger.info("quota collector run skipped", reason="lock_held")
            return None
        started = time.monotonic()
        try:
            report = await self._run_locked(started)
        finally:
            try:
                await self.store.release_lock(LOCK_NAME, self._holder)
            except Exception as e:  # noqa: BLE001 - the lease expires on its own
                logger.warning("quota collector lock release failed", error_type=type(e).__name__)
        report.duration_seconds = round(time.monotonic() - started, 3)
        level = logger.info if report.outcome == "completed" else logger.warning
        level("quota collector run", **report.log_fields())
        return report

    async def _run_locked(self, started: float) -> RunReport:
        timeout = self.config.run_timeout_seconds
        deadline = started + timeout
        now = self._clock()
        try:
            result = await asyncio.wait_for(
                asyncio.to_thread(
                    self._scan, self.config.sessions_dir, now=now, deadline=deadline
                ),
                timeout=timeout,
            )
        except (ScanTimeoutError, TimeoutError):
            return RunReport(outcome="timeout")
        except asyncio.CancelledError:
            logger.warning("quota collector run", outcome="aborted",
                           duration_seconds=round(time.monotonic() - started, 3))
            raise
        except Exception as e:  # noqa: BLE001 - a run's failure is an outcome
            return RunReport(outcome="failed", error_type=type(e).__name__)

        report = RunReport(
            outcome="completed",
            observations=len(result.latest),
            files_scanned=result.files_scanned,
            bytes_scanned=result.bytes_scanned,
            files_unreadable=result.files_unreadable,
            walk_errors=result.walk_errors,
            lines_json_invalid=result.lines_json_invalid,
            events_seen=result.events_seen,
            events_schema_mismatch=result.events_schema_mismatch,
            events_no_field=result.events_no_field,
            partial_lines_skipped=result.partial_lines_skipped,
        )
        collected_at = self._clock().replace(microsecond=0)
        samples = [
            QuotaSample(
                quota_target=self.config.quota_target,
                window=window,
                event_hash=cand.event_hash,
                used_percent=cand.used_percent,
                resets_at=cand.resets_at,
                observed_at=cand.observed_at,
                collected_at=collected_at,
                received_at=None,  # Codex rows: msg-12673
                source="codex_rollout",
                host=self.config.host,
                result_code="ok",
            )
            for window, cand in sorted(result.latest.items())
        ]
        try:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                report.outcome = "timeout"
                return report
            report.inserted = await asyncio.wait_for(
                self.store.insert_samples(samples), timeout=remaining
            )
        except TimeoutError:
            report.outcome = "timeout"
            return report
        except asyncio.CancelledError:
            raise
        except Exception as e:  # noqa: BLE001 - DB failure is an outcome
            report.outcome = "failed"
            report.error_type = type(e).__name__
            return report
        # A scan that could not read everything it selected did not finish
        # scanning: that is not ``completed`` (msg-12514 Obj-7-1).
        if result.files_unreadable or result.walk_errors:
            report.outcome = "failed"
            report.error_type = "scan_incomplete"
        return report


async def collect_forever(
    collector: CodexRolloutCollector,
    *,
    interval: float,
    after_cycle: Callable[[], Any] | None = None,
) -> None:
    """Every ``interval`` seconds, one run (sleep first, like ``sweep_forever``).

    A failed cycle never ends the loop. ``after_cycle`` (the daily report) runs
    after each cycle, with its own failure isolated.
    """
    while True:
        await asyncio.sleep(interval)
        try:
            await collector.run_once()
        except asyncio.CancelledError:
            raise
        except Exception as e:  # noqa: BLE001 - one cycle must not stop the loop
            logger.warning("quota collector cycle failed", error_type=type(e).__name__)
        if after_cycle is not None:
            try:
                await after_cycle()
            except asyncio.CancelledError:
                raise
            except Exception as e:  # noqa: BLE001
                logger.warning("quota daily report failed", error_type=type(e).__name__)


def build_collector_config(settings: Any) -> CollectorConfig | None:
    """The collector's config, or ``None`` when the feature is not configured (INV-0)."""
    mode = getattr(settings, "quota_observe_codex_mode", "off")
    sessions = getattr(settings, "quota_observe_codex_sessions_dir", "") or ""
    if mode == "off" or not sessions:
        return None
    return CollectorConfig(
        sessions_dir=Path(sessions),
        quota_target=settings.quota_observe_codex_quota_target,
        host=settings.quota_observe_host,
        run_timeout_seconds=float(settings.quota_observe_run_timeout_seconds),
    )


def start_quota_observe(settings: Any) -> asyncio.Task[None] | None:
    """Start the collector for the configured mode, or nothing at all (INV-0).

    Called from ``main.py``'s lifespan only. Returns the task (the cancellation
    handle) or ``None``. With no config this touches neither the filesystem nor
    the database.
    """
    config = build_collector_config(settings)
    if config is None:
        logger.info(
            "quota collector disabled",
            reason="quota_observe.codex_mode=off or no sessions dir",
        )
        return None
    from magickit.core.quota_daily_report import write_due_report

    store = QuotaSampleStore(db_path=settings.db_path)
    collector = CodexRolloutCollector(config, store)
    mode = settings.quota_observe_codex_mode
    if mode == "once":
        logger.info("quota collector one manual run", quota_target=config.quota_target)

        async def _once() -> None:
            try:
                await collector.run_once()
            except asyncio.CancelledError:
                raise
            except Exception as e:  # noqa: BLE001
                logger.warning("quota collector cycle failed", error_type=type(e).__name__)

        return asyncio.create_task(_once())

    async def _report() -> None:
        await write_due_report(store, settings)

    logger.info(
        "quota collector scheduled",
        interval_minutes=settings.quota_observe_interval_minutes,
        run_timeout_seconds=config.run_timeout_seconds,
        quota_target=config.quota_target,
    )
    return asyncio.create_task(
        collect_forever(
            collector,
            interval=settings.quota_observe_interval_minutes * 60,
            after_cycle=_report,
        )
    )


__all__ = [
    "CodexRolloutCollector",
    "CollectorConfig",
    "OUTCOMES",
    "RunReport",
    "SCAN_MAX_AGE",
    "ScanResult",
    "ScanTimeoutError",
    "build_collector_config",
    "collect_forever",
    "scan_sessions",
    "start_quota_observe",
]
