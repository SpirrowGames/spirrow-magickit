"""「僕が処理すべきこと」の board (``/dashboard/decisions``).

稼働状況ページは *プロジェクト* が動いているかを答える。この board は
その隣の問い ——— **僕を待って止まっているものは何か** ——— を答える。
両者は別の問いで、片方の答えでもう片方を推し量ることはできない: 全部
「稼働中」でも僕への判断依頼が 8 件溜まっていることはあるし、その逆も
ある。

板に載るもの (3 種、実測の性質つき)
-----------------------------------
- **判断待ち** — 3 つ全部を満たすものだけ。**1 つでも落とすと板は
  「僕の番ではないもの」で埋まる** (実測: 鮮度だけ見ていた頃、5 枚中
  本当に僕の番だったのは 1 枚)。

  1. **鮮度** — 材料の ``head_msg_id`` がスレッドの ``last_msg_id`` と
     一致する。materials table は消えない (答えた後も行は残る) ので、
     これをせずに材料の存在だけで並べると回答済みが延々並ぶ。
  2. **スレッドが開いている** — ``decisions._thread_write_state`` が
     ``"closed"`` (``resolved`` / ``superseded``) でない。**鮮度だけでは
     resolved が落ちない**: 解決した msg がそのまま末尾になるので
     (``resolved_by_msg == last_msg_id``)、鮮度は構造的に一致し続ける。
  3. **僕がまだ答えていない** — 駐機 msg が human の ``decide`` ではない
     (``decisions._is_human_decide``)。自分の決裁が末尾に残っているだけの
     ものは、僕の番ではなく次の人の番。

  **``NEXT:`` 行を「誰の番か」として読んではいけない。** 一度そう実装して
  外した (2026-09-14): ``decisions._is_parked_to_human`` で絞ったところ、
  **本物の判断待ちを 3 件落とした**。``NEXT:`` は「次に動く *はず* の人」
  であって、誰の番かを決めているのは conductor の停止理由のほう。
  mindwire の ``guard_proposer_to_implementer`` (guard (i)) は
  **非 human の著者から implementer への handoff を design→implement の
  Tier-C ゲートとして人に差し戻す** (``conductor/core.py`` `_route`) ∴
  ``NEXT: Heisenberg`` と書いてあるスレッドがそのまま僕の判断待ちになる。
  材料が来ていること自体が「conductor が人で止まった」の言い換えで
  (push は ``$needsHuman`` な停止理由でしか発火しない)。**その停止理由は
  材料の ``stop_reason`` field で受け取り、カードの副題に出す** ———
  ``human`` (Tier-C) と ``round_cap`` / ``empty_thread`` (異常) が同じ顔で
  並ぶと、板は「何を待たれているか」を答えなくなる。``signature`` にも
  同じ値が混ざっているが、**あれは parse してはいけない**
  (``spec/slices/S5-decision-materials.md`` §1.1: 保存のみ)。

  **判断カードの「何を頼まれているか」(``ask``) も材料の field で受け取る**
  (``parked_lane`` / ``operator_task`` / ``protocol_violation``)。分類する
  のは mindwire の ``parked_lane.classify_parked`` で、magickit は
  ``mindwire:stop v1`` マーカーも ``NEXT:`` 行も読み直さない ——— 読み直す
  と ``handoff.resolve_handoff`` の 2 つ目の実装になり、mindwire が書式を
  変えた日に板が黙って壊れる。``key`` と ``kind="decision"`` は変えない
  (lane 行・fingerprint・``_gone_reason`` をそのまま使うため)。変わるのは
  バッジと並び順だけ。**D7 の不変条件は受け取る側でも守る**:
  ``protocol_violation=true`` は ``parked_lane`` に関係なく「判断」、NULL /
  知らない値も「判断」。壊れるなら Tier-C が判断の外に漏れない向きに
  壊れる (:func:`_decision_ask`)。
- **deploy 承認待ち** — ``status == pending_approval`` の deploy request。
  ローカルの file store ∴ Conclair が落ちていても読める。
- **止まったループ** — 稼働状況ページと **同じ** ``ops.classify`` で
  ``held`` / ``stalled`` と出たプロジェクト。判定を書き直さない: 2 箇所で
  別々に「停止」を定義したら、2 つのページが違うことを言い始める。
- **Summon 中** — ``loop_control_get`` の ``active_summon`` が立っている
  プロジェクト (T-human-call-summon-server-side, v1.2 / Fermi msg-1434)。
  最上段 (deploy より上)。巻き添えで何本止まっているかは**出さない**:
  その数は mindwire の sweep 設定 (``--summon-owner-project``) で決まり、
  ここに写すと二重管理になる。値が契約違反なら消さずに「壊れています」
  と出す ——— mindwire はそれを HOLD と読む。

列は 2 種類の性質を持つ (ここが設計の要)
----------------------------------------
``新着 / 対応中 / 保留`` は **僕の状態** で、どこにも既存の表現が無い
∴ magickit が持つ (:mod:`magickit.core.board_lanes`)。ドラッグで動く。

``完了`` は **世界の状態** で、live 集合から落ちたことの言い換えでしか
ない ∴ ドラッグでは作れない。決裁すれば材料が stale になり、deploy を
承認すれば pending でなくなり、RESUME すれば held でなくなる ——— その
とき初めてカードが完了列に移る。「完了に置いたのに実際は誰も答えて
いない」という状態が**構造的に作れない**のはこのためで、これは板の
見た目ではなく板が信用できるかどうかの話。

カードは行き止まりにしない
--------------------------
板は「何が待っているか」までしか答えない ∴ **次の一手がある場所へは
カードから 1 クリックで行けること**。飛び先は種別ごとに違う:

- **判断** — 題名が判断ページへ。加えて、材料が PR を名指していれば
  その PR へのリンクを添える。PR 参照の切り出しは
  :func:`magickit.mcp.pr_gate_ledger.parse_pr_ref` を**呼ぶ**: PR の
  指し方を 2 箇所で定義すると、ledger が PR と認めない文字列を板が
  PR として指す (あるいはその逆) ということが起きる。
- **承認** — deploy 一覧の**その行**へ (``#deploy-<id>``)。あのページは
  サーバ描画なのでアンカーが効く。
- **ループ** — 題名は ``/dashboard`` (RESUME のボタンがある場所)、
  加えてそのプロジェクトの chatroom へ。**稼働状況ページに
  ``#<project>`` を張らないのは効かないから**: ops 表は HTMX の後読みで、
  ブラウザは表が届く前にスクロールを済ませてしまう。

**PR リンクだけが外向き**で、これは :mod:`tests.unit.test_templates_no_external_assets`
が禁じている「オリジン付き URL をテンプレートに書く」ことには当たらない
——— URL はここで組み立てて ``card.links`` に載せ、テンプレートは
相対・絶対の区別を知らないまま出す。あの規則が守っているのは**資産**
(HTMX や CSS) で、届かなければページが無言で死ぬもののこと。この
リンクは人が押すもので、押せなければ押した人に見える。

読めないものは空欄にしない
--------------------------
Conclair が読めないとき、判断待ちは「0 件」ではなく **判定不能**。
判断材料は手元にあるので「8 件あるかもしれない」までは言えるが、その
どれが今も僕の番かは last_msg_id 無しには決められない ∴ 列を空にせず、
何が読めなかったかを板の上に書く。稼働状況ページの既定の作法と同じ。
"""

from __future__ import annotations

import asyncio
import hashlib
import time
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from typing import Any
from urllib.parse import quote

from fastapi import APIRouter, Form, Request
from fastapi.responses import HTMLResponse

from magickit.adapters.chatroom import ChatroomAdapter
from magickit.config import Settings, get_settings
from magickit.core import pr_watch
from magickit.core.active_summon import parse_active_summon
from magickit.core.board_lanes import DEFAULT_LANE, LANES, BoardLaneStore, SeenItem
from magickit.core.decision_materials import DecisionMaterialStore
from magickit.core.parked_index import ParkedIndexStore
from magickit.core.pr_watch import PrSnapshot
from magickit.core.stop_ledger_watch import is_stale
from magickit.deploy import records
from magickit.mcp.disposition import KIND_BLOCKED_ON, KIND_DONE
from magickit.mcp.pr_gate_ledger import (
    PR_GATE_THREAD_OWNER,
    PR_GATE_THREAD_TAG,
    parse_pr_ref,
)
from magickit.mcp.tools import chatroom as chatroom_tools
from magickit.utils.logging import get_logger
from magickit.web import board_verimend, decisions, identity, ops, prs
from magickit.web.deps import JST, parse_ts, templates

logger = get_logger(__name__)

router = APIRouter(tags=["board"])

#: 判断ページと同じ (302 の永久キャッシュを防ぐ趣旨をそのまま引き継ぐ)。
_NO_STORE = "no-store, must-revalidate"

#: 完了列。lane 値ではない — live 集合から落ちたことの言い換え。
DONE_COLUMN = ("done", "完了", "board から落ちたもの（理由は各カードに）")

#: カード種別の見出しバッジ。
KIND_LABELS = {
    "decision": "判断",
    "deploy": "承認",
    "loop": "ループ",
    "merge": "マージ",
    "loop_merge_stuck": "ループ merge 停滞",
    "summon": "Summon",
    "verimend": "verimend",
}

#: 列の中の並び。deploy を先頭に固定するのは、承認待ちだけが「本番が
#: 止まって待っている」種類だから。同種の中は待たせている順 (古い順)。
#: マージ は判断より下: 判断は「今の 1 手」で、マージは「あと 1 手で
#: 終わる状態が溜まっているかどうか」という別の質量。
#: Summon はさらに上 (-1): 立っている間、プロジェクトのループが丸ごと
#: 止まっていて、解除できるのは人だけ。
#: verimend (夜間 run の escalation) は人手タスクで、operator 作業 (2.5) の下・
#: ループの上。
_KIND_ORDER = {
    "summon": -1, "deploy": 0, "decision": 1, "merge": 2,
    "loop_merge_stuck": 2.6, "verimend": 2.7, "loop": 3,
}

#: 判断カードが「何を頼んでいるか」。``kind`` は ``"decision"`` のまま
#: (key / lane 行 / 完了列の理由づけを共有する) で、変わるのはバッジと
#: 並び順だけ。値は mindwire ``parked_lane`` の lane 名と同じ綴りだが、
#: mindwire の値はここに直接は入らない (:func:`_decision_ask` が写す)。
ASK_DECISION = "decision"
ASK_OPERATOR_WORK = "operator_work"
ASK_MISROUTE = "misroute"
#: ``MERGE-WAIT:`` 行で駐機したもの (mindwire の ``parked_lane``)。Tier-C の
#: 判断依頼ではなく「merge のクリック待ち」。``protocol_violation`` は従来どおり
#: これより強い (:func:`_decision_ask`)。
ASK_MERGE_WAIT = "merge_wait"

#: ``ask`` ごとのバッジ。``decision`` は ``KIND_LABELS["decision"]`` と同じ語。
ASK_LABELS = {
    ASK_DECISION: KIND_LABELS["decision"],
    ASK_OPERATOR_WORK: "作業",
    ASK_MISROUTE: "宛先誤り",
    ASK_MERGE_WAIT: "merge 待ち",
}

#: 並び順。判断は現行のまま (deploy の次)、operator 作業はマージの下、
#: 宛先誤りは一番下 (ループよりも下)。``_KIND_ORDER`` と同じ軸に載せる
#: ので整数の間に入れる (merge=2 < 2.5 < loop=3 < 4)。
_ASK_ORDER = {
    ASK_DECISION: float(_KIND_ORDER["decision"]),
    ASK_OPERATOR_WORK: 2.5,
    ASK_MERGE_WAIT: float(_KIND_ORDER["merge"]),
    ASK_MISROUTE: 4.0,
}

# --- やること (受信箱) の種類 ------------------------------------------------
#
# 受信箱は「人の判断か作業を待っているもの」だけを 3 種類に分けて出す。
# カードの ``kind`` / ``ask`` はそのまま (key・lane 行・完了の理由づけを
# 共有する) で、ここは表示の分け方だけ。ループ (``loop``) は人の判断待ち
# ではない ∴ 受信箱には入らず、停止ページ (``/dashboard/stops``) に出る。

INBOX_DECISION = "decision"
INBOX_HUMAN_TASK = "human_task"

#: ループが merge しないまま ``prs_stale_hours`` を超えた develop 宛ての PR
#: (:func:`_collect_loop_merge_stuck`)。
KIND_LOOP_MERGE_STUCK = "loop_merge_stuck"
INBOX_MERGE_WAIT = "merge_wait"

#: (値, 表示名)。並びがそのまま絞り込みの並び。
INBOX_TYPES = (
    (INBOX_DECISION, "判断"),
    (INBOX_HUMAN_TASK, "人手タスク"),
    (INBOX_MERGE_WAIT, "merge 待ち"),
)
INBOX_TYPE_LABELS = dict(INBOX_TYPES)


def inbox_type_of(kind: str, ask: str | None) -> str | None:
    """カードの (kind, ask) → 受信箱の種類。受信箱に載らないものは ``None``。

    - 判断 (Tier-C / ASK) と deploy 承認 → 判断。承認も人の判断で、
      押せるのは人だけ。
    - operator 作業・宛先誤り・Summon・verimend・ループ merge 停滞 → 人手
      タスク。どれも「人が
      手を動かすまで進まない」もので、選択肢を選ぶ判断ではない。
    - merge 待ち (lane ``merge_wait`` / 旧マージ lane) → merge 待ち。
    - ループ → ``None`` (停止ページの担当)。
    """
    if kind == "loop":
        return None
    if kind == "merge":
        return INBOX_MERGE_WAIT
    if kind in ("summon", board_verimend.KIND, KIND_LOOP_MERGE_STUCK):
        return INBOX_HUMAN_TASK
    if kind == "deploy":
        return INBOX_DECISION
    if ask in (ASK_OPERATOR_WORK, ASK_MISROUTE):
        return INBOX_HUMAN_TASK
    if ask == ASK_MERGE_WAIT:
        return INBOX_MERGE_WAIT
    return INBOX_DECISION

#: protocol 違反で判断に戻したカードの副題。
_PROTOCOL_VIOLATION_LABEL = "protocol 違反：Tier-C を operator に渡そうとした"

#: 判断カードに載せる問いの長さ。稼働状況ページの digest と同じ考え方で、
#: 全文は ``title`` 属性に入れる。
_QUESTION_CHARS = 140

#: conductor の停止理由 → カードの副題に出す短い語。
#:
#: **語彙の持ち主は mindwire** (``conductor/core.py`` の ``StopReason``)。
#: ここにあるのは訳であって定義ではない ∴ **知らない値は訳さずそのまま出す**
#: (下の ``_stop_reason_label``)。知らない語を黙って捨てると、mindwire が
#: 新しい停止理由を足した日に、板は理由が無いふりをする。
#:
#: ``human`` は「明示的な ``NEXT: human``」と「guard (i) の Tier-C 差し戻し」の
#: **両方**を指す。magickit からこの 2 つは区別できない (どちらも同じ token で
#: 来る) ので、区別できるふりをしない文言にしてある。
_STOP_REASON_LABELS = {
    "human": "人の判断で停止",
    "no_handoff_to_human": "NEXT が読めず人へ",
    "no_progress_to_human": "応答が無く人へ",
    "self_handoff_to_human": "自分宛の NEXT で人へ",
    "round_cap": "ラウンド上限",
    "empty_thread": "スレッドが空",
}


def _stop_reason_label(material: dict[str, Any]) -> str:
    """停止理由の表示語。記録が無ければ空文字。

    3 状態あり、**どれも別の意味**なので同じ見た目にしない:

    - 既知の token → 訳語
    - 知らない token → **その token をそのまま**。mindwire が
      ``StopReason`` に足した新しい理由が、magickit の辞書を待たずに
      画面へ出る。読めない語が出るのは、理由が消えるより良い。
    - 記録が無い (``None`` / 空) → 空文字。``stop_reason`` field が
      できる前に保存された材料と、mindwire がまだ送っていない期間が
      これに当たる。**「不明」とは書かない** — 理由が不明なのではなく、
      この材料には理由が付いていない。
    """
    token = str(material.get("stop_reason") or "").strip()
    if not token:
        return ""
    return _STOP_REASON_LABELS.get(token, token)

def _decision_ask(material: dict[str, Any]) -> tuple[str, str]:
    """材料 → (``ask``, 副題に足す語)。**D7 の不変条件はここで守る**。

    判定の順序がそのまま不変条件:

    1. ``protocol_violation is True`` → **判断**。``parked_lane`` が何で
       あっても。Tier-C を ``NEXT: operator`` に渡そうとした駐機は、宛先が
       operator と書いてあっても判断を待っている。
    2. ``parked_lane`` が ``operator_work`` / ``misroute`` / ``merge_wait``
       → その ask。
    3. それ以外 (``decision`` / NULL / **知らない値**) → **判断**。知らない
       値は副題に token をそのまま出す (``_stop_reason_label`` と同じ作法:
       mindwire が lane を足した日に、黙って判断に吸収しない)。

    ``protocol_violation`` は ``is True`` で見る。PUT は JSON boolean 以外を
    400 で弾くのでそれ以外はここまで来ないが、来たとしても判断に倒れる
    向きにしか働かない。
    """
    if material.get("protocol_violation") is True:
        return ASK_DECISION, _PROTOCOL_VIOLATION_LABEL
    token = str(material.get("parked_lane") or "").strip()
    if token in (ASK_OPERATOR_WORK, ASK_MISROUTE, ASK_MERGE_WAIT):
        return token, ""
    if token and token != ASK_DECISION:
        return ASK_DECISION, token
    return ASK_DECISION, ""


def _actor(request: Request) -> str | None:
    """列を動かした人。名乗りが無ければ ``None`` で、``"unknown"`` とは書かない。

    ``identity.tailnet_name`` は最後の手段として ``"unknown"`` を返すが、
    それはカードに「対応中へ たった今（unknown）」と印字されるということ。
    誰も名乗っていないことと、``unknown`` という名前の人が動かしたことは
    別 ∴ 前者は行を出さない (テンプレートは ``moved_by`` の有無で分岐する)。
    """
    if identity.tailnet_login(request) is None:
        return None
    return identity.tailnet_name(request)




#: GitHub の PR ページ。``parse_pr_ref`` が返した参照からだけ作る。
_PR_URL = "https://github.com/{owner}/{repo}/pull/{number}"


def chatroom_project_url(project: str) -> str:
    """プロジェクトのスレッド一覧 = Magickit のチャットルーム。

    スレッド 1 本なら ``decisions._thread_page_url``。どちらも Conclair の
    ``/ui`` ではなく Magickit の中を指す (サイドバーから外れない)。
    """
    return f"/dashboard/chatroom?project={quote(project, safe='')}"


@dataclass(frozen=True)
class CardLink:
    """カードから出ていく脇道 1 本 (題名のリンクとは別)。

    ``external`` はホストの外へ出るかどうか。テンプレートは真のときだけ
    新しいタブで開き ``rel`` を付ける ——— 板は poll のたびに描き直るので、
    同じタブで GitHub に出ると戻ってきたときに板が別物になっている。
    """

    href: str
    label: str
    title: str = ""
    external: bool = False


@dataclass
class Card:
    """板に載る 1 枚。live な項目だけがこれになる。"""

    key: str
    kind: str
    title: str
    href: str
    #: 待ち始めた時刻。判断=材料の保存時刻 / deploy=申請時刻 / ループ=最終活動。
    since: datetime | None = None
    #: 問い、あるいは「なぜ僕を待っているか」の 1 行。
    note: str = ""
    note_full: str = ""
    project: str | None = None
    thread_id: str | None = None
    #: 副題として出す短い語 (停止疑いの閾値など)。
    detail: str = ""
    #: 題名の飛び先とは別に添える脇道 (PR / chatroom など)。
    links: list[CardLink] = field(default_factory=list)
    #: 判断カードだけが持つ「何を頼まれているか」(``ASK_*``)。他の種別は
    #: ``None``。バッジと並び順だけを変え、``key`` / ``kind`` は変えない。
    ask: str | None = None
    #: 駐機 msg の id (判断・人手タスク・merge 待ち)。詳細の「msg ID」に出す。
    head_msg_id: str | None = None
    #: 判断材料が付いているか。parked index から来た行は ``False``
    #: (材料が無い ∴ 選択肢も「聞かれていること」も出さない)。
    has_material: bool | None = None

    #: 移動時点の同一性。次の描画で変わっていたら「更新あり」。
    fingerprint: str = ""

    # lane store から埋まる
    lane: str = DEFAULT_LANE
    moved_at: datetime | None = None
    moved_by: str | None = None
    changed: bool = False

    @property
    def kind_label(self) -> str:
        if self.ask is not None:
            return ASK_LABELS.get(self.ask, KIND_LABELS.get(self.kind, self.kind))
        return KIND_LABELS.get(self.kind, self.kind)

    @property
    def inbox_type(self) -> str | None:
        return inbox_type_of(self.kind, self.ask)

    @property
    def inbox_label(self) -> str:
        return INBOX_TYPE_LABELS.get(self.inbox_type or "", self.kind_label)

    @property
    def subline(self) -> str:
        """title の下の 1 行。**title に出ている語は繰り返さない。**

        ループカードの title は project 名そのもの ∴ 副題にもう一度出すと
        カード 1 枚で同じ語を 2 回読ませることになる。判断カードの title は
        スレッドのタイトルなので project は新しい情報。
        """
        parts = [p for p in (self.project, self.detail) if p and p != self.title]
        return " · ".join(parts)


@dataclass
class DoneCard:
    """完了列の 1 枚。live ではない ∴ 既見記録と、判れば理由だけを持つ。"""

    key: str
    kind: str
    title: str
    href: str
    last_seen_at: datetime | None
    reason: str
    project: str | None = None
    thread_id: str | None = None

    @property
    def kind_label(self) -> str:
        return KIND_LABELS.get(self.kind, self.kind)

    @property
    def inbox_type(self) -> str | None:
        # 既見記録は ask を持たない ∴ kind だけで分ける (operator 作業の
        # 完了は「判断」に入る。完了タブの絞り込みに限った粗さ)。
        return inbox_type_of(self.kind, None)

    @property
    def inbox_label(self) -> str:
        return INBOX_TYPE_LABELS.get(self.inbox_type or "", self.kind_label)


@dataclass
class _Live:
    """collect の中間結果。カードと、読めなかったものの申告。"""

    cards: list[Card] = field(default_factory=list)
    notices: list[str] = field(default_factory=list)
    #: 完了カードの理由づけに使う (project, thread_id) → thread。
    threads: dict[tuple[str, str], dict[str, Any]] = field(default_factory=dict)
    #: 判断待ちの判定ができた project 集合。ここに無い project の消えた
    #: 判断カードには「進んだ」と書けない (読めていないだけかもしれない)。
    decided_projects: set[str] = field(default_factory=set)
    #: 鮮度は通ったが末尾が僕自身の決裁だったカードの ``item_key``。完了列の
    #: 理由づけがこれを見ないと「スレッドが進みました」と嘘をつく
    #: ——— 進んでいない。僕が答えたまま止まっているだけ。
    already_answered: set[str] = field(default_factory=set)
    #: ループの行 (``ops.classify`` 済み)。受信箱には載せず、停止ページと
    #: サイドバーの件数が読む。``None`` は Conclair が読めなかった。
    loop_rows: list[ops.ProjectOps] | None = None
    #: verimend ``/attention`` を読んだ結果。``None`` は読まない設定
    #: (``board_verimend_url`` が空)。完了列の verimend 行の許可リストは
    #: ここの ``closed`` だけ (:func:`_verimend_done`)。
    verimend: board_verimend.Attention | None = None
    #: この描画で PR 一覧が読めなかった (:func:`_collect_loop_merge_stuck`)。
    #: 真のとき、ループ merge 停滞の行は完了列にも出さない ——— 読めなかった
    #: ことは「merge 待ちから外れた」の根拠にならない
    #: (``tests/unit/test_loop_merge_stuck.py::
    #: test_failed_refresh_does_not_move_a_stuck_card_to_done``)。
    loop_merge_unread: bool = False


def _pr_link(*texts: str) -> CardLink | None:
    """最初に PR を名指している文字列から、その PR へのリンクを 1 本。

    判断材料は「どの PR の話か」を ``question`` の本文に書く形で運んで
    くる (実測 57 件中 26 件)。専用の欄は無い ∴ ここは本文から拾う。
    拾えないときに**推測しない**のがこの関数の全部で、板が指す PR は
    必ず材料がその文字列で名指したものになる。
    """
    for text in texts:
        ref = parse_pr_ref(text or "")
        if ref is None:
            continue
        return CardLink(
            href=_PR_URL.format(owner=ref.owner, repo=ref.repo, number=ref.number),
            label=f"PR #{ref.number}",
            title=ref.slug,
            external=True,
        )
    return None


def _shorten(text: str, limit: int) -> str:
    flat = " ".join(str(text or "").split())
    if len(flat) <= limit:
        return flat
    return flat[: limit - 1] + "…"


# --- 判断待ち --------------------------------------------------------------


async def _collect_decisions(
    adapter: ChatroomAdapter, materials: list[dict[str, Any]], live: _Live
) -> None:
    """材料 × live スレッドの照合で「まだ僕の番」の判断だけを出す。

    規則は module docstring の 3 つ (鮮度 / 開いている / 人宛)。2 と 3 は
    判断ページの関数を**呼ぶ** ——— 同じ問いに 2 つの実装を持たせない。

    **片方が読めないときは J-fresh に倒さない**という向きはそのまま:
    スレッドが引けなかった project はカードを出さず、読めなかったと板の
    上に書く。ここで「たぶん待っている」と出すと、板は答え済みの決裁で
    埋まって読まれなくなる。

    ただし**駐機 msg が読めなかったときだけは逆に倒す** (カードを残す)。
    宛先が確認できないことと、宛先が他人であることは別で、前者で消すと
    「僕への依頼が黙って board から消える」という、この板が存在する理由
    そのものを壊す向きの取りこぼしになる。
    """
    by_project: dict[str, list[dict[str, Any]]] = {}
    for material in materials:
        by_project.setdefault(str(material.get("project") or ""), []).append(material)
    by_project.pop("", None)
    if not by_project:
        return

    #: 鮮度とスレッド状態を通ったカード。宛先の照合はこの後でまとめて行う
    #: ——— 駐機 msg は ``list_threads`` に含まれず 1 本ずつ取りに行く必要が
    #: あるので、**ここまで絞ってから**取る。head == tail を満たす材料だけが
    #: 対象なので実測で 1 桁本 (板全体で 5 本) にしかならない。
    candidates: list[Card] = []

    # 材料を持つ project だけ引く。板の判断カードは材料が前提なので、
    # 材料の無い project のスレッドを読んでも 1 枚も増えない。
    projects = sorted(by_project)
    results = await asyncio.gather(
        *(adapter.list_threads(project=p, limit=500) for p in projects),
        return_exceptions=True,
    )

    for project, result in zip(projects, results):
        if isinstance(result, BaseException) or ops._is_error(result):
            reason = (
                str(result)
                if isinstance(result, BaseException)
                else str(result.get("error", "thread 一覧が読めません"))
            )
            live.notices.append(
                f"{project}: スレッドが読めないため判断待ちを判定できません ({reason})"
            )
            continue

        threads = {
            str(t.get("thread_id")): t for t in (result.get("items") or [])
        }
        live.decided_projects.add(project)
        for thread_id, thread in threads.items():
            live.threads[(project, thread_id)] = thread

        for material in by_project[project]:
            thread_id = str(material.get("thread_id") or "")
            thread = threads.get(thread_id)
            if thread is None:
                # 一覧に無い = resolved で落ちた等。待っていない。
                continue
            head = thread.get("last_msg_id")
            if not head or head != material.get("head_msg_id"):
                continue  # スレッドが進んだ ∴ もう僕の番ではない
            if decisions._thread_write_state(thread) == "closed":
                # resolved / superseded。判断ページはこのスレッドに対して
                # 投稿フォームすら描かない ∴ 板がこれを「待っている」と
                # 言うと、開いた先で「クローズされています」に出迎えられる。
                # 鮮度では絶対に落ちない (解決 msg が末尾になるため)。
                continue
            question = str(material.get("question") or "")
            ask, ask_detail = _decision_ask(material)
            note_text = question
            if ask == ASK_OPERATOR_WORK:
                # operator 作業の「何をするか」は operator_task が答える。
                # 無ければ question に戻る (空のカードにしない)。
                note_text = str(material.get("operator_task") or "") or question
            # 材料 (question → recommendation) → スレッド題名 の順に見る。
            # 材料が先なのは、それが「今の問い」だから: 題名は古い PR を
            # 名指したまま残ることがあるが、材料は駐機のたびに書き直る。
            pr = _pr_link(
                question,
                str(material.get("recommendation") or ""),
                str(thread.get("title") or ""),
            )
            links = [pr] if pr else []
            if ask == ASK_MISROUTE:
                # 宛先誤りで次にやるのは宛先の付け直し ∴ スレッドそのものへ。
                links.append(
                    CardLink(
                        href=decisions._thread_page_url(str(project), str(thread_id)),
                        label="チャットルーム",
                        title=f"{project} / {thread_id}",
                    )
                )
            candidates.append(
                Card(
                    key=f"decision:{project}:{thread_id}",
                    kind="decision",
                    ask=ask,
                    title=str(thread.get("title") or thread_id),
                    href=f"/dashboard/decisions/{project}/{thread_id}",
                    links=links,
                    since=parse_ts(material.get("stored_at")),
                    note=_shorten(note_text, _QUESTION_CHARS),
                    note_full=note_text,
                    project=project,
                    thread_id=thread_id,
                    # 副題は「project · 停止理由 · (protocol 違反 / 知らない
                    # lane)」。判断カードの title はスレッドの題名なので、
                    # どれも新しい情報になる。
                    detail=" · ".join(
                        p for p in (_stop_reason_label(material), ask_detail) if p
                    ),
                    fingerprint=str(head),
                    head_msg_id=str(head),
                    has_material=True,
                )
            )

    await _drop_the_ones_i_already_answered(adapter, candidates, live)


async def _drop_the_ones_i_already_answered(
    adapter: ChatroomAdapter, candidates: list[Card], live: _Live
) -> None:
    """自分の決裁が末尾に残っているだけのカードを落とす。

    判定は判断ページの :func:`decisions._is_human_decide` (``author`` が
    human かつ ``type == "decide"``)。答えた後もスレッドが動いていなければ
    材料は鮮度を保ったままなので、鮮度だけでは落ちない。

    **ここで ``NEXT:`` 行や ``next_participant`` を見てはいけない。**
    ``NEXT: Heisenberg`` のスレッドは僕の判断待ちでありうる (module
    docstring の guard (i))。落とすのは「僕が既に答えた」の 1 形だけで、
    「誰に宛てられているか」ではない。

    駐機 msg は ``list_threads`` には入っていない ∴ 1 本ずつ取りに行く。
    対象は鮮度とスレッド状態を通ったものだけ (実測 5 本) で、板全体でも
    1 桁本にしかならない ——— ``head == last_msg_id`` を満たす材料の数が
    そのまま上限になる。

    **読めなかったら残す。** 答えたと分かることと、確認できないことは別で、
    後者で消すのは「僕への依頼が黙って消える」向きの取りこぼし。
    """
    if not candidates:
        return

    results = await asyncio.gather(
        *(
            adapter.get_thread(project=str(c.project), thread_id=str(c.thread_id))
            for c in candidates
        ),
        return_exceptions=True,
    )

    for card, result in zip(candidates, results):
        if isinstance(result, BaseException) or ops._is_error(result):
            logger.warning(
                "board: parked msg unreadable, keeping the card",
                project=card.project,
                thread_id=card.thread_id,
                error=str(result),
            )
            live.cards.append(card)
            continue
        messages = result.get("messages") or []
        if not messages:
            # 権威が空を返した。宛先を確認できていない ∴ 残す側に倒す。
            live.cards.append(card)
            continue
        if decisions._is_human_decide(messages[-1]):
            # 自分の決裁が末尾。答えは出ている ∴ 次は誰かの番で、僕のでは
            # ない。告知は出さない: これは故障ではなく通常の流れで、完了列
            # のカードが理由を持っている。
            live.already_answered.add(card.key)
        else:
            live.cards.append(card)


# --- deploy 承認待ち -------------------------------------------------------


def _collect_deploys(live: _Live) -> None:
    """承認されていない deploy request。ローカル file store から。

    Conclair の可用性に依存しない ∴ chatroom が落ちている間もこの列だけ
    は正しい。読めなかったときは 0 件ではなく申告する (この board の
    既定の作法)。
    """
    try:
        requests = records.get_store().list_requests(limit=50)
    except Exception as e:  # noqa: BLE001 - 板全体を殺さない
        logger.warning("board: deploy store unreadable", error=str(e))
        live.notices.append(f"deploy の申請が読めません ({e})")
        return

    for request in requests:
        if request.status != records.STATUS_PENDING:
            continue
        live.cards.append(
            Card(
                key=f"deploy:{request.request_id}",
                kind="deploy",
                title=f"{request.target} の deploy 承認",
                # 一覧の頭ではなく**その申請の行**へ。承認ボタンは行の中に
                # あるので、申請が溜まっているときに一覧の頭に落とされると
                # 板から来た意味が無い。deploys.html はサーバ描画 ∴ 効く。
                href=f"/dashboard/deploys#deploy-{request.request_id}",
                since=parse_ts(request.created_at),
                note=_shorten(request.reason or "", _QUESTION_CHARS),
                note_full=str(request.reason or ""),
                detail=f"申請 {request.requested_by or '不明'}",
                fingerprint=request.status,
            )
        )


# --- 止まったループ --------------------------------------------------------


async def _collect_loops(
    adapter: ChatroomAdapter,
    summaries: list[dict[str, Any]],
    live: _Live,
    *,
    settings: Settings,
    now: datetime,
) -> None:
    """プロジェクトごとのループ状態を読み、Summon のカードを作る。

    判定は稼働状況ページの ``ops.classify`` をそのまま呼ぶ (しきい値も
    ``ops.stall_seconds`` の 1 つ)。あちらが読む field (``observed_at`` /
    ``last_activity_at`` / ``desired`` / ``configured`` / ``control_error``)
    は summary + control で全部揃うので、event と digest の取得 (あちらの
    N+1 の重い側) は要らない。

    **ループ自体はカードにしない** (2026-12 の再設計)。「動きがない」は
    人の判断待ちではない ∴ 受信箱から外し、停止ページが ``live.loop_rows``
    を読んで表にする。
    """
    rows = await read_loop_rows(adapter, summaries, settings=settings, now=now)
    live.loop_rows = [row for row, _control in rows]
    summon_controls = [
        (row.project, control) for row, control in rows if control is not None
    ]
    await _collect_summons(adapter, summon_controls, live, now=now)


async def read_loop_rows(
    adapter: ChatroomAdapter,
    summaries: list[dict[str, Any]],
    *,
    settings: Settings,
    now: datetime,
) -> list[tuple[ops.ProjectOps, dict[str, Any] | None]]:
    """summary → 分類済みの行と、読めた control (読めなければ ``None``)。

    停止ページとサイドバーの件数もこれを通る ∴ 稼働状況ページと同じ
    ``ops.classify`` ・同じしきい値で数える。
    """
    rows = [ops.row_from_summary(entry) for entry in summaries]
    controls = await asyncio.gather(
        *(adapter.get_loop_control(project=row.project) for row in rows),
        return_exceptions=True,
    )
    out: list[tuple[ops.ProjectOps, dict[str, Any] | None]] = []
    threshold = ops.stall_seconds(settings)
    for row, control in zip(rows, controls):
        ok = ops.apply_control(row, control)
        ops.classify(row, stall_seconds=threshold, now=now)
        out.append((row, control if ok else None))
    return out


# --- Summon 中 -------------------------------------------------------------


#: カードの note に足す、呼び出し先が自分で止まったときの 1 行。
_SUMMON_STOPPED_NOTE = "呼び出し先のスレッドは停止済み（{stop}）。解除するか close してください"

#: 契約違反の値を出すときの題名。
_SUMMON_MALFORMED_TITLE = "Summon: 値が壊れています（mindwire は HOLD 扱い）"


def summon_elapsed_hours(since: datetime, now: datetime) -> str:
    """``now - since`` を時間で、小数 1 桁 (四捨五入)。

    浮動小数の ``format(.1f)`` は 0.05 刻みの境界で丸め方向が表現誤差に
    左右される ∴ 秒を整数にしてから 360 秒 (0.1 時間) 単位で丸める。
    時計のずれで ``since`` が未来なら 0.0 (負の経過は出さない)。
    """
    seconds = max(0, int((now - since).total_seconds()))
    tenths = (seconds + 180) // 360
    return f"{tenths // 10}.{tenths % 10}"


def _stopped_marker(messages: list[dict[str, Any]]) -> str | None:
    """最後の msg が止まっていれば、その止まり方を 1 行で。止まっていなければ None。

    **正本は最後の msg の構造化 field ``disposition``**
    (spirrow-mindwire T-done-disposition-auto-close msg-8218 §3 1b-i)。
    mindwire は ``STOP: done`` を ``NEXT:`` 行なしで書くようになる (境界 3)
    ∴ 本文の ``NEXT: none`` だけを読んでいると、決着したスレッドに
    「停止済み」が出なくなる。

    - ``{kind: done}`` → ``STOP: done``
    - ``{kind: blocked_on, trigger: {arm, ref}}`` → ``BLOCKED-ON: <arm> <ref>``
      (旧形 ``STOP: blocked-on`` + ``NEXT: none`` も gateway が同じ値を
      送っていたので、旧来どおり「停止済み」に数える)
    - field はあるが上の形をしていない → None。field を持つ投稿の本文は
      読み直さない (読めなかったら警告を出さず、カードは出す: Bohr v1.2)。
    - field が無い (``None`` / 欠落) 投稿だけ、本文で読む fallback:
      **最後の非空行が ``NEXT: none`` ちょうど**という 1 形だけで、
      mindwire の ``resolve_handoff`` の再実装はしない。field 導入前の
      投稿と、field を付けない書き手のための経路。

    警告は足し算で、無くてもカード自体は Summon を言う。
    """
    if not messages:
        return None
    last = messages[-1]
    disposition = last.get("disposition")
    if disposition is not None:
        return _disposition_marker(disposition)
    content = str(last.get("content") or "")
    lines = [line.strip() for line in content.splitlines() if line.strip()]
    if not lines or lines[-1] != "NEXT: none":
        return None
    if len(lines) >= 2 and lines[-2].startswith("STOP:"):
        return lines[-2]
    return "STOP: …"


def _disposition_marker(disposition: Any) -> str | None:
    """保存済み ``disposition`` を ``_stopped_marker`` の 1 行に。読めなければ None。

    ``parse_disposition`` (書き込み側の厳格な schema) は使わない: 保存値には
    D-8 (3) の ``fallback`` のような system が足した key が載りうるが、
    ここで要るのは kind と trigger だけだから。
    """
    if not isinstance(disposition, dict):
        return None
    kind = disposition.get("kind")
    if kind == KIND_DONE:
        return "STOP: done"
    if kind != KIND_BLOCKED_ON:
        return None
    trigger = disposition.get("trigger")
    if not isinstance(trigger, dict):
        return None
    arm, ref = trigger.get("arm"), trigger.get("ref")
    if not (isinstance(arm, str) and arm.strip() and isinstance(ref, str) and ref.strip()):
        return None
    return f"BLOCKED-ON: {arm.strip()} {ref.strip()}"


async def _collect_summons(
    adapter: ChatroomAdapter,
    controls: list[tuple[str, dict[str, Any]]],
    live: _Live,
    *,
    now: datetime,
) -> None:
    """Summon が立っているプロジェクトを 1 枚ずつ、最上段に。

    読むスレッドは**印の付いたスレッド 1 本だけ** (停止済みの警告のため)。
    巻き添えのスレッドは読まない。読めなくてもカードは出す。
    """
    valid: list[tuple[str, Any]] = []
    for project, control in controls:
        summon = parse_active_summon(control)
        if summon.kind == "none":
            continue
        if summon.kind == "malformed":
            raw_repr = repr(control.get("active_summon"))
            live.cards.append(
                Card(
                    key=f"summon:{project}",
                    kind="summon",
                    title=_SUMMON_MALFORMED_TITLE,
                    href=chatroom_project_url(str(project)),
                    note="active_summon が契約の形をしていません。Conclair の値を確認してください。",
                    note_full=raw_repr,
                    project=project,
                    # 値から作る: 壊れ方が変わったら (例 thread_id=7 → "")
                    # 「中身が変わった」と出す。``hash()`` は process ごとに
                    # salt が変わり、保存した fingerprint と比べられない。
                    fingerprint="malformed:"
                    + hashlib.sha256(raw_repr.encode("utf-8")).hexdigest()[:16],
                )
            )
            continue
        valid.append((project, summon))

    threads = await asyncio.gather(
        *(
            adapter.get_thread(project=project, thread_id=str(summon.thread_id))
            for project, summon in valid
        ),
        return_exceptions=True,
    )
    for (project, summon), result in zip(valid, threads):
        stop: str | None = None
        if isinstance(result, BaseException) or ops._is_error(result):
            logger.warning(
                "board: summon thread unreadable, card without the stop check",
                project=project,
                thread_id=summon.thread_id,
                error=str(result),
            )
        elif isinstance(result, dict):
            stop = _stopped_marker(list(result.get("messages") or []))
        note = f"経過 {summon_elapsed_hours(summon.since, now)} 時間"
        if stop is not None:
            note = f"{note} — {_SUMMON_STOPPED_NOTE.format(stop=stop)}"
        live.cards.append(
            Card(
                key=f"summon:{project}",
                kind="summon",
                title=f"Summon 中: {summon.thread_id}",
                href=f"/dashboard/decisions/{project}/{summon.thread_id}",
                since=summon.since,
                note=note,
                note_full=note,
                project=project,
                thread_id=summon.thread_id,
                detail=f"by {summon.by}",
                fingerprint=(
                    f"{summon.thread_id}:{summon.since.isoformat()}"
                    f":{'stopped' if stop else 'open'}"
                ),
            )
        )


# --- マージ (merge) — the 4-state per-PR lane ------------------------------


#: The 3 board states for a live open PR (Bohr msg-843 Option xxi).
#: The 4-state design collapsed to 3 once the audit found that 「Tier-C
#: 決着」 was structurally indistinguishable from 「gate 進行中」: both
#: mean "a ledger exists but the artifact does not", and no metadata
#: signal reliably tells "the human already decided but did not click
#: merge" apart from "the naysayer is still running". The unified
#: ``LEDGER_ATTACHED`` state names that truthfully and primary-links to
#: the chatroom thread so the human answers in one click.
MERGE_STATE_APPROVED_ARTIFACT = "gate_approved_artifact"
MERGE_STATE_LEDGER_ATTACHED = "gate_ledger_attached"
MERGE_STATE_UNREQUESTED = "gate_unrequested"

#: Human-facing subtitle for each state. Kept as a mapping (not
#: constants beside the identifiers) so the code path that renders a
#: card cannot forget any of them — a missing key would fall through to
#: the state identifier itself, which is visibly wrong (not silently OK).
_MERGE_STATE_SUBTITLE = {
    MERGE_STATE_APPROVED_ARTIFACT: "gate 済（次: merge クリック）",
    MERGE_STATE_LEDGER_ATTACHED: "gate スレッドを確認してください",
    MERGE_STATE_UNREQUESTED: "gate 未依頼",
}


def _parse_repo_allowlist(entries: list[str]) -> list[tuple[str, str]]:
    """Parse ``["owner/repo", ...]`` into ``[(owner, repo), ...]``.

    Malformed entries are dropped with a warning rather than raising —
    the board renders whatever repos it *can* parse, so a typo in one
    line does not blank every other repo's lane.
    """
    parsed: list[tuple[str, str]] = []
    for raw in entries:
        text = str(raw or "").strip()
        if not text or "/" not in text:
            logger.warning("board: skipping malformed repo allowlist entry", entry=raw)
            continue
        owner, _, repo = text.partition("/")
        if not owner or not repo:
            logger.warning("board: skipping malformed repo allowlist entry", entry=raw)
            continue
        parsed.append((owner, repo))
    return parsed


def _pr_snapshot_key(snapshot: PrSnapshot) -> str:
    return f"merge:{snapshot.owner}/{snapshot.repo}#{snapshot.number}"


def _ledger_thread_for_pr(
    threads_by_project: dict[str, list[dict[str, Any]]],
    snapshot: PrSnapshot,
) -> tuple[str, dict[str, Any]] | None:
    """Find the PR-gate ledger thread whose title names ``snapshot``.

    The driver opens PR-review threads under ``owner=orchestrator`` and
    tags them ``pr-review`` (:mod:`magickit.mcp.pr_gate_ledger`). Titles
    carry the PR reference (``owner/repo#N`` or the URL form), which
    :func:`~magickit.mcp.pr_gate_ledger.parse_pr_ref` can extract.

    Returns ``(project, thread)`` for the newest matching thread. None
    means "no such ledger thread exists" — the ``未依頼`` state.
    """
    match: tuple[str, dict[str, Any]] | None = None
    for project, threads in threads_by_project.items():
        for thread in threads:
            if not isinstance(thread, dict):
                continue
            tags = thread.get("tags") or []
            if (
                thread.get("owner") != PR_GATE_THREAD_OWNER
                or not isinstance(tags, list)
                or PR_GATE_THREAD_TAG not in tags
            ):
                continue
            ref = parse_pr_ref(str(thread.get("title") or ""))
            if ref is None:
                continue
            if (
                ref.owner == snapshot.owner
                and ref.repo == snapshot.repo
                and ref.number == snapshot.number
            ):
                # Newest wins: threads are typically listed by activity
                # descending, but do not rely on that ordering — take the
                # one with the newest last_msg_id we can parse.
                if match is None:
                    match = (project, thread)
                else:
                    if str(thread.get("last_msg_id") or "") > str(
                        match[1].get("last_msg_id") or ""
                    ):
                        match = (project, thread)
    return match


def _classify_merge_state(
    snapshot: PrSnapshot,
    ledger: tuple[str, dict[str, Any]] | None,
) -> tuple[str, tuple[str, dict[str, Any]] | None]:
    """Return the (state, ledger-match) for one PR snapshot.

    Three states, checked in precedence order:

    1. **APPROVED artifact @ current head** — the GitHub side has an
       APPROVE the driver would honour. Renders as 「gate 済」; primary
       link is the GitHub PR (next click is the merge button). Ledger
       info is kept so the card can still link to the chatroom thread
       as a secondary — the human may want to read it.
    2. **Ledger thread exists** (open OR closed) — the driver ran at
       least once. Renders as 「gate スレッドを確認してください」;
       primary link is the chatroom thread. Closed ledgers are treated
       the same as open ones because *the PR is still open*: any
       resolution / supersession the naysayer thread underwent needs
       human confirmation to become an authorization.
    3. **Neither of the above** — the silent-failure state msg-253 §1
       measured. Renders as 「gate 未依頼」. Rate-capped snapshots with
       no ledger stay in this bucket by design: the notice string
       elsewhere in the board carries the "we could not read reviews"
       ambiguity, so we do not muddy the classification.
    """
    if _has_approved_review_at_head(snapshot):
        return MERGE_STATE_APPROVED_ARTIFACT, ledger

    if ledger is not None:
        return MERGE_STATE_LEDGER_ATTACHED, ledger

    return MERGE_STATE_UNREQUESTED, None


def _has_approved_review_at_head(snapshot: PrSnapshot) -> bool:
    """Predicate isolating the "gate approved" check.

    Kept as its own function so a rename or a policy tweak (e.g. two
    approvers) touches only this line — the state classifier above
    reads a boolean and dispatches. Currently a straight pass-through of
    :attr:`PrSnapshot.artifact_approved`, which was computed against
    the current head SHA inside :mod:`magickit.core.pr_watch`.
    """
    return snapshot.artifact_approved


def _merge_card_from(
    snapshot: PrSnapshot,
    state: str,
    ledger: tuple[str, dict[str, Any]] | None,
    *,
    now: datetime,
) -> Card:
    """Build one マージ card. Primary link depends on state.

    - ``APPROVED_ARTIFACT`` / ``UNREQUESTED`` — title → GitHub PR (next
      click is either the merge button or an action on GitHub).
    - ``LEDGER_ATTACHED`` — title → chatroom ledger thread (next click
      is 「what does this thread say and did I already decide?」, which
      lives in chatroom prose, not on GitHub).
    """
    subtitle = _MERGE_STATE_SUBTITLE.get(state, state)
    if snapshot.rate_capped and state != MERGE_STATE_APPROVED_ARTIFACT:
        subtitle = f"{subtitle} · rate-cap でこの周期は再取得を見送り"

    # Secondary link: the other surface. Both are always useful, but the
    # primary is the one the human should click first for that state.
    chatroom_link: CardLink | None = None
    if ledger is not None:
        project, thread = ledger
        thread_id = str(thread.get("thread_id") or "")
        thread_status = str(thread.get("status") or "")
        status_hint = ""
        if thread_status in ("resolved", "superseded"):
            status_hint = f" ({thread_status})"
        chatroom_link = CardLink(
            href=decisions._thread_page_url(str(project), str(thread_id)),
            label=f"chatroom スレッド{status_hint}",
            title=f"{project} / {thread_id}",
        )

    github_link = CardLink(
        href=snapshot.html_url,
        label=f"GitHub PR #{snapshot.number}",
        title=snapshot.slug,
        external=True,
    )

    if state == MERGE_STATE_LEDGER_ATTACHED and chatroom_link is not None:
        title_href = chatroom_link.href
        secondary_links = [github_link]
    else:
        title_href = snapshot.html_url
        secondary_links = [link for link in [chatroom_link] if link is not None]

    return Card(
        key=_pr_snapshot_key(snapshot),
        kind="merge",
        title=snapshot.title,
        href=title_href,
        # マージ カードの 「since」 は PR の updated_at を使う。approved 状態
        # だと 「gate が通ってから何日放置しているか」に、ledger 状態だと
        # 「naysayer が最後に喋ってから」に相当する — どちらも 「僕が動か
        # ないと片付かない期間」の目安になる。
        since=parse_ts(snapshot.updated_at),
        note=snapshot.title,
        note_full=snapshot.title,
        project=snapshot.owner + "/" + snapshot.repo,
        detail=subtitle,
        links=secondary_links,
        # fingerprint に state を混ぜる: approved のカードを 「対応中」 に
        # 置いたあと、誰かが RC を submit したら state が変わる ∴ 「更新
        # あり」を出したい。
        fingerprint=f"{state}:{snapshot.head_sha}:{snapshot.updated_at}",
    )


#: Thread status values that count as 「open」 for the PR-gate ledger's
#: Pass A. Kept in step with :data:`magickit.web.decisions.
#: _THREAD_STATUS_OPEN` — a divergence would make the board scan a
#: different set of statuses than the judgement page, and a card would
#: show one state on the board and a different verdict on click.
_LEDGER_OPEN_STATUSES = ("active", "awaiting_reply", "parked")

#: The board re-renders every ``board_ui_poll_seconds`` (20 by default),
#: but GitHub is read at most once per ``board_pr_refresh_seconds``.
#: Without this every render cost one ``list_pull_requests`` per
#: allowlisted repo, so one board tab in the foreground at the default
#: poll (180 renders/h x 6 repos) ran past ``pr_watch``'s 500/h soft
#: cap on its own, and PRs stopped re-reading their reviews — the
#: 「rate-cap でこの周期は再取得を見送り」 seen on the board 2026-09-28.
#:
#: ``(monotonic fetched_at, repos, result)`` of the last read that reached
#: every repo. Keyed on ``repos`` so an allowlist change is not served the
#: previous list. A read with any failed repo is not kept: the next render
#: retries instead of showing the degradation for the whole window.
_PR_READ: tuple[
    float,
    tuple[tuple[str, str], ...],
    tuple[list[PrSnapshot], list[str], set[tuple[str, str]]],
] | None = None
_PR_READ_LOCK = asyncio.Lock()


async def _read_pr_snapshots(
    repos: list[tuple[str, str]], settings: Settings
) -> tuple[list[PrSnapshot], list[str], set[tuple[str, str]]]:
    """``pr_watch.collect_pr_snapshots``, reused for ``board_pr_refresh_seconds``."""
    global _PR_READ
    key = tuple(repos)
    async with _PR_READ_LOCK:
        now = time.monotonic()
        if (
            _PR_READ is not None
            and _PR_READ[1] == key
            and now - _PR_READ[0] < settings.board_pr_refresh_seconds
        ):
            snapshots, notices, failed_repos = _PR_READ[2]
        else:
            snapshots, notices, failed_repos = await pr_watch.collect_pr_snapshots(
                repos, pr_watch.get_state()
            )
            if not failed_repos:
                _PR_READ = (now, key, (snapshots, notices, failed_repos))
    # Copies, so a caller that edits what it got cannot edit the cache.
    return list(snapshots), list(notices), set(failed_repos)


async def _collect_merges(
    adapter: ChatroomAdapter,
    live: _Live,
    *,
    settings: Settings,
    now: datetime,
) -> None:
    """Fetch open PRs from the allowlist and add one マージ card per PR.

    Silence on any single failure: an unreachable GitHub PAT drops the
    whole lane with a notice (rather than blanking the board) and each
    per-PR failure logs and continues.

    The ledger side runs in two passes plus bounded deep pagination:

    - **Pass A** (open ledgers) — one ``list_threads`` per unseen project
      with ``status_filter=open``. This is the cheap, common-case path;
      most live ledgers are open.
    - **Positive cache** — ``ledger_pointers`` remembers where a match
      was found last cycle; a hit here skips both Pass A and Pass B on
      subsequent polls.
    - **Negative cache** — ``negative_ledger_cache`` remembers "we
      looked and did not find" so a truly-未依頼 PR does not re-run
      Pass B every 5 minutes. TTL + updated_at both gate the entry.
    - **Pass B** (closed ledgers, page 1) — for PRs still unresolved,
      one ``list_threads`` per project with ``status_filter=closed``.
    - **Deep pagination** — for PRs older than page 1's oldest thread
      (plus a clock-skew margin), walk pages 2..6 until either match /
      pool exhausted / max-pages. Non-hits become either
      ``definitive_absence`` (silent) or ``bounded_ambiguity`` (notice).
    """
    repos = _parse_repo_allowlist(settings.board_pr_repo_allowlist)
    if not repos:
        return

    try:
        snapshots, watch_notices, failed_repos = await _read_pr_snapshots(
            repos, settings
        )
    except Exception as exc:  # noqa: BLE001 - 板全体を殺さない
        logger.warning("board: pr_watch failed", err=str(exc))
        live.notices.append(f"マージ待ち PR が読めません ({exc})")
        return

    live.notices.extend(watch_notices)
    if not snapshots:
        return

    watch_state = pr_watch.get_state()

    # Group ledger threads by project once; PR-review threads live under
    # a small set of projects and we look each PR up in the same table.
    threads_by_project: dict[str, list[dict[str, Any]]] = {}
    for (project, _thread_id), thread in live.threads.items():
        threads_by_project.setdefault(project, []).append(thread)

    already_scanned = set(threads_by_project)

    # PR-review threads are opened per repository — the project name
    # follows the ledger driver's rule. We ask Conclair to filter by
    # owner + tag so we don't have to know the exact naming rule.
    #
    # Obj 1 (msg-856): the fallback project name is `<repo>` — the
    # `spirrow-` prefix was doubling up ("spirrow-spirrow-magickit") for
    # repos whose GitHub owner already begins with `spirrow-`. Match the
    # repo name as-is; the underlying Conclair project map handles the
    # canonicalization.
    # Match by exact project name — the fallback rule is
    # "project name == repo.lower()", so the compare must be equality,
    # not substring. Substring matched "core" against "hardcore" and
    # skipped Pass A entirely, letting an open ledger fall through to
    # 「gate 未依頼」 (PR-gate objection at 26d0634 §1).
    scanned_lower = {p.lower() for p in already_scanned}
    unseen_projects: set[str] = set()
    for snapshot in snapshots:
        if snapshot.repo.lower() not in scanned_lower:
            unseen_projects.add(snapshot.repo.lower())

    # Projects whose ledger side we could not read this cycle. Every
    # PR grouped under one of these must render a degradation notice
    # rather than silently becoming 「gate 未依頼」 — the PR-gate
    # objection at 2c92dd9 was: without this, a Conclair outage looks
    # indistinguishable from "the human forgot to request a gate".
    ledger_unread_projects: set[str] = set()

    # Pass A: fetch OPEN ledger threads only for unseen projects. Any
    # thread the decisions collector already listed is reused — that
    # code path pulls every open thread for the projects that have
    # materials. Restricting Pass A to unseen projects avoids a round
    # trip for those already-covered ones.
    for project in unseen_projects:
        try:
            result = await adapter.list_threads(
                project=project,
                owner=PR_GATE_THREAD_OWNER,
                status_filter=list(_LEDGER_OPEN_STATUSES),
                limit=200,
            )
        except Exception as exc:  # noqa: BLE001
            logger.warning(
                "board: Pass A list_threads failed",
                project=project, err=str(exc),
            )
            ledger_unread_projects.add(project)
            continue
        if ops._is_error(result):
            ledger_unread_projects.add(project)
            continue
        items = result.get("items") or []
        if not isinstance(items, list):
            continue
        threads_by_project.setdefault(project, []).extend(
            [t for t in items if isinstance(t, dict)]
        )

    matched_ledger: dict[pr_watch.LedgerKey, tuple[str, dict[str, Any]]] = {}
    unmatched_by_project: dict[str, list[PrSnapshot]] = {}

    for snapshot in snapshots:
        key = pr_watch.pr_key(snapshot)
        # (a) Try open-thread match via Pass A / decisions collector.
        open_match = _ledger_thread_for_pr(threads_by_project, snapshot)
        if open_match is not None:
            project, thread = open_match
            matched_ledger[key] = (project, thread)
            pr_watch.set_ledger_pointer(
                watch_state, key, project,
                str(thread.get("thread_id", "")), snapshot.updated_at,
            )
            # An older negative entry (from a truncated Pass B on a prior
            # cycle) would otherwise emit a phantom notice on this
            # rendered card. Clearing here is the invariant "a matched
            # PR carries no truncation warning".
            pr_watch.clear_negative_ledger(watch_state, key)
            continue
        # (b) Positive cache: last cycle's pointer. Gated by
        # ``pr_updated_at`` — a bump (e.g. new commit that opens a
        # replacement ledger) invalidates the pointer so Pass A/B
        # re-runs (PR-gate BLOCKING at fa7a7d3 §1).
        ptr = pr_watch.get_ledger_pointer(
            watch_state, key, pr_updated_at=snapshot.updated_at,
        )
        if ptr is not None:
            proj_cached, thread_id_cached = ptr
            try:
                got = await adapter.get_thread(
                    project=proj_cached, thread_id=thread_id_cached
                )
            except Exception:  # noqa: BLE001
                got = None
            thread_from_cache: dict[str, Any] | None = None
            if isinstance(got, dict) and not ops._is_error(got):
                candidate = got.get("thread")
                if isinstance(candidate, dict):
                    thread_from_cache = candidate
            if thread_from_cache is not None:
                matched_ledger[key] = (proj_cached, thread_from_cache)
                pr_watch.clear_negative_ledger(watch_state, key)
                continue
            # Pointer stale (thread deleted / renamed / adapter error).
            # Fall through to Pass B; the pointer is overwritten if we
            # find a fresh match, or left as-is if we do not (a future
            # cycle will retry).
        # (c) Negative cache: skip Pass B if a fresh entry says "no".
        neg = pr_watch.get_negative_ledger(
            watch_state, key, now, snapshot.updated_at
        )
        if neg is not None:
            continue
        # (d) Needs Pass B: group by guessed project (Obj 1).
        project_guess = snapshot.repo.lower()
        unmatched_by_project.setdefault(project_guess, []).append(snapshot)

    # Pass B + deep pagination per-project.
    for project, prs in unmatched_by_project.items():
        try:
            result = await adapter.list_threads(
                project=project,
                owner=PR_GATE_THREAD_OWNER,
                status_filter=["resolved", "superseded"],
                limit=pr_watch._LIST_THREADS_PAGE_LIMIT,
                offset=0,
            )
        except Exception as exc:  # noqa: BLE001
            # Cannot tell truncation from absence; skipping without a
            # notice would falsely classify these PRs as 「未依頼」.
            # Register the project as unreadable and let the notice
            # loop below tell the operator the lane is degraded.
            logger.warning(
                "board: Pass B list_threads failed",
                project=project, err=str(exc),
            )
            ledger_unread_projects.add(project)
            continue
        if ops._is_error(result):
            ledger_unread_projects.add(project)
            continue
        items = result.get("items") or []
        if not isinstance(items, list):
            items = []

        # Match on page 1.
        still_unmatched: list[PrSnapshot] = []
        for pr in prs:
            key = pr_watch.pr_key(pr)
            found = pr_watch.find_ledger_in_page(pr, items)
            if found is not None:
                matched_ledger[key] = (project, found)
                pr_watch.set_ledger_pointer(
                    watch_state, key, project,
                    str(found.get("thread_id", "")), pr.updated_at,
                )
                pr_watch.clear_negative_ledger(watch_state, key)
            else:
                still_unmatched.append(pr)

        # Chronological fence on page 1.
        classifications = pr_watch.compute_was_truncated_per_pr(
            still_unmatched, result
        )
        needs_deep_scan: list[PrSnapshot] = []
        for pr in still_unmatched:
            key = pr_watch.pr_key(pr)
            was_ambig = classifications.get(key, True)
            if not was_ambig:
                # Definitive absence proved on page 1; silent 未依頼.
                pr_watch.set_negative_ledger(
                    watch_state,
                    key,
                    pr.updated_at,
                    now,
                    was_truncated=False,
                )
            else:
                needs_deep_scan.append(pr)

        # Deep pagination for horizon-failing PRs.
        if needs_deep_scan:
            outcomes = await pr_watch.resolve_old_prs_by_deep_pagination(
                needs_deep_scan, project, adapter.list_threads,
            )
            for pr in needs_deep_scan:
                key = pr_watch.pr_key(pr)
                outcome = outcomes.get(
                    key,
                    pr_watch.DeepPaginationOutcome(bounded_ambiguity=True),
                )
                if outcome.found is not None:
                    proj_found, thread_dict = outcome.found
                    matched_ledger[key] = (proj_found, thread_dict)
                    pr_watch.set_ledger_pointer(
                        watch_state,
                        key,
                        proj_found,
                        str(thread_dict.get("thread_id", "")),
                        pr.updated_at,
                    )
                    pr_watch.clear_negative_ledger(watch_state, key)
                elif outcome.definitive_absence:
                    pr_watch.set_negative_ledger(
                        watch_state,
                        key,
                        pr.updated_at,
                        now,
                        was_truncated=False,
                    )
                else:  # bounded_ambiguity
                    pr_watch.set_negative_ledger(
                        watch_state,
                        key,
                        pr.updated_at,
                        now,
                        was_truncated=True,
                    )

    # Emit a Conclair-degradation notice per unreadable project. Same
    # shape as the GitHub-side degradation notice (「API 応答なし —
    # マージ lane は縮退表示中」) so the operator sees a symmetric
    # signal on both sides. Without this, Pass A/B failures silently
    # let PRs fall through to 「gate 未依頼」 — the exact silent
    # misclassification the lane exists to prevent (PR-gate objection
    # at 2c92dd9).
    for project in sorted(ledger_unread_projects):
        live.notices.append(
            f"{project}: Conclair 応答なし — "
            f"gate スレッド判定が縮退中（該当 PR は 未依頼 と表示されるが確定ではない）"
        )

    # Emit truncation notice derived from cache state, filtered to
    # entries that are (a) still within TTL and (b) name a PR that is
    # still in the current cycle's snapshots. Prune first so a
    # long-running process does not accumulate zombie entries for PRs
    # that merged or closed while a bounded_ambiguity was cached
    # (PR-gate objection at 916df27: without this the notice never
    # retires).
    live_keys: set[pr_watch.LedgerKey] = {
        pr_watch.pr_key(s) for s in snapshots
    }
    # Preserve cache entries for repos whose GitHub read failed this
    # cycle — those PRs are absent from `snapshots` not because they
    # are merged/closed but because we could not ask (PR-gate objection
    # at 7d5aa57 §1). Pruning them would burst-refetch every PR the
    # moment the API recovers, defeating the whole cache design.
    if failed_repos:
        for cache_dict in (watch_state.cache, watch_state.ledger_pointers,
                           watch_state.negative_ledger_cache):
            for key in cache_dict:
                if (key[0], key[1]) in failed_repos:
                    live_keys.add(key)
    # Prune all three long-lived caches: the negative ledger cache
    # (TTL + live-set filter) and the review + positive-pointer caches
    # (live-set filter only, since neither carries a TTL). Without the
    # latter, merged / closed PRs would permanently retain their full
    # /reviews payload and their (project, thread_id) pointer over the
    # lifetime of the process (PR-gate objection at 2c92dd9 §3).
    pr_watch.prune_negative_ledger(
        watch_state, now=now, live_keys=live_keys,
    )
    pr_watch.prune_review_cache(watch_state, live_keys=live_keys)
    pr_watch.prune_ledger_pointers(watch_state, live_keys=live_keys)
    truncated = pr_watch.iter_truncated_prs(
        watch_state, now=now, live_keys=live_keys,
    )
    for slug, pr_numbers in sorted(truncated.items()):
        if not pr_numbers:
            continue
        pr_list = ", ".join(f"#{n}" for n in pr_numbers)
        live.notices.append(
            f"{slug}: closed ledger の pagination 深さが不足 — "
            f"以下の PR の 未依頼 判定は未確定です: {pr_list}"
        )

    for snapshot in snapshots:
        key = pr_watch.pr_key(snapshot)
        ledger = matched_ledger.get(key)
        state, ledger_info = _classify_merge_state(snapshot, ledger)
        live.cards.append(
            _merge_card_from(snapshot, state, ledger_info, now=now)
        )


# --- 完了列 ----------------------------------------------------------------


def _gone_reason(row: dict[str, Any], live: _Live) -> str:
    """カードが板から落ちた理由を、判るときだけ言う。

    判らないときに「あなたが対応しました」と書かないのがこの関数の全部。
    落ちた理由は「僕が答えた」とは限らない ——— 別の誰かが答えた、
    スレッドが resolved になった、deploy が走った、どれもありうる。
    """
    kind = row.get("kind")
    project = row.get("project")
    thread_id = row.get("thread_id")

    if str(row.get("item_key", "")) in live.already_answered:
        # スレッドは動いていない。末尾が僕自身の決裁なだけ ∴ 下の
        # 「進みました」に落とすと、起きていないことを断定する。
        return "あなたが回答済みです（決裁がスレッドの末尾にあります）"

    if kind == "decision" and project and thread_id:
        thread = live.threads.get((str(project), str(thread_id)))
        if thread is not None:
            status = str(thread.get("status") or "")
            if status == "resolved":
                return "スレッドが resolved になりました"
            return "スレッドが進みました（駐機 msg の後に発言があります）"
        if str(project) in live.decided_projects:
            return "スレッドが一覧から外れました（resolved など）"
        return "板から外れました（理由は確認できていません）"

    if kind == "deploy":
        request_id = str(row.get("item_key", "")).split(":", 1)[-1]
        try:
            request = records.get_store().load(request_id)
        except Exception:  # noqa: BLE001 - 理由が判らないだけ
            return "板から外れました（理由は確認できていません）"
        return f"deploy が {request.status} になりました"

    if kind == "loop":
        return "ループが HOLD / 停止疑いでなくなりました"

    if kind == "summon":
        return "Summon が解除されました（または別のスレッドに移りました）"

    if kind == KIND_LOOP_MERGE_STUCK:
        return "ループ merge 待ちから外れました（merge / close / 承認が外れた など）"

    if kind == "merge":
        # マージ カードは PR が MERGED / CLOSED になれば live 集合から
        # 落ちる。理由は GitHub に残るので board 側で断定しない ——— 「PR
        # を触ったんでしょう？」を勝手に書くのはこの module の禁じ手。
        return "PR が open でなくなりました（MERGED / CLOSED / 一覧から外れました）"

    return "板から外れました（理由は確認できていません）"


# --- verimend (/attention) -------------------------------------------------
#
# 判定は verimend 側 (:mod:`magickit.web.board_verimend` の docstring)。ここは
# 読んだ結果をカードにすることと、完了列の verimend 行を許可リストで決める
# ことだけ。

#: verimend のカードの「操作する場所」。verimend に人向けの画面は無いので、
#: verimend の chatroom (escalation を受けて話す場所) を指す。
VERIMEND_PROJECT = "spirrow-verimend"


def _verimend_title(reason: str) -> str:
    return f"verimend: {board_verimend.reason_label(reason)}"


async def _collect_verimend(settings: Settings, live: _Live, *, now: datetime) -> None:
    """開いている区間をカードに、stuck / stale / 読めないことを notice に。"""
    if not settings.board_verimend_url:
        return
    attention = await board_verimend.read(
        settings.board_verimend_url,
        now=now,
        done_days=settings.board_done_days,
        timeout=settings.board_verimend_timeout,
    )
    live.verimend = attention
    live.notices.extend(attention.notices)
    href = chatroom_project_url(VERIMEND_PROJECT)
    for episode in attention.cards:
        detail = board_verimend.card_detail(episode)
        live.cards.append(
            Card(
                key=episode["key"],
                kind=board_verimend.KIND,
                title=_verimend_title(str(episode["reason"])),
                href=href,
                note=detail,
                note_full=detail,
                detail=f"区間 {episode['key'].removeprefix('verimend:')}",
                # key と同じ。区間の中では変わらない ∴ lane はリセットされない
                # (msg-548)。
                fingerprint=episode["key"],
            )
        )


async def _verimend_done(
    lane_store: BoardLaneStore, live: _Live, live_keys: set[str]
) -> list[DoneCard]:
    """完了列の verimend 行。**今回の応答が閉じたと返した区間だけ** (例外なし)。

    まだ描いていない閉じた区間は seen 行を書いて取り込む。出すかどうかは
    ``last_seen_at`` ではなく応答に入っているかで決める ∴ 保持期間は
    ``closed_at`` から ``board_done_days`` (verimend の ``closed_since`` 絞り込み)。
    読めなかった・読まない設定のときは 1 行も出さない
    (tests/unit/test_board_verimend.py::test_gone_rows_outside_the_allowlist_never_reach_done,
    ::test_unreadable_status_keeps_verimend_out_of_done_and_keeps_the_lane)。
    """
    attention = live.verimend
    if attention is None or not attention.readable:
        return []
    closed = {k: e for k, e in attention.closed.items() if k not in live_keys}
    if not closed:
        return []
    href = chatroom_project_url(VERIMEND_PROJECT)
    await lane_store.touch_seen_if_absent(
        SeenItem(
            item_key=key,
            kind=board_verimend.KIND,
            title=_verimend_title(str(episode["reason"])),
            href=href,
        )
        for key, episode in closed.items()
    )
    rows = await lane_store.read_seen(closed)
    return [
        DoneCard(
            key=str(row["item_key"]),
            kind=board_verimend.KIND,
            title=str(row.get("title") or row["item_key"]),
            href=str(row.get("href") or href),
            last_seen_at=parse_ts(row.get("last_seen_at")),
            reason=board_verimend.closed_reason(closed[str(row["item_key"])]),
        )
        for row in rows
        if str(row["item_key"]) in closed
    ]


# --- 人待ち (parked index) → 受信箱 -----------------------------------------
#
# 中身は mindwire が ``PUT /v1/decisions/{project}/parked`` で置いた集合
# そのもの (sweep の対象範囲)。magickit は ``NEXT:`` を読み直さず、lane の
# 振り分けは :func:`_decision_ask` を呼ぶ (D7 の不変条件を 2 箇所で実装しない)。
#
# **2026-12 の再設計で一覧欄から受信箱の行に変えた。** 以前は「カードに
# すると lane-store / 完了列に数十行が流れ込み、材料のある 1 本は判断カード
# と二重になる」として別欄にしていた (Bohr msg-1820)。受信箱は種類と状態の
# 絞り込みを持つので行数は読み手の負担にならず、二重は key
# (``decision:{project}:{thread_id}``) が材料カードと同じなので起きない
# (材料カードが先に立っていれば parked 行は足さない)。
# 人手タスク (``operator_work``) と merge 待ち (``merge_wait``) はここからしか
# 来ない ∴ 受信箱がそれらを集める経路はこれ。

PARKED_STALE_NOTICE = (
    "{project}: 人待ちの一覧の同期が止まっています"
    "（最終 {received}）。一覧は古い可能性があります"
)


async def _list_parked_threads(
    adapter: ChatroomAdapter, projects: list[str], live: _Live
) -> None:
    """parked 行の題名と鮮度を見るために、まだ読んでいない project のスレッドを読む。

    材料のある project は ``_collect_decisions`` が読み済み。ここは parked
    行だけを持つ project の分 (実測で数本)。読めなかった project の行は
    題名が thread_id のまま出る (鮮度の照合ができないだけで、行は消さない
    ——— 人待ちを黙って落とす向きの取りこぼしにしない)。
    """
    if not projects:
        return
    results = await asyncio.gather(
        *(adapter.list_threads(project=p, limit=500) for p in projects),
        return_exceptions=True,
    )
    for project, result in zip(projects, results):
        if isinstance(result, BaseException) or ops._is_error(result):
            continue
        live.decided_projects.add(project)
        for thread in result.get("items") or []:
            if isinstance(thread, dict):
                live.threads[(project, str(thread.get("thread_id")))] = thread


def _cards_from_parked(
    snapshot: dict[str, dict[str, Any]], live: _Live, *, now: datetime
) -> None:
    """parked index の行のうち、まだカードの無いものを受信箱の行にする。

    落とすのは「進んだと分かるもの」だけ:

    - 同じ key の材料カードがある → 足さない (二重にしない)
    - 末尾が自分の決裁だった (``already_answered``) → 足さない
    - スレッドが読めていて、``last_msg_id`` が行の ``head_msg_id`` と違う
      → 足さない (sweep の後に動いた)
    - スレッドが閉じている → 足さない

    スレッドが読めていないときは**残す**。確認できないことと、進んだこと
    は別 (``_drop_the_ones_i_already_answered`` と同じ向き)。
    """
    card_keys = {card.key for card in live.cards}
    for project in sorted(snapshot):
        entry = snapshot[project] or {}
        received_at = parse_ts(entry.get("received_at"))
        if is_stale(received_at, entry.get("stale_after_seconds"), now):
            live.notices.append(
                PARKED_STALE_NOTICE.format(
                    project=project,
                    received=_jst_text(received_at) if received_at else "不明",
                )
            )
        for raw in entry.get("rows") or []:
            if not isinstance(raw, dict):
                continue
            thread_id = str(raw.get("thread_id") or "")
            if not thread_id:
                continue
            key = f"decision:{project}:{thread_id}"
            if key in card_keys or key in live.already_answered:
                continue
            head = str(raw.get("head_msg_id") or "")
            thread = live.threads.get((project, thread_id))
            if thread is not None:
                if head and str(thread.get("last_msg_id") or "") != head:
                    continue
                if decisions._thread_write_state(thread) == "closed":
                    continue
            ask, ask_detail = _decision_ask(
                {
                    "parked_lane": raw.get("lane"),
                    "protocol_violation": raw.get("protocol_violation"),
                }
            )
            title = str((thread or {}).get("title") or thread_id)
            p_seg, t_seg = quote(project, safe=""), quote(thread_id, safe="")
            links: list[CardLink] = []
            pr = _pr_link(title)
            if pr:
                links.append(pr)
            live.cards.append(
                Card(
                    key=key,
                    kind="decision",
                    ask=ask,
                    title=title,
                    href=f"/dashboard/decisions/{p_seg}/{t_seg}",
                    since=parse_ts(raw.get("last_msg_at")),
                    project=project,
                    thread_id=thread_id,
                    detail=" · ".join(p for p in ("判断材料なし", ask_detail) if p),
                    links=links,
                    fingerprint=head,
                    head_msg_id=head or None,
                    has_material=False,
                )
            )
            card_keys.add(key)


async def _collect_parked_cards(
    settings: Settings, adapter: ChatroomAdapter | None, live: _Live, *, now: datetime
) -> None:
    """parked index を読んで受信箱の行を足す。読めなければ「読めません」を出す。"""
    try:
        snapshot = await ParkedIndexStore(db_path=settings.db_path).read_snapshot()
    except Exception as e:  # noqa: BLE001 - 受信箱の残りは出す
        logger.warning("board: parked index unreadable", error=str(e))
        live.notices.append(f"人待ちの一覧が読めません ({e})")
        return
    snapshot = snapshot or {}
    if adapter is not None:
        unread = sorted(
            project
            for project, entry in snapshot.items()
            if (entry or {}).get("rows") and project not in live.decided_projects
        )
        await _list_parked_threads(adapter, unread, live)
    _cards_from_parked(snapshot, live, now=now)


# --- ループ merge 停滞 ----------------------------------------------------
#
# ``/dashboard/prs`` の「ループの merge 待ち」で「要調査」になった PR を、
# 受信箱の人手タスクにも出す。PR ページを開かないと気づけなかった
# (cognilens #8 が 13 時間、lexora #134 が 2 日)。判定は PR ページと同じ
# ``prs.loop_merge_items`` で、読み取りも PR ページと同じ ``prs.get_overview``
# (キャッシュは共有、期限切れ・未生成ならその場で読み直す) ——— PR ページを
# 誰も開いていなくても、受信箱の描画だけで GitHub を読み直す
# (``tests/unit/test_loop_merge_stuck.py::
# test_card_appears_from_inbox_alone_with_an_empty_pr_cache`` /
# ``::test_expired_cache_is_reread_and_a_merged_pr_takes_its_card_away``)。

#: PR 一覧が読めなかったときの notice。カードを黙って消さず、黙って前の
#: 結果を使い回さず、未確認だと言う。
LOOP_MERGE_UNREAD_NOTICE = "PR 一覧を読めず、ループ merge 停滞は未確認です"


async def _loop_merge_overview(
    settings: Settings,
) -> tuple[prs.Overview | None, list[str]]:
    """``prs.get_overview`` そのもの。tests/unit/conftest.py が差し替える継ぎ目。"""
    return await prs.get_overview(settings)


def _thread_naming_pr(
    live: _Live, owner: str, repo: str, number: int
) -> tuple[str, str] | None:
    """この描画で読んだスレッドのうち、題名がこの PR を名指すもの。

    受信箱の他の種類が読んだスレッドを使い回すだけで、追加で読まない。
    名指すものが無ければ ``None`` (スレッドのリンクを出さない)。
    """
    for (project, thread_id), thread in sorted(live.threads.items()):
        ref = parse_pr_ref(str(thread.get("title") or ""))
        if ref is not None and (ref.owner, ref.repo, ref.number) == (owner, repo, number):
            return project, thread_id
    return None


async def _collect_loop_merge_stuck(
    settings: Settings, live: _Live, *, now: datetime
) -> None:
    """``prs_stale_hours`` を超えてループが merge しない PR を人手タスクにする。

    読めなかったら :data:`LOOP_MERGE_UNREAD_NOTICE` を出してカードは出さず、
    前に出ていたカードを完了列にも出さない
    (``tests/unit/test_loop_merge_stuck.py::
    test_unreadable_pr_list_says_so_and_shows_no_card`` /
    ``::test_failed_refresh_does_not_move_a_stuck_card_to_done``)。PR が open の一覧
    から消える (merge / close) と、次の読み直しでカードも消える
    (``::test_expired_cache_is_reread_and_a_merged_pr_takes_its_card_away``)。
    ``loop_merge`` に入っていない PR にはカードを出さない
    (``::test_an_approved_pr_outside_loop_merge_gets_no_card``)。
    """
    try:
        overview, _failure = await _loop_merge_overview(settings)
    except Exception as e:  # noqa: BLE001 - 受信箱の残りは出す
        logger.warning("board: loop merge overview failed", error=str(e))
        overview = None
    if overview is None:
        live.notices.append(LOOP_MERGE_UNREAD_NOTICE)
        live.loop_merge_unread = True
        return
    cutoff = now - timedelta(hours=settings.prs_stale_hours)
    for item in prs.loop_merge_items(overview, cutoff):
        if not item.stale:
            continue
        row = item.row
        slug = f"{row.owner}/{row.repo}#{row.number}"
        links = [
            CardLink(href=row.html_url, label=f"GitHub PR #{row.number}",
                     title=slug, external=True)
        ]
        thread = _thread_naming_pr(live, row.owner, row.repo, row.number)
        if thread is not None:
            project, thread_id = thread
            links.append(
                CardLink(
                    href=decisions._thread_page_url(project, thread_id),
                    label="chatroom スレッド",
                    title=f"{project} / {thread_id}",
                )
            )
        live.cards.append(
            Card(
                key=f"{KIND_LOOP_MERGE_STUCK}:{slug}",
                kind=KIND_LOOP_MERGE_STUCK,
                title=row.title or slug,
                href=row.html_url,
                since=parse_ts(row.updated_at),
                note=item.stuck_reason,
                note_full=item.stuck_reason,
                # スレッドが見つかれば受信箱の他のカードと同じ project 名で
                # 絞り込めるように。無ければマージカードと同じ owner/repo。
                project=thread[0] if thread else f"{row.owner}/{row.repo}",
                thread_id=thread[1] if thread else None,
                detail=f"{prs._hours_label(settings.prs_stale_hours)}以上ループが merge していません",
                links=links,
                fingerprint=f"{row.updated_at}",
            )
        )


def _jst_text(value: datetime) -> str:
    return value.astimezone(JST).strftime("%Y-%m-%d %H:%M")


# --- 停止 (stall ledger) ---------------------------------------------------
#
# spirrow-mindwire/T-unified-stop-watchdog。中身は mindwire の stall ledger が
# ``PUT /v1/stops/{host}`` で置いた集合そのもの (:mod:`magickit.web.stops`)。
# 板が分類し直すことはしない: 理由 (``reason``) で束ねて並べるだけ。
#
# **この欄の本題は赤帯のほう**: 板は sg-tomtebo-01 とは別の機械で動いている
# ∴ host ごと止まった (あるいは ledger が死んだ) ことは、報告が来なくなった
# ことでしか分からない。受信が ``stale_after_seconds`` より古い host には
# 一覧の上に赤帯を出す。一覧そのものは最後に届いたもの (古い可能性がある)。

STOPS_NEVER_REPORTED = "停止監視の報告をまだ受け取っていません"
STOPS_STALE_BANNER = (
    "{host} からの停止監視の報告が {minutes} 分途絶えています。"
    "ホストが止まっているか、stall-ledger が動いていません。"
)

#: ``unit`` の kind → 表示名。知らない kind は素の文字列で出す。
_STOP_UNIT_KINDS = {
    "thread": "スレッド",
    "pr": "PR",
    "quarantine": "隔離",
    "conductor": "conductor",
    "clone": "clone",
    "hold": "hold",
}


@dataclass
class StopRow:
    """停止欄の 1 行。"""

    unit: str
    label: str
    href: str | None
    external: bool
    kind_label: str
    next: str | None
    since: datetime | None
    since_raw: str | None
    age: str
    #: 次の一手 (誰が何をすれば解消するか)。古い送り手の行には無い。
    next_action: str | None = None


@dataclass
class StopGroup:
    reason: str
    rows: list[StopRow] = field(default_factory=list)


@dataclass
class BlindSource:
    source: str
    outcome: str
    since: datetime | None
    since_raw: str | None
    next_action: str | None = None


@dataclass
class StopHost:
    host: str
    received_at: datetime | None
    received_at_raw: str | None
    stale: bool
    stale_banner: str | None
    total: int
    groups: list[StopGroup] = field(default_factory=list)
    blind: list[BlindSource] = field(default_factory=list)


def stop_age(since: datetime | None, now: datetime) -> str:
    """``since`` からの経過。48 時間未満は時間、以上は日 (どちらも切り捨て)。"""
    if since is None:
        return "経過不明"
    seconds = (now - since).total_seconds()
    if seconds < 3600:
        return "1時間未満"
    hours = int(seconds // 3600)
    if hours < 48:
        return f"{hours}時間"
    return f"{hours // 24}日"


def _stop_unit_link(unit: str) -> tuple[str, str | None, bool, str]:
    """``unit`` → ``(表示, href, 外向きか, kind 表示)``。

    - ``thread:{project}/{thread_id}`` → スレッドページ (人待ち欄と同じ
      ``decisions._thread_page_url``)。どちらかの id が受け口の許す字種
      (``decisions._is_addressable_id``) を外れるなら、行き先が表せないので
      リンクにしない。
    - ``pr:{owner}/{repo}#{n}`` → GitHub の PR。参照の切り出しは
      ``parse_pr_ref`` (PR の指し方を 2 箇所で定義しない)。
    - その他 (``quarantine:`` / ``conductor:`` / 知らない kind) は素の文字列。
    """
    kind, sep, rest = unit.partition(":")
    kind_label = _STOP_UNIT_KINDS.get(kind, kind) if sep else ""
    if not sep:
        return unit, None, False, kind_label
    if kind == "thread":
        project, slash, thread_id = rest.partition("/")
        if (
            slash
            and decisions._is_addressable_id(project)
            and decisions._is_addressable_id(thread_id)
        ):
            return rest, decisions._thread_page_url(project, thread_id), False, kind_label
        return rest, None, False, kind_label
    if kind == "pr":
        ref = parse_pr_ref(rest)
        if ref is not None:
            href = _PR_URL.format(owner=ref.owner, repo=ref.repo, number=ref.number)
            return rest, href, True, kind_label
        return rest, None, False, kind_label
    return rest, None, False, kind_label


def _build_stops(snapshot: dict[str, dict[str, Any]], *, now: datetime) -> list[StopHost]:
    """snapshot → host ごとの欄。理由で束ね、束も行も古いものが上。"""
    out: list[StopHost] = []
    for host in sorted(snapshot):
        entry = snapshot[host]
        received_at = parse_ts(entry.get("received_at"))
        stale_after = entry.get("stale_after_seconds")
        silent = (now - received_at).total_seconds() if received_at else None
        # 判定は途絶通知の watcher と同じ関数 (赤帯と Discord 通知を食い違わせない)。
        stale = is_stale(received_at, stale_after, now)
        groups: dict[str, StopGroup] = {}
        for raw in entry.get("stops") or []:
            unit = str(raw.get("unit") or "")
            label, href, external, kind_label = _stop_unit_link(unit)
            since = parse_ts(raw.get("since"))
            reason = str(raw.get("reason") or "")
            next_ = raw.get("next")
            groups.setdefault(reason, StopGroup(reason=reason)).rows.append(
                StopRow(
                    unit=unit,
                    label=label,
                    href=href,
                    external=external,
                    kind_label=kind_label,
                    next=str(next_) if next_ else None,
                    since=since,
                    since_raw=raw.get("since"),
                    age=stop_age(since, now),
                    next_action=str(raw["next_action"]) if raw.get("next_action") else None,
                )
            )

        def _row_key(row: StopRow) -> tuple[float, str]:
            # 古いものが上、時刻の読めないものは末尾 (_sort_key と同じ考え)。
            return (row.since.timestamp() if row.since else float("inf"), row.unit)

        for group in groups.values():
            group.rows.sort(key=_row_key)
        ordered = sorted(
            groups.values(),
            key=lambda g: (_row_key(g.rows[0])[0], g.reason),
        )
        blind = [
            BlindSource(
                source=str(b.get("source") or ""),
                outcome=str(b.get("outcome") or ""),
                since=parse_ts(b.get("since")),
                since_raw=b.get("since"),
                next_action=str(b["next_action"]) if b.get("next_action") else None,
            )
            for b in entry.get("blind") or []
        ]
        out.append(
            StopHost(
                host=host,
                received_at=received_at,
                received_at_raw=entry.get("received_at"),
                stale=stale,
                stale_banner=(
                    STOPS_STALE_BANNER.format(host=host, minutes=int((silent or 0) // 60))
                    if stale
                    else None
                ),
                total=sum(len(g.rows) for g in ordered),
                groups=ordered,
                blind=blind,
            )
        )
    return out


# --- 収集 ------------------------------------------------------------------


def _sort_key(card: Card) -> tuple[float, float]:
    """種別の優先、その中は**待たせている順 (古いものが上)**。

    新着順ではない。板の目的は腐らせないことで、8 日前から待っている項目が
    新しい依頼に押し下げられて画面外に出るのが、まさに避けたい形。新着は
    件数と各カードの経過時間で分かる (どのカードにも「何日前」が出ている)。

    ``since`` を持たないカードは末尾。時刻が読めないことを「たった今」とも
    「大昔」とも解釈しない。
    """
    kind_rank: float = _KIND_ORDER.get(card.kind, len(_KIND_ORDER))
    if card.ask is not None:
        # 判断カードは ask で段を分ける (operator 作業はマージの下、
        # 宛先誤りは一番下)。
        kind_rank = _ASK_ORDER.get(card.ask, kind_rank)
    age = card.since.timestamp() if card.since else float("inf")
    return (kind_rank, age)


async def collect(
    settings: Settings, *, now: datetime | None = None
) -> dict[str, Any]:
    """受信箱 1 枚ぶんの context を作る。

    **GET なのに書く**: live なカードは毎回 ``touch_seen`` される。完了
    タブは「消えた項目」の一覧で、消えた後に控えることは原理的にできない
    (:mod:`magickit.core.board_lanes` の docstring)。書き込みは冪等な
    UPSERT で、失敗しても受信箱は描く ——— 完了が欠けるのは、全体が
    出ないことより遥かに軽い。
    """
    now = now or datetime.now(UTC)
    live = _Live()

    material_store = DecisionMaterialStore(db_path=settings.db_path)
    lane_store = BoardLaneStore(db_path=settings.db_path)

    try:
        materials = await material_store.list_materials()
    except Exception as e:  # noqa: BLE001
        logger.warning("board: material store unreadable", error=str(e))
        materials = []
        live.notices.append(f"判断材料が読めません ({e})")

    # Conclair に依存しないものを先に。chatroom が落ちていても承認待ちは出る。
    _collect_deploys(live)

    adapter = ChatroomAdapter(
        base_url=settings.conclair_url, timeout=settings.conclair_timeout
    )
    try:
        try:
            summaries = await adapter.list_project_summaries()
        except Exception as e:  # noqa: BLE001
            summaries = {"error_type": "Unreachable", "error": str(e)}

        conclair_ok = not ops._is_error(summaries) and "items" in summaries
        if not conclair_ok:
            detail = (
                summaries.get("error", "")
                if isinstance(summaries, dict)
                else ""
            )
            live.notices.append(
                "conclair が読めないため、判断待ちを判定できません"
                + (f" ({detail})" if detail else "")
            )
        else:
            await asyncio.gather(
                _collect_decisions(adapter, materials, live),
                _collect_loops(
                    adapter, summaries["items"], live, settings=settings, now=now
                ),
            )
        # merge lane (既定 off: merge 待ちは parked index の ``merge_wait``
        # 行が運ぶ)。GitHub が落ちても判断の行は消さない。
        try:
            if settings.board_merge_lane_enabled:
                await _collect_merges(adapter, live, settings=settings, now=now)
        except Exception as e:  # noqa: BLE001 - lane を落とすだけ
            logger.warning("board: merge lane failed", error=str(e))
            live.notices.append(f"マージ待ち PR が読めません ({e})")

        # 材料カードが出揃ってから (同じ key の parked 行を足さないため)。
        await _collect_parked_cards(
            settings, adapter if conclair_ok else None, live, now=now
        )
        # スレッドのリンクは上で読んだスレッドから拾う ∴ この後。
        await _collect_loop_merge_stuck(settings, live, now=now)
    finally:
        await adapter.close()

    # Conclair に依存しない。verimend が読めなくても板の残りは出す。
    await _collect_verimend(settings, live, now=now)

    live.cards.sort(key=_sort_key)

    # lane を貼る。行が無いカードは new のまま (既定は行の不在で表す)。
    try:
        lanes = await lane_store.read_lanes()
    except Exception as e:  # noqa: BLE001 - lane が読めなくても受信箱は出す
        logger.warning("board: lane store unreadable", error=str(e))
        lanes = {}
        live.notices.append(f"状態の記録が読めません。全部を未対応として表示します ({e})")

    for card in live.cards:
        row = lanes.get(card.key)
        if not row:
            continue
        lane = str(row.get("lane") or DEFAULT_LANE)
        card.lane = lane if lane in LANES else DEFAULT_LANE
        card.moved_at = parse_ts(row.get("moved_at"))
        card.moved_by = row.get("moved_by")
        # 動かした後で中身が入れ替わったカード。「対応中」に置いたまま
        # 別の問いに化けていることがあるので、黙って同じ顔をさせない。
        stored = row.get("fingerprint")
        card.changed = bool(stored and card.fingerprint and stored != card.fingerprint)

    live_keys = {card.key for card in live.cards}

    try:
        await lane_store.touch_seen(
            SeenItem(
                item_key=card.key,
                kind=card.kind,
                title=card.title,
                project=card.project,
                thread_id=card.thread_id,
                href=card.href,
            )
            for card in live.cards
        )
        gone = await lane_store.list_gone(
            live_keys=live_keys,
            since=now - timedelta(days=settings.board_done_days),
        )
        verimend_done = await _verimend_done(lane_store, live, live_keys)
        done_error: str | None = None
    except Exception as e:  # noqa: BLE001 - 完了だけ諦める
        logger.warning("board: seen store unusable", error=str(e))
        gone, verimend_done, done_error = [], [], str(e)

    done = [
        DoneCard(
            key=str(row.get("item_key")),
            kind=str(row.get("kind") or ""),
            title=str(row.get("title") or row.get("item_key")),
            href=str(row.get("href") or "#"),
            last_seen_at=parse_ts(row.get("last_seen_at")),
            reason=_gone_reason(row, live),
            project=row.get("project"),
            thread_id=row.get("thread_id"),
        )
        for row in gone
        # ループは受信箱の項目ではない (停止ページの担当)。以前の板が
        # 控えた loop: 行が完了に混ざらないように。verimend の行は
        # last_seen_at では決めない (許可リスト: :func:`_verimend_done`)。
        if str(row.get("kind") or "") not in ("loop", board_verimend.KIND)
        # PR 一覧が読めなかった描画では、停滞カードが live に無いのは
        # 「読めなかった」だけ。完了として出さない (次に読めた描画で決まる)。
        and not (
            live.loop_merge_unread
            and str(row.get("kind") or "") == KIND_LOOP_MERGE_STUCK
        )
    ]
    if verimend_done:
        done = sorted(
            done + verimend_done,
            key=lambda c: c.last_seen_at.timestamp() if c.last_seen_at else float("-inf"),
            reverse=True,
        )

    return {
        "items": live.cards,
        "done": done,
        "done_error": done_error,
        "done_days": settings.board_done_days,
        "notices": live.notices,
        "loop_rows": live.loop_rows,
        "total": len(live.cards),
        "checked_at": now,
        "flash_error": None,
    }


#: 状態のタブ (値, 表示名)。lane の値 + 完了。完了だけは lane ではない
#: (live 集合から落ちたことの言い換え)。
INBOX_TABS = (
    ("new", "未対応"),
    ("doing", "対応中"),
    ("parked", "保留"),
    ("done", "完了"),
)
_TAB_VALUES = {value for value, _ in INBOX_TABS}
_TYPE_VALUES = {value for value, _ in INBOX_TYPES}


def inbox_view(
    context: dict[str, Any],
    *,
    tab: str = "new",
    type_: str = "",
    project: str = "",
    selected: str = "",
) -> dict[str, Any]:
    """``collect`` の結果を、タブと絞り込みで切った一覧にする。

    件数はタブも種類も**絞り込みの前**ではなく「もう一方の軸で絞った後」に
    数える: プロジェクトを選んだら、各タブの数字もそのプロジェクトの数に
    なる (数字とクリック後の一覧が食い違わない)。知らない値は既定に倒す。
    """
    tab = tab if tab in _TAB_VALUES else "new"
    type_ = type_ if type_ in _TYPE_VALUES else ""
    items: list[Card] = list(context.get("items") or [])
    done: list[DoneCard] = list(context.get("done") or [])

    projects = sorted(
        {c.project for c in items if c.project} | {d.project for d in done if d.project}
    )
    if project and project not in projects:
        project = ""

    def keep(entry: Any, *, by_type: bool = True) -> bool:
        if project and entry.project != project:
            return False
        if by_type and type_ and entry.inbox_type != type_:
            return False
        return entry.inbox_type is not None

    tab_counts = {
        "new": sum(1 for c in items if c.lane == "new" and keep(c)),
        "doing": sum(1 for c in items if c.lane == "doing" and keep(c)),
        "parked": sum(1 for c in items if c.lane == "parked" and keep(c)),
        "done": sum(1 for d in done if keep(d)),
    }
    pool: list[Any] = done if tab == "done" else [c for c in items if c.lane == tab]
    type_counts = {
        value: sum(1 for e in pool if keep(e, by_type=False) and e.inbox_type == value)
        for value, _ in INBOX_TYPES
    }
    rows = [e for e in pool if keep(e)]
    return {
        **context,
        "tabs": INBOX_TABS,
        "tab": tab,
        "tab_counts": tab_counts,
        "types": INBOX_TYPES,
        "type": type_,
        "type_counts": type_counts,
        "type_total": sum(type_counts.values()),
        "projects": projects,
        "project": project,
        "rows": rows,
        "selected": selected,
    }


def find_item(context: dict[str, Any], key: str) -> Card | DoneCard | None:
    """key → 受信箱の項目 (live を先に、無ければ完了)。"""
    for card in context.get("items") or []:
        if card.key == key:
            return card
    for card in context.get("done") or []:
        if card.key == key:
            return card
    return None


#: 受信箱の集計を使い回す時間 (秒)。サイドバーの件数と詳細ペインは、
#: 一覧の poll が直前に作ったものを読む ——— 1 画面を開くたびに Conclair へ
#: N+1 を 3 回撃たないため。一覧そのもの (poll) は毎回作り直す。
_CACHE_SECONDS = 15.0
_CACHE: tuple[float, dict[str, Any]] | None = None
_CACHE_LOCK = asyncio.Lock()


async def collect_cached(settings: Settings, *, fresh: bool = False) -> dict[str, Any]:
    """``collect`` を ``_CACHE_SECONDS`` だけ使い回す。``fresh`` で必ず作り直す。"""
    global _CACHE
    async with _CACHE_LOCK:
        now = time.monotonic()
        if not fresh and _CACHE is not None and now - _CACHE[0] < _CACHE_SECONDS:
            return _CACHE[1]
        context = await collect(settings)
        _CACHE = (time.monotonic(), context)
        return context


def _forget_cache() -> None:
    global _CACHE
    _CACHE = None


# --- routes ----------------------------------------------------------------


def _state(request: Request) -> dict[str, str]:
    """URL のタブ・絞り込み・選択。知らない値は ``inbox_view`` が既定に倒す。"""
    q = request.query_params
    return {
        "tab": q.get("tab", "new"),
        "type_": q.get("type", ""),
        "project": q.get("project", ""),
        "selected": q.get("sel", ""),
    }


@router.get("/dashboard/decisions", response_class=HTMLResponse)
async def board_page(request: Request) -> HTMLResponse:
    """受信箱そのもの。一覧と詳細は下の fragment が運ぶ。

    URL は据え置き (Discord 通知や既存のリンクが指している)。タブ・
    絞り込み・選択は query に載る ∴ リンクを貼れば同じ画面が開く。
    """
    settings = get_settings()
    state = _state(request)
    return templates.TemplateResponse(
        request,
        "board.html",
        {
            "active_page": "board",
            "done_days": settings.board_done_days,
            "ui_poll_seconds": settings.board_ui_poll_seconds,
            "state": state,
            "posted": _posted_notice(request),
        },
        headers={"Cache-Control": _NO_STORE},
    )


def _posted_notice(request: Request) -> dict[str, str | None] | None:
    """判断を送った直後に出す 1 行 (``chatroom_writes`` が付ける ``posted_*``)。

    表示するだけで何も書かない。値は autoescape で描き、リンクは
    ``_thread_page_url`` で組み直す ∴ 細工した query でも別のページには飛ばない。
    id の字種が受け口の許す範囲を外れるならリンクは付けない。
    """
    q = request.query_params
    project = q.get("posted_project", "")
    thread_id = q.get("posted_thread", "")
    if not project or not thread_id:
        return None
    msg_id = q.get("posted_msg", "")
    href = ""
    if decisions._is_addressable_id(project) and decisions._is_addressable_id(thread_id):
        href = decisions._thread_page_url(project, thread_id)
        if msg_id and decisions._is_addressable_id(msg_id):
            href += f"#{msg_id}"
    return {
        "project": project,
        "thread": thread_id,
        "msg": msg_id,
        "href": href,
        # STOP: done で送り close しなかったときの 1 行 (固定文面、それ以外は None)。
        "hint": decisions.stop_done_hint(request),
    }


async def _render_list(
    request: Request,
    settings: Settings,
    *,
    state: dict[str, str],
    flash_error: str | None = None,
) -> HTMLResponse:
    context = await collect_cached(settings, fresh=True)
    view = inbox_view(context, **state)
    view["flash_error"] = flash_error
    return templates.TemplateResponse(
        request, "partials/inbox_list.html", view,
        headers={"Cache-Control": _NO_STORE},
    )


@router.get("/dashboard/decisions/_board", response_class=HTMLResponse)
async def board_fragment(request: Request) -> HTMLResponse:
    """一覧 (HTMX の poll 先)。タブと絞り込みは query で受ける。

    ``_board`` は 1 セグメント ∴ 判断ページの
    ``/dashboard/decisions/{project}/{thread_id}`` (2 セグメント) とは
    衝突しない。
    """
    return await _render_list(request, get_settings(), state=_state(request))


@router.get("/dashboard/decisions/_item", response_class=HTMLResponse)
async def board_item(request: Request, key: str = "") -> HTMLResponse:
    """詳細ペイン 1 件。**poll しない** ——— 書きかけの補足が消えるため。"""
    settings = get_settings()
    context = await collect_cached(settings)
    item = find_item(context, key) if key else None
    detail = await build_item_detail(item, settings=settings) if item else None
    context: dict[str, Any] = {
        "item": item,
        "requested_key": key,
        "d": detail,
        "lane_choices": INBOX_TABS[:3],
    }
    if detail and detail.get("judgement"):
        # 判断 UI の部品 (partials/decision_judgement.html) は判断ページと同じく
        # context の最上位の名前 (project / material / choice_options …) を読む。
        # 名前は上の 4 つと重ならない。
        context.update(detail["judgement"])
    return templates.TemplateResponse(
        request,
        "partials/inbox_detail.html",
        context,
        headers={"Cache-Control": _NO_STORE},
    )


async def build_item_detail(
    item: Card | DoneCard, *, settings: Settings
) -> dict[str, Any]:
    """詳細ペインの中身。

    **判断待ちの判断は、判断ページと同じ中身を出す** (Takahito 2026-12-06:
    「右側に出る判断詳細は独立した判断ページと同じ内容にして」)。中身は
    ``decisions.build_judgement_context`` が組み、テンプレートも同じ部品
    (``partials/decision_judgement.html``) を描く ∴ 2 つの画面が同じ判断に
    違う中身 (簡潔版の有無・比較表・未確定事項・推奨の理由…) を出さない。

    それ以外 (人の番でない・閉じた・読めない・deploy 承認など) はこれまで
    どおり短い案内だけ。取れないものは出さない (推測で埋めない):

    - 材料が新鮮でない・無い → 「聞かれていること」を出さない
    - スレッドが読めない → フォームを出さず、判断ページと chatroom へ案内
    """
    out: dict[str, Any] = {
        "done": isinstance(item, DoneCard),
        "thread_ui_url": None,
        "msg_id": getattr(item, "head_msg_id", None),
        "question": "",
        "question_heading": "聞かれていること",
        # 人手タスクで材料に作業の説明が付いているとき。判断ページには出ない
        # 欄なので、判断 UI の上に別に置く (落とすと読めなくなる)。
        "operator_task": "",
        "form_note": "",
        "fetch_error": "",
        # 判断 UI の context (``decisions.build_judgement_context``)。人の番の
        # 判断のときだけ入る。
        "judgement": None,
    }
    project, thread_id = item.project, item.thread_id
    if project and thread_id and decisions._is_addressable_id(str(project)) and (
        decisions._is_addressable_id(str(thread_id))
    ):
        out["thread_ui_url"] = decisions._thread_page_url(str(project), str(thread_id))
    if isinstance(item, DoneCard):
        out["question_heading"] = "やることから外れた理由"
        out["question"] = item.reason
        return out
    if item.kind != "decision" or not out["thread_ui_url"]:
        # deploy 承認・Summon・PR の merge は、操作の場所が別にある
        # (題名のリンク)。ここで判断フォームを出すと、押しても効かない。
        out["form_note"] = "この項目の操作はリンク先で行います。"
        return out

    adapter = chatroom_tools._adapter()
    try:
        try:
            result = await adapter.get_thread(
                project=str(project), thread_id=str(thread_id), mode="full"
            )
        except Exception as e:  # noqa: BLE001
            result = {"error_type": "Unreachable", "error": str(e)}
    finally:
        await adapter.close()
    if decisions._is_error(result):
        out["fetch_error"] = (
            f"スレッドを読めませんでした（{result.get('error_type', '?')}: "
            f"{result.get('error', '')}）。判断ページか chatroom で開いてください。"
        )
        return out

    messages = result.get("messages") or []
    thread_meta = result.get("thread") or {}
    head = decisions._head_msg_id_from_thread(thread_meta)
    out["msg_id"] = head or out["msg_id"]
    material, _ok = await decisions._load_material(str(project), str(thread_id))
    fresh = decisions._classify_judgement_state(material, head) == "fresh"
    if fresh and material:
        out["question"] = str(material.get("question") or "")
        if item.ask == ASK_OPERATOR_WORK and material.get("operator_task"):
            out["operator_task"] = str(material.get("operator_task") or "")

    write_state = decisions._thread_write_state(thread_meta)
    if not messages or write_state != "open":
        out["form_note"] = (
            "このスレッドは閉じています。" if write_state == "closed"
            else "このスレッドの状態を判定できないため、投稿フォームを出していません。"
        )
        return out
    if not await decisions._is_waiting_on_the_human(
        str(project), str(thread_id), messages, thread_meta
    ):
        out["form_note"] = (
            "いまは人の番ではないようです（判断ページで経緯を確認できます）。"
        )
        return out

    out["judgement"] = await decisions.build_judgement_context(
        project=str(project),
        thread_id=str(thread_id),
        thread_ui_url=out["thread_ui_url"],
        messages=messages,
        thread_meta=thread_meta,
        # 上で「聞かれていること」「頼まれている作業」を出したのと同じ材料。
        # 読み直すと、間で差し替わったとき古い説明と新しい選択肢が並ぶ。
        material=material,
    )
    return out


@router.post("/dashboard/decisions/_lane", response_class=HTMLResponse)
async def board_set_lane(
    request: Request,
    item_key: str = Form(...),
    lane: str = Form(...),
    fingerprint: str = Form(""),
    tab: str = Form("new"),
    type: str = Form(""),  # noqa: A002 - ワイヤ名
    project: str = Form(""),
    sel: str = Form(""),
) -> HTMLResponse:
    """項目の状態 (未対応 / 対応中 / 保留) を変えて、一覧を描き直す。

    **完了 (``done``) は受け付けない。** 受け付ければ「実際には誰も
    答えていないのに完了にある項目」が作れてしまい、この受信箱が信用
    できるという性質がそこで終わる。完了は live 集合から落ちたことの
    言い換えでしかない (module docstring)。

    ``actor`` は tailnet の identity を **記録として** 残すだけで、認可
    ではない。状態は僕用の付箋で、書けても壊れるものが無い。CSRF だけは
    既存の判定を使う。
    """
    settings = get_settings()
    error: str | None = None

    if identity.cross_site(request):
        error = "別サイトからの操作は受け付けません"
    elif lane not in LANES:
        # done はここに来る。名指しで理由を返す (黙って弾かない)。
        error = (
            "完了には手で移せません。"
            "決裁・承認が実際に起きたときだけ移ります。"
            if lane == DONE_COLUMN[0]
            else f"知らない状態です: {lane!r}"
        )
    else:
        store = BoardLaneStore(db_path=settings.db_path)
        try:
            await store.set_lane(
                item_key=item_key,
                lane=lane,
                fingerprint=fingerprint or None,
                actor=_actor(request),
            )
        except Exception as e:  # noqa: BLE001 - 一覧は描いたまま失敗を見せる
            logger.warning(
                "board: lane write failed", item_key=item_key, lane=lane, error=str(e)
            )
            error = f"状態を保存できませんでした ({e})"

    state = {"tab": tab, "type_": type, "project": project, "selected": sel}
    response = await _render_list(request, settings, state=state, flash_error=error)
    if error is None:
        # 詳細ペインは poll しない ∴ 状態の表示を描き直す合図だけ送る。
        response.headers["HX-Trigger"] = "inbox-detail-refresh"
    return response


__all__ = [
    "router",
    "collect",
    "collect_cached",
    "inbox_view",
    "read_loop_rows",
    "Card",
    "CardLink",
    "DoneCard",
    "INBOX_TABS",
    "INBOX_TYPES",
    "DONE_COLUMN",
]
