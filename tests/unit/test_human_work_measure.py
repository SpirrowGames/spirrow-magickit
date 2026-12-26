"""Tests for magickit.core.human_work_measure (rev.5 手順 2〜4)。"""

from __future__ import annotations

import json

from magickit.core.human_work_measure import against_targets, measure
from magickit.core.human_work_sweep import LLMReply


def _thread(n, *, ts=True, status="active"):
    msgs = []
    for i in range(n):
        m = {"msg_id": f"msg-{i}", "author": "human" if i == 1 else "Bohr", "role": None,
             "content": f"本文 {i}"}
        if ts:
            m["timestamp"] = f"2026-12-0{i + 1}T00:00:00Z"
        msgs.append(m)
    return {"thread": {"status": status, "resolved_by_msg": None}, "messages": msgs}


ITEM = json.dumps({"items": [{"who": "Takahito", "where": "host", "what": "設定を変える",
                              "evidence_msg_id": "msg-1", "kind": "other", "ref": None,
                              "done_evidence_msg_id": "msg-2"}], "done": []})
EMPTY = json.dumps({"items": [], "done": []})


async def test_measure_scores_and_reports():
    threads = {"a": _thread(3, ts=False), "b": _thread(3)}
    replies = [ITEM, EMPTY]

    async def fetch(project, tid):
        return threads[tid]

    async def call(tier, prompt):
        return LLMReply(replies.pop(0), "Qwen3.8-27B")

    cases = [
        {"case_id": "a", "project": "p", "thread_id": "a", "required_input_msg_ids": ["msg-1"],
         "expected": [{"origin_msg_id": "msg-1", "kind": "manual", "done_msg_id": "msg-2"}]},
        {"case_id": "b", "project": "p", "thread_id": "b", "held_back": True,
         "required_input_msg_ids": ["msg-338"],
         "expected": [{"origin_msg_id": "msg-1", "kind": "decision"}]},
    ]
    tuning, held, reports = await measure(cases, fetch=fetch, call=call, tier="light",
                                          local_models=["Qwen3.8-27B"])
    assert (tuning.expected, tuning.missed) == (1, 0)
    assert (held.expected, held.missed) == (1, 1)  # 確認用は別に数える
    assert reports[0].cards[0]["what"] == "設定を変える"
    assert reports[0].done_at_fallback == ["msg-2"]  # 時刻の無い根拠で済みにした
    assert reports[1].missing_required == ["msg-338"]
    assert against_targets(held)["missed_rate"][2] is False
