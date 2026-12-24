r"""判断ページの「聞くべきだったか」ラベル — 単位 A (spirrow-magickit).

thread: spirrow-magickit ``T-decision-page-escalation-feedback-label``.
正本は msg-1407 (最終まとめ) に、msg-1411 / msg-1416 / msg-1445 /
msg-1448 / msg-1451 の差し替えを重ねたもの。Tier-C (goal) は msg-1486 で
human が承認済み。

何をするか
----------

- 判断ページ (``/dashboard/decisions/{p}/{t}``) の回答フォームに、ラベル
  (``_esc_label``)・理由タグ (``_esc_tags``)・1 行メモ (``_esc_note``)・
  対象 (``_esc_target``) を足す。回答と同じ送信で付く (R1 手数最小)。
- 単独のラベル画面 ``/dashboard/decisions/{p}/{t}/label?msg=`` で、回答後に
  付ける・付け直す・取り消す。
- 読み出し ``GET /v1/escalation-labels`` と ``/v1/escalation-labels/summary``
  (R5)。

SOT は :mod:`magickit.core.escalation_labels` の追記専用テーブル。Conclair
には何も書かない。

対象 msg の決め方 (msg-1445 §3.2''' → msg-1448 → msg-1451)
-----------------------------------------------------------

「エスカレーション msg」の定義は :func:`_is_escalation_msg` 1 か所にだけ
置く: **author が** ``escalation_label_authors`` **に入っていて、最終行が**
``NEXT: human``。relay / bot (``pr-gate-relay`` / ``conductor-relay`` /
``ci-window-state`` …) は author で落ちる。stop マーカーは見ない
(msg-1451: relay の 3 通はマーカー無しで ``NEXT: human`` で終わっていた。
逆に 3 役がマーカーを本文で引用しても対象から外れない)。

使う側は 2 つで、どちらもこの述語を共有する:

- :func:`_resolve_escalation_target` — 判断ページのメインフォーム用。「今の
  対象」を探す。起点 (fresh な material の head、そうでなければ末尾) から
  古い方へ、許可リスト外の author の msg を飛ばして遡り、**最初に見つかった
  許可リスト内の msg 1 通だけ**に述語を当てる (それより先は見ない)。
- :func:`_verify_label_target` — ラベル画面と POST の書き込み直前用。指定
  された msg 1 通を、スレッドの先端からの距離を見ずに確かめる。回答後に
  過去のエスカレーションへ付け直せるのはこちらのおかげ (msg-1448)。

「最終行」の読み方
------------------

3 役の msg の本文は、``NEXT:`` 行の後ろに 1 行の HTML コメント
(``<!-- source: … -->`` / ``<!-- attest: … -->``) を伴うことがある。これは
投稿経路が付けるメタデータで、本文の最終行ではない ∴ 末尾の空行と、
**1 行で閉じた HTML コメントの行**を飛ばした後の行を最終行とする。複数行に
またがるコメントは飛ばさない (今その形の付記は無い。広げるのは実測してから)。

不変条件
--------

- **L-1** (msg-1401): 成功の 303 を返すのは「計画どおりに行を書けた」か
  「:func:`_label_write_plan` が no-op と判定した」ときだけ。書くと判定した
  のに書けなかった (rejected / unverifiable / store 例外 / 入力不正) ときは、
  必ず人に見える形で知らせる。
- **S-1** (msg-1403): 同じ target について、後から増えた行のスナップショット
  が前の行より弱くなることはない (:func:`_resolve_snapshot`)。
- 回答はラベルに左右されない: 判断ページからの POST は、ラベル側が何で
  失敗しても回答の成否を変えない。

Jev 判定の無いカード (fallback) — T-fallback-cards-get-label-form-and-route
--------------------------------------------------------------------------

設計 v3 (Bohr msg-2248、v1 msg-2236 / v2 msg-2246 を引き継ぐ。Einstein の go
msg-2249)。3 役が ``NEXT: human`` と書かずに人へ落ちたカード (relay の
stand-down、NEXT 行が無い、guard (i) …) にもラベル欄を出す。

- **イベント = (target, anchor)**。anchor は人に落ちた停止の msg (材料の
  head)、target はそこから遡って最初の 3 役の msg (:func:`_target_for_anchor`)。
  明示的な ``NEXT: human`` の msg は、それ自身が anchor かつ target。同じ
  target でも anchor が違えば別のイベント (Obj-1-1)。
- **境界**: anchor から target までの間に :data:`SYSTEM_AUTHORS` に無い
  author の投稿が 1 件でもあれば target は無い (Obj-1-2、fail-closed)。
- **anchor の候補**: heads 表 (``decision_material_heads``) の行、今の材料の
  head、明示的な ``NEXT: human`` の msg そのもの (Obj-2-1)。表示した
  カード以外の組にも、有効な組なら保存できる (ラベル画面からの付け直し)。
- **経路 (route)** は :func:`_route_for_event` の規則 1〜7 で決める閉じた値。
  ラベルには保存時の観測 (``route_at_save`` / ``heads_revision``) を残し、
  集計の ``route`` は読み出すときに anchor の heads 行の今の値から求め直す
  (Obj-2-2: 同じ head への後の PUT で停止情報が埋まれば集計に届く)。
- **測定の限界 (Obj-1-5 / Obj-2-4)**: ``stop_reason=human`` で届く経路
  (guard (i) の差し戻し、R6、relay の bad wake など) は、mindwire が別の
  token を送らない限りすべて ``human_gate`` にまとまる。2026-12-08 の手順 0
  では、production の材料 API を読めず、実例の ``stop_reason`` を実測できて
  いない (thread msg-2250)。区別の手掛かりは ``route_detail`` の生の
  ``stop_reason`` と anchor の author (``by_route_anchor_author``) だけで、
  ``pr-gate-relay`` は複数の種類の停止を書くので author でも区別しきれない。
- **Jev の精度評価**には ``jev_comparable`` (``jev_p`` が非 NULL) の行だけを
  使う。fallback のラベルは経路ごとの人の仕事量を測るデータ。
- fallback の ``escalated_by`` は「人に落ちた原因の msg の author」で、その
  人が自分で上げたという意味ではない。

chatroom_writes との境界
------------------------

``chatroom_writes.py`` は msg-072 §1 の語彙制約で consumer 用語の literal
(``NEXT:`` 相当) を持てない ∴ 判定はすべてこの module に置き、
``chatroom_writes`` は :func:`label_input_from_form` /
:func:`prepare_decision_label` / :func:`commit_decision_label` を呼ぶだけに
する。
"""

from __future__ import annotations

import functools
import re
import unicodedata
from dataclasses import dataclass, field
from typing import Annotated, Any
from urllib.parse import quote, urlencode

from fastapi import APIRouter, Form, Query, Request, Response
from fastapi.responses import HTMLResponse, JSONResponse

from magickit.config import get_settings
from magickit.core.escalation_labels import EscalationLabelStore
from magickit.mcp.tools import chatroom as chatroom_tools
from magickit.utils.logging import get_logger
from magickit.web import decisions as decisions_module
from magickit.web import identity
from magickit.web.deps import templates

logger = get_logger(__name__)

router = APIRouter(tags=["escalation-labels"])

_NO_STORE = "no-store, must-revalidate"

# ---------------------------------------------------------------------------
# §3.6 ワイヤ値 — 定数は 1 か所。テンプレートもハンドラもここから読む。
# ---------------------------------------------------------------------------

#: 変更しない (どちらの画面でも「書かない」)。
LABEL_NONE = "none"
LABEL_SHOULD_ASK = "should_ask"
LABEL_SHOULD_NOT_ASK = "should_not_ask"
LABEL_BORDERLINE = "borderline"
#: 取り消す (``label='cleared'`` の行を書く)。current があるときだけ描画する。
LABEL_CLEARED = "cleared"

#: ラベルを付ける 3 値 (表示順)。
LABEL_VALUES: tuple[str, ...] = (LABEL_SHOULD_ASK, LABEL_SHOULD_NOT_ASK, LABEL_BORDERLINE)
#: ワイヤ上で受け付ける全値。
WIRE_VALUES: frozenset[str] = frozenset((LABEL_NONE, *LABEL_VALUES, LABEL_CLEARED))

LABEL_DISPLAY: dict[str, str] = {
    LABEL_NONE: "未ラベル",
    LABEL_SHOULD_ASK: "聞くべきだった",
    LABEL_SHOULD_NOT_ASK: "聞かなくてよかった",
    LABEL_BORDERLINE: "微妙",
    LABEL_CLEARED: "ラベルを取り消す",
}

#: 人手タスク (``route = operator_work``) のカードの表示 (T-human-work-labels-
#: and-discretion-precedents 設計 v1 A-1、msg-2312)。ワイヤ値は変えない:
#: 同じ 3 値を、人手タスクでは「人が要ったか」と読ませるだけ。
LABEL_DISPLAY_OPERATOR_WORK: dict[str, str] = {
    **LABEL_DISPLAY,
    LABEL_SHOULD_ASK: "人が必要だった",
    LABEL_SHOULD_NOT_ASK: "不要だった",
    LABEL_BORDERLINE: "微妙",
}

#: current があるときの ``none`` の表示名。ワイヤ値の意味は §3.6 のとおり
#: 「変更しない」で、取り消しは ``cleared`` が受け持つ。current があるのに
#: 「未ラベル」と表示すると、選んだ人は取り消したつもりになるが何も書かれない
#: (PR #114 gate finding 1) ∴ 表示だけを意味どおりに変える。
LABEL_NONE_KEEP_DISPLAY = "変更しない（今のラベルのまま）"

#: R2: ``should_not_ask`` のときの理由タグ。
TAGS_SHOULD_NOT_ASK: tuple[tuple[str, str], ...] = (
    # 表示に条の数を入れない: 条文が増えても文言を直さずに済む
    # (T-decision-label-form-missing-article-6)。ワイヤ値は変えない。
    ("not_in_rules", "どの条にも当たらない"),
    ("impl_detail", "実装の細部"),
    ("review_finding", "レビュー指摘への対応可否"),
    ("proceed_check", "聞くまでもない確認（「進めますか？」型）"),
    ("other", "その他"),
)
#: R2: ``should_ask`` のときの理由タグ (当たる条) — **互換表示専用**。
#:
#: 一覧が届く前の判断材料のためだけの互換表示。増やさない・変えない
#: (T-decision-label-form-missing-article-6 rev.3 §A-4)。条文への追従は
#: catalog の欄 (mindwire が判断材料と一緒に送る条文一覧、
#: :func:`_rule_catalog_for`) だけが受け持つ。これは、判断材料に対応する
#: 条文一覧を取得できないとき (材料が無い / hash が無い / その hash の一覧が
#: 届いていない) に、それまで選べた ``rule_1``〜``rule_5`` を選べなくしない
#: ためだけに残す。
LEGACY_RULE_TAGS: tuple[tuple[str, str], ...] = (
    ("rule_1", "第 1 条"),
    ("rule_2", "第 2 条"),
    ("rule_3", "第 3 条"),
    ("rule_4", "第 4 条"),
    ("rule_5", "第 5 条"),
)
_TAGS_SHOULD_NOT_ASK_SET: frozenset[str] = frozenset(v for v, _ in TAGS_SHOULD_NOT_ASK)

#: A-2: 「何があれば人が要らなかったか」の閉じた値 (設計 v1 A-2/A-3、msg-2312)。
#: route とは別の軸。理由タグ (``reason_tags``、Jev と比べる軸) とも別の列
#: (``cause``) に入れる。表示順。
CAUSE_CROSS_THREAD_POST = "cross_thread_post"
CAUSE_THREAD_OPEN = "thread_open"
CAUSE_READONLY_CHECK = "readonly_check"
CAUSE_REDECIDED = "redecided"
CAUSE_MECHANISM_FALSE_POSITIVE = "mechanism_false_positive"
CAUSE_DISCRETION = "discretion"
CAUSE_HUMAN_ONLY = "human_only"
CAUSE_OTHER = "other"
CAUSES: tuple[tuple[str, str], ...] = (
    (CAUSE_CROSS_THREAD_POST, "他スレッドへの転送・ID の返信の代行"),
    (CAUSE_THREAD_OPEN, "起票の代行"),
    (CAUSE_READONLY_CHECK, "読み取りの確認"),
    (CAUSE_REDECIDED, "既決の再提示"),
    (CAUSE_MECHANISM_FALSE_POSITIVE, "仕組みの誤検知"),
    (CAUSE_DISCRETION, "方針上は裁量でよい"),
    (CAUSE_HUMAN_ONLY, "本当に人が必要"),
    (CAUSE_OTHER, "その他（メモ必須）"),
)
CAUSE_VALUES: frozenset[str] = frozenset(v for v, _ in CAUSES)

#: 欄の種類 (:func:`_rule_catalog_for` の 1 つ目の値)。
RULES_CATALOG = "catalog"
RULES_LEGACY = "legacy"

#: legacy の欄に添える 1 行 (msg-2065 Obj-3-1)。材料が無い / hash が無い /
#: hash はあるが一覧が届いていない、のどれにも当てはまる文。
LEGACY_RULES_NOTICE = (
    "この判断材料に対応する条文一覧を取得できないため、従来の欄を表示しています"
)
#: 表示中の欄に無い旧タグを、チェック済みのまま描くときの添え書き。
ORPHAN_TAG_SUFFIX = {
    RULES_CATALOG: "（この版の条文には無い）",
    RULES_LEGACY: "（条文未受信）",
}
#: catalog の欄で見せる条文の先頭の長さ (全文は ``title`` 属性)。
RULE_SUMMARY_MAX = 40

#: fallback のイベントの欄に添える 1 行 (誰が上げたかの誤読を防ぐ、設計 v1 §4)。
FALLBACK_NOTICE = (
    "この件は 3 役が human 宛てにしたのではなく、停止の結果人に届いたものです。"
    "対象は停止の原因になった 3 役の msg です"
)

#: 1 行メモの上限 (msg-1407 §1 ``note(≤200)``)。
NOTE_MAX = 200

#: ``snapshot_source`` の 3 値 (msg-1393 §1)。
SNAPSHOT_FRESH = "material_fresh"
SNAPSHOT_MISMATCH = "material_mismatch"
SNAPSHOT_ABSENT = "material_absent"

#: heads 表の行から取ったスナップショット (fallback の過去の anchor、設計 v2 Obj-1-4)。
SNAPSHOT_HEAD = "material_head"

#: ``_verify_label_event`` の 4 値 (msg-1407 §3.5 / msg-1448 / 設計 v3 §2)。
VERIFY_FOUND = "found"
VERIFY_FOUND_FALLBACK = "found_fallback"
VERIFY_REJECTED = "rejected"
VERIFY_UNVERIFIABLE = "unverifiable"

#: ラベルが書けなかった理由のコード。ラベル画面の ``?error=`` にも載る。
ERR_REJECTED = VERIFY_REJECTED
ERR_UNVERIFIABLE = VERIFY_UNVERIFIABLE
ERR_STORE = "store"
ERR_INVALID_LABEL = "invalid_label"
ERR_NOTE_TOO_LONG = "note_too_long"
#: cause の入力規則 (設計 v1 A-2 の表) に反する。
ERR_CAUSE_REQUIRED = "cause_required"
ERR_CAUSE_INVALID = "cause_invalid"
ERR_CAUSE_NOTE_REQUIRED = "cause_note_required"
#: ``fix_ref`` が ``<project>/<thread_id>`` の形でない (設計 v1 A-4)。
ERR_FIX_REF_INVALID = "fix_ref_invalid"
#: B-3 の画面側 (設計 v1 msg-2312)。印を付けたのに原則が無い / 原則が長すぎる。
ERR_PRECEDENT_PRINCIPLE = "precedent_principle_invalid"
#: すでにあった判例の ID が、判例の表に無い (設計 v1 B-3: 存在しない ID は 400)。
ERR_EXISTING_PRECEDENT_UNKNOWN = "existing_precedent_unknown"

#: 判例の候補にする原則の長さの上限 (字数、設計 v1 B-3)。
PRECEDENT_PRINCIPLE_MAX = 200

#: 根本対応の参照 ``<project>/<thread_id>`` の形 (設計 v1 A-4)。台帳
#: (:mod:`magickit.web.label_stats`) も同じ式で確かめる。
FIX_REF_RE = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]{0,99}/[A-Za-z0-9][A-Za-z0-9._-]{0,199}")

#: ``?error=`` に知らないコードが来たときの固定文言。
ERROR_UNKNOWN_MESSAGE = "不明な理由で保存できませんでした。"

#: anchor と target の間に挟まっても境界にならない author (設計 v2 §2)。
#: 閉じた集合: ここに無い author が間にあれば target は無い (fail-closed)。
#: 2026-12-08 時点でリポジトリと実例で確かめた relay / bot の名前だけを
#: 並べる。sweep の wake の author 名は確認できていないので入れていない。
SYSTEM_AUTHORS: frozenset[str] = frozenset(
    {"pr-gate-relay", "conductor-relay", "ci-window-state"}
)

#: 経路の閉じた値 (設計 v1 §3 の規則 1〜7)。
ROUTE_NEXT_HUMAN = "next_human"
ROUTE_PROTOCOL_VIOLATION = "protocol_violation"
ROUTE_HUMAN_GATE = "human_gate"
ROUTE_OTHER = "other"
ROUTE_UNRECORDED = "unrecorded"
#: 規則 3: ``parked_lane`` の値をそのまま route にするもの。
ROUTE_PARKED_OPERATOR_WORK = "operator_work"
ROUTE_PARKED_LANES: frozenset[str] = frozenset(
    {"merge_wait", ROUTE_PARKED_OPERATOR_WORK, "misroute"}
)
#: 規則 5: ``stop_reason`` の既知の token → route。
ROUTE_STOP_REASONS: dict[str, str] = {
    "no_handoff_to_human": "absent_next",
    "no_progress_to_human": "no_progress",
    "self_handoff_to_human": "self_handoff",
    "round_cap": "round_cap",
    "empty_thread": "empty_thread",
    # 設計 v4 §A: Decider が設計の go を人の承認に回した停止 (mindwire #737)。
    "go_gate_to_human": "go_gate_to_human",
}
#: 設計 v5 §C: 既決のあと、ループが止まっている (:func:`_stalled_after_decide`)。
ROUTE_STALLED_AFTER_DECIDE = "stalled_after_decide"
#: 設計 v5 §C 条件 1: 停止を示す根拠になる ``stop_reason`` (conductor の停止記録)。
STALL_STOP_REASONS: frozenset[str] = frozenset({"no_progress_to_human", "round_cap"})
ROUTE_VALUES: frozenset[str] = frozenset(
    {
        ROUTE_NEXT_HUMAN,
        ROUTE_PROTOCOL_VIOLATION,
        *ROUTE_PARKED_LANES,
        ROUTE_HUMAN_GATE,
        *ROUTE_STOP_REASONS.values(),
        ROUTE_STALLED_AFTER_DECIDE,
        ROUTE_OTHER,
        ROUTE_UNRECORDED,
    }
)

#: export / summary のスナップショットの 3 区分 (設計 v2 §4)。
SNAPSHOT_STATUS_JEV = "jev_comparable"
SNAPSHOT_STATUS_NO_JEV = "jev_absent"
SNAPSHOT_STATUS_UNAVAILABLE = "snapshot_unavailable"

ERROR_MESSAGES: dict[str, str] = {
    ERR_REJECTED: (
        "この msg はラベルの対象 (3 役が human に上げた msg、または人に落ちた"
        "停止の原因になった 3 役の msg) ではありません。"
        "保存していません。"
    ),
    ERR_UNVERIFIABLE: (
        "この msg をスレッドの取得範囲内で確認できませんでした。保存していません。"
    ),
    ERR_STORE: "ラベルを保存できませんでした (store の例外)。回答は送信済みです。",
    ERR_INVALID_LABEL: "ラベルの値が不正です。保存していません。",
    ERR_NOTE_TOO_LONG: f"メモは {NOTE_MAX} 文字以内にしてください。保存していません。",
    ERR_CAUSE_REQUIRED: (
        "この件は「不要だった理由」が必須です（「不要だった」「微妙」のとき）。"
        "保存していません。"
    ),
    ERR_CAUSE_INVALID: (
        "ラベルと「不要だった理由」が合っていません（「人が必要だった」は"
        "「本当に人が必要」だけ、「不要だった」は「本当に人が必要」以外）。"
        "保存していません。"
    ),
    ERR_CAUSE_NOTE_REQUIRED: "理由が「その他」のときはメモが必須です。保存していません。",
    ERR_FIX_REF_INVALID: (
        "根本対応は「<project>/<thread_id>」の形で書いてください。保存していません。"
    ),
    ERR_PRECEDENT_PRINCIPLE: (
        f"判例の候補にするときは、原則を 1〜{PRECEDENT_PRINCIPLE_MAX} 字で書いてください。"
        "保存していません。"
    ),
    ERR_EXISTING_PRECEDENT_UNKNOWN: "その判例 ID はありません。保存していません。",
}


# ---------------------------------------------------------------------------
# store accessor (``decisions._get_material_store`` と同じ形)
# ---------------------------------------------------------------------------


@functools.lru_cache(maxsize=1)
def _get_label_store() -> EscalationLabelStore:
    """process-singleton の ``EscalationLabelStore``。

    ``decisions._get_material_store`` と同じ理由で無引数・lru_cache。tests は
    この関数をまるごと差し替える (``tests/unit/conftest.py``)。
    """
    return EscalationLabelStore(db_path=get_settings().db_path)


def _label_authors() -> frozenset[str]:
    """``escalation_label_authors`` を casefold した集合。"""
    return frozenset(
        str(name).strip().casefold()
        for name in get_settings().escalation_label_authors
        if str(name or "").strip()
    )


# ---------------------------------------------------------------------------
# 述語と、それを共有する 2 つの使い手
# ---------------------------------------------------------------------------

_TRAILING_COMMENT_LINE_RE = re.compile(r"^\s*<!--.*-->\s*$")
_HUMAN_HANDOFF_LINE_RE = re.compile(
    rf"^\s*{re.escape(decisions_module._NEXT_KEYWORD)}\s*"
    rf"(?:{'|'.join(re.escape(h) for h in sorted(decisions_module._HUMAN_IDENTITIES))})\s*$",
    re.IGNORECASE,
)


def _final_line(content: str) -> str:
    """末尾の空行と 1 行 HTML コメントを飛ばした最終行 (module docstring 参照)。"""
    lines = content.splitlines()
    while lines and (not lines[-1].strip() or _TRAILING_COMMENT_LINE_RE.match(lines[-1])):
        lines.pop()
    return lines[-1] if lines else ""


def _msg_author(msg: dict[str, Any]) -> str:
    return str(msg.get("author") or "").strip()


def _is_label_author(msg: dict[str, Any], authors: frozenset[str]) -> bool:
    return _msg_author(msg).casefold() in authors


def _is_escalation_msg(msg: dict[str, Any], authors: frozenset[str]) -> bool:
    """3 役が human に上げた msg か (msg-1451 の述語、唯一の定義)。

    1. author が ``escalation_label_authors`` に入っている
    2. 最終行が ``NEXT: human``
    """
    if not isinstance(msg, dict) or not _is_label_author(msg, authors):
        return False
    return bool(_HUMAN_HANDOFF_LINE_RE.match(_final_line(str(msg.get("content") or ""))))


def _resolve_escalation_target(
    messages: list[dict[str, Any]],
    thread_meta: dict[str, Any],
    material: dict[str, Any] | None,
    authors: frozenset[str],
    *,
    start_msg_id: str | None = None,
) -> dict[str, Any] | None:
    """判断ページのメインフォームが今ラベルを付ける対象 msg (無ければ ``None``)。

    1. 起点: material が fresh ならその head、そうでなければ末尾 msg。
       ``start_msg_id`` を渡すとそれを起点にする (P-L2'' (2) の head 固定)。
       起点が窓の中に見つからなければ ``None`` (確認できないものを対象に
       しない)。
    2. 起点から古い方へ、author が許可リストに無い msg を飛ばす。
    3. 最初に見つかった許可リスト内の msg に :func:`_is_escalation_msg` を
       当て、真ならそれ、偽なら ``None``。それより先は見ない。

    fresh な材料の head が起点のときは 2 の飛ばし方を :func:`_target_for_anchor`
    の境界付きにする (:data:`SYSTEM_AUTHORS` 以外は飛ばさない)。返すのは明示的な
    ``NEXT: human`` だけ: fallback も含めたイベントは :func:`_resolve_label_event`。
    """
    if not messages:
        return None
    if start_msg_id is None:
        head = decisions_module._head_msg_id_from_thread(thread_meta)
        if decisions_module._classify_judgement_state(material, head) == "fresh":
            # fresh な材料の head からは境界付きの walk で決める (設計 v2
            # Obj-1-2: 人の返信をまたいで過去の NEXT: human を拾わない)。
            target = _target_for_anchor(
                messages, str((material or {}).get("head_msg_id") or ""), authors
            )
            return target if target is not None and _is_escalation_msg(target, authors) else None
    if start_msg_id is None:
        start = len(messages) - 1
    else:
        start = next(
            (
                i
                for i, m in enumerate(messages)
                if str(m.get("msg_id") or "") == start_msg_id
            ),
            None,
        )
        if start is None:
            return None
    for msg in reversed(messages[: start + 1]):
        if not _is_label_author(msg, authors):
            continue
        return msg if _is_escalation_msg(msg, authors) else None
    return None


def _index_of(messages: list[dict[str, Any]], msg_id: str) -> int | None:
    if not msg_id:
        return None
    return next(
        (i for i, m in enumerate(messages) if str(m.get("msg_id") or "") == msg_id),
        None,
    )


#: :func:`_walk_to_target` の結果。
_WALK_FOUND = "found"
_WALK_BOUNDARY = "boundary"
_WALK_EXHAUSTED = "exhausted"


def _walk_to_target(
    messages: list[dict[str, Any]], anchor_idx: int, authors: frozenset[str]
) -> tuple[str, dict[str, Any] | None]:
    """anchor (自身を含む) から古い方へ遡る (設計 v2 §2)。

    - ``found``: 最初の 3 役の msg。そこまでの間は :data:`SYSTEM_AUTHORS` だけ。
    - ``boundary``: 3 役より先に、SYSTEM_AUTHORS に無い author の投稿があった。
    - ``exhausted``: 窓の先頭まで 3 役も境界も無かった。
    """
    for msg in reversed(messages[: anchor_idx + 1]):
        if _is_label_author(msg, authors):
            return _WALK_FOUND, msg
        if _msg_author(msg).casefold() in SYSTEM_AUTHORS:
            continue
        return _WALK_BOUNDARY, None
    return _WALK_EXHAUSTED, None


def _target_for_anchor(
    messages: list[dict[str, Any]], anchor_msg_id: str, authors: frozenset[str]
) -> dict[str, Any] | None:
    """anchor から決まる target (無ければ ``None``)。対象を決める唯一の walk。

    Pinned by ``tests/unit/test_escalation_fallback_labels.py::
    test_human_reply_between_is_a_boundary`` and ``::
    test_unknown_author_between_is_a_boundary``.
    """
    idx = _index_of(messages, anchor_msg_id)
    if idx is None:
        return None
    status, msg = _walk_to_target(messages, idx, authors)
    return msg if status == _WALK_FOUND else None


# ---------------------------------------------------------------------------
# 設計 v5 §C: 既決のあと、ループが止まっている (stalled_after_decide)
# ---------------------------------------------------------------------------

#: 人への問いの行 (設計 v5 §C 条件 3)。
_ASK_OR_TIER_C_LINE_RE = re.compile(r"^\s*(?:ASK|TIER-C)\s*:", re.IGNORECASE)
#: 選択を求める節かもしれない行 (Obj-4-2 fix_min)。誰に向けた問いかは本文から
#: 確実には分からないので、当てはまる行が 1 つでもあれば「判別できない」として
#: 通常のカードにする (fail-closed)。宛先が role の節も同じ扱い。
_CHOICE_REQUEST_RE = re.compile(
    r"[?？]|どちら|いずれ|ますか|ですか|でしょうか|選んで|選択|決めて|判断して"
    r"|\bwhich\b|\bwhether\b|\bchoose\b|\bdecide\b"
    # 疑問符の無い依頼・呼びかけ (PR #226 round 1 finding 2)。role 宛ての依頼も
    # 当たるが、誰への依頼かを本文から確定できないので通常カードにする。
    r"|ください|下さい|ご指定|ご指示|ご確認|ご判断|お願い|指定して|教えて"
    r"|さん[、,，\s]|\bplease\b",
    re.IGNORECASE,
)
#: 3 役の投稿が「人への問いは無い」と自ら宣言する行 (最終行の直前に置く)。
#: 自由記述の role 投稿は、この宣言があるときだけ「既知の進行通知の形」として
#: 扱う (PR #226 round 1 finding 2 fix_cut)。
_TIER_C_CHECK_NONE_RE = re.compile(r"^\s*TIER-C-CHECK:\s*none\s*$", re.IGNORECASE)
_NEXT_ROLE_LINE_RE = re.compile(
    rf"^\s*{re.escape(decisions_module._NEXT_KEYWORD)}\s*(\S+)\s*$"
)


#: ``relay_principal`` を渡さなかったとき (設定から読む) の印。
_LOOKUP = object()


def _relay_principal() -> str | None:
    """設定の ``chatroom_relay_principal``。読めた空の設定は ``""``、読めなかった
    ときは ``None`` (PR #226 round 1 finding 3: 区別して、読めなければ判定しない)。

    Pinned by ``tests/unit/test_escalation_fallback_labels.py::
    test_relay_lookup_failure_declines_stall``.
    """
    try:
        from magickit.config import get_settings

        return str(get_settings().chatroom_relay_principal or "")
    except Exception:  # noqa: BLE001
        return None


def _has_stop_evidence(head_row: dict[str, Any] | None) -> bool:
    """条件 1 (停止の根拠) の唯一の定義。表示と route の再計算の両方が使う。

    Pinned by ``tests/unit/test_escalation_fallback_labels.py::
    test_stop_evidence_predicate``.
    """
    if not isinstance(head_row, dict):
        return False
    reason = head_row.get("stop_reason")
    return isinstance(reason, str) and reason in STALL_STOP_REASONS


def _is_human_decide(msg: dict[str, Any], authors: frozenset[str], relay: str) -> bool:
    """人の decide か (設計 v5 §C 条件 2、Obj-4-4 / Obj-5-3)。

    ``authenticated_principal`` が空でないだけでは人とは限らない (relay の投稿
    にも付く: ``mcp/tools/chatroom_relay.py``)。次をすべて満たすときだけ真:
    ``type == "decide"``、``relay_origin`` が空、author が :data:`SYSTEM_AUTHORS`
    でも 3 役でもない、principal が ``tailnet:`` (``web/identity.PRINCIPAL_PREFIX``)
    か ``google:`` (``core/chatroom_relay.PRINCIPAL_GOOGLE_PREFIX``) で始まり、
    設定の relay principal ではない。

    Pinned by ``tests/unit/test_escalation_fallback_labels.py::
    test_human_decide_predicate``.
    """
    from magickit.core.chatroom_relay import PRINCIPAL_GOOGLE_PREFIX
    from magickit.web.identity import PRINCIPAL_PREFIX

    if not isinstance(msg, dict) or msg.get("type") != "decide":
        return False
    if msg.get("relay_origin"):
        return False
    author = _msg_author(msg).casefold()
    if not author or author in SYSTEM_AUTHORS or author in authors:
        return False
    principal = msg.get("authenticated_principal")
    if not isinstance(principal, str) or not principal:
        return False
    if relay and principal == relay:
        return False
    return principal.startswith((PRINCIPAL_PREFIX, PRINCIPAL_GOOGLE_PREFIX))


def _role_handoff(content: str, authors: frozenset[str]) -> str | None:
    """最終行が ``NEXT: <role>`` で、宛先がこのスレッドの 3 役のどれかならその宛先。

    宛先は ``authors`` (casefold 済み) と照合する。``nobody``・``unknown``・
    ``Heisenberg,`` のような未知・崩れた宛先は ``None`` (PR #226 round 1
    finding 1)。

    Pinned by ``tests/unit/test_escalation_fallback_labels.py::
    test_unknown_or_malformed_recipient_is_not_a_handoff``.
    """
    last = _final_line(content)
    if _HUMAN_HANDOFF_LINE_RE.match(last):
        return None
    hit = _NEXT_ROLE_LINE_RE.match(last)
    if not hit or hit.group(1).casefold() not in authors:
        return None
    return hit.group(1)


def _no_new_question(msg: dict[str, Any], authors: frozenset[str]) -> bool:
    """decide のあとの投稿に、新しい問いが無いと確認できるか (条件 3)。

    - 最終行が ``NEXT: human`` の投稿は、作者に関係なく偽 (Obj-5-1: 途中の
      停止通知も含む)。作者の判定より先に見る。
    - :data:`SYSTEM_AUTHORS` の投稿は真。
    - 3 役の投稿は、最終行が 3 役宛ての ``NEXT: <role>``、その直前の行が
      ``TIER-C-CHECK: none`` (人への問いは無いという作者の宣言)、``ASK:`` /
      ``TIER-C:`` の行が無く、選択・依頼かもしれない行も無いときだけ真
      (Obj-4-2、PR #226 round 1 finding 2)。
    - それ以外 (人・作者不明) は偽。
    """
    content = str(msg.get("content") or "")
    if _HUMAN_HANDOFF_LINE_RE.match(_final_line(content)):
        return False
    author = _msg_author(msg).casefold()
    if author in SYSTEM_AUTHORS:
        return True
    if author not in authors or _role_handoff(content, authors) is None:
        return False
    body = [
        line
        for line in content.splitlines()
        if line.strip() and not _TRAILING_COMMENT_LINE_RE.match(line)
    ][:-1]
    if not body or not _TIER_C_CHECK_NONE_RE.match(body[-1]):
        return False
    for line in body[:-1]:
        if _TRAILING_COMMENT_LINE_RE.match(line):
            continue
        if _ASK_OR_TIER_C_LINE_RE.match(line) or _CHOICE_REQUEST_RE.search(line):
            return False
    return True


@dataclass
class StalledAfterDecide:
    """:func:`_stalled_after_decide` の結果。

    - ``decided``: 条件 2〜4 が真 (保存時に ``route_detail`` に残す値)。
    - ``stalled``: それに加えて条件 1 (今の heads 行に停止の根拠) も真。
    """

    decided: bool
    stalled: bool
    decide_msg_id: str = ""
    next_to: str = ""


def _stalled_after_decide(
    messages: list[dict[str, Any]],
    target: dict[str, Any] | None,
    head_row: dict[str, Any] | None,
    authors: frozenset[str],
    *,
    relay_principal: str | None | object = _LOOKUP,
) -> StalledAfterDecide:
    """設計 v5 §C の判定 (唯一の定義)。確かめられない条件は偽 (fail-closed)。

    1. 停止の根拠: ``head_row["stop_reason"]`` が :data:`STALL_STOP_REASONS`。
    2. 人の decide: target より前に :func:`_is_human_decide` の投稿がある。
    3. 新しい問いが無い: 最も新しい decide のあとから target まで (target を
       含む) の投稿がすべて :func:`_no_new_question`。今の停止通知 (head) は
       target より後にあるので区間の外。
    4. 宛先: target の最終行が ``NEXT: <role>``。

    Pinned by ``tests/unit/test_escalation_fallback_labels.py::
    test_stalled_after_decide_table``.
    """
    none = StalledAfterDecide(decided=False, stalled=False)
    if not messages or not isinstance(target, dict):
        return none
    t_idx = _index_of(messages, str(target.get("msg_id") or ""))
    if t_idx is None:
        return none
    next_to = _role_handoff(str(target.get("content") or ""), authors)
    if next_to is None:
        return none
    relay = _relay_principal() if relay_principal is _LOOKUP else relay_principal
    if not isinstance(relay, str):
        # relay の設定を読めなかった: relay の decide を除外できないので判定しない
        return none
    d_idx = next(
        (
            i
            for i in range(t_idx - 1, -1, -1)
            if _is_human_decide(messages[i], authors, relay)
        ),
        None,
    )
    if d_idx is None:
        return none
    if not all(_no_new_question(msg, authors) for msg in messages[d_idx + 1 : t_idx + 1]):
        return none
    return StalledAfterDecide(
        decided=True,
        stalled=_has_stop_evidence(head_row),
        decide_msg_id=str(messages[d_idx].get("msg_id") or ""),
        next_to=next_to,
    )


@dataclass
class LabelEvent:
    """ラベルを付けるイベント。``fallback`` は target が ``NEXT: human`` でないとき。"""

    target: dict[str, Any]
    anchor_msg_id: str
    fallback: bool

    @property
    def target_msg_id(self) -> str:
        return str(self.target.get("msg_id") or "")


def _resolve_label_event(
    messages: list[dict[str, Any]],
    thread_meta: dict[str, Any],
    material: dict[str, Any] | None,
    authors: frozenset[str],
) -> LabelEvent | None:
    """判断ページのメインフォームが今ラベルを付けるイベント (設計 v3 §2)。

    - 材料が fresh: anchor は材料の head。target は :func:`_target_for_anchor`。
      target が明示的な ``NEXT: human`` なら anchor = target のイベント、
      そうでなければ fallback のイベント (anchor = head)。
    - それ以外: 今の挙動のまま (:func:`_resolve_escalation_target` の末尾起点、
      ``NEXT: human`` のときだけ)。
    """
    if not messages:
        return None
    head = decisions_module._head_msg_id_from_thread(thread_meta)
    if decisions_module._classify_judgement_state(material, head) == "fresh":
        anchor = str((material or {}).get("head_msg_id") or "")
        target = _target_for_anchor(messages, anchor, authors)
        if target is None:
            return None
        if _is_escalation_msg(target, authors):
            return LabelEvent(target, str(target.get("msg_id") or ""), False)
        return LabelEvent(target, anchor, True)
    target = _resolve_escalation_target(messages, thread_meta, material, authors)
    if target is None:
        return None
    return LabelEvent(target, str(target.get("msg_id") or ""), False)


def _verify_label_event(
    messages: list[dict[str, Any]] | None,
    thread_meta: dict[str, Any] | None,
    target_msg_id: str,
    anchor_msg_id: str | None,
    authors: frozenset[str],
    anchor_candidates: frozenset[str] | set[str] = frozenset(),
) -> tuple[str, dict[str, Any] | None, str | None]:
    """``(target, anchor)`` の組がラベルの対象かを 4 値で返す (設計 v3 §2)。

    戻り値は ``(verdict, target msg, 正規化した anchor)``。

    - ``found``: target が明示的な ``NEXT: human`` の msg (:func:`_is_escalation_msg`)。
      anchor は target 自身に正規化する (送られた anchor は見ない、Obj-2-1)。
    - ``found_fallback``: target は 3 役の msg で、anchor が候補にあり、
      ``_target_for_anchor(anchor) == target``。
    - ``rejected``: それ以外 (候補に無い anchor、境界がある、別の 3 役に着く …)。
    - ``unverifiable``: スレッドが取れない、または target / anchor が窓の外
      かもしれない (``msg_count`` より少ない messages)。
    """
    if messages is None:
        return VERIFY_UNVERIFIABLE, None, None
    msg_count = (thread_meta or {}).get("msg_count")
    truncated = (
        isinstance(msg_count, int)
        and not isinstance(msg_count, bool)
        and msg_count > len(messages)
    )
    missing = VERIFY_UNVERIFIABLE if truncated else VERIFY_REJECTED
    x_idx = _index_of(messages, target_msg_id)
    if x_idx is None:
        return missing, None, None
    target = messages[x_idx]
    if _is_escalation_msg(target, authors):
        return VERIFY_FOUND, target, target_msg_id
    if not _is_label_author(target, authors):
        return VERIFY_REJECTED, None, None
    if not anchor_msg_id or anchor_msg_id not in anchor_candidates:
        return VERIFY_REJECTED, None, None
    h_idx = _index_of(messages, anchor_msg_id)
    if h_idx is None:
        return missing, None, None
    if h_idx < x_idx:
        return VERIFY_REJECTED, None, None
    status, got = _walk_to_target(messages, h_idx, authors)
    if status == _WALK_FOUND and got is target:
        return VERIFY_FOUND_FALLBACK, target, anchor_msg_id
    return VERIFY_REJECTED, None, None


def _verify_label_target(
    messages: list[dict[str, Any]] | None,
    thread_meta: dict[str, Any] | None,
    target_msg_id: str,
    authors: frozenset[str],
) -> tuple[str, dict[str, Any] | None]:
    """指定された msg がラベルの対象かを 3 値で返す (msg-1448)。

    - ``found``: スレッドにあり、:func:`_is_escalation_msg` が真。
    - ``rejected``: スレッドに無い、または述語が偽。
    - ``unverifiable``: スレッドが取れない、または取れた messages が
      ``msg_count`` より少ない (窓で切られていて「無い」と断定できない)。

    先端からの距離は見ない: 回答してスレッドが進んだ後でも、過去の
    エスカレーションには付けられる。anchor を渡さない :func:`_verify_label_event`
    (fallback は ``rejected`` になる)。
    """
    verdict, found, _anchor = _verify_label_event(
        messages, thread_meta, target_msg_id, None, authors
    )
    return verdict, found


# ---------------------------------------------------------------------------
# 書く / 書かない、タグの整合、スナップショット
# ---------------------------------------------------------------------------


@dataclass
class LabelInput:
    """人が送ってきたラベル入力。手を加えない (I-6)。"""

    label: str
    tags: list[str] = field(default_factory=list)
    note: str = ""
    target: str = ""
    #: フォームの hidden ``_esc_anchor`` (設計 v2 §2)。明示的な ``NEXT: human``
    #: では使わない (anchor = target に正規化する)。
    anchor: str = ""
    #: ``_esc_cause`` (設計 v1 A-2)。空 = 未選択。
    cause: str = ""
    #: ``_esc_fix_ref`` (設計 v1 A-4)。空 = 記録しない。``<project>/<thread_id>``。
    fix_ref: str = ""
    #: B-3 の画面側 (設計 v1 msg-2312)。``_esc_propose_precedent`` の印。
    #: ラベルに記録するだけで、判例の候補の行はここでは作らない (候補は当たる
    #: 条件・当たらない条件が要るので、Fermi が ``precedent_propose`` で起こす)。
    propose_precedent: bool = False
    #: ``_esc_precedent_principle``。印を付けたときは必須、200 字まで。
    precedent_principle: str = ""
    #: ``_esc_existing_precedent_id``。すでに判例があったのに聞かれた件の ID。
    existing_precedent_id: str = ""


def label_input_from_form(
    label: str | None,
    tags: list[str] | None,
    note: str | None,
    target: str | None,
    anchor: str | None = None,
    cause: str | None = None,
    fix_ref: str | None = None,
    propose_precedent: str | None = None,
    precedent_principle: str | None = None,
    existing_precedent_id: str | None = None,
) -> LabelInput | None:
    """フォームの生値から :class:`LabelInput` を作る。ラベル欄が無ければ ``None``。"""
    if label is None:
        return None
    return LabelInput(
        label=label,
        tags=[t for t in (tags or []) if t],
        note=note or "",
        target=target or "",
        anchor=anchor or "",
        cause=cause or "",
        fix_ref=(fix_ref or "").strip(),
        propose_precedent=bool((propose_precedent or "").strip()),
        precedent_principle=(precedent_principle or "").strip(),
        existing_precedent_id=(existing_precedent_id or "").strip(),
    )


def _precedent_fields_error(submitted: LabelInput) -> str | None:
    """B-3 の画面側の入力の形 (設計 v1 msg-2312)。存在の確認は別 (store を読む)。

    Pinned by ``tests/unit/test_precedents_b2.py::test_label_precedent_fields_validation``.
    """
    principle = submitted.precedent_principle
    if len(principle) > PRECEDENT_PRINCIPLE_MAX:
        return ERR_PRECEDENT_PRINCIPLE
    if submitted.propose_precedent and not principle:
        return ERR_PRECEDENT_PRINCIPLE
    return None


async def _existing_precedent_error(precedent_id: str) -> str | None:
    """すでにあった判例の ID が表に無ければ拒否する (設計 v1 B-3)。読めなければ store。

    Pinned by ``tests/unit/test_precedents_b2.py::test_label_existing_precedent_id_must_exist``.
    """
    if not precedent_id:
        return None
    # web.precedents は escalation_labels を import する ∴ ここで遅延 import。
    from magickit.web import precedents as precedents_module

    try:
        row = await precedents_module._get_store().current(precedent_id)
    except Exception as e:  # noqa: BLE001
        logger.warning("escalation label: precedent lookup raised", error=str(e))
        return ERR_STORE
    return None if row is not None else ERR_EXISTING_PRECEDENT_UNKNOWN


def _cause_required(route: str, operator_work: bool = False) -> bool:
    """cause を必須にするカード (設計 v1 A-2「必須にする範囲」)。

    人手タスクのカードと fallback 系 = ``next_human`` 以外の経路。
    ``next_human`` (Jev が判定したカード) では欄は出すが任意。

    人手タスクかどうかは ``operator_work`` (カードの lane、
    :func:`_is_operator_work_card`) で見る。``HUMAN-TASK:`` の 3 行は
    ``NEXT: human`` で終わるので、#159 の規則 1 では route が
    ``next_human`` になる: route だけで見ると、本物の人手タスクのカードが
    任意の側に落ちる。
    """
    return operator_work or route != ROUTE_NEXT_HUMAN


def _is_operator_work_card(head_row: dict[str, Any] | None) -> bool:
    """カードが人手タスク (``ask=operator_work``) か。

    heads 行 (または今の材料) の lane で決める: 規則 1 を飛ばした
    :func:`_route_from_head` が ``operator_work`` (``protocol_violation`` は
    lane より強い、板と同じ)。
    Pinned by ``tests/unit/test_human_work_labels.py::test_human_task_card_with_next_human_is_operator_work``.
    """
    return _route_from_head(head_row) == ROUTE_PARKED_OPERATOR_WORK


# ---------------------------------------------------------------------------
# カードの lane (人手タスクか) — 用語の定義
# ---------------------------------------------------------------------------
#
# PR #163 gate round 2 (msg-2334) と人の裁定 (thread
# T-human-work-labels-and-discretion-precedents、案 A) のために、ここで使う
# 3 つの語を定義する。
#
# - **material head (材料の head)**: 今の判断材料 (``decision_materials`` の
#   行、mindwire が ``PUT /v1/decisions/{project}/{thread}/material`` で送る)
#   の ``head_msg_id``。mindwire の conductor がスレッドを止めて、人に
#   カードを出した時点のスレッドの末尾の msg。lane (``parked_lane``) と
#   ``operator_task`` はこの行に付いて届く。:func:`_head_row_from_material`
#   が heads 行と同じ形にする。
# - **anchor row (anchor の行)**: ラベルのイベントの anchor
#   (#159 のキーの ``COALESCE(anchor_msg_id, target_msg_id)``) を
#   ``head_msg_id`` に持つ heads 行 (:func:`_anchor_candidates` の値)。
#   明示的な ``NEXT: human`` のイベントでは anchor = target なので、
#   target の msg に向けて PUT された材料の行になる。
# - **relay stop (relay の停止)**: label を付ける 3 役の msg の後に、
#   :data:`SYSTEM_AUTHORS` (``pr-gate-relay`` / ``conductor-relay`` /
#   ``ci-window-state``) が書いた停止の msg (例: ``Conductor STALLED``)。
#   これが末尾になると材料の head は relay の msg になり、anchor row と
#   material head が別の行になる。material head から
#   :func:`_walk_to_target` で古い方へ遡ると、relay の msg を飛ばして元の
#   target に着く。

#: material head がこのカードの target に着くか (:func:`_material_head_resolves_to`)。
_HEAD_SAME = "same"
_HEAD_OTHER = "other"
_HEAD_UNKNOWN = "unknown"


def _material_head_resolves_to(
    messages: list[dict[str, Any]] | None,
    head: str,
    target: str,
    authors: frozenset[str],
) -> str:
    """material head から遡って着く msg が ``target`` かを 3 値で返す。

    比べるのは msg ID の一致だけ (人の裁定の条件 1)。

    - ``same``: 遡って着いた msg の ID が ``target`` と一致する。
    - ``other``: 別の msg に着くと決まる。着いた msg の ID が違う、
      head が target より古い、または間に境界 (3 役でも relay でもない
      author の投稿) がある。
    - ``unknown``: 決められない。messages が無い、head か target の ID が
      空、head が窓に無い、窓の先頭まで遡っても着かない、着いた msg に
      ID が無い。
    """
    if not messages or not head or not target:
        return _HEAD_UNKNOWN
    h = _index_of(messages, head)
    if h is None:
        return _HEAD_UNKNOWN
    t = _index_of(messages, target)
    if t is not None and h < t:
        return _HEAD_OTHER
    status, msg = _walk_to_target(messages, h, authors)
    if status == _WALK_FOUND and msg is not None:
        found = str(msg.get("msg_id") or "")
        if not found:
            return _HEAD_UNKNOWN
        return _HEAD_SAME if found == target else _HEAD_OTHER
    if status == _WALK_BOUNDARY:
        return _HEAD_OTHER
    return _HEAD_UNKNOWN


@dataclass(frozen=True)
class CardLane:
    """カードが人手タスクか (``operator_work``) と、文面を読む行 (``task_row``)。

    ``task_row`` は、その行がこのカードのものだと確かめられたときだけ入る。
    fail-closed で人手タスクにしたとき (material head が着く先を決められ
    ない) は ``None``: 別のカードの文面をこのカードのものとして見せない。
    """

    operator_work: bool
    task_row: dict[str, Any] | None


def _card_lane(
    candidates: dict[str, dict[str, Any]],
    anchor: str | None,
    target: str,
    messages: list[dict[str, Any]] | None,
    authors: frozenset[str],
    material: dict[str, Any] | None,
) -> CardLane:
    """カードの lane (用語は上の定義)。

    1. anchor row の lane が ``operator_work`` → 人手タスク。
    2. material head の lane が ``operator_work`` でない (材料が無いを含む)
       → 人手タスクではない。
    3. material head の lane が ``operator_work`` のとき、material head が
       着く先 (:func:`_material_head_resolves_to`) で決める:
       ``same`` → 人手タスク (文面も出す)、``other`` → 人手タスクではない、
       ``unknown`` → 人手タスク (cause を必須にする側に倒す、文面は出さない)。

    anchor row があっても、その lane が ``operator_work`` でなければ 2・3 を
    見る (PR #163 gate round 2: anchor row が material head の lane を隠さない)。
    Pinned by ``tests/unit/test_human_work_labels.py::test_relay_head_operator_work_reaches_target_card``,
    ``::test_relay_head_operator_work_unknown_target_fails_closed`` and
    ``::test_material_head_resolves_to_by_id``.
    """
    anchor_row = candidates.get(anchor) if anchor else None
    if _is_operator_work_card(anchor_row):
        return CardLane(True, anchor_row)
    head_row = _head_row_from_material(material)
    if head_row is None or not _is_operator_work_card(head_row):
        return CardLane(False, None)
    verdict = _material_head_resolves_to(
        messages, str(head_row["head_msg_id"]), target, authors
    )
    if verdict == _HEAD_SAME:
        return CardLane(True, head_row)
    if verdict == _HEAD_OTHER:
        return CardLane(False, None)
    return CardLane(True, None)


def _resolve_cause(
    label: str, cause: str, note: str, route: str, operator_work: bool = False
) -> tuple[str | None, str | None]:
    """保存する cause と、規則違反のエラーコード (設計 v1 A-2 の表)。

    戻り値は ``(cause, error)``。``error`` が ``None`` でなければ保存しない。

    - ``cleared``: cause は持たない (``None``)。
    - 知らない値 → ``cause_invalid``。
    - ``should_ask``: 未入力なら ``human_only``。``human_only`` 以外は ``cause_invalid``。
    - ``should_not_ask``: ``human_only`` は ``cause_invalid`` (矛盾)。
    - ``should_not_ask`` / ``borderline``: :func:`_cause_required` の経路で
      未入力なら ``cause_required``。任意の経路では未入力 = ``None``。
    - ``other`` はメモが空なら ``cause_note_required``。

    Pinned by ``tests/unit/test_human_work_labels.py::test_cause_rules_table``.
    """
    if label == LABEL_CLEARED:
        return None, None
    value = cause.strip()
    if value and value not in CAUSE_VALUES:
        return None, ERR_CAUSE_INVALID
    if label == LABEL_SHOULD_ASK:
        if not value:
            return CAUSE_HUMAN_ONLY, None
        if value != CAUSE_HUMAN_ONLY:
            return None, ERR_CAUSE_INVALID
        return value, None
    if label == LABEL_SHOULD_NOT_ASK and value == CAUSE_HUMAN_ONLY:
        return None, ERR_CAUSE_INVALID
    if not value:
        if _cause_required(route, operator_work):
            return None, ERR_CAUSE_REQUIRED
        return None, None
    if value == CAUSE_OTHER and not note.strip():
        return None, ERR_CAUSE_NOTE_REQUIRED
    return value, None


def _tags_mismatch(label: str, tags: list[str], allowed_rule_ids: frozenset[str]) -> bool:
    """§3.3': ラベルとタグが合っていないか。合っていなくても保存はする。

    ``allowed_rule_ids`` は ``should_ask`` の組 = 表示した欄の id (catalog の
    id か :data:`LEGACY_RULE_TAGS`) と、対象の今のラベルにすでにある条の
    タグ (:func:`_allowed_rule_ids`)。パターンでは許さない
    (msg-2061 Obj-1-5): 一覧に無い ``rule_999`` は不整合。

    - ``should_ask`` / ``should_not_ask``: 自分の組以外のタグがあれば不整合。
    - ``borderline``: R2 にタグの組が無い ∴ どちらの組のタグも矛盾しない。
      知らないタグだけを不整合とする。
    - 未知のタグはどのラベルでも不整合。
    """
    if label == LABEL_SHOULD_NOT_ASK:
        allowed = _TAGS_SHOULD_NOT_ASK_SET
    elif label == LABEL_SHOULD_ASK:
        allowed = allowed_rule_ids
    else:
        allowed = _TAGS_SHOULD_NOT_ASK_SET | allowed_rule_ids
    return any(t not in allowed for t in tags)


# ---------------------------------------------------------------------------
# 当たる条の欄: catalog / legacy (T-decision-label-form-missing-article-6)
# ---------------------------------------------------------------------------


async def _rule_catalog_for(
    material: dict[str, Any] | None,
) -> tuple[str, list[dict[str, str]] | None]:
    """この判断材料に使う当たる条の欄を決める唯一の場所。

    - ``("catalog", rules)``: 材料に ``rules_hash`` があり、それと一致する
      一覧が保存されているとき。fresh かどうかは見ない。他の hash の一覧に
      切り替えない (msg-2061 Obj-1-2)。
    - ``("legacy", None)``: それ以外のすべて (材料が無い / hash が無い /
      一致する一覧が無い / store が読めない)。現在の版を推測して当てはめない。
    """
    rules_hash = material.get("rules_hash") if isinstance(material, dict) else None
    if not isinstance(rules_hash, str) or not rules_hash:
        return RULES_LEGACY, None
    try:
        rules = await decisions_module._get_material_store().get_rule_catalog(rules_hash)
    except Exception as e:  # noqa: BLE001 - 読めなければ legacy (欄は出す)
        logger.warning(
            "escalation label: rule catalog read raised",
            rules_hash=rules_hash, error=str(e),
        )
        return RULES_LEGACY, None
    if not rules:
        return RULES_LEGACY, None
    return RULES_CATALOG, rules


#: 照合が ``mismatch`` のときに見出しの代わりに出す警告 (msg-2476 Obj-1-3)。
RULES_MISMATCH_WARNING = "判断材料の版表記とコミットの条文が一致しません"


def _rules_version_for(material: dict[str, Any] | None) -> dict[str, str | None] | None:
    """当たる条の見出しに添える版表記 (msg-2476 Obj-1-3 の表)。

    - ``rules_commit`` が無い (照合 NULL) → ``None``: 今までどおり何も足さない。
    - ``match`` → ``commit <7桁> · sha256 <8桁>``
    - ``unverifiable`` → ``commit <7桁>（未照合）· sha256 <8桁>``
    - ``mismatch`` → commit は出さず、警告と ``sha256 <8桁>``
    - それ以外の値 (知らない状態) → ``unverifiable`` と同じに扱う
      (検証済みに見せない)。

    欄の中身 (条文一覧) はこれに関わらず ``rules_hash`` だけで引く (D-3)。
    Pinned by tests/unit/test_tierc_rules_material.py::test_heading_per_verification_state.
    """
    if not isinstance(material, dict):
        return None
    commit = material.get("rules_commit")
    rules_hash = material.get("rules_hash")
    if not isinstance(commit, str) or not commit or not isinstance(rules_hash, str):
        return None
    hex_hash = rules_hash.removeprefix("sha256:")
    sha_part = f"sha256 {hex_hash[:8]}"
    state = material.get("rules_verified")
    if state == "mismatch":
        return {"text": sha_part, "warning": RULES_MISMATCH_WARNING}
    if state == "match":
        return {"text": f"commit {commit[:7]} · {sha_part}", "warning": None}
    return {"text": f"commit {commit[:7]}（未照合）· {sha_part}", "warning": None}


def _rule_number(rule_id: str) -> str:
    return rule_id[len("rule_"):] if rule_id.startswith("rule_") else rule_id


def _rule_summary(text: str) -> str:
    """条文の最初の一文を ``RULE_SUMMARY_MAX`` 字で切ったもの。"""
    first = re.split(r"(?<=。)|\n", text.strip(), maxsplit=1)[0].strip()
    if len(first) > RULE_SUMMARY_MAX:
        return first[:RULE_SUMMARY_MAX] + "…"
    return first


def _rule_choices(kind: str, rules: list[dict[str, str]] | None) -> list[tuple[str, str, str]]:
    """表示する当たる条の欄 ``(value, 表示, title)``。並びは一覧の順。"""
    if kind == RULES_CATALOG and rules:
        return [
            (
                r["id"],
                f"第 {_rule_number(r['id'])} 条 — {_rule_summary(r['text'])}",
                r["text"],
            )
            for r in rules
        ]
    return [(v, text, "") for v, text in LEGACY_RULE_TAGS]


def _allowed_rule_ids(
    kind: str, rules: list[dict[str, str]] | None, current: dict[str, Any] | None
) -> frozenset[str]:
    """``should_ask`` で整合とみなす条の id (msg-2062 Obj-1-5 (i)+(ii))。

    (i) 表示した欄の id と、(ii) 対象の今のラベルにすでに付いている条の
    タグ (旧版にしか無い条を残すため) だけ。
    """
    ids = {v for v, _, _ in _rule_choices(kind, rules)}
    for tag in (current or {}).get("reason_tags") or []:
        if isinstance(tag, str) and decisions_module.RULE_ID_RE.fullmatch(tag):
            ids.add(tag)
    return frozenset(ids)


def _current(history_rows: list[dict[str, Any]]) -> dict[str, Any] | None:
    """有効な current 行。最新行が ``cleared`` なら ``None`` (未ラベル)。"""
    if not history_rows:
        return None
    last = history_rows[-1]
    return None if last.get("label") == LABEL_CLEARED else last


def _label_write_plan(
    current: dict[str, Any] | None,
    submitted: LabelInput,
    cause: str | None = None,
) -> bool:
    """書くなら ``True``、no-op なら ``False`` (msg-1401 §3.6)。

    1. ``none`` → 書かない
    2. ``cleared`` だが current が無い → 書かない
    3. current と label・tags・note・cause・fix_ref がすべて同じ → 書かない
    4. それ以外 → 書く

    ``cause`` は :func:`_resolve_cause` で決めた保存する値 (未入力の
    ``should_ask`` は ``human_only``)。省けば送られた値で比べる。
    """
    if submitted.label == LABEL_NONE:
        return False
    if submitted.label == LABEL_CLEARED:
        return current is not None
    if current is not None and (
        current.get("label") == submitted.label
        and list(current.get("reason_tags") or []) == list(submitted.tags)
        and (current.get("note") or "") == submitted.note
        and (current.get("cause") or None)
        == (cause if cause is not None else (submitted.cause or None))
        and (current.get("fix_ref") or None) == (submitted.fix_ref or None)
        and bool(current.get("propose_precedent")) == submitted.propose_precedent
        and (current.get("precedent_principle") or "") == submitted.precedent_principle
        and (current.get("existing_precedent_id") or "") == submitted.existing_precedent_id
    ):
        return False
    return True


def _empty_snapshot(source: str) -> dict[str, Any]:
    return {
        "snapshot_source": source,
        "rules_hash": None,
        "rules_commit": None,
        "precedents_hash": None,
        "jev_p": None,
        "jev_rule": None,
        "jev_model_version": None,
    }


def _snapshot_from_material(material: dict[str, Any] | None, target: str) -> dict[str, Any]:
    """今の material からスナップショットを求める。例外を投げない (msg-1399)。

    1. material が None → ``material_absent``
    2. ``head_msg_id`` が空でない str でない → ``material_mismatch``
    3. ``head_msg_id != target`` → ``material_mismatch``
    4. それ以外 → ``material_fresh``。jev / ``rules_hash`` はある場合だけ。
    """
    if not isinstance(material, dict):
        return _empty_snapshot(SNAPSHOT_ABSENT)
    head = material.get("head_msg_id")
    if not isinstance(head, str) or not head or head != target:
        return _empty_snapshot(SNAPSHOT_MISMATCH)
    snap = _empty_snapshot(SNAPSHOT_FRESH)
    rules_hash = material.get("rules_hash")
    if isinstance(rules_hash, str):
        snap["rules_hash"] = rules_hash
    rules_commit = material.get("rules_commit")
    if isinstance(rules_commit, str):
        snap["rules_commit"] = rules_commit
    precedents_hash = material.get("precedents_hash")
    if isinstance(precedents_hash, str):
        snap["precedents_hash"] = precedents_hash
    jev = material.get("jev")
    if isinstance(jev, dict):
        p = jev.get("should_ask_human")
        if isinstance(p, (int, float)) and not isinstance(p, bool):
            snap["jev_p"] = float(p)
        if isinstance(jev.get("rule"), str):
            snap["jev_rule"] = jev["rule"]
        if isinstance(jev.get("model_version"), str):
            snap["jev_model_version"] = jev["model_version"]
    return snap


def _route_from_head(head_row: dict[str, Any] | None) -> str:
    """規則 2〜7 (設計 v1 §3)。``head_row`` は heads 行 (または今の材料から作った同じ形)。

    2. ``protocol_violation`` が真 → ``protocol_violation``
    3. ``parked_lane`` が :data:`ROUTE_PARKED_LANES` → その値
    4. ``stop_reason == "human"`` → ``human_gate``
    5. ``stop_reason`` が :data:`ROUTE_STOP_REASONS` → 対応する値
    6. それ以外の空でない ``stop_reason`` → ``other``
    7. 記録が無い → ``unrecorded``

    Pinned by ``tests/unit/test_escalation_fallback_labels.py::test_route_rules_table``.
    """
    if not isinstance(head_row, dict):
        return ROUTE_UNRECORDED
    if head_row.get("protocol_violation") is True:
        return ROUTE_PROTOCOL_VIOLATION
    lane = head_row.get("parked_lane")
    if isinstance(lane, str) and lane in ROUTE_PARKED_LANES:
        return lane
    reason = head_row.get("stop_reason")
    if reason == "human":
        return ROUTE_HUMAN_GATE
    if isinstance(reason, str) and reason in ROUTE_STOP_REASONS:
        return ROUTE_STOP_REASONS[reason]
    if isinstance(reason, str) and reason.strip():
        return ROUTE_OTHER
    return ROUTE_UNRECORDED


def _route_for_event(
    target: dict[str, Any], authors: frozenset[str], head_row: dict[str, Any] | None
) -> str:
    """規則 1 (target の最終行が ``NEXT: human`` → ``next_human``)、それ以外は 2〜7。"""
    if _is_escalation_msg(target, authors):
        return ROUTE_NEXT_HUMAN
    return _route_from_head(head_row)


def _route_with_stall(route: str, decided: bool, head_row: dict[str, Any] | None) -> str:
    """設計 v5 §C の読み順: 規則 1 → ``stalled_after_decide`` → 規則 2〜7。

    ``route`` は :func:`_route_for_event` (規則 1〜7) の値。``decided`` は保存時の
    条件 2〜4 の結果。今の heads 行が条件 1 (:data:`STALL_STOP_REASONS`) を
    満たすときだけ ``stalled_after_decide`` にする。``go_gate_to_human`` などの
    明示的な停止理由は条件 1 を満たさないので、推定の停止より先に来る (Obj-4-1)。

    Pinned by ``tests/unit/test_escalation_fallback_labels.py::
    test_stalled_route_yields_to_later_go_gate_put``.
    """
    if route == ROUTE_NEXT_HUMAN or not decided:
        return route
    if _has_stop_evidence(head_row):
        return ROUTE_STALLED_AFTER_DECIDE
    return route


def _head_row_from_material(material: dict[str, Any] | None) -> dict[str, Any] | None:
    """今の材料を heads 行と同じ形にする (heads 表より前に PUT された材料の救済)。

    ``revision`` は ``None`` (heads 表の行ではない)。
    """
    if not isinstance(material, dict):
        return None
    head = material.get("head_msg_id")
    if not isinstance(head, str) or not head:
        return None
    snap = _snapshot_from_material(material, head)
    return {
        "head_msg_id": head,
        "stop_reason": material.get("stop_reason"),
        "parked_lane": material.get("parked_lane"),
        "protocol_violation": material.get("protocol_violation"),
        "jev_p": snap["jev_p"],
        "jev_rule": snap["jev_rule"],
        "jev_model_version": snap["jev_model_version"],
        "rules_hash": snap["rules_hash"],
        "precedents_hash": snap["precedents_hash"],
        "revision": None,
    }


async def _anchor_candidates(
    project: str, thread_id: str, material: dict[str, Any] | None
) -> dict[str, dict[str, Any]]:
    """anchor の候補 ``{head_msg_id: heads 行}`` (設計 v3 §2)。

    heads 表の行と今の材料の head。heads 表が読めなければ今の材料だけ。
    今の材料の head に heads 行があればそちらを使う (``revision`` を持つ)。
    明示的な ``NEXT: human`` の msg はここに入れない: それは検証で投稿だけを
    根拠に ``found`` になる (Obj-2-1)。
    """
    out: dict[str, dict[str, Any]] = {}
    current = _head_row_from_material(material)
    if current is not None:
        out[current["head_msg_id"]] = current
    try:
        rows = await decisions_module._get_material_store().list_heads(
            project=project, thread_id=thread_id
        )
    except Exception as e:  # noqa: BLE001 - 読めなければ今の材料だけ
        logger.warning(
            "escalation label: heads read raised",
            project=project, thread_id=thread_id, error=str(e),
        )
        rows = []
    for row in rows:
        out[str(row["head_msg_id"])] = row
    return out


def _operator_task_for(
    material: dict[str, Any] | None, lane_row: dict[str, Any] | None
) -> str | None:
    """人手タスクのカードの HUMAN-TASK の文面 (A-6)。

    mindwire が送った ``operator_task`` をそのまま返す (magickit は解釈しない)。
    このカードのものと確かめた行 (:attr:`CardLane.task_row`) が今の材料の
    head のときだけ: 別の head の材料の文面を、このカードのものとして見せない。
    """
    if not _is_operator_work_card(lane_row) or not isinstance(material, dict):
        return None
    head = material.get("head_msg_id")
    if not head or (lane_row or {}).get("head_msg_id") != head:
        return None
    task = material.get("operator_task")
    return task if isinstance(task, str) and task.strip() else None


def _snapshot_from_head_row(head_row: dict[str, Any]) -> dict[str, Any]:
    """heads 行のスナップショット (``material_head``)。過去の anchor 用 (Obj-1-4)。"""
    snap = _empty_snapshot(SNAPSHOT_HEAD)
    for key in ("rules_hash", "precedents_hash", "jev_p", "jev_rule", "jev_model_version"):
        snap[key] = head_row.get(key)
    return snap


def _resolve_snapshot(
    history_rows: list[dict[str, Any]], material: dict[str, Any] | None, target: str
) -> dict[str, Any]:
    """§3.7: 新しい行のスナップショット (S-1: 劣化しない)。

    1. 履歴に ``material_fresh`` / ``material_head`` 行があれば、最も古い
       その行から引き継ぐ。
    2. 無ければ今の material を :func:`_snapshot_from_material` で評価する
       (fresh ならそれ、そうでなければ mismatch / absent で値は NULL)。

    ``target`` は fresh の比較相手。fallback のイベントでは anchor を渡す
    (設計 v1 §2)。
    """
    for row in history_rows:  # id 昇順
        if row.get("snapshot_source") in (SNAPSHOT_FRESH, SNAPSHOT_HEAD):
            return {
                "snapshot_source": row.get("snapshot_source"),
                "rules_hash": row.get("rules_hash"),
                "rules_commit": row.get("rules_commit"),
                "precedents_hash": row.get("precedents_hash"),
                "jev_p": row.get("jev_p"),
                "jev_rule": row.get("jev_rule"),
                "jev_model_version": row.get("jev_model_version"),
            }
    return _snapshot_from_material(material, target)


# ---------------------------------------------------------------------------
# 書き込みの共通経路 (判断ページの POST とラベル画面の POST が共有する)
# ---------------------------------------------------------------------------


@dataclass
class LabelOutcome:
    """L-1 の判定に使う結果。``ok`` は「書けた」か「no-op」。"""

    ok: bool
    wrote: bool = False
    error: str | None = None
    row: dict[str, Any] | None = None


async def _fetch_thread(
    project: str, thread_id: str
) -> tuple[list[dict[str, Any]] | None, dict[str, Any]]:
    """``get_thread(mode="full")``。取れなければ ``(None, {})``。"""
    adapter = chatroom_tools._adapter()
    try:
        result = await adapter.get_thread(project=project, thread_id=thread_id, mode="full")
    except Exception as e:  # noqa: BLE001 - 取れない = unverifiable
        logger.warning(
            "escalation label: get_thread raised",
            project=project, thread_id=thread_id, error=str(e),
        )
        return None, {}
    finally:
        await adapter.close()
    if not isinstance(result, dict) or decisions_module._is_error(result):
        return None, {}
    messages = result.get("messages")
    if not isinstance(messages, list):
        return None, {}
    return messages, result.get("thread") or {}


async def _write_label(
    *,
    project: str,
    thread_id: str,
    submitted: LabelInput,
    messages: list[dict[str, Any]] | None,
    thread_meta: dict[str, Any],
    material: dict[str, Any] | None,
    target_moved: bool,
    provenance: dict[str, Any] | None = None,
) -> LabelOutcome:
    """入力を検査し、計画し、検証し、1 行書く。例外を投げない。

    イベントは ``(target, anchor)``。明示的な ``NEXT: human`` は anchor =
    target (送られた anchor は見ない)、fallback は送られた anchor で検証する。

    ``provenance`` は書いた主体と根拠の列 (``actor_*`` / ``basis_*``、設計 v2
    A-7 改)。呼び出し側 (ダッシュボード / OAuth 版の MCP) が決めて渡す。
    cause の規則 (:func:`_resolve_cause`) は route が決まってから当てる ∴
    検証の後。
    """
    if submitted.label not in WIRE_VALUES:
        return LabelOutcome(ok=False, error=ERR_INVALID_LABEL)
    if len(submitted.note) > NOTE_MAX:
        return LabelOutcome(ok=False, error=ERR_NOTE_TOO_LONG)
    if submitted.fix_ref and not FIX_REF_RE.fullmatch(submitted.fix_ref):
        return LabelOutcome(ok=False, error=ERR_FIX_REF_INVALID)
    if submitted.label == LABEL_NONE:
        return LabelOutcome(ok=True)
    # B-3 の欄は、それを保存するラベル (``cleared`` / ``none`` 以外) のときだけ
    # 検査する。``cleared`` は欄を捨てて書き、``none`` は何も書かない ∴ 残った
    # 欄で取り消し・no-op を止めない (PR #176 gate round 1)。Pinned by
    # tests/unit/test_precedents_b2.py::test_clear_and_noop_ignore_leftover_precedent_fields.
    if submitted.label != LABEL_CLEARED:
        precedent_error = _precedent_fields_error(submitted)
        if precedent_error is not None:
            return LabelOutcome(ok=False, error=precedent_error)
        existing_error = await _existing_precedent_error(submitted.existing_precedent_id)
        if existing_error is not None:
            return LabelOutcome(ok=False, error=existing_error)
    target = submitted.target
    authors = _label_authors()
    candidates = await _anchor_candidates(project, thread_id, material)
    verdict, found, anchor = _verify_label_event(
        messages, thread_meta, target, submitted.anchor or None, authors, set(candidates)
    )
    # どのイベントの履歴かは検証で正規化した anchor で決まる ∴ 検証が先。
    # 検証に落ちても、送られたままの key の履歴で no-op (§3.6) なら成功扱い
    # にする (これまでと同じ: 書かない入力は対象を問わない)。
    if verdict not in (VERIFY_FOUND, VERIFY_FOUND_FALLBACK) or found is None or not anchor:
        try:
            naive = (
                await _get_label_store().history(
                    project=project, thread_id=thread_id, target_msg_id=target,
                    anchor_msg_id=submitted.anchor or None,
                )
                if target
                else []
            )
        except Exception as e:  # noqa: BLE001
            logger.warning(
                "escalation label: history read raised",
                project=project, thread_id=thread_id, target=target, error=str(e),
            )
            return LabelOutcome(ok=False, error=ERR_STORE)
        if not _label_write_plan(_current(naive), submitted):
            return LabelOutcome(ok=True)
        logger.warning(
            "escalation label: target not writable",
            project=project, thread_id=thread_id, target=target,
            anchor=submitted.anchor, verdict=verdict,
        )
        return LabelOutcome(ok=False, error=verdict)
    try:
        store = _get_label_store()
        history = await store.history(
            project=project, thread_id=thread_id, target_msg_id=target, anchor_msg_id=anchor
        )
    except Exception as e:  # noqa: BLE001
        logger.warning(
            "escalation label: history read raised",
            project=project, thread_id=thread_id, target=target, error=str(e),
        )
        return LabelOutcome(ok=False, error=ERR_STORE)
    head_row = candidates.get(anchor)
    stall = _stalled_after_decide(messages or [], found, head_row, authors)
    route = _route_with_stall(
        _route_for_event(found, authors, head_row), stall.decided, head_row
    )
    operator_work = _card_lane(
        candidates, anchor, target, messages, authors, material
    ).operator_work
    cause, cause_error = _resolve_cause(
        submitted.label, submitted.cause, submitted.note, route, operator_work
    )
    if cause_error is not None:
        return LabelOutcome(ok=False, error=cause_error)
    if not _label_write_plan(_current(history), submitted, cause):
        return LabelOutcome(ok=True)
    fallback = verdict == VERIFY_FOUND_FALLBACK
    if fallback:
        # S-1 の引き継ぎ → 今の材料の head が anchor なら fresh → それ以外は
        # heads 表の行 (過去の anchor、Obj-1-4)。
        snapshot = _resolve_snapshot(history, material, anchor)
        if (
            snapshot["snapshot_source"] not in (SNAPSHOT_FRESH, SNAPSHOT_HEAD)
            and head_row is not None
            and head_row.get("revision") is not None
        ):
            snapshot = _snapshot_from_head_row(head_row)
    else:
        snapshot = _resolve_snapshot(history, material, target)
    anchor_idx = _index_of(messages or [], anchor)
    anchor_author = _msg_author((messages or [])[anchor_idx]) if anchor_idx is not None else ""
    cleared = submitted.label == LABEL_CLEARED
    tags = [] if cleared else list(submitted.tags)
    kind, rules = (RULES_LEGACY, None) if cleared else await _rule_catalog_for(material)
    row = {
        "project": project,
        "thread_id": thread_id,
        "target_msg_id": target,
        "escalated_by": _msg_author(found),
        "label": submitted.label,
        "reason_tags": tags,
        "note": None if cleared else submitted.note,
        "tags_mismatch": (
            False
            if cleared
            else _tags_mismatch(
                submitted.label, tags, _allowed_rule_ids(kind, rules, _current(history))
            )
        ),
        "target_moved": target_moved,
        **snapshot,
        "anchor_msg_id": anchor,
        "route_at_save": route,
        "route_detail": {
            "stop_reason": (head_row or {}).get("stop_reason"),
            "anchor_author": anchor_author or None,
            "stalled_after_decide": stall.decided,
        },
        "heads_revision": (head_row or {}).get("revision"),
        "cause": cause,
        "fix_ref": None if cleared else (submitted.fix_ref or None),
        "propose_precedent": False if cleared else submitted.propose_precedent,
        "precedent_principle": None if cleared else (submitted.precedent_principle or None),
        "existing_precedent_id": (
            None if cleared else (submitted.existing_precedent_id or None)
        ),
        **(provenance or {}),
    }
    try:
        stored = await store.append(row)
    except Exception as e:  # noqa: BLE001
        logger.warning(
            "escalation label: append raised",
            project=project, thread_id=thread_id, target=target, error=str(e),
        )
        return LabelOutcome(ok=False, error=ERR_STORE)
    return LabelOutcome(ok=True, wrote=True, row=stored)


# ---------------------------------------------------------------------------
# 書いた主体 (設計 v2 A-7 改、msg-2314)
# ---------------------------------------------------------------------------

#: ``actor_via`` の値。
ACTOR_VIA_DASHBOARD = "dashboard_tailnet"
ACTOR_VIA_MCP_OAUTH = "mcp_oauth"


def dashboard_provenance(request: Request) -> dict[str, Any]:
    """ダッシュボードから書いた行の主体列。

    ``actor_email`` は tailscale のログイン名 (proxy が付けたヘッダ)。無ければ
    NULL のまま保存する: ダッシュボードの書き込みはこれまでどおり受ける
    (この欄は記録で、扉ではない)。
    """
    return {
        "actor_via": ACTOR_VIA_DASHBOARD,
        "actor_email": identity.tailnet_login(request),
    }


# ---------------------------------------------------------------------------
# OAuth 版の MCP から書く入口 (設計 v1 A-7 + v2 A-7 改 / B-3 改、msg-2314)
# ---------------------------------------------------------------------------

#: 根拠の引用の長さ (字数、NFC と空白の正規化の後)。
BASIS_QUOTE_MAX = 200

#: OAuth 書き込みが拒否されたときの ``error_type``。
ERR_ACTOR_UNVERIFIED = "actor_unverified"
ERR_BASIS_MISSING = "basis_missing"
ERR_BASIS_REJECTED = "basis_rejected"
ERR_BASIS_UNVERIFIABLE = "basis_unverifiable"
ERR_BASIS_QUOTE_MISMATCH = "basis_quote_mismatch"

_WS_RE = re.compile(r"\s+")


def _normalize_quote(text: str) -> str:
    """引用の照合用の正規化: NFC、空白の連なりを 1 つに、前後を除く。"""
    return _WS_RE.sub(" ", unicodedata.normalize("NFC", text)).strip()


def oauth_actor(claims: dict[str, Any] | None, client_id: str | None) -> dict[str, Any] | None:
    """検証済みの OAuth token から主体列を作る。``sub`` が無ければ ``None``。

    ``None`` は書き込みの拒否 (``actor_unverified``) に使う。固定の名前
    (``oauth-connector`` など) で埋めない: 複数の主体を区別できなくなる
    (Obj-1-4)。
    Pinned by ``tests/unit/test_human_work_labels.py::test_oauth_write_refused_without_sub``.
    """
    claims = claims or {}
    sub = claims.get("sub")
    if not isinstance(sub, str) or not sub.strip():
        return None
    email = claims.get("email")
    return {
        "actor_via": ACTOR_VIA_MCP_OAUTH,
        "actor_sub": sub.strip(),
        "actor_email": email if isinstance(email, str) and email else None,
        "actor_client_id": client_id or None,
    }


async def verify_basis(
    basis_project: str, basis_thread_id: str, basis_msg_id: str, basis_quote: str
) -> str | None:
    """裁定 5 の根拠を機械で確かめる範囲 (設計 v2 B-3 改)。``None`` = 通った。

    - 4 つとも必須、引用は正規化後に 1〜:data:`BASIS_QUOTE_MAX` 字 → ``basis_missing``
    - そのスレッドを読めない、または msg が取得範囲の外かもしれない →
      ``basis_unverifiable`` (確かめられないので拒否、fail-closed)
    - そのスレッドに msg が無い → ``basis_rejected``
    - 引用が msg の本文に部分文字列として無い → ``basis_quote_mismatch``

    本文は引用の照合にだけ使う。中身を解釈しない。引用が Takahito の言葉
    かどうかは機械では確かめず、書いた主体の申告として ``basis_declared``
    と一緒に残す。
    Pinned by ``tests/unit/test_human_work_labels.py::test_oauth_basis_refusals``.
    """
    quote_n = _normalize_quote(basis_quote or "")
    if (
        not basis_project.strip()
        or not basis_thread_id.strip()
        or not basis_msg_id.strip()
        or not quote_n
        or len(quote_n) > BASIS_QUOTE_MAX
    ):
        return ERR_BASIS_MISSING
    messages, meta = await _fetch_thread(basis_project, basis_thread_id)
    if messages is None:
        return ERR_BASIS_UNVERIFIABLE
    idx = _index_of(messages, basis_msg_id)
    if idx is None:
        msg_count = meta.get("msg_count")
        truncated = (
            isinstance(msg_count, int)
            and not isinstance(msg_count, bool)
            and msg_count > len(messages)
        )
        return ERR_BASIS_UNVERIFIABLE if truncated else ERR_BASIS_REJECTED
    content = str(messages[idx].get("content") or "")
    if quote_n not in _normalize_quote(content):
        return ERR_BASIS_QUOTE_MISMATCH
    return None


async def oauth_label_write(
    *,
    actor: dict[str, Any] | None,
    project: str,
    thread_id: str,
    target_msg_id: str,
    label: str,
    anchor_msg_id: str = "",
    cause: str = "",
    note: str = "",
    tags: list[str] | None = None,
    basis_project: str = "",
    basis_thread_id: str = "",
    basis_msg_id: str = "",
    basis_quote: str = "",
    fix_ref: str = "",
) -> dict[str, Any]:
    """``escalation_label_write`` の本体。検査は web と同じ :func:`_write_label`。

    順序: 主体 → 根拠 → ラベル。どこで落ちても何も書かない。
    """
    if actor is None:
        return {
            "ok": False,
            "error_type": ERR_ACTOR_UNVERIFIED,
            "message": "OAuth の主体 (sub) を確認できないため、書き込みを拒否しました。",
        }
    basis_error = await verify_basis(basis_project, basis_thread_id, basis_msg_id, basis_quote)
    if basis_error is not None:
        return {
            "ok": False,
            "error_type": basis_error,
            "message": "根拠の msg と引用を確認できないため、書き込みを拒否しました。",
        }
    submitted = LabelInput(
        label=label,
        tags=[t for t in (tags or []) if t],
        note=note or "",
        target=target_msg_id,
        anchor=anchor_msg_id or "",
        cause=cause or "",
        fix_ref=(fix_ref or "").strip(),
    )
    messages, thread_meta = await _fetch_thread(project, thread_id)
    material, _ok = await decisions_module._load_material(project, thread_id)
    outcome = await _write_label(
        project=project,
        thread_id=thread_id,
        submitted=submitted,
        messages=messages,
        thread_meta=thread_meta,
        material=material,
        target_moved=False,
        provenance={
            **actor,
            "basis_project": basis_project,
            "basis_thread_id": basis_thread_id,
            "basis_msg_id": basis_msg_id,
            "basis_quote": _normalize_quote(basis_quote),
            "basis_declared": True,
        },
    )
    if not outcome.ok:
        return {
            "ok": False,
            "error_type": outcome.error,
            "message": ERROR_MESSAGES.get(outcome.error or "", ERROR_UNKNOWN_MESSAGE),
        }
    return {"ok": True, "wrote": outcome.wrote, "row": outcome.row}


# ---------------------------------------------------------------------------
# 判断ページの POST から呼ぶ入口 (chatroom_writes 用)
# ---------------------------------------------------------------------------


@dataclass
class PreparedLabel:
    """回答を書く前に取り直した状態。``None`` でなければ回答成功後に書く。"""

    project: str
    thread_id: str
    submitted: LabelInput
    messages: list[dict[str, Any]] | None
    thread_meta: dict[str, Any]
    material: dict[str, Any] | None
    target_moved: bool
    provenance: dict[str, Any] | None = None


def _submitted_event_key(
    submitted: LabelInput, messages: list[dict[str, Any]], authors: frozenset[str]
) -> tuple[str, str]:
    """送られた ``(target, anchor)`` を検証と同じ規則で正規化した key。

    明示的な ``NEXT: human`` の target では anchor = target (送られた anchor は
    見ない、:func:`_verify_label_event` と同じ)。それ以外は送られた anchor。
    """
    target = submitted.target
    idx = _index_of(messages, target)
    if idx is not None and _is_escalation_msg(messages[idx], authors):
        return target, target
    return target, submitted.anchor


def _event_moved(
    server: LabelEvent | None,
    submitted: LabelInput,
    messages: list[dict[str, Any]],
    authors: frozenset[str],
) -> bool:
    """今のイベントが送られたイベントと違うか (PR #159 gate round 1 Obj-1)。

    イベントは ``(target, anchor)`` ∴ target だけでなく正規化した anchor も
    比べる。同じ target で anchor だけ進んだときも ``True``
    (tests/unit/test_escalation_fallback_labels.py::test_target_moved_when_only_the_anchor_advanced、
    明示的な NEXT: human の正規化は ::test_explicit_event_anchor_is_normalized_before_movement_check)。
    """
    if server is None:
        return True
    return (server.target_msg_id, server.anchor_msg_id) != _submitted_event_key(
        submitted, messages, authors
    )


async def prepare_decision_label(
    project: str,
    thread_id: str,
    submitted: LabelInput | None,
    provenance: dict[str, Any] | None = None,
) -> PreparedLabel | None:
    """回答 POST の**前**に thread と material を取り直す (msg-1407 §3.2'')。

    ``none`` (未ラベル) なら何も取らずに ``None``。取り直した thread で
    サーバ側の対象を求め直し、``_esc_target`` と違えば ``target_moved``。
    付け先は ``_esc_target`` のまま (msg-1448)。
    """
    if submitted is None or submitted.label == LABEL_NONE:
        return None
    messages: list[dict[str, Any]] | None = None
    thread_meta: dict[str, Any] = {}
    material: dict[str, Any] | None = None
    target_moved = False
    try:
        messages, thread_meta = await _fetch_thread(project, thread_id)
        material, _ok = await decisions_module._load_material(project, thread_id)
        if messages is not None:
            server = _resolve_label_event(
                messages, thread_meta, material, _label_authors()
            )
            target_moved = _event_moved(server, submitted, messages, _label_authors())
    except Exception as e:  # noqa: BLE001 - 回答を止めない。書き込み時に unverifiable
        logger.warning(
            "escalation label: prepare raised",
            project=project, thread_id=thread_id, error=str(e),
        )
        messages = None
    return PreparedLabel(
        project=project,
        thread_id=thread_id,
        submitted=submitted,
        messages=messages,
        thread_meta=thread_meta,
        material=material,
        target_moved=target_moved,
        provenance=provenance,
    )


async def commit_decision_label(prepared: PreparedLabel | None) -> LabelOutcome:
    """回答成功**後**にラベルを書く。例外を投げない (回答の流れを止めない)。"""
    if prepared is None:
        return LabelOutcome(ok=True)
    try:
        return await _write_label(
            project=prepared.project,
            thread_id=prepared.thread_id,
            submitted=prepared.submitted,
            messages=prepared.messages,
            thread_meta=prepared.thread_meta,
            material=prepared.material,
            target_moved=prepared.target_moved,
            provenance=prepared.provenance,
        )
    except Exception as e:  # noqa: BLE001 - 回答は成立済み。ラベルだけ失敗扱い
        logger.warning(
            "escalation label: commit raised",
            project=prepared.project, thread_id=prepared.thread_id, error=str(e),
        )
        return LabelOutcome(ok=False, error=ERR_STORE)


def label_page_url(
    project: str,
    thread_id: str,
    target: str | None = None,
    *,
    error: str | None = None,
    submitted: LabelInput | None = None,
    hint: str | None = None,
    anchor: str | None = None,
) -> str:
    """ラベル画面の URL。書けなかったときは ``error`` と入力を query で戻す。

    ``hint`` は判断ページの投稿が成功していて、着地先で 1 行知らせるときの
    固定の識別値 (``decisions.STOP_DONE_OPEN_HINT_VALUE``)。渡されたときだけ付ける。
    """
    base = (
        f"/dashboard/decisions/{quote(project, safe='')}"
        f"/{quote(thread_id, safe='')}/label"
    )
    params: list[tuple[str, str]] = []
    if target:
        params.append(("msg", target))
    if anchor and anchor != target:
        params.append(("anchor", anchor))
    if error:
        params.append(("error", error))
    if submitted is not None:
        if submitted.anchor and not anchor and submitted.anchor != target:
            params.append(("anchor", submitted.anchor))
        params.append(("label", submitted.label))
        params.extend(("tags", t) for t in submitted.tags)
        if submitted.note:
            params.append(("note", submitted.note))
        if submitted.cause:
            params.append(("cause", submitted.cause))
    if hint:
        params.append((decisions_module.POSTED_HINT_PARAM, hint))
    return f"{base}?{urlencode(params)}" if params else base


# ---------------------------------------------------------------------------
# 入力欄の描画 context (判断ページとラベル画面が共有する)
# ---------------------------------------------------------------------------


def _field_context(
    *,
    target_msg_id: str,
    escalated_by: str,
    current: dict[str, Any] | None,
    submitted: LabelInput | None,
    rule_kind: str = RULES_LEGACY,
    rules: list[dict[str, str]] | None = None,
    anchor_msg_id: str | None = None,
    fallback: bool = False,
    route: str = ROUTE_NEXT_HUMAN,
    operator_work: bool = False,
    operator_task: str | None = None,
    rules_version: dict[str, str | None] | None = None,
) -> dict[str, Any]:
    """``partials/escalation_label_fields.html`` に渡す dict。

    ``operator_work`` (人手タスクのカード、:func:`_is_operator_work_card`)
    のときはラベルの表示を :data:`LABEL_DISPLAY_OPERATOR_WORK` にし、
    ``operator_task`` (HUMAN-TASK の文面、A-6) を出す。cause の欄はどの
    カードにも出し、:func:`_cause_required` のカードでは必須と書く
    (設計 v1 A-2/A-3)。

    ``anchor_msg_id`` は hidden ``_esc_anchor`` で送る (設計 v2 §2)。
    ``fallback`` のときは「NEXT: human で上げた msg ではない」注記を出す。

    初期選択: 送り直し (``submitted``) があればそれ。無ければ current の値
    (無ければ ``none``)。``cleared`` は current があるときだけ描画する。

    当たる条の欄は ``rule_kind`` / ``rules`` (:func:`_rule_catalog_for`) から
    描く。選ばれているタグのうち表示中の欄に無い条のタグは、チェック済みの
    まま添え書き付きで足す (保存し直したときに黙って消さない)。
    """
    if submitted is not None:
        selected = submitted.label if submitted.label in WIRE_VALUES else LABEL_NONE
        tags = list(submitted.tags)
        note = submitted.note
        cause = submitted.cause
        fix_ref = submitted.fix_ref
        propose = submitted.propose_precedent
        principle = submitted.precedent_principle
        existing_id = submitted.existing_precedent_id
    elif current is not None:
        selected = str(current.get("label") or LABEL_NONE)
        tags = list(current.get("reason_tags") or [])
        note = str(current.get("note") or "")
        cause = str(current.get("cause") or "")
        fix_ref = str(current.get("fix_ref") or "")
        propose = bool(current.get("propose_precedent"))
        principle = str(current.get("precedent_principle") or "")
        existing_id = str(current.get("existing_precedent_id") or "")
    else:
        selected, tags, note, cause, fix_ref = LABEL_NONE, [], "", "", ""
        propose, principle, existing_id = False, "", ""
    display = LABEL_DISPLAY_OPERATOR_WORK if operator_work else LABEL_DISPLAY
    required = _cause_required(route, operator_work)
    show_cleared = current is not None
    if selected == LABEL_CLEARED and not show_cleared:
        selected = LABEL_NONE
    choices = _rule_choices(rule_kind, rules)
    shown = {v for v, _, _ in choices}
    for tag in tags:
        if tag not in shown and decisions_module.RULE_ID_RE.fullmatch(tag):
            choices.append(
                (tag, f"第 {_rule_number(tag)} 条{ORPHAN_TAG_SUFFIX[rule_kind]}", "")
            )
            shown.add(tag)
    return {
        "target_msg_id": target_msg_id,
        "anchor_msg_id": anchor_msg_id or target_msg_id,
        "fallback_notice": FALLBACK_NOTICE if fallback else None,
        "escalated_by": escalated_by,
        "none_value": LABEL_NONE,
        "none_text": LABEL_NONE_KEEP_DISPLAY if show_cleared else LABEL_DISPLAY[LABEL_NONE],
        "cleared_value": LABEL_CLEARED,
        "labels": [(v, display[v]) for v in LABEL_VALUES],
        "display": display,
        "operator_work": operator_work,
        "operator_task": operator_task or None,
        "causes": list(CAUSES),
        "selected_cause": cause if cause in CAUSE_VALUES else "",
        "cause_required": required,
        "cause_heading": (
            f"不要だった理由（「{display[LABEL_SHOULD_NOT_ASK]}」"
            f"「{display[LABEL_BORDERLINE]}」のとき必須）"
            if required
            else "不要だった理由（任意）"
        ),
        "show_cleared": show_cleared,
        "selected_label": selected,
        "tags_should_not_ask": list(TAGS_SHOULD_NOT_ASK),
        "tags_should_ask": choices,
        "rules_notice": LEGACY_RULES_NOTICE if rule_kind == RULES_LEGACY else None,
        # 版表記は条文一覧 (catalog) を出しているときだけ。legacy の欄に版を
        # 添えると、その版の条文を出しているように読める。
        "rules_version": rules_version if rule_kind == RULES_CATALOG else None,
        "selected_tags": tags,
        "note": note,
        "note_max": NOTE_MAX,
        "fix_ref": fix_ref,
        "propose_precedent": propose,
        "precedent_principle": principle,
        "precedent_principle_max": PRECEDENT_PRINCIPLE_MAX,
        "existing_precedent_id": existing_id,
        "current": current,
    }


async def build_judgement_label_fields(
    *,
    project: str,
    thread_id: str,
    messages: list[dict[str, Any]],
    thread_meta: dict[str, Any],
    material: dict[str, Any] | None,
    submitted: LabelInput | None,
) -> dict[str, Any] | None:
    """判断ページ (judgement) のラベル欄。イベントが ``None`` なら欄を出さない。

    fallback のイベント (設計 v3 §2) にも欄を出す。
    """
    event = _resolve_label_event(messages, thread_meta, material, _label_authors())
    if event is None:
        return None
    target = event.target
    target_id = event.target_msg_id
    current = None
    try:
        history = await _get_label_store().history(
            project=project, thread_id=thread_id, target_msg_id=target_id,
            anchor_msg_id=event.anchor_msg_id,
        )
        current = _current(history)
    except Exception as e:  # noqa: BLE001 - 読めなくても回答フォームは出す
        logger.warning(
            "escalation label: current read raised on render",
            project=project, thread_id=thread_id, error=str(e),
        )
    # D-31 の再描画で、送信から再描画までに対象が別の msg に移っていたら、
    # 古い対象に向けて書いた入力を新しい対象へ持ち込まない (PR #114 gate
    # finding 2)。新しい対象は current (無ければ none) から描く。
    if submitted is not None and submitted.target != target_id:
        submitted = None
    rule_kind, rules = await _rule_catalog_for(material)
    authors = _label_authors()
    head_row = _head_row_from_material(material) if event.fallback else None
    stall = (
        _stalled_after_decide(messages, target, head_row, authors)
        if event.fallback
        else StalledAfterDecide(decided=False, stalled=False)
    )
    route = _route_with_stall(
        _route_for_event(target, authors, head_row), stall.decided, head_row
    )
    lane = _card_lane({}, None, target_id, messages, authors, material)
    fields = _field_context(
        target_msg_id=target_id,
        escalated_by=_msg_author(target),
        current=current,
        submitted=submitted,
        rule_kind=rule_kind,
        rules=rules,
        anchor_msg_id=event.anchor_msg_id,
        fallback=event.fallback,
        route=route,
        operator_work=lane.operator_work,
        operator_task=_operator_task_for(material, lane.task_row),
        rules_version=_rules_version_for(material),
    )
    fields.update(_stall_display(stall, target, material))
    return fields


def _stall_display(
    stall: StalledAfterDecide, target: dict[str, Any], material: dict[str, Any] | None
) -> dict[str, Any]:
    """判断カードの表示 (設計 v4 §B、v5 §C の 3 つの場合)。

    - ``stall_state == "stalled"``: 停止カード。選択肢の radio は出さず、
      返信欄の宛先に ``stall_next_to`` を入れる (``web/decisions.py``)。
    - ``stall_state == "decided"``: 停止の根拠が無い。「直近の決定：msg-X」
      だけを出し、カードは変えない (Obj-5-2: 同じ問いへの回答とは断定しない)。
    - ``stall_state is None``: 今と同じカード。
    - ``go_gate``: 材料の ``stop_reason == "go_gate_to_human"`` (§B の印)。

    Pinned by ``tests/unit/test_escalation_fallback_labels.py::
    test_stalled_card_hides_choices_and_prefills_next`` and ``::
    test_decided_without_stop_record_only_notes_latest_decide``.
    """
    state = "stalled" if stall.stalled else ("decided" if stall.decided else None)
    return {
        "stall_state": state,
        "stall_decide_msg_id": stall.decide_msg_id or None,
        "stall_next_to": stall.next_to or None,
        "stall_last_next": (
            _final_line(str(target.get("content") or "")).strip() if state else None
        ),
        "stall_since": (str(target.get("created_at") or "") or None) if state else None,
        "go_gate": isinstance(material, dict)
        and material.get("stop_reason") == "go_gate_to_human",
    }


# ---------------------------------------------------------------------------
# §3.4 単独のラベル画面
# ---------------------------------------------------------------------------


async def _render_label_page(
    request: Request,
    *,
    project: str,
    thread_id: str,
    msg: str | None,
    error: str | None,
    submitted: LabelInput | None,
    status_code: int,
    saved: bool = False,
    anchor: str | None = None,
) -> Response:
    thread_ui_url = decisions_module._thread_page_url(project, thread_id)
    decision_url = (
        f"/dashboard/decisions/{quote(project, safe='')}/{quote(thread_id, safe='')}"
    )
    ctx: dict[str, Any] = {
        "project": project,
        "thread_id": thread_id,
        "thread_ui_url": thread_ui_url,
        "decision_url": decision_url,
        # 知らないコードは素通しで表示しない (PR #114 gate advisory): query は
        # 誰でも書けるので、任意の文言を「保存できませんでした」バナーに出せる
        # 形にしない。既知のコードだけ文言に引き、それ以外は固定文言。
        "error_message": (
            ERROR_MESSAGES.get(error, ERROR_UNKNOWN_MESSAGE) if error else None
        ),
        "saved": saved,
        # 判断ページから STOP: done で送った直後の 1 行 (decisions.stop_done_hint)。
        "stop_done_hint": decisions_module.stop_done_hint(request),
        "verdict": None,
        "target_msg_id": None,
        "history": [],
        "fields": None,
        "display": LABEL_DISPLAY,
        "post_url": label_page_url(project, thread_id),
        "fetch_failed": False,
        # fallback の target に対応する anchor が複数あるとき、選ぶリンク
        # (設計 v2 §2: anchor ごとに 1 行)。
        "anchor_choices": [],
    }
    messages, thread_meta = await _fetch_thread(project, thread_id)
    if messages is None:
        ctx["fetch_failed"] = True
        ctx["verdict"] = VERIFY_UNVERIFIABLE
        return templates.TemplateResponse(
            request, "escalation_label.html", ctx,
            status_code=503 if status_code == 200 else status_code,
            headers={"Cache-Control": _NO_STORE},
        )
    authors = _label_authors()
    store = _get_label_store()
    target = msg or ""
    anchor = anchor or ""
    material, _ok = await decisions_module._load_material(project, thread_id)
    candidates = await _anchor_candidates(project, thread_id, material)
    try:
        if not target:
            # msg を省略したとき: 最新のラベル済みイベント、無ければ今のイベント
            # (resolver)。msg-1393 §3.4 は「material の head」だったが、
            # head は大半が relay の停止 msg (msg-1444 P-L2) ∴ 対象の決め方を
            # 1 つにまとめた resolver を使う (msg-1445 §3.2''' 4)。
            latest = await store.latest_target(project=project, thread_id=thread_id)
            if latest is not None:
                target, anchor = latest
        if not target:
            event = _resolve_label_event(messages, thread_meta, material, authors)
            if event is not None:
                target, anchor = event.target_msg_id, event.anchor_msg_id
        if target and not anchor:
            # fallback の target に anchor が付いていない: 対応する候補が 1 つ
            # ならそれ、複数なら選ばせる。
            x = next(
                (mm for mm in messages if str(mm.get("msg_id") or "") == target), None
            )
            if x is not None and not _is_escalation_msg(x, authors):
                matches = [
                    h for h in candidates
                    if _target_for_anchor(messages, h, authors) is x
                ]
                if len(matches) == 1:
                    anchor = matches[0]
                elif len(matches) > 1:
                    ctx["anchor_choices"] = [
                        (h, label_page_url(project, thread_id, target, anchor=h))
                        for h in matches
                    ]
        # 検証で正規化してから履歴を引く (PR #159 gate round 1 Obj-2): 明示的な
        # NEXT: human では送られた anchor ではなく target 自身のイベントを書くので、
        # 履歴と欄も同じ正規化した anchor で引く (tests/unit/
        # test_escalation_fallback_labels.py::test_label_page_normalizes_explicit_anchor_before_history)。
        verdict, found, norm_anchor = (
            _verify_label_event(
                messages, thread_meta, target, anchor or None, authors, set(candidates)
            )
            if target
            else (VERIFY_REJECTED, None, None)
        )
        if norm_anchor:
            anchor = norm_anchor
        history = (
            await store.history(
                project=project, thread_id=thread_id, target_msg_id=target,
                anchor_msg_id=anchor or None,
            )
            if target
            else []
        )
    except Exception as e:  # noqa: BLE001
        logger.warning(
            "escalation label page: store raised",
            project=project, thread_id=thread_id, error=str(e),
        )
        ctx["error_message"] = ERROR_MESSAGES[ERR_STORE]
        return templates.TemplateResponse(
            request, "escalation_label.html", ctx,
            status_code=503 if status_code == 200 else status_code,
            headers={"Cache-Control": _NO_STORE},
        )
    ctx["target_msg_id"] = target or None
    ctx["history"] = list(reversed(history))
    ctx["verdict"] = verdict
    if ctx["anchor_choices"]:
        ctx["verdict"] = VERIFY_REJECTED
    elif verdict in (VERIFY_FOUND, VERIFY_FOUND_FALLBACK) and found is not None:
        rule_kind, rules = await _rule_catalog_for(material)
        page_head_row = candidates.get(norm_anchor or "")
        page_stall = (
            _stalled_after_decide(messages or [], found, page_head_row, authors)
            if verdict == VERIFY_FOUND_FALLBACK
            else StalledAfterDecide(decided=False, stalled=False)
        )
        route = _route_with_stall(
            _route_for_event(found, authors, page_head_row), page_stall.decided, page_head_row
        )
        lane = _card_lane(candidates, norm_anchor, target, messages, authors, material)
        ctx["fields"] = _field_context(
            target_msg_id=target,
            escalated_by=_msg_author(found),
            current=_current(history),
            submitted=submitted,
            rule_kind=rule_kind,
            rules=rules,
            anchor_msg_id=norm_anchor,
            fallback=verdict == VERIFY_FOUND_FALLBACK,
            route=route,
            operator_work=lane.operator_work,
            operator_task=_operator_task_for(material, lane.task_row),
            rules_version=_rules_version_for(material),
        )
    return templates.TemplateResponse(
        request, "escalation_label.html", ctx,
        status_code=status_code,
        headers={"Cache-Control": _NO_STORE},
    )


@router.get(
    "/dashboard/decisions/{project}/{thread_id}/label", response_class=HTMLResponse
)
async def label_page(
    request: Request,
    project: str,
    thread_id: str,
    msg: str | None = None,
    error: str | None = None,
    label: str | None = None,
    tags: Annotated[list[str] | None, Query()] = None,
    note: str | None = None,
    saved: str | None = None,
    anchor: str | None = None,
    cause: str | None = None,
) -> Response:
    """ラベル画面 (GET)。判断ページから書けずに来たときは ``error`` と入力を戻す。"""
    submitted = (
        LabelInput(
            label=label, tags=list(tags or []), note=note or "", target=msg or "",
            anchor=anchor or "", cause=cause or "",
        )
        if label is not None
        else None
    )
    return await _render_label_page(
        request,
        project=project,
        thread_id=thread_id,
        msg=msg,
        error=error,
        submitted=submitted,
        status_code=200,
        saved=saved == "1",
        anchor=anchor,
    )


@router.post(
    "/dashboard/decisions/{project}/{thread_id}/label", response_class=HTMLResponse
)
async def label_page_post(
    request: Request,
    project: str,
    thread_id: str,
    esc_label: Annotated[str, Form(alias="_esc_label")] = LABEL_NONE,
    esc_tags: Annotated[list[str] | None, Form(alias="_esc_tags")] = None,
    esc_note: Annotated[str | None, Form(alias="_esc_note")] = None,
    esc_target: Annotated[str | None, Form(alias="_esc_target")] = None,
    esc_anchor: Annotated[str | None, Form(alias="_esc_anchor")] = None,
    esc_cause: Annotated[str | None, Form(alias="_esc_cause")] = None,
    esc_fix_ref: Annotated[str | None, Form(alias="_esc_fix_ref")] = None,
    esc_propose_precedent: Annotated[str | None, Form(alias="_esc_propose_precedent")] = None,
    esc_precedent_principle: Annotated[
        str | None, Form(alias="_esc_precedent_principle")
    ] = None,
    esc_existing_precedent_id: Annotated[
        str | None, Form(alias="_esc_existing_precedent_id")
    ] = None,
) -> Response:
    """ラベル画面 (POST)。書けた / no-op なら自画面へ 303、書けなければ 400 で再描画。"""
    submitted = LabelInput(
        label=esc_label,
        tags=[t for t in (esc_tags or []) if t],
        note=esc_note or "",
        target=esc_target or "",
        anchor=esc_anchor or "",
        cause=esc_cause or "",
        fix_ref=(esc_fix_ref or "").strip(),
        propose_precedent=bool((esc_propose_precedent or "").strip()),
        precedent_principle=(esc_precedent_principle or "").strip(),
        existing_precedent_id=(esc_existing_precedent_id or "").strip(),
    )
    messages, thread_meta = await _fetch_thread(project, thread_id)
    material, _ok = await decisions_module._load_material(project, thread_id)
    outcome = await _write_label(
        project=project,
        thread_id=thread_id,
        submitted=submitted,
        messages=messages,
        thread_meta=thread_meta,
        material=material,
        target_moved=False,
        provenance=dashboard_provenance(request),
    )
    if outcome.ok:
        location = label_page_url(
            project, thread_id, submitted.target, anchor=submitted.anchor or None
        )
        location += ("&" if "?" in location else "?") + "saved=1"
        return Response(
            status_code=303,
            headers={"Location": location, "Cache-Control": "no-store"},
        )
    return await _render_label_page(
        request,
        project=project,
        thread_id=thread_id,
        msg=submitted.target or None,
        error=outcome.error,
        submitted=submitted,
        status_code=400,
        anchor=submitted.anchor or None,
    )


# ---------------------------------------------------------------------------
# §4 R5 読み出し
# ---------------------------------------------------------------------------


def _snapshot_status(row: dict[str, Any]) -> str:
    """3 区分 (設計 v2 §4): Jev 判定あり / スナップショットはあるが Jev 無し / 取れない。"""
    if row.get("jev_p") is not None:
        return SNAPSHOT_STATUS_JEV
    if row.get("snapshot_source") in (SNAPSHOT_FRESH, SNAPSHOT_HEAD):
        return SNAPSHOT_STATUS_NO_JEV
    return SNAPSHOT_STATUS_UNAVAILABLE


def _with_current_route(
    rows: list[dict[str, Any]], heads: dict[tuple[str, str, str], dict[str, Any]]
) -> list[dict[str, Any]]:
    """各行に読み出し時の ``route`` を付ける (設計 v3 Obj-2-2)。

    - ``route_at_save`` が NULL (この列より前の行) → ``next_human``
      (それまでの述語では ``NEXT: human`` の msg にしか書けなかった)。
    - ``route_at_save == next_human`` → 規則 1 は target の本文だけで決まる
      ので変わらない。
    - それ以外 → anchor の heads 行の今の値から規則 2〜7。保存時の
      ``route_detail.stalled_after_decide`` が真で、今の heads 行が停止の根拠を
      持てば ``stalled_after_decide`` (:func:`_route_with_stall`)。heads 行が
      無ければ保存時の値のまま。
    - ``route_revised``: 今の ``route`` と ``route_at_save`` が違う。

    Pinned by ``tests/unit/test_escalation_fallback_labels.py::
    test_route_follows_later_put_of_same_head``.
    """
    out = []
    for row in rows:
        r = dict(row)
        anchor = r.get("anchor_msg_id") or r.get("target_msg_id")
        saved = r.get("route_at_save") or ROUTE_NEXT_HUMAN
        head_row = heads.get(
            (str(r.get("project")), str(r.get("thread_id")), str(anchor))
        )
        detail = r.get("route_detail")
        decided = isinstance(detail, dict) and detail.get("stalled_after_decide") is True
        if saved == ROUTE_NEXT_HUMAN or head_row is None:
            route = saved
        else:
            route = _route_with_stall(_route_from_head(head_row), decided, head_row)
        r["anchor_msg_id"] = anchor
        r["route_at_save"] = saved
        r["route"] = route
        r["route_revised"] = route != saved
        r["heads_row_revision"] = head_row.get("revision") if head_row else None
        r["snapshot_status"] = _snapshot_status(r)
        r["jev_comparable"] = r["snapshot_status"] == SNAPSHOT_STATUS_JEV
        out.append(r)
    return out


async def _heads_index(project: str | None) -> dict[tuple[str, str, str], dict[str, Any]]:
    """集計用の heads 行の索引。読めなければ空 (保存時の route で数える)。"""
    try:
        rows = await decisions_module._get_material_store().list_all_heads(
            project=project or None
        )
    except Exception as e:  # noqa: BLE001
        logger.warning("escalation label: heads read raised on export", error=str(e))
        return {}
    return {(r["project"], r["thread_id"], r["head_msg_id"]): r for r in rows}


def _summarize(rows: list[dict[str, Any]]) -> dict[str, Any]:
    """current 行の集計。``rows`` は :func:`_with_current_route` を通したもの。

    - ``by_label``: ``cleared`` を含む current のラベル別件数。
    - ``by_tag`` / ``by_escalated_by`` / ``by_rules_hash``: ``cleared`` を除く
      (取り消された件はラベルを持たない)。``rules_hash`` が NULL の行は
      ``"null"`` に数える (当時のルール版が不明)。
    - ``tags_mismatch`` / ``target_moved``: 別枠の件数 (主軸からは除かない —
      除外するかは読む側が選ぶ)。
    - 経路 (T-fallback-cards-get-label-form-and-route、``cleared`` を除く):
      ``by_route`` / ``by_route_label`` (route → label) /
      ``by_route_anchor_author`` (route → anchor の author) / ``route_revised``。
      ``human_gate`` は guard (i)・R6・relay の bad wake など ``stop_reason=human``
      で届く経路をまとめた値で、ここでは分けられない (module docstring)。
    - Jev (``cleared`` を除く): ``jev_comparable`` / ``jev_absent`` /
      ``snapshot_unavailable``。**Jev の精度評価には ``jev_comparable`` の
      行だけを使う。**
    """
    def bump(d: dict[str, int], key: str) -> None:
        d[key] = d.get(key, 0) + 1

    by_label: dict[str, int] = {}
    by_tag: dict[str, int] = {}
    by_escalated_by: dict[str, int] = {}
    by_rules_hash: dict[str, int] = {}
    by_route: dict[str, int] = {}
    by_route_label: dict[str, dict[str, int]] = {}
    by_route_anchor_author: dict[str, dict[str, int]] = {}
    snapshot_counts = {
        SNAPSHOT_STATUS_JEV: 0,
        SNAPSHOT_STATUS_NO_JEV: 0,
        SNAPSHOT_STATUS_UNAVAILABLE: 0,
    }
    tags_mismatch = 0
    target_moved = 0
    route_revised = 0
    for row in rows:
        label = str(row.get("label"))
        bump(by_label, label)
        if label == LABEL_CLEARED:
            continue
        for tag in row.get("reason_tags") or []:
            bump(by_tag, str(tag))
        bump(by_escalated_by, str(row.get("escalated_by") or "null"))
        bump(by_rules_hash, str(row.get("rules_hash") or "null"))
        tags_mismatch += int(bool(row.get("tags_mismatch")))
        target_moved += int(bool(row.get("target_moved")))
        route = str(row.get("route") or ROUTE_NEXT_HUMAN)
        bump(by_route, route)
        bump(by_route_label.setdefault(route, {}), label)
        detail = row.get("route_detail") or {}
        author = detail.get("anchor_author") if isinstance(detail, dict) else None
        bump(by_route_anchor_author.setdefault(route, {}), str(author or "null"))
        route_revised += int(bool(row.get("route_revised")))
        status = row.get("snapshot_status") or _snapshot_status(row)
        snapshot_counts[status] = snapshot_counts.get(status, 0) + 1
    return {
        "total": len(rows),
        "by_label": by_label,
        "by_tag": by_tag,
        "by_escalated_by": by_escalated_by,
        "by_rules_hash": by_rules_hash,
        "tags_mismatch": tags_mismatch,
        "target_moved": target_moved,
        "by_route": by_route,
        "by_route_label": by_route_label,
        "by_route_anchor_author": by_route_anchor_author,
        "route_revised": route_revised,
        **snapshot_counts,
    }


def _store_unavailable(e: Exception) -> JSONResponse:
    return JSONResponse(
        status_code=503,
        content={"error_type": "EscalationLabelStoreUnavailable", "error": str(e), "details": {}},
    )


@router.get("/v1/escalation-labels")
async def export_escalation_labels(
    project: str | None = None,
    since: str | None = None,
    history: str = "0",
) -> JSONResponse:
    """ラベルの export (R5、replay 評価の正解データ)。

    ``history=0`` (既定) はイベント ``(project, thread_id, target_msg_id,
    anchor_msg_id)`` ごとの current 行、``history=1`` は全行。本文は含めない:
    読む側が ``target_msg_id`` で Conclair を引く。

    各行に付けるもの (T-fallback-cards-get-label-form-and-route):
    ``route`` (今の値、anchor の heads 行から読み出し時に求める) /
    ``route_at_save`` / ``heads_revision`` (保存時に見た heads 行の revision) /
    ``heads_row_revision`` (今の revision) / ``route_revised`` /
    ``route_detail`` (``stop_reason`` の生の token と anchor の author) /
    ``snapshot_status`` / ``jev_comparable``。**Jev の精度評価には
    ``jev_comparable`` の行だけを使う。** ``human_gate`` は ``stop_reason=human``
    で届く複数の経路をまとめた値 (module docstring の「測定の限界」)。
    fallback の ``escalated_by`` は人に落ちた原因の msg の author。

    **No auth here** (material API と同じ規約、tailnet 限定)。返すのは
    identity 名・ラベル・200 字以内の note で、material API より機微な
    ものは無い (msg-1445 §4)。

    **§0:** ``escalated_by`` は集計用。Decider の入力や重み付けに使わない。
    magickit からはこれを強制できない ∴ 担保は読む側 (mindwire 単位 C) の
    レビュー観点に置く。
    """
    if history not in ("0", "1"):
        return decisions_module._bad_request(
            "InvalidQuery", "history must be 0 or 1", history=history
        )
    try:
        rows = await _get_label_store().list_labels(
            project=project or None, since=since or None, history=history == "1"
        )
    except Exception as e:  # noqa: BLE001
        logger.error("escalation label export: store raised", error=str(e))
        return _store_unavailable(e)
    rows = _with_current_route(rows, await _heads_index(project))
    return JSONResponse(
        status_code=200,
        content={"history": history == "1", "count": len(rows), "rows": rows},
        headers={"Cache-Control": _NO_STORE},
    )


@router.get("/v1/escalation-labels/summary")
async def summarize_escalation_labels(
    project: str | None = None,
    since: str | None = None,
) -> JSONResponse:
    """current ラベルの集計 (label / tag / ``escalated_by`` / ``rules_hash``)。

    **No auth here** (material API と同じ規約、tailnet 限定)。

    **§0:** ``by_escalated_by`` は集計用。Decider の入力や重み付けに使わない。
    """
    try:
        rows = await _get_label_store().list_labels(
            project=project or None, since=since or None, history=False
        )
    except Exception as e:  # noqa: BLE001
        logger.error("escalation label summary: store raised", error=str(e))
        return _store_unavailable(e)
    rows = _with_current_route(rows, await _heads_index(project))
    return JSONResponse(
        status_code=200,
        content=_summarize(rows),
        headers={"Cache-Control": _NO_STORE},
    )


__all__ = [
    "router",
    "LABEL_NONE",
    "LABEL_SHOULD_ASK",
    "LABEL_SHOULD_NOT_ASK",
    "LABEL_BORDERLINE",
    "LABEL_CLEARED",
    "LABEL_VALUES",
    "WIRE_VALUES",
    "LabelInput",
    "LabelOutcome",
    "PreparedLabel",
    "label_input_from_form",
    "prepare_decision_label",
    "commit_decision_label",
    "label_page_url",
    "build_judgement_label_fields",
    "ROUTE_VALUES",
    "SYSTEM_AUTHORS",
]
