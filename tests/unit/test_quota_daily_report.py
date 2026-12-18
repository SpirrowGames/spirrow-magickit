"""Daily report over ``quota_samples`` (thread T-quota-samples-codex-collector msg-2950).

Definitions pinned here: judged at each interval's end ``t``; valid = latest
``ok`` row with observed_at <= t, t - observed_at <= 30 min, t < resets_at,
collected_at <= t (spirrow-mindwire msg-12340 Obj-2-3).
"""

from __future__ import annotations

from datetime import UTC, date, datetime, timedelta
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from magickit.core.quota_daily_report import build_daily_report, write_due_report
from magickit.core.quota_samples import QuotaSample, QuotaSampleStore

DAY = date(2026, 12, 17)
D0 = datetime(2026, 12, 17, tzinfo=UTC)
TARGETS = {"codex": "codex-pro-main", "claude": "claude-max-main"}


def _row(target: str, window: str, observed: datetime, pct: float, **kw: Any) -> dict[str, Any]:
    z = lambda d: None if d is None else d.strftime("%Y-%m-%dT%H:%M:%SZ")  # noqa: E731
    return {
        "quota_target": target,
        "window": window,
        "used_percent": pct,
        "observed_at": z(observed),
        "collected_at": z(kw.get("collected", observed)),
        "resets_at": z(kw.get("resets", observed + timedelta(days=2))),
        "result_code": kw.get("code", "ok"),
        "source": kw.get(
            "source", "codex_rollout" if target.startswith("codex") else "statusline"
        ),
    }


def _slot(report: dict[str, Any], system: str, window: str) -> dict[str, Any]:
    return next(s for s in report["slots"] if s["system"] == system and s["window"] == window)


def _every_15(target: str, window: str, pct: float) -> list[dict[str, Any]]:
    return [_row(target, window, D0 + timedelta(minutes=15 * k), pct) for k in range(97)]


def test_fully_observed_codex_and_absent_claude_is_insufficient() -> None:
    rows = _every_15("codex-pro-main", "5h", 80.0) + _every_15("codex-pro-main", "7d", 20.0)
    report = build_daily_report(rows, day=DAY, targets=TARGETS)
    assert report["intervals"] == 96
    assert _slot(report, "codex", "5h")["observed_intervals"] == 96
    assert _slot(report, "codex", "5h")["over_reference_intervals"] == 96
    assert _slot(report, "codex", "5h")["observed_max_percent"] == 80.0
    assert _slot(report, "codex", "7d")["over_reference_intervals"] == 0
    assert _slot(report, "claude", "5h")["unknown_intervals"] == 96
    assert report["all_slots_observed_intervals"] == 0
    assert report["both_systems_over_reference_intervals"] == 0
    assert report["claude_formal_observation"] == "absent"
    assert report["verdict"] == "insufficient_material"
    assert report["codex_target_provisional"] is True


def test_all_four_slots_observed_is_sufficient_and_both_over_counts() -> None:
    rows = []
    for target in TARGETS.values():
        rows += _every_15(target, "5h", 76.0) + _every_15(target, "7d", 10.0)
    report = build_daily_report(rows, day=DAY, targets=TARGETS)
    assert report["all_slots_observed_ratio"] == 1.0
    assert report["both_systems_over_reference_intervals"] == 96
    assert report["verdict"] == "sufficient"


def test_validity_rules_at_interval_end() -> None:
    t = D0 + timedelta(minutes=15)  # first interval's end
    rows = [
        # stale at t: observed 31 min before t
        _row("codex-pro-main", "5h", t - timedelta(minutes=31), 50.0),
        # collected after t: not visible at t
        _row("codex-pro-main", "7d", t - timedelta(minutes=1), 50.0,
             collected=t + timedelta(seconds=1)),
    ]
    report = build_daily_report(rows, day=DAY, targets={"codex": "codex-pro-main"})
    assert _slot(report, "codex", "5h")["observed_intervals"] == 0  # stale from the start
    # 7d row: invisible at t (collected later), valid at t+15, stale at t+30.
    assert _slot(report, "codex", "7d")["observed_intervals"] == 1

    reset_rows = [_row("codex-pro-main", "5h", t - timedelta(minutes=5), 50.0, resets=t)]
    rep2 = build_daily_report(reset_rows, day=DAY, targets={"codex": "codex-pro-main"})
    assert _slot(rep2, "codex", "5h")["observed_intervals"] == 0  # t == resets_at: invalid

    bad = [_row("codex-pro-main", "5h", t, 50.0, code="schema_mismatch")]
    rep3 = build_daily_report(bad, day=DAY, targets={"codex": "codex-pro-main"})
    assert _slot(rep3, "codex", "5h")["observed_intervals"] == 0


async def test_write_due_report_once_per_day(tmp_path: Path) -> None:
    store = QuotaSampleStore(str(tmp_path / "m.db"))
    await store.insert_samples([
        QuotaSample(
            quota_target="codex-pro-main", window="5h", event_hash=f"{k:064x}",
            used_percent=10.0, resets_at=D0 + timedelta(days=1),
            observed_at=D0 + timedelta(minutes=15 * k),
            collected_at=D0 + timedelta(minutes=15 * k), received_at=None,
            source="codex_rollout", host="services", result_code="ok",
        )
        for k in range(4)
    ])
    settings = SimpleNamespace(
        quota_observe_codex_quota_target="codex-pro-main",
        quota_observe_claude_quota_target="claude-max-main",
        quota_observe_codex_target_provisional=True,
    )
    now = D0 + timedelta(days=1, hours=1)
    report = await write_due_report(store, settings, now=now)
    assert report is not None and report["report_date"] == "2026-12-17"
    # ends 00:15..01:15: the 00:45 row stays fresh through 01:15 (30 min).
    assert _slot(report, "codex", "5h")["observed_intervals"] == 5
    assert await write_due_report(store, settings, now=now) is None
    assert (await store.read_report("2026-12-17"))["verdict"] == "insufficient_material"


@pytest.mark.parametrize(
    "targets",
    [
        {"codex": "codex-pro-main", "claude": "codex-pro-main"},
        {"codex": "codex-pro-main", "claude": "someone@example.com"},
        {"codex": "/home/user/.codex", "claude": "claude-max-main"},
    ],
)
def test_shared_or_bad_targets_are_refused(targets: dict[str, str]) -> None:
    # Codex-only rows under a shared target would otherwise fill the Claude slots too.
    rows = _every_15("codex-pro-main", "5h", 80.0) + _every_15("codex-pro-main", "7d", 80.0)
    with pytest.raises(ValueError) as info:
        build_daily_report(rows, day=DAY, targets=targets)
    for value in targets.values():
        if value != "codex-pro-main" and value != "claude-max-main":
            assert value not in str(info.value)


async def test_write_due_report_with_shared_targets_stores_nothing(tmp_path: Path) -> None:
    store = QuotaSampleStore(str(tmp_path / "m.db"))
    settings = SimpleNamespace(
        quota_observe_codex_quota_target="codex-pro-main",
        quota_observe_claude_quota_target="codex-pro-main",
        quota_observe_codex_target_provisional=True,
    )
    with pytest.raises(ValueError):
        await write_due_report(store, settings, now=D0 + timedelta(days=1, hours=1))
    assert await store.read_report("2026-12-17") is None


def test_codex_rows_under_a_claude_label_never_count_for_claude() -> None:
    """A ``once`` run stored Codex rows under ``claude-max-main``; the targets
    then moved. Those rows are Codex's observations and never Claude's."""
    rows = []
    for window in ("5h", "7d"):
        rows += _every_15("codex-pro-main", window, 80.0)
        rows += [
            {**r, "source": "codex_rollout"} for r in _every_15("claude-max-main", window, 80.0)
        ]
    report = build_daily_report(rows, day=DAY, targets=TARGETS)
    assert report["claude_formal_observation"] == "absent"
    assert _slot(report, "claude", "5h")["observed_intervals"] == 0
    assert report["verdict"] == "insufficient_material"
    assert report["both_systems_over_reference_intervals"] == 0
    # and a Claude source under the Codex label never counts for Codex
    claude_rows = [{**r, "source": "statusline"} for r in _every_15("codex-pro-main", "5h", 9.0)]
    rep = build_daily_report(claude_rows, day=DAY, targets=TARGETS)
    assert _slot(rep, "codex", "5h")["observed_intervals"] == 0
