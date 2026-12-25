"""Tests for magickit.core.human_work (T-todo-board-by-remaining-human-work-llm-triage PR1)."""

from __future__ import annotations

import json

import pytest

from magickit.core.human_work import (
    HumanWorkStore,
    OpenItem,
    Post,
    Unreadable,
    build_window,
    input_fingerprint,
    served_model_allowed,
    validate_answer,
)


def _posts(n: int, body: str = "x") -> list[Post]:
    return [Post(msg_id=f"msg-{i}", seq=i, author="a", body=body) for i in range(n)]


def _item(item_id: int = 1, origin: int = 2, kind: str = "other", ref: str | None = None) -> OpenItem:
    return OpenItem(
        item_id=item_id,
        origin_msg_id=f"msg-{origin}",
        origin_seq=origin,
        who="Takahito",
        where="sg-ai-server-01",
        what="サーバーの設定を変える",
        kind=kind,
        ref=ref,
    )


# --- build_window -----------------------------------------------------------


def test_window_never_skips_posts_beyond_the_limit():
    """12 件増えて上限 10 なら、最初の 10 件だけ読ませ、cursor はその 10 件目まで。"""
    posts = _posts(12)
    w = build_window(posts, cursor_seq=None, open_items=[], max_posts=10, max_chars=10_000)
    assert [p.seq for p in w.posts] == list(range(10))
    assert w.advance_to.seq == 9
    assert w.more_pending is True
    w2 = build_window(posts, cursor_seq=9, open_items=[], max_posts=10, max_chars=10_000)
    assert [p.seq for p in w2.posts] == [10, 11]
    assert w2.more_pending is False


def test_window_char_cap_stops_early_but_always_takes_one():
    posts = _posts(3, body="y" * 100)
    w = build_window(posts, cursor_seq=None, open_items=[], max_posts=10, max_chars=150)
    assert [p.seq for p in w.posts] == [0]
    assert w.more_pending is True
    w = build_window(posts, cursor_seq=None, open_items=[], max_posts=10, max_chars=10)
    assert [p.seq for p in w.posts] == [0]


def test_window_adds_origin_posts_of_open_items_as_context():
    posts = _posts(20)
    w = build_window(posts, cursor_seq=15, open_items=[_item(origin=2)], max_posts=10, max_chars=10_000)
    assert [p.seq for p in w.posts] == [16, 17, 18, 19]
    assert [p.msg_id for p in w.context] == ["msg-2"]


def test_window_empty_when_nothing_new():
    w = build_window(_posts(3), cursor_seq=2, open_items=[], max_posts=10, max_chars=100)
    assert w.posts == () and w.advance_to is None and w.more_pending is False


def test_fingerprint_changes_with_open_items():
    w = build_window(_posts(3), cursor_seq=None, open_items=[], max_posts=10, max_chars=100)
    assert input_fingerprint(w, []) != input_fingerprint(w, [_item()])


# --- validate_answer --------------------------------------------------------


def _window(cursor: int | None = None, open_items=()):
    return build_window(_posts(10), cursor_seq=cursor, open_items=open_items, max_posts=50, max_chars=10_000)


def _new(evidence: str, **kw) -> dict:
    base = {"who": "Takahito", "where": "sg-ai-server-01", "what": "設定を変える",
            "evidence_msg_id": evidence, "kind": "other"}
    base.update(kw)
    return base


def test_new_item_accepted():
    v = validate_answer(json.dumps({"items": [_new("msg-3")], "done": []}), window=_window(), open_items=[])
    assert len(v.new_items) == 1 and v.new_items[0].evidence_msg_id == "msg-3"


def test_evidence_not_in_input_is_unreadable():
    with pytest.raises(Unreadable):
        validate_answer(json.dumps({"items": [_new("msg-99")]}), window=_window(), open_items=[])


def test_new_item_outside_unread_range_is_unreadable():
    items = [_item(origin=2)]
    w = _window(cursor=5, open_items=items)
    other = _new("msg-2", what="別の作業")
    with pytest.raises(Unreadable):
        validate_answer(json.dumps({"items": [other]}), window=w, open_items=items)


def test_redetected_existing_item_is_dropped_not_unreadable():
    items = [_item(origin=2)]
    w = _window(cursor=5, open_items=items)
    again = _new("msg-2", what="  サーバーの設定を  変える ")
    v = validate_answer(json.dumps({"items": [again]}), window=w, open_items=items)
    assert v.new_items == [] and v.dropped_duplicates == 1


def test_new_item_must_not_carry_item_id():
    with pytest.raises(Unreadable):
        validate_answer(json.dumps({"items": [_new("msg-3", item_id=1)]}), window=_window(), open_items=[])


@pytest.mark.parametrize("ref", [None, "#12", "12", "repo#12"])
def test_merge_item_needs_owner_repo_ref(ref):
    with pytest.raises(Unreadable):
        validate_answer(json.dumps({"items": [_new("msg-3", kind="merge", ref=ref)]}),
                        window=_window(), open_items=[])


def test_merge_item_with_full_ref_accepted():
    v = validate_answer(json.dumps({"items": [_new("msg-3", kind="merge", ref="SpirrowGames/spirrow-magickit#215")]}),
                        window=_window(), open_items=[])
    assert v.new_items[0].ref == "SpirrowGames/spirrow-magickit#215"


def test_done_with_request_itself_as_evidence_is_unreadable():
    """msg-1109 の型: 依頼の投稿そのものを完了の根拠にした答えは通さない。"""
    items = [_item(origin=2)]
    w = _window(open_items=items)
    with pytest.raises(Unreadable):
        validate_answer(json.dumps({"done": [{"item_id": 1, "evidence_msg_id": "msg-2"}]}), window=w, open_items=items)


def test_done_with_earlier_evidence_is_unreadable():
    items = [_item(origin=4)]
    with pytest.raises(Unreadable):
        validate_answer(json.dumps({"done": [{"item_id": 1, "evidence_msg_id": "msg-3"}]}),
                        window=_window(open_items=items), open_items=items)


def test_done_after_request_accepted():
    items = [_item(origin=2)]
    v = validate_answer(json.dumps({"done": [{"item_id": 1, "evidence_msg_id": "msg-6"}]}),
                        window=_window(open_items=items), open_items=items)
    assert [(d.item_id, d.evidence_msg_id) for d in v.done] == [(1, "msg-6")]


def test_done_unknown_or_twice_is_unreadable():
    items = [_item(origin=2)]
    w = _window(open_items=items)
    with pytest.raises(Unreadable):
        validate_answer(json.dumps({"done": [{"item_id": 7, "evidence_msg_id": "msg-6"}]}), window=w, open_items=items)
    twice = [{"item_id": 1, "evidence_msg_id": "msg-6"}, {"item_id": 1, "evidence_msg_id": "msg-7"}]
    with pytest.raises(Unreadable):
        validate_answer(json.dumps({"done": twice}), window=w, open_items=items)


def test_llm_done_on_merge_item_is_ignored():
    items = [_item(origin=2, kind="merge", ref="o/r#1")]
    v = validate_answer(json.dumps({"done": [{"item_id": 1, "evidence_msg_id": "msg-6"}]}),
                        window=_window(open_items=items), open_items=items)
    assert v.done == []


@pytest.mark.parametrize("raw", ["", "not json", "[]", json.dumps({"items": {}})])
def test_malformed_answer_is_unreadable(raw):
    with pytest.raises(Unreadable):
        validate_answer(raw, window=_window(), open_items=[])


def test_served_model_allowed():
    assert served_model_allowed("Qwen3.8-27B", ["Qwen3.8-27B"])
    assert not served_model_allowed("claude-sonnet", ["Qwen3.8-27B"])
    assert not served_model_allowed(None, ["Qwen3.8-27B"])


# --- store ------------------------------------------------------------------


@pytest.mark.asyncio
async def test_store_ok_then_done_and_unreadable_keeps_state(tmp_path):
    store = HumanWorkStore(str(tmp_path / "m.db"))
    w = build_window(_posts(5), cursor_seq=None, open_items=[], max_posts=10, max_chars=1000)
    v = validate_answer(json.dumps({"items": [_new("msg-2")]}), window=w, open_items=[])
    await store.apply_ok(project="p", thread_id="T", window=w, verdict=v,
                         input_fp=input_fingerprint(w, []), tier="light", served_model="Qwen3.8-27B")
    items = await store.open_items(project="p", thread_id="T")
    assert len(items) == 1 and items[0].origin_seq == 2
    assert (await store.last_ok(project="p", thread_id="T"))["cursor_seq"] == 4
    assert await store.threads_with_open_items() == [("p", "T")]

    # 読めなかった回は cursor も作業も動かさない
    await store.record_unreadable(project="p", thread_id="T", input_fp="x", error="bad", tier="light")
    assert (await store.last_ok(project="p", thread_id="T"))["cursor_seq"] == 4
    assert len(await store.open_items(project="p", thread_id="T")) == 1

    posts = _posts(8)
    w2 = build_window(posts, cursor_seq=4, open_items=items, max_posts=10, max_chars=1000)
    v2 = validate_answer(json.dumps({"done": [{"item_id": items[0].item_id, "evidence_msg_id": "msg-6"}]}),
                         window=w2, open_items=items)
    await store.apply_ok(project="p", thread_id="T", window=w2, verdict=v2,
                         input_fp=input_fingerprint(w2, items), tier="light", served_model="Qwen3.8-27B")
    assert await store.open_items(project="p", thread_id="T") == []
    assert await store.threads_with_open_items() == []


# --- same-round request and completion (round 3 advisory 6 / round 4 advisory 1) ---


def test_new_other_item_with_later_done_evidence_is_born_done():
    v = validate_answer(json.dumps({"items": [_new("msg-3", done_evidence_msg_id="msg-5")]}),
                        window=_window(), open_items=[])
    assert v.new_items[0].done_evidence_msg_id == "msg-5"


@pytest.mark.parametrize("ev", ["msg-3", "msg-2", "msg-99"])
def test_new_item_done_evidence_must_be_later_post_in_input(ev):
    with pytest.raises(Unreadable):
        validate_answer(json.dumps({"items": [_new("msg-3", done_evidence_msg_id=ev)]}),
                        window=_window(), open_items=[])


@pytest.mark.parametrize("kind,ref", [("merge", "o/r#3"), ("deploy", "8496cbf3fbd4")])
def test_new_record_item_ignores_llm_done_evidence(kind, ref):
    v = validate_answer(json.dumps({"items": [_new("msg-3", kind=kind, ref=ref, done_evidence_msg_id="msg-5")]}),
                        window=_window(), open_items=[])
    assert v.new_items[0].done_evidence_msg_id is None


@pytest.mark.asyncio
async def test_same_round_request_and_completion_leaves_no_open_row(tmp_path):
    """依頼と完了が同じ回にあり、その後投稿が無いとき、未完了の行が残らない。"""
    store = HumanWorkStore(str(tmp_path / "m.db"))
    w = build_window(_posts(6), cursor_seq=None, open_items=[], max_posts=10, max_chars=1000)
    v = validate_answer(json.dumps({"items": [_new("msg-2", done_evidence_msg_id="msg-4")]}), window=w, open_items=[])
    await store.apply_ok(project="p", thread_id="T", window=w, verdict=v,
                         input_fp=input_fingerprint(w, []), tier="light", served_model=None)
    assert await store.open_items(project="p", thread_id="T") == []
    assert await store.threads_with_open_items() == []
    w2 = build_window(_posts(6), cursor_seq=5, open_items=[], max_posts=10, max_chars=1000)
    assert w2.posts == ()


def test_plan_round_halted_sends_one():
    from magickit.core.human_work import plan_round

    assert plan_round(False, ["a", "b", "c"]) == ["a", "b", "c"]
    assert plan_round(True, ["a", "b", "c"]) == ["a"]
    assert plan_round(True, []) == []
    assert served_model_allowed(None, ["m"]) is False
