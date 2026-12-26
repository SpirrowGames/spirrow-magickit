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

種類別の分母 (rev.5 手順 2): 作業ごとの ``kind`` (``decision`` 判断 / ``manual`` 人手タスク /
``merge`` merge 待ち) で ``expected`` と ``missed`` を分けて ``by_kind`` に出す。
pin: ``tests/unit/test_human_work_eval.py::test_by_kind_denominators``。

閉じたスレッド (Round 10 advisory 2): ``closed=True`` の場面について、場面数・掲載中だった
作業数 (``given_open``)・判定のあとに残った数・残ったうち正解では済んでいた数を別に出す。
残った数は誤判定の数ではない (正しく残したものを含む)。済んでいたのに残したものは
``closed_remaining_done_in_truth`` で、全体の見落とし・誤完了の数には足さない。
pin: ``tests/unit/test_human_work_eval.py::test_closed_thread_counts``。
"""

from __future__ import annotations

from dataclasses import dataclass, field


@dataclass(frozen=True)
class ExpectedItem:
    """正解ラベル: この投稿で頼まれた人の作業。"""

    origin_msg_id: str
    #: この試験の入力の範囲で、済んだと読める投稿。無ければ None (未完了のまま)。
    done_msg_id: str | None = None
    #: ``decision`` / ``manual`` / ``merge``。
    kind: str = "manual"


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
    #: スレッドが閉じた (resolved) 状態で判定した場面。
    closed: bool = False


@dataclass
class KindCount:
    expected: int = 0
    missed: int = 0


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
    by_kind: dict[str, KindCount] = field(default_factory=dict)
    closed_threads: int = 0
    closed_open_items: int = 0
    closed_remaining: int = 0
    closed_remaining_done_in_truth: int = 0
    #: 掲載済みで、正解上はまだ終わっていない作業 (誤完了の分母の元。Round 13 advisory 2)。
    seeded_open_in_truth: int = 0
    #: そのうち実際に判定できた (応答が読めた) 作業。誤完了の分母はこちら。
    seeded_open_in_truth_judged: int = 0


def score(cases: list[ThreadCase]) -> Score:
    """正解と判定を突き合わせて数える。読めなかった場面は見落としとして数える。"""
    s = Score()
    for case in cases:
        expected_ids = {e.origin_msg_id for e in case.expected}
        should_be_done = {e.origin_msg_id for e in case.expected if e.done_msg_id}
        given = set(case.given_open)
        new_expected = expected_ids - given
        s.expected += len(new_expected)
        kind_of = {e.origin_msg_id: e.kind for e in case.expected}
        missed_now = (
            new_expected if case.unreadable else new_expected - set(case.produced)
        )
        for oid in new_expected:
            kc = s.by_kind.setdefault(kind_of[oid], KindCount())
            kc.expected += 1
            kc.missed += oid in missed_now
        if case.closed:
            remaining = given - set(case.marked_done) if not case.unreadable else given
            s.closed_threads += 1
            s.closed_open_items += len(given)
            s.closed_remaining += len(remaining)
            s.closed_remaining_done_in_truth += len(remaining & should_be_done)
        if case.unreadable:
            s.unreadable += 1
            s.missed += len(new_expected)
            if new_expected:
                s.missed_cases.append(case.case_id)
            s.done_opportunities += len(given)
            s.seeded_open_in_truth += len(given - should_be_done)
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
        s.seeded_open_in_truth += len(given - should_be_done)
        s.seeded_open_in_truth_judged += len(given - should_be_done)
        s.done_correct += len(marked & given & should_be_done)
        wrong = (marked & given) - should_be_done
        s.false_done += len(wrong)
        if wrong:
            s.false_done_cases.append(case.case_id)
    return s
