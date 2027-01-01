"""Tests for magickit.core.human_work_sweep (rev.4 msg-3938, Obj-5-5/5-6/5-7, msg-3857)."""

from __future__ import annotations

import json

import pytest

from magickit.core.human_work import HumanWorkStore, Post
from magickit.core.human_work_purpose import PurposeInput, PurposeStore, Target
from magickit.core.human_work_sweep import (
    LLMReply,
    SweepState,
    ThreadInput,
    TierRefused,
    run_round,
)

LOCAL = ["Qwen3.8-27B"]
WORK_EMPTY = json.dumps({"items": [], "done": []})


def _posts(n: int = 3) -> tuple[Post, ...]:
    return tuple(Post(msg_id=f"msg-{i}", seq=i, author="Bohr", body=f"本文 {i}") for i in range(n))


def _thread(tid: str, *, purpose: bool = False) -> ThreadInput:
    posts = _posts()

    def pin(open_items):
        return PurposeInput(
            first_post=posts[0],
            candidates=(),
            targets=tuple(
                Target(target_id=f"item:{o.item_id}", what=o.what, origin_msg_id=o.origin_msg_id)
                for o in open_items
            ),
            origins=(),
        )

    return ThreadInput(project="p", thread_id=tid, posts=posts, purpose_input=pin if purpose else None)


class FakeLLM:
    def __init__(self, replies):
        self.replies = list(replies)
        self.calls: list[tuple[str, str]] = []

    async def __call__(self, tier: str, prompt: str) -> LLMReply:
        self.calls.append((tier, prompt))
        return self.replies.pop(0)


def _stores(tmp_path):
    db = str(tmp_path / "hw.db")
    return HumanWorkStore(db), PurposeStore(db)


async def test_unknown_tier_refused_before_call(tmp_path):
    store, purposes = _stores(tmp_path)
    llm = FakeLLM([])
    with pytest.raises(TierRefused):
        await run_round([_thread("t1")], call=llm, tier="frontier", local_models=LOCAL,
                        store=store, purposes=purposes, state=SweepState())
    assert llm.calls == []


async def test_mismatch_halts_round_without_saving(tmp_path):
    store, purposes = _stores(tmp_path)
    llm = FakeLLM([LLMReply(WORK_EMPTY, "claude-x"), LLMReply(WORK_EMPTY, "Qwen3.8-27B")])
    state = SweepState()
    rep = await run_round([_thread("t1"), _thread("t2")], call=llm, tier="light",
                          local_models=LOCAL, store=store, purposes=purposes, state=state)
    assert state.halted and "ローカル以外" in (state.halt_reason or "")
    assert rep.halted_on == "p/t1"
    assert len(llm.calls) == 1  # 残りは送らない
    assert await store.last_ok(project="p", thread_id="t1") is None  # 保存しない


async def test_missing_model_name_counts_as_mismatch(tmp_path):
    store, purposes = _stores(tmp_path)
    llm = FakeLLM([LLMReply(WORK_EMPTY, None)])
    state = SweepState()
    await run_round([_thread("t1")], call=llm, tier="heavy", local_models=LOCAL,
                    store=store, purposes=purposes, state=state)
    assert state.halted


async def test_halted_round_sends_one_then_resumes(tmp_path):
    store, purposes = _stores(tmp_path)
    state = SweepState(halted=True, halt_reason="x")
    # 止まっている巡回: 1 件目が一致しなければ 1 件だけで止まる。
    llm = FakeLLM([LLMReply(WORK_EMPTY, "other")])
    await run_round([_thread("t1"), _thread("t2")], call=llm, tier="light", local_models=LOCAL,
                    store=store, purposes=purposes, state=state)
    assert len(llm.calls) == 1 and state.halted
    # 次の巡回: 1 件目が一致したので再開し、残りも進める。
    llm = FakeLLM([LLMReply(WORK_EMPTY, "Qwen3.8-27B"), LLMReply(WORK_EMPTY, "Qwen3.8-27B")])
    rep = await run_round([_thread("t1"), _thread("t2")], call=llm, tier="light", local_models=LOCAL,
                          store=store, purposes=purposes, state=state)
    assert not state.halted and state.halt_reason is None
    assert rep.judged == ["p/t1", "p/t2"]


async def test_unchanged_input_skips_work_call(tmp_path):
    store, purposes = _stores(tmp_path)
    state = SweepState()
    llm = FakeLLM([LLMReply(WORK_EMPTY, "Qwen3.8-27B")])
    await run_round([_thread("t1")], call=llm, tier="light", local_models=LOCAL,
                    store=store, purposes=purposes, state=state)
    llm2 = FakeLLM([])
    rep = await run_round([_thread("t1")], call=llm2, tier="light", local_models=LOCAL,
                          store=store, purposes=purposes, state=state)
    assert llm2.calls == [] and rep.skipped == ["p/t1"]


async def test_purpose_retry_reruns_while_work_is_skipped(tmp_path):
    store, purposes = _stores(tmp_path)
    state = SweepState()
    good_goal = json.dumps({"goal": {"text": "目的。", "evidence_msg_ids": ["msg-0"],
                                     "unknown": False, "drift": False}, "position": []},
                           ensure_ascii=False)
    llm = FakeLLM([LLMReply(WORK_EMPTY, "Qwen3.8-27B"), LLMReply("not json", "Qwen3.8-27B")])
    rep = await run_round([_thread("t1", purpose=True)], call=llm, tier="light", local_models=LOCAL,
                          store=store, purposes=purposes, state=state)
    assert rep.judged == ["p/t1"] and rep.purpose["p/t1"] == "retry"
    # 同じ入力: 作業は飛ばし、目的だけやり直す (Obj-5-6)。
    llm = FakeLLM([LLMReply(good_goal, "Qwen3.8-27B")])
    rep = await run_round([_thread("t1", purpose=True)], call=llm, tier="light", local_models=LOCAL,
                          store=store, purposes=purposes, state=state)
    assert rep.skipped == ["p/t1"] and rep.purpose["p/t1"] == "ok" and len(llm.calls) == 1
    # ok になったら同じ入力では呼ばない。
    llm = FakeLLM([])
    rep = await run_round([_thread("t1", purpose=True)], call=llm, tier="light", local_models=LOCAL,
                          store=store, purposes=purposes, state=state)
    assert llm.calls == [] and "p/t1" not in rep.purpose


async def test_purpose_mismatch_halts_and_is_not_saved(tmp_path):
    store, purposes = _stores(tmp_path)
    state = SweepState()
    llm = FakeLLM([LLMReply(WORK_EMPTY, "Qwen3.8-27B"), LLMReply("{}", "gpt-x")])
    await run_round([_thread("t1", purpose=True)], call=llm, tier="light", local_models=LOCAL,
                    store=store, purposes=purposes, state=state)
    assert state.halted
    assert await purposes.last(project="p", thread_id="t1") is None


class _FakeAdapter:
    def __init__(self, served):
        self.served = served
        self.models: list[str] = []

    async def chat_with_served_model(self, messages, *, model, max_tokens=4000, temperature=0.0):
        self.models.append(model)
        return WORK_EMPTY, self.served


async def test_lexora_call_passes_tier_and_served_model():
    from magickit.core.human_work_sweep import lexora_call

    ad = _FakeAdapter("Qwen3.8-27B")
    reply = await lexora_call(ad)("heavy", "p")
    assert ad.models == ["heavy"] and reply.served_model == "Qwen3.8-27B"
    with pytest.raises(TierRefused):
        await lexora_call(ad)("medium", "p")
    assert ad.models == ["heavy"]


async def test_lexora_adapter_reads_served_model(monkeypatch):
    from magickit.adapters.lexora import LexoraAdapter

    class _Resp:
        def __init__(self, body):
            self.body = body

        def json(self):
            return self.body

    ad = LexoraAdapter("http://x")

    async def fake_post(path, **kw):
        assert path == "/v1/chat/completions" and kw["json"]["model"] == "light"
        return _Resp({"model": "Qwen3.8-27B", "choices": [{"message": {"content": "{}"}}]})

    monkeypatch.setattr(ad, "_post", fake_post)
    assert await ad.chat_with_served_model([], model="light") == ("{}", "Qwen3.8-27B")

    async def no_model(path, **kw):
        return _Resp({"choices": []})

    monkeypatch.setattr(ad, "_post", no_model)
    assert await ad.chat_with_served_model([], model="light") == ("", None)
