"""Tests for magickit.core.human_work_eval and human_work.build_prompt."""

from __future__ import annotations

from magickit.core.human_work import OpenItem, Post, build_prompt, build_window
from magickit.core.human_work_eval import ExpectedItem, ThreadCase, score


def test_score_counts_missed_extra_and_done():
    cases = [
        ThreadCase("hit", [ExpectedItem("m1")], produced=["m1"]),
        ThreadCase("miss", [ExpectedItem("m2")], produced=[]),
        ThreadCase("extra", [], produced=["m9"]),
        ThreadCase("done-ok", [ExpectedItem("m3", done_msg_id="m4")], produced=[],
                   marked_done=["m3"], given_open=["m3"]),
        ThreadCase("done-wrong", [ExpectedItem("m5")], produced=[],
                   marked_done=["m5"], given_open=["m5"]),
        ThreadCase("bad", [ExpectedItem("m6")], produced=[], unreadable=True),
    ]
    s = score(cases)
    assert (s.expected, s.missed) == (3, 2)
    assert s.missed_cases == ["miss", "bad"]
    assert (s.shown_cards, s.extra_cards) == (4, 1)
    assert (s.done_opportunities, s.done_correct, s.false_done) == (2, 1, 1)
    assert s.false_done_cases == ["done-wrong"]
    assert s.unreadable == 1


def test_prompt_has_no_stop_input_and_caps_bodies():
    posts = [Post("msg-0", 0, "Bohr", "x" * 10_000), Post("msg-1", 1, "Fermi", "依頼")]
    item = OpenItem(1, "msg-0", 0, "Takahito", "sg", "設定", "other")
    w = build_window(posts, cursor_seq=0, open_items=[item], max_posts=10, max_chars=100_000)
    p = build_prompt(w, [item])
    assert "id=1" in p and "msg-1" in p and "msg-0" in p
    assert "(以下省略)" in p
    assert "next_action" not in p


def test_by_kind_denominators():
    cases = [
        ThreadCase("a", [ExpectedItem("m1", kind="decision"), ExpectedItem("m2", kind="merge")],
                   produced=["m1"]),
        ThreadCase("b", [ExpectedItem("m3", kind="manual")], produced=[], unreadable=True),
    ]
    s = score(cases)
    assert {k: (v.expected, v.missed) for k, v in s.by_kind.items()} == {
        "decision": (1, 0), "merge": (1, 1), "manual": (1, 1)}


def test_closed_thread_counts():
    cases = [
        # 正しく残した (正解でも未完了) 1 件と、済んでいたのに残した 1 件、正しく済みにした 1 件
        ThreadCase("c", [ExpectedItem("m1"), ExpectedItem("m2", done_msg_id="m9"),
                         ExpectedItem("m3", done_msg_id="m9")],
                   produced=[], given_open=["m1", "m2", "m3"], marked_done=["m3"], closed=True),
        ThreadCase("open", [ExpectedItem("m4")], produced=[], given_open=["m4"]),
    ]
    s = score(cases)
    assert (s.closed_threads, s.closed_open_items, s.closed_remaining,
            s.closed_remaining_done_in_truth) == (1, 3, 2, 1)
    assert s.false_done == 0  # 残ったものは誤完了にも見落としにも足さない
    assert s.missed == 0


def test_one_of_two_same_origin_is_one_miss():
    exp = [ExpectedItem("m1", item_key="a", match=("PR-B",)),
           ExpectedItem("m1", item_key="b", match=("NETWORK_REFUSED_TOOLS",))]
    s = score([ThreadCase("c", exp, produced=[("m1", "PR-B を設計する")])])
    assert (s.expected, s.missed, s.extra_items) == (2, 1, 0)


def test_duplicate_reply_does_not_cover_other_item():
    exp = [ExpectedItem("m1", item_key="a", match=("PR-B",)),
           ExpectedItem("m1", item_key="b", match=("NETWORK_REFUSED_TOOLS",))]
    s = score([ThreadCase("c", exp, produced=[("m1", "PR-B の設計"), ("m1", "PR-B を作る")])])
    assert (s.expected, s.missed, s.extra_items) == (2, 1, 1)


def test_show_false_reply_is_extra():
    exp = [ExpectedItem("m1", item_key="loop", show=False)]
    s = score([ThreadCase("c", exp, produced=[("m1", "設計する")])])
    assert (s.expected, s.missed, s.extra_items) == (0, 0, 1)
    assert (s.shown_cards, s.extra_cards) == (1, 1)


def test_unevaluable_item_reply_is_not_extra():
    exp = [ExpectedItem("m1", item_key="a", match=("リリース",)),
           ExpectedItem("m1", item_key="u", match=("Phase 3",), unevaluable="記録から判別できない"),
           ExpectedItem("m1", item_key="loop", match=("PR-B",), show=False)]
    s = score([ThreadCase("c", exp, produced=[("m1", "リリースの承認"),
                                               ("m1", "Phase 3 の待ちをやめる")])])
    assert (s.expected, s.missed, s.extra_items) == (1, 0, 0)
    assert (s.unevaluable_items, s.unevaluable_replies) == (1, 1)
    assert (s.shown_cards, s.extra_cards) == (1, 0)


def test_single_item_with_match_requires_words():
    exp = [ExpectedItem("m1", item_key="host", match=("設定",))]
    s = score([ThreadCase("c", exp, produced=[("m1", "PR を作る")])])
    assert (s.expected, s.missed, s.extra_items) == (1, 1, 1)
    s = score([ThreadCase("c", exp, produced=[("m1", "本番の設定を変える")])])
    assert (s.missed, s.extra_items) == (0, 0)
    s = score([ThreadCase("c", [ExpectedItem("m1")], produced=[("m1", "何でも")])])
    assert (s.missed, s.extra_items) == (0, 0)


def test_extra_item_rate_excludes_unevaluable():
    exp = [ExpectedItem("m1", item_key="a", match=("A",)),
           ExpectedItem("m1", item_key="b", match=("B",)),
           ExpectedItem("m1", item_key="c", match=("C",)),
           ExpectedItem("m1", item_key="u", match=("U",), unevaluable="判別できない")]
    produced = [("m1", "A"), ("m1", "B"), ("m1", "C"), ("m1", "X"), ("m1", "U")]
    s = score([ThreadCase("c", exp, produced=produced)])
    assert (s.extra_items, s.shown_items, s.unevaluable_replies) == (1, 4, 1)  # 1/4 = 25%
