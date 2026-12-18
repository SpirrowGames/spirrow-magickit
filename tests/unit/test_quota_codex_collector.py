"""Codex rollout collector (thread T-quota-samples-codex-collector, msg-2950).

Uses mock rollout logs only: the real log's presence and readability on the
services host is check 4, done by a person after merge (msg-2957 / msg-2959 /
msg-2961), and nothing here opens a real log.
"""

from __future__ import annotations

import ast
import asyncio
import json
import os
import sqlite3
import threading
import time
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import pytest
import structlog
import structlog.testing

from magickit.config import Settings
from magickit.core import quota_codex_collector as qc
from magickit.core.quota_codex_collector import (
    CodexRolloutCollector,
    CollectorConfig,
    ScanResult,
    ScanStoppedError,
    ScanTimeoutError,
    collect_forever,
    scan_sessions,
    start_quota_observe,
)
from magickit.core.quota_daily_report import write_due_report as _real_write_due_report
from magickit.core.quota_samples import QuotaSampleStore

NOW = datetime(2026, 12, 17, 12, 0, tzinfo=UTC)
RESETS_5H = int((NOW + timedelta(hours=2)).timestamp())
RESETS_7D = int((NOW + timedelta(days=3)).timestamp())


def _event(ts: datetime, p5: float, p7: float, **extra: Any) -> str:
    # Resets after the event's own time (and after the test's NOW).
    r5 = max(RESETS_5H, int((ts + timedelta(hours=2)).timestamp()))
    r7 = max(RESETS_7D, int((ts + timedelta(days=3)).timestamp()))
    payload: dict[str, Any] = {
        "type": "token_count",
        "info": None,
        "rate_limits": {
            "primary": {"used_percent": p5, "window_minutes": 300, "resets_at": r5},
            "secondary": {"used_percent": p7, "window_minutes": 10080, "resets_at": r7},
        },
    }
    payload.update(extra)
    return json.dumps(
        {
            "timestamp": ts.isoformat().replace("+00:00", "Z"),
            "type": "event_msg",
            "payload": payload,
        }
    )


def _write(sessions: Path, name: str, lines: list[str], *, tail: str = "") -> Path:
    path = sessions / "2026" / "12" / "17" / name
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(("".join(line + "\n" for line in lines) + tail).encode())
    return path


def _collector(
    tmp_path: Path, sessions: Path, *, timeout: float = 30.0, **kw: Any
) -> tuple[CodexRolloutCollector, QuotaSampleStore]:
    store = QuotaSampleStore(str(tmp_path / "m.db"), clock=lambda: NOW)
    config = CollectorConfig(
        sessions_dir=sessions, quota_target="codex-pro-main", host="services",
        run_timeout_seconds=timeout,
    )
    return CodexRolloutCollector(config, store, clock=lambda: NOW, **kw), store


def _rows(tmp_path: Path) -> list[tuple[Any, ...]]:
    with sqlite3.connect(tmp_path / "m.db") as conn:
        return list(
            conn.execute(
                "SELECT window, used_percent, observed_at, received_at, source, result_code "
                "FROM quota_samples ORDER BY window, observed_at"
            )
        )


async def test_latest_value_per_window_both_windows_and_recollect_no_duplicates(
    tmp_path: Path,
) -> None:
    sessions = tmp_path / "sessions"
    _write(sessions, "rollout-a.jsonl", [
        _event(NOW - timedelta(minutes=50), 10.0, 5.0),
        json.dumps({"timestamp": "2026-12-17T11:20:00Z", "type": "response_item"}),
        _event(NOW - timedelta(minutes=20), 30.0, 7.0),
    ])
    _write(sessions, "rollout-b.jsonl", [_event(NOW - timedelta(minutes=40), 20.0, 6.0)])
    collector, store = _collector(tmp_path, sessions)

    report = await collector.run_once()
    assert report is not None and report.outcome == "completed"
    assert report.files_scanned == 2 and report.observations == 2 and report.inserted == 2
    assert report.bytes_scanned > 0
    assert _rows(tmp_path) == [
        ("5h", 30.0, "2026-12-17T11:40:00Z", None, "codex_rollout", "ok"),
        ("7d", 7.0, "2026-12-17T11:40:00Z", None, "codex_rollout", "ok"),
    ]

    again = await collector.run_once()
    assert again is not None and again.outcome == "completed" and again.inserted == 0
    assert await store.count_samples() == 2


async def test_line_being_written_is_not_read(tmp_path: Path) -> None:
    sessions = tmp_path / "sessions"
    newer_partial = _event(NOW - timedelta(minutes=1), 90.0, 50.0)
    _write(sessions, "rollout-a.jsonl", [_event(NOW - timedelta(minutes=10), 40.0, 8.0)],
           tail=newer_partial)
    collector, _ = _collector(tmp_path, sessions)
    report = await collector.run_once()
    assert report is not None and report.outcome == "completed"
    assert report.partial_lines_skipped == 1
    assert [r[1] for r in _rows(tmp_path)] == [40.0, 8.0]


async def test_restart_continues_without_duplicates_or_state(tmp_path: Path) -> None:
    sessions = tmp_path / "sessions"
    path = _write(sessions, "rollout-a.jsonl", [_event(NOW - timedelta(minutes=30), 10.0, 1.0)])
    first, _ = _collector(tmp_path, sessions)
    await first.run_once()
    # "restart": new store and collector objects over the same DB; the file grew.
    with path.open("a", encoding="utf-8") as fh:
        fh.write(_event(NOW - timedelta(minutes=5), 12.0, 2.0) + "\n")
    second, store = _collector(tmp_path, sessions)
    await second.run_once()
    await second.run_once()
    assert await store.count_samples() == 4
    assert [r[1] for r in _rows(tmp_path)] == [10.0, 12.0, 1.0, 2.0]


async def test_items_outside_the_allowed_set_are_not_stored(tmp_path: Path) -> None:
    sessions = tmp_path / "sessions"
    _write(sessions, "rollout-secret.jsonl", [
        _event(NOW - timedelta(minutes=5), 33.0, 4.0,
               plan_type="pro-SECRETPLAN", account_email="someone@example.invalid",
               note="FREE-TEXT-MARKER"),
    ])
    collector, _ = _collector(tmp_path, sessions)
    await collector.run_once()
    dump = "\n".join((tmp_path / "m.db").read_bytes().decode("latin-1").splitlines())
    for marker in ("SECRETPLAN", "example.invalid", "FREE-TEXT-MARKER", "rollout-secret",
                   str(sessions)):
        assert marker not in dump
    assert len(_rows(tmp_path)) == 2


async def test_old_files_outside_eight_days_are_not_scanned(tmp_path: Path) -> None:
    sessions = tmp_path / "sessions"
    old = _write(sessions, "rollout-old.jsonl", [_event(NOW - timedelta(days=9), 99.0, 99.0)])
    stamp = (NOW - timedelta(days=9)).timestamp()
    os.utime(old, (stamp, stamp))
    collector, _ = _collector(tmp_path, sessions)
    # scan_sessions compares against `now`; the test's NOW is in the past for
    # the real clock, so pass mtimes relative to it.
    report = await collector.run_once()
    assert report is not None and report.files_scanned == 0
    assert report.outcome == "completed" and report.observations == 0
    assert _rows(tmp_path) == []


async def test_clean_scan_with_no_events_is_completed_with_zero(tmp_path: Path) -> None:
    sessions = tmp_path / "sessions"
    _write(sessions, "rollout-a.jsonl", [json.dumps({"timestamp": "2026-12-17T11:00:00Z"})])
    collector, _ = _collector(tmp_path, sessions)
    report = await collector.run_once()
    assert report is not None
    assert (report.outcome, report.observations, report.files_scanned) == ("completed", 0, 1)


async def test_corrupt_lines_are_counted_and_do_not_fail_the_run(tmp_path: Path) -> None:
    sessions = tmp_path / "sessions"
    _write(sessions, "rollout-a.jsonl", [
        '{"rate_limits": {broken',
        _event(NOW - timedelta(minutes=3), 50.0, 9.0),
        json.dumps({"timestamp": "2026-12-17T11:58:00Z",
                    "payload": {"rate_limits": {"primary": {"used_percent": 250}}}}),
    ])
    collector, _ = _collector(tmp_path, sessions)
    report = await collector.run_once()
    assert report is not None and report.outcome == "completed"
    assert report.lines_json_invalid == 1 and report.events_schema_mismatch == 1
    assert [r[1] for r in _rows(tmp_path)] == [50.0, 9.0]


async def test_legacy_resets_in_seconds_and_slot_fallback(tmp_path: Path) -> None:
    sessions = tmp_path / "sessions"
    line = json.dumps({
        "timestamp": "2026-12-17T11:00:00Z",
        "payload": {"rate_limits": {
            "primary": {"used_percent": 3, "resets_in_seconds": 600},
            "secondary": {"used_percent": 4, "resets_in_seconds": 7200},
        }},
    })
    _write(sessions, "rollout-a.jsonl", [line])
    collector, _ = _collector(tmp_path, sessions)
    await collector.run_once()
    with sqlite3.connect(tmp_path / "m.db") as conn:
        rows = list(conn.execute("SELECT window, resets_at FROM quota_samples ORDER BY window"))
    assert rows == [("5h", "2026-12-17T11:10:00Z"), ("7d", "2026-12-17T13:00:00Z")]


async def test_unreadable_file_makes_the_run_failed(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    sessions = tmp_path / "sessions"
    _write(sessions, "rollout-a.jsonl", [_event(NOW - timedelta(minutes=3), 50.0, 9.0)])
    _write(sessions, "rollout-b.jsonl", [_event(NOW - timedelta(minutes=2), 51.0, 9.0)])
    real_open = qc._open_regular

    def _open(dirpath: str, name: str, dirfd: Any) -> Any:
        if name == "rollout-b.jsonl":
            raise PermissionError("denied")
        return real_open(dirpath, name, dirfd)

    monkeypatch.setattr(qc, "_open_regular", _open)
    collector, store = _collector(tmp_path, sessions)
    report = await collector.run_once()
    assert report is not None
    assert (report.outcome, report.files_unreadable, report.error_type) == (
        "failed", 1, "scan_incomplete")
    # The readable file's older 50 % must not be published as "the latest":
    # the unreadable file held the newer 51 %.
    assert report.inserted == 0 and report.observations == 0
    assert await store.count_samples() == 0


async def test_missing_sessions_dir_is_failed_not_completed(tmp_path: Path) -> None:
    collector, _ = _collector(tmp_path, tmp_path / "nowhere")
    report = await collector.run_once()
    assert report is not None and report.outcome == "failed"


async def test_run_past_the_time_limit_ends_as_timeout(tmp_path: Path) -> None:
    def _slow(*_a: Any, **_k: Any) -> ScanResult:
        time.sleep(0.6)
        return ScanResult()

    collector, store = _collector(tmp_path, tmp_path, timeout=0.2, scan=_slow)
    report = await collector.run_once()
    assert report is not None and report.outcome == "timeout"
    assert await store.count_samples() == 0
    # The scan itself honours the deadline too.
    sessions = tmp_path / "sessions"
    _write(sessions, "rollout-a.jsonl", [_event(NOW, 1.0, 1.0)])
    with pytest.raises(ScanTimeoutError):
        scan_sessions(sessions, now=NOW, deadline=time.monotonic() - 1)


async def test_slow_scan_does_not_block_the_event_loop(tmp_path: Path) -> None:
    def _slow(*_a: Any, **_k: Any) -> ScanResult:
        time.sleep(0.5)
        return ScanResult()

    collector, _ = _collector(tmp_path, tmp_path, scan=_slow)
    worst = 0.0

    async def _ticker() -> None:
        nonlocal worst
        for _ in range(20):
            t0 = time.monotonic()
            await asyncio.sleep(0.01)
            worst = max(worst, time.monotonic() - t0)

    await asyncio.gather(collector.run_once(), _ticker())
    assert worst < 0.2


async def test_lock_held_skips_the_run_without_scanning(tmp_path: Path) -> None:
    called = []

    def _scan(*_a: Any, **_k: Any) -> ScanResult:
        called.append(1)
        return ScanResult()

    collector, store = _collector(tmp_path, tmp_path, scan=_scan)
    assert await store.try_acquire_lock(qc.LOCK_NAME, "other", lease=timedelta(minutes=5))
    assert await collector.run_once() is None
    assert called == []


async def test_db_write_failure_ends_as_failed_and_the_loop_continues(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    sessions = tmp_path / "sessions"
    _write(sessions, "rollout-a.jsonl", [_event(NOW - timedelta(minutes=3), 50.0, 9.0)])
    collector, store = _collector(tmp_path, sessions)

    async def _boom(_samples: Any) -> int:
        raise sqlite3.OperationalError("disk I/O error")

    monkeypatch.setattr(store, "insert_samples", _boom)
    outcomes: list[str] = []
    real = collector.run_once

    async def _spy() -> Any:
        report = await real()
        outcomes.append(report.outcome if report else "skipped")
        return report

    monkeypatch.setattr(collector, "run_once", _spy)
    task = asyncio.create_task(collect_forever(collector, interval=0.01))
    for _ in range(200):
        if len(outcomes) >= 2:
            break
        await asyncio.sleep(0.01)
    task.cancel()
    await asyncio.gather(task, return_exceptions=True)
    assert outcomes[:2] == ["failed", "failed"]


def _settings(tmp_path: Path, **kw: Any) -> Settings:
    return Settings(db_path=str(tmp_path / "db" / "m.db"), **kw)


async def test_inv0_without_config_nothing_starts_scans_or_writes(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    def _no_scan(*_a: Any, **_k: Any) -> ScanResult:
        raise AssertionError("scanned with no config")

    monkeypatch.setattr(qc, "scan_sessions", _no_scan)
    monkeypatch.delenv("MAGICKIT_QUOTA_OBSERVE_CODEX_MODE", raising=False)
    monkeypatch.delenv("MAGICKIT_QUOTA_OBSERVE_CODEX_SESSIONS_DIR", raising=False)
    defaults = _settings(tmp_path)
    assert defaults.quota_observe_codex_mode == "off"
    for settings in (
        defaults,
        _settings(tmp_path, quota_observe_codex_mode="scheduled"),  # no sessions dir
        _settings(tmp_path, quota_observe_codex_sessions_dir=str(tmp_path)),  # mode off
    ):
        assert start_quota_observe(settings) is None
    await asyncio.sleep(0)
    assert not (tmp_path / "db").exists()  # no DB touched, not even created


def test_shipped_config_keeps_the_collector_off() -> None:
    settings = Settings.from_yaml(Path(__file__).parents[2] / "config" / "magickit_config.yaml")
    assert settings.quota_observe_codex_mode == "off"


async def test_once_mode_runs_exactly_one_collection(tmp_path: Path) -> None:
    sessions = tmp_path / "sessions"
    _write(sessions, "rollout-a.jsonl", [_event(datetime.now(UTC), 5.0, 1.0)])
    settings = _settings(
        tmp_path, quota_observe_codex_mode="once",
        quota_observe_codex_sessions_dir=str(sessions),
    )
    task = start_quota_observe(settings)
    assert task is not None
    await asyncio.wait_for(task, timeout=10)
    assert await QuotaSampleStore(settings.db_path).count_samples() == 2


def _imported_modules(path: Path) -> set[str]:
    tree = ast.parse(path.read_text(encoding="utf-8"))
    names: set[str] = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            names.update(a.name for a in node.names)
        elif isinstance(node, ast.ImportFrom) and node.module:
            names.add(node.module)
    return names


def test_mcp_server_does_not_start_the_collector() -> None:
    src_root = Path(__file__).parents[2] / "src" / "magickit"
    quota = {"magickit.core.quota_codex_collector", "magickit.core.quota_daily_report"}
    assert not quota & _imported_modules(src_root / "mcp_server.py")
    # And no shared initializer starts it either: main.py is the only caller.
    callers = sorted(
        p.relative_to(src_root).as_posix()
        for p in src_root.rglob("*.py")
        if "start_quota_observe(" in p.read_text(encoding="utf-8")
        and p.name != "quota_codex_collector.py"
    )
    assert callers == ["main.py"]
    mcp_imports = _imported_modules(src_root / "mcp_server.py")
    assert "magickit.main" not in mcp_imports


def _line(ts: str, entry5: dict[str, Any] | None = None, **top: Any) -> str:
    limits: dict[str, Any] = {}
    if entry5 is not None:
        limits["primary"] = entry5
    return json.dumps({"timestamp": ts, "payload": {"rate_limits": limits}, **top})


async def test_symlinked_rollout_is_not_followed(tmp_path: Path) -> None:
    sessions = tmp_path / "sessions"
    _write(sessions, "rollout-a.jsonl", [_event(NOW - timedelta(minutes=10), 10.0, 1.0)])
    outside = tmp_path / "outside"
    outside.mkdir()
    secret = outside / "auth.json"
    secret.write_text(_event(NOW - timedelta(minutes=1), 99.0, 99.0) + "\n")
    day = sessions / "2026" / "12" / "17"
    try:
        os.symlink(secret, day / "rollout-link.jsonl")
        os.symlink(outside, sessions / "2026" / "linked-dir", target_is_directory=True)
    except (OSError, NotImplementedError):
        pytest.skip("this platform cannot create symlinks here")
    (outside / "rollout-x.jsonl").write_text(_event(NOW, 98.0, 98.0) + "\n")
    collector, _ = _collector(tmp_path, sessions)
    report = await collector.run_once()
    assert report is not None and report.outcome == "completed"
    assert report.files_scanned == 1 and report.files_not_regular == 1
    assert [r[1] for r in _rows(tmp_path)] == [10.0, 1.0]


async def test_malformed_numbers_are_counted_and_keep_valid_candidates(tmp_path: Path) -> None:
    sessions = tmp_path / "sessions"
    good = _event(NOW - timedelta(minutes=20), 40.0, 5.0)
    later = "2026-12-17T11:50:00Z"
    _write(sessions, "rollout-a.jsonl", [
        good,
        # year 10000 reset; overflowing exponent; huge int; fractional window
        _line(later, {"used_percent": 1, "window_minutes": 300, "resets_at": 253402300800}),
        _line(later, {"used_percent": 1, "window_minutes": 300, "resets_at": 1e999}),
        _line(later, {"used_percent": 1, "window_minutes": 300, "resets_at": 10**400}),
        _line(later, {"used_percent": 1e999, "window_minutes": 300, "resets_at": RESETS_5H}),
        _line(later, {"used_percent": 1, "window_minutes": 1e999, "resets_at": RESETS_5H}),
        _line(later, {"used_percent": 1, "window_minutes": 300.9, "resets_at": RESETS_5H}),
        _line(later, {"used_percent": 1, "window_minutes": 300, "resets_in_seconds": 1e300}),
    ])
    collector, _ = _collector(tmp_path, sessions)
    report = await collector.run_once()
    assert report is not None and report.outcome == "completed"
    assert report.events_schema_mismatch == 7
    assert [r[1] for r in _rows(tmp_path)] == [40.0, 5.0]


async def test_future_and_inconsistent_events_do_not_displace_a_usable_one(
    tmp_path: Path,
) -> None:
    sessions = tmp_path / "sessions"
    usable = _line("2026-12-17T11:50:00Z", {
        "used_percent": 40, "window_minutes": 300,
        "resets_at": int(datetime(2026, 12, 17, 14, 0, tzinfo=UTC).timestamp())})
    reset_before = _line("2026-12-17T11:55:00Z", {
        "used_percent": 90, "window_minutes": 300,
        "resets_at": int(datetime(2026, 12, 17, 11, 54, tzinfo=UTC).timestamp())})
    future = _line("2026-12-17T12:30:00Z", {
        "used_percent": 70, "window_minutes": 300, "resets_at": RESETS_5H})
    _write(sessions, "rollout-a.jsonl", [usable, reset_before, future])
    collector, _ = _collector(tmp_path, sessions)
    report = await collector.run_once()
    assert report is not None and report.outcome == "completed"
    assert (report.events_temporal_invalid, report.events_future) == (1, 1)
    assert _rows(tmp_path) == [
        ("5h", 40.0, "2026-12-17T11:50:00Z", None, "codex_rollout", "ok")]


async def test_sub_second_order_wins_across_files(tmp_path: Path) -> None:
    sessions = tmp_path / "sessions"
    entry = {"window_minutes": 300, "resets_at": RESETS_5H}
    # lexically first file holds the later event
    _write(sessions, "rollout-a.jsonl",
           [_line("2026-12-17T11:59:59.900Z", {**entry, "used_percent": 61})])
    _write(sessions, "rollout-z.jsonl",
           [_line("2026-12-17T11:59:59.100Z", {**entry, "used_percent": 60})])
    collector, _ = _collector(tmp_path, sessions)
    await collector.run_once()
    assert _rows(tmp_path) == [
        ("5h", 61.0, "2026-12-17T11:59:59Z", None, "codex_rollout", "ok")]


def test_scan_stops_when_told(tmp_path: Path) -> None:
    sessions = tmp_path / "sessions"
    _write(sessions, "rollout-a.jsonl", [_event(NOW, 1.0, 1.0)])
    stop = threading.Event()
    stop.set()
    with pytest.raises(ScanStoppedError):
        scan_sessions(sessions, now=NOW, deadline=time.monotonic() + 60, stop=stop)


def test_long_line_is_dropped_and_streaming_keeps_offsets(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(qc, "READ_CHUNK_BYTES", 7)
    monkeypatch.setattr(qc, "MAX_LINE_BYTES", 300)
    sessions = tmp_path / "sessions"
    first = _event(NOW - timedelta(minutes=5), 20.0, 2.0)
    _write(sessions, "rollout-a.jsonl", ["x" * 1000, first])
    result = scan_sessions(sessions, now=NOW, deadline=time.monotonic() + 60)
    assert result.lines_oversize == 1 and result.partial_lines_skipped == 0
    assert result.latest["5h"].used_percent == 20.0
    assert result.latest["5h"].order == ("2026/12/17/rollout-a.jsonl", 1001)


async def test_timeout_keeps_the_lease_until_the_worker_ends(tmp_path: Path) -> None:
    release = threading.Event()
    entered = threading.Event()

    def _stuck(*_a: Any, **_k: Any) -> ScanResult:
        entered.set()
        release.wait(10)  # ignores the stop signal: a blocked syscall
        return ScanResult()

    collector, store = _collector(tmp_path, tmp_path, timeout=0.2, scan=_stuck)
    run = asyncio.create_task(collector.run_once())
    await asyncio.sleep(0.5)  # well past the limit
    assert entered.is_set() and not run.done()
    other, _ = _collector(tmp_path, tmp_path)
    assert await other.run_once() is None  # the lease is still held: no overlap
    release.set()
    report = await asyncio.wait_for(run, timeout=10)
    assert report is not None and report.outcome == "timeout"
    assert await store.lock_expiry(qc.LOCK_NAME) is None  # released only now


async def test_timeout_reports_the_progress_made(tmp_path: Path) -> None:
    def _partial(*_a: Any, stop: threading.Event, result: ScanResult, **_k: Any) -> ScanResult:
        result.files_scanned = 500
        result.bytes_scanned = 123456
        stop.wait(10)
        raise ScanStoppedError

    collector, _ = _collector(tmp_path, tmp_path, timeout=0.2, scan=_partial)
    with structlog.testing.capture_logs() as logs:
        report = await collector.run_once()
    assert report is not None and report.outcome == "timeout"
    assert (report.files_scanned, report.bytes_scanned) == (500, 123456)
    runs = [e for e in logs if e["event"] == "quota collector run"]
    assert len(runs) == 1 and runs[0]["files_scanned"] == 500


async def test_cancel_during_insert_logs_one_aborted_report(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    sessions = tmp_path / "sessions"
    _write(sessions, "rollout-a.jsonl", [_event(NOW - timedelta(minutes=3), 50.0, 9.0)])
    collector, store = _collector(tmp_path, sessions)
    inserting = asyncio.Event()

    async def _hang(_samples: Any) -> int:
        inserting.set()
        await asyncio.sleep(60)
        return 0

    monkeypatch.setattr(store, "insert_samples", _hang)
    with structlog.testing.capture_logs() as logs:
        run = asyncio.create_task(collector.run_once())
        await asyncio.wait_for(inserting.wait(), timeout=10)
        run.cancel()
        with pytest.raises(asyncio.CancelledError):
            await run
    runs = [e for e in logs if e["event"] == "quota collector run"]
    assert len(runs) == 1
    assert runs[0]["outcome"] == "aborted" and runs[0]["files_scanned"] == 1
    assert await store.lock_expiry(qc.LOCK_NAME) is None


async def test_cancel_with_a_stuck_worker_keeps_the_lease(tmp_path: Path) -> None:
    release = threading.Event()

    def _stuck(*_a: Any, **_k: Any) -> ScanResult:
        release.wait(10)
        return ScanResult()

    store = QuotaSampleStore(str(tmp_path / "m.db"))
    config = CollectorConfig(sessions_dir=tmp_path, quota_target="codex-pro-main",
                             host="services", run_timeout_seconds=30)
    collector = CodexRolloutCollector(config, store, scan=_stuck, shutdown_grace=0.1)
    run = asyncio.create_task(collector.run_once())
    await asyncio.sleep(0.2)
    run.cancel()
    with pytest.raises(asyncio.CancelledError):
        await run
    assert await store.lock_expiry(qc.LOCK_NAME) is not None  # not released
    assert await collector.run_once() is None  # worker_outstanding
    release.set()
    await asyncio.sleep(0.3)


async def test_scheduled_mode_collects_then_reports_and_survives_a_report_failure(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    sessions = tmp_path / "sessions"
    _write(sessions, "rollout-a.jsonl", [_event(datetime.now(UTC), 5.0, 1.0)])
    settings = _settings(
        tmp_path, quota_observe_codex_mode="scheduled",
        quota_observe_codex_sessions_dir=str(sessions),
    )
    real_sleep = asyncio.sleep

    async def _fast(_interval: float) -> None:
        await real_sleep(0.01)

    monkeypatch.setattr(qc, "_sleep", _fast)
    events: list[str] = []
    real_run = CodexRolloutCollector.run_once

    async def _run(self: CodexRolloutCollector) -> Any:
        events.append("collect")
        return await real_run(self)

    async def _report(store: QuotaSampleStore, s: Any) -> Any:
        events.append("report")
        if events.count("report") == 1:
            raise RuntimeError("report failed")
        written = await _real_write_due_report(store, s)
        events.append("report_written")
        return written

    monkeypatch.setattr(CodexRolloutCollector, "run_once", _run)
    monkeypatch.setattr("magickit.core.quota_daily_report.write_due_report", _report)
    task = start_quota_observe(settings)
    assert task is not None
    try:
        for _ in range(500):
            if "report_written" in events:
                break
            await real_sleep(0.01)
    finally:
        task.cancel()
        await asyncio.gather(task, return_exceptions=True)
    assert events[:5] == ["collect", "report", "collect", "report", "report_written"]
    store = QuotaSampleStore(settings.db_path)
    assert await store.count_samples() == 2
    yesterday = (datetime.now(UTC) - timedelta(days=1)).date().isoformat()
    assert await store.has_report(yesterday)


@pytest.mark.parametrize(
    "overrides",
    [
        {"quota_observe_codex_quota_target": "someone@example.com"},
        {"quota_observe_codex_quota_target": "/home/user/.codex"},
        {"quota_observe_host": "production.internal.example"},
        {"quota_observe_host": "192.168.1.10"},
        {"quota_observe_codex_mode": "scheduled",
         "quota_observe_claude_quota_target": "someone@example.com"},
        {"quota_observe_codex_mode": "scheduled",
         "quota_observe_claude_quota_target": "codex-pro-main"},
    ],
)
async def test_bad_labels_disable_the_collector_without_logging_them(
    tmp_path: Path, overrides: dict[str, str]
) -> None:
    sessions = tmp_path / "sessions"
    _write(sessions, "rollout-a.jsonl", [_event(datetime.now(UTC), 5.0, 1.0)])
    kw: dict[str, Any] = {"quota_observe_codex_mode": "once",
                          "quota_observe_codex_sessions_dir": str(sessions)}
    kw.update(overrides)
    settings = _settings(tmp_path, **kw)
    with structlog.testing.capture_logs() as logs:
        assert start_quota_observe(settings) is None
    await asyncio.sleep(0)
    assert not (tmp_path / "db").exists()
    dumped = repr(logs)
    for value in overrides.values():
        if value not in ("scheduled", "codex-pro-main"):
            assert value not in dumped
    assert any(e.get("reason") in ("label_not_approved", "ambiguous_targets") for e in logs)
