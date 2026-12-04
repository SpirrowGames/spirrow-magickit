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
from datetime import datetime, timedelta, timezone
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
from magickit.core.stop_ledger import StopLedgerStore
from magickit.core.stop_ledger_watch import is_stale
from magickit.deploy import records
from magickit.mcp.disposition import KIND_BLOCKED_ON, KIND_DONE
from magickit.mcp.pr_gate_ledger import (
    PR_GATE_THREAD_OWNER,
    PR_GATE_THREAD_TAG,
    parse_pr_ref,
)
from magickit.utils.logging import get_logger
from magickit.web import decisions, identity, ops
from magickit.web.deps import parse_ts, templates

logger = get_logger(__name__)

router = APIRouter(tags=["board"])

#: 判断ページと同じ (302 の永久キャッシュを防ぐ趣旨をそのまま引き継ぐ)。
_NO_STORE = "no-store, must-revalidate"

#: 動かせる列 (id, 見出し, 見出しの下の 1 行)。順序がそのまま板の左右。
LANE_COLUMNS = (
    ("new", "新着", "まだ手を付けていないもの"),
    ("doing", "対応中", "自分で「今やっている」と置いたもの"),
    ("parked", "保留", "見たうえで後回しにしたもの"),
)

#: 完了列。lane 値ではない — live 集合から落ちたことの言い換え。
DONE_COLUMN = ("done", "完了", "board から落ちたもの（理由は各カードに）")

#: カード種別の見出しバッジ。
KIND_LABELS = {
    "decision": "判断",
    "deploy": "承認",
    "loop": "ループ",
    "merge": "マージ",
    "summon": "Summon",
}

#: 列の中の並び。deploy を先頭に固定するのは、承認待ちだけが「本番が
#: 止まって待っている」種類だから。同種の中は待たせている順 (古い順)。
#: マージ は判断より下: 判断は「今の 1 手」で、マージは「あと 1 手で
#: 終わる状態が溜まっているかどうか」という別の質量。
#: Summon はさらに上 (-1): 立っている間、プロジェクトのループが丸ごと
#: 止まっていて、解除できるのは人だけ。
_KIND_ORDER = {"summon": -1, "deploy": 0, "decision": 1, "merge": 2, "loop": 3}

#: 判断カードが「何を頼んでいるか」。``kind`` は ``"decision"`` のまま
#: (key / lane 行 / 完了列の理由づけを共有する) で、変わるのはバッジと
#: 並び順だけ。値は mindwire ``parked_lane`` の lane 名と同じ綴りだが、
#: mindwire の値はここに直接は入らない (:func:`_decision_ask` が写す)。
ASK_DECISION = "decision"
ASK_OPERATOR_WORK = "operator_work"
ASK_MISROUTE = "misroute"

#: ``ask`` ごとのバッジ。``decision`` は ``KIND_LABELS["decision"]`` と同じ語。
ASK_LABELS = {
    ASK_DECISION: KIND_LABELS["decision"],
    ASK_OPERATOR_WORK: "作業",
    ASK_MISROUTE: "宛先誤り",
}

#: 並び順。判断は現行のまま (deploy の次)、operator 作業はマージの下、
#: 宛先誤りは一番下 (ループよりも下)。``_KIND_ORDER`` と同じ軸に載せる
#: ので整数の間に入れる (merge=2 < 2.5 < loop=3 < 4)。
_ASK_ORDER = {
    ASK_DECISION: float(_KIND_ORDER["decision"]),
    ASK_OPERATOR_WORK: 2.5,
    ASK_MISROUTE: 4.0,
}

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
    2. ``parked_lane`` が ``operator_work`` / ``misroute`` → その ask。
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
    if token in (ASK_OPERATOR_WORK, ASK_MISROUTE):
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


#: ループ状態のうち「僕が動かさないと進まない」もの。``unmanaged`` は
#: 板に出さない: conductor が居ないプロジェクト (古い scratch 等) が
#: 恒久的にカードとして居座り、板の意味を薄める。
_LOOP_ON_BOARD = ("held", "stalled")


#: GitHub の PR ページ。``parse_pr_ref`` が返した参照からだけ作る。
_PR_URL = "https://github.com/{owner}/{repo}/pull/{number}"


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

    @property
    def kind_label(self) -> str:
        return KIND_LABELS.get(self.kind, self.kind)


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
                        href=f"/ui/projects/{project}/threads/{thread_id}",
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
    """HOLD / 停止疑いのプロジェクトを 1 枚ずつ。

    判定は稼働状況ページの ``ops.classify`` をそのまま呼ぶ。あちらが
    読む field (``observed_at`` / ``last_activity_at`` / ``desired`` /
    ``configured`` / ``control_error``) は summary + control で全部
    揃うので、event と digest の取得 (あちらの N+1 の重い側) は要らない
    ——— 板は「何を話しているか」ではなく「誰が僕を待っているか」の板。
    """
    rows: list[ops.ProjectOps] = []
    for entry in summaries:
        by_status = entry.get("threads_by_status") or {}
        rows.append(
            ops.ProjectOps(
                project=str(entry.get("project", "")),
                open_threads=ops._open_count(by_status),
                awaiting=int(by_status.get("awaiting_reply", 0) or 0),
                gated=int(entry.get("gated_thread_count", 0) or 0),
                last_activity_at=parse_ts(entry.get("last_activity_at")),
            )
        )

    controls = await asyncio.gather(
        *(adapter.get_loop_control(project=row.project) for row in rows),
        return_exceptions=True,
    )
    #: 読めた control だけ。読めなかった project は Summon の有無も判らない
    #: ∴ カードを作らない (ループのほうのカードが「読めない」を言う)。
    summon_controls: list[tuple[str, dict[str, Any]]] = []
    for row, control in zip(rows, controls):
        if isinstance(control, BaseException) or ops._is_error(control):
            row.control_error = (
                str(control)
                if isinstance(control, BaseException)
                else str(control.get("error", "control read failed"))
            )
        elif isinstance(control, dict) and "desired_state" in control:
            row.desired = control.get("desired_state")
            row.desired_actor = control.get("desired_actor")
            row.configured = bool(control.get("configured"))
            row.observed = control.get("observed_state")
            row.observed_at = parse_ts(control.get("observed_at"))
            summon_controls.append((row.project, control))
        else:
            row.control_error = "conclair が control を返しませんでした"

    await _collect_summons(adapter, summon_controls, live, now=now)

    stall_seconds = settings.ops_stall_minutes * 60
    for row in rows:
        ops.classify(row, stall_seconds=stall_seconds, now=now)
        if row.status not in _LOOP_ON_BOARD:
            continue
        if row.status == "held":
            note = "HOLD で止めてあります。RESUME しない限り進みません。"
            detail = f"設定 {row.desired_actor or '不明'}"
        else:
            note = (
                f"{settings.ops_stall_minutes} 分以上動きがありません。"
                "長いターンの途中でも同じに見えます。"
            )
            detail = row.blocked_note or ""
        # 状態は副題に置き、title は project 名だけにする。両方に入れると
        # カード 1 枚で同じ語を 2 回読ませることになり、板の走査が遅くなる。
        detail = f"{row.status_label}{' · ' + detail if detail else ''}"
        live.cards.append(
            Card(
                key=f"loop:{row.project}",
                kind="loop",
                title=row.project,
                href="/dashboard",
                since=row.heartbeat_at,
                note=note,
                note_full=note,
                project=row.project,
                detail=detail,
                # 題名は /dashboard (RESUME の場所)。何を言ったきり止まって
                # いるのかは chatroom にしかないので、そこへも 1 本。
                links=[
                    CardLink(
                        href=f"/ui/projects/{row.project}/threads",
                        label="チャットルーム",
                        title=f"{row.project} のスレッド一覧",
                    )
                ],
                fingerprint=f"{row.status}:{row.desired or ''}",
            )
        )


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
                    href=f"/ui/projects/{project}/threads",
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
            href=f"/ui/projects/{project}/threads/{thread_id}",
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

    if kind == "merge":
        # マージ カードは PR が MERGED / CLOSED になれば live 集合から
        # 落ちる。理由は GitHub に残るので board 側で断定しない ——— 「PR
        # を触ったんでしょう？」を勝手に書くのはこの module の禁じ手。
        return "PR が open でなくなりました（MERGED / CLOSED / 一覧から外れました）"

    return "板から外れました（理由は確認できていません）"


# --- 人待ち (parked index) ------------------------------------------------
#
# T-board-parked-index-intake-and-human-wait-sections (Bohr msg-1820 §2 /
# v2 msg-1822)。カンバンとは別の一覧欄で、**カードにはしない**: カードに
# すると lane-store / 完了列 / fingerprint に数十行が流れ込み、材料のある
# 1 本は既存の判断カードと二重になる。
#
# 中身は mindwire が ``PUT /v1/decisions/{project}/parked`` で置いた集合
# そのもの。magickit は ``NEXT:`` を読み直さず、lane の振り分けは
# :func:`_decision_ask` を呼ぶ (D7 の不変条件を 2 箇所で実装しない)。

#: 欄の頭に固定で出す範囲の注記。
PARKED_SCOPE_NOTE = (
    "一覧の範囲: sweep の対象（sweep.json と refused intake）。"
    "sweep.json に無いスレッドは対象外"
)

#: lane → 欄の見出し。並びがそのまま表示順。
PARKED_GROUPS = (
    (ASK_DECISION, "判断待ち"),
    (ASK_OPERATOR_WORK, "人手作業"),
    (ASK_MISROUTE, "宛先要確認"),
)

PARKED_STALE_BAND = "同期が止まっている。一覧は古い可能性あり"


@dataclass
class ParkedRow:
    """人待ち欄の 1 行。"""

    thread_id: str
    title: str
    href: str
    last_msg_at: datetime | None
    last_msg_at_raw: str | None
    #: 副題 (protocol 違反 / 知らない lane の token)。
    detail: str = ""
    #: 「判断待ち」の行だけが持つ材料の有無 (``True`` / ``False``)。
    #: 他の lane では ``None`` (材料の表示を付けない)。
    has_material: bool | None = None
    material_href: str | None = None
    #: 既存の判断カードが板に出ているか (材料ありのときだけ意味を持つ)。
    has_card: bool = False


@dataclass
class ParkedGroup:
    ask: str
    label: str
    rows: list[ParkedRow] = field(default_factory=list)


@dataclass
class ParkedProject:
    project: str
    #: 一度も受信していない (``False``) なら件数も欄も出さない。
    synced: bool
    received_at: datetime | None = None
    stale: bool = False
    total: int = 0
    groups: list[ParkedGroup] = field(default_factory=list)
    #: 受信済みだが Conclair の project 一覧に無い。
    not_in_conclair: bool = False


def _parked_row_sort_key(row: ParkedRow) -> tuple[float, str]:
    # 待たせている順 (古いものが上)、時刻の無いものは末尾 (_sort_key と同じ考え)。
    age = row.last_msg_at.timestamp() if row.last_msg_at else float("inf")
    return (age, row.thread_id)


def _build_parked(
    snapshot: dict[str, dict[str, Any]] | None,
    *,
    known_projects: list[str] | None,
    materials: list[dict[str, Any]],
    live: _Live,
    now: datetime,
) -> list[ParkedProject]:
    """snapshot (1 文で読んだもの) → project ごとの欄。

    ``known_projects`` は Conclair の project 一覧 (Einstein msg-10171: 未同期は
    受信済み index からは作れない)。``None`` は「読めなかった」で、そのときは
    受信済みの project だけを出す (未同期の判定はできない)。
    """
    snapshot = snapshot or {}
    material_by_key = {
        (str(m.get("project") or ""), str(m.get("thread_id") or "")): m
        for m in materials
    }
    card_keys = {card.key for card in live.cards}
    known = set(known_projects or [])
    names = sorted(set(snapshot) | known)

    out: list[ParkedProject] = []
    for project in names:
        entry = snapshot.get(project)
        if entry is None:
            out.append(ParkedProject(project=project, synced=False))
            continue
        received_at = parse_ts(entry.get("received_at"))
        stale_after = entry.get("stale_after_seconds")
        stale = (
            received_at is not None
            and isinstance(stale_after, int)
            and (now - received_at).total_seconds() > stale_after
        )
        groups = {ask: ParkedGroup(ask=ask, label=label) for ask, label in PARKED_GROUPS}
        for raw in entry.get("rows") or []:
            thread_id = str(raw.get("thread_id") or "")
            ask, ask_detail = _decision_ask(
                {
                    "parked_lane": raw.get("lane"),
                    "protocol_violation": raw.get("protocol_violation"),
                }
            )
            thread = live.threads.get((project, thread_id))
            # The PUT only admits ids the destinations can represent
            # ([A-Za-z0-9._-]+, not "." / "..": decisions._is_addressable_id),
            # so quote() is a no-op for anything the receiver stored. It stays
            # as the second line for rows that reached the store another way.
            p_seg, t_seg = quote(project, safe=""), quote(thread_id, safe="")
            row = ParkedRow(
                thread_id=thread_id,
                title=str((thread or {}).get("title") or thread_id),
                href=f"/ui/projects/{p_seg}/threads/{t_seg}",
                last_msg_at=parse_ts(raw.get("last_msg_at")),
                last_msg_at_raw=raw.get("last_msg_at"),
                detail=ask_detail,
            )
            if ask == ASK_DECISION:
                material = material_by_key.get((project, thread_id))
                # 完全一致 (project, thread_id, head_msg_id) だけが「材料あり」。
                # head が進んでいれば古い head の材料は付けない (M1)。
                matched = (
                    material is not None
                    and str(material.get("head_msg_id") or "")
                    == str(raw.get("head_msg_id") or "")
                )
                row.has_material = matched
                if matched:
                    row.material_href = f"/dashboard/decisions/{p_seg}/{t_seg}"
                    row.has_card = f"decision:{project}:{thread_id}" in card_keys
            groups[ask].rows.append(row)
        for group in groups.values():
            group.rows.sort(key=_parked_row_sort_key)
        out.append(
            ParkedProject(
                project=project,
                synced=True,
                received_at=received_at,
                stale=stale,
                total=sum(len(g.rows) for g in groups.values()),
                groups=list(groups.values()),
                not_in_conclair=known_projects is not None and project not in known,
            )
        )
    return out


async def _collect_parked(
    settings: Settings,
    *,
    known_projects: list[str] | None,
    materials: list[dict[str, Any]],
    live: _Live,
    now: datetime,
) -> dict[str, Any]:
    """人待ち欄の context。store が読めなければ ``error`` を立てる (0 に見せない)。"""
    try:
        snapshot = await ParkedIndexStore(db_path=settings.db_path).read_snapshot()
    except Exception as e:  # noqa: BLE001 - 欄だけ「読めません」にする
        logger.warning("board: parked index unreadable", error=str(e))
        live.notices.append(f"人待ちの一覧が読めません ({e})")
        return {"error": str(e), "projects": [], "scope_note": PARKED_SCOPE_NOTE}
    if known_projects is None:
        live.notices.append(
            "conclair が読めないため、人待ちの一覧で未同期の project を判定できません"
            "（受信済みの project だけを出しています）"
        )
    projects = _build_parked(
        snapshot,
        known_projects=known_projects,
        materials=materials,
        live=live,
        now=now,
    )
    return {
        "error": None,
        "projects": projects,
        "scope_note": PARKED_SCOPE_NOTE,
        "stale_band": PARKED_STALE_BAND,
        "total": sum(p.total for p in projects if p.synced),
    }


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


async def _collect_stops(settings: Settings, *, live: _Live, now: datetime) -> dict[str, Any]:
    """停止欄の context。store が読めなければ ``error`` を立てる (0 に見せない)。"""
    try:
        snapshot = await StopLedgerStore(db_path=settings.db_path).read_snapshot()
    except Exception as e:  # noqa: BLE001 - 欄だけ「読めません」にする
        logger.warning("board: stop ledger unreadable", error=str(e))
        live.notices.append(f"停止の一覧が読めません ({e})")
        return {"error": str(e), "hosts": [], "total": None}
    hosts = _build_stops(snapshot, now=now)
    return {
        "error": None,
        "hosts": hosts,
        "total": sum(h.total for h in hosts),
        "never_reported": STOPS_NEVER_REPORTED,
    }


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
    """板 1 枚ぶんの context を作る。

    **GET なのに書く**: live なカードは毎回 ``touch_seen`` される。完了列
    は「消えた項目」の列で、消えた後に控えることは原理的にできない
    (:mod:`magickit.core.board_lanes` の docstring)。書き込みは冪等な
    UPSERT で、失敗しても板は描く ——— 完了列が欠けるのは、板全体が
    出ないことより遥かに軽い。
    """
    now = now or datetime.now(timezone.utc)
    live = _Live()

    material_store = DecisionMaterialStore(db_path=settings.db_path)
    lane_store = BoardLaneStore(db_path=settings.db_path)

    try:
        materials = await material_store.list_materials()
    except Exception as e:  # noqa: BLE001
        logger.warning("board: material store unreadable", error=str(e))
        materials = []
        live.notices.append(f"判断材料が読めません ({e})")

    # Conclair に依存しない列を先に。chatroom が落ちていても承認待ちは出る。
    _collect_deploys(live)

    adapter = ChatroomAdapter(
        base_url=settings.conclair_url, timeout=settings.conclair_timeout
    )
    #: 人待ち欄の未同期判定の基準 (Conclair の project 一覧)。``None`` = 読めなかった。
    known_projects: list[str] | None = None
    try:
        try:
            summaries = await adapter.list_project_summaries()
        except Exception as e:  # noqa: BLE001
            summaries = {"error_type": "Unreachable", "error": str(e)}

        if ops._is_error(summaries) or "items" not in summaries:
            detail = (
                summaries.get("error", "")
                if isinstance(summaries, dict)
                else ""
            )
            live.notices.append(
                "conclair が読めないため、判断待ちと停止ループを判定できません"
                + (f" ({detail})" if detail else "")
            )
        else:
            known_projects = sorted(
                {
                    str(item.get("project"))
                    for item in summaries["items"]
                    if isinstance(item, dict) and item.get("project")
                }
            )
            await asyncio.gather(
                _collect_decisions(adapter, materials, live),
                _collect_loops(
                    adapter, summaries["items"], live, settings=settings, now=now
                ),
            )
        # マージ lane runs after decisions so it can reuse the ledger
        # threads decisions already listed (avoids re-fetching per project).
        # A separate try/except so a GitHub outage does not blank the
        # decision / loop lanes that had already succeeded.
        # Off by default: the PR list carries merge waits (``board_merge_lane_enabled``).
        try:
            if settings.board_merge_lane_enabled:
                await _collect_merges(adapter, live, settings=settings, now=now)
        except Exception as e:  # noqa: BLE001 - lane を落とすだけ
            logger.warning("board: merge lane failed", error=str(e))
            live.notices.append(f"マージ待ち PR が読めません ({e})")
    finally:
        await adapter.close()

    # カードが出揃ってから (「カードあり」の照合に live.cards を使う)。
    parked = await _collect_parked(
        settings,
        known_projects=known_projects,
        materials=materials,
        live=live,
        now=now,
    )

    # 停止欄は Conclair に依存しない (ローカルの SQLite だけ)。
    stops = await _collect_stops(settings, live=live, now=now)

    live.cards.sort(key=_sort_key)

    # lane を貼る。行が無いカードは new のまま (既定は行の不在で表す)。
    try:
        lanes = await lane_store.read_lanes()
    except Exception as e:  # noqa: BLE001 - lane が読めなくても板は出す
        logger.warning("board: lane store unreadable", error=str(e))
        lanes = {}
        live.notices.append(f"列の記録が読めません。全部を新着として表示します ({e})")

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

    columns = {lane: [] for lane, _, _ in LANE_COLUMNS}
    for card in live.cards:
        columns[card.lane].append(card)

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
        done_error: str | None = None
    except Exception as e:  # noqa: BLE001 - 完了列だけ諦める
        logger.warning("board: seen store unusable", error=str(e))
        gone, done_error = [], str(e)

    done = [
        DoneCard(
            key=str(row.get("item_key")),
            kind=str(row.get("kind") or ""),
            title=str(row.get("title") or row.get("item_key")),
            href=str(row.get("href") or "#"),
            last_seen_at=parse_ts(row.get("last_seen_at")),
            reason=_gone_reason(row, live),
        )
        for row in gone
    ]

    return {
        "columns": columns,
        "lane_columns": LANE_COLUMNS,
        "done_column": DONE_COLUMN,
        "done": done,
        "done_error": done_error,
        "done_days": settings.board_done_days,
        "notices": live.notices,
        "parked": parked,
        "stops": stops,
        "total": len(live.cards),
        "checked_at": now,
        "stall_minutes": settings.ops_stall_minutes,
        "flash_error": None,
    }


# --- routes ----------------------------------------------------------------


@router.get("/dashboard/decisions", response_class=HTMLResponse)
async def board_page(request: Request) -> HTMLResponse:
    """板そのもの。中身は下の fragment が運ぶ。

    URL は据え置き。ここは 302 の置き石だった (「増分 3 で本物の一覧に
    差し替える」) ので、判断待ちを見に来た人の着地点がそのまま板になる。
    """
    settings = get_settings()
    return templates.TemplateResponse(
        request,
        "board.html",
        {
            "active_page": "board",
            "done_days": settings.board_done_days,
            "ui_poll_seconds": settings.board_ui_poll_seconds,
        },
        headers={"Cache-Control": _NO_STORE},
    )


@router.get("/dashboard/decisions/_board", response_class=HTMLResponse)
async def board_fragment(request: Request) -> HTMLResponse:
    """列 4 本 (HTMX の poll 先)。

    ``_board`` は 1 セグメント ∴ 判断ページの
    ``/dashboard/decisions/{project}/{thread_id}`` (2 セグメント) とは
    衝突しない。
    """
    context = await collect(get_settings())
    return templates.TemplateResponse(
        request, "partials/board_columns.html", context,
        headers={"Cache-Control": _NO_STORE},
    )


@router.post("/dashboard/decisions/_lane", response_class=HTMLResponse)
async def board_set_lane(
    request: Request,
    item_key: str = Form(...),
    lane: str = Form(...),
    fingerprint: str = Form(""),
) -> HTMLResponse:
    """カードを列に置いて、板を描き直す。

    **完了 (``done``) は受け付けない。** 受け付ければ「実際には誰も
    答えていないのに完了列にあるカード」が作れてしまい、この板が信用
    できるという性質がそこで終わる。完了は live 集合から落ちたことの
    言い換えでしかない (module docstring)。

    描き直す対象は 1 枚ではなく板全体: 移動はカードを別の列へ動かす操作
    なので、その場で差し替えると次の poll まで元の列に残る。

    ``actor`` は tailnet の identity を **記録として** 残すだけで、認可
    ではない。lane は僕用の付箋で、書けても壊れるものが無い ∴ deploy
    承認のような allowlist は置かない。CSRF だけは既存の判定を使う ———
    他所のページから飛んでくる POST に意味は無いので、通す理由が無い。
    """
    settings = get_settings()
    error: str | None = None

    if identity.cross_site(request):
        error = "別サイトからの操作は受け付けません"
    elif lane not in LANES:
        # done はここに来る。名指しで理由を返す (黙って弾かない)。
        error = (
            "完了列にはドラッグで置けません。"
            "決裁・承認・RESUME が実際に起きたときだけ移ります。"
            if lane == DONE_COLUMN[0]
            else f"知らない列です: {lane!r}"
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
        except Exception as e:  # noqa: BLE001 - 板は描いたまま失敗を見せる
            logger.warning(
                "board: lane write failed", item_key=item_key, lane=lane, error=str(e)
            )
            error = f"列を保存できませんでした ({e})"

    context = await collect(settings)
    context["flash_error"] = error
    return templates.TemplateResponse(
        request, "partials/board_columns.html", context,
        headers={"Cache-Control": _NO_STORE},
    )


__all__ = [
    "router",
    "collect",
    "Card",
    "CardLink",
    "DoneCard",
    "LANE_COLUMNS",
    "DONE_COLUMN",
]
