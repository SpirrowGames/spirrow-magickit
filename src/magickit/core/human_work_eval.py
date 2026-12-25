"""人の作業の判定 (:mod:`magickit.core.human_work`) の精度を数える。画面にはつながない。

T-todo-board-by-remaining-human-work-llm-triage PR1 の測定の準備。Lexora の実呼び出しは
ここでは行わない (送信前の local-only の保証ができるまで保留、同スレッド round 3)。
数えるのは正解ラベルと判定結果の突き合わせだけで、LLM の答えは呼び出し側が渡す。

数える単位 (Einstein rev.1 advisory 12):
- 作業単位: 見落とし (``missed``) とその分母 (``expected``)。
- カード単位: 余計に載せたカード (``extra_cards``) とその分母 (``shown_cards``)。
- 完了: 判定機会 (``done_opportunities``)、正しく済みにした数 (``done_correct``)、
  済んでいないのに済みにした数 (``false_done``)。
作業の対応づけは依頼の msg_id (``origin_msg_id``) で行う。
"""

from __future__ import annotations

from dataclasses import dataclass, field


@dataclass(frozen=True)
class ExpectedItem:
    """正解ラベル: この投稿で頼まれた人の作業。"""

    origin_msg_id: str
    #: この試験の入力の範囲で、済んだと読める投稿。無ければ None (未完了のまま)。
    done_msg_id: str | None = None


@dataclass
class ThreadCase:
    """スレッド 1 本 (または対照試験の 1 場面) の正解と判定。"""

    case_id: str
    expected: list[ExpectedItem]
    #: 判定が新しく載せた作業の依頼 msg_id。
    produced: list[str]
    #: 固定入力として渡した未完了の作業 (origin_msg_id) のうち、判定が済みにしたもの。
    marked_done: list[str] = field(default_factory=list)
    #: 固定入力として渡した未完了の作業の origin_msg_id。完了の判定機会の数になる。
    given_open: list[str] = field(default_factory=list)
    unreadable: bool = False


@dataclass
class Score:
    expected: int = 0
    missed: int = 0
    shown_cards: int = 0
    extra_cards: int = 0
    done_opportunities: int = 0
    done_correct: int = 0
    false_done: int = 0
    unreadable: int = 0
    missed_cases: list[str] = field(default_factory=list)
    false_done_cases: list[str] = field(default_factory=list)


def score(cases: list[ThreadCase]) -> Score:
    """正解と判定を突き合わせて数える。読めなかった場面は見落としとして数える。"""
    s = Score()
    for case in cases:
        expected_ids = {e.origin_msg_id for e in case.expected}
        should_be_done = {e.origin_msg_id for e in case.expected if e.done_msg_id}
        given = set(case.given_open)
        new_expected = expected_ids - given
        s.expected += len(new_expected)
        if case.unreadable:
            s.unreadable += 1
            s.missed += len(new_expected)
            if new_expected:
                s.missed_cases.append(case.case_id)
            s.done_opportunities += len(given)
            continue
        produced = set(case.produced)
        missed = new_expected - produced
        s.missed += len(missed)
        if missed:
            s.missed_cases.append(case.case_id)
        if produced or given:
            s.shown_cards += 1
            if not (produced & expected_ids) and not (given & expected_ids):
                s.extra_cards += 1
        marked = set(case.marked_done)
        s.done_opportunities += len(given)
        s.done_correct += len(marked & given & should_be_done)
        wrong = (marked & given) - should_be_done
        s.false_done += len(wrong)
        if wrong:
            s.false_done_cases.append(case.case_id)
    return s
