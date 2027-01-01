"""Gated write handlers for the browser-facing chatroom UI.

Conclair's ``/ui`` ships its own POST endpoints, and they call Conclair's
own ``/v1`` in-process. That path never touches Magickit, so none of the
role / naysayer / embodiment enforcement applies to it -- the gap recorded
in CLAUDE.md as "UI 直叩きへの効力は現時点要件外 (msg-003 D-2)".

This module closes that gap by claiming the three write routes before the
proxy forwards them. A browser write now runs the *same* helpers the MCP
tools run (``_check_role_allowed``, ``_enforce_close_policies``,
``_check_can_close``) and only then reaches Conclair, via the adapter.
GETs still proxy straight through -- reads have nothing to enforce, and so
does the loop control form post, which carries no role and no msg (see
``chatroom_proxy.chatroom_loop_control``).

Keeping enforcement here rather than in Conclair preserves the service
boundary: Conclair stays an append-only log that validates nothing and
knows nothing about Magickit.

The responses are HTMX fragments styled by Conclair's own stylesheet
(``alert-error`` / ``alert-success``), so a gate rejection renders in the
same flash slot as a Conclair-side validation error.
"""

from __future__ import annotations

import html
from typing import Annotated, Any
from urllib.parse import urlencode

from fastapi import APIRouter, Form, Request, Response
from fastapi.responses import HTMLResponse

from magickit.adapters.chatroom import ChatroomAdapter
from magickit.mcp.tools import chatroom as chatroom_tools
from magickit.utils.logging import get_logger
from magickit.web import decision_precedent_hints as precedent_hints
from magickit.web.identity import dashboard_principal

# 判断ページ (S5 増分 2) 由来の POST は decision-page 特化の helper に委譲する。
# 判定 literal (`NEXT:` 相当のキーワード) はそちらの module に集約しており、この
# enforcement-code file には持ち込まない (msg-072 §1 の vocabulary-boundary
# 制約: adapter / MCP tool / この chatroom_writes.py に consumer 用語の literal を
# 書かない)。judgement page は決定 UI 特化の別ファイル ∴ そこに集約するのが妥当。
from magickit.web.decisions import (
    _FREEFORM_ONLY_VALUE,
    POSTED_HINT_PARAM,
    STOP_DONE_OPEN_HINT_VALUE,
    _load_material,
    compose_decision_post,
    no_target_refusal,
    shown_card_refusal,
    spawn_blocked_of,
    unspawnable_ack_refusal,
    wants_stop_done_hint,
)

# 「聞くべきだったか」ラベル (T-decision-page-escalation-feedback-label)。
# 判定はすべて escalation_labels 側にあり、ここは呼ぶだけ (上と同じ語彙制約)。
from magickit.web.escalation_labels import (
    commit_decision_label,
    dashboard_provenance,
    label_input_from_form,
    label_page_url,
    prepare_decision_label,
)
from magickit.web.mojibake import first_mojibake

logger = get_logger(__name__)

router = APIRouter(tags=["chatroom-ui"])

# --- decision-page opt-in (S5 増分 2) ----------------------------------------
#
# 判断ページ (``web/decisions.py``) から届く POST だけを opt-in で拾い、
# ``content`` (選択肢ボタンが運ぶ) と ``_freeform`` (常設テキスト) を 1 本の本文
# に合成する。共有経路 (このハンドラ) を通るが、影響は ``_freeform`` を持つ
# POST に限定する (spec `spec/slices/S5-decision-page.md` §3 / msg-098 §4)。
#
# **合成は gate 群より前で行い、以降 `content` を参照する全箇所が合成後の本文
# を見る形にする** (spec §3.4 / msg-097 §4.2 の罠)。``_enforce_close_policies``
# は生の ``content`` を読む ∴ 合成結果を ``body_content`` にだけ代入する実装は、
# ``closes`` が真のとき自由記述を黙って捨てる (最も重要な 1 通で最も長く打った
# 文章が落ちる)。∴ ``content`` そのものを合成後の値へ差し替える。

#: I-12 sentinel: 判断ページの「自由記述だけで送る」radio が送る ``content`` 値。
#: 純粋な空文字 (``value=""``) は現行 FastAPI (0.128 / pydantic 2.12) で
#: ``content=`` が「missing」として 422 に落とされる — msg-097 §4.1 の
#: 「空文字は str として妥当 ∴ 422 にならない」が empirical に成立しない ∴
#: 既存 ``content`` param の signature を変えずに I-12 を成立させるための
#: sentinel を挟む。``_compose_decision_body`` に渡す前に空文字へ正規化する。
#: radio の ``value`` 属性は user が typo できず、button/radio 由来値以外に
#: content が入る経路は無い ∴ 衝突しない (spec §3.1a の empirical finding)。
#: **単一 SOT**: ``magickit.web.decisions._FREEFORM_ONLY_VALUE`` を re-export する。
#: template・handler 双方が同じ文字列を参照することで、片側だけの typo で
#: sentinel 経路が黙って壊れることを構造で防ぐ (I-20 と同型の一箇所主義)。
_FREEFORM_ONLY_SENTINEL = _FREEFORM_ONLY_VALUE


def _next_participant_error_message(envelope: dict[str, Any]) -> str:
    """D-31: 2 種のエラーを混ぜず、区別できるふりもしない (spec §3.6)。

    - ``NextParticipantUnknownError`` (未登録の確定回答) →「その名前は登録されていない」
    - ``NextParticipantValidationUnavailableError`` (Prismind 不達) →「今 identity を
      確認できませんでした」
    - それ以外 → envelope の error 文を素通し。区別できるふりをしない。
    """
    error_type = str(envelope.get("error_type", ""))
    detail = str(envelope.get("error", "")) or "unknown error"
    if error_type == "NextParticipantUnknownError":
        return f"指定された名前は登録されていません。{detail}"
    if error_type == "NextParticipantValidationUnavailableError":
        return f"今 identity の確認ができませんでした ({detail})。"
    # 区別できない envelope はそのまま出す (spec §3.6 の一般則)。
    return f"{error_type}: {detail}"


def _error_envelope_message(envelope: dict[str, Any]) -> str:
    """一般的な error envelope を D-31 の再描画向けに 1 行にまとめる。

    `_next_participant_error_message` の非 next_participant 版。gate 系エラー
    や adapter からの envelope も判断ページに戻すときにこれを使う。
    """
    error_type = str(envelope.get("error_type", "Error"))
    detail = str(envelope.get("error", "")) or "unknown error"
    return f"{error_type}: {detail}"


async def _render_decision_error(
    request: Request,
    *,
    project: str,
    thread_id: str,
    content_value: str,
    freeform_value: str,
    next_participant_value: str,
    error_message: str,
    label_input: Any = None,
    ack_target: str = "",
    refusal_code: str = "",
) -> HTMLResponse:
    """D-31: 判断ページを入力保持のまま再描画する。

    ``decisions.py._render_decision_error_page`` を呼ぶ ∴ 実装は 1 箇所。
    ここでは import 循環を避けるために遅延 import する。thread 文脈の復元は
    呼び先が best-effort で行う。
    """
    # 遅延 import: decisions.py が chatroom_writes を import する将来の可能性
    # に備え、モジュールロード時の相互依存を作らない。
    from magickit.web.decisions import _render_decision_error_page

    # まとめて承認 (web/decision_bulk.py) が 1 件ごとの理由として読む (表示用の文)。
    # 結果の分類には文ではなく ``refusal_code`` を使う。
    request.state.decision_error = error_message
    request.state.decision_refusal_code = refusal_code
    return await _render_decision_error_page(
        request,
        project=project,
        thread_id=thread_id,
        content_value=content_value,
        freeform_value=freeform_value,
        next_participant_value=next_participant_value,
        error_message=error_message,
        status_code=400,
        label_input=label_input,
        ack_target=ack_target,
    )


def _parse_csv(value: str) -> list[str]:
    """Split a comma-separated form field, mirroring Conclair's helper."""
    if not value:
        return []
    return [item.strip() for item in value.split(",") if item.strip()]


def _mojibake_notice(field: str, recovered: str) -> str:
    """Warn that the write landed but its text looks mis-decoded.

    Rendered as ``alert-error`` rather than a warning class of its own:
    Conclair's stylesheet has only error and success, and -- more to the
    point -- ``conclair.js`` auto-dismisses ``.alert-success`` after six
    seconds. A warning that disappears on its own is no warning, and this
    one cannot be acted on later: the message is already in an append-only
    log with no update endpoint. The copy leads with the success so the
    red box is not read as a failed post.
    """
    return (
        '<div class="alert alert-error">'
        "<strong>投稿は成功しました</strong>が、"
        f"<code>{html.escape(field)}</code> が文字化けしている可能性があります"
        "（UTF-8 が latin-1 として読まれた形）。<br>"
        f"復元候補: <code>{html.escape(recovered[:200])}</code><br>"
        "フォーム本文の percent-encode 漏れが原因です"
        "（curl なら <code>--data-urlencode</code> を使ってください）。"
        "<strong>メッセージは append-only なので後から修正できません。</strong>"
        "</div>"
    )


def _flash(
    message: str,
    *,
    status_code: int = 200,
    text_fields: dict[str, str] | None = None,
    trigger: str = "messagePosted",
) -> Response:
    """Render a success flash into Conclair's alert markup.

    ``text_fields`` are the free-text fields the caller submitted; if any
    looks mis-decoded, the warning is appended below the success. The
    check runs on what the author typed, not on what was stored, so a body
    rewritten by the close policies is not what gets inspected.

    ``trigger`` is the ``HX-Trigger`` event name. It is a parameter rather
    than a constant because a digest is not a post, and Conclair's page may
    want to bind the two differently -- but the markup is shared on purpose,
    so a gate rejection and a digest failure land in the same flash slot
    styled by the same stylesheet.
    """
    body = f'<div class="alert alert-success">{html.escape(message)}</div>'
    hit = first_mojibake(text_fields or {})
    if hit is not None:
        field, recovered = hit
        logger.warning(
            "Mojibake detected on a chatroom write", field=field, recovered=recovered
        )
        body += _mojibake_notice(field, recovered)
    return Response(
        content=body,
        status_code=status_code,
        media_type="text/html; charset=utf-8",
        headers={"HX-Trigger": trigger},
    )


def _error_flash(envelope: dict[str, Any], *, status_code: int = 200) -> Response:
    """Render an error envelope into Conclair's alert markup.

    Handles both shapes that reach here: Magickit's gate envelopes and
    Conclair's upstream ``{error_type, error, details}``. They already share
    a schema, which is why one renderer covers both.
    """
    error_type = html.escape(str(envelope.get("error_type", "Error")))
    error = html.escape(str(envelope.get("error", "")))
    body = f'<div class="alert alert-error"><strong>{error_type}</strong>: {error}'
    details = envelope.get("details")
    if details:
        body += f"<pre>{html.escape(str(details))}</pre>"
    body += "</div>"
    return Response(
        content=body,
        status_code=status_code,
        media_type="text/html; charset=utf-8",
    )


def _is_error(result: dict[str, Any]) -> bool:
    """Conclair signals failure by the presence of ``error_type``, not a flag."""
    return "error_type" in result


@router.post("/ui/projects/{project}/threads")
async def open_thread(
    request: Request,
    project: str,
    thread_id: Annotated[str, Form()],
    title: Annotated[str, Form()],
    owner: Annotated[str, Form()],
    propose_content: Annotated[str, Form()],
    tags: Annotated[str, Form()] = "",
    commit_ref: Annotated[str, Form()] = "",
    role: Annotated[str, Form()] = "",
    embodiment: Annotated[str, Form()] = "",
    next_participant: Annotated[str, Form()] = "",
) -> Response:
    """Open a thread from the browser, through the role gate.

    The gate validates ``role`` against ``owner``, who authors the propose
    msg -- the same pairing ``chatroom_open_thread`` uses.

    ``next_participant`` (T-handoff-target-structured-field) is validated
    against Prismind's identity registry just as in the MCP tool: an
    unknown name refuses the write with ``NextParticipantUnknownError``.

    ``owner`` takes the same D-8 (1) existence check as the MCP tool
    (``OwnerUnknownError`` / ``OwnerValidationUnavailableError``), so the
    browser is not a way around it.
    """
    declared_error = chatroom_tools._check_role_embodiment_declared(
        author=owner, role=role, embodiment=embodiment
    )
    if declared_error is not None:
        return _error_flash(declared_error, status_code=400)

    owner_error = await chatroom_tools._check_owner_exists(owner)
    if owner_error is not None:
        return _error_flash(owner_error)

    gate = await chatroom_tools._check_role_allowed(author=owner, role=role)
    if gate.error is not None:
        return _error_flash(gate.error)

    next_error = await chatroom_tools._check_next_participant(next_participant)
    if next_error is not None:
        return _error_flash(next_error)

    adapter = _adapter()
    try:
        result = await adapter.open_thread(
            project=project,
            thread_id=thread_id,
            title=title,
            owner=owner,
            propose_content=propose_content,
            tags=_parse_csv(tags),
            commit_ref=commit_ref or None,
            embodiment=embodiment or None,
            role=gate.role,
            next_participant=next_participant or None,
            authenticated_principal=dashboard_principal(request),
        )
    finally:
        await adapter.close()

    if _is_error(result):
        return _error_flash(result)
    return _flash(
        f"opened {thread_id}",
        text_fields={"title": title, "propose_content": propose_content},
    )


#: ``_return_to`` で戻ってよい先。受信箱のページだけ (query は可)。
_RETURN_TO_PATH = "/dashboard/decisions"


def _safe_return_to(value: str | None) -> str | None:
    """受信箱の URL ならそのまま、それ以外は ``None``。

    open redirect にしない: 同一オリジンの決まった path だけを通す
    (``//evil`` や ``https://`` や別 path は落ちる)。
    """
    if not value:
        return None
    path, _sep, query = value.partition("?")
    if path != _RETURN_TO_PATH:
        return None
    # 制御文字 (改行でヘッダを割る) とバックスラッシュ (ブラウザが / と読む) を拒否。
    if any(ord(ch) < 0x20 or ch == chr(92) for ch in query):
        return None
    return value


def _with_posted(
    location: str,
    *,
    project: str,
    thread_id: str,
    msg_id: str,
    hint: str | None = None,
) -> str:
    """受信箱へ戻る URL に「何を送ったか」を付ける (受信箱が 1 行で知らせる)。

    値は ``urlencode`` で encode する ∴ 改行等でヘッダを割れない。受信箱は
    これを表示に使うだけで、リンクは自分で組み直す (``board._posted_notice``)。
    ``hint`` は固定の識別値 (``decisions.STOP_DONE_OPEN_HINT_VALUE``) だけを渡す。
    文面は運ばない。
    """
    sep = "&" if "?" in location else "?"
    params = {"posted_project": project, "posted_thread": thread_id, "posted_msg": msg_id}
    if hint:
        params[POSTED_HINT_PARAM] = hint
    return f"{location}{sep}{urlencode(params)}"


async def _current_thread_head(project: str, thread_id: str) -> str | None:
    """Read ``thread.last_msg_id`` now, or ``None`` if it cannot be read.

    ``None`` makes :func:`shown_card_refusal` refuse (fail-to-stale, the same
    default the judgement page uses for an unreadable head).
    """
    adapter = _adapter()
    try:
        result = await adapter.get_thread(
            project=project, thread_id=thread_id, mode="summary"
        )
    except Exception:  # noqa: BLE001 - unreadable head refuses, never passes
        return None
    finally:
        await adapter.close()
    if not isinstance(result, dict) or _is_error(result):
        return None
    thread = result.get("thread")
    if not isinstance(thread, dict):
        return None
    value = thread.get("last_msg_id")
    if not isinstance(value, str) or not value.strip():
        return None
    return value.strip()


async def _post_via_adapter(adapter: Any, **kwargs: Any) -> dict[str, Any]:
    """``adapter.post_message`` を呼ぶ境 (判例のヒントの送信権が状態を分ける点)。"""
    return await adapter.post_message(**kwargs)


@router.post("/ui/projects/{project}/threads/{thread_id}/messages")
async def post_message(
    request: Request,
    project: str,
    thread_id: str,
    type: Annotated[str, Form()],
    author: Annotated[str, Form()],
    content: Annotated[str, Form()],
    reply_to: Annotated[str, Form()] = "",
    references_threads: Annotated[str, Form()] = "",
    related_tasks: Annotated[str, Form()] = "",
    closes_thread: Annotated[str, Form()] = "",
    tags: Annotated[str, Form()] = "",
    commit_ref: Annotated[str, Form()] = "",
    role: Annotated[str, Form()] = "",
    embodiment: Annotated[str, Form()] = "",
    naysayer_override_reason: Annotated[str, Form()] = "",
    owner_override_reason: Annotated[str, Form()] = "",
    next_participant: Annotated[str, Form()] = "",
    # ★ S5 増分 2 の opt-in トリガ (msg-103 §2)。判断ページ由来かを、
    # 人の入力に依存しない専用 hidden field で宣言する。
    #
    # なぜ ``_freeform`` を再利用しないか (msg-102 の欠陥):
    #   `_freeform` は人が入力する textarea であり、空にできる。starlette の
    #   form parse を経由すると、空値の Form field は「不在」と等価に潰れ、
    #   `Optional[str] = None` として `None` になる (msg-102 §2 で再現、
    #   msg-103 §4-1 の実測でも確認)。∴ 「`_freeform` の有無」は Python
    #   側から観測不能で、opt-in トリガとして構造的に成立しない。
    #   → トリガをデータ (`_freeform`) から分離し、判断ページのテンプレート
    #     が常に非空を送る専用 hidden field (``_decision_form``) に移す。
    #
    # なぜ default が `None` か: Einstein msg-099 §2 のガード。default 無しの
    # 必須 param にすると `_decision_form` を送らない既存 `/ui` compose form が
    # 422 で弾かれ (early-return コードに届く前に FastAPI が拒否する)、G-1 の
    # 「既存挙動を変えない」が壊れる。**この理由は `_decision_form` にも同じく
    # 効く** — msg-103 §0 が指摘した「反証が効く隣の箇所」を数えた結果、
    # ここは `Optional = None` を維持。
    #
    # なぜ判定を `== "1"` にするか: msg-103 §4-2。`is not None` にすると
    # `_decision_form=` (空 hidden) が届いたときの判定が F-1 と同じ曖昧さに
    # 戻る。§4-1 の probe 3 行目で「空 hidden は None に潰れる」ことは実測済
    # (spec §11.4) ∴ `== "1"` は「安全側の防御」であって現時点で必要ではない
    # が、未来のブラウザ / proxy 挙動の変化に対して 1 通りの判定を保つ。
    #
    # ワイヤ名は ``_decision_form``。Python 側のパラメータ名は
    # ``decision_form`` — Pydantic v2 が leading-underscore を field 名として
    # 拒否するため、``alias`` でワイヤ側の名前だけ ``_decision_form`` に戻す
    # (仕様の名前を保つ + Pydantic の禁則を回避 の両立、既存 ``_freeform``
    # の扱いと同じ)。
    decision_form: Annotated[str | None, Form(alias="_decision_form")] = None,
    # 自由記述本文。**トリガの役から降ろした** (msg-103 §2)。opt-in が真の
    # とき合成に使うデータであって、ここが `None` かどうかで opt-in を判定
    # しない (それが msg-102 の欠陥だった)。
    decision_freeform: Annotated[str | None, Form(alias="_freeform")] = None,
    # 「聞くべきだったか」ラベル (T-decision-page-escalation-feedback-label
    # msg-1407 §3.1)。すべて Optional で、``decision_form == "1"`` の分岐の
    # 中でだけ読む (G-1: 既存 ``/ui`` フォームは今と同じ経路を通る)。
    esc_label: Annotated[str | None, Form(alias="_esc_label")] = None,
    esc_tags: Annotated[list[str] | None, Form(alias="_esc_tags")] = None,
    esc_note: Annotated[str | None, Form(alias="_esc_note")] = None,
    esc_target: Annotated[str | None, Form(alias="_esc_target")] = None,
    esc_anchor: Annotated[str | None, Form(alias="_esc_anchor")] = None,
    esc_cause: Annotated[str | None, Form(alias="_esc_cause")] = None,
    esc_fix_ref: Annotated[str | None, Form(alias="_esc_fix_ref")] = None,
    # B-3 の画面側 (T-human-work-labels-and-discretion-precedents msg-2312)。
    esc_propose_precedent: Annotated[str | None, Form(alias="_esc_propose_precedent")] = None,
    esc_precedent_principle: Annotated[
        str | None, Form(alias="_esc_precedent_principle")
    ] = None,
    esc_existing_precedent_id: Annotated[
        str | None, Form(alias="_esc_existing_precedent_id")
    ] = None,
    # 成功後の着地先。やること (受信箱) の詳細ペインから送ったときだけ付く。
    # 受け付けるのは受信箱の URL だけ (:func:`_safe_return_to`)。それ以外は
    # 黙って従来どおり /ui のスレッドページへ着地する。
    return_to: Annotated[str | None, Form(alias="_return_to")] = None,
    # 起動できない宛先の確認 (T-decision-page-warns-unspawnable-next-participant
    # msg-2074 Obj-1-1)。値は確認した実効宛先の正規化キー。判断ページ由来の
    # 分岐の中でだけ読む (G-1)。
    ack_unspawnable: Annotated[str | None, Form(alias="_ack_unspawnable")] = None,
    # 判例のヒントの提案を採用した送信 (T-precedent-hints-on-decision-cards
    # 設計 v4 C)。値は ``<proposal_id> <plan_hash>``。入れるのはカードの
    # 「前例どおり送る」「提案を下書きに使う」だけ。判断ページ由来の分岐の
    # 中でだけ読む (G-1)。
    adopted_proposal: Annotated[str | None, Form(alias="_adopted_proposal")] = None,
    # 表示した版 (T-conductor-transition-table-post-fields 設計 v2 Obj-1-1)。
    # J-fresh で描いた判断フォームだけが送る。判断ページ由来の分岐の中でだけ
    # 読む (G-1)。照らし方は ``decisions.shown_card_refusal``。
    shown_head_msg_id: Annotated[str | None, Form(alias="_shown_head_msg_id")] = None,
    shown_material_digest: Annotated[
        str | None, Form(alias="_shown_material_digest")
    ] = None,
) -> Response:
    """Post a message from the browser, through every gate that applies.

    Order matters and mirrors ``chatroom_post_message``: embodiment first
    (cheapest, no IO), then the role gate, then -- only for a ``decide``
    that closes -- the close policies and the second-stage close check.
    A ``closes_thread`` here must not be a way around the close gates.

    **判断ページ由来 (`_freeform is not None`) は opt-in の合成分岐に入る**:
    `content` (選択肢ボタンが運ぶ) と `_freeform` (常設テキスト) を 1 本の本文
    に合成し、D-30 の `NEXT:` 追記を判定してから gate 群に渡す。合成は gate より
    前で `content` そのものを差し替えることで、`_enforce_close_policies` が読む
    生の `content` も合成後になる (spec §3.4 の罠回避)。

    G-1 (spec §3.2): `_freeform is None` の POST は下の分岐に入らず、既存挙動を
    バイト単位で維持する。既存 `/ui` の compose form は `_freeform` を送らない。
    """
    # --- 判断ページ由来の opt-in 分岐 (S5 増分 2) --------------------------
    #
    # トリガは ``_decision_form == "1"`` (msg-103 §2)。**human msg-102 の欠陥
    # 修復**: 旧トリガ `decision_freeform is not None` は空 `_freeform` (人が
    # textarea を触らない場合) を「不在」と区別できず、opt-in が起動しなかった。
    # トリガをデータ (`_freeform`) から分離し、判断ページのテンプレートだけが
    # 常に非空を送る専用 hidden field (`_decision_form=1`) に移した。
    #
    # 値一致 (`== "1"`) は防御 (msg-103 §4-2): `is not None` にすると
    # `_decision_form=` (空 hidden) が届いたときに F-1 と同じ曖昧さに戻る。
    # 空 hidden が `None` に潰れることは §4-1 probe で実測済 (spec §11.4)。
    #
    # 以下 3 点を GATE 群より前で完了させ、以降 `content` を参照するコードは
    # 合成後の値を見る (spec §3.4 / msg-097 §4.2):
    #   1. 合成 (spec §3.3)
    #   2. D-30 の NEXT: 追記 (spec §3.5)
    #   3. エラー時に再描画するための入力保存 (spec §3.6 D-31)
    #
    # T-reject-fermi-posts-without-role-embodiment D2: the declaration check
    # is pure and touches only author / role / embodiment, which nothing in
    # the opt-in branch rewrites, so it runs first -- before the branch's
    # material read and every gate. The decision page always posts as
    # ``human`` (hidden field), so it is never refused here.
    declared_error = chatroom_tools._check_role_embodiment_declared(
        author=author, role=role, embodiment=embodiment
    )
    if declared_error is not None:
        return _error_flash(declared_error, status_code=400)

    is_decision_post = decision_form == "1"
    # D-31 の入力保持用 (選択肢の value を再描画に残す)。判断ページ由来のとき
    # だけ意味を持つ ∴ 変数の初期化も opt-in 分岐の内側に閉じる (msg-103 §3:
    # 「正規化は opt-in 分岐の内側でのみ行う。`_decision_form` を持たない POST
    # の content が偶然 sentinel と一致しても触らない」)。
    # ``original_content`` は re-render 時に radio の checked を復元するための
    # 値。D-31 exhaustive fallback (Einstein msg-147 §3): 値そのものは *渡す*
    # だけ (`_pick_checked_choice` が現行 option 集合と付き合わせて安全に落とす)。
    original_content = ""
    original_freeform = ""
    label_input = None
    if is_decision_post:
        # ラベル入力。D-31 の再描画で保持するためにだけここで組み立てる
        # (状態の主張には使わない — R-5)。書くのは回答が成立した後。
        label_input = label_input_from_form(
            esc_label, esc_tags, esc_note, esc_target, esc_anchor, esc_cause,
            esc_fix_ref, esc_propose_precedent, esc_precedent_principle,
            esc_existing_precedent_id,
        )
        # sentinel は user 視点で「選択肢なし」を意味する ∴ 復元時は sentinel の
        # まま渡し、template 側で「自由記述のみ」radio に checked が付く。
        # (空へ潰すと exhaustive fallback が働かず、次の submit で本来の
        # 「自由記述のみ」radio に checked が入っているのに UI 上は「何も
        # 選ばれていない」ように見えて混乱するため。)
        original_content = content
        original_freeform = decision_freeform or ""
        # I-12 sentinel 正規化: 「自由記述だけで送る」radio は
        # ``content=(自由記述のみ)`` を送る ∴ 合成前に空文字へ戻す。純粋な
        # ``value=""`` が現行 FastAPI で 422 に落ちる回避策 (spec §3.1a)。
        # **opt-in が真のときだけ正規化する** — 既存 `/ui` compose form から
        # 偶然この文字列が来ても手を付けない (C-2 / G-1 の「新コードを 1 行も
        # 通さない」であって「新コードが無害に振る舞う」ではない、msg-103 §3)。
        # 正規化・連結・宛先の追記は ``compose_decision_post`` 1 箇所に集約
        # (まとめて承認のプレビューも同じ関数を呼ぶ)。
        composed = compose_decision_post(content, original_freeform, next_participant)
        # ★ content 自体を差し替える。以降のコード (embodiment / role gate /
        # `_enforce_close_policies` の生 `content` 引数 / adapter.post_message の
        # body_content) はすべて合成後を見る。
        content = composed

        # I-20 (msg-146 §3): 宛先を送らない (next_participant="") を選んだときは、
        # 本文に単独行 ``NEXT:`` が無ければ送信を拒否する。既定を「宛先を送らない」
        # に demote した (D-37) 帰結として、人が UI を触らずに送信ボタンだけ押した
        # ケースがここに落ちる ∴ 本文で宛先が指定されていることを要求する。
        # 代替は「宛先が 1 つも無い投稿」= 「誰も呼ばれないまま止まる」で、
        # 本スレッドが 4 回踏んだ静かな失敗の族そのもの (spec §3 I-20 逐語)。
        #
        # T-done-disposition-auto-close msg-9235 §4 で 2 点を足した。判定と文面は
        # decision-page 側の ``no_target_refusal`` に集約している (語彙の制約):
        #   - 決着の終端形で終わる本文は「宛先がある」として通す。
        #   - 最後の handoff-target が廃止した書き方なら、直し方を添えて拒否する。
        refusal = None if next_participant else no_target_refusal(content)
        if refusal is not None:
            return await _render_decision_error(
                request,
                project=project, thread_id=thread_id,
                content_value=original_content,
                freeform_value=original_freeform,
                next_participant_value=next_participant,
                label_input=label_input,
                error_message=refusal,
            )

        # 実効宛先が Conductor の起動できない identity なら、その宛先への確認を
        # 求める。判定はこのカードの材料が運ぶ Conductor の判定だけを使い、
        # 材料が読めない / 判定が無いときは求めない (推測で止めない)。
        # 表示した後でカードが変わっていたら送らない (設計 v2 Obj-1-1)。
        # 読む順は「スレッドの head → 材料」。材料を先に読むと、head を待つ間に
        # 同じ head へ上書きされた材料を見逃す (PR #232 gate round 1 #1)。
        # 保証の範囲は best-effort: この 2 回の読みの時点までの変化だけを見つける。
        # 材料を読んだ後・投稿するまでの間の上書きや新しい投稿は見つけない
        # (材料の保存先にも Conclair にも条件付きの書き込みが無いため)。
        # head より後に材料が変わった場合を拒否することは
        # tests/unit/test_decision_shown_card_check.py::test_overwrite_while_reading_head_is_refused
        # が押さえる。照らす材料は、この下の確認と同じ 1 回の読み。
        shown_thread_head = (
            await _current_thread_head(project, thread_id)
            if shown_material_digest else None
        )
        material, _material_ok = await _load_material(project, thread_id)
        if shown_material_digest:
            card_refusal = shown_card_refusal(
                material=material,
                thread_head_msg_id=shown_thread_head,
                shown_head_msg_id=shown_head_msg_id,
                shown_material_digest=shown_material_digest,
            )
            if card_refusal is not None:
                return await _render_decision_error(
                    request,
                    project=project, thread_id=thread_id,
                    content_value=original_content,
                    freeform_value=original_freeform,
                    next_participant_value=next_participant,
                    label_input=label_input,
                    error_message=card_refusal,
                    refusal_code="shown_card_changed",
                )
        ack_refusal, ack_target = unspawnable_ack_refusal(
            spawn_blocked=spawn_blocked_of(material),
            next_participant=next_participant,
            body=content,
            ack=ack_unspawnable or "",
        )
        if ack_refusal is not None:
            return await _render_decision_error(
                request,
                project=project, thread_id=thread_id,
                content_value=original_content,
                freeform_value=original_freeform,
                next_participant_value=next_participant,
                label_input=label_input,
                error_message=ack_refusal,
                ack_target=ack_target,
            )

    if _embodiment_missing(msg_type=type, author=author, embodiment=embodiment):
        envelope = chatroom_tools._embodiment_required_error(msg_kind=type)
        if is_decision_post:
            # human は embodiment 免除 ∴ この分岐は通常来ないが、type が変な値
            # だと落ちる余地はある。D-31 で入力を返す。
            return await _render_decision_error(
                request,
                project=project, thread_id=thread_id,
                content_value=original_content,
                freeform_value=original_freeform,
                next_participant_value=next_participant,
                label_input=label_input,
                error_message=_error_envelope_message(envelope),
            )
        return _error_flash(envelope)

    # A `decide` that closes must go through the close gate, which runs both
    # role stages off a single identity lookup. Calling the stage-1 helper
    # first would not just cost an extra lookup -- on an outage it answers
    # `RoleValidationUnavailableError`, whose documented remedy ("retry
    # without role") stage 2 is guaranteed to refuse. The close path owes the
    # caller the stage-2 envelope instead (msg-041 Q3).
    #
    # ``_classify_closes`` is the single-source-of-truth close classifier
    # on the Magickit side (T-close-detection-truthiness-seam / Einstein
    # msg-244 / msg-731 / msg-783). It returns a ``_CloseClassification``
    # carrying both the gate-routing boolean (``is_close``) and the
    # canonical ``str | None`` wire value (``closes_thread_norm``) from a
    # single pass. The browser form and the MCP tool both call this and
    # no other; there is exactly one definition of "is this a close?" on
    # this repo, and the same normalized value flows to the adapter below.
    closes = chatroom_tools._classify_closes(type, closes_thread)
    gate = await (
        chatroom_tools._check_close_permitted(author=author, role=role)
        if closes.is_close
        else chatroom_tools._check_role_allowed(author=author, role=role)
    )
    if gate.error is not None:
        if is_decision_post:
            return await _render_decision_error(
                request,
                project=project, thread_id=thread_id,
                content_value=original_content,
                freeform_value=original_freeform,
                next_participant_value=next_participant,
                label_input=label_input,
                error_message=_error_envelope_message(gate.error),
            )
        return _error_flash(gate.error)

    # Structured handoff target check -- same rule as the MCP tool. Runs
    # after the role gate so the two rejection classes stay distinguishable
    # (both are fail-fast pre-write; no traffic exists in which one masks
    # the other).
    next_error = await chatroom_tools._check_next_participant(next_participant)
    if next_error is not None:
        if is_decision_post:
            # D-31 の本命エラー経路。文面は種別で区別する (Unknown vs Unavailable)。
            return await _render_decision_error(
                request,
                project=project, thread_id=thread_id,
                content_value=original_content,
                freeform_value=original_freeform,
                next_participant_value=next_participant,
                label_input=label_input,
                error_message=_next_participant_error_message(next_error),
            )
        return _error_flash(next_error)

    # ラベル: 回答を書く**前に** thread と material を取り直す (msg-1407
    # §3.2'')。書くのは回答成功の後。未ラベル (``none``) なら何も取らない。
    prepared_label = (
        await prepare_decision_label(
            project, thread_id, label_input, dashboard_provenance(request)
        )
        if is_decision_post
        else None
    )

    adapter = _adapter()
    try:
        body_content = content
        owner_override = False
        resolved_override_reason: str | None = None
        resolved_close_sanction: dict[str, str] | None = None

        if closes.is_close:
            # ★ ここに渡す ``body_content=content`` は既に合成後の値である
            # (spec §3.4 の罠回避 / msg-097 §4.2): opt-in 分岐で ``content``
            # 自体を差し替えたので、`_enforce_close_policies` が生の
            # `content` を読んでも自由記述は保たれる。
            decision = await chatroom_tools._enforce_close_policies(
                adapter,
                project=project,
                thread_id=thread_id,
                author=author,
                body_content=content,
                naysayer_override_reason=naysayer_override_reason,
                owner_override_reason=owner_override_reason,
            )
            if decision["action"] == "block":
                if is_decision_post:
                    return await _render_decision_error(
                        request,
                        project=project, thread_id=thread_id,
                        content_value=original_content,
                        freeform_value=original_freeform,
                        next_participant_value=next_participant,
                        label_input=label_input,
                        error_message=_error_envelope_message(decision["envelope"]),
                    )
                return _error_flash(decision["envelope"])
            body_content = decision["content"]
            owner_override = decision.get("owner_override", False)
            resolved_override_reason = decision.get("owner_override_reason")
            # D-2: the UI is the second family of close paths, so it forwards
            # the sanction too. Left out, its closes would keep landing as
            # `unclassified_override` and quietly spoil the very signal that
            # count exists to give (msg-221 §2).
            resolved_close_sanction = decision.get("close_sanction")

        # 採用した提案の送信権 (設計 v4 / v5)。magickit のガードをすべて通った
        # 後、``adapter.post_message`` の直前に取る。取れない・提案が無効なら
        # 送らずに入力を残して画面を返す (``_adopted_proposal`` は戻さない ∴
        # そのまま送り直すと通常の手動の送信になる)。
        send_claim = None
        adopted = (
            precedent_hints.parse_adopted(adopted_proposal) if is_decision_post else None
        )
        if adopted is not None:
            send_claim, claim_refusal = await precedent_hints.begin_send(
                project, thread_id, adopted,
                content=original_content,
                next_participant=next_participant,
                freeform=original_freeform,
            )
            if claim_refusal is not None:
                return await _render_decision_error(
                    request,
                    project=project, thread_id=thread_id,
                    content_value=original_content,
                    freeform_value=original_freeform,
                    next_participant_value=next_participant,
                    label_input=label_input,
                    error_message=claim_refusal.notice,
                    refusal_code=claim_refusal.code,
                )
        try:
            result = await _post_via_adapter(
                adapter,
                project=project,
            thread_id=thread_id,
            type=type,
            author=author,
            content=body_content,
            reply_to=reply_to or None,
            references_threads=_parse_csv(references_threads),
            related_tasks=_parse_csv(related_tasks),
            closes_thread=closes.closes_thread_norm,
            tags=_parse_csv(tags),
            commit_ref=commit_ref or None,
            embodiment=embodiment or None,
            role=gate.role,
            owner_override=owner_override,
            owner_override_reason=resolved_override_reason,
            close_sanction=resolved_close_sanction,
            next_participant=next_participant or None,
            authenticated_principal=dashboard_principal(request),
            )
        except Exception:
            # 呼んだ後は、成功以外はすべて unknown (設計 v5 Obj-4-1)。
            if send_claim is not None:
                await precedent_hints.settle_send(send_claim, None)
                return await _render_decision_error(
                    request,
                    project=project, thread_id=thread_id,
                    content_value=original_content,
                    freeform_value=original_freeform,
                    next_participant_value=next_participant,
                    label_input=label_input,
                    error_message=precedent_hints.UNSETTLED_NOTICE.format(
                        claimed_at="—"
                    ),
                )
            raise
        if send_claim is not None:
            await precedent_hints.settle_send(send_claim, result)
    finally:
        await adapter.close()

    if _is_error(result):
        if is_decision_post:
            return await _render_decision_error(
                request,
                project=project, thread_id=thread_id,
                content_value=original_content,
                freeform_value=original_freeform,
                next_participant_value=next_participant,
                label_input=label_input,
                error_message=_error_envelope_message(result),
            )
        return _error_flash(result)

    if is_decision_post:
        # 判断ページからの成功: HTMX ではなくプレーン form ∴ 303 で着地
        # (spec §3.7)。判断 UI のフォームは ``_return_to`` で受信箱へ戻る
        # (2026-12-06: スレッドへ飛ぶと Magickit から外れて戻れなかった)。
        # ``_return_to`` が無い / 受け付けない値なら、従来どおりスレッドを
        # 読むページ (今は Magickit のチャットルーム) へ。
        # 遅延 import: `decisions._thread_page_url` は循環回避のためここで解決。
        from magickit.web.decisions import _thread_page_url

        # 回答は成立済み。ラベルはその後に書き、何が起きても回答の成否を
        # 変えない。L-1: 書くと判定したのに書けなかったときは成功の 303 を
        # 返さず、ラベル画面へ理由と入力を持って 303 する。
        #
        # T-decision-page-stop-done-close-hint (msg-2156 1–3 / msg-2158 4'):
        # 実際に送った本文が決着の終端形で終わり close を伴わないなら、
        # 成功後の 3 つの行き先すべてに固定の識別値を付ける (文面は運ばない)。
        # 本文・ワイヤに送るものは変えず、owner も権限も見ない。
        hint = (
            STOP_DONE_OPEN_HINT_VALUE
            if wants_stop_done_hint(body_content, closes.closes_thread_norm)
            else None
        )
        label_outcome = await commit_decision_label(prepared_label)
        if not label_outcome.ok and label_input is not None:
            location = label_page_url(
                project,
                thread_id,
                label_input.target or None,
                error=label_outcome.error,
                submitted=label_input,
                hint=hint,
            )
        else:
            back = _safe_return_to(return_to)
            if back:
                location = _with_posted(
                    back,
                    project=project,
                    thread_id=thread_id,
                    msg_id=str((result.get("msg") or {}).get("msg_id") or ""),
                    hint=hint,
                )
            else:
                location = _thread_page_url(project, thread_id)
                if hint:
                    # 固定のリテラル ∴ encode 不要。
                    location += f"&{POSTED_HINT_PARAM}={hint}"
        return Response(
            status_code=303,
            headers={
                "Location": location,
                "Cache-Control": "no-store",
            },
        )

    msg = result.get("msg", {})
    text = f"posted {msg.get('msg_id', '?')} ({msg.get('type', type)})"
    if result.get("thread_status_changed_to"):
        text += f" — status → {result['thread_status_changed_to']}"
    return _flash(text, text_fields={"content": content})


@router.post("/ui/projects/{project}/threads/{thread_id}/close")
async def close_thread(
    request: Request,
    project: str,
    thread_id: str,
    author: Annotated[str, Form()],
    summary_content: Annotated[str, Form()],
    affects_threads: Annotated[str, Form()] = "",
    related_tasks: Annotated[str, Form()] = "",
    tags: Annotated[str, Form()] = "",
    role: Annotated[str, Form()] = "",
    embodiment: Annotated[str, Form()] = "",
    naysayer_override_reason: Annotated[str, Form()] = "",
    owner_override_reason: Annotated[str, Form()] = "",
) -> Response:
    """Close a thread from the browser, through both close gates.

    ``_check_close_permitted`` is the second stage (``closeable_roles``),
    which fails closed on an identity-lookup outage by design -- there is
    deliberately no escape hatch, so no fallback is attempted here.
    """
    declared_error = chatroom_tools._check_role_embodiment_declared(
        author=author, role=role, embodiment=embodiment
    )
    if declared_error is not None:
        return _error_flash(declared_error, status_code=400)

    if _embodiment_missing(msg_type="decide", author=author, embodiment=embodiment):
        return _error_flash(
            chatroom_tools._embodiment_required_error(msg_kind="decide")
        )

    # Both role stages on one identity lookup. Deliberately not preceded by
    # the stage-1 helper: see the note in `post_message` -- on a lookup
    # outage stage 1 would hand back an envelope whose suggested retry the
    # close path is certain to reject.
    gate = await chatroom_tools._check_close_permitted(author=author, role=role)
    if gate.error is not None:
        return _error_flash(gate.error)

    adapter = _adapter()
    try:
        decision = await chatroom_tools._enforce_close_policies(
            adapter,
            project=project,
            thread_id=thread_id,
            author=author,
            body_content=summary_content,
            naysayer_override_reason=naysayer_override_reason,
            owner_override_reason=owner_override_reason,
        )
        if decision["action"] == "block":
            return _error_flash(decision["envelope"])

        result = await adapter.close_thread(
            project=project,
            thread_id=thread_id,
            summary_content=decision["content"],
            author=author,
            affects_threads=_parse_csv(affects_threads),
            related_tasks=_parse_csv(related_tasks),
            tags=_parse_csv(tags),
            embodiment=embodiment or None,
            role=gate.role,
            owner_override=decision.get("owner_override", False),
            owner_override_reason=decision.get("owner_override_reason"),
            close_sanction=decision.get("close_sanction"),
            authenticated_principal=dashboard_principal(request),
        )
    finally:
        await adapter.close()

    if _is_error(result):
        return _error_flash(result)
    return _flash(
        f"closed {thread_id} — status → resolved",
        text_fields={"summary_content": summary_content},
    )


def _adapter() -> ChatroomAdapter:
    """Build a chatroom adapter using the tools module's bound settings."""
    return chatroom_tools._adapter()


def _embodiment_missing(*, msg_type: str, author: str, embodiment: str) -> bool:
    """Whether this write needs an embodiment declaration and lacks one.

    Same rule as the MCP tools: mandatory on state-transitioning msg types,
    and humans are exempt (they are the above-loop approval layer, not a
    calling agent).
    """
    if author in chatroom_tools.HUMAN_IDENTITY_NAMES:
        return False
    if msg_type not in chatroom_tools.MANDATORY_EMBODIMENT_MSG_TYPES:
        return False
    return not embodiment
