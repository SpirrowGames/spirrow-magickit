"""判断カードに前例と下書きを付ける (判例による一次対応 単位 2 §B・§C)。

材料が PUT されたら裏で 1 回作り (:func:`schedule_for_material`)、画面はそれを読む
(:func:`get_hint`)。作り方は経路で分かれる:

- 経路が ``next_human`` (role が自分で書いた ``NEXT: human``) → 前例の照合。
  :func:`magickit.web.precedent_search.search_precedents` (MCP の
  ``precedent_search`` と同じ関数) で、当てはまり引用が一致した判例の 1 件目を出す。
- 仕組みのフォールバック → **LLM を呼ばず**、経路ごとの定型文:

  - R6 ``already_reviewed`` (merge 待ちを除く) → 本文 ``NEXT: pr-review <PR>``、
    宛先は空 (送らない)
  - ``absent_next`` → :data:`DRAFT_ABSENT_NEXT`、宛先は直前の作者
  - guard (i)、対象 PR が merge 済み → :data:`DRAFT_GUARD_I_MERGED`、宛先は元の ``NEXT``

- それ以外 → ヒントなし。

R6 と guard (i) は材料の ``human_stop`` (mindwire ``conductor.human_stop`` が書き手の
文字列から分類した値) で見分ける。本文の言い回しからは分類しない。

**投稿はしない。** ヒントは判断フォームの初期値と、「前例どおり送る」フォームの
中身になるだけで、送るのは人のボタン (``chatroom_writes.post_message`` の同じ検査を
通る)。照合や GitHub の確認が失敗しても、ヒント無しでカードは今までどおり出る。

作り方の型は :mod:`magickit.web.decision_next` と同じ: 同じ材料は同時に 1 本
(``_INFLIGHT``)、結果は head と材料の指紋付きで 1 スレッド 1 行 (失敗も保存)、
差し替え前の材料の結果は保存しない (``_LATEST``)。
"""

from __future__ import annotations

import asyncio
import hashlib
import json
import re
from dataclasses import asdict, dataclass
from typing import Any

from magickit.config import Settings, get_settings
from magickit.core.decision_precedent_hints import (
    DecisionPrecedentHintStore,
    StoredPrecedentHint,
)
from magickit.mcp.tools import chatroom as chatroom_tools
from magickit.utils.logging import get_logger
from magickit.web import decision_next, precedent_search
from magickit.web import decisions as decisions_module
from magickit.web import escalation_labels as labels_module

logger = get_logger(__name__)

KIND_PRECEDENT = "precedent"
KIND_TEMPLATE = "template"
KIND_NONE = "none"

TEMPLATE_ALREADY_REVIEWED = "already_reviewed"
TEMPLATE_ABSENT_NEXT = "absent_next"
TEMPLATE_GUARD_I_MERGED = "guard_i_merged"

#: mindwire ``conductor.human_stop.HumanStop`` の値。
HUMAN_STOP_ALREADY_REVIEWED = "already_reviewed"
HUMAN_STOP_GUARD_I_REDIRECT = "guard_i_redirect"
_MERGE_WAIT_LANE = "merge_wait"

#: 定型文 (設計 §B の表の文面そのまま)。
DRAFT_ABSENT_NEXT = "承認済みの手順どおり継続。待機中の投稿にも NEXT を付ける"
DRAFT_GUARD_I_MERGED = "読み取りの確認のみ。進めてよい"
_PR_REVIEW_PREFIX = "NEXT: pr-review "

#: 経路 (escalation_labels の規則 1〜7) のうち、ここで使う 2 つ。
_ROUTE_NEXT_HUMAN = labels_module.ROUTE_NEXT_HUMAN
_ROUTE_ABSENT_NEXT = labels_module.ROUTE_STOP_REASONS["no_handoff_to_human"]

#: PR の書き方は mindwire の ``github.client.parse_pr_ref`` と同じ 2 つだけ
#: (URL と ``owner/repo#n``)。``#n`` だけの書き方は repo を決められないので数えない。
_PR_URL_RE = re.compile(r"github\.com/([A-Za-z0-9._-]+)/([A-Za-z0-9._-]+)/pull/(\d+)")
_PR_SHORT_RE = re.compile(r"\b([A-Za-z0-9.-]+)/([A-Za-z0-9._-]+)#(\d+)(?![^\W_])")
#: GitHub に PR の状態を聞く 1 回の上限。
_PR_STATE_TIMEOUT = 10.0

_HUMAN_NAMES = frozenset(n.casefold() for n in chatroom_tools.HUMAN_IDENTITY_NAMES)
_SYSTEM_AUTHORS = frozenset(a.casefold() for a in labels_module.SYSTEM_AUTHORS)

_INFLIGHT: dict[tuple[str, str, str, str], asyncio.Task[PrecedentHint]] = {}
_LATEST: dict[tuple[str, str], tuple[str, str]] = {}
_STORE_LOCKS: dict[tuple[str, str], asyncio.Lock] = {}
_BACKGROUND: set[asyncio.Task[None]] = set()


@dataclass(frozen=True)
class PrecedentHint:
    """1 つの材料に付けるヒント。

    ``recipient`` は ``None`` なら提案に含めない (前例の照合。宛先は
    ``decision_next`` の既定のまま)、``""`` なら「宛先を送らない」。
    """

    head_msg_id: str
    material_fp: str
    kind: str
    outcome: str
    template: str | None = None
    match: dict[str, Any] | None = None
    option_id: str | None = None
    draft_freeform: str = ""
    recipient: str | None = None
    pr_ref: str | None = None
    error: str | None = None
    tier: str = ""

    def payload(self) -> dict[str, Any]:
        """保存する形 (store の ``hint``)。鍵と状態は別の列に持つ。"""
        data = asdict(self)
        for key in ("head_msg_id", "material_fp", "kind", "outcome", "error", "tier"):
            data.pop(key)
        return data

    @classmethod
    def from_stored(cls, stored: StoredPrecedentHint) -> PrecedentHint:
        hint = stored.hint
        match = hint.get("match")
        return cls(
            head_msg_id=stored.head_msg_id,
            material_fp=stored.material_fp,
            kind=stored.kind,
            outcome=stored.outcome,
            template=_str_or_none(hint.get("template")),
            match=match if isinstance(match, dict) else None,
            option_id=_str_or_none(hint.get("option_id")),
            draft_freeform=str(hint.get("draft_freeform") or ""),
            recipient=hint.get("recipient") if isinstance(hint.get("recipient"), str) else None,
            pr_ref=_str_or_none(hint.get("pr_ref")),
            error=stored.error,
            tier=stored.tier,
        )


def _str_or_none(value: Any) -> str | None:
    return value if isinstance(value, str) and value else None


def material_fingerprint(material: dict[str, Any]) -> str:
    """ヒントに効く材料の中身の指紋。

    問いと選択肢 (``decision_next`` と同じ拾い方) に加えて、経路を決める値
    (``stop_reason`` / ``parked_lane`` / ``protocol_violation``) と ``human_stop`` を
    入れる: head が同じまま停止の種類だけ送り直されたら、作り直す。
    """
    ids = decision_next.option_ids(material)
    options = [
        [opt.get("id"), opt.get("label"), opt.get("gain") or "", opt.get("loss") or ""]
        for opt in material.get("options") or []
        if isinstance(opt, dict) and opt.get("id") in ids
    ]
    payload = json.dumps(
        {
            "question": material.get("question") or "",
            "options": options,
            "stop_reason": material.get("stop_reason"),
            "parked_lane": material.get("parked_lane"),
            "protocol_violation": material.get("protocol_violation"),
            "human_stop": material.get("human_stop"),
            "human_stop_pr_ref": material.get("human_stop_pr_ref"),
        },
        ensure_ascii=False,
        sort_keys=True,
    )
    return hashlib.sha256(payload.encode("utf-8")).hexdigest()[:32]


def route_of(
    messages: list[dict[str, Any]],
    thread_meta: dict[str, Any],
    material: dict[str, Any],
) -> str:
    """経路 (ラベルと同じ規則 1〜7)。判例の行の ``route`` と同じ決め方。"""
    authors = labels_module._label_authors()
    head_row = labels_module._head_row_from_material(material)
    event = labels_module._resolve_label_event(messages, thread_meta, material, authors)
    if event is not None:
        return labels_module._route_for_event(event.target, authors, head_row)
    return labels_module._route_from_head(head_row)


def _upto_head(messages: list[dict[str, Any]], head: str) -> list[dict[str, Any]]:
    for i, msg in enumerate(messages):
        if msg.get("msg_id") == head:
            return messages[: i + 1]
    return []


def _is_role_author(author: str) -> bool:
    key = author.strip().casefold()
    return bool(key) and key not in _SYSTEM_AUTHORS and key not in _HUMAN_NAMES


def previous_author(messages: list[dict[str, Any]], head: str) -> str:
    """head まで (head を含む) で最後に書いた role の作者。仕組みと人は除く。"""
    for msg in reversed(_upto_head(messages, head)):
        author = str(msg.get("author") or "")
        if _is_role_author(author):
            return author
    return ""


def pr_refs(text: str) -> list[tuple[str, str, int]]:
    """本文に出てくる PR (重複なし、出てきた順)。"""
    found: list[tuple[str, str, int]] = []
    seen: set[tuple[str, str, int]] = set()
    for regex in (_PR_URL_RE, _PR_SHORT_RE):
        for m in regex.finditer(text or ""):
            ref = (m.group(1), m.group(2), int(m.group(3)))
            key = (ref[0].casefold(), ref[1].casefold(), ref[2])
            if key not in seen:
                seen.add(key)
                found.append(ref)
    return found


async def pr_merged(owner: str, repo: str, number: int) -> bool | None:
    """PR が merge 済みか。分からなければ ``None`` (呼び手は下書きを作らない)。"""
    from magickit.core.pr_watch import _first_json_payload  # noqa: PLC0415
    from magickit.mcp.github_dispatch import _mcp_call, _resolve_pat  # noqa: PLC0415

    try:
        pat = _resolve_pat("GITHUB_MCP_PAT_IMPLEMENTER")
        result = await asyncio.wait_for(
            _mcp_call(
                "tools/call",
                {
                    "name": "pull_request_read",
                    "arguments": {
                        "method": "get",
                        "owner": owner,
                        "repo": repo,
                        "pullNumber": number,
                    },
                },
                pat,
            ),
            timeout=_PR_STATE_TIMEOUT,
        )
    except Exception as e:  # noqa: BLE001 - 分からない = 下書きを作らない
        logger.warning(
            "decision precedent: PR state unreadable",
            pr=f"{owner}/{repo}#{number}", error=f"{type(e).__name__}: {e}"[:300],
        )
        return None
    payload = _first_json_payload(result)
    if not isinstance(payload, dict):
        return None
    merged = payload.get("merged")
    return merged if isinstance(merged, bool) else None


def _none(head: str, fp: str, outcome: str, error: str | None = None) -> PrecedentHint:
    return PrecedentHint(
        head_msg_id=head, material_fp=fp, kind=KIND_NONE, outcome=outcome, error=error
    )


def _template(
    head: str, fp: str, template: str, draft: str, recipient: str, pr_ref: str | None = None
) -> PrecedentHint:
    return PrecedentHint(
        head_msg_id=head,
        material_fp=fp,
        kind=KIND_TEMPLATE,
        outcome=template,
        template=template,
        draft_freeform=draft,
        recipient=recipient,
        pr_ref=pr_ref,
    )


async def _guard_i_hint(
    messages: list[dict[str, Any]], head: str, fp: str
) -> PrecedentHint:
    """guard (i): 止められた投稿 (relay の直前の role の投稿) の PR が 1 本で merge 済みなら。"""
    upto = _upto_head(messages, head)
    held = next(
        (m for m in reversed(upto[:-1]) if _is_role_author(str(m.get("author") or ""))),
        None,
    )
    if held is None:
        return _none(head, fp, "guard_i:no_held_post")
    body = str(held.get("content") or "")
    target = decisions_module._last_next_target(body)
    if not target or target.casefold() in _HUMAN_NAMES:
        return _none(head, fp, "guard_i:no_next")
    refs = pr_refs(body)
    if len(refs) != 1:
        return _none(head, fp, f"guard_i:pr_refs={len(refs)}")
    owner, repo, number = refs[0]
    merged = await pr_merged(owner, repo, number)
    if merged is not True:
        return _none(
            head, fp, "guard_i:not_merged" if merged is False else "guard_i:pr_state_unknown"
        )
    return _template(
        head, fp, TEMPLATE_GUARD_I_MERGED, DRAFT_GUARD_I_MERGED, target,
        pr_ref=f"{owner}/{repo}#{number}",
    )


async def compute_hint(
    project: str,
    thread_id: str,
    material: dict[str, Any],
    messages: list[dict[str, Any]],
    thread_meta: dict[str, Any],
    *,
    settings: Settings,
) -> PrecedentHint:
    """この材料のヒントを作る。照合・GitHub の失敗は ``kind = none`` で返す (投げない)。"""
    head = str(material.get("head_msg_id") or "")
    fp = material_fingerprint(material)
    human_stop = material.get("human_stop")
    if human_stop == HUMAN_STOP_ALREADY_REVIEWED:
        ref = str(material.get("human_stop_pr_ref") or "").strip()
        if material.get("parked_lane") == _MERGE_WAIT_LANE or not ref:
            return _none(head, fp, "already_reviewed:not_drafted")
        return _template(
            head, fp, TEMPLATE_ALREADY_REVIEWED, f"{_PR_REVIEW_PREFIX}{ref}", "", pr_ref=ref
        )
    if human_stop == HUMAN_STOP_GUARD_I_REDIRECT:
        return await _guard_i_hint(messages, head, fp)
    route = route_of(messages, thread_meta, material)
    if route == _ROUTE_ABSENT_NEXT:
        author = previous_author(messages, head)
        if not author:
            return _none(head, fp, "absent_next:no_author")
        return _template(head, fp, TEMPLATE_ABSENT_NEXT, DRAFT_ABSENT_NEXT, author)
    if route != _ROUTE_NEXT_HUMAN:
        return _none(head, fp, f"route:{route}")
    question = str(material.get("question") or "").strip()
    if not question:
        return _none(head, fp, "no_question")
    result = await precedent_search.search_precedents(
        project=project,
        question=question,
        options=material.get("options") if isinstance(material.get("options"), list) else None,
        thread_id=thread_id,
        settings=settings,
    )
    if result.outcome != precedent_search.OUTCOME_HITS or not result.matches:
        return PrecedentHint(
            head_msg_id=head,
            material_fp=fp,
            kind=KIND_NONE,
            outcome=result.outcome,
            error=result.error,
            tier=settings.precedent_match_tier,
        )
    best = result.matches[0]
    return PrecedentHint(
        head_msg_id=head,
        material_fp=fp,
        kind=KIND_PRECEDENT,
        outcome=result.outcome,
        match=best.summary(),
        option_id=best.option_id,
        draft_freeform=best.draft_freeform,
        tier=settings.precedent_match_tier,
    )


def _store(settings: Settings) -> DecisionPrecedentHintStore:
    return DecisionPrecedentHintStore(db_path=settings.db_path)


async def stored_hint(
    project: str, thread_id: str, material: dict[str, Any] | None, settings: Settings | None = None
) -> PrecedentHint | None:
    """この材料 (head と指紋) の保存済みのヒント。読めなければ ``None``。"""
    if not material or not material.get("head_msg_id"):
        return None
    settings = settings or get_settings()
    try:
        stored = await _store(settings).get(
            project=project,
            thread_id=thread_id,
            head_msg_id=str(material.get("head_msg_id") or ""),
            material_fp=material_fingerprint(material),
        )
    except Exception as e:  # noqa: BLE001 - 読めなければ作り直しに倒す
        logger.warning(
            "decision precedent hint unreadable",
            project=project, thread_id=thread_id, error=str(e),
        )
        return None
    return PrecedentHint.from_stored(stored) if stored is not None else None


async def _compute_and_store(
    project: str,
    thread_id: str,
    material: dict[str, Any],
    messages: list[dict[str, Any]],
    thread_meta: dict[str, Any],
    settings: Settings,
) -> PrecedentHint:
    """作って保存する。失敗も保存する (同じ材料で作り直さないため)。"""
    head = str(material.get("head_msg_id") or "")
    fp = material_fingerprint(material)
    try:
        hint = await compute_hint(
            project, thread_id, material, messages, thread_meta, settings=settings
        )
    except Exception as e:  # noqa: BLE001 - ヒントの失敗で判断を止めない
        error = f"{type(e).__name__}: {e}"[:500]
        logger.warning(
            "decision precedent hint failed",
            project=project, thread_id=thread_id, head_msg_id=head, error=error,
        )
        hint = _none(head, fp, "error", error)
    lock = _STORE_LOCKS.setdefault((project, thread_id), asyncio.Lock())
    async with lock:
        latest = _LATEST.get((project, thread_id))
        if latest is not None and latest != (head, fp):
            logger.info(
                "decision precedent hint superseded, not stored",
                project=project, thread_id=thread_id, head_msg_id=head,
            )
            return hint
        try:
            await _store(settings).put(
                project=project,
                thread_id=thread_id,
                head_msg_id=head,
                material_fp=fp,
                kind=hint.kind,
                hint=hint.payload(),
                outcome=hint.outcome,
                error=hint.error,
                tier=hint.tier,
            )
        except Exception as e:  # noqa: BLE001 - 保存できなくても今回のヒントは使える
            logger.warning(
                "decision precedent hint not stored",
                project=project, thread_id=thread_id, error=str(e),
            )
    logger.info(
        "decision precedent hint",
        project=project, thread_id=thread_id, head_msg_id=head,
        kind=hint.kind, outcome=hint.outcome,
        precedent_id=(hint.match or {}).get("id"), error=hint.error,
    )
    return hint


def _start(
    project: str,
    thread_id: str,
    material: dict[str, Any],
    messages: list[dict[str, Any]],
    thread_meta: dict[str, Any],
    settings: Settings,
) -> asyncio.Task[PrecedentHint]:
    """同じ材料のヒントは 1 本だけ作る。"""
    key = (
        project,
        thread_id,
        str(material.get("head_msg_id") or ""),
        material_fingerprint(material),
    )
    task = _INFLIGHT.get(key)
    if task is not None and not task.done():
        return task
    task = asyncio.create_task(
        _compute_and_store(project, thread_id, material, messages, thread_meta, settings)
    )
    _INFLIGHT[key] = task
    task.add_done_callback(lambda _t, k=key: _INFLIGHT.pop(k, None))
    return task


async def get_hint(
    project: str,
    thread_id: str,
    material: dict[str, Any] | None,
    messages: list[dict[str, Any]],
    thread_meta: dict[str, Any],
    *,
    settings: Settings | None = None,
    wait_seconds: float | None = None,
) -> PrecedentHint | None:
    """描画用。保存済みならそれ、無ければ作り始めて少しだけ待つ。

    ``material`` は**新鮮な材料だけ**を渡すこと。何も得られなければ ``None``。
    """
    settings = settings or get_settings()
    if not settings.precedent_match_enabled or not material:
        return None
    if not material.get("head_msg_id"):
        return None
    stored = await stored_hint(project, thread_id, material, settings)
    if stored is not None:
        return stored
    task = _start(project, thread_id, material, messages, thread_meta, settings)
    wait = settings.precedent_hint_wait_seconds if wait_seconds is None else wait_seconds
    try:
        # shield: 待ちを打ち切っても裏で続け、次に開いたときに使う。
        return await asyncio.wait_for(asyncio.shield(task), timeout=wait)
    except TimeoutError:
        return None
    except Exception:  # noqa: BLE001 - _compute_and_store は投げないが念のため
        return None


def schedule_for_material(project: str, thread_id: str, material: dict[str, Any]) -> None:
    """材料が届いた直後に、裏でヒントを作り始める (応答は待たない)。"""
    settings = get_settings()
    if not settings.precedent_match_enabled or not material.get("head_msg_id"):
        return
    _LATEST[(project, thread_id)] = (
        str(material.get("head_msg_id") or ""),
        material_fingerprint(material),
    )

    async def _run() -> None:
        adapter = chatroom_tools._adapter()
        try:
            result = await adapter.get_thread(
                project=project, thread_id=thread_id, mode="full"
            )
        except Exception as e:  # noqa: BLE001
            logger.warning(
                "decision precedent hint: thread unreadable",
                project=project, thread_id=thread_id, error=str(e),
            )
            return
        finally:
            await adapter.close()
        if not isinstance(result, dict) or "error_type" in result:
            return
        messages = result.get("messages") or []
        thread_meta = result.get("thread") or {}
        # スレッドが材料の head より進んでいれば、その材料は画面に出ない。
        if thread_meta.get("last_msg_id") != material.get("head_msg_id"):
            return
        if await stored_hint(project, thread_id, material, settings) is not None:
            return
        await _start(project, thread_id, material, messages, thread_meta, settings)

    try:
        task = asyncio.get_running_loop().create_task(_run())
    except RuntimeError:  # ループの外 (同期テスト等) では何もしない
        return
    _BACKGROUND.add(task)
    task.add_done_callback(_BACKGROUND.discard)


def card_context(
    hint: PrecedentHint | None,
    *,
    choice_options: list[dict[str, str]],
    participant_choices: list[str],
) -> dict[str, Any] | None:
    """判断フォームに出す形。出さないときは ``None``。

    - 選択肢: 今の選択肢に無い id は落とす (「自由記述だけ」の radio になる)。
    - 宛先: ``None`` は提案に含めない (``decision_next`` の既定)。``""`` は「宛先を
      送らない」。名前が select の候補 (Prismind 登録済み) に無ければ、その名前は
      使わず ``None`` に落とす (人が選ぶ)。
    """
    if hint is None or hint.kind not in (KIND_PRECEDENT, KIND_TEMPLATE):
        return None
    option = next((o for o in choice_options if o["id"] == hint.option_id), None)
    recipient = hint.recipient
    recipient_dropped = False
    if recipient and recipient not in participant_choices:
        recipient = None
        recipient_dropped = True
    match = hint.match or {}
    match_url = None
    if match.get("project") and match.get("thread_id"):
        match_url = decisions_module._thread_page_url(
            str(match["project"]), str(match["thread_id"])
        ) + (f"#{match['decide_msg_id']}" if match.get("decide_msg_id") else "")
    return {
        "kind": hint.kind,
        "template": hint.template,
        "match": match or None,
        "match_url": match_url,
        "option_id": option["id"] if option else None,
        "option_label": option["label"] if option else None,
        "content_value": option["value"] if option else decisions_module._FREEFORM_ONLY_VALUE,
        "draft_freeform": hint.draft_freeform,
        "recipient": recipient,
        "recipient_dropped": recipient_dropped,
        "pr_ref": hint.pr_ref,
        # まとめて承認 (単位 3) が、送る直前に「表示したときから動いていない」を確かめる。
        "head_msg_id": hint.head_msg_id,
        "material_fp": hint.material_fp,
    }


def suggestion_columns(
    hint: PrecedentHint | None,
    *,
    chosen_option: str | None,
    freeform: str,
    next_participant: str,
) -> dict[str, Any]:
    """判例の行に残す「提案どおりか、変えたか」(設計 §C)。ヒントが無ければ空。

    提案どおり = 選んだ選択肢・自由記述 (前後の空白を除く) が提案と同じ。宛先が
    提案に含まれるとき (定型文) は宛先も同じ。
    """
    if hint is None or hint.kind not in (KIND_PRECEDENT, KIND_TEMPLATE):
        return {}
    followed = (
        (chosen_option or None) == (hint.option_id or None)
        and (freeform or "").strip() == hint.draft_freeform.strip()
        and (hint.recipient is None or (next_participant or "") == hint.recipient)
    )
    return {
        "hint_kind": hint.kind,
        "hint_precedent_id": (hint.match or {}).get("id"),
        "hint_followed": followed,
        "hint": {
            "template": hint.template,
            "option_id": hint.option_id,
            "draft_freeform": hint.draft_freeform,
            "recipient": hint.recipient,
            "quote": (hint.match or {}).get("quote"),
            "head_msg_id": hint.head_msg_id,
        },
    }


def drain_for_tests() -> list[asyncio.Task[Any]]:
    """テスト用: 進行中の task を返す (待ち合わせに使う)。"""
    return [*list(_INFLIGHT.values()), *list(_BACKGROUND)]


__all__ = [
    "DRAFT_ABSENT_NEXT",
    "DRAFT_GUARD_I_MERGED",
    "KIND_NONE",
    "KIND_PRECEDENT",
    "KIND_TEMPLATE",
    "TEMPLATE_ABSENT_NEXT",
    "TEMPLATE_ALREADY_REVIEWED",
    "TEMPLATE_GUARD_I_MERGED",
    "PrecedentHint",
    "card_context",
    "compute_hint",
    "drain_for_tests",
    "get_hint",
    "material_fingerprint",
    "pr_merged",
    "pr_refs",
    "previous_author",
    "route_of",
    "schedule_for_material",
    "stored_hint",
    "suggestion_columns",
]
