"""まとめて承認 (判例による一次対応 単位 3、設計 §D)。

やることの判断のうち、前例のヒントが当たり「前例どおり送る」を出せるものを 1 画面に
並べる。1 件ごとに、送る本文 (``post_message`` が合成するのと同じもの) と宛先を見せ、
人がチェックを付けたものだけを送る。

**近道はない。** 送るときは 1 件ずつ ``chatroom_writes.post_message`` (判断ページの
フォームが叩くルート関数そのもの) を呼ぶ ∴ role / embodiment、I-20 (宛先も NEXT 行も
無い本文の拒否)、起動できない宛先、close の gate、判例の記録 (提案どおりかの記録を
含む) は、判断ページから 1 件ずつ送ったときとまったく同じに走る。

その前に 1 件ずつ、**表示したときから動いていない**ことを確かめる (``_moved_since_shown``)。
スレッドの head・判断材料の指紋・人の番の 3 つで、どれかが変わっていたら送らない。
人が読んで承認したのは表示した時点の問いに対する文面であって、その後の問いへの答えではない。
同じ POST を 2 度送っても、1 度目の投稿で head が動く ∴ 2 度目は送らない。

自動では送らない。送るのは人がチェックを付けて押したボタンだけ。
"""

from __future__ import annotations

import asyncio
from dataclasses import dataclass, field
from typing import Any
from urllib.parse import parse_qs, urlsplit

from fastapi import APIRouter, Request
from fastapi.responses import HTMLResponse

from magickit.config import Settings, get_settings
from magickit.mcp.tools import chatroom as chatroom_tools
from magickit.utils.logging import get_logger
from magickit.web import board, chatroom_writes, decisions
from magickit.web import decision_precedents as hints_module
from magickit.web import precedents as precedents_module
from magickit.web.deps import templates

logger = get_logger(__name__)

router = APIRouter()

PAGE_PATH = "/dashboard/decisions/bulk"
#: 送信が成功したときの戻り先として ``post_message`` に渡す値。303 の Location に
#: ``posted_msg`` が付く (``chatroom_writes._with_posted``) ので、投稿した msg id を読める。
_RETURN_TO = "/dashboard/decisions"
#: 1 回の POST で送る上限。画面に並ぶ件数 (= 人の番の判断) はふつう 1 桁。
MAX_ITEMS = 30
#: 行を組むときに同時に読むスレッドの数 (1 件ごとに Conclair と Prismind を読む)。
_CONCURRENCY = 4
_NO_STORE = "no-store"

_LANE_LABELS = dict(board.INBOX_TABS)

OUTCOME_SENT = "sent"
OUTCOME_SKIPPED = "skipped"
OUTCOME_REFUSED = "refused"


@dataclass(frozen=True)
class BulkRow:
    """画面の 1 行。hidden で送る値は、画面に出した提案そのもの。"""

    project: str
    thread_id: str
    title: str
    href: str
    lane_label: str
    question: str
    hint: dict[str, Any]
    head_msg_id: str
    material_fp: str
    content_value: str
    draft_freeform: str
    next_participant: str
    #: 送られる本文。``post_message`` と同じ関数で合成する。
    body: str


@dataclass(frozen=True)
class BulkItem:
    """POST で届いた 1 件 (チェックを付けたもの)。"""

    project: str
    thread_id: str
    head_msg_id: str
    material_fp: str
    content_value: str
    draft_freeform: str
    next_participant: str


@dataclass
class BulkResult:
    item: BulkItem
    outcome: str
    message: str = ""
    msg_id: str = ""
    href: str = ""


@dataclass
class _Page:
    rows: list[BulkRow] = field(default_factory=list)
    error: str = ""
    #: やることが読めなかったもの (``board.collect`` の ``notices``)。ここに無い判断が
    #: あるかもしれない、と画面に書く。
    notices: list[str] = field(default_factory=list)


def compose_body(content_value: str, freeform: str, next_participant: str) -> str:
    """``post_message`` の判断ページ分岐が送る本文 (同じ関数を同じ順に呼ぶ)。"""
    working = "" if content_value == decisions._FREEFORM_ONLY_VALUE else content_value
    composed = decisions._compose_decision_body(working, freeform)
    return decisions._maybe_append_next(composed, next_participant)


def _row_from_detail(card: board.Card, detail: dict[str, Any]) -> BulkRow | None:
    """詳細ペインの中身から 1 行。「前例どおり送る」を出せないものは ``None``。

    判断ページ・右ペインがボタンを出す条件 (``prec_hint.can_apply and prec``) と同じ。
    """
    judgement = detail.get("judgement")
    if not judgement:
        return None
    hint = judgement.get("prec_hint")
    if not hint or not hint.get("can_apply") or not judgement.get("prec"):
        return None
    head = str(hint.get("head_msg_id") or "")
    fp = str(hint.get("material_fp") or "")
    if not head or not fp:
        return None
    content_value = str(hint.get("content_value") or "")
    freeform = str(hint.get("draft_freeform") or "")
    target = str(hint.get("apply_target") or "")
    return BulkRow(
        project=str(card.project),
        thread_id=str(card.thread_id),
        title=card.title,
        href=card.href,
        lane_label=_LANE_LABELS.get(card.lane, card.lane),
        question=str(detail.get("question") or ""),
        hint=hint,
        head_msg_id=head,
        material_fp=fp,
        content_value=content_value,
        draft_freeform=freeform,
        next_participant=target,
        body=compose_body(content_value, freeform, target),
    )


async def collect_rows(settings: Settings) -> _Page:
    """やることの判断カードから、前例どおりに送れるものを集める。

    1 件ごとに詳細ペインと同じ ``board.build_item_detail`` を呼ぶ ∴ 画面に出す提案は
    判断ページ・右ペインの「前例どおり送る」と同じもの。1 件が読めなくても他は出す。
    """
    try:
        context = await board.collect_cached(settings)
    except Exception as e:  # noqa: BLE001 — 読めないと書く。0 件とは言わない。
        logger.warning("Bulk approval could not read the inbox", error=str(e))
        return _Page(error=f"やることを読めませんでした（{type(e).__name__}）。")
    cards = [
        c for c in context.get("items") or [] if c.kind == "decision" and c.project and c.thread_id
    ]
    gate = asyncio.Semaphore(_CONCURRENCY)

    async def one(card: board.Card) -> BulkRow | None:
        async with gate:
            try:
                detail = await board.build_item_detail(card, settings=settings)
            except Exception as e:  # noqa: BLE001 — その 1 件を出さない。
                logger.warning(
                    "Bulk approval could not build a row",
                    project=card.project,
                    thread_id=card.thread_id,
                    error=str(e),
                )
                return None
        return _row_from_detail(card, detail)

    rows = await asyncio.gather(*(one(c) for c in cards))
    return _Page(
        rows=[r for r in rows if r is not None],
        notices=[str(n) for n in context.get("notices") or []],
    )


def parse_items(form: Any) -> tuple[list[BulkItem], str | None]:
    """チェックを付けた行だけを取り出す。おかしな入力は 1 件でもあれば全体を拒否する。"""
    picks = form.getlist("pick")
    if len(picks) > MAX_ITEMS:
        return [], f"一度に送れるのは {MAX_ITEMS} 件までです。"
    items: list[BulkItem] = []
    seen: set[str] = set()
    for pick in picks:
        if not isinstance(pick, str) or not pick.isdigit() or pick in seen:
            return [], "送る行の指定が読めません。画面を開き直してください。"
        seen.add(pick)

        def value(prefix: str, pick: str = pick) -> str | None:
            raw = form.get(f"{prefix}{pick}")
            return raw if isinstance(raw, str) else None

        values = {k: value(k) for k in ("p", "t", "h", "fp", "c", "f", "n")}
        if any(v is None for v in values.values()):
            return [], "送る行の中身が欠けています。画面を開き直してください。"
        project, thread_id, head = values["p"], values["t"], values["h"]
        if not all(decisions._is_addressable_id(str(v)) for v in (project, thread_id, head)):
            return [], "送る行の指定が読めません。画面を開き直してください。"
        items.append(
            BulkItem(
                project=str(project),
                thread_id=str(thread_id),
                head_msg_id=str(head),
                material_fp=str(values["fp"]),
                content_value=str(values["c"]),
                draft_freeform=str(values["f"]),
                next_participant=str(values["n"]),
            )
        )
    keys = [(i.project, i.thread_id) for i in items]
    if len(set(keys)) != len(keys):
        return [], "同じスレッドが 2 回選ばれています。画面を開き直してください。"
    return items, None


async def _moved_since_shown(item: BulkItem) -> str | None:
    """表示したときから動いていれば、その理由。動いていなければ ``None``。"""
    adapter = chatroom_tools._adapter()
    try:
        try:
            result = await adapter.get_thread(
                project=item.project, thread_id=item.thread_id, mode="full"
            )
        except Exception as e:  # noqa: BLE001
            result = {"error_type": "Unreachable", "error": str(e)}
    finally:
        await adapter.close()
    if decisions._is_error(result):
        return f"スレッドを読めませんでした（{result.get('error_type', '?')}）。"
    thread_meta = result.get("thread") or {}
    messages = result.get("messages") or []
    if decisions._thread_write_state(thread_meta) != "open":
        return "スレッドが閉じているか、状態を判定できません。"
    head = decisions._head_msg_id_from_thread(thread_meta)
    if head != item.head_msg_id:
        return f"表示した後にスレッドが進みました（{item.head_msg_id} → {head or '?'}）。"
    material, ok = await decisions._load_material(item.project, item.thread_id)
    if not ok or material is None:
        return "判断材料を読めませんでした。"
    if decisions._classify_judgement_state(material, head) != "fresh":
        return "判断材料がこのスレッドの最新の発言に対するものではありません。"
    if hints_module.material_fingerprint(material) != item.material_fp:
        return "表示した後に判断材料が差し替えられました。"
    if not await decisions._is_waiting_on_the_human(
        item.project, item.thread_id, messages, thread_meta
    ):
        return "いまは人の番ではありません。"
    return None


def _posted_msg_id(location: str) -> str:
    values = parse_qs(urlsplit(location).query).get("posted_msg") or [""]
    msg_id = values[0]
    return msg_id if decisions._is_addressable_id(msg_id) else ""


async def send_one(request: Request, item: BulkItem) -> BulkResult:
    """1 件を、判断ページのフォームと同じルート関数で送る。"""
    reason = await _moved_since_shown(item)
    if reason is not None:
        return BulkResult(item=item, outcome=OUTCOME_SKIPPED, message=reason)
    request.state.decision_error = None
    try:
        response = await chatroom_writes.post_message(
            request,
            item.project,
            item.thread_id,
            type="decide",
            author="human",
            content=item.content_value,
            next_participant=item.next_participant,
            decision_form="1",
            decision_freeform=item.draft_freeform,
            return_to=_RETURN_TO,
            # 「前例どおり送る」と同じ: 判例として残す (常設にしない・このプロジェクト)。
            prec_scope=precedents_module.DEFAULT_SCOPE,
        )
    except Exception as e:  # noqa: BLE001 — 1 件の失敗で残りを止めない。
        logger.warning(
            "Bulk approval post raised",
            project=item.project,
            thread_id=item.thread_id,
            error=str(e),
        )
        return BulkResult(
            item=item, outcome=OUTCOME_REFUSED, message=f"送れませんでした（{type(e).__name__}）。"
        )
    if response.status_code == 303:
        msg_id = _posted_msg_id(response.headers.get("location", ""))
        href = decisions._thread_page_url(item.project, item.thread_id)
        return BulkResult(
            item=item,
            outcome=OUTCOME_SENT,
            msg_id=msg_id,
            href=href + (f"#{msg_id}" if msg_id else ""),
        )
    message = getattr(request.state, "decision_error", None) or (
        f"送れませんでした（HTTP {response.status_code}）。"
    )
    return BulkResult(item=item, outcome=OUTCOME_REFUSED, message=str(message))


def _render(request: Request, context: dict[str, Any], *, status_code: int = 200) -> HTMLResponse:
    return templates.TemplateResponse(
        request,
        "decision_bulk.html",
        {"active_page": "board", "page_path": PAGE_PATH, "max_items": MAX_ITEMS, **context},
        status_code=status_code,
        headers={"Cache-Control": _NO_STORE},
    )


@router.get(PAGE_PATH, response_class=HTMLResponse)
async def bulk_page(request: Request) -> HTMLResponse:
    """前例どおりに送れる判断を、送る本文つきで並べる。何も書かない。"""
    page = await collect_rows(get_settings())
    return _render(
        request,
        {"rows": page.rows, "error": page.error, "notices": page.notices, "results": None},
    )


@router.post(PAGE_PATH, response_class=HTMLResponse)
async def bulk_send(request: Request) -> HTMLResponse:
    """チェックを付けたものを 1 件ずつ送る (順番に。並行にしない)。"""
    form = await request.form()
    items, refusal = parse_items(form)
    if refusal is not None:
        return _render(request, {"rows": [], "error": refusal, "results": None}, status_code=400)
    if not items:
        return _render(
            request,
            {
                "rows": [],
                "error": "チェックが付いていません。何も送っていません。",
                "results": None,
            },
            status_code=400,
        )
    results = [await send_one(request, item) for item in items]
    if any(r.outcome == OUTCOME_SENT for r in results):
        board._forget_cache()
    logger.info(
        "Bulk approval",
        sent=sum(r.outcome == OUTCOME_SENT for r in results),
        skipped=sum(r.outcome == OUTCOME_SKIPPED for r in results),
        refused=sum(r.outcome == OUTCOME_REFUSED for r in results),
    )
    return _render(request, {"rows": [], "error": "", "results": results})


__all__ = [
    "MAX_ITEMS",
    "OUTCOME_REFUSED",
    "OUTCOME_SENT",
    "OUTCOME_SKIPPED",
    "PAGE_PATH",
    "BulkItem",
    "BulkRow",
    "collect_rows",
    "compose_body",
    "parse_items",
    "router",
    "send_one",
]
