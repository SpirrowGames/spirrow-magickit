r"""ラベルの集計画面と根本対応の台帳 — A-4 / A-5 (A2).

thread: spirrow-magickit ``T-human-work-labels-and-discretion-precedents``。
正本: Bohr 設計 v1 (msg-2312) の A-4/A-5、v2 (msg-2314) の A-5 改 / A-4 改、
v3 (msg-2316) の A-5 改 2、A2 の lane の決め方 (msg-2385)。Einstein の go は
msg-2317 と、msg-2385 への支持 (A2 の lane)。

集計の単位 — カード
-------------------

カードは ``decision_material_heads`` の 1 行 ``(project, thread_id, head_msg_id)``
(設計 v2 A-5 改)。

- **到達の週**: ``first_seen_at`` を JST にし、月曜始まりの週。
- **lane** (msg-2385): その heads 行に**保存された値だけ**で決める
  (:func:`card_lane`)。今の材料も messages も見ない: 今の材料を更新しても、
  過去の週の分類と件数は変わらない
  (``tests/unit/test_label_stats.py::test_current_material_does_not_move_past_weeks``)。
  ``parked_lane`` が NULL の行は「lane 不明」として別に数え、補完しない。
  ラベルを書くときの fail-closed (判定できなければ人手タスクとして cause を
  必須にする、#163 の ``_card_lane``) は書き込みの検査で効く。集計はそれを
  呼ばない。
- **route**: heads 行から #159 の規則 2〜7 (``_route_from_head``)。規則 1
  (``next_human``) は target の本文を要るので、集計では使わない。ラベルの
  ``route_at_save`` とこの route が違う件は、件数だけ別に出す。
- **ラベル**: イベント ``(project, thread_id, target, COALESCE(anchor, target))``
  を ``anchor = head_msg_id`` でカードに結ぶ。1 枚に複数のイベントがあれば、
  分母には 1 回だけ数え、表には current 行の ``id`` が最大のイベントだけを使う
  (代表のイベント)。複数あったカードの件数も出す。
- **head の無いラベル**: 主な表に入れず、``labeled_at`` の週ごとの別の表に出す。
  主な表は、heads 表に最初の行がある週から始める。

**この方式で残る差** (msg-2385): relay の停止があると、ラベルの付いた target の
heads 行と、``operator_work`` を持つ relay head の heads 行が、別々のカード
として数えられる。target の行の lane は自分に保存された値のまま。行どうしを
突き合わせて補完すると今の messages を見ることになり、過去の週が今の状態で
動く (msg-2384 の指摘と同じ問題) ∴ 補完しない。

cause の読み方 (設計 v1 A-2/A-3)
---------------------------------

代表のイベントの current 行の ``cause``。NULL は 2 つに分ける:

- ``pre_cause``: ``actor_via`` も NULL の行。A1 (#163) は ``cause`` と
  ``actor_via`` を同時に入れ、それ以後の書き込みは必ず ``actor_via`` を持つ
  ので、これは列の導入前の行。
- ``unrecorded``: それ以外の NULL (任意だった ``next_human``、``cleared``)。

「効いた」の判定 (設計 v3 A-5 改 2)
------------------------------------

W0 は deploy の日付を含む週、基準期間は W-4〜W-1。上から順に見て最初に
当たったものが結果 (:func:`judge`)。「効いた」という値は無い。

1. W2 の終わり (JST) がまだ来ていない → 観測中
2. 基準期間の対象カードの合計が 0 → 判定不能 (基準なし)
3. W1 か W2 に対象カードが 1 件以上 → 効かず
4. W1 か W2 に原因不明カードが 1 件以上 → 暫定 (原因不明あり)
5. それ以外 → 対象件数ゼロ (2 週)。収集が続いていたかは確かめていない

- 対象カード: route が台帳の ``routes`` (空なら全 route) に入り、代表の
  イベントの cause が台帳の ``causes`` に入るもの。
- 原因不明カード: route が ``routes`` に入り、current のラベルが無いか、
  cause が NULL のもの。

台帳 (A-4)
----------

書く入口はダッシュボード (この module の POST) と OAuth 版の MCP
(:mod:`magickit.mcp.tools.remediation_ledger`) だけ。ループ用の MCP には読む
tool も出さない。deploy の日付は ``deploy_request_id`` があれば Deploy の記録の
succeeded の時刻から読み (``deploy_record``)、無ければ手入力 (``manual``)。
"""

from __future__ import annotations

import functools
from dataclasses import dataclass, field
from datetime import date, datetime, timedelta, timezone
from typing import Annotated, Any

from fastapi import APIRouter, Form, Request
from fastapi.responses import HTMLResponse, Response

from magickit.config import get_settings
from magickit.core import remediation_ledger as ledger_core
from magickit.core.remediation_ledger import RemediationLedgerStore
from magickit.utils.logging import get_logger
from magickit.web import decisions as decisions_module
from magickit.web import escalation_labels as el
from magickit.web.deps import templates

logger = get_logger(__name__)

router = APIRouter(tags=["label-stats"])

JST = timezone(timedelta(hours=9))

#: 集計の lane (msg-2385)。``parked_lane`` の知らない値は、分母では判断に
#: 1 回だけ数え、到達件数の表ではその値の名前のまま出す (Einstein の go)。
LANE_DECISION = "decision"
LANE_OPERATOR_WORK = "operator_work"
LANE_UNKNOWN = "unknown"
_STORED_LANES = frozenset({"operator_work", "misroute", "merge_wait"})
#: 分母の列の順。
DENOMINATOR_LANES: tuple[str, ...] = (
    LANE_DECISION, LANE_OPERATOR_WORK, "misroute", "merge_wait", LANE_UNKNOWN,
)
LANE_DISPLAY: dict[str, str] = {
    LANE_DECISION: "判断",
    LANE_OPERATOR_WORK: "人手タスク",
    "misroute": "宛先違い",
    "merge_wait": "merge 待ち",
    LANE_UNKNOWN: "lane 不明",
}

#: cause が NULL の行の読み方 (設計 v1 A-2/A-3)。
CAUSE_PRE = "pre_cause"
CAUSE_UNRECORDED = "unrecorded"
#: 主な表で「ラベルが無い」カードの cause の欄。
CAUSE_NO_LABEL = "no_label"
LABEL_NO_LABEL = "no_label"

#: 判定の 5 値 (設計 v3 A-5 改 2)。
VERDICT_OBSERVING = "observing"
VERDICT_NO_BASELINE = "no_baseline"
VERDICT_NOT_EFFECTIVE = "not_effective"
VERDICT_PROVISIONAL = "provisional"
VERDICT_ZERO_TWO_WEEKS = "zero_two_weeks"
#: 台帳に deploy の日付が無い (W0 を決められない)。判定の段より前に見る。
VERDICT_NO_DEPLOY_DATE = "no_deploy_date"
VERDICT_DISPLAY: dict[str, str] = {
    VERDICT_OBSERVING: "観測中",
    VERDICT_NO_BASELINE: "判定不能（基準なし）",
    VERDICT_NOT_EFFECTIVE: "効かず",
    VERDICT_PROVISIONAL: "暫定（原因不明あり）",
    VERDICT_ZERO_TWO_WEEKS: "対象件数ゼロ（2 週）",
    VERDICT_NO_DEPLOY_DATE: "判定不能（deploy の日付なし）",
}
#: 5 段目に必ず添える固定の文 (設計 v3)。
ZERO_TWO_WEEKS_NOTICE = (
    "収集が続いていたかは確かめていません。下の project 別の到達件数を見て判断してください"
)
#: 人手タスクの分母についての固定の注記 (設計 v1 A-5)。
OPERATOR_WORK_NOTICE = (
    "人手タスクの分母は、送信側 (mindwire) が人手タスクを送り始める前の週は少なく出ます"
)

#: 判定で並べる週 (W-4〜W2)。
JUDGE_WEEKS: tuple[int, ...] = (-4, -3, -2, -1, 0, 1, 2)

ERR_LEDGER_FIX_REF = "fix_ref_invalid"
ERR_LEDGER_CAUSES = "causes_invalid"
ERR_LEDGER_ROUTES = "routes_invalid"
ERR_LEDGER_STATUS = "status_invalid"
ERR_LEDGER_DEPLOY_DATE = "deploy_date_invalid"
ERR_LEDGER_DEPLOY_UNKNOWN = "deploy_request_unknown"
ERR_LEDGER_DEPLOY_NOT_SUCCEEDED = "deploy_not_succeeded"
ERR_LEDGER_DEPLOY_RANGE = "deploy_date_out_of_range"
ERR_LEDGER_STORE = "store"
LEDGER_ERROR_MESSAGES: dict[str, str] = {
    ERR_LEDGER_FIX_REF: "根本対応は「<project>/<thread_id>」の形で書いてください。",
    ERR_LEDGER_CAUSES: "受け持つ cause を 1 つ以上、決まった値から選んでください。",
    ERR_LEDGER_ROUTES: (
        "route は決まった値から選んでください（next_human は集計のカードに"
        "付かないので選べません）。"
    ),
    ERR_LEDGER_STATUS: "状態は active か retired です。",
    ERR_LEDGER_DEPLOY_DATE: (
        "deploy の日付は、deploy の request ID か、手入力の日付（YYYY-MM-DD）の"
        "どちらか一方だけを書いてください。"
    ),
    ERR_LEDGER_DEPLOY_UNKNOWN: "その deploy の request ID は Deploy の記録にありません。",
    ERR_LEDGER_DEPLOY_NOT_SUCCEEDED: "その deploy はまだ succeeded になっていません。",
    ERR_LEDGER_DEPLOY_RANGE: (
        "その deploy の日付では、判定に使う W-4〜W2 の週が扱える日付の範囲を"
        "はみ出します。"
    ),
    ERR_LEDGER_STORE: "台帳に保存できませんでした (store の例外)。",
}

#: 台帳の ``routes`` に選べる値。集計のカードの route は規則 2〜7 だけで
#: 決まり ``next_human`` を取らない ∴ 選べると決して当たらない台帳ができる。
LEDGER_ROUTE_VALUES: tuple[str, ...] = tuple(
    sorted(r for r in el.ROUTE_VALUES if r != el.ROUTE_NEXT_HUMAN)
)

_NO_STORE = "no-store, must-revalidate"


# ---------------------------------------------------------------------------
# store accessors (tests は関数ごと差し替える)
# ---------------------------------------------------------------------------


@functools.lru_cache(maxsize=1)
def _get_ledger_store() -> RemediationLedgerStore:
    return RemediationLedgerStore(db_path=get_settings().db_path)


def _get_deploy_store() -> Any:
    from magickit.deploy import records

    return records.get_store()


def _now() -> datetime:
    return datetime.now(timezone.utc)


# ---------------------------------------------------------------------------
# 週・lane・カード
# ---------------------------------------------------------------------------


def _parse_ts(value: Any) -> datetime | None:
    if not isinstance(value, str) or not value.strip():
        return None
    try:
        ts = datetime.fromisoformat(value.strip().replace("Z", "+00:00"))
    except ValueError:
        return None
    if ts.tzinfo is None:
        ts = ts.replace(tzinfo=timezone.utc)
    return ts


def week_of(ts: datetime) -> date:
    """JST の月曜始まりの週の月曜の日付。"""
    local = ts.astimezone(JST).date()
    return local - timedelta(days=local.weekday())


def week_end(week: date) -> datetime:
    """その週の終わり (次の月曜 00:00 JST)。"""
    return datetime(week.year, week.month, week.day, tzinfo=JST) + timedelta(days=7)


def card_lane(head: dict[str, Any]) -> tuple[str, str]:
    """``(分母の lane, 到達件数の表の lane)`` を heads 行の保存値だけで決める。

    msg-2385 の 1〜4:

    1. ``protocol_violation`` が真 → 判断
    2. ``parked_lane`` が ``operator_work`` / ``misroute`` / ``merge_wait`` → その値
    3. ``parked_lane`` が NULL (空) → lane 不明。今の材料から埋めない
    4. それ以外 (``decision``、知らない値) → 判断。知らない値は、到達件数の
       表ではその値の名前のまま出す (分母では判断に 1 回だけ数える)

    Pinned by ``tests/unit/test_label_stats.py::test_card_lane_rules``.
    """
    if head.get("protocol_violation") is True:
        return LANE_DECISION, LANE_DECISION
    lane = head.get("parked_lane")
    if not isinstance(lane, str) or not lane.strip():
        return LANE_UNKNOWN, LANE_UNKNOWN
    if lane in _STORED_LANES:
        return lane, lane
    return LANE_DECISION, lane


def _cause_key(row: dict[str, Any] | None) -> str:
    if row is None:
        return CAUSE_NO_LABEL
    cause = row.get("cause")
    if cause:
        return str(cause)
    return CAUSE_PRE if not row.get("actor_via") else CAUSE_UNRECORDED


@dataclass
class Card:
    project: str
    thread_id: str
    head_msg_id: str
    week: date
    lane: str
    lane_display: str
    route: str
    label_row: dict[str, Any] | None = None
    events: int = 0

    @property
    def label(self) -> str:
        return str(self.label_row.get("label")) if self.label_row else LABEL_NO_LABEL

    @property
    def cause(self) -> str:
        return _cause_key(self.label_row)

    @property
    def cause_unknown(self) -> bool:
        """原因不明: current のラベルが無いか、cause が NULL (設計 v3)。"""
        return self.label_row is None or not self.label_row.get("cause")

    @property
    def route_mismatch(self) -> bool:
        if self.label_row is None:
            return False
        saved = self.label_row.get("route_at_save") or el.ROUTE_NEXT_HUMAN
        return saved != self.route


@dataclass
class Cards:
    cards: list[Card] = field(default_factory=list)
    #: head の無い current ラベル。
    headless: list[dict[str, Any]] = field(default_factory=list)
    #: heads 表に最初の行がある週 (無ければ ``None``)。
    first_week: date | None = None


def build_cards(heads: list[dict[str, Any]], labels: list[dict[str, Any]]) -> Cards:
    """heads 行と current ラベル行からカードを作る。どちらも保存値だけを読む。

    ``labels`` は ``EscalationLabelStore.list_labels(history=False)`` の行
    (イベントごとの current)。
    Pinned by ``tests/unit/test_label_stats.py::test_two_events_on_one_card`` /
    ``tests/unit/test_label_stats.py::test_headless_labels_are_separate``.
    """
    by_key: dict[tuple[str, str, str], list[dict[str, Any]]] = {}
    for row in labels:
        anchor = row.get("anchor_msg_id") or row.get("target_msg_id")
        key = (str(row.get("project")), str(row.get("thread_id")), str(anchor))
        by_key.setdefault(key, []).append(row)
    out = Cards()
    seen: set[tuple[str, str, str]] = set()
    for head in heads:
        ts = _parse_ts(head.get("first_seen_at"))
        if ts is None:
            continue
        key = (str(head["project"]), str(head["thread_id"]), str(head["head_msg_id"]))
        seen.add(key)
        lane, lane_display = card_lane(head)
        rows = by_key.get(key, [])
        rep = max(rows, key=lambda r: int(r.get("id") or 0)) if rows else None
        week = week_of(ts)
        out.cards.append(
            Card(
                project=key[0], thread_id=key[1], head_msg_id=key[2], week=week,
                lane=lane, lane_display=lane_display,
                route=el._route_from_head(head), label_row=rep, events=len(rows),
            )
        )
        if out.first_week is None or week < out.first_week:
            out.first_week = week
    for key, rows in by_key.items():
        if key not in seen:
            out.headless.extend(rows)
    return out


# ---------------------------------------------------------------------------
# 週の表
# ---------------------------------------------------------------------------


def _bump(d: dict[str, int], key: str, n: int = 1) -> None:
    d[key] = d.get(key, 0) + n


def weekly_tables(cards: Cards) -> list[dict[str, Any]]:
    """週ごとの表 (新しい週が先)。主な表は heads の最初の週から始まる。

    各週: ``denominator`` (lane 別、``total``)、``unlabeled`` (current の
    ラベルが無いカード)、``by_cause`` / ``by_route_cause`` / ``by_cause_label``
    (ラベルのあるカード)、``multi_event`` (イベントが 2 つ以上のカード)、
    ``route_mismatch`` (ラベルの ``route_at_save`` と heads の route が違う)。
    """
    weeks: dict[date, dict[str, Any]] = {}
    for card in cards.cards:
        w = weeks.setdefault(
            card.week,
            {
                "week": card.week,
                "denominator": {lane: 0 for lane in DENOMINATOR_LANES},
                "total": 0,
                "unlabeled": 0,
                "by_cause": {},
                "by_route_cause": {},
                "by_cause_label": {},
                "multi_event": 0,
                "route_mismatch": 0,
            },
        )
        w["total"] += 1
        _bump(w["denominator"], card.lane)
        if card.events > 1:
            w["multi_event"] += 1
        if card.label_row is None:
            w["unlabeled"] += 1
            continue
        _bump(w["by_cause"], card.cause)
        _bump(w["by_route_cause"].setdefault(card.route, {}), card.cause)
        _bump(w["by_cause_label"].setdefault(card.cause, {}), card.label)
        w["route_mismatch"] += int(card.route_mismatch)
    return [weeks[k] for k in sorted(weeks, reverse=True)]


def headless_table(cards: Cards) -> list[dict[str, Any]]:
    """head の無いラベルを ``labeled_at`` の週ごとに (新しい週が先)。"""
    weeks: dict[date, dict[str, Any]] = {}
    for row in cards.headless:
        ts = _parse_ts(row.get("labeled_at"))
        if ts is None:
            continue
        w = weeks.setdefault(week_of(ts), {"week": week_of(ts), "count": 0, "by_cause": {}})
        w["count"] += 1
        _bump(w["by_cause"], _cause_key(row))
    return [weeks[k] for k in sorted(weeks, reverse=True)]


# ---------------------------------------------------------------------------
# 判定 (設計 v3 A-5 改 2)
# ---------------------------------------------------------------------------


def _in_routes(card: Card, routes: list[str]) -> bool:
    return not routes or card.route in routes


def judge_window(w0: date) -> tuple[dict[int, date], datetime]:
    """W0 から、W-4〜W2 の各週の月曜と W2 の終わり (排他) を出す。

    ``judge`` と ``judge_window_supported`` が共有する唯一の窓の計算。
    ``date`` の範囲を外れると ``OverflowError`` を投げる。
    Pinned by ``tests/unit/test_label_stats.py::test_ledger_deploy_date_window_boundaries``.
    """
    starts = {n: w0 + timedelta(days=7 * n) for n in JUDGE_WEEKS}
    return starts, week_end(starts[JUDGE_WEEKS[-1]])


def judge(entry: dict[str, Any], cards: Cards, now: datetime) -> dict[str, Any]:
    """台帳の 1 行 (current) の判定と、W-4〜W2 の生の件数。

    Pinned by ``tests/unit/test_label_stats.py::test_judge_*``.
    """
    deployed = _parse_ts(entry.get("deployed_at"))
    out: dict[str, Any] = {"entry": entry, "weeks": [], "arrivals": {}}
    if deployed is None:
        out["verdict"] = VERDICT_NO_DEPLOY_DATE
        out["verdict_display"] = VERDICT_DISPLAY[VERDICT_NO_DEPLOY_DATE]
        out["notice"] = None
        return out
    w0 = week_of(deployed)
    week_starts, w2_end = judge_window(w0)
    routes = list(entry.get("routes") or [])
    causes = set(entry.get("causes") or [])
    rel: dict[int, dict[str, int]] = {
        n: {"target": 0, "unknown": 0} for n in JUDGE_WEEKS
    }
    arrivals: dict[tuple[str, str], dict[int, int]] = {}
    for card in cards.cards:
        n = (card.week - w0).days // 7
        if n not in rel:
            continue
        akey = (card.project, card.lane_display)
        _bump(arrivals.setdefault(akey, {}), n)  # type: ignore[arg-type]
        if not _in_routes(card, routes):
            continue
        if card.label_row is not None and card.label_row.get("cause") in causes:
            rel[n]["target"] += 1
        if card.cause_unknown:
            rel[n]["unknown"] += 1
    baseline = sum(rel[n]["target"] for n in (-4, -3, -2, -1))
    after_target = rel[1]["target"] + rel[2]["target"]
    after_unknown = rel[1]["unknown"] + rel[2]["unknown"]
    if now < w2_end:
        verdict = VERDICT_OBSERVING
    elif baseline == 0:
        verdict = VERDICT_NO_BASELINE
    elif after_target >= 1:
        verdict = VERDICT_NOT_EFFECTIVE
    elif after_unknown >= 1:
        verdict = VERDICT_PROVISIONAL
    else:
        verdict = VERDICT_ZERO_TWO_WEEKS
    out["w0"] = w0
    out["verdict"] = verdict
    out["verdict_display"] = VERDICT_DISPLAY[verdict]
    out["notice"] = ZERO_TWO_WEEKS_NOTICE if verdict == VERDICT_ZERO_TWO_WEEKS else None
    out["weeks"] = [
        {"n": n, "week": week_starts[n], **rel[n]} for n in JUDGE_WEEKS
    ]
    out["arrivals"] = {
        f"{p} / {lane}": [counts.get(n, 0) for n in JUDGE_WEEKS]
        for (p, lane), counts in sorted(arrivals.items())
    }
    return out


# ---------------------------------------------------------------------------
# 台帳の入力の検査と書き込み (ダッシュボードと OAuth 版の MCP が共有する)
# ---------------------------------------------------------------------------


def judge_window_supported(deployed_at: str) -> bool:
    """保存する ``deployed_at`` で ``judge`` の週の計算がすべてできるか。

    ``judge`` と同じ計算 (``_parse_ts`` → ``week_of`` → ``judge_window``: W-4〜W2 の
    各週の月曜と W2 の終わり (排他)) を通し、``date`` の範囲を外れたら偽。台帳はこれが偽の
    日付を保存しない (1 行で ``build_stats`` が落ち、画面全体が 503 になるため)。

    Pinned by ``tests/unit/test_label_stats.py::test_ledger_deploy_date_window_boundaries``
    and ``tests/unit/test_label_stats.py::test_dashboard_out_of_range_deploy_date_keeps_page_up``.
    """
    try:
        ts = _parse_ts(deployed_at)
        if ts is None:
            return False
        judge_window(week_of(ts))
    except (OverflowError, ValueError):
        return False
    return True


def _resolve_deployed_at(
    deploy_request_id: str, deployed_on: str
) -> tuple[dict[str, Any] | None, str | None]:
    """``(deploy の列, error)``。request ID と手入力のどちらか一方だけを受ける。

    - request ID → Deploy の記録の ``finished_at`` (succeeded のときだけ)。
    - 手入力 ``YYYY-MM-DD`` → その日の 00:00 JST を UTC で残す。
    - どちらも無い → 日付なし (判定は「deploy の日付なし」)。
    """
    rid = deploy_request_id.strip()
    day = deployed_on.strip()
    if rid and day:
        return None, ERR_LEDGER_DEPLOY_DATE
    if rid:
        try:
            request = _get_deploy_store().load(rid)
        except KeyError:
            return None, ERR_LEDGER_DEPLOY_UNKNOWN
        except Exception as e:  # noqa: BLE001 - 読めなければ記録しない
            logger.warning("remediation ledger: deploy record read raised", error=str(e))
            return None, ERR_LEDGER_DEPLOY_UNKNOWN
        if getattr(request, "status", None) != "succeeded" or not request.finished_at:
            return None, ERR_LEDGER_DEPLOY_NOT_SUCCEEDED
        if not judge_window_supported(request.finished_at):
            return None, ERR_LEDGER_DEPLOY_RANGE
        return {
            "deployed_at": request.finished_at,
            "deployed_at_source": ledger_core.DEPLOYED_AT_DEPLOY_RECORD,
            "deploy_request_id": rid,
        }, None
    if day:
        try:
            parsed = date.fromisoformat(day)
        except ValueError:
            return None, ERR_LEDGER_DEPLOY_DATE
        try:
            at = datetime(parsed.year, parsed.month, parsed.day, tzinfo=JST)
            deployed_at = at.astimezone(timezone.utc).isoformat().replace("+00:00", "Z")
        except (OverflowError, ValueError):
            return None, ERR_LEDGER_DEPLOY_RANGE
        if not judge_window_supported(deployed_at):
            return None, ERR_LEDGER_DEPLOY_RANGE
        return {
            "deployed_at": deployed_at,
            "deployed_at_source": ledger_core.DEPLOYED_AT_MANUAL,
            "deploy_request_id": None,
        }, None
    return {"deployed_at": None, "deployed_at_source": None, "deploy_request_id": None}, None


async def write_ledger(
    *,
    actor: dict[str, Any],
    fix_ref: str,
    causes: list[str],
    routes: list[str] | None = None,
    deploy_request_id: str = "",
    deployed_on: str = "",
    status: str = ledger_core.STATUS_ACTIVE,
    note: str = "",
) -> tuple[dict[str, Any] | None, str | None]:
    """検査して 1 行を追記する。``(保存した行, error)``。拒否なら何も書かない。

    Pinned by ``tests/unit/test_label_stats.py::test_ledger_validation``.
    """
    fix_ref = fix_ref.strip()
    if not el.FIX_REF_RE.fullmatch(fix_ref):
        return None, ERR_LEDGER_FIX_REF
    causes = [c for c in dict.fromkeys(c.strip() for c in causes) if c]
    if not causes or any(c not in el.CAUSE_VALUES for c in causes):
        return None, ERR_LEDGER_CAUSES
    routes = [r for r in dict.fromkeys(r.strip() for r in (routes or [])) if r]
    if any(r not in LEDGER_ROUTE_VALUES for r in routes):
        return None, ERR_LEDGER_ROUTES
    if status not in ledger_core.STATUS_VALUES:
        return None, ERR_LEDGER_STATUS
    deploy, err = _resolve_deployed_at(deploy_request_id, deployed_on)
    if err is not None or deploy is None:
        return None, err or ERR_LEDGER_DEPLOY_DATE
    row = {
        "fix_ref": fix_ref,
        "causes": causes,
        "routes": routes,
        **deploy,
        "status": status,
        "note": note.strip()[: el.NOTE_MAX] or None,
        **actor,
    }
    try:
        stored = await _get_ledger_store().append(row)
    except Exception as e:  # noqa: BLE001
        logger.warning("remediation ledger: append raised", error=str(e))
        return None, ERR_LEDGER_STORE
    return stored, None


# ---------------------------------------------------------------------------
# 画面
# ---------------------------------------------------------------------------


async def build_stats(now: datetime | None = None) -> dict[str, Any]:
    """画面の context の中身 (保存値だけから作る)。"""
    heads = await decisions_module._get_material_store().list_all_heads()
    labels = await el._get_label_store().list_labels(history=False)
    ledger = await _get_ledger_store().list_rows()
    cards = build_cards(heads, labels)
    when = now or _now()
    # B-7 (T-human-work-labels-and-discretion-precedents msg-2312 / msg-2314)。
    from magickit.web import precedent_usages as usages_module
    from magickit.web import precedents as precedents_module

    precedent_stats = usages_module.build_precedent_stats(
        usages=await usages_module._get_store().list_usages(),
        precedents=await precedents_module._get_store().list_rows(),
        cards=cards.cards,
        now=when,
        parse_ts=_parse_ts,
    )
    # 決定カードの判例のヒント (T-precedent-hints-on-decision-cards 設計 v3 /
    # v4 の「集計」)。提案ごと・定型文の経路ごとに出した/使って送った/
    # 提案どおり送った/送ったか分からない件数、判例ごとには表示した件数だけ。
    from magickit.core import decision_precedent_hints as dph_core
    from magickit.web import decision_precedent_hints as dph_web

    hint_stats = dph_core.shown_stats(
        await dph_web.shown_store().list_rows(),
        await dph_web.claim_store().list_rows(),
    )
    return {
        "precedent_stats": precedent_stats,
        "hint_stats": hint_stats,
        "weeks": weekly_tables(cards),
        "headless": headless_table(cards),
        "first_week": cards.first_week,
        "judgements": [
            judge(entry, cards, when)
            for entry in ledger
            if entry.get("status") == ledger_core.STATUS_ACTIVE
        ],
        "retired": [e for e in ledger if e.get("status") != ledger_core.STATUS_ACTIVE],
    }


async def _render(
    request: Request,
    *,
    error: str | None = None,
    saved: bool = False,
    status_code: int = 200,
) -> HTMLResponse:
    ctx: dict[str, Any] = {
        "error_message": LEDGER_ERROR_MESSAGES.get(error or "", None) if error else None,
        "saved": saved,
        "denominator_lanes": [(lane, LANE_DISPLAY[lane]) for lane in DENOMINATOR_LANES],
        "judge_weeks": JUDGE_WEEKS,
        "causes": list(el.CAUSES),
        "routes": LEDGER_ROUTE_VALUES,
        "operator_work_notice": OPERATOR_WORK_NOTICE,
    }
    try:
        ctx.update(await build_stats())
        ctx["unavailable"] = False
    except Exception as e:  # noqa: BLE001
        logger.warning("label stats: store raised", error=str(e))
        ctx["unavailable"] = True
        status_code = 503 if status_code == 200 else status_code
    return templates.TemplateResponse(
        request, "label_stats.html", ctx,
        status_code=status_code, headers={"Cache-Control": _NO_STORE},
    )


@router.get("/dashboard/decisions/label-stats", response_class=HTMLResponse)
async def label_stats_page(request: Request, saved: str = "") -> HTMLResponse:
    """週ごとの集計と、根本対応ごとの判定 (A-5)。"""
    return await _render(request, saved=saved == "1")


@router.post("/dashboard/decisions/label-stats", response_class=HTMLResponse)
async def label_stats_ledger_post(
    request: Request,
    fix_ref: Annotated[str, Form()] = "",
    causes: Annotated[list[str] | None, Form()] = None,
    routes: Annotated[list[str] | None, Form()] = None,
    deploy_request_id: Annotated[str, Form()] = "",
    deployed_on: Annotated[str, Form()] = "",
    status: Annotated[str, Form()] = ledger_core.STATUS_ACTIVE,
    note: Annotated[str, Form()] = "",
) -> Response:
    """台帳に 1 行を足す (A-4、ダッシュボードの入口)。主体は tailnet のログイン名。"""
    _stored, error = await write_ledger(
        actor=el.dashboard_provenance(request),
        fix_ref=fix_ref,
        causes=causes or [],
        routes=routes or [],
        deploy_request_id=deploy_request_id,
        deployed_on=deployed_on,
        status=status,
        note=note,
    )
    if error is None:
        return Response(
            status_code=303,
            headers={
                "Location": "/dashboard/decisions/label-stats?saved=1",
                "Cache-Control": "no-store",
            },
        )
    return await _render(request, error=error, status_code=400)


__all__ = [
    "router",
    "build_cards",
    "weekly_tables",
    "headless_table",
    "judge",
    "card_lane",
    "write_ledger",
]
