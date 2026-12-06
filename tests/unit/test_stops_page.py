"""The 停止 page (``/dashboard/stops``).

Two lists moved here from the やること board in the 2026-12 redesign:

- **止まっているもの** — what the stall ledger PUT to ``/v1/stops/{host}``
  (thread spirrow-mindwire/T-unified-stop-watchdog), and nothing else.
- **動きのないループ** — projects ``ops.classify`` calls ``stalled`` / ``held``,
  with the same threshold (``ops.stall_seconds``) as 稼働状況. The counts on the
  two pages must agree; one test pins that on the same Conclair data.

Also pinned: thread units link to the thread page and PR units to GitHub; a
sender silent past its own ``stale_after_seconds`` turns red; never reported is
a neutral line; an unreadable store says so, never 0; 「確認済み」 is a sticky
note that falls off when the loop moves and stalls again.
"""

from __future__ import annotations

from datetime import datetime, timedelta
from typing import Any
from unittest.mock import patch

import httpx
import pytest

from magickit.core import board_lanes
from magickit.core.board_lanes import BoardLaneStore
from magickit.core.stop_ledger import StopLedgerStore
from magickit.main import create_app
from magickit.web import board, ops, stops_view
from tests.unit.test_board import (
    NOW,
    _adapter,
    _ago,
    _FrozenClock,
    _settings,
    _summary,
)

HOST = "sg-tomtebo-01"
STALE = 2700


@pytest.fixture(autouse=True)
def _one_clock(monkeypatch):
    monkeypatch.setattr(stops_view, "datetime", _FrozenClock)
    monkeypatch.setattr(board, "datetime", _FrozenClock)
    monkeypatch.setattr(board_lanes, "datetime", _FrozenClock)
    stops_view._CACHE = None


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


async def _collect(adapter, settings):
    with patch.object(stops_view, "ChatroomAdapter", return_value=adapter):
        return await stops_view.collect(settings, now=NOW)


def _host(context, host: str = HOST) -> board.StopHost:
    return next(h for h in context["hosts"] if h.host == host)


def _loops_adapter():
    """4 projects: running / held / stalled (10h) / stalled (3 days) / never managed."""
    adapter = _adapter(
        summaries={
            "items": [
                _summary("running-one"),
                _summary("held-one"),
                _summary("stalled-short", last_activity_at=_ago(600)),
                _summary("stalled-long", last_activity_at=_ago(60 * 72)),
                _summary("never-managed", last_activity_at=_ago(99999)),
            ]
        }
    )

    async def _control(*, project):
        if project == "held-one":
            return {
                "desired_state": "hold", "configured": True,
                "observed_state": "hold", "observed_at": _ago(5),
                "desired_actor": "takahito",
            }
        if project == "never-managed":
            return {
                "desired_state": "run", "configured": False,
                "observed_state": None, "observed_at": None,
            }
        idle = {"stalled-short": 600, "stalled-long": 60 * 72}.get(project, 1)
        return {
            "desired_state": "run", "configured": True,
            "observed_state": "run", "observed_at": _ago(idle),
        }

    adapter.get_loop_control.side_effect = _control
    return adapter


# --- collect ------------------------------------------------------------------


@pytest.mark.asyncio
async def test_never_reported_is_an_empty_host_list_not_an_error(temp_db_path, monkeypatch):
    context = await _collect(_adapter(), _settings(temp_db_path))

    assert context["stops_error"] is None
    assert context["hosts"] == []
    assert context["stops_total"] == 0
    assert context["sources"] == []


@pytest.mark.asyncio
async def test_stops_are_grouped_by_reason_oldest_first(temp_db_path, monkeypatch):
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
    assert context["stops_total"] == 4
    # Groups ordered by their oldest stop; rows inside oldest first.
    assert [g.reason for g in host.groups] == ["no motion", "gate pending", ""]
    assert [r.unit for r in host.groups[0].rows] == ["thread:p/T-old", "thread:p/T-new"]
    assert host.stale is False
    assert host.stale_banner is None


@pytest.mark.asyncio
async def test_unit_links_by_kind(temp_db_path, monkeypatch):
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
    assert thread.href == "/dashboard/chatroom?project=spirrow-x&thread=T-y"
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
    # 送り元のカード: 途絶えた 2 つは赤、1 つは受信中 (「1 / 3 受信中」)。
    assert {s.host: s.stale for s in context["sources"]} == {
        "dead": True, "edge": False, "late": True,
    }
    assert context["sources_live"] == 1


@pytest.mark.asyncio
async def test_an_unreadable_store_is_not_shown_as_zero(temp_db_path, monkeypatch):

    async def _boom(self):
        raise RuntimeError("db locked")

    monkeypatch.setattr(StopLedgerStore, "read_snapshot", _boom)
    context = await _collect(_adapter(), _settings(temp_db_path))

    assert context["stops_error"] == "db locked"
    assert context["hosts"] == []
    assert context["stops_total"] is None


# --- loops ----------------------------------------------------------------


@pytest.mark.asyncio
async def test_only_stalled_and_held_loops_are_listed(temp_db_path):
    context = await _collect(_loops_adapter(), _settings(temp_db_path))

    assert [(r.project, r.status) for r in context["loops"]] == [
        ("stalled-long", "stalled"),   # 動きなしが先、長いものから
        ("stalled-short", "stalled"),
        ("held-one", "held"),          # HOLD は後
    ]
    assert context["stalled_count"] == 2
    assert context["held_count"] == 1
    long, short, _held = context["loops"]
    assert long.long is True and short.long is False  # 既定 24 時間
    assert long.threads_href == "/dashboard/chatroom?project=stalled-long"


@pytest.mark.asyncio
async def test_the_stalled_count_is_the_same_as_on_the_ops_page(temp_db_path):
    """稼働状況の「停止疑い」と停止ページの「動きのないループ」は同じ数。"""
    settings = _settings(temp_db_path)
    stops = await _collect(_loops_adapter(), settings)

    ops_adapter = _loops_adapter()
    ops_adapter.list_events.return_value = {"items": []}
    with patch.object(ops, "ChatroomAdapter", return_value=ops_adapter):
        page = await ops.collect(settings, now=NOW)

    assert page["counts"]["stalled"] == stops["stalled_count"] == 2
    assert page["counts"]["held"] == stops["held_count"] == 1


@pytest.mark.asyncio
async def test_both_pages_move_together_when_the_threshold_changes(temp_db_path):
    """しきい値は 1 か所 (ops_stall_minutes)。15 時間にすると 10 時間の方は外れる。"""
    settings = _settings(temp_db_path, ops_stall_minutes=15 * 60)
    stops = await _collect(_loops_adapter(), settings)

    ops_adapter = _loops_adapter()
    ops_adapter.list_events.return_value = {"items": []}
    with patch.object(ops, "ChatroomAdapter", return_value=ops_adapter):
        page = await ops.collect(settings, now=NOW)

    assert stops["stalled_count"] == page["counts"]["stalled"] == 1
    assert ops.stall_seconds(settings) == 15 * 60 * 60


@pytest.mark.asyncio
async def test_an_unreadable_control_is_named_not_listed(temp_db_path):
    adapter = _adapter(summaries={"items": [_summary("p")]})
    adapter.get_loop_control.side_effect = RuntimeError("boom")

    context = await _collect(adapter, _settings(temp_db_path))

    assert context["loops"] == []
    assert any("p" in n and "読めない" in n for n in context["notices"])


@pytest.mark.asyncio
async def test_conclair_down_is_not_zero(temp_db_path):
    context = await _collect(
        _adapter(summaries=RuntimeError("down")), _settings(temp_db_path)
    )

    assert context["stalled_count"] is None
    assert "down" in context["loops_error"]


@pytest.mark.asyncio
async def test_acknowledging_survives_polls_and_falls_off_when_it_stalls_again(temp_db_path):
    settings = _settings(temp_db_path)
    context = await _collect(_loops_adapter(), settings)
    row = next(r for r in context["loops"] if r.project == "stalled-short")

    await BoardLaneStore(db_path=temp_db_path).set_lane(
        item_key=row.key, lane="parked", fingerprint=row.fingerprint, actor="t"
    )
    again = await _collect(_loops_adapter(), settings)
    acked = next(r for r in again["loops"] if r.project == "stalled-short")
    assert acked.acked is True and acked.acked_by == "t"

    # 動いてまた止まった: 最終活動が変わる ∴ 付箋は外れる。
    moved = _loops_adapter()
    moved.list_project_summaries.return_value["items"][2]["last_activity_at"] = _ago(300)

    async def _control(*, project):
        return {"desired_state": "run", "configured": True,
                "observed_state": "run", "observed_at": _ago(300)}

    moved.get_loop_control.side_effect = _control
    later = await _collect(moved, settings)
    assert not next(r for r in later["loops"] if r.project == "stalled-short").acked


# --- rendering -------------------------------------------------------------


async def _render(temp_db_path, adapter, *, method="GET", data=None) -> str:
    settings = _settings(temp_db_path)
    app = create_app()
    with (
        patch.object(stops_view, "get_settings", return_value=settings),
        patch.object(stops_view, "ChatroomAdapter", return_value=adapter),
    ):
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app), base_url="http://test"
        ) as client:
            if method == "POST":
                return (await client.post("/dashboard/stops/_ack", data=data)).text
            return (await client.get("/dashboard/stops/_body")).text


@pytest.mark.asyncio
async def test_the_page_renders_never_reported(temp_db_path):
    html = await _render(temp_db_path, _adapter())

    assert board.STOPS_NEVER_REPORTED in html
    assert "途絶えています" not in html


@pytest.mark.asyncio
async def test_zero_stops_says_so_with_a_check(temp_db_path):
    await _report(temp_db_path, [])
    html = await _render(temp_db_path, _adapter())

    assert "いま止まっているものはありません" in html
    assert 'class="empty-ok"' in html
    assert "1 / 1" in html and "受信中" in html


@pytest.mark.asyncio
async def test_the_page_renders_rows_links_blind_and_counts(temp_db_path):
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

    assert ">no motion<" in html
    assert ">gate pending<" in html
    assert 'href="/dashboard/chatroom?project=spirrow-x&amp;thread=T-y"' in html
    assert 'href="https://github.com/SpirrowGames/magickit/pull/42"' in html
    assert ">Bohr<" in html
    assert "2日" in html and "5時間" in html
    assert "監視の入力を読めていません" in html
    assert "chatroom:spirrow-x" in html and "http_error" in html
    assert board.STOPS_NEVER_REPORTED not in html


@pytest.mark.asyncio
async def test_a_silent_source_turns_red_with_last_received(temp_db_path):
    received = NOW - timedelta(hours=1)
    await _report(temp_db_path, [_stop("thread:p/T-1")], received=received)

    html = await _render(temp_db_path, _adapter())

    assert (
        f"{HOST} からの停止監視の報告が 60 分途絶えています。"
        "ホストが止まっているか、stall-ledger が動いていません。"
    ) in html
    assert "dot-bad" in html and "dot-ok" not in html
    assert "0 / 1" in html
    # 日本時間で出す (UTC 11:00 → JST 20:00)。
    assert "最終受信 2026-09-02 20:00" in html


@pytest.mark.asyncio
async def test_the_page_renders_an_unreadable_store(temp_db_path, monkeypatch):
    async def _boom(self):
        raise RuntimeError("db locked")

    monkeypatch.setattr(StopLedgerStore, "read_snapshot", _boom)
    html = await _render(temp_db_path, _adapter())

    assert "停止の一覧を読めません（db locked）" in html
    assert board.STOPS_NEVER_REPORTED not in html


@pytest.mark.asyncio
async def test_the_page_escapes_units_and_reasons(temp_db_path):
    await _report(
        temp_db_path,
        [_stop("conductor:<img src=x onerror=alert(1)>", reason="<script>x</script>")],
    )

    html = await _render(temp_db_path, _adapter())

    assert "<img src=x" not in html
    assert "<script>x</script>" not in html
    assert "&lt;img src=x" in html


@pytest.mark.asyncio
async def test_the_page_renders_the_next_step(temp_db_path):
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

    assert "Takahito: Clear-Quarantine.ps1 &lt;b&gt;" in html
    assert "次の一手: tomtebo の直接セッション: 確かめる" in html
    assert '<span class="badge">hold</span>' in html


@pytest.mark.asyncio
async def test_the_loops_table_says_not_necessarily_stopped_once(temp_db_path):
    html = await _render(temp_db_path, _loops_adapter())

    assert html.count(stops_view.NOT_A_STOP_NOTE) == 1
    assert html.count('data-project="') == 3
    assert "is-long" in html  # 3 日の行は注意の色
    assert ">スレッドを開く<" in html and ">確認済み<" in html


@pytest.mark.asyncio
async def test_no_stalled_loops_says_so(temp_db_path):
    html = await _render(temp_db_path, _adapter())

    assert "いま動きのないループはありません" in html


@pytest.mark.asyncio
async def test_the_ack_button_writes_the_note_and_redraws(temp_db_path):
    settings = _settings(temp_db_path)
    context = await _collect(_loops_adapter(), settings)
    row = next(r for r in context["loops"] if r.project == "stalled-short")

    html = await _render(
        temp_db_path,
        _loops_adapter(),
        method="POST",
        data={"project": "stalled-short", "fingerprint": row.fingerprint},
    )

    lanes = await BoardLaneStore(db_path=temp_db_path).read_lanes()
    assert lanes["loop:stalled-short"]["lane"] == "parked"
    assert "確認済み 2026-09-02" in html
    assert ">確認を外す<" in html
