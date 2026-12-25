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
