r"""判例の記録 — 判例による一次対応 単位 1 (A) の web 側.

設計: 「判例による一次対応 設計」(2026-12-09、
https://claude.ai/artifact/7mNVd7TqMcGDyWzneVRwwk ) §3 A。

何をするか
----------

- 判断ページ (と、やることの右ペイン) から裁定を送ったとき、送信が成功した
  後で :class:`magickit.core.precedents.PrecedentStore` に 1 行書く。中身は
  送信時点の判断材料 (問い・選択肢・推奨・未確定事項)、人の答え (選んだ
  選択肢・自由記述・宛先)、経路 (route / stop_reason / Jev)、ラベル。
- 裁定フォームに「次から同じ趣旨は前例どおりでよい」の印と、原則の一文と、
  適用範囲を足す。印を付けた判例だけが ``standing`` になる。
- 書いた行は Prismind の ``add_knowledge(category="precedent")`` で索引する
  (裏で 1 回、応答を待たない)。正本は SQLite。
- 読み出し ``GET /v1/precedents`` (件数と一致率を測るため)。

不変条件
--------

- **fail-open**: 判例の記録・索引が何で失敗しても、裁定の送信と 303 は今までと
  同じ。:func:`commit_precedent` は例外を投げない。
- **standing の拒否は送信の前**: 第 1・3・6 条のタグが付いた件を常設にしようと
  した、原則の一文が無い、タグを確かめられない ——— のどれかなら、裁定を
  送らずに 400 で入力を保ったまま描き直す (:func:`prepare_precedent`)。印を
  外せば今までどおり送れる ∴ 裁定の送信そのものは止めない。store も同じ規則で
  拒否する (二重の検査、:meth:`PrecedentStore.append`)。
- **自動で投稿しない**: このモジュールは Conclair に何も書かない。読むだけ。
- 判例にするのは「人の番だった」スレッドへの送信だけ
  (:func:`magickit.web.decisions._is_waiting_on_the_human`、判断ページが
  judgement で開く条件と同じ)。「判断待ちではありません」画面の書き足しは
  問いへの答えではないので判例にしない。

chatroom_writes との境界
------------------------

``chatroom_writes.py`` は語彙の制約 (msg-072 §1) で consumer 用語の literal を
持てない ∴ 判定はすべてこの module に置き、``chatroom_writes`` は
:func:`precedent_input_from_form` / :func:`prepare_precedent` /
:func:`commit_precedent` を呼ぶだけにする (ラベルと同じ形)。
"""

from __future__ import annotations

import asyncio
import functools
from dataclasses import dataclass
from typing import Any

from fastapi import APIRouter
from fastapi.responses import JSONResponse

from magickit.adapters.prismind import PrismindAdapter
from magickit.config import Settings, get_settings
from magickit.core.precedents import (
    DEFAULT_SCOPE,
    NON_STANDING_RULE_TAGS,
    PRINCIPLE_MAX,
    SCOPE_GLOBAL,
    SCOPE_PROJECT,
    SCOPE_THREAD,
    SCOPES,
    STATUS_RAW,
    STATUS_STANDING,
    STATUSES,
    PrecedentRefusedError,
    PrecedentStore,
    standing_blockers,
)
from magickit.utils.logging import get_logger
from magickit.utils.user import get_current_user
from magickit.web import decisions as decisions_module
from magickit.web import escalation_labels as labels_module

logger = get_logger(__name__)

router = APIRouter(tags=["precedents"])

_NO_STORE = "no-store, must-revalidate"

#: フォームの wire name (テンプレートもハンドラもここから読む)。
FIELD_STANDING = "_prec_standing"
FIELD_PRINCIPLE = "_prec_principle"
FIELD_SCOPE = "_prec_scope"

#: 適用範囲の選択肢 (表示順)。既定は ``project``。
SCOPE_CHOICES: tuple[tuple[str, str], ...] = (
    (SCOPE_PROJECT, "このプロジェクト（既定）"),
    (SCOPE_THREAD, "このスレッドだけ"),
    (SCOPE_GLOBAL, "全プロジェクト"),
)

#: Prismind の索引のカテゴリ (spirrow-prismind の ``KnowledgeTools.CATEGORIES``)。
INDEX_CATEGORY = "precedent"


def precedent_label(precedent_id: int | str) -> str:
    """表示用の判例番号 (``P-12``)。"""
    return f"P-{precedent_id}"


def index_source(precedent_id: int | str) -> str:
    """Prismind の索引の ``source``。検索結果から判例の行へ戻る鍵。"""
    return f"magickit:precedent:{precedent_id}"


# ---------------------------------------------------------------------------
# 文言 (送信前の拒否)
# ---------------------------------------------------------------------------

ERR_PRINCIPLE_REQUIRED = (
    "「次から同じ趣旨は前例どおりでよい」に印を付けたときは、原則の一文を書いてください。"
)
ERR_PRINCIPLE_TOO_LONG = f"原則の一文は {PRINCIPLE_MAX} 文字以内にしてください。"
ERR_SCOPE_INVALID = "判例の適用範囲の値が不正です。"
ERR_STANDING_UNVERIFIABLE = (
    "この件のラベル（当たる条）を確認できないため、常設の判例にできません。"
    "印を外して送るか、少し待ってから送り直してください。"
)
#: 第 1・3・6 条の説明 (フォームの注記とエラーで同じ文を使う)。
NON_STANDING_RULES_TEXT = (
    "第 1 条（金銭的コスト）・第 3 条（取り消せない操作・外部公開）"
    "・第 6 条（信頼境界）"
)


def standing_blocked_message(blockers: list[str]) -> str:
    """第 1・3・6 条のタグで常設を拒否したときの文。"""
    numbers = "・".join(
        f"第 {labels_module._rule_number(t)} 条" for t in blockers
    )
    return (
        f"{numbers}のタグが付いた件は、常設の判例にできません"
        f"（{NON_STANDING_RULES_TEXT}は常設の対象外です）。"
        "印を外して送ってください。"
    )


# ---------------------------------------------------------------------------
# store accessor (``escalation_labels._get_label_store`` と同じ形)
# ---------------------------------------------------------------------------


@functools.lru_cache(maxsize=1)
def _get_precedent_store() -> PrecedentStore:
    """process-singleton の ``PrecedentStore``。tests は関数ごと差し替える。"""
    return PrecedentStore(db_path=get_settings().db_path)


# ---------------------------------------------------------------------------
# 入力
# ---------------------------------------------------------------------------


@dataclass
class PrecedentInput:
    """人が裁定フォームで付けた判例の指定。手を加えない。"""

    standing: bool = False
    principle: str = ""
    scope: str = DEFAULT_SCOPE


def precedent_input_from_form(
    standing: str | None, principle: str | None, scope: str | None
) -> PrecedentInput | None:
    """フォームの生値から :class:`PrecedentInput` を作る。判例の欄が無いフォームなら ``None``。

    判例の欄 (``partials/precedent_fields.html``) を描いたフォームは、適用範囲の radio が
    既定で checked ∴ 必ず ``_prec_scope`` を送る。3 つとも無いのは欄を描いていない
    フォーム (「判断待ちではありません」の書き足し、deploy 前に開いたページ、直叩き)
    で、判例を作らず何も読まない (``_decision_form`` と同じ opt-in、G-1)。
    """
    if standing is None and principle is None and scope is None:
        return None
    return PrecedentInput(
        standing=standing == "1",
        principle=principle or "",
        scope=scope or DEFAULT_SCOPE,
    )


def input_refusal(submitted: PrecedentInput) -> str | None:
    """入力だけで決まる拒否 (IO なし)。通すなら ``None``。"""
    if submitted.scope not in SCOPES:
        return ERR_SCOPE_INVALID
    principle = submitted.principle.strip()
    if len(principle) > PRINCIPLE_MAX:
        return ERR_PRINCIPLE_TOO_LONG
    if submitted.standing and not principle:
        return ERR_PRINCIPLE_REQUIRED
    return None


def form_context(submitted: PrecedentInput | None = None) -> dict[str, Any]:
    """裁定フォームの判例欄の描画 context (``partials/precedent_fields.html``)。"""
    current = submitted or PrecedentInput()
    return {
        "standing": current.standing,
        "principle": current.principle,
        "scope": current.scope if current.scope in SCOPES else DEFAULT_SCOPE,
        "scope_choices": SCOPE_CHOICES,
        "principle_max": PRINCIPLE_MAX,
        "field_standing": FIELD_STANDING,
        "field_principle": FIELD_PRINCIPLE,
        "field_scope": FIELD_SCOPE,
        "default_scope": DEFAULT_SCOPE,
        "non_standing_rules_text": NON_STANDING_RULES_TEXT,
    }


# ---------------------------------------------------------------------------
# 送信の前 (prepare) と後 (commit)
# ---------------------------------------------------------------------------


@dataclass
class PreparedPrecedent:
    """裁定を送る前に取り直した状態。``commit_precedent`` が行を作るのに使う。"""

    project: str
    thread_id: str
    submitted: PrecedentInput
    messages: list[dict[str, Any]] | None
    thread_meta: dict[str, Any]
    #: このカードの材料 (鮮度を問わない)。複写するのは ``material_fresh`` のときだけ。
    material: dict[str, Any] | None
    material_fresh: bool
    #: ラベルのイベントの key ``(target, anchor)``。決まらなければ ``None``。
    event_key: tuple[str, str] | None
    route: str
    #: anchor の heads 行 (または今の材料から作った同じ形)。経路の値の出どころ。
    head_row: dict[str, Any] | None
    #: 送る時点でカードに出ていた前例のヒント (``decision_precedents.PrecedentHint``)。
    #: 新鮮な材料のときだけ読む。無ければ ``None``。
    hint: Any = None


def _event_key(
    messages: list[dict[str, Any]],
    thread_meta: dict[str, Any],
    material: dict[str, Any] | None,
    label_input: Any,
    authors: frozenset[str],
) -> tuple[tuple[str, str] | None, labels_module.LabelEvent | None]:
    """ラベルを読むイベントの key と、サーバ側で求めたイベント。

    ラベル欄の ``_esc_target`` が送られていれば、ラベルの書き込みと同じ規則で
    正規化した key (:func:`escalation_labels._submitted_event_key`)。人が見た
    カードのイベントで、ラベルもそこに書かれる。無ければサーバ側で求めた
    イベント (:func:`escalation_labels._resolve_label_event`)。
    """
    event = labels_module._resolve_label_event(messages, thread_meta, material, authors)
    if label_input is not None and getattr(label_input, "target", ""):
        return labels_module._submitted_event_key(label_input, messages, authors), event
    if event is not None:
        return (event.target_msg_id, event.anchor_msg_id), event
    return None, None


async def _current_label(
    project: str, thread_id: str, key: tuple[str, str] | None
) -> dict[str, Any] | None:
    """イベントの今のラベル (``cleared`` なら ``None``)。読めなければ例外。"""
    if key is None:
        return None
    target, anchor = key
    rows = await labels_module._get_label_store().history(
        project=project, thread_id=thread_id, target_msg_id=target, anchor_msg_id=anchor
    )
    return labels_module._current(rows)


async def _tags_for_standing(
    project: str,
    thread_id: str,
    label_input: Any,
    key: tuple[str, str] | None,
) -> list[str] | None:
    """常設の検査に使うタグ。確かめられなければ ``None``。

    - ラベル欄で 3 値のどれかを選んだ → 送られたタグ (これから書かれる値)。
    - 取り消す (``cleared``) → タグ無し。
    - 未ラベル / 変更しない / ラベル欄が無い → イベントの今のラベルのタグ。
      イベントが決まらないときは「タグ無し」ではなく確かめられない (``None``)。
    """
    label = getattr(label_input, "label", None)
    if label in labels_module.LABEL_VALUES:
        return list(getattr(label_input, "tags", []) or [])
    if label == labels_module.LABEL_CLEARED:
        return []
    if key is None:
        return None
    try:
        current = await _current_label(project, thread_id, key)
    except Exception as e:  # noqa: BLE001 - 確かめられない = 常設は拒否
        logger.warning(
            "precedent: label read raised",
            project=project, thread_id=thread_id, error=str(e),
        )
        return None
    return list((current or {}).get("reason_tags") or [])


async def prepare_precedent(
    project: str,
    thread_id: str,
    submitted: PrecedentInput | None,
    label_input: Any,
    material: dict[str, Any] | None,
) -> tuple[PreparedPrecedent | None, str | None]:
    """裁定を送る**前**に、判例の行に要る状態を取り直し、常設を検査する。

    Returns ``(prepared, refusal)``。

    - ``refusal`` が ``None`` でなければ、裁定を送らずに 400 で描き直す。
      常設の指定 (印・原則・範囲) にだけ起きる。
    - ``prepared`` が ``None`` なら判例を書かない (判例の欄が無いフォーム、人の番では
      なかった、など)。

    ``submitted`` が ``None`` (判例の欄が無いフォーム) なら何も読まない。
    例外を投げない。常設を求めていないときは、何が起きても ``refusal=None``。
    """
    if submitted is None:
        return None, None
    refusal = input_refusal(submitted)
    if refusal is not None:
        return None, refusal
    try:
        return await _prepare(project, thread_id, submitted, label_input, material)
    except Exception as e:  # noqa: BLE001 - 判例のために裁定を止めない
        logger.warning(
            "precedent: prepare raised",
            project=project, thread_id=thread_id, error=str(e),
        )
        if submitted.standing:
            return None, ERR_STANDING_UNVERIFIABLE
        return None, None


async def _prepare(
    project: str,
    thread_id: str,
    submitted: PrecedentInput,
    label_input: Any,
    material: dict[str, Any] | None,
) -> tuple[PreparedPrecedent | None, str | None]:
    messages, thread_meta = await labels_module._fetch_thread(project, thread_id)
    if not messages:
        # スレッドが読めない: 人の番だったかも、イベントも決められない。
        if submitted.standing:
            return None, ERR_STANDING_UNVERIFIABLE
        logger.warning(
            "precedent: thread unreadable, not recorded",
            project=project, thread_id=thread_id,
        )
        return None, None
    if not await decisions_module._is_waiting_on_the_human(
        project, thread_id, messages, thread_meta
    ):
        # 判断待ちではないスレッドへの書き足し。問いへの答えではない。
        return None, None
    authors = labels_module._label_authors()
    key, event = _event_key(messages, thread_meta, material, label_input, authors)
    if submitted.standing:
        tags = await _tags_for_standing(project, thread_id, label_input, key)
        if tags is None:
            return None, ERR_STANDING_UNVERIFIABLE
        blockers = standing_blockers(tags)
        if blockers:
            return None, standing_blocked_message(blockers)
    head = decisions_module._head_msg_id_from_thread(thread_meta)
    fresh = decisions_module._classify_judgement_state(material, head) == "fresh"
    candidates = await labels_module._anchor_candidates(project, thread_id, material)
    head_row: dict[str, Any] | None = None
    if event is not None:
        head_row = candidates.get(event.anchor_msg_id)
        route = labels_module._route_for_event(event.target, authors, head_row)
    else:
        head_row = labels_module._head_row_from_material(material) if fresh else None
        route = labels_module._route_from_head(head_row)
    if head_row is None and fresh:
        head_row = labels_module._head_row_from_material(material)
    hint = None
    if fresh:
        # 遅延 import: decision_precedents はこの module を (precedent_search 経由で) 使う。
        from magickit.web import decision_precedents

        hint = await decision_precedents.stored_hint(project, thread_id, material)
    return (
        PreparedPrecedent(
            project=project,
            thread_id=thread_id,
            submitted=submitted,
            messages=messages,
            thread_meta=thread_meta,
            material=material,
            material_fresh=fresh,
            event_key=key,
            route=route,
            head_row=head_row,
            hint=hint,
        ),
        None,
    )


def _chosen_option(content_value: str, material: dict[str, Any] | None) -> str | None:
    """送られた選択肢の radio の値 (``"A: …"``) → 選択肢の id。自由記述だけなら ``None``。"""
    if not content_value or content_value == decisions_module._FREEFORM_ONLY_VALUE:
        return None
    for opt in decisions_module._choice_options_from_material(material):
        if opt["value"] == content_value:
            return opt["id"]
    return None


def build_row(
    prepared: PreparedPrecedent,
    *,
    decide_msg_id: str | None,
    content_value: str,
    freeform: str,
    next_participant: str,
    body: str,
    label_row: dict[str, Any] | None,
    provenance: dict[str, Any] | None,
) -> dict[str, Any]:
    """判例の 1 行 (``PrecedentStore.append`` に渡す形)。IO なし。"""
    material = prepared.material if prepared.material_fresh else None
    chosen = _chosen_option(content_value, material)
    recommendation = (material or {}).get("recommendation") or None
    followed = None if chosen is None or recommendation is None else chosen == recommendation
    head_row = prepared.head_row or {}
    return {
        "project": prepared.project,
        "thread_id": prepared.thread_id,
        "decide_msg_id": decide_msg_id or None,
        "head_msg_id": decisions_module._head_msg_id_from_thread(prepared.thread_meta),
        "question": (material or {}).get("question"),
        "options": (material or {}).get("options"),
        "recommendation": recommendation,
        "unknowns": (material or {}).get("unknowns"),
        "chosen_option": chosen,
        "freeform": freeform or None,
        # 実際に効く宛先: select の値、「宛先を送らない」なら本文の最後の NEXT: 行。
        "next_participant": decisions_module.effective_target(next_participant, body) or None,
        "followed_recommendation": followed,
        "route": prepared.route,
        "stop_reason": head_row.get("stop_reason"),
        "parked_lane": head_row.get("parked_lane"),
        "jev_p": head_row.get("jev_p"),
        "jev_rule": head_row.get("jev_rule"),
        "rules_hash": head_row.get("rules_hash"),
        "label": (label_row or {}).get("label"),
        "tags": list((label_row or {}).get("reason_tags") or []),
        "cause": (label_row or {}).get("cause"),
        "status": STATUS_STANDING if prepared.submitted.standing else STATUS_RAW,
        "scope": prepared.submitted.scope,
        "principle": prepared.submitted.principle.strip() or None,
        **{k: v for k, v in (provenance or {}).items() if k in ("actor_via", "actor_email")},
        **_suggestion_columns(prepared.hint, chosen, freeform, next_participant),
    }


def _suggestion_columns(
    hint: Any, chosen: str | None, freeform: str, next_participant: str
) -> dict[str, Any]:
    """「前例の提案どおりか、変えたか」(単位 2 §C)。ヒントが無ければ空。"""
    if hint is None:
        return {}
    from magickit.web import decision_precedents

    return decision_precedents.suggestion_columns(
        hint, chosen_option=chosen, freeform=freeform, next_participant=next_participant
    )


async def commit_precedent(
    prepared: PreparedPrecedent | None,
    *,
    decide_msg_id: str | None,
    content_value: str,
    freeform: str,
    next_participant: str,
    body: str,
    provenance: dict[str, Any] | None = None,
) -> dict[str, Any] | None:
    """裁定の送信が成功した**後**に判例を 1 行書く。例外を投げない。

    ラベルはこれより前に書かれている (``commit_decision_label``) ∴ イベントの
    今のラベルを読み直して写す。常設の行を store が拒否したとき (送信の前の
    検査の後でラベルが変わった) は ``raw`` で書き直し、記録は残す。
    """
    if prepared is None:
        return None
    try:
        label_row: dict[str, Any] | None = None
        try:
            label_row = await _current_label(
                prepared.project, prepared.thread_id, prepared.event_key
            )
        except Exception as e:  # noqa: BLE001 - ラベル列が空になるだけ
            logger.warning(
                "precedent: label read raised",
                project=prepared.project, thread_id=prepared.thread_id, error=str(e),
            )
        row = build_row(
            prepared,
            decide_msg_id=decide_msg_id,
            content_value=content_value,
            freeform=freeform,
            next_participant=next_participant,
            body=body,
            label_row=label_row,
            provenance=provenance,
        )
        store = _get_precedent_store()
        try:
            stored = await store.append(row)
        except PrecedentRefusedError as e:
            logger.warning(
                "precedent: standing refused by the store, stored as raw",
                project=prepared.project, thread_id=prepared.thread_id, reason=str(e),
            )
            stored = await store.append({**row, "status": STATUS_RAW})
    except Exception as e:  # noqa: BLE001 - 裁定は成立済み。判例だけ失敗扱い
        logger.warning(
            "precedent: commit raised",
            project=prepared.project, thread_id=prepared.thread_id, error=str(e),
        )
        return None
    schedule_index(stored)
    return stored


# ---------------------------------------------------------------------------
# Prismind の索引 (裏で 1 回、fail-open)
# ---------------------------------------------------------------------------

#: :func:`schedule_index` の task の参照置き場 (GC 対策、``decision_next`` と同じ)。
_BACKGROUND: set[asyncio.Task[None]] = set()


def index_content(row: dict[str, Any]) -> str:
    """索引に入れる本文。検索は問いで当てるので、問いを先頭に置く。"""
    lines = [
        f"判例 {precedent_label(row['id'])} ({row['project']} / {row['thread_id']}"
        f" / {row.get('decide_msg_id') or '-'})",
        f"状態: {row['status']} / 範囲: {row['scope']}",
    ]
    if row.get("question"):
        lines.append(f"問い: {row['question']}")
    for opt in row.get("options") or []:
        if isinstance(opt, dict) and opt.get("id") and opt.get("label"):
            lines.append(f"選択肢 {opt['id']}: {opt['label']}")
    if row.get("chosen_option"):
        lines.append(f"選んだ選択肢: {row['chosen_option']}")
    if row.get("freeform"):
        lines.append(f"自由記述: {row['freeform']}")
    if row.get("principle"):
        lines.append(f"原則: {row['principle']}")
    return "\n".join(lines)


def index_tags(row: dict[str, Any]) -> list[str]:
    """索引のタグ。``precedent:<id>`` は検索結果から行へ戻る予備の鍵。"""
    return [
        INDEX_CATEGORY,
        f"precedent:{row['id']}",
        f"status:{row['status']}",
        f"scope:{row['scope']}",
    ]


def index_project(row: dict[str, Any]) -> str:
    """索引の ``project``。``global`` の判例は空 (Prismind の一般知見) にする。

    Prismind の ``search_knowledge(project=X)`` は X の知見と project が空の知見だけを
    返す (spirrow-prismind ``KnowledgeTools.search_knowledge``)。``global`` の判例を
    元の project で索引すると、別の project の検索に出てこない。元の project は
    SQLite の行と索引の本文 1 行目に残る。
    """
    return "" if row.get("scope") == SCOPE_GLOBAL else str(row["project"])


async def index_precedent(row: dict[str, Any], *, settings: Settings | None = None) -> bool:
    """Prismind に索引を 1 件書く。書けたら ``True``。例外を投げない。"""
    settings = settings or get_settings()
    adapter = PrismindAdapter(
        sse_url=settings.prismind_url, timeout=settings.precedent_index_timeout_seconds
    )
    try:
        result = await asyncio.wait_for(
            adapter.add_knowledge(
                content=index_content(row),
                category=INDEX_CATEGORY,
                project=index_project(row),
                tags=index_tags(row),
                source=index_source(row["id"]),
                user=get_current_user(),
            ),
            timeout=settings.precedent_index_timeout_seconds,
        )
    except Exception as e:  # noqa: BLE001 - 索引は無くても正本は残る
        logger.warning(
            "precedent: index write failed",
            precedent_id=row.get("id"), error=f"{type(e).__name__}: {e}",
        )
        return False
    if isinstance(result, dict) and result.get("success") is False:
        # spirrow-prismind#43 の deploy 前は category が拒否される。
        logger.warning(
            "precedent: index write refused",
            precedent_id=row.get("id"), message=str(result.get("message"))[:300],
        )
        return False
    logger.info("precedent indexed", precedent_id=row.get("id"))
    return True


def schedule_index(row: dict[str, Any] | None) -> None:
    """裏で索引を書く (応答は待たない)。ループの外では何もしない。"""
    if not row:
        return
    settings = get_settings()
    if not settings.precedent_index_enabled:
        return
    try:
        task = asyncio.get_running_loop().create_task(
            _index_quietly(row, settings)
        )
    except RuntimeError:
        return
    _BACKGROUND.add(task)
    task.add_done_callback(_BACKGROUND.discard)


async def _index_quietly(row: dict[str, Any], settings: Settings) -> None:
    await index_precedent(row, settings=settings)


def drain_for_tests() -> list[asyncio.Task[Any]]:
    """テスト用: 進行中の索引 task。"""
    return list(_BACKGROUND)


# ---------------------------------------------------------------------------
# 読み出し
# ---------------------------------------------------------------------------


@router.get("/v1/precedents")
async def export_precedents(
    project: str | None = None,
    status: str | None = None,
    since: str | None = None,
) -> JSONResponse:
    """判例の export。``status`` はカンマ区切り (``raw,standing``)。

    **No auth here** (material API / ``/v1/escalation-labels`` と同じ規約、
    tailnet 限定)。返すのは材料 API と同じ問いの文面と、人が書いた自由記述。
    """
    statuses = [s.strip() for s in (status or "").split(",") if s.strip()]
    unknown = [s for s in statuses if s not in STATUSES]
    if unknown:
        return decisions_module._bad_request(
            "InvalidQuery", "status must be raw, standing or retired", status=status
        )
    try:
        rows = await _get_precedent_store().list_precedents(
            project=project or None, statuses=statuses, since=since or None
        )
    except Exception as e:  # noqa: BLE001
        logger.error("precedent export: store raised", error=str(e))
        return JSONResponse(
            status_code=503,
            content={"error_type": "PrecedentStoreUnavailable", "error": str(e), "details": {}},
        )
    return JSONResponse(
        status_code=200,
        content={"count": len(rows), "rows": rows},
        headers={"Cache-Control": _NO_STORE},
    )


__all__ = [
    "FIELD_PRINCIPLE",
    "FIELD_SCOPE",
    "FIELD_STANDING",
    "INDEX_CATEGORY",
    "NON_STANDING_RULE_TAGS",
    "PrecedentInput",
    "PreparedPrecedent",
    "build_row",
    "commit_precedent",
    "form_context",
    "index_precedent",
    "input_refusal",
    "precedent_input_from_form",
    "precedent_label",
    "prepare_precedent",
    "router",
    "schedule_index",
]
