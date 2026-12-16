"""判例のヒントを決定カードに載せる — 画面と送信の側.

thread: spirrow-magickit ``T-precedent-hints-on-decision-cards``
(Bohr 設計 v2 msg-2682 〜 v5 msg-2688、Einstein の go msg-2689)。

規則そのもの (分類・照合・提案・送信権) は
:mod:`magickit.core.decision_precedent_hints`。ここは

- カード 1 枚の提案を組み立てる :func:`card_hints` (画面の描画と、送信の直前の
  検証が**同じ関数**を通る ∴ 画面に出た提案と送る時点の提案が食い違わない)、
- Lexora light に照合させて結果を置く背景タスク (:func:`schedule_for_material`)、
- 採用した提案を送る経路の送信権の扱い (:func:`begin_send` / :func:`settle_send`)

を持つ。**このモジュールは web プロセス (main.py) でしか動かない。**

## Lexora を呼ぶ条件

``decision_precedent_hint_enabled`` (既定 ``false``、設計 v2「light の評価」:
評価に通った PR で ``true`` にする) が真で、カードが照合の対象
(:func:`magickit.core.decision_precedent_hints.classify_card` の順 3・4) の
ときだけ。仕組みの停止 (``human_stop`` がある、``next_human`` でない) では
呼ばない。有効な判例が 0 件なら呼ばずに空の結果を置く。定型文は LLM を使わない
ので、この設定に関係なく出る。
"""

from __future__ import annotations

import asyncio
import json
import re
from dataclasses import dataclass, field
from typing import Any

from magickit.adapters.lexora import LexoraAdapter
from magickit.config import Settings, get_settings
from magickit.core import decision_precedent_hints as dph
from magickit.core import discretion_precedents as dp
from magickit.utils.logging import get_logger

logger = get_logger(__name__)

#: 要求する tier (12-14 の裁定で費用計上の免除は light と heavy だけ)。
REQUESTED_TIER = "light"
_MAX_TOKENS = 1200

#: 定型文の計画に入れる ``precedents_hash`` (判例に依存しない)。
TEMPLATE_PRECEDENTS_HASH = "-"

#: pending / unknown のカードに出す文 (設計 v5 Obj-4-4)。
UNSETTLED_NOTICE = (
    "この提案は送信中か、結果が分かりません（取得した時刻 {claimed_at}）。"
    "スレッドを確かめてから、必要なら手で送ってください。"
    "送信中の投稿があとから届くこともあるので、手で送ると同じ内容が 2 回投稿されることがあります。"
)
INVALID_NOTICE = "提案が無効になったので採用を外しました。入力した内容はそのまま残しています。"
# 「提案を下書きに使う」(GET ``?adopt=``) で id が合わないとき。GET は入力中の
# 値を運ばないので、「残しています」とは言わない。
# Pinned by tests/unit/test_precedent_hints_web.py::test_draft_adoption_with_stale_id_keeps_hidden_disabled.
ADOPT_STALE_NOTICE = (
    "提案が無効になったので、下書きには入れませんでした。入力欄は初めの状態です。"
    "入力中の内容があった場合は、もう一度入れてください。"
)
ALREADY_CLAIMED_NOTICE = (
    "この提案はもう送信済みか送信中です。スレッドを確かめてから、必要なら手で送ってください。"
)
#: 送信権を取れなかった拒否の機械向けの理由 (表示の文とは別に持つ)。
REFUSAL_ALREADY_CLAIMED = "already_claimed"


@dataclass(frozen=True)
class SendRefusal:
    """:func:`begin_send` の拒否。``notice`` は人に見せる文、``code`` は機械向けの理由。

    理由は拒否を作った場所で決めて運ぶ ∴ 呼び手 (まとめて承認) は文を比べない。
    文を変えても分類は変わらない。
    Pinned by tests/unit/test_precedent_hints_web.py::test_begin_send_refusal_carries_code
    and tests/unit/test_decision_bulk.py::test_bulk_and_single_send_race_posts_once.
    """

    notice: str
    code: str = ""

_INFLIGHT: dict[tuple[str, str, str, str, str], asyncio.Task[dph.Verified]] = {}
_BACKGROUND: set[asyncio.Task[None]] = set()


def _hint_store(settings: Settings) -> dph.DecisionPrecedentHintStore:
    return dph.DecisionPrecedentHintStore(db_path=settings.db_path)


def claim_store(settings: Settings | None = None) -> dph.DecisionProposalClaimStore:
    settings = settings or get_settings()
    return dph.DecisionProposalClaimStore(db_path=settings.db_path)


def shown_store(settings: Settings | None = None) -> dph.DecisionPrecedentShownStore:
    settings = settings or get_settings()
    return dph.DecisionPrecedentShownStore(db_path=settings.db_path)


def _precedent_store(settings: Settings) -> dp.DiscretionPrecedentStore:
    return dp.DiscretionPrecedentStore(db_path=settings.db_path)


# ---------------------------------------------------------------------------
# Lexora
# ---------------------------------------------------------------------------


SYSTEM_PROMPT = (
    "You check whether standing precedents apply to a question put to a person. "
    "You do not answer the question and you do not pick an option.\n\n"
    "For EACH precedent given, decide whether it applies to the question. A precedent "
    "applies only when one of its applies_when conditions holds and none of its "
    "does_not_apply_when conditions holds.\n"
    "Answer with JSON only: "
    '{"results": [{"precedent_id": str, "version": int, "applies": bool, '
    '"excluded_by": int|null, "quote": str}, ...]} with exactly one element per '
    "precedent. excluded_by is the 0-based index of the does_not_apply_when "
    "condition that holds, or null. quote is a verbatim span copied from the "
    "precedent's principle or applies_when that shows why it applies (empty when it "
    "does not apply)."
)


def build_user_prompt(material: dict[str, Any], precedents: list[dict[str, Any]]) -> str:
    options = "\n".join(
        f"- {o.get('id')}: {o.get('label')}"
        for o in material.get("options") or []
        if isinstance(o, dict)
    )
    items = [
        {
            "precedent_id": p["precedent_id"],
            "version": p["version"],
            "kind": p["kind"],
            "principle": p["principle"],
            "applies_when": p["applies_when"],
            "does_not_apply_when": dict(enumerate(p["does_not_apply_when"])),
        }
        for p in precedents
    ]
    return (
        f"Question:\n{material.get('question') or ''}\n\nOptions:\n{options}\n\n"
        f"Precedents:\n{json.dumps(items, ensure_ascii=False, indent=1)}"
    )


def response_format() -> dict[str, Any]:
    return {
        "type": "json_schema",
        "json_schema": {
            "name": "precedent_hints",
            "schema": {
                "type": "object",
                "required": ["results"],
                "additionalProperties": False,
                "properties": {
                    "results": {
                        "type": "array",
                        "items": {
                            "type": "object",
                            "required": [
                                "precedent_id", "version", "applies", "excluded_by", "quote",
                            ],
                            "additionalProperties": False,
                            "properties": {
                                "precedent_id": {"type": "string"},
                                "version": {"type": "integer"},
                                "applies": {"type": "boolean"},
                                "excluded_by": {"type": ["integer", "null"]},
                                "quote": {"type": "string"},
                            },
                        },
                    }
                },
            },
        },
    }


_FENCE = re.compile(r"\A```(?:json)?[ \t]*\r?\n(?P<body>.*)\r?\n```\Z", re.S)


def _no_duplicate_keys(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
    """同じ object に同じキーが 2 度あれば ``ValueError``。

    既定の decoder は後の値だけを残すので、``applies`` が true と false の
    両方を持つ要素や、``results`` が 2 つある応答が、検証の前に片方へ
    書き換わってしまう (PR #179 gate round 4 Obj-4-1)。
    Pinned by ``tests/unit/test_precedent_hints_web.py::test_parse_reply``.
    """
    out: dict[str, Any] = {}
    for k, v in pairs:
        if k in out:
            raise ValueError(f"duplicate key: {k!r}")
        out[k] = v
    return out


def parse_reply(text: str | None) -> Any:
    """Lexora の応答文を JSON 文書として読む。読めなければ ``None``。

    応答全体を 1 つの JSON 文書として読む。認めるのは前後の空白と、全体を
    囲む Markdown の code fence (```` ``` ```` または ```` ```json ````) だけ。
    文中から ``{...}`` を抜き出すことはしない: 配列などに包まれた応答の
    中身だけを拾うと、外側の形の崩れが検証に届かなくなる (PR #179 gate
    round 3 Obj-3-1)。``None`` は :func:`dph.verify_response` で
    ``MALFORMED_RESPONSE`` になり、キャッシュに置かれない。fence の行末は
    LF と CRLF の両方を認める (Obj-4-2)。どの深さでも object に同じキーが
    重なっていれば読めないものとして ``None`` を返す (Obj-4-1)。

    Pinned by ``tests/unit/test_precedent_hints_web.py::test_parse_reply``.
    """
    body = (text or "").strip()
    m = _FENCE.match(body)
    if m:
        body = m.group("body").strip()
    try:
        return json.loads(body, object_pairs_hook=_no_duplicate_keys)
    except (ValueError, TypeError):
        return None


async def infer(
    material: dict[str, Any], precedents: list[dict[str, Any]], *, settings: Settings
) -> dph.Verified:
    """Lexora に 1 回聞いて照合する。失敗は ``error`` 付きの空の結果。

    ログに出すのは ID・version・添字だけで、LLM が書いた文は残さない
    (設計 v2 Obj-1-14)。
    """
    if not precedents:
        return dph.Verified()
    lexora = LexoraAdapter(
        base_url=settings.lexora_url, timeout=settings.decision_precedent_hint_timeout_seconds
    )
    try:
        text = await asyncio.wait_for(
            lexora.chat(
                messages=[
                    {"role": "system", "content": SYSTEM_PROMPT},
                    {"role": "user", "content": build_user_prompt(material, precedents)},
                ],
                max_tokens=_MAX_TOKENS,
                temperature=0,
                model=REQUESTED_TIER,
                response_format=response_format(),
            ),
            timeout=settings.decision_precedent_hint_timeout_seconds,
        )
        payload = parse_reply(text)
        verified = dph.verify_response(payload, precedents)
    except Exception as e:  # noqa: BLE001 - 照合の失敗でカードを止めない
        return dph.Verified(error=type(e).__name__)
    finally:
        await lexora.close()
    logger.info(
        "precedent hints",
        matched=[m.ref() for m in verified.matches],
        ask_broken=verified.ask_broken,
    )
    return verified


async def _compute_and_store(
    key: tuple[str, str, str, str, str],
    material: dict[str, Any],
    precedents: list[dict[str, Any]],
    settings: Settings,
) -> dph.Verified:
    project, thread_id, head, fp, ph = key
    verified = await infer(material, precedents, settings=settings)
    if verified.error is not None:
        # 失敗 (タイムアウトなど) は置かない ∴ 次に開いたときにもう一度聞く。
        # Pinned by tests/unit/test_precedent_hints_web.py::test_infer_error_is_not_cached.
        return verified
    try:
        # 自分のキーで書くだけ。読む側は今のキーと完全に一致する行しか使わない
        # ∴ 古いタスクが後から書いても画面には出ない (設計 v2 B)。
        await _hint_store(settings).put(
            project=project, thread_id=thread_id, head_msg_id=head, material_fp=fp,
            precedents_hash=ph, verified=verified, tier=REQUESTED_TIER,
        )
    except Exception as e:  # noqa: BLE001
        logger.warning("precedent hints not stored", project=project, error=str(e))
    return verified


def _start(
    key: tuple[str, str, str, str, str],
    material: dict[str, Any],
    precedents: list[dict[str, Any]],
    settings: Settings,
) -> asyncio.Task[dph.Verified]:
    task = _INFLIGHT.get(key)
    if task is not None and not task.done():
        return task
    task = asyncio.create_task(_compute_and_store(key, material, precedents, settings))
    _INFLIGHT[key] = task
    task.add_done_callback(lambda _t, k=key: _INFLIGHT.pop(k, None))
    return task


# ---------------------------------------------------------------------------
# カード 1 枚の提案
# ---------------------------------------------------------------------------


@dataclass
class Proposal:
    proposal_id: str
    plan: dict[str, Any]
    plan_hash: str
    group: str  # ``template:<route>`` / ``precedent:<kind>``
    body: str
    target: str
    option_id: str

    @property
    def adopted_value(self) -> str:
        """hidden ``_adopted_proposal`` の値。"""
        return f"{self.proposal_id} {self.plan_hash}"


@dataclass
class CardHints:
    gate: str = dph.GATE_NONE
    template: dph.Template | None = None
    decision: dph.Decision = field(default_factory=dph.Decision)
    proposal: Proposal | None = None
    claim: dict[str, Any] | None = None
    material_fp: str = ""
    precedents_hash: str = ""
    head_msg_id: str = ""

    @property
    def blocked(self) -> bool:
        """送信権が pending / unknown (提案のボタンも一括の対象も出さない)。"""
        return bool(self.claim) and self.claim.get("state") in dph.CLAIM_BLOCKING

    @property
    def buttons(self) -> bool:
        return self.proposal is not None and self.claim is None

    def notice(self) -> str:
        if self.blocked:
            return UNSETTLED_NOTICE.format(claimed_at=(self.claim or {}).get("claimed_at", ""))
        return ""

    def shown_subjects(self) -> list[str]:
        out: list[str] = []
        if self.proposal is not None:
            out.append(f"proposal:{self.proposal.proposal_id}|{self.proposal.group}")
        for m in self.decision.basis:
            out.append(f"precedent:{m.ref()}:basis")
        for m in self.decision.reference:
            out.append(f"precedent:{m.ref()}:reference")
        return out


def _head_msg(messages: list[dict[str, Any]], head: str) -> dict[str, Any] | None:
    for msg in messages:
        if msg.get("msg_id") == head:
            return msg
    return None


def _sendable(body: str, target: str, material: dict[str, Any]) -> bool:
    """既存の裁定フォームが受け付ける形か (設計 v2 Obj-1-4)。"""
    from magickit.web.decisions import (
        no_target_refusal,
        spawn_blocked_of,
        unspawnable_ack_refusal,
    )

    if not target and no_target_refusal(body) is not None:
        return False
    refusal, _ = unspawnable_ack_refusal(
        spawn_blocked=spawn_blocked_of(material), next_participant=target, body=body, ack=""
    )
    return refusal is None


async def card_hints(
    project: str,
    thread_id: str,
    material: dict[str, Any] | None,
    messages: list[dict[str, Any]],
    thread_meta: dict[str, Any],
    participant_choices: list[str],
    *,
    settings: Settings | None = None,
    compute: bool = True,
    wait_seconds: float | None = None,
) -> CardHints:
    """カード 1 枚のヒント。``compute=False`` なら Lexora を呼ばない (送信の検証)。

    材料が新鮮 (head がスレッドの末尾) でなければ何も出さない。
    """
    from magickit.web import decision_next
    from magickit.web import escalation_labels as el
    from magickit.web.decisions import _FREEFORM_ONLY_VALUE

    settings = settings or get_settings()
    out = CardHints()
    if not isinstance(material, dict):
        return out
    head = str(material.get("head_msg_id") or "")
    if not head or thread_meta.get("last_msg_id") != head:
        return out
    head_msg = _head_msg(messages, head)
    if head_msg is None:
        return out
    out.head_msg_id = head
    # 送信権は head ごと ∴ 提案が作れるかに関係なく先に読む。提案が消えても
    # pending / unknown の注意 (設計 v5 Obj-4-4) は出し続ける。
    # Pinned by tests/unit/test_precedent_hints_web.py::test_unsettled_notice_survives_proposal_loss.
    try:
        out.claim = await claim_store(settings).get(
            project=project, thread_id=thread_id, head_msg_id=head
        )
    except Exception as e:  # noqa: BLE001 - 読めなければ出さない側に倒す
        logger.warning("proposal claim unreadable", project=project, error=str(e))
        out.claim = {"state": dph.CLAIM_UNKNOWN, "claimed_at": ""}
    out.material_fp = decision_next.material_fingerprint(material)
    next_human = el._is_escalation_msg(head_msg, el._label_authors())
    route = el._route_from_head(el._head_row_from_material(material))
    human_stop = material.get("human_stop")
    out.gate = dph.classify_card(human_stop=human_stop, next_human=next_human, route=route)
    head_author = str(head_msg.get("author") or "")

    body = target = group = ""
    refs: list[str] = []
    ph = TEMPLATE_PRECEDENTS_HASH
    if out.gate == dph.GATE_TEMPLATE:
        out.template = dph.template_for(
            human_stop=human_stop,
            human_stop_pr_ref=material.get("human_stop_pr_ref"),
            next_human=next_human,
            route=route,
            head_author=head_author,
            participant_choices=participant_choices,
            system_authors=el.SYSTEM_AUTHORS,
        )
        if out.template is None:
            return out
        body, target = out.template.body, out.template.target
        group = f"template:{out.template.route}"
        refs = [group]
    elif out.gate in dph.BASIS_KIND_BY_GATE:
        if not settings.decision_precedent_hint_enabled:
            return out
        precedents = await _precedent_store(settings).active_for_project(project)
        ph = dp.precedents_hash(project, precedents)
        out.precedents_hash = ph
        key = (project, thread_id, head, out.material_fp, ph)
        verified: dph.Verified | None = None
        if not precedents:
            verified = dph.Verified()
        else:
            stored = await _hint_store(settings).get(
                project=project, thread_id=thread_id, head_msg_id=head,
                material_fp=out.material_fp, precedents_hash=ph,
            )
            if stored is not None and stored.verified.error is None:
                verified = stored.verified
            elif compute:
                task = _start(key, material, precedents, settings)
                wait = (
                    settings.decision_precedent_hint_wait_seconds
                    if wait_seconds is None else wait_seconds
                )
                try:
                    verified = await asyncio.wait_for(asyncio.shield(task), timeout=wait)
                except Exception:  # noqa: BLE001 - 待ちきれなければヒント無し
                    verified = None
        if verified is None:
            return out
        out.decision = dph.decide(verified, out.gate)
        if not out.decision.proposes:
            return out
        # 宛先は head の作者 (判例の提案だけの規則、設計 v3 Obj-2-5)。
        if (
            head_author in participant_choices
            and head_author.casefold() not in el.SYSTEM_AUTHORS
            and head_author.casefold() != "human"
        ):
            target = head_author
        else:
            out.decision = dph.Decision(
                reference=tuple(out.decision.basis) + tuple(out.decision.reference)
            )
            return out
        body = dph.draft_body(str(out.decision.basis_kind), out.decision.basis)
        group = f"precedent:{out.decision.basis_kind}"
        refs = [m.ref() for m in out.decision.basis]
    else:
        return out

    if not _sendable(body, target, material):
        if out.decision.basis:
            out.decision = dph.Decision(
                reference=tuple(out.decision.basis) + tuple(out.decision.reference)
            )
        return out
    out.precedents_hash = ph
    plan = dph.make_plan(
        project=project, thread_id=thread_id, head_msg_id=head, material_fp=out.material_fp,
        precedents_hash=ph, option_id=_FREEFORM_ONLY_VALUE, target=target, body=body,
    )
    out.proposal = Proposal(
        proposal_id=dph.proposal_id(plan, refs),
        plan=plan,
        plan_hash=dph.plan_hash(plan),
        group=group,
        body=body,
        target=target,
        option_id=_FREEFORM_ONLY_VALUE,
    )
    return out


async def record_shown(project: str, thread_id: str, hints: CardHints) -> None:
    """初めて描いたときの記録 (``INSERT OR IGNORE``)。失敗しても画面は止めない。"""
    subjects = hints.shown_subjects()
    if not subjects:
        return
    try:
        await shown_store().record(
            project=project, thread_id=thread_id, head_msg_id=hints.head_msg_id,
            material_fp=hints.material_fp, precedents_hash=hints.precedents_hash or "-",
            subjects=subjects,
        )
    except Exception as e:  # noqa: BLE001
        logger.warning("precedent hints shown not recorded", project=project, error=str(e))


def schedule_for_material(project: str, thread_id: str, material: dict[str, Any]) -> None:
    """材料が届いた直後に、裏で照合を始める (応答は待たない)。"""
    settings = get_settings()
    if not settings.decision_precedent_hint_enabled:
        return

    async def _run() -> None:
        from magickit.mcp.tools import chatroom as chatroom_tools

        adapter = chatroom_tools._adapter()
        try:
            result = await adapter.get_thread(project=project, thread_id=thread_id, mode="full")
        except Exception as e:  # noqa: BLE001
            logger.warning("precedent hints: thread unreadable", project=project, error=str(e))
            return
        finally:
            await adapter.close()
        if not isinstance(result, dict) or "error_type" in result:
            return
        # 宛先の判定はここでは要らない (照合の結果だけを置く) ∴ 空の候補で呼ぶ。
        await card_hints(
            project, thread_id, material, result.get("messages") or [],
            result.get("thread") or {}, [], settings=settings,
            wait_seconds=settings.decision_precedent_hint_timeout_seconds,
        )

    try:
        task = asyncio.get_running_loop().create_task(_run())
    except RuntimeError:
        return
    _BACKGROUND.add(task)
    task.add_done_callback(_BACKGROUND.discard)


def drain_for_tests() -> list[asyncio.Task[Any]]:
    return [*list(_INFLIGHT.values()), *list(_BACKGROUND)]


# ---------------------------------------------------------------------------
# 採用した提案の送信 (設計 v4 C・送信権、v5)
# ---------------------------------------------------------------------------


@dataclass
class SendClaim:
    project: str
    thread_id: str
    head_msg_id: str
    proposal: Proposal
    outcome: str


#: ``parse_adopted`` が返す「値はあるが形が崩れている」。
MALFORMED_ADOPTION = ("", "")


def parse_adopted(value: str | None) -> tuple[str, str] | None:
    """hidden ``_adopted_proposal`` を ``(proposal_id, plan_hash)`` に分ける。

    - 送られていない・空文字 → ``None`` (通常の手動の送信)。
    - それ以外で ``<id> <hash>`` (空白 1 つ・どちらも空でない) でない →
      :data:`MALFORMED_ADOPTION`。呼び手は送らずに :data:`INVALID_NOTICE` で返す
      (手動の送信に落とさない)。
    Pinned by tests/unit/test_precedent_hints_web.py::test_malformed_adoption_is_refused.
    """
    if value is None or value == "":
        return None
    parts = value.split(" ")
    if len(parts) != 2 or not all(parts):
        return MALFORMED_ADOPTION
    return parts[0], parts[1]


def outcome_for(proposal: Proposal, *, content: str, next_participant: str, freeform: str) -> str:
    """選択肢・宛先・本文 (正規化後) がすべて計画どおりなら ``as_suggested``。"""
    same = (
        content == proposal.option_id
        and next_participant == proposal.target
        and dph.norm_body(freeform) == proposal.plan["body"]
    )
    return dph.OUTCOME_AS_SUGGESTED if same else dph.OUTCOME_CHANGED


async def begin_send(
    project: str,
    thread_id: str,
    adopted: tuple[str, str],
    *,
    content: str,
    next_participant: str,
    freeform: str,
) -> tuple[SendClaim | None, SendRefusal | None]:
    """送信権を取ってから、読み直した材料とスレッドで提案が今も有効かを確かめる。
    ``(claim, refusal)``。

    ``adapter.post_message`` を呼ぶ**前**に呼ぶ。無効なら送信権を消して
    (``pending`` のときだけ) 拒否 (:class:`SendRefusal`) を返す。
    """
    from magickit.mcp.tools import chatroom as chatroom_tools
    from magickit.web.decisions import _load_material, _parked_author, _participant_choices_registered

    if adopted == MALFORMED_ADOPTION:
        return None, SendRefusal(INVALID_NOTICE)

    async def _snapshot() -> tuple[list[dict[str, Any]], dict[str, Any], Any, str] | None:
        adapter = chatroom_tools._adapter()
        try:
            result = await adapter.get_thread(project=project, thread_id=thread_id, mode="full")
        finally:
            await adapter.close()
        if not isinstance(result, dict) or "error_type" in result:
            return None
        messages = result.get("messages") or []
        thread_meta = result.get("thread") or {}
        material, _ok = await _load_material(project, thread_id)
        head = str((material or {}).get("head_msg_id") or "")
        if not head or not messages:
            return None
        return messages, thread_meta, material, head

    # 送信権のキー (head) は材料から決めるだけ (スレッド全体は読まない)。
    # 中身の検証は、取った後の読み直しで行う。
    first_material, _ok = await _load_material(project, thread_id)
    head = str((first_material or {}).get("head_msg_id") or "")
    if not head:
        return None, SendRefusal(INVALID_NOTICE)
    claims = claim_store()
    pid, phash = adopted
    if not await claims.claim(
        project=project, thread_id=thread_id, head_msg_id=head, proposal_id=pid,
        subject="pending", plan_hash=phash,
    ):
        return None, SendRefusal(ALREADY_CLAIMED_NOTICE, REFUSAL_ALREADY_CLAIMED)
    # 送信権を取った**後**に読み直し、その中身で提案を作り直す。取るのを待つ間に
    # 材料が差し替わっても (同じ head の PUT)、古い中身では検証しない。
    # Pinned by tests/unit/test_precedent_hints_web.py::test_send_revalidates_after_claim.
    try:
        second = await _snapshot()
        if second is None or second[3] != head:
            hints = None
        else:
            messages, thread_meta, material, _head = second
            choices, *_ = await _participant_choices_registered(
                messages, _parked_author(messages[-1])
            )
            hints = await card_hints(
                project, thread_id, material, messages, thread_meta, list(choices),
                compute=False,
            )
    except Exception:
        await claims.release(project=project, thread_id=thread_id, head_msg_id=head)
        raise
    if hints is None or hints.head_msg_id != head:
        await claims.release(project=project, thread_id=thread_id, head_msg_id=head)
        return None, SendRefusal(INVALID_NOTICE)
    proposal = hints.proposal
    if proposal is None or proposal.proposal_id != pid or proposal.plan_hash != phash:
        await claims.release(project=project, thread_id=thread_id, head_msg_id=head)
        return None, SendRefusal(INVALID_NOTICE)
    await claims.set_subject(
        project=project, thread_id=thread_id, head_msg_id=head, subject=proposal.group
    )
    return (
        SendClaim(
            project=project, thread_id=thread_id, head_msg_id=head, proposal=proposal,
            outcome=outcome_for(
                proposal, content=content, next_participant=next_participant, freeform=freeform
            ),
        ),
        None,
    )


async def release_send(claim: SendClaim) -> None:
    """``adapter.post_message`` を呼ぶ前に既存のガードが拒否したとき。"""
    await claim_store().release(
        project=claim.project, thread_id=claim.thread_id, head_msg_id=claim.head_msg_id
    )


async def settle_send(claim: SendClaim, result: dict[str, Any] | None) -> None:
    """``adapter.post_message`` を呼んだ後。成功以外はすべて ``unknown`` (設計 v5)。

    成功の UPDATE が失敗したら行は ``pending`` のまま (再送できない側)。
    """
    from magickit.web.decisions import _is_error

    store = claim_store()
    key = dict(project=claim.project, thread_id=claim.thread_id, head_msg_id=claim.head_msg_id)
    if result is None or _is_error(result):
        await store.mark_unknown(**key)
        return
    msg_id = str((result.get("msg") or {}).get("msg_id") or "")
    try:
        await store.mark_sent(**key, msg_id=msg_id, outcome=claim.outcome)
    except Exception as e:  # noqa: BLE001 - 投稿は済んでいる。pending のまま残す
        logger.error("proposal claim not settled", error=str(e), **key)


__all__ = [
    "ALREADY_CLAIMED_NOTICE",
    "CardHints",
    "INVALID_NOTICE",
    "MALFORMED_ADOPTION",
    "Proposal",
    "REFUSAL_ALREADY_CLAIMED",
    "SendRefusal",
    "REQUESTED_TIER",
    "SendClaim",
    "UNSETTLED_NOTICE",
    "begin_send",
    "card_hints",
    "infer",
    "outcome_for",
    "parse_adopted",
    "record_shown",
    "release_send",
    "schedule_for_material",
    "settle_send",
]
