"""The 停止（stall ledger） section of the やること board.

Thread spirrow-mindwire/T-unified-stop-watchdog. The section lists what the
stall ledger PUT to ``/v1/stops/{host}`` and nothing else. Pinned here:

- stops are grouped by ``reason``; thread units link to the thread page, PR
  units to GitHub, other kinds stay plain;
- a host whose last report is older than ``stale_after_seconds`` gets the red
  banner (that is how a whole-host outage of the sender becomes visible);
- no report ever → a neutral line, never an empty section;
- an unreadable store says so, never 0.
"""

from __future__ import annotations

from datetime import datetime, timedelta
from typing import Any
from unittest.mock import patch

import httpx
import pytest

from magickit.core import board_lanes
from magickit.core.stop_ledger import StopLedgerStore
from magickit.main import create_app
from magickit.web import board
from tests.unit.test_board import (
    NOW,
    _adapter,
    _collect,
    _FrozenClock,
    _no_deploys,
    _settings,
)

HOST = "sg-tomtebo-01"
STALE = 2700


@pytest.fixture(autouse=True)
def _one_clock(monkeypatch):
    monkeypatch.setattr(board, "datetime", _FrozenClock)
    monkeypatch.setattr(board_lanes, "datetime", _FrozenClock)


def _iso(value: datetime) -> str:
    return value.isoformat().replace("+00:00", "Z")


def _stop(
    unit: str, *, hours: float = 3, reason: str = "no motion", next_=None, step=None
):
    row = {
        "unit": unit,
        "since": _iso(NOW - timedelta(hours=hours)),
        "next": next_,
        "reason": reason,
    }
    if step is not None:
        row["next_action"] = step
    return row


async def _report(
    db_path,
    stops: list[dict[str, Any]],
    *,
    host: str = HOST,
    received: datetime = NOW,
    blind: list[dict[str, Any]] | None = None,
):
    store = StopLedgerStore(db_path, clock=lambda: received)
    await store.replace(
        host,
        {
            "schema": 1,
            "generated_at": _iso(received),
            "stale_after_seconds": STALE,
            "stops": stops,
            "blind": blind or [],
        },
    )


def _host(context, host: str = HOST) -> board.StopHost:
    return next(h for h in context["stops"]["hosts"] if h.host == host)


# --- collect ------------------------------------------------------------------


@pytest.mark.asyncio
async def test_never_reported_is_an_empty_host_list_not_an_error(temp_db_path, monkeypatch):
    _no_deploys(monkeypatch)
    context = await _collect(_adapter(), _settings(temp_db_path))

    assert context["stops"]["error"] is None
    assert context["stops"]["hosts"] == []
    assert context["stops"]["total"] == 0


@pytest.mark.asyncio
async def test_stops_are_grouped_by_reason_oldest_first(temp_db_path, monkeypatch):
    _no_deploys(monkeypatch)
    await _report(
        temp_db_path,
        [
            _stop("thread:p/T-new", hours=2, reason="no motion"),
            _stop("pr:o/r#7", hours=10, reason="gate pending"),
            _stop("thread:p/T-old", hours=30, reason="no motion"),
            _stop("conductor:x", hours=1, reason=""),
        ],
    )

    context = await _collect(_adapter(), _settings(temp_db_path))

    host = _host(context)
    assert host.total == 4
    assert context["stops"]["total"] == 4
    # Groups ordered by their oldest stop; rows inside oldest first.
    assert [g.reason for g in host.groups] == ["no motion", "gate pending", ""]
    assert [r.unit for r in host.groups[0].rows] == ["thread:p/T-old", "thread:p/T-new"]
    assert host.stale is False
    assert host.stale_banner is None


@pytest.mark.asyncio
async def test_unit_links_by_kind(temp_db_path, monkeypatch):
    _no_deploys(monkeypatch)
    await _report(
        temp_db_path,
        [
            _stop("thread:spirrow-x/T-y", next_="Bohr"),
            _stop("pr:SpirrowGames/magickit#42"),
            _stop("quarantine:spirrow-x/T-z"),
            _stop("conductor:spirrow-x"),
            _stop("thread:bad project/T-1"),
            _stop("pr:not-a-pr"),
            _stop("no-kind-at-all"),
        ],
    )

    context = await _collect(_adapter(), _settings(temp_db_path))

    rows = {r.unit: r for g in _host(context).groups for r in g.rows}
    thread = rows["thread:spirrow-x/T-y"]
    assert thread.href == "/ui/projects/spirrow-x/threads/T-y"
    assert thread.external is False
    assert thread.next == "Bohr"
    pr = rows["pr:SpirrowGames/magickit#42"]
    assert pr.href == "https://github.com/SpirrowGames/magickit/pull/42"
    assert pr.external is True
    assert pr.next is None
    for plain in (
        "quarantine:spirrow-x/T-z",
        "conductor:spirrow-x",
        "thread:bad project/T-1",
        "pr:not-a-pr",
        "no-kind-at-all",
    ):
        assert rows[plain].href is None, plain


def test_age_is_hours_below_48h_and_days_from_48h():
    assert board.stop_age(NOW - timedelta(minutes=10), NOW) == "1時間未満"
    assert board.stop_age(NOW - timedelta(hours=5, minutes=59), NOW) == "5時間"
    assert board.stop_age(NOW - timedelta(hours=47, minutes=59), NOW) == "47時間"
    assert board.stop_age(NOW - timedelta(hours=48), NOW) == "2日"
    assert board.stop_age(NOW - timedelta(days=9, hours=23), NOW) == "9日"
    assert board.stop_age(None, NOW) == "経過不明"


@pytest.mark.asyncio
async def test_stale_banner_only_past_stale_after_seconds(temp_db_path, monkeypatch):
    _no_deploys(monkeypatch)
    await _report(temp_db_path, [], host="edge", received=NOW - timedelta(seconds=STALE))
    await _report(temp_db_path, [], host="late", received=NOW - timedelta(seconds=STALE + 1))
    await _report(temp_db_path, [], host="dead", received=NOW - timedelta(minutes=125))

    context = await _collect(_adapter(), _settings(temp_db_path))

    assert _host(context, "edge").stale is False  # strict ">"
    assert _host(context, "late").stale is True
    dead = _host(context, "dead")
    assert dead.stale is True
    assert dead.stale_banner == (
        "dead からの停止監視の報告が 125 分途絶えています。"
        "ホストが止まっているか、stall-ledger が動いていません。"
    )


@pytest.mark.asyncio
async def test_an_unreadable_store_is_not_shown_as_zero(temp_db_path, monkeypatch):
    _no_deploys(monkeypatch)

    async def _boom(self):
        raise RuntimeError("db locked")

    monkeypatch.setattr(StopLedgerStore, "read_snapshot", _boom)
    context = await _collect(_adapter(), _settings(temp_db_path))

    assert context["stops"]["error"] == "db locked"
    assert context["stops"]["hosts"] == []
    assert context["stops"]["total"] is None
    assert any("停止の一覧が読めません" in n for n in context["notices"])


# --- rendering -------------------------------------------------------------


async def _render(temp_db_path, adapter) -> str:
    settings = _settings(temp_db_path)
    app = create_app()
    with (
        patch.object(board, "get_settings", return_value=settings),
        patch.object(board, "ChatroomAdapter", return_value=adapter),
    ):
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app), base_url="http://test"
        ) as client:
            return (await client.get("/dashboard/decisions/_board")).text


@pytest.mark.asyncio
async def test_the_fragment_renders_never_reported(temp_db_path, monkeypatch):
    _no_deploys(monkeypatch)
    html = await _render(temp_db_path, _adapter())

    assert "停止（stall ledger）" in html
    assert board.STOPS_NEVER_REPORTED in html
    assert "途絶えています" not in html


@pytest.mark.asyncio
async def test_the_fragment_renders_groups_links_blind_and_counts(temp_db_path, monkeypatch):
    _no_deploys(monkeypatch)
    await _report(
        temp_db_path,
        [
            _stop("thread:spirrow-x/T-y", hours=50, reason="no motion", next_="Bohr"),
            _stop("pr:SpirrowGames/magickit#42", hours=5, reason="gate pending"),
        ],
        blind=[
            {
                "source": "chatroom:spirrow-x",
                "outcome": "http_error",
                "since": _iso(NOW - timedelta(minutes=30)),
            }
        ],
    )

    html = await _render(temp_db_path, _adapter())

    assert "理由: no motion" in html
    assert "理由: gate pending" in html
    assert 'href="/ui/projects/spirrow-x/threads/T-y"' in html
    assert 'href="https://github.com/SpirrowGames/magickit/pull/42"' in html
    assert "次: Bohr" in html
    assert "2日" in html and "5時間" in html
    assert "監視の入力を読めていません" in html
    assert "chatroom:spirrow-x" in html and "http_error" in html
    assert "停止 <strong>2</strong> 件" in html
    assert board.STOPS_NEVER_REPORTED not in html
    # The section sits above the kanban columns.
    assert html.index("停止（stall ledger）") < html.index("board-columns")


@pytest.mark.asyncio
async def test_the_fragment_renders_the_stale_banner_with_last_received(temp_db_path, monkeypatch):
    _no_deploys(monkeypatch)
    received = NOW - timedelta(hours=1)
    await _report(temp_db_path, [_stop("thread:p/T-1")], received=received)

    html = await _render(temp_db_path, _adapter())

    assert (
        f"{HOST} からの停止監視の報告が 60 分途絶えています。"
        "ホストが止まっているか、stall-ledger が動いていません。"
    ) in html
    assert "alert-error board-stops-stale" in html
    assert "最終受信 " + received.strftime("%Y-%m-%d %H:%M:%SZ") in html


@pytest.mark.asyncio
async def test_the_fragment_renders_an_unreadable_store(temp_db_path, monkeypatch):
    _no_deploys(monkeypatch)

    async def _boom(self):
        raise RuntimeError("db locked")

    monkeypatch.setattr(StopLedgerStore, "read_snapshot", _boom)
    html = await _render(temp_db_path, _adapter())

    assert "停止の一覧を読めません（db locked）" in html
    assert board.STOPS_NEVER_REPORTED not in html
    assert "停止 <strong>" not in html


@pytest.mark.asyncio
async def test_the_fragment_escapes_units_and_reasons(temp_db_path, monkeypatch):
    _no_deploys(monkeypatch)
    await _report(
        temp_db_path,
        [_stop("conductor:<img src=x onerror=alert(1)>", reason="<script>x</script>")],
    )

    html = await _render(temp_db_path, _adapter())

    assert "<img src=x" not in html
    assert "<script>x</script>" not in html
    assert "&lt;img src=x" in html


@pytest.mark.asyncio
async def test_the_fragment_renders_the_next_step_per_row(temp_db_path, monkeypatch):
    """次の一手 (T-unified-stop-watchdog 追記): under every row that carries one."""
    _no_deploys(monkeypatch)
    await _report(
        temp_db_path,
        [
            _stop("quarantine:p/T-q", reason="隔離", step="Takahito: Clear-Quarantine.ps1 <b>"),
            _stop("hold:spirrow-voxelworld", hours=200, reason="hold のまま"),
        ],
        blind=[
            {
                "source": "board-parked:p",
                "outcome": "put http_503",
                "since": _iso(NOW - timedelta(hours=2)),
                "next_action": "tomtebo の直接セッション: 確かめる",
            }
        ],
    )

    html = await _render(temp_db_path, _adapter())

    assert "次の一手: Takahito: Clear-Quarantine.ps1 &lt;b&gt;" in html
    assert "次の一手: tomtebo の直接セッション: 確かめる" in html
    assert html.count("次の一手:") == 2  # a row without one shows none
    assert '<span class="board-kind">hold</span>' in html
