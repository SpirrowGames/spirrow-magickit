"""停止ページ (``/dashboard/stops``) ― ループが止まっている・止まりかけているもの.

やること (``/dashboard/decisions``) は「人の判断か作業を待っているもの」の
受信箱で、ここはその隣の問い ——— **自分では進めなくなっているループは
どれか** ——— を答える。2026-12 の再設計で、やることのページから 2 つを
移した:

- **止まっているもの (stall ledger)** — mindwire の stall ledger が
  ``PUT /v1/stops/{host}`` で置いた集合 (:mod:`magickit.web.stops`)。
  分類し直さない: 理由で束ねて並べるだけ (``board._build_stops``)。
- **動きのないループ** — 稼働状況ページと **同じ** ``ops.classify`` で
  ``stalled`` / ``held`` と出たプロジェクト。しきい値も同じ
  ``ops.stall_seconds`` ∴ 2 つのページの件数は食い違わない。以前はやること
  にカードとして並んでいたが、人の判断待ちではない ∴ ここに来た。

**送り元 (stall ledger の報告元)** — 板は報告元とは別の機械で動いている
∴ host ごと止まったことは「報告が来なくなった」ことでしか分からない。
途絶えの判定は送り元が自分で申告した ``stale_after_seconds`` で、Discord
の途絶通知 (``core.stop_ledger_watch``) と**同じ関数** (``is_stale``) を
使う ——— 画面と通知が別々のしきい値を持つと、片方だけ赤くなる。

「確認済み」は、やることの状態と同じ lane store (``loop:{project}``) に
``parked`` として置く付箋。fingerprint に最終活動時刻を混ぜるので、一度
動いてまた止まったループは「確認済み」が外れて戻ってくる。
"""

from __future__ import annotations

import asyncio
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Any
from urllib.parse import quote

from fastapi import APIRouter, Form, Request
from fastapi.responses import HTMLResponse

from magickit.adapters.chatroom import ChatroomAdapter
from magickit.config import Settings, get_settings
from magickit.core.board_lanes import BoardLaneStore, SeenItem
from magickit.core.stop_ledger import StopLedgerStore
from magickit.utils.logging import get_logger
from magickit.web import board, identity, ops
from magickit.web.deps import humanize_age, templates

logger = get_logger(__name__)

router = APIRouter(tags=["stops"])

_NO_STORE = "no-store, must-revalidate"

#: 停止ページに載せるループの状態。``unknown`` は載せず、読めなかったことを
#: 上に書く (載せると「止まっている」と言うことになる)。
LOOP_STATES = ("stalled", "held")

#: 「確認済み」を置く lane。やることの「保留」と同じ値 (付箋として同じ意味)。
ACK_LANE = "parked"

NOT_A_STOP_NOTE = "止まったとは限りません。長いターンの途中でも出ます"


@dataclass
class LoopRow:
    """「動きのないループ」の 1 行。"""

    project: str
    status: str
    status_label: str
    idle_text: str
    idle_seconds: float | None
    note: str
    long: bool
    threads_href: str
    key: str
    fingerprint: str
    acked: bool = False
    acked_at: datetime | None = None
    acked_by: str | None = None


@dataclass
class Source:
    """送り元 (stall ledger の報告元 host) の 1 枚。"""

    host: str
    role: str
    stale: bool
    stop_count: int
    received_at: datetime | None
    last_report: str


def _loop_fingerprint(row: ops.ProjectOps) -> str:
    beat = row.heartbeat_at.isoformat() if row.heartbeat_at else ""
    return f"{row.status}:{row.desired or ''}:{beat}"


def _loop_rows(
    rows: list[ops.ProjectOps],
    lanes: dict[str, dict[str, Any]],
    *,
    long_seconds: float,
) -> list[LoopRow]:
    out: list[LoopRow] = []
    for row in rows:
        if row.status not in LOOP_STATES:
            continue
        if row.status == "held":
            note = f"HOLD で止めてあります（設定 {row.desired_actor or '不明'}）"
        else:
            note = row.blocked_note
        key = f"loop:{row.project}"
        fingerprint = _loop_fingerprint(row)
        lane_row = lanes.get(key) or {}
        acked = (
            lane_row.get("lane") == ACK_LANE
            and lane_row.get("fingerprint") == fingerprint
        )
        out.append(
            LoopRow(
                project=row.project,
                status=row.status,
                status_label="動きなし" if row.status == "stalled" else "HOLD",
                idle_text=humanize_age(row.idle_seconds).removesuffix("前") or "不明",
                idle_seconds=row.idle_seconds,
                note=note,
                long=(
                    row.status == "stalled"
                    and row.idle_seconds is not None
                    and row.idle_seconds >= long_seconds
                ),
                threads_href=f"/ui/projects/{quote(row.project, safe='')}/threads",
                key=key,
                fingerprint=fingerprint,
                acked=acked,
                acked_at=board.parse_ts(lane_row.get("moved_at")) if acked else None,
                acked_by=lane_row.get("moved_by") if acked else None,
            )
        )
    # 動きなしが先 (長いものから)、HOLD は後。HOLD は意図して止めたもの。
    out.sort(
        key=lambda r: (
            r.status != "stalled",
            -(r.idle_seconds if r.idle_seconds is not None else -1.0),
            r.project,
        )
    )
    return out


async def read_loops(
    settings: Settings, *, now: datetime
) -> tuple[list[ops.ProjectOps] | None, str | None]:
    """全プロジェクトのループ行。読めなければ ``(None, 理由)``。"""
    adapter = ChatroomAdapter(
        base_url=settings.conclair_url, timeout=settings.conclair_timeout
    )
    try:
        try:
            summaries = await adapter.list_project_summaries()
        except Exception as e:  # noqa: BLE001
            return None, f"conclair に接続できません ({e})"
        if ops._is_error(summaries) or "items" not in summaries:
            detail = summaries.get("error", "") if isinstance(summaries, dict) else ""
            return None, f"conclair が読めません{f' ({detail})' if detail else ''}"
        rows = await board.read_loop_rows(
            adapter, summaries["items"], settings=settings, now=now
        )
    finally:
        await adapter.close()
    return [row for row, _control in rows], None


async def collect(settings: Settings, *, now: datetime | None = None) -> dict[str, Any]:
    """停止ページ 1 枚ぶんの context。"""
    now = now or datetime.now(UTC)
    notices: list[str] = []

    # stall ledger (ローカルの SQLite。Conclair に依存しない)。
    try:
        snapshot = await StopLedgerStore(db_path=settings.db_path).read_snapshot()
        hosts = board._build_stops(snapshot, now=now)
        stops_error: str | None = None
    except Exception as e:  # noqa: BLE001 - 欄だけ「読めません」にする
        logger.warning("stops page: stop ledger unreadable", error=str(e))
        hosts, stops_error = [], str(e)

    roles = settings.stops_source_roles or {}
    sources = [
        Source(
            host=h.host,
            role=roles.get(h.host, "停止監視の報告元"),
            stale=h.stale,
            stop_count=h.total,
            received_at=h.received_at,
            last_report=humanize_age(
                (now - h.received_at).total_seconds() if h.received_at else None
            ),
        )
        for h in hosts
    ]

    rows, loops_error = await read_loops(settings, now=now)
    if rows is not None:
        unknown = sorted(r.project for r in rows if r.status == "unknown")
        if unknown:
            notices.append(
                "ループの状態を読めないプロジェクトがあります: " + ", ".join(unknown)
            )

    lane_store = BoardLaneStore(db_path=settings.db_path)
    try:
        lanes = await lane_store.read_lanes()
    except Exception as e:  # noqa: BLE001
        lanes = {}
        notices.append(f"「確認済み」の記録が読めません ({e})")

    loops = _loop_rows(
        rows or [], lanes, long_seconds=settings.stops_long_stall_hours * 3600
    )
    # 確認済みの付箋が保持期間で消えないよう、載っている間は既見に控える
    # (lane 行は既見記録の無い key から prune される)。
    try:
        await lane_store.touch_seen(
            SeenItem(
                item_key=loop.key,
                kind="loop",
                title=loop.project,
                project=loop.project,
                thread_id=None,
                href="/dashboard/stops",
            )
            for loop in loops
        )
    except Exception as e:  # noqa: BLE001 - 付箋が残らないだけ
        logger.warning("stops page: seen store unusable", error=str(e))

    stalled = [r for r in rows or [] if r.status == "stalled"]
    held = [r for r in rows or [] if r.status == "held"]
    return {
        "checked_at": now,
        "notices": notices,
        "hosts": hosts,
        "stops_error": stops_error,
        "stops_total": None if stops_error else sum(h.total for h in hosts),
        "never_reported": board.STOPS_NEVER_REPORTED,
        "sources": sources,
        "sources_live": sum(1 for s in sources if not s.stale),
        "loops": loops,
        "loops_error": loops_error,
        "stalled_count": None if rows is None else len(stalled),
        "held_count": None if rows is None else len(held),
        "stall_minutes": settings.ops_stall_minutes,
        "long_hours": settings.stops_long_stall_hours,
        "not_a_stop_note": NOT_A_STOP_NOTE,
        "flash_error": None,
    }


#: サイドバーの件数用。停止ページの poll と同じ判定を短く使い回す。
_CACHE_SECONDS = 15.0
_CACHE: tuple[float, tuple[int | None, int | None]] | None = None
_CACHE_LOCK = asyncio.Lock()


async def _ledger_total(settings: Settings) -> int | None:
    """stall ledger の件数 (ページの「停止中」と同じ数)。読めなければ ``None``。"""
    try:
        snapshot = await StopLedgerStore(db_path=settings.db_path).read_snapshot()
    except Exception as e:  # noqa: BLE001 - 件数が出ないだけ
        logger.warning("stops badge: stop ledger unreadable", error=str(e))
        return None
    return sum(h.total for h in board._build_stops(snapshot, now=datetime.now(UTC)))


async def badge_counts_cached(settings: Settings) -> tuple[int | None, int | None]:
    """サイドバーの「停止」用: ``(止まっているもの, 動きのないループ)``。

    どちらもページの件数カードと同じ数 (前者は「停止中」、後者は稼働状況の
    「停止疑い」と同じ ``ops.classify`` + ``ops.stall_seconds``)。HOLD は数えない
    —— 意図して止めたもので、見に行く理由にならない。読めなかった側は ``None``。
    """
    global _CACHE
    import time

    async with _CACHE_LOCK:
        mono = time.monotonic()
        if _CACHE is not None and mono - _CACHE[0] < _CACHE_SECONDS:
            return _CACHE[1]
        rows, _error = await read_loops(settings, now=datetime.now(UTC))
        stalled = None if rows is None else sum(1 for r in rows if r.status == "stalled")
        counts = (await _ledger_total(settings), stalled)
        _CACHE = (time.monotonic(), counts)
        return counts


@router.get("/dashboard/stops", response_class=HTMLResponse)
async def stops_page(request: Request) -> HTMLResponse:
    settings = get_settings()
    return templates.TemplateResponse(
        request,
        "stops.html",
        {
            "active_page": "stops",
            "ui_poll_seconds": settings.board_ui_poll_seconds,
            "stall_minutes": settings.ops_stall_minutes,
        },
        headers={"Cache-Control": _NO_STORE},
    )


@router.get("/dashboard/stops/_body", response_class=HTMLResponse)
async def stops_body(request: Request) -> HTMLResponse:
    context = await collect(get_settings())
    return templates.TemplateResponse(
        request, "partials/stops_body.html", context,
        headers={"Cache-Control": _NO_STORE},
    )


@router.post("/dashboard/stops/_ack", response_class=HTMLResponse)
async def stops_ack(
    request: Request,
    project: str = Form(...),
    fingerprint: str = Form(""),
    undo: str = Form(""),
) -> HTMLResponse:
    """「確認済み」を付ける / 外す。やることの状態と同じ付箋の扱い。

    記録であって認可ではない (誰が押したかは tailnet の名乗りで残す)。
    CSRF だけは既存の判定で弾く。
    """
    settings = get_settings()
    error: str | None = None
    if identity.cross_site(request):
        error = "別サイトからの操作は受け付けません"
    else:
        try:
            await BoardLaneStore(db_path=settings.db_path).set_lane(
                item_key=f"loop:{project}",
                lane="new" if undo == "1" else ACK_LANE,
                fingerprint=fingerprint or None,
                actor=board._actor(request),
            )
        except Exception as e:  # noqa: BLE001 - 表は描いたまま失敗を見せる
            logger.warning("stops page: ack write failed", project=project, error=str(e))
            error = f"確認済みを保存できませんでした ({e})"
    context = await collect(settings)
    context["flash_error"] = error
    return templates.TemplateResponse(
        request, "partials/stops_body.html", context,
        headers={"Cache-Control": _NO_STORE},
    )


__all__ = ["router", "collect", "badge_counts_cached", "NOT_A_STOP_NOTE"]
