"""Daily report over ``quota_samples`` (stage 1, descriptive statistics only).

Thread: spirrow-magickit/T-quota-samples-codex-collector (msg-2950: "日報：
Magickit の中のジョブとして作る。集計の代表時刻は区間の終わり"). Definitions
from spirrow-mindwire msg-12338 Obj-1-4 / Obj-1-6, msg-12340 Obj-2-3 / Obj-2-4,
msg-12342 Obj-3-1, msg-12347 Obj-5-3, msg-12512 §2.

**Intervals**: 96 fifteen-minute intervals per UTC day. Each interval is judged
at its END ``t``. For each slot (system x window) the valid observation at
``t`` is the latest ``ok`` row with

- ``observed_at <= t`` and ``t - observed_at <= 30 min``,
- ``t < resets_at``,
- ``collected_at <= t`` (collector clock: an approximation, msg-12342 Obj-3-1).

Rows with ``observed_at`` null (C1, msg-12347 Obj-5-3) never count. A row
counts for a system only if its ``source`` is one of that system's sources
(:data:`SYSTEM_SOURCES`): a target label says which quota, the source says
which system observed it, so rows stored under a label that later moves to the
other system cannot count for it.

**Output** (numbers and codes only): per slot the observed / unknown interval
counts, the intervals at or above the 75 % reference line, and the observed
maximum; the intervals where all slots were observed at once; the intervals
where both systems were at or above the line at once; and the verdict
``sufficient`` only if every slot and the all-slots ratio reach 70 %, else
``insufficient_material``. No dry-run swap decision (msg-12338 Obj-1-6), no
interval deltas (msg-12340 Obj-2-4).
"""

from __future__ import annotations

from datetime import UTC, date, datetime, time, timedelta
from typing import Any

from magickit.core.quota_samples import (
    WINDOW_ORDER,
    QuotaSampleStore,
    is_quota_target_label,
    parse_iso_z,
)
from magickit.utils.logging import get_logger

logger = get_logger(__name__)

INTERVAL = timedelta(minutes=15)
FRESHNESS = timedelta(minutes=30)
REFERENCE_LINE_PERCENT = 75.0
SUFFICIENCY_RATIO = 0.70
WINDOWS = WINDOW_ORDER  # the one definition, in quota_samples

#: Which sources may count for which system (``quota_samples.SOURCES``,
#: msg-12336 §1.2). A system not listed has no source and is always absent.
#: Pinned by ``tests/unit/test_quota_daily_report.py::
#: test_codex_rows_under_a_claude_label_never_count_for_claude``.
SYSTEM_SOURCES: dict[str, frozenset[str]] = {
    "codex": frozenset({"codex_rollout"}),
    "claude": frozenset({"sdk_event", "statusline"}),
}

#: Fixed caveats carried by every report, as codes (msg-12340 Obj-2-2,
#: msg-12342 Obj-3-1 / Obj-3-3).
CONSTRAINTS = (
    "latest_value_sample_every_run_gaps_possible",
    "collected_at_is_collector_clock_approximation",
    "file_mtime_and_event_time_may_differ",
)


def _valid_at(rows: list[dict[str, Any]], t: datetime) -> dict[str, Any] | None:
    best: dict[str, Any] | None = None
    best_obs: datetime | None = None
    for row in rows:
        if row["result_code"] != "ok" or row["used_percent"] is None:
            continue
        observed = parse_iso_z(row["observed_at"])
        resets = parse_iso_z(row["resets_at"])
        collected = parse_iso_z(row["collected_at"])
        if observed is None or resets is None or collected is None:
            continue
        if observed > t or t - observed > FRESHNESS or not t < resets or collected > t:
            continue
        if best_obs is None or observed > best_obs:
            best, best_obs = row, observed
    return best


def build_daily_report(
    rows: list[dict[str, Any]],
    *,
    day: date,
    targets: dict[str, str],
    codex_target_provisional: bool = True,
) -> dict[str, Any]:
    """Aggregate one UTC day. ``targets`` maps system (``codex``/``claude``) to quota_target.

    Raises:
        ValueError: a target is not an approved logical name, or two systems
            share one target (one system's rows would count for both). The
            message never carries the value. Pinned by
            ``tests/unit/test_quota_daily_report.py::
            test_shared_or_bad_targets_are_refused``.
    """
    if not all(is_quota_target_label(t) for t in targets.values()):
        raise ValueError("quota target is not an approved logical name")
    if len(set(targets.values())) != len(targets):
        raise ValueError("two systems share one quota target")
    start = datetime.combine(day, time(0), UTC)
    ends = [start + INTERVAL * (k + 1) for k in range(96)]
    by_slot: dict[tuple[str, str], list[dict[str, Any]]] = {}
    for system, target in targets.items():
        sources = SYSTEM_SOURCES.get(system, frozenset())
        for window in WINDOWS:
            by_slot[(system, window)] = [
                r
                for r in rows
                if r["quota_target"] == target
                and r["window"] == window
                and r.get("source") in sources
            ]

    slots: list[dict[str, Any]] = []
    observed_counts = {key: 0 for key in by_slot}
    over_counts = {key: 0 for key in by_slot}
    maxima: dict[tuple[str, str], float | None] = {key: None for key in by_slot}
    all_observed = 0
    both_over = 0
    for t in ends:
        all_here = True
        over_system: dict[str, bool] = {s: False for s in targets}
        for key, slot_rows in by_slot.items():
            row = _valid_at(slot_rows, t)
            if row is None:
                all_here = False
                continue
            pct = float(row["used_percent"])
            observed_counts[key] += 1
            prev = maxima[key]
            maxima[key] = pct if prev is None else max(prev, pct)
            if pct >= REFERENCE_LINE_PERCENT:
                over_counts[key] += 1
                over_system[key[0]] = True
        if all_here and by_slot:
            all_observed += 1
        if len(targets) >= 2 and all(over_system.values()):
            both_over += 1

    n = len(ends)
    for (system, window), _ in by_slot.items():
        key = (system, window)
        slots.append(
            {
                "system": system,
                "quota_target": targets[system],
                "window": window,
                "observed_intervals": observed_counts[key],
                "unknown_intervals": n - observed_counts[key],
                "observed_ratio": round(observed_counts[key] / n, 4),
                "over_reference_intervals": over_counts[key],
                "observed_max_percent": maxima[key],
            }
        )
    all_ratio = round(all_observed / n, 4)
    sufficient = all(s["observed_ratio"] >= SUFFICIENCY_RATIO for s in slots) and (
        all_ratio >= SUFFICIENCY_RATIO
    )
    claude_present = any(
        s["observed_intervals"] > 0 for s in slots if s["system"] == "claude"
    )
    return {
        "report_date": day.isoformat(),
        "interval_minutes": 15,
        "intervals": n,
        "freshness_minutes": 30,
        "reference_line_percent": REFERENCE_LINE_PERCENT,
        "sufficiency_ratio": SUFFICIENCY_RATIO,
        "slots": slots,
        "all_slots_observed_intervals": all_observed,
        "all_slots_observed_ratio": all_ratio,
        "both_systems_over_reference_intervals": both_over,
        "verdict": "sufficient" if sufficient else "insufficient_material",
        "claude_formal_observation": "present" if claude_present else "absent",
        "codex_target_provisional": codex_target_provisional,
        "constraints": list(CONSTRAINTS),
    }


async def write_due_report(
    store: QuotaSampleStore, settings: Any, *, now: datetime | None = None
) -> dict[str, Any] | None:
    """Write yesterday's (UTC) report if it is not stored yet. Returns it, or ``None``."""
    now = now or datetime.now(UTC)
    day = (now.astimezone(UTC) - timedelta(days=1)).date()
    key = day.isoformat()
    if await store.has_report(key):
        return None
    start = datetime.combine(day, time(0), UTC)
    rows = await store.fetch_samples(
        observed_from=start - FRESHNESS, observed_to=start + timedelta(days=1)
    )
    report = build_daily_report(
        rows,
        day=day,
        targets={
            "codex": settings.quota_observe_codex_quota_target,
            "claude": settings.quota_observe_claude_quota_target,
        },
        codex_target_provisional=bool(settings.quota_observe_codex_target_provisional),
    )
    if await store.save_report(key, report):
        logger.info(
            "quota daily report",
            report_date=key,
            verdict=report["verdict"],
            all_slots_observed_ratio=report["all_slots_observed_ratio"],
            claude_formal_observation=report["claude_formal_observation"],
        )
        return report
    return None


__all__ = ["CONSTRAINTS", "SYSTEM_SOURCES", "build_daily_report", "write_due_report"]
