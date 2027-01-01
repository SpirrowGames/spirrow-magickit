"""スレッド由来の実測 (rev.5 手順 2〜4)。画面にはつながない。

ケースのファイル (JSON の配列) 1 件はスレッド 1 本で、正解のラベルを持つ::

    {"case_id": "...", "project": "...", "thread_id": "...",
     "held_back": false,                  # 確認用の 10 本なら true (調整に使わない)
     "required_input_msg_ids": ["msg-338"],  # 入力に入っていなければならない投稿
     "expected": [{"origin_msg_id": "...", "kind": "decision|manual|merge",
                   "done_msg_id": null,
                   # msg-4006: 作業ごとの識別子・人の作業か・判別できない理由・作業文の語
                   "item_key": "...", "show": true, "unevaluable": null,
                   "match": ["..."]}],
     # rev.6 (Obj-12-1 min): 判定の前に掲載中だった作業。済んだかどうかは expected にだけ書く。
     "seed_cursor_msg_id": "msg-…",       # 判定開始時点 (ケースに 1 つ。Round 13 advisory 1)
     "seeded_items": [{"origin_msg_id": "...", "kind": "...", "who": "...", "where": "...",
                       "what": "掲載時点までの投稿だけを根拠にした作業文", "ref": null}],
     # rev.6 advisory 2: 正解を作った時点。実測時に 1 つでも違えばそのケースは採点しない。
     "snapshot": {"last_msg_id": "...", "status": "...", "resolved_by_msg": null}}

:func:`measure` はケースごとに新しい表で :func:`human_work_sweep.run_round` を 1 回回し
(本番と同じ巡回の経路)、:mod:`human_work_eval` で数える。``fetch`` は chatroom の
``get_thread(mode="full")`` の応答を返す関数、``call`` は LLM の呼び出しで、どちらも
外から渡す (読み取りは既存の読み取り権限のまま。新しい権限は使わない)。
pin: ``tests/unit/test_human_work_measure.py::test_measure_scores_and_reports``。

- 掲載済みの作業は ``seeded_items`` を表に入れ、cursor を ``seed_cursor_msg_id`` に置いてから
  1 巡回する (pin: ``tests/unit/test_human_work_measure.py::test_seeded_false_done_is_counted``,
  ``tests/unit/test_human_work_measure.py::test_seeded_closed_thread_is_judged``)。
- モデル名で停止した巡回のあとは、残りのケースを呼ばない (rev.6 advisory 3。pin:
  ``tests/unit/test_human_work_measure.py::test_halt_stops_remaining_cases``)。
- 時点が合わないケースと、判定開始時点が投稿に無いケースは採点しない (``excluded``)。
- 指標は分子・分母で出し、分母 0 は「評価不能」(pin:
  ``tests/unit/test_human_work_measure.py::test_zero_denominator_is_not_met``)。
"""

from __future__ import annotations

import json
import tempfile
from collections.abc import Awaitable, Callable, Mapping, Sequence
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import aiosqlite

from magickit.core import human_work_eval as ev
from magickit.core.human_work import HumanWorkStore
from magickit.core.human_work_input import build_thread_input
from magickit.core.human_work_purpose import PurposeStore
from magickit.core.human_work_sweep import LLMCall, SweepState, run_round

Fetch = Callable[[str, str], Awaitable[Mapping[str, Any]]]

#: 目安 (msg-3961 / rev.5)。
TARGETS = {"false_done": 0, "missed_rate": 0.05, "extra_rate": 0.20}

#: 照合の限界 (Round 11 advisory 2 の文言)。測定の報告に入れる。
MODEL_CHECK_LIMIT = (
    "応答のモデル名が許可リストにない場合、または欠落している場合は、その応答を保存せず、"
    "以降の呼び出しをその巡回では行わない。許可されたモデル名と同じ名前を返す別経路は"
    "検出できない。"
)

_STORE_KIND = {"merge": "merge", "deploy": "deploy"}


@dataclass
class CaseReport:
    case_id: str
    held_back: bool
    missing_required: list[str]
    cards: list[dict]
    unreadable: bool
    #: 根拠の投稿に時刻が無く、判定時刻で完了にした作業の根拠 msg_id。
    done_at_fallback: list[str] = field(default_factory=list)
    #: 採点しなかった理由 (時点の不一致、判定開始時点が無い、停止で呼ばなかった)。
    excluded: str | None = None
    #: 応答から検出できた入力の欠け (件数の不一致、切り詰めの印)。空でも「切り詰めなしを
    #: 確認」ではなく「検出できる切り詰めなし」(Round 23 advisory 1)。
    input_gaps: list[str] = field(default_factory=list)
    #: 入力の本文に 1 つも出てこない ``match`` の語の item_key。原因は確定しない
    #: (伏せ字か、もともと無いかは返った本文からは分からない。Round 23 objection 1)。
    match_not_in_input: list[str] = field(default_factory=list)


@dataclass
class MeasureResult:
    tuning: ev.Score
    held: ev.Score
    reports: list[CaseReport]
    halted: str | None = None
    #: 事前確認で止まったとき、どのケースのどの判定で止まったか。LLM は一度も呼ばない。
    precheck_failed: dict | None = None


class ContractError(Exception):
    """取得に失敗した、または応答の形が合わない (事前確認で全件を止める)。"""


def contract_problem(result: Any) -> str | None:
    """応答に ``thread`` (dict) と ``messages`` (msg_id のある dict の list) があるか。"""
    if not isinstance(result, Mapping):
        return f"response is {type(result).__name__}, not an object"
    if result.get("error_type"):
        return f"error_type={result.get('error_type')}"
    if not isinstance(result.get("thread"), Mapping):
        return "no thread object"
    msgs = result.get("messages")
    if not isinstance(msgs, list):
        return "no messages list"
    if any(not isinstance(m, Mapping) or not m.get("msg_id") for m in msgs):
        return "message without msg_id"
    return None


def input_gaps(result: Mapping[str, Any]) -> list[str]:
    """応答の中の印から検出できる切り詰め。印が無ければ空 (検出できないだけ)。"""
    gaps: list[str] = []
    meta = result.get("thread") or {}
    msgs = list(result.get("messages") or [])
    count = meta.get("msg_count")
    if isinstance(count, int) and count != len(msgs):
        gaps.append(f"msg_count {count} != messages {len(msgs)}")
    for key in ("truncated", "partial"):
        if result.get(key) or meta.get(key):
            gaps.append(f"response flag {key}")
    gaps += [f"{m.get('msg_id')}: truncated" for m in msgs if m.get("truncated")]
    return gaps


def match_not_in_input(c: Mapping[str, Any], result: Mapping[str, Any]) -> list[str]:
    text = "\n".join(str(m.get("content") or "") for m in result.get("messages") or [])
    return [str(e.get("item_key")) for e in c.get("expected") or []
            if e.get("match") and not any(w in text for w in e["match"])]


def load_cases(path: str | Path) -> list[dict]:
    return json.loads(Path(path).read_text(encoding="utf-8"))


def _snapshot_mismatch(c: Mapping[str, Any], result: Mapping[str, Any]) -> str | None:
    snap = c.get("snapshot")
    if not snap:
        return None
    msgs = list(result.get("messages") or [])
    meta = result.get("thread") or {}
    now = {
        "last_msg_id": str(msgs[-1].get("msg_id")) if msgs else None,
        "status": str(meta.get("status") or ""),
        "resolved_by_msg": meta.get("resolved_by_msg") or None,
    }
    diff = [k for k in ("last_msg_id", "status", "resolved_by_msg")
            if k in snap and (snap[k] or None) != (now[k] or None)]
    return f"snapshot mismatch: {', '.join(diff)}" if diff else None


async def _seed(db: str, t, c: Mapping[str, Any]) -> str | None:
    items = c.get("seeded_items") or []
    if not items:
        return None
    seq_of = {p.msg_id: p.seq for p in t.posts}
    cur = c.get("seed_cursor_msg_id")
    if cur not in seq_of or any(i["origin_msg_id"] not in seq_of for i in items):
        return "seed point not in posts"
    store = HumanWorkStore(db)
    await store.last_ok(project=t.project, thread_id=t.thread_id)  # 表を作る
    async with aiosqlite.connect(db) as conn:
        vid = (await conn.execute(
            "INSERT INTO human_work_verdicts (project, thread_id, cursor_msg_id, cursor_seq, "
            "input_fp, status, error, tier, served_model, judged_at) "
            "VALUES (?, ?, ?, ?, 'seed', 'ok', NULL, 'seed', NULL, '')",
            (t.project, t.thread_id, cur, seq_of[cur]))).lastrowid
        for i in items:
            await conn.execute(
                "INSERT INTO human_work_items (project, thread_id, verdict_id, origin_msg_id, "
                "origin_seq, who, where_, what, kind, ref, state) "
                "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 'open')",
                (t.project, t.thread_id, vid, i["origin_msg_id"], seq_of[i["origin_msg_id"]],
                 i.get("who", ""), i.get("where", ""), i["what"],
                 _STORE_KIND.get(i.get("kind", ""), "other"), i.get("ref")))
        await conn.commit()
    return None


def check_cases(cases: Sequence[Mapping[str, Any]]) -> list[str]:
    """実測の前にケースのファイルを確かめ、問題を 1 行ずつ返す (空なら問題なし)。

    Round 18 (Einstein の go) の advisory を、目で見る代わりに機械で確かめる:
    - ``match`` が空の正解 (advisory 1)。語が無いと応答の文を見ずに対応づけるため。
    - 同じ投稿の正解どうしで ``match`` の語の集合が同じか、片方がもう片方を含む (advisory 2)。
      含む側の語をすべて満たす応答は含まれる側にも当たり、複数一致で余計な作業になるため。
    - ケースの中で重なる ``item_key`` と、``item_key`` の無い正解 (msg-4006)。
    pin: ``tests/unit/test_human_work_measure.py::test_check_cases_flags_empty_and_nested_match``。
    """
    problems: list[str] = []
    seen_cases: set[str] = set()
    for c in cases:
        cid = str(c.get("case_id"))
        if cid in seen_cases:
            problems.append(f"{cid}: duplicate case_id")
        seen_cases.add(cid)
        keys: set[str] = set()
        by_origin: dict[str, list[Mapping[str, Any]]] = {}
        for e in c.get("expected") or []:
            k = e.get("item_key")
            if not k:
                problems.append(f"{cid}: item without item_key ({e.get('origin_msg_id')})")
            elif k in keys:
                problems.append(f"{cid}: duplicate item_key {k}")
            else:
                keys.add(k)
            if not e.get("match"):
                problems.append(f"{cid}/{k}: empty match")
            by_origin.setdefault(str(e.get("origin_msg_id")), []).append(e)
        for oid, items in by_origin.items():
            for i, a in enumerate(items):
                for b in items[i + 1:]:
                    sa, sb = set(a.get("match") or ()), set(b.get("match") or ())
                    if sa and sb and (sa <= sb or sb <= sa):
                        problems.append(
                            f"{cid}/{oid}: match of {a.get('item_key')} and "
                            f"{b.get('item_key')} are equal or nested")
    return problems


async def measure(
    cases: Sequence[Mapping[str, Any]],
    *,
    fetch: Fetch,
    call: LLMCall,
    tier: str,
    local_models: Sequence[str],
) -> MeasureResult:
    tuning: list[ev.ThreadCase] = []
    held: list[ev.ThreadCase] = []
    reports: list[CaseReport] = []
    state = SweepState()
    halted: str | None = None
    # 事前確認 (Round 23 advisory 3 の順): 1) 全ケースを取得して応答の形を確かめ、1 件でも
    # 合わなければ LLM を一度も呼ばずに全件を止める。2) 時点の照合 (合わないケースは除く)。
    # 3) 残ったケースの必須投稿・検出できる欠け・入力に無い照合語を記録する。4) そのあと呼ぶ。
    # pin: tests/unit/test_human_work_measure.py::test_contract_error_on_last_case_calls_no_llm
    fetched: list[Mapping[str, Any]] = []
    for c in cases:
        try:
            result = await fetch(c["project"], c["thread_id"])
        except ContractError as e:
            problem = f"fetch: {e}"
        else:
            problem = contract_problem(result)
        if problem:
            fail = {"case_id": c["case_id"], "check": problem}
            return MeasureResult(
                ev.score([]), ev.score([]),
                [CaseReport(case_id=x["case_id"], held_back=bool(x.get("held_back")),
                            missing_required=[], cards=[], unreadable=False,
                            excluded=f"not run: precheck failed ({fail['case_id']}: {problem})")
                 for x in cases],
                halted=f"precheck: {fail['case_id']}: {problem}", precheck_failed=fail)
        fetched.append(result)
    with tempfile.TemporaryDirectory() as tmp:
        for i, c in enumerate(cases):
            base = dict(case_id=c["case_id"], held_back=bool(c.get("held_back")),
                        missing_required=[], cards=[], unreadable=False)
            if halted is not None:
                reports.append(CaseReport(**base, excluded=f"not run: halted ({halted})"))
                continue
            db = str(Path(tmp) / f"case{i}.db")
            store, purposes = HumanWorkStore(db), PurposeStore(db)
            result = fetched[i]
            t = build_thread_input(c["project"], c["thread_id"], result)
            ids = {p.msg_id for p in t.posts}
            base["missing_required"] = [
                m for m in c.get("required_input_msg_ids", []) if m not in ids]
            base["input_gaps"] = input_gaps(result)
            base["match_not_in_input"] = match_not_in_input(c, result)
            why = _snapshot_mismatch(c, result) or await _seed(db, t, c)
            if why:
                reports.append(CaseReport(**base, excluded=why))
                continue
            rep = await run_round([t], call=call, tier=tier, local_models=local_models,
                                  store=store, purposes=purposes, state=state)
            if rep.halted_on is not None:
                halted = state.halt_reason or "model mismatch"
                reports.append(CaseReport(**base, excluded=f"halted: {halted}"))
                continue
            at_of = {p.msg_id: p.at for p in t.posts}
            seeded = {s["origin_msg_id"] for s in c.get("seeded_items") or []}
            async with aiosqlite.connect(db) as conn:
                conn.row_factory = aiosqlite.Row
                rows = [dict(r) for r in await (await conn.execute(
                    "SELECT i.*, v.input_fp AS v_fp FROM human_work_items i "
                    "JOIN human_work_verdicts v ON v.id = i.verdict_id ORDER BY i.id")).fetchall()]
            new_rows = [r for r in rows if r["v_fp"] != "seed"]
            seed_rows = [r for r in rows if r["v_fp"] == "seed"]
            unreadable = bool(rep.unreadable)
            tc = ev.ThreadCase(
                case_id=c["case_id"],
                expected=[ev.ExpectedItem(
                    e["origin_msg_id"], e.get("done_msg_id"), e.get("kind", "manual"),
                    item_key=e.get("item_key"), show=e.get("show", True),
                    unevaluable=e.get("unevaluable"), match=tuple(e.get("match") or ()))
                    for e in c["expected"]],
                produced=[(r["origin_msg_id"], r["what"] or "") for r in new_rows],
                marked_done=[r["origin_msg_id"] for r in seed_rows if r["state"] == "done"],
                given_open=sorted(seeded),
                unreadable=unreadable,
                closed=t.status == "resolved",
            )
            (held if c.get("held_back") else tuning).append(tc)
            base["unreadable"] = unreadable
            base["cards"] = [{k: r[k] for k in ("who", "where_", "what", "kind", "state",
                                                "origin_msg_id", "done_evidence_msg_id")}
                             for r in rows]
            reports.append(CaseReport(
                **base,
                done_at_fallback=[r["done_evidence_msg_id"] for r in rows
                                  if r["done_evidence_msg_id"]
                                  and not at_of.get(r["done_evidence_msg_id"])],
            ))
    return MeasureResult(ev.score(tuning), ev.score(held), reports, halted)


UNEVALUABLE = "評価不能"


def against_targets(s: ev.Score) -> dict[str, dict]:
    """指標ごとに分子・分母・目安・判定。分母 0 は「評価不能」で、満たしたとは数えない。"""

    def row(num: int, den: int, target: float, *, count: bool = False) -> dict:
        if den == 0:
            verdict = UNEVALUABLE
        else:
            value = num if count else num / den
            verdict = "met" if value <= target else "not met"
        return {"num": num, "den": den, "target": target, "verdict": verdict}

    return {
        "false_done": row(s.false_done, s.seeded_open_in_truth_judged,
                          TARGETS["false_done"], count=True),
        "missed_rate": row(s.missed, s.expected, TARGETS["missed_rate"]),
        # 目安は作業単位で判定する (msg-4009)。カード単位は並べて出す参考値。
        "extra_rate": row(s.extra_items, s.shown_items, TARGETS["extra_rate"]),
        "extra_card_rate": {**row(s.extra_cards, s.shown_cards, TARGETS["extra_rate"]),
                            "reference_only": True},
    }
