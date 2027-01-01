"""Tests for magickit.core.human_work_input and the rev.5 close handling in the sweep
(msg-3986, Einstein Round 10)."""

from __future__ import annotations

import json

from magickit.core.human_work import HumanWorkStore
from magickit.core.human_work_input import build_thread_input, ruling_candidates
from magickit.core.human_work_purpose import PurposeStore
from magickit.core.human_work_sweep import LLMReply, SweepState, run_round

LOCAL = ["Qwen3.8-27B"]


def _msg(i: int, author: str = "Bohr", role: str | None = "proposer", body: str | None = None):
    return {"msg_id": f"msg-{i}", "author": author, "role": role,
            "content": body or f"本文 {i}", "timestamp": f"2026-12-0{i + 1}T00:00:00Z"}


def _result(n: int, *, status: str = "active", resolved_by: str | None = None, extra=()):
    return {"thread": {"status": status, "resolved_by_msg": resolved_by},
            "messages": [_msg(i) for i in range(n)] + list(extra)}


class FakeLLM:
    def __init__(self, replies):
        self.replies = list(replies)
        self.prompts: list[str] = []

    async def __call__(self, tier, prompt):
        self.prompts.append(prompt)
        return LLMReply(self.replies.pop(0), "Qwen3.8-27B")


def _stores(tmp_path):
    db = str(tmp_path / "hw.db")
    return HumanWorkStore(db), PurposeStore(db)


async def _round(threads, llm, store, purposes):
    return await run_round(threads, call=llm, tier="light", local_models=LOCAL,
                           store=store, purposes=purposes, state=SweepState())


ONE_ITEM = json.dumps({"items": [{"who": "Takahito", "where": "host", "what": "設定を変える",
                                  "evidence_msg_id": "msg-1", "kind": "other", "ref": None,
                                  "done_evidence_msg_id": None}], "done": []})
EMPTY = json.dumps({"items": [], "done": []})


def test_builds_posts_with_time_and_state():
    t = build_thread_input("p", "t", _result(3, status="resolved", resolved_by="msg-2"))
    assert [p.seq for p in t.posts] == [0, 1, 2]
    assert t.posts[1].at == "2026-12-02T00:00:00Z"
    assert t.status == "resolved" and t.resolved_post.msg_id == "msg-2"
    assert not t.resolved_missing


def test_ruling_candidates_include_human_author_with_no_role():
    msgs = [_msg(0), _msg(1, author="human", role=None), _msg(2, author="Fermi")]
    assert [p.msg_id for p in ruling_candidates(msgs)] == ["msg-1", "msg-2"]


async def test_state_only_change_rejudges(tmp_path):
    store, purposes = _stores(tmp_path)
    llm = FakeLLM([ONE_ITEM, EMPTY])
    await _round([build_thread_input("p", "t", _result(3))], llm, store, purposes)
    # 投稿は同じで、状態だけが resolved に変わる (close の投稿は既存の msg-2)
    rep = await _round([build_thread_input("p", "t", _result(3, status="resolved",
                                                             resolved_by="msg-2"))],
                       llm, store, purposes)
    assert rep.judged == ["p/t"] and len(llm.prompts) == 2
    assert "スレッドの状態" in llm.prompts[1] and "--- msg-2" in llm.prompts[1]
    last = await store.last_ok(project="p", thread_id="t")
    assert last["cursor_msg_id"] == "msg-2"  # cursor は戻らない
    # LLM が残っていると答えたので、close だけでは済みにならない
    assert len(await store.open_items(project="p", thread_id="t")) == 1


async def test_closed_thread_without_open_items_is_not_rejudged(tmp_path):
    store, purposes = _stores(tmp_path)
    llm = FakeLLM([EMPTY])
    await _round([build_thread_input("p", "t", _result(3))], llm, store, purposes)
    rep = await _round([build_thread_input("p", "t", _result(3, status="resolved",
                                                             resolved_by="msg-2"))],
                       llm, store, purposes)
    assert rep.skipped == ["p/t"] and len(llm.prompts) == 1


async def test_resolved_by_msg_missing_is_retried(tmp_path):
    store, purposes = _stores(tmp_path)
    llm = FakeLLM([EMPTY])
    t = build_thread_input("p", "t", _result(3, status="resolved", resolved_by="msg-9"))
    assert t.resolved_missing
    rep = await _round([t], llm, store, purposes)
    assert rep.unreadable == ["p/t"] and llm.prompts == []
    assert await store.last_ok(project="p", thread_id="t") is None
    # 取得が回復したら、同じ状態と ID でも判定する
    ok = build_thread_input("p", "t", _result(3, status="resolved", resolved_by="msg-9",
                                             extra=[_msg(9)]))
    rep = await _round([ok], llm, store, purposes)
    assert rep.judged == ["p/t"]


async def test_done_at_is_evidence_time_and_stable(tmp_path):
    store, purposes = _stores(tmp_path)
    done = json.dumps({"items": [], "done": [{"item_id": 1, "evidence_msg_id": "msg-3"}]})
    llm = FakeLLM([ONE_ITEM, done, done])
    await _round([build_thread_input("p", "t", _result(3))], llm, store, purposes)
    # 古い close (msg-3, 2026-12-04) を初めて読む
    closed = _result(4, status="resolved", resolved_by="msg-3")
    await _round([build_thread_input("p", "t", closed)], llm, store, purposes)

    import aiosqlite
    async with aiosqlite.connect(store.db_path) as conn:
        row = await (await conn.execute(
            "SELECT state, done_at, done_evidence_msg_id FROM human_work_items")).fetchone()
    assert row == ("done", "2026-12-04T00:00:00Z", "msg-3")
    # 同じ close をもう一度読んでも、完了の日時は変わらない
    closed["messages"].append(_msg(4))
    await _round([build_thread_input("p", "t", closed)], llm, store, purposes)
    async with aiosqlite.connect(store.db_path) as conn:
        row2 = await (await conn.execute(
            "SELECT done_at FROM human_work_items")).fetchone()
    assert row2[0] == "2026-12-04T00:00:00Z"


async def test_done_at_without_timestamp_is_not_rewritten(tmp_path):
    """根拠の投稿に timestamp が無いときは判定時刻で、読み直しても変えない (Round 11 adv 1)。"""
    store, purposes = _stores(tmp_path)
    done = json.dumps({"items": [], "done": [{"item_id": 1, "evidence_msg_id": "msg-3"}]})
    llm = FakeLLM([ONE_ITEM, done, EMPTY])
    await _round([build_thread_input("p", "t", _result(3))], llm, store, purposes)
    closed = _result(4, status="resolved", resolved_by="msg-3")
    del closed["messages"][3]["timestamp"]
    await _round([build_thread_input("p", "t", closed)], llm, store, purposes)

    import aiosqlite
    async with aiosqlite.connect(store.db_path) as conn:
        first = await (await conn.execute(
            "SELECT state, done_at FROM human_work_items")).fetchone()
    assert first[0] == "done" and first[1]
    closed["messages"].append(_msg(4))
    await _round([build_thread_input("p", "t", closed)], llm, store, purposes)
    async with aiosqlite.connect(store.db_path) as conn:
        again = await (await conn.execute("SELECT done_at FROM human_work_items")).fetchone()
    assert again[0] == first[1]
