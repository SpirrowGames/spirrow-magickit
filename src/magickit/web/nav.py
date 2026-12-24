"""サイドバーの件数バッジ (``/dashboard/_nav_counts``).

全ページのサイドバーが HTMX で読む。中身はそれぞれのページと**同じ集計**:

- やること — 受信箱の「未対応」の件数 (:func:`magickit.web.board.collect_cached`)
- 停止 — 「止まっているもの」(stall ledger) + 「動きのないループ」の合計。
  どちらも停止ページの件数カードと同じ数で、後者は稼働状況の「停止疑い」と
  同じ判定 (:func:`stops_view.badge_counts_cached`)。片方でも読めなければ
  合計は出さず「?」にする (読めた側だけの数は少なく見せることになる)
- 判例 — current が ``candidate`` の判例の数 (判例ページの「候補」と同じ条件)。
  承認できるのは人だけなので、候補が溜まっていることを全ページで見せる
  (T-precedents-page-not-linked-from-dashboard)。件数だけで操作は出さない。
  閲覧の条件は判例ページと同じ (どちらも ``create_app`` に依存なしで載る)

読めなかったときは数字を出さない (0 と書かない)。バッジは
``hx-swap-oob`` で 3 か所に入る ∴ このエンドポイントは 1 回で全部を返す。
1 つが読めなくても他のバッジはそのまま返す
(``tests/unit/test_nav_precedents.py::test_a_failing_precedent_store_blanks_only_its_badge``)。
"""

from __future__ import annotations

import asyncio

from fastapi import APIRouter, Request
from fastapi.responses import HTMLResponse

from magickit.config import get_settings
from magickit.utils.logging import get_logger
from magickit.core import discretion_precedents as dp
from magickit.web import board, stops_view
from magickit.web import precedents as precedents_module
from magickit.web.deps import templates

logger = get_logger(__name__)

router = APIRouter(tags=["nav"])


async def _todo_count() -> int | None:
    try:
        context = await board.collect_cached(get_settings())
    except Exception as e:  # noqa: BLE001 - バッジが出ないだけ
        logger.warning("nav: inbox count unavailable", error=str(e))
        return None
    return sum(
        1
        for card in context.get("items") or []
        if card.lane == "new" and card.inbox_type is not None
    )


async def _stops_counts() -> tuple[int | None, int | None]:
    try:
        return await stops_view.badge_counts_cached(get_settings())
    except Exception as e:  # noqa: BLE001
        logger.warning("nav: stop counts unavailable", error=str(e))
        return None, None


async def _precedent_candidates() -> int | None:
    try:
        return await precedents_module._get_store().count_current(dp.STATUS_CANDIDATE)
    except Exception as e:  # noqa: BLE001 - バッジが出ないだけ
        logger.warning("nav: precedent candidate count unavailable", error=str(e))
        return None


@router.get("/dashboard/_nav_counts", response_class=HTMLResponse)
async def nav_counts(request: Request) -> HTMLResponse:
    todo, (ledger, stalled), precedents = await asyncio.gather(
        _todo_count(), _stops_counts(), _precedent_candidates()
    )
    unreadable = ledger is None or stalled is None
    return templates.TemplateResponse(
        request,
        "partials/nav_counts.html",
        {
            "todo": todo,
            "stops": None if unreadable else ledger + stalled,
            "stops_unreadable": unreadable,
            "ledger": ledger,
            "stalled": stalled,
            "precedents": precedents,
        },
        headers={"Cache-Control": "no-store, must-revalidate"},
    )


__all__ = ["router"]
