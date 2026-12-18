"""Codex rollout collector: the latest rate-limit value per window into ``quota_samples``.

Thread: spirrow-magickit/T-quota-samples-codex-collector (msg-2950). Design:
spirrow-mindwire msg-12338 Obj-1-3, msg-12340 Obj-2-2 / Obj-2-7, msg-12342
Obj-3-3, msg-12347 Obj-5-2 / Obj-5-5 / Obj-5-8, msg-12514 Obj-7-1.

**What it reads**: regular ``rollout-*.jsonl`` files under the configured Codex
sessions directory whose last modification is within 8 days (7-day window +
1 day). Nothing else -- not ``auth.json``, not the usage endpoint. A symlink
(file or directory) under the sessions directory is never followed, so a
rollout-named link cannot make the service read a file outside the tree.
Pinned by ``tests/unit/test_quota_codex_collector.py::
test_symlinked_rollout_is_not_followed``. Each run reads every selected file
in full, streamed in bounded chunks (no cursor, no offset state), keeps only
complete lines (a line not yet ended by ``\\n`` is being written and is
skipped), and takes the **latest valid** rate-limit event per window: an event
stamped after the run's clock, or whose reset is not after its own time, is
not a candidate (``::test_future_and_inconsistent_events_do_not_displace_a_
usable_one``).

**What it writes**: at most one row per window per run, through
:class:`~magickit.core.quota_samples.QuotaSampleStore`, by a function call in
this process. There is no HTTP or MCP entry point and no loopback call.
Duplicates are refused by the unique key, so a restart neither duplicates nor
needs state. It does lose events between runs (the latest-value sample, msg-12340
Obj-2-2) -- the daily report says so. A scan that could not read everything it
selected writes nothing (``::test_unreadable_file_makes_the_run_failed``).

**Isolation from Magickit's own work** (msg-12347 Obj-5-5):

- it runs only in the ``main.py`` FastAPI process, never in ``mcp_server.py``
  (the MCP units), so an MCP response never waits on it. Pinned by
  ``::test_mcp_server_does_not_start_the_collector``;
- the file scan runs in a worker thread, so the event loop serving HTTP keeps
  running while a scan is slow. Pinned by
  ``::test_slow_scan_does_not_block_the_event_loop``;
- one run has a time limit. At the limit the worker is told to stop (it checks
  between directory entries and between read chunks), and the run keeps the
  lease -- renewing it -- until the worker has actually ended, so two scans
  never overlap. Pinned by ``::test_timeout_keeps_the_lease_until_the_worker_ends``;
- every failure (unreadable file, corrupt lines, DB write failure, timeout)
  ends the run with an outcome; the loop carries on. Pinned by
  ``::test_db_write_failure_ends_as_failed_and_the_loop_continues``.

**Run log** (msg-2950, msg-12514 Obj-7-1): every run that took the lock logs
exactly one record with files scanned, bytes, duration and the outcome --
``completed`` / ``failed`` / ``aborted`` / ``timeout``. The counts are the
progress so far, so a run that timed out or was cancelled still reports what
it had read. Pinned by ``::test_timeout_reports_the_progress_made`` and
``::test_cancel_during_insert_logs_one_aborted_report``. A clean scan that
found no event is ``completed`` with ``observations=0``, not a failure. No
path, line, label or exception text is logged: only counts and reason codes.

**INV-0**: with ``quota_observe.codex_mode`` absent or ``off`` (the default),
or no sessions directory configured, :func:`start_quota_observe` starts
nothing, scans nothing and writes nothing. Pinned by
``::test_inv0_without_config_nothing_starts_scans_or_writes``. A label that is
not an approved logical name, or the same target for Codex and Claude in
``scheduled`` mode, disables the collector the same way, without logging the
value (``::test_bad_labels_disable_the_collector_without_logging_them``).

**Modes**: ``once`` runs exactly one collection at startup, inside the service
(the first manual run after deploy, msg-2950 "有効化と配備"); ``scheduled``
runs every interval and writes the daily report. Turning ``scheduled`` on is a
human decision after the first run, under the conditions of msg-2950 /
msg-2959 / msg-2961 -- this code does not decide it.
"""

from __future__ import annotations

import asyncio
import errno
import hashlib
import json
import math
import os
import re
import stat
import threading
import time
import uuid
from collections.abc import Callable, Iterator
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

from magickit.core.quota_samples import (
    QuotaSample,
    QuotaSampleStore,
    is_approved_host,
    is_quota_target_label,
)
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

#: Read size: the worker checks the deadline and the stop signal between chunks.
READ_CHUNK_BYTES = 1 << 20
#: A line longer than this is dropped unread (a rate-limit record is tiny).
MAX_LINE_BYTES = 4 << 20
#: On shutdown, how long to wait for the worker to notice the stop signal.
SHUTDOWN_GRACE_SECONDS = 5.0

_NOFOLLOW_OPEN = (
    hasattr(os, "fwalk")
    and hasattr(os, "O_NOFOLLOW")
    and os.open in os.supports_dir_fd
    and os.stat in os.supports_dir_fd
)


class ScanTimeoutError(Exception):
    """The scan reached the run's deadline."""


class ScanStoppedError(Exception):
    """The scan was told to stop (timeout or shutdown)."""


@dataclass
class _Candidate:
    observed_at: datetime
    order: tuple[str, int]
    used_percent: float
    resets_at: datetime
    event_hash: str


@dataclass
class ScanResult:
    """Counts only. Never a path, a line or an error message.

    The scan updates it as it goes, so the counts are the progress so far even
    when the scan ends early.
    """

    files_scanned: int = 0
    bytes_scanned: int = 0
    files_unreadable: int = 0
    files_not_regular: int = 0
    walk_errors: int = 0
    lines_json_invalid: int = 0
    lines_oversize: int = 0
    events_seen: int = 0
    events_schema_mismatch: int = 0
    events_no_field: int = 0
    events_future: int = 0
    events_temporal_invalid: int = 0
    partial_lines_skipped: int = 0
    latest: dict[str, _Candidate] = field(default_factory=dict)


def _parse_time(value: object) -> datetime | None:
    """An aware timestamp in UTC, full precision (seconds are cut at storage)."""
    if not isinstance(value, str):
        return None
    try:
        parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError:
        return None
    if parsed.tzinfo is None:
        return None
    try:
        return parsed.astimezone(UTC)
    except (OverflowError, ValueError):
        return None


def _number(value: object) -> float | None:
    """A finite number, or ``None`` (bool, non-number, overflow, inf, nan)."""
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    try:
        f = float(value)
    except OverflowError:
        return None
    return f if math.isfinite(f) else None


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
            nested = info.get("rate_limits") if isinstance(info, dict) else None
            if isinstance(nested, dict):
                return nested
    return None


def _resets_at(entry: dict[str, Any], observed_at: datetime) -> tuple[bool, datetime | None]:
    """``(field present, value)``. A present but unusable value is ``(True, None)``."""
    if "resets_at" in entry:
        secs = _number(entry.get("resets_at"))
        if secs is None:
            return True, None
        try:
            return True, datetime.fromtimestamp(secs, UTC)
        except (OverflowError, ValueError, OSError):
            return True, None
    if "resets_in_seconds" in entry:
        secs = _number(entry.get("resets_in_seconds"))
        if secs is None:
            return True, None
        try:
            return True, observed_at + timedelta(seconds=secs)
        except (OverflowError, ValueError):
            return True, None
    return False, None


def _consider_line(
    result: ScanResult, file_id: str, offset: int, line: bytes, now: datetime
) -> None:
    if b"rate_limits" not in line:
        return  # cheap pre-filter: most lines are not rate-limit events
    try:
        record = json.loads(line)
    except (ValueError, UnicodeDecodeError, RecursionError):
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
    if observed_at > now:
        result.events_future += 1  # never a candidate: it would hide usable ones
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
            if m is None or not m.is_integer():
                result.events_schema_mismatch += 1  # 300.9 is not 300
                continue
            found = _WINDOW_BY_MINUTES.get(int(m))
            if found is None:
                continue  # a window stage 1 does not record
            window = found
        if "used_percent" not in entry:
            result.events_no_field += 1
            continue
        pct = _number(entry.get("used_percent"))
        if pct is None or not 0.0 <= pct <= 100.0:
            result.events_schema_mismatch += 1
            continue
        present, resets_at = _resets_at(entry, observed_at)
        if not present:
            result.events_no_field += 1
            continue
        if resets_at is None:
            result.events_schema_mismatch += 1
            continue
        if resets_at <= observed_at:
            result.events_temporal_invalid += 1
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


def _check(deadline: float, stop: threading.Event | None) -> None:
    if stop is not None and stop.is_set():
        raise ScanStoppedError
    if time.monotonic() > deadline:
        raise ScanTimeoutError


def _read_lines(
    fd: int,
    result: ScanResult,
    *,
    file_id: str,
    now: datetime,
    deadline: float,
    stop: threading.Event | None,
) -> None:
    """Stream complete lines from ``fd`` in bounded chunks."""
    buf = b""
    buf_start = 0  # file offset of buf[0]
    skipping = False  # inside a line longer than MAX_LINE_BYTES
    while True:
        _check(deadline, stop)
        chunk = os.read(fd, READ_CHUNK_BYTES)
        if not chunk:
            break
        result.bytes_scanned += len(chunk)
        buf += chunk
        pos = 0
        while True:
            nl = buf.find(b"\n", pos)
            if nl < 0:
                break
            if skipping:
                skipping = False
            else:
                line = buf[pos:nl]
                if line.strip():
                    try:
                        _consider_line(result, file_id, buf_start + pos, line, now)
                    except (ValueError, TypeError, ArithmeticError):
                        # One odd record must not cost the scan its candidates.
                        result.events_schema_mismatch += 1
            pos = nl + 1
        buf = buf[pos:]
        buf_start += pos
        if len(buf) > MAX_LINE_BYTES:
            if not skipping:
                result.lines_oversize += 1
            skipping = True
            buf_start += len(buf)
            buf = b""
    if buf:
        result.partial_lines_skipped += 1  # being written: not read


def _iter_rollouts(root: str, result: ScanResult) -> Iterator[tuple[str, str, int | None]]:
    """``(directory path, file name, directory fd or None)``; symlinked dirs not entered."""

    def _on_walk_error(_err: OSError) -> None:
        result.walk_errors += 1

    if _NOFOLLOW_OPEN:
        fwalk = getattr(os, "fwalk")  # noqa: B009 - absent on Windows
        for dirpath, dirs, files, dirfd in fwalk(
            root, onerror=_on_walk_error, follow_symlinks=False
        ):
            dirs.sort()
            for name in sorted(files):
                yield dirpath, name, dirfd
    else:  # pragma: no cover - platforms without fwalk (dev on Windows)
        for dirpath, dirs, files in os.walk(root, onerror=_on_walk_error, followlinks=False):
            dirs.sort()
            for name in sorted(files):
                yield dirpath, name, None


def _open_regular(dirpath: str, name: str, dirfd: int | None) -> tuple[int, os.stat_result]:
    """Open a regular file without following a symlink.

    Raises:
        _NotRegularError: a symlink, a FIFO, a device, or swapped since lstat.
        OSError: the file could not be read.
    """
    if dirfd is not None:
        lst = os.stat(name, dir_fd=dirfd, follow_symlinks=False)
    else:
        lst = os.stat(os.path.join(dirpath, name), follow_symlinks=False)
    if not stat.S_ISREG(lst.st_mode):
        raise _NotRegularError
    flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_NONBLOCK", 0)
    flags |= getattr(os, "O_BINARY", 0)
    try:
        if dirfd is not None:
            fd = os.open(name, flags, dir_fd=dirfd)
        else:
            fd = os.open(os.path.join(dirpath, name), flags)
    except OSError as e:
        if e.errno == errno.ELOOP:
            raise _NotRegularError from None
        raise
    try:
        fst = os.fstat(fd)
        if not stat.S_ISREG(fst.st_mode) or not os.path.samestat(lst, fst):
            raise _NotRegularError
    except BaseException:
        os.close(fd)
        raise
    return fd, lst


class _NotRegularError(Exception):
    """The entry is not a regular file (or changed between lstat and open)."""


def scan_sessions(
    sessions_dir: Path,
    *,
    now: datetime,
    deadline: float,
    stop: threading.Event | None = None,
    result: ScanResult | None = None,
) -> ScanResult:
    """Read every recent rollout file and keep the latest event per window.

    Blocking; meant for a worker thread. ``deadline`` is a ``time.monotonic()``
    value: past it, :class:`ScanTimeoutError` is raised; once ``stop`` is set,
    :class:`ScanStoppedError`. Both are checked between directory entries and
    between read chunks. ``result``, when given, is updated in place, so the
    caller has the progress even if the scan raises.
    """
    result = result if result is not None else ScanResult()
    cutoff = (now - SCAN_MAX_AGE).timestamp()
    # The configured root itself is trusted (an operator setting); below it,
    # nothing is followed.
    root = os.path.realpath(sessions_dir)
    if not os.path.isdir(root):
        result.walk_errors += 1
        return result
    for dirpath, name, dirfd in _iter_rollouts(root, result):
        _check(deadline, stop)
        if not _ROLLOUT_NAME.match(name):
            continue
        try:
            fd, lst = _open_regular(dirpath, name, dirfd)
        except _NotRegularError:
            result.files_not_regular += 1
            continue
        except OSError:
            result.files_unreadable += 1
            continue
        try:
            if lst.st_mtime < cutoff:
                continue
            file_id = os.path.relpath(os.path.join(dirpath, name), root).replace(os.sep, "/")
            try:
                _read_lines(fd, result, file_id=file_id, now=now, deadline=deadline, stop=stop)
            except OSError:
                result.files_unreadable += 1
                continue
            result.files_scanned += 1
        finally:
            os.close(fd)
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
    files_not_regular: int = 0
    walk_errors: int = 0
    lines_json_invalid: int = 0
    lines_oversize: int = 0
    events_seen: int = 0
    events_schema_mismatch: int = 0
    events_no_field: int = 0
    events_future: int = 0
    events_temporal_invalid: int = 0
    partial_lines_skipped: int = 0
    error_type: str | None = None

    def take_counts(self, result: ScanResult) -> None:
        for name in (
            "files_scanned", "bytes_scanned", "files_unreadable", "files_not_regular",
            "walk_errors", "lines_json_invalid", "lines_oversize", "events_seen",
            "events_schema_mismatch", "events_no_field", "events_future",
            "events_temporal_invalid", "partial_lines_skipped",
        ):
            setattr(self, name, getattr(result, name))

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
        shutdown_grace: float = SHUTDOWN_GRACE_SECONDS,
    ) -> None:
        self.config = config
        self.store = store
        self._clock = clock or (lambda: datetime.now(UTC))
        self._scan = scan
        self._holder = uuid.uuid4().hex
        self._shutdown_grace = shutdown_grace
        #: A worker that outlived a cancelled run; no new run starts until it ends.
        self._outstanding: asyncio.Future[ScanResult] | None = None

    def _lease(self) -> timedelta:
        return timedelta(seconds=self.config.run_timeout_seconds * 2)

    async def run_once(self) -> RunReport | None:
        """Run one collection. ``None`` = skipped (lock held, or a worker still running)."""
        if self._outstanding is not None and not self._outstanding.done():
            logger.info("quota collector run skipped", reason="worker_outstanding")
            return None
        self._outstanding = None
        if not await self.store.try_acquire_lock(LOCK_NAME, self._holder, lease=self._lease()):
            logger.info("quota collector run skipped", reason="lock_held")
            return None
        started = time.monotonic()
        report = RunReport(outcome="aborted")
        try:
            await self._run_locked(started, report)
        except asyncio.CancelledError:
            report.outcome = "aborted"
            raise
        finally:
            if self._outstanding is None or self._outstanding.done():
                try:
                    await self.store.release_lock(LOCK_NAME, self._holder)
                except Exception as e:  # noqa: BLE001 - the lease expires on its own
                    logger.warning(
                        "quota collector lock release failed", error_type=type(e).__name__
                    )
            # else: the worker still runs; keep the lease (it expires on its own).
            report.duration_seconds = round(time.monotonic() - started, 3)
            level = logger.info if report.outcome == "completed" else logger.warning
            level("quota collector run", **report.log_fields())
        return report

    async def _await_worker(
        self, worker: asyncio.Future[ScanResult], *, limit: float | None
    ) -> bool:
        """Wait for the worker thread to end, renewing the lease. ``True`` = it ended."""
        renew_every = max(self._lease().total_seconds() / 3, 0.05)
        until = None if limit is None else time.monotonic() + limit
        while not worker.done():
            wait = renew_every
            if until is not None:
                wait = min(wait, max(until - time.monotonic(), 0.0))
            await asyncio.wait({worker}, timeout=wait)
            if worker.done():
                break
            if until is not None and time.monotonic() >= until:
                return False
            try:
                await self.store.renew_lock(LOCK_NAME, self._holder, lease=self._lease())
            except Exception as e:  # noqa: BLE001
                logger.warning("quota collector lock renew failed", error_type=type(e).__name__)
        return True

    async def _settle_after_cancel(
        self, worker: asyncio.Future[ScanResult], stop: threading.Event
    ) -> None:
        stop.set()
        if not await self._await_worker(worker, limit=self._shutdown_grace):
            self._outstanding = worker  # run_once keeps the lease

    async def _run_locked(self, started: float, report: RunReport) -> None:
        deadline = started + self.config.run_timeout_seconds
        now = self._clock()
        progress = ScanResult()
        stop = threading.Event()
        worker: asyncio.Future[ScanResult] = asyncio.ensure_future(
            asyncio.to_thread(
                self._scan,
                self.config.sessions_dir,
                now=now,
                deadline=deadline,
                stop=stop,
                result=progress,
            )
        )
        try:
            await asyncio.wait({worker}, timeout=max(deadline - time.monotonic(), 0.0))
            if not worker.done():
                # Past the limit: tell the worker to stop and keep the lease
                # until it has really ended -- no overlapping scan.
                stop.set()
                await self._await_worker(worker, limit=None)
        except asyncio.CancelledError:
            await self._settle_after_cancel(worker, stop)
            report.take_counts(progress)
            raise

        exc = worker.exception()
        if exc is not None:
            report.take_counts(progress)
            if isinstance(exc, (ScanTimeoutError, ScanStoppedError)):
                report.outcome = "timeout"
            else:
                report.outcome = "failed"
                report.error_type = type(exc).__name__
            return
        result = worker.result()
        report.take_counts(result)
        if stop.is_set():
            report.outcome = "timeout"  # finished on its own, but after the limit
            return
        # A scan that could not read everything it selected did not finish
        # scanning: that is not ``completed`` (msg-12514 Obj-7-1), and its
        # "latest" may not be the latest, so nothing of it is written.
        if result.files_unreadable or result.walk_errors:
            report.outcome = "failed"
            report.error_type = "scan_incomplete"
            return
        report.observations = len(result.latest)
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
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            report.outcome = "timeout"
            return
        try:
            report.inserted = await asyncio.wait_for(
                self.store.insert_samples(samples), timeout=remaining
            )
        except TimeoutError:
            report.outcome = "timeout"
            return
        except asyncio.CancelledError:
            raise
        except Exception as e:  # noqa: BLE001 - DB failure is an outcome
            report.outcome = "failed"
            report.error_type = type(e).__name__
            return
        report.outcome = "completed"


#: The loop's sleep (a module attribute so tests can drive the schedule).
_sleep = asyncio.sleep


async def collect_forever(
    collector: CodexRolloutCollector,
    *,
    interval: float,
    after_cycle: Callable[[], Any] | None = None,
) -> None:
    """Every ``interval`` seconds, one run (sleep first, like ``sweep_forever``).

    A failed cycle never ends the loop. ``after_cycle`` (the daily report) runs
    after each cycle, with its own failure isolated. Pinned by
    ``tests/unit/test_quota_codex_collector.py::
    test_scheduled_mode_collects_then_reports_and_survives_a_report_failure``.
    """
    while True:
        await _sleep(interval)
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
    """The collector's config, or ``None`` when it must not run (INV-0).

    Not configured, a label that is not an approved logical name, or the same
    target for Codex and Claude in ``scheduled`` mode (the report could not
    tell them apart) all give ``None``. The value is never logged, only a
    reason code -- a mistyped label may be an address or a path.
    """
    mode = getattr(settings, "quota_observe_codex_mode", "off")
    sessions = getattr(settings, "quota_observe_codex_sessions_dir", "") or ""
    if mode == "off" or not sessions:
        logger.info("quota collector disabled", reason="not_configured")
        return None
    codex_target = getattr(settings, "quota_observe_codex_quota_target", None)
    host = getattr(settings, "quota_observe_host", None)
    if not is_quota_target_label(codex_target) or not is_approved_host(host):
        logger.warning("quota collector disabled", reason="label_not_approved")
        return None
    if mode == "scheduled":
        claude_target = getattr(settings, "quota_observe_claude_quota_target", None)
        if not is_quota_target_label(claude_target):
            logger.warning("quota collector disabled", reason="label_not_approved")
            return None
        if claude_target == codex_target:
            logger.warning("quota collector disabled", reason="ambiguous_targets")
            return None
    return CollectorConfig(
        sessions_dir=Path(sessions),
        quota_target=str(codex_target),
        host=str(host),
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
        return None
    from magickit.core.quota_daily_report import write_due_report

    store = QuotaSampleStore(db_path=settings.db_path)
    collector = CodexRolloutCollector(config, store)
    mode = settings.quota_observe_codex_mode
    if mode == "once":
        logger.info("quota collector one manual run")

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
    "ScanStoppedError",
    "ScanTimeoutError",
    "build_collector_config",
    "collect_forever",
    "scan_sessions",
    "start_quota_observe",
]
