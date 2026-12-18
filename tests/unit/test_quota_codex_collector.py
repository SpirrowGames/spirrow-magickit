"""Codex rollout collector (thread T-quota-samples-codex-collector, msg-2950).

Uses mock rollout logs only: the real log's presence and readability on the
services host is check 4, done by a person after merge (msg-2957 / msg-2959 /
msg-2961), and nothing here opens a real log.
"""

from __future__ import annotations

import asyncio
import json
import os
import sqlite3
import time
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import pytest

from magickit.config import Settings
from magickit.core import quota_codex_collector as qc
from magickit.core.quota_codex_collector import (
    CodexRolloutCollector,
    CollectorConfig,
    ScanResult,
    ScanTimeoutError,
    collect_forever,
    scan_sessions,
    start_quota_observe,
)
from magickit.core.quota_samples import QuotaSampleStore

NOW = datetime(2026, 12, 17, 12, 0, tzinfo=UTC)
RESETS_5H = int((NOW + timedelta(hours=2)).timestamp())
RESETS_7D = int((NOW + timedelta(days=3)).timestamp())


def _event(ts: datetime, p5: float, p7: float, **extra: Any) -> str:
    payload: dict[str, Any] = {
        "type": "token_count",
        "info": None,
        "rate_limits": {
            "primary": {"used_percent": p5, "window_minutes": 300, "resets_at": RESETS_5H},
            "secondary": {"used_percent": p7, "window_minutes": 10080, "resets_at": RESETS_7D},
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
    real_open = Path.open

    def _open(self: Path, *a: Any, **k: Any) -> Any:
        if self.name == "rollout-b.jsonl":
            raise PermissionError("denied")
        return real_open(self, *a, **k)

    monkeypatch.setattr(Path, "open", _open)
    collector, _ = _collector(tmp_path, sessions)
    report = await collector.run_once()
    assert report is not None
    assert (report.outcome, report.files_unreadable, report.error_type) == (
        "failed", 1, "scan_incomplete")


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


def test_mcp_server_does_not_start_the_collector() -> None:
    src = Path(__file__).parents[2] / "src" / "magickit" / "mcp_server.py"
    assert "quota" not in src.read_text(encoding="utf-8")
