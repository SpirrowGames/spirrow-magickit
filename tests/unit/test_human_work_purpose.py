"""Tests for magickit.core.human_work_purpose (rev.4 msg-3938, Round 6 Obj-1/Obj-2)."""

from __future__ import annotations

import json

import pytest

from magickit.core.human_work import Post
from magickit.core.human_work_purpose import (
    PURPOSE_INPUT_CAP,
    PurposeInput,
    PurposeRetry,
    Target,
    build_purpose_prompt,
    insufficient_result,
    purpose_fingerprint,
    validate_purpose,
)


def _p(i: int, body: str = "b", author: str = "Fermi") -> Post:
    return Post(msg_id=f"msg-{i}", seq=i, author=author, body=body)


# msg-3857 のように 1 つの投稿に (A) と (B) の 2 つの依頼がある形。
TA = Target(target_id="item:1", what="(A) 停止行に next_who を足す起票", origin_msg_id="msg-5")
TB = Target(target_id="item:2", what="(B) 依頼文の決まりを spirrow-docs に起票", origin_msg_id="msg-5")


def _inp(targets=(TA, TB)) -> PurposeInput:
    return PurposeInput(
        first_post=_p(0, "最初の依頼"),
        candidates=(_p(3, "裁定"),),
        targets=tuple(targets),
        origins=(_p(5, "(A) と (B) を起票してください"),),
    )


def _goal(**kw):
    g = {"text": "やることが漏れなく載る。", "evidence_msg_ids": ["msg-0"], "unknown": False, "drift": False}
    g.update(kw)
    return g


def _pos(tid: str, ev: str = "msg-5", **kw):
    p = {"target_id": tid, "text": "その一部。", "evidence_msg_ids": [ev], "unknown": False}
    p.update(kw)
    return p


def _ans(goal=None, position=None, **extra) -> str:
    d = {"goal": goal or _goal(), "position": position if position is not None else [_pos("item:1"), _pos("item:2")]}
    d.update(extra)
    return json.dumps(d, ensure_ascii=False)


def test_ok_answer_with_both_targets():
    r = validate_purpose(_ans(), inp=_inp())
    assert r.state == "ok"
    assert [p.target_id for p in r.positions] == ["item:1", "item:2"]


def test_prompt_lists_each_target_with_its_text_and_origin():
    prompt = build_purpose_prompt(_inp())
    assert prompt is not None
    assert "target_id=item:1 元の投稿=msg-5 作業: (A) 停止行に next_who を足す起票" in prompt
    assert "target_id=item:2 元の投稿=msg-5 作業: (B) 依頼文の決まりを spirrow-docs に起票" in prompt


def test_fingerprint_changes_when_target_text_changes():
    other = Target(target_id="item:1", what="(B) 依頼文の決まり", origin_msg_id="msg-5")
    assert purpose_fingerprint(_inp()) != purpose_fingerprint(_inp((other, TB)))
    assert purpose_fingerprint(_inp()) != purpose_fingerprint(_inp((TB,)))


def test_position_missing_one_target_is_retry():
    with pytest.raises(PurposeRetry):
        validate_purpose(_ans(position=[_pos("item:1")]), inp=_inp())
    with pytest.raises(PurposeRetry):
        validate_purpose(_ans(position=[]), inp=_inp())


def test_position_duplicate_id_is_retry():
    with pytest.raises(PurposeRetry):
        validate_purpose(_ans(position=[_pos("item:1"), _pos("item:1"), _pos("item:2")]), inp=_inp())


def test_position_unlisted_id_is_retry():
    with pytest.raises(PurposeRetry):
        validate_purpose(_ans(position=[_pos("item:1"), _pos("item:2"), _pos("item:9")]), inp=_inp())


def test_position_after_one_done_only_remaining_target_accepted():
    # (A) が済んで掲載対象が (B) だけになった回。(A) を返すと対象外。
    inp = _inp((TB,))
    assert validate_purpose(_ans(position=[_pos("item:2")]), inp=inp).state == "ok"
    with pytest.raises(PurposeRetry):
        validate_purpose(_ans(position=[_pos("item:1"), _pos("item:2")]), inp=inp)


def test_explicit_unknown_position_is_legit_unknown_not_retry():
    r = validate_purpose(
        _ans(position=[_pos("item:1"), {"target_id": "item:2", "text": None, "evidence_msg_ids": [], "unknown": True}]),
        inp=_inp(),
    )
    assert r.state == "unknown"
    assert r.positions[1].unknown and not r.positions[0].unknown


def test_indistinguishable_targets_forced_unknown():
    same = Target(target_id="item:3", what=TA.what, origin_msg_id="msg-5")
    r = validate_purpose(_ans(position=[_pos("item:1"), _pos("item:3")]), inp=_inp((TA, same)))
    assert all(p.unknown for p in r.positions)


def test_goal_evidence_must_be_first_post_or_candidate():
    with pytest.raises(PurposeRetry):
        validate_purpose(_ans(goal=_goal(evidence_msg_ids=["msg-5"])), inp=_inp())


def test_goal_evidence_cannot_be_parent_post():
    inp = PurposeInput(
        first_post=_p(0), candidates=(_p(3),), targets=(TA,), origins=(_p(5),), parent_first=_p(99)
    )
    with pytest.raises(PurposeRetry):
        validate_purpose(_ans(goal=_goal(evidence_msg_ids=["msg-99"]), position=[_pos("item:1")]), inp=inp)


def test_position_evidence_must_be_its_origin_or_candidate():
    with pytest.raises(PurposeRetry):
        validate_purpose(_ans(position=[_pos("item:1", ev="msg-0"), _pos("item:2")]), inp=_inp())
    r = validate_purpose(_ans(position=[_pos("item:1", ev="msg-3"), _pos("item:2")]), inp=_inp())
    assert r.state == "ok"


def test_drift_and_unknown_both_kept():
    r = validate_purpose(
        _ans(goal={"text": None, "evidence_msg_ids": [], "unknown": True, "drift": True}), inp=_inp()
    )
    assert r.unknown and r.drift and r.state == "unknown"


def test_purpose_answer_cannot_touch_work_items():
    r = validate_purpose(_ans(items=[{"what": "x"}], done=[{"item_id": 1, "evidence_msg_id": "msg-5"}]), inp=_inp())
    assert not hasattr(r, "done") and not hasattr(r, "new_items")


def test_input_over_cap_is_unknown_without_prompt():
    inp = PurposeInput(
        first_post=_p(0, "x" * (PURPOSE_INPUT_CAP + 1)), candidates=(), targets=(TA,), origins=()
    )
    assert build_purpose_prompt(inp) is None
    r = insufficient_result(inp)
    assert r.state == "unknown" and r.input_insufficient and r.positions[0].unknown


def test_not_json_is_retry():
    with pytest.raises(PurposeRetry):
        validate_purpose("nope", inp=_inp())


async def test_store_retry_reruns_on_same_input(tmp_path):
    from magickit.core.human_work_purpose import PurposeStore, should_run

    store = PurposeStore(str(tmp_path / "m.db"))
    fp = purpose_fingerprint(_inp())
    assert should_run(await store.last(project="p", thread_id="t"), fp)
    await store.record(project="p", thread_id="t", input_fp=fp, result=None, error="bad")
    assert should_run(await store.last(project="p", thread_id="t"), fp)
    await store.record(project="p", thread_id="t", input_fp=fp, result=validate_purpose(_ans(), inp=_inp()))
    last = await store.last(project="p", thread_id="t")
    assert last["state"] == "ok"
    assert not should_run(last, fp)
    assert should_run(last, "other-fp")
    await store.record(project="p", thread_id="t", input_fp=fp, result=insufficient_result(_inp()))
    assert not should_run(await store.last(project="p", thread_id="t"), fp)


def test_ruling_candidate_by_author_or_role():
    from magickit.core.human_work_purpose import is_ruling_candidate

    assert is_ruling_candidate("human", None)  # 実データの形 (prismind msg-338)
    assert is_ruling_candidate("Fermi", "proposer")
    assert is_ruling_candidate("someone", "human")
    assert not is_ruling_candidate("Bohr", "proposer")
    assert not is_ruling_candidate("pr-gate-relay", None)
