"""Tests for magickit.core.human_work_measure (rev.5 手順 2〜4)。"""

from __future__ import annotations

import json

from magickit.core.human_work_measure import against_targets, check_cases, measure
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
    r = await measure(cases, fetch=fetch, call=call, tier="light",
                      local_models=["Qwen3.8-27B"])
    tuning, held, reports = r.tuning, r.held, r.reports
    assert (tuning.expected, tuning.missed) == (1, 0)
    assert (held.expected, held.missed) == (1, 1)  # 確認用は別に数える
    assert reports[0].cards[0]["what"] == "設定を変える"
    assert reports[0].done_at_fallback == ["msg-2"]  # 時刻の無い根拠で済みにした
    assert reports[1].missing_required == ["msg-338"]
    assert against_targets(held)["missed_rate"]["verdict"] == "not met"


def _fetcher(threads):
    async def fetch(project, tid):
        return threads[tid]
    return fetch


def _caller(replies, model="Qwen3.8-27B"):
    calls = []

    async def call(tier, prompt):
        calls.append(prompt)
        text, served = replies.pop(0)
        return LLMReply(text, served)

    return call, calls


SEED = [{"origin_msg_id": "msg-1", "kind": "manual", "who": "Takahito", "where": "host",
         "what": "設定を変える"}]


def _done(evidence="msg-3"):
    return json.dumps({"items": [], "done": [{"item_id": 1, "evidence_msg_id": evidence}]})


async def test_seeded_false_done_is_counted():
    call, calls = _caller([(_done(), "Qwen3.8-27B")])
    cases = [{"case_id": "s", "project": "p", "thread_id": "a", "seed_cursor_msg_id": "msg-1",
              "seeded_items": SEED, "expected": [{"origin_msg_id": "msg-1"}]}]
    r = await measure(cases, fetch=_fetcher({"a": _thread(4)}), call=call, tier="light",
                      local_models=["Qwen3.8-27B"])
    new = calls[0].split("## 新しく読む投稿")[1]
    assert "id=1" in calls[0] and "--- msg-2" in new and "--- msg-1 " not in new
    s = r.tuning
    assert (s.false_done, s.seeded_open_in_truth, s.seeded_open_in_truth_judged) == (1, 1, 1)
    assert against_targets(s)["false_done"]["verdict"] == "not met"


async def test_seeded_closed_thread_is_judged():
    th = _thread(4, status="resolved")
    th["thread"]["resolved_by_msg"] = "msg-3"
    call, calls = _caller([(EMPTY, "Qwen3.8-27B")])
    cases = [{"case_id": "c", "project": "p", "thread_id": "a", "seed_cursor_msg_id": "msg-3",
              "seeded_items": SEED,
              "snapshot": {"last_msg_id": "msg-3", "status": "resolved",
                           "resolved_by_msg": "msg-3"},
              "expected": [{"origin_msg_id": "msg-1", "done_msg_id": "msg-3"}]}]
    r = await measure(cases, fetch=_fetcher({"a": th}), call=call, tier="light",
                      local_models=["Qwen3.8-27B"])
    assert len(calls) == 1  # 投稿が増えていなくても、掲載中の作業があるので判定する
    s = r.tuning
    assert (s.closed_threads, s.closed_open_items, s.closed_remaining,
            s.closed_remaining_done_in_truth) == (1, 1, 1, 1)


async def test_snapshot_mismatch_excludes_case():
    call, calls = _caller([])
    cases = [{"case_id": "x", "project": "p", "thread_id": "a",
              "snapshot": {"last_msg_id": "msg-1"}, "expected": []}]
    r = await measure(cases, fetch=_fetcher({"a": _thread(3)}), call=call, tier="light",
                      local_models=["Qwen3.8-27B"])
    assert calls == [] and "last_msg_id" in r.reports[0].excluded


async def test_halt_stops_remaining_cases():
    call, calls = _caller([(EMPTY, "Qwen3.8-27B"), (EMPTY, "claude-x"), (EMPTY, "Qwen3.8-27B")])
    cases = [{"case_id": k, "project": "p", "thread_id": "a", "expected": []}
             for k in ("c1", "c2", "c3")]
    r = await measure(cases, fetch=_fetcher({"a": _thread(3)}), call=call, tier="light",
                      local_models=["Qwen3.8-27B"])
    assert len(calls) == 2 and r.halted
    assert r.reports[2].excluded.startswith("not run")


def test_zero_denominator_is_not_met():
    from magickit.core.human_work_eval import score
    t = against_targets(score([]))
    assert {k: v["verdict"] for k, v in t.items()} == {
        "false_done": "評価不能", "missed_rate": "評価不能", "extra_rate": "評価不能",
        "extra_card_rate": "評価不能"}


async def test_same_origin_items_are_scored_apart():
    """Round 15 advisory 2: 同じ投稿の 2 作業のうち 1 つだけ載せたら見落とし 1 件。"""
    one = json.dumps({"items": [{"who": "Takahito", "where": "prismind", "what": "リリースを承認する",
                                 "evidence_msg_id": "msg-1", "kind": "other", "ref": None,
                                 "done_evidence_msg_id": None}], "done": []})
    call, _ = _caller([(one, "Qwen3.8-27B")])
    cases = [{"case_id": "two", "project": "p", "thread_id": "a", "expected": [
        {"origin_msg_id": "msg-1", "item_key": "release", "match": ["リリース"]},
        {"origin_msg_id": "msg-1", "item_key": "host", "match": ["host"]}]}]
    r = await measure(cases, fetch=_fetcher({"a": _thread(3)}), call=call, tier="light",
                      local_models=["Qwen3.8-27B"])
    assert (r.tuning.expected, r.tuning.missed, r.tuning.extra_items) == (2, 1, 0)


def test_extra_rate_target_uses_items():
    from magickit.core.human_work_eval import ExpectedItem, ThreadCase, score
    exp = [ExpectedItem("m1", item_key=k, match=(k,)) for k in "ABC"]
    s = score([ThreadCase("c", exp, produced=[("m1", "A"), ("m1", "B"), ("m1", "C"),
                                               ("m1", "X")])])
    t = against_targets(s)
    assert (t["extra_rate"]["num"], t["extra_rate"]["den"], t["extra_rate"]["verdict"]) == (
        1, 4, "not met")
    assert t["extra_card_rate"]["reference_only"] and t["extra_card_rate"]["den"] == 1


def test_check_cases_flags_empty_and_nested_match():
    """Round 18 advisory 1・2: 空の match、同じ投稿で同じ・包含関係の match を挙げる。"""
    def item(key, match, origin="msg-1"):
        return {"origin_msg_id": origin, "item_key": key, "match": match}
    bad = [{"case_id": "c", "expected": [
        item("a", ["PR"]), item("b", ["PR", "NETWORK_REFUSED_TOOLS"]),
        item("c", []), item("a", ["x"], origin="msg-2")]}]
    got = check_cases(bad)
    assert "c/c: empty match" in got
    assert "c/msg-1: match of a and b are equal or nested" in got
    assert "c: duplicate item_key a" in got
    ok = [{"case_id": "c", "expected": [
        item("a", ["Phase 3"]), item("b", ["NETWORK_REFUSED_TOOLS"]),
        item("c", ["PR"], origin="msg-2")]}]
    assert check_cases(ok) == []


def test_committed_case_file_passes_check():
    """実測の前に commit するケースのファイルが check_cases を通る (Round 18 advisory 1・2)。"""
    from pathlib import Path

    from magickit.core.human_work_measure import load_cases

    path = Path(__file__).resolve().parents[1] / "data" / "human_work" / "cases.json"
    assert check_cases(load_cases(path)) == []


async def test_build_report_carries_targets_and_cases():
    from magickit.core.human_work_measure_run import build_report

    async def fetch(project, tid):
        return _thread(3)

    async def call(tier, prompt):
        return LLMReply(EMPTY, "Qwen3.8-27B")

    cases = [{"case_id": "h", "project": "p", "thread_id": "h", "held_back": True,
              "expected": [{"origin_msg_id": "msg-1", "kind": "manual", "match": ["設定"]}]}]
    res = await measure(cases, fetch=fetch, call=call, tier="light",
                        local_models=["Qwen3.8-27B"])
    rep = build_report(res, tier="light")
    json.dumps(rep, ensure_ascii=False)
    assert rep["tier"] == "light"
    assert rep["held"]["targets"]["missed_rate"]["num"] == 1
    assert rep["held"]["targets"]["missed_rate"]["den"] == 1
    assert rep["tuning"]["targets"]["missed_rate"]["verdict"] == "評価不能"
    assert [c["case_id"] for c in rep["cases"]] == ["h"]
