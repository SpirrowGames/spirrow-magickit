"""スレッド由来の実測 (rev.5 手順 2〜4)。画面にはつながない。

ケースのファイル (JSON の配列) 1 件はスレッド 1 本で、正解のラベルを持つ::

    {"case_id": "...", "project": "...", "thread_id": "...",
     "held_back": false,                  # 確認用の 10 本なら true (調整に使わない)
     "required_input_msg_ids": ["msg-338"],  # 入力に入っていなければならない投稿
     "expected": [{"origin_msg_id": "...", "kind": "decision|manual|merge",
                   "done_msg_id": null}]}

:func:`measure` はケースごとに新しい表で :func:`human_work_sweep.run_round` を 1 回回し
(本番と同じ巡回の経路)、:mod:`human_work_eval` で数える。``fetch`` は chatroom の
``get_thread(mode="full")`` の応答を返す関数、``call`` は LLM の呼び出しで、どちらも
外から渡す (読み取りは既存の読み取り権限のまま。新しい権限は使わない)。
pin: ``tests/unit/test_human_work_measure.py::test_measure_scores_and_reports``。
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


@dataclass
class CaseReport:
    case_id: str
    held_back: bool
    missing_required: list[str]
    cards: list[dict]
    unreadable: bool
    #: 根拠の投稿に時刻が無く、判定時刻で完了にした作業の根拠 msg_id。
    done_at_fallback: list[str] = field(default_factory=list)


def load_cases(path: str | Path) -> list[dict]:
    return json.loads(Path(path).read_text(encoding="utf-8"))


async def measure(
    cases: Sequence[Mapping[str, Any]],
    *,
    fetch: Fetch,
    call: LLMCall,
    tier: str,
    local_models: Sequence[str],
) -> tuple[ev.Score, ev.Score, list[CaseReport]]:
    """(調整用の Score, 確認用 10 本の Score, ケースごとの報告) を返す。"""
    tuning: list[ev.ThreadCase] = []
    held: list[ev.ThreadCase] = []
    reports: list[CaseReport] = []
    state = SweepState()
    with tempfile.TemporaryDirectory() as tmp:
        for i, c in enumerate(cases):
            db = str(Path(tmp) / f"case{i}.db")
            store, purposes = HumanWorkStore(db), PurposeStore(db)
            result = await fetch(c["project"], c["thread_id"])
            t = build_thread_input(c["project"], c["thread_id"], result)
            ids = {p.msg_id for p in t.posts}
            missing = [m for m in c.get("required_input_msg_ids", []) if m not in ids]
            rep = await run_round([t], call=call, tier=tier, local_models=local_models,
                                  store=store, purposes=purposes, state=state)
            at_of = {p.msg_id: p.at for p in t.posts}
            async with aiosqlite.connect(db) as conn:
                conn.row_factory = aiosqlite.Row
                await store.open_items(project=t.project, thread_id=t.thread_id)  # 表を作る
                rows = [dict(r) for r in await (await conn.execute(
                    "SELECT * FROM human_work_items ORDER BY id")).fetchall()]
            unreadable = bool(rep.unreadable) or rep.halted_on is not None
            tc = ev.ThreadCase(
                case_id=c["case_id"],
                expected=[ev.ExpectedItem(e["origin_msg_id"], e.get("done_msg_id"),
                                          e.get("kind", "manual")) for e in c["expected"]],
                produced=[r["origin_msg_id"] for r in rows],
                unreadable=unreadable,
                closed=t.status == "resolved",
            )
            (held if c.get("held_back") else tuning).append(tc)
            reports.append(CaseReport(
                case_id=c["case_id"], held_back=bool(c.get("held_back")),
                missing_required=missing, unreadable=unreadable,
                cards=[{k: r[k] for k in ("who", "where_", "what", "kind", "state",
                                          "origin_msg_id", "done_evidence_msg_id")}
                       for r in rows],
                done_at_fallback=[r["done_evidence_msg_id"] for r in rows
                                  if r["done_evidence_msg_id"]
                                  and not at_of.get(r["done_evidence_msg_id"])],
            ))
    return ev.score(tuning), ev.score(held), reports


def against_targets(s: ev.Score) -> dict[str, tuple[float, float, bool]]:
    """(実測, 目安, 満たすか)。分母が 0 の率は 0 とする。"""
    missed = s.missed / s.expected if s.expected else 0.0
    extra = s.extra_cards / s.shown_cards if s.shown_cards else 0.0
    return {
        "false_done": (s.false_done, TARGETS["false_done"], s.false_done <= 0),
        "missed_rate": (missed, TARGETS["missed_rate"], missed <= TARGETS["missed_rate"]),
        "extra_rate": (extra, TARGETS["extra_rate"], extra <= TARGETS["extra_rate"]),
    }
