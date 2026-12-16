"""まとめて承認 — 前例どおりに送れる判断を 1 画面で送る.

thread: spirrow-magickit ``T-precedent-hints-on-decision-cards`` PR-2 (起票 msg-2654
「D まとめて承認」、Bohr msg-2835 / msg-2850、Einstein の go)。

やることの判断カードのうち、カード単体の画面が「前例どおり送る」を出すもの
(:attr:`magickit.web.decision_precedent_hints.CardHints.buttons` が真) を並べ、
1 件ごとに**実際に投稿される本文**と宛先を見せる。人がチェックを付けて押した
ボタンだけが送る。自動では送らない (D5・D-26)。

**送信の経路は 1 本。** 1 件ずつ、カード単体の「前例どおり送る」が叩くルート関数
:func:`magickit.web.chatroom_writes.post_message` を、そのフォームと同じ値
(``_adopted_proposal`` を含む) で呼ぶ。∴ 送信権 (head ごとに 1 回)、送信権を取った
後の読み直しと提案の作り直し、「提案どおりか、変えたか」の記録、既存のガード群は
単体の送信とまったく同じに走る。一括用の送信経路・状態は持たない。

**ヒントは作らない。** 一覧も送信前の確認も ``card_hints(compute=False)`` だけを
呼ぶ ∴ Lexora を呼ばず、保存済みの照合結果と定型文だけを読む。

送る前に 1 件ずつ、今の提案が画面に出したもの (``<proposal_id> <plan_hash>``) と
同じかを確かめる。``plan_hash`` は本文と宛先を含む ∴ 一致すれば、送る文面は人が
画面で見た文面と同じ。違えば送らない。
"""

from __future__ import annotations

import asyncio
from dataclasses import dataclass, field
from typing import Any
from urllib.parse import parse_qs, urlsplit

from fastapi import APIRouter, Request
from fastapi.responses import HTMLResponse

from magickit.config import Settings, get_settings
from magickit.core import decision_precedent_hints as dph
from magickit.mcp.tools import chatroom as chatroom_tools
from magickit.utils.logging import get_logger
from magickit.web import board, chatroom_writes, decisions
from magickit.web import decision_precedent_hints as ph
from magickit.web.deps import templates

logger = get_logger(__name__)

router = APIRouter()

PAGE_PATH = "/dashboard/decisions/bulk"
#: 1 回の POST で送る上限。
MAX_ITEMS = 30
#: 行を組むときに同時に読むスレッドの数。
_CONCURRENCY = 4
_NO_STORE = "no-store"

OUTCOME_SENT = "sent"
#: 送っていない (表示した後に提案が変わった・消えた)。
OUTCOME_SKIPPED = "skipped"
#: 送っていない (既存のガードが拒否した)。送信権は残らない。
OUTCOME_REFUSED = "refused"
#: 投稿を呼んだが結果が分からない (送信権は pending / unknown のまま)。
OUTCOME_UNKNOWN = "unknown"

OUTCOME_LABELS = {
    OUTCOME_SENT: "送りました",
    OUTCOME_SKIPPED: "送っていません",
    OUTCOME_REFUSED: "送れませんでした",
    OUTCOME_UNKNOWN: "結果が分かりません",
}

STALE_NOTICE = "表示した後に提案が変わったか、なくなりました。送っていません。"
UNREADABLE_NOTICE = "スレッドか判断材料を読めませんでした。送っていません。"
#: 一覧で読めなかったカードがあったとき (``{count}`` 件)。0 件とは言わない。
LIST_UNREADABLE_NOTICE = (
    "{count} 件の判断カードを読めませんでした。前例どおりに送れるものが他にもあるかもしれません。"
    "しばらくしてから開き直してください。"
)


class CardUnreadable(Exception):
    """カードのスレッドか判断材料を読めなかった (「送れるものが無い」とは別)。"""


def sent_text(proposal: ph.Proposal) -> str:
    """この提案を送ったときに投稿される本文。

    ``post_message`` の判断ページ分岐が呼ぶのと同じ合成関数
    (:func:`magickit.web.decisions.compose_decision_post`) を、送信と同じ値で呼ぶ。
    Pinned by tests/unit/test_decision_bulk.py::test_bulk_send_posts_the_previewed_text
    and tests/unit/test_decision_bulk.py::test_bulk_precedent_card_end_to_end.
    """
    return decisions.compose_decision_post(proposal.option_id, proposal.body, proposal.target)


async def load_card_hints(project: str, thread_id: str) -> ph.CardHints | None:
    """カード 1 枚の今のヒント (Lexora は呼ばない)。人の番でなければ ``None``。

    スレッドか判断材料を読めなければ :class:`CardUnreadable` を投げる (「送れるものが
    無い」の ``None`` と混ぜない)。
    Pinned by tests/unit/test_decision_bulk.py::test_bulk_page_reports_unreadable_cards.
    判断ページと同じ条件 (スレッドが開いている・人の番) で、送信の検証
    (:func:`magickit.web.decision_precedent_hints.begin_send`) と同じ材料から組む。
    """
    adapter = chatroom_tools._adapter()
    try:
        try:
            result = await adapter.get_thread(project=project, thread_id=thread_id, mode="full")
        except Exception as e:  # noqa: BLE001
            result = {"error_type": "Unreachable", "error": str(e)}
    finally:
        await adapter.close()
    if not isinstance(result, dict) or decisions._is_error(result):
        kind = result.get("error_type") if isinstance(result, dict) else None
        raise CardUnreadable(str(kind or "thread"))
    messages = result.get("messages") or []
    thread_meta = result.get("thread") or {}
    if not messages or decisions._thread_write_state(thread_meta) != "open":
        return None
    if not await decisions._is_waiting_on_the_human(project, thread_id, messages, thread_meta):
        return None
    material, material_ok = await decisions._load_material(project, thread_id)
    if not material_ok:
        raise CardUnreadable("material")
    choices, *_ = await decisions._participant_choices_registered(
        messages, decisions._parked_author(messages[-1])
    )
    return await ph.card_hints(
        project, thread_id, material, messages, thread_meta, list(choices), compute=False
    )


@dataclass(frozen=True)
class BulkRow:
    project: str
    thread_id: str
    title: str
    href: str
    hints: ph.CardHints
    text: str

    @property
    def proposal(self) -> ph.Proposal:
        assert self.hints.proposal is not None
        return self.hints.proposal


@dataclass(frozen=True)
class BulkItem:
    """POST で届いた 1 件 (チェックを付けたもの)。"""

    project: str
    thread_id: str
    adopted: str


@dataclass
class BulkResult:
    item: BulkItem
    outcome: str
    message: str = ""
    msg_id: str = ""
    href: str = ""

    @property
    def label(self) -> str:
        return OUTCOME_LABELS.get(self.outcome, self.outcome)


@dataclass
class _Page:
    rows: list[BulkRow] = field(default_factory=list)
    error: str = ""
    notices: list[str] = field(default_factory=list)
    #: 読めなかったカードの数。0 でなければ「送れる判断はありません」とは言わない。
    unreadable: int = 0


async def collect_rows(settings: Settings) -> _Page:
    """やることの判断カードから、提案のボタンが出るものを集める。1 件が読めなくても他は出す。

    読めなかったカードは数えて知らせる (送れるものが無いのとは区別する)。
    Pinned by tests/unit/test_decision_bulk.py::test_bulk_page_reports_unreadable_cards.
    """
    try:
        context = await board.collect_cached(settings)
    except Exception as e:  # noqa: BLE001 - 読めないと書く。0 件とは言わない。
        logger.warning("bulk approval: inbox unreadable", error=str(e))
        return _Page(error=f"やることを読めませんでした（{type(e).__name__}）。")
    cards = [
        c for c in context.get("items") or []
        if getattr(c, "kind", "") == "decision" and c.project and c.thread_id
    ]
    gate = asyncio.Semaphore(_CONCURRENCY)

    async def one(card: Any) -> BulkRow | None | CardUnreadable:
        async with gate:
            try:
                hints = await load_card_hints(str(card.project), str(card.thread_id))
            except Exception as e:  # noqa: BLE001 - その 1 件は出さず、読めなかったと数える
                logger.warning(
                    "bulk approval: row unavailable",
                    project=card.project, thread_id=card.thread_id, error=str(e),
                )
                return e if isinstance(e, CardUnreadable) else CardUnreadable(str(e))
        if hints is None or not hints.buttons or hints.proposal is None:
            return None
        return BulkRow(
            project=str(card.project), thread_id=str(card.thread_id),
            title=str(card.title or card.thread_id), href=str(card.href or ""),
            hints=hints, text=sent_text(hints.proposal),
        )

    outcomes = await asyncio.gather(*(one(c) for c in cards))
    unreadable = sum(isinstance(o, CardUnreadable) for o in outcomes)
    notices = [str(n) for n in context.get("notices") or []]
    if unreadable:
        notices.append(LIST_UNREADABLE_NOTICE.format(count=unreadable))
    return _Page(
        rows=[o for o in outcomes if isinstance(o, BulkRow)],
        notices=notices,
        unreadable=unreadable,
    )


def parse_items(form: Any) -> tuple[list[BulkItem], str | None]:
    """チェックを付けた行だけを取り出す。おかしな入力が 1 件でもあれば全体を拒否する。

    チェックを付けた行の ``p`` / ``t`` / ``a`` は、それぞれちょうど 1 つの空でない値で
    なければ拒否する (同じ名前が 2 回来たら、どちらかを黙って選ばない)。
    チェックの無い行の値は読まない。
    Pinned by tests/unit/test_decision_bulk.py::test_bulk_post_rejects_malformed_forms
    and tests/unit/test_decision_bulk.py::test_bulk_sends_only_checked_rows.
    """
    picks = form.getlist("pick")
    if len(picks) > MAX_ITEMS:
        return [], f"一度に送れるのは {MAX_ITEMS} 件までです。何も送っていません。"
    items: list[BulkItem] = []
    seen: set[str] = set()
    for pick in picks:
        if not isinstance(pick, str) or not pick.isdigit() or pick in seen:
            return [], "送る行の指定が読めません。画面を開き直してください。何も送っていません。"
        seen.add(pick)
        lists = [form.getlist(f"{k}{pick}") for k in ("p", "t", "a")]
        if not all(len(vs) == 1 and isinstance(vs[0], str) and vs[0] for vs in lists):
            return [], "送る行の中身が欠けているか重複しています。画面を開き直してください。何も送っていません。"
        project, thread_id, adopted = (str(vs[0]) for vs in lists)
        if not (decisions._is_addressable_id(project) and decisions._is_addressable_id(thread_id)):
            return [], "送る行の指定が読めません。画面を開き直してください。何も送っていません。"
        if ph.parse_adopted(adopted) in (None, ph.MALFORMED_ADOPTION):
            return [], "送る行の中身が読めません。画面を開き直してください。何も送っていません。"
        items.append(BulkItem(project=project, thread_id=thread_id, adopted=adopted))
    keys = [(i.project, i.thread_id) for i in items]
    if len(set(keys)) != len(keys):
        return [], "同じスレッドが 2 回選ばれています。画面を開き直してください。何も送っていません。"
    return items, None


def _posted_msg_id(location: str) -> str:
    msg_id = (parse_qs(urlsplit(location).query).get("posted_msg") or [""])[0]
    return msg_id if decisions._is_addressable_id(msg_id) else ""


async def _claim_state(item: BulkItem, head: str) -> str:
    try:
        row = await ph.claim_store().get(
            project=item.project, thread_id=item.thread_id, head_msg_id=head
        )
    except Exception:  # noqa: BLE001 - 読めなければ「分からない」側に倒す
        return dph.CLAIM_UNKNOWN
    return str((row or {}).get("state") or "")


async def send_one(request: Request, item: BulkItem) -> BulkResult:
    """1 件を、カード単体の「前例どおり送る」と同じルート関数・同じ値で送る。

    - 今の提案が画面に出したものと違えば送らない (``skipped``)。
      Pinned by tests/unit/test_decision_bulk.py::test_bulk_skips_card_whose_head_moved_after_preview.
    - 投稿を呼んだ後に成功しなかったもの (送信権が pending / unknown に残る) は
      ``unknown``、呼ぶ前に拒否されたものは ``refused``。
      Pinned by tests/unit/test_decision_bulk.py::test_bulk_partial_failure_is_reported_per_card.
    """
    try:
        hints = await load_card_hints(item.project, item.thread_id)
    except Exception as e:  # noqa: BLE001
        logger.warning("bulk approval: recheck failed", project=item.project, error=str(e))
        return BulkResult(item=item, outcome=OUTCOME_SKIPPED, message=UNREADABLE_NOTICE)
    if hints is None:
        return BulkResult(item=item, outcome=OUTCOME_SKIPPED, message=STALE_NOTICE)
    if hints.blocked:
        return BulkResult(item=item, outcome=OUTCOME_SKIPPED, message=hints.notice())
    proposal = hints.proposal
    if not hints.buttons or proposal is None or proposal.adopted_value != item.adopted:
        return BulkResult(item=item, outcome=OUTCOME_SKIPPED, message=STALE_NOTICE)
    head = hints.head_msg_id
    request.state.decision_error = None
    request.state.decision_refusal_code = ""
    try:
        response = await chatroom_writes.post_message(
            request,
            item.project,
            item.thread_id,
            type="decide",
            author="human",
            content=proposal.option_id,
            next_participant=proposal.target,
            decision_form="1",
            decision_freeform=proposal.body,
            return_to=decisions.RETURN_TO_INBOX,
            adopted_proposal=item.adopted,
        )
    except Exception as e:  # noqa: BLE001 - 1 件の失敗で残りを止めない
        logger.warning(
            "bulk approval: post raised", project=item.project, thread_id=item.thread_id,
            error=str(e),
        )
        response = None
    if response is not None and response.status_code == 303:
        msg_id = _posted_msg_id(response.headers.get("location", ""))
        href = decisions._thread_page_url(item.project, item.thread_id)
        return BulkResult(
            item=item, outcome=OUTCOME_SENT, msg_id=msg_id,
            href=href + (f"#{msg_id}" if msg_id else ""),
        )
    error = getattr(request.state, "decision_error", None)
    if getattr(request.state, "decision_refusal_code", "") == ph.REFUSAL_ALREADY_CLAIMED:
        # 送信権を取れなかった (単体の送信か別の一括が先に取った)。この要求は投稿していない。
        return BulkResult(item=item, outcome=OUTCOME_SKIPPED, message=error)
    if await _claim_state(item, head) in dph.CLAIM_BLOCKING:
        return BulkResult(
            item=item, outcome=OUTCOME_UNKNOWN,
            message=ph.UNSETTLED_NOTICE.format(claimed_at="—"),
        )
    message = error or (
        f"送れませんでした（HTTP {response.status_code}）。" if response is not None
        else "送れませんでした。"
    )
    return BulkResult(item=item, outcome=OUTCOME_REFUSED, message=str(message))


def _render(request: Request, context: dict[str, Any], *, status_code: int = 200) -> HTMLResponse:
    return templates.TemplateResponse(
        request,
        "decision_bulk.html",
        {
            "active_page": "board", "page_path": PAGE_PATH, "max_items": MAX_ITEMS,
            "rows": [], "error": "", "notices": [], "results": None, "unreadable": 0,
            **context,
        },
        status_code=status_code,
        headers={"Cache-Control": _NO_STORE},
    )


@router.get(PAGE_PATH, response_class=HTMLResponse)
async def bulk_page(request: Request) -> HTMLResponse:
    """前例どおりに送れる判断を、送る本文つきで並べる。何も書かない。"""
    page = await collect_rows(get_settings())
    return _render(
        request,
        {
            "rows": page.rows, "error": page.error, "notices": page.notices,
            "unreadable": page.unreadable,
        },
    )


@router.post(PAGE_PATH, response_class=HTMLResponse)
async def bulk_send(request: Request) -> HTMLResponse:
    """チェックを付けたものを 1 件ずつ順に送る (並行にしない)。"""
    form = await request.form()
    items, refusal = parse_items(form)
    if refusal is not None:
        return _render(request, {"error": refusal}, status_code=400)
    if not items:
        return _render(
            request, {"error": "チェックが付いていません。何も送っていません。"}, status_code=400
        )
    results = [await send_one(request, item) for item in items]
    if any(r.outcome == OUTCOME_SENT for r in results):
        board._forget_cache()
    logger.info(
        "bulk approval",
        **{o: sum(r.outcome == o for r in results) for o in OUTCOME_LABELS},
    )
    return _render(request, {"results": results})


__all__ = [
    "MAX_ITEMS",
    "OUTCOME_REFUSED",
    "OUTCOME_SENT",
    "OUTCOME_SKIPPED",
    "OUTCOME_UNKNOWN",
    "PAGE_PATH",
    "BulkItem",
    "BulkResult",
    "BulkRow",
    "CardUnreadable",
    "collect_rows",
    "load_card_hints",
    "parse_items",
    "router",
    "send_one",
    "sent_text",
]
