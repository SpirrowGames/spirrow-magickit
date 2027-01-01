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

作業ごとの対応づけ (Round 15 advisory 2 / Round 16 advisory 2・3、msg-4006):
- 正解の作業は ``item_key`` (ケースの中で重ならない) で区別する。同じ ``origin_msg_id`` の
  正解が複数あるとき、応答の作業は作業文 (``what``) が ``match`` の語をすべて含む正解に
  対応づける。どれにも当たらない応答は余計な作業 (``extra_items``) になる。
- 1 つの正解に応答が 2 つ以上対応したら、2 つ目からは余計な作業。対応しなかった正解は見落とし。
  pin: ``tests/unit/test_human_work_eval.py::test_duplicate_reply_does_not_cover_other_item``,
  ``tests/unit/test_human_work_eval.py::test_one_of_two_same_origin_is_one_miss``。
- ``match`` を書いた正解は、同じ投稿の正解が 1 つだけでも語の一致を求める。語の無い正解は、
  同じ投稿の正解が 1 つのときだけ無条件に対応づける (Round 17 advisory 1。pin:
  ``tests/unit/test_human_work_eval.py::test_single_item_with_match_requires_words``)。
- 作業単位の誤掲載率は ``extra_items / shown_items``。``shown_items`` は採点した掲載作業
  (正しい掲載と余計な掲載) で、評価不能の正解に対応した応答は分子・分母の両方から外す
  (Round 17 advisory 2。pin:
  ``tests/unit/test_human_work_eval.py::test_extra_item_rate_excludes_unevaluable``)。
- ``show=False`` (ループが進める・載せない作業) に対応した応答は余計な作業。
- ``unevaluable`` (人の作業か記録から判別できない) の正解は分母に入れず、対応した応答も
  余計な作業に数えない (``unevaluable_items`` に別に数える)。
  pin: ``tests/unit/test_human_work_eval.py::test_unevaluable_item_reply_is_not_extra``。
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
    #: ケースの中で重ならない識別子。無ければ origin_msg_id で区別する。
    item_key: str | None = None
    #: 人の作業として載せるべきか。False はループが進める作業 (載せたら余計な作業)。
    show: bool = True
    #: 人の作業か記録から判別できない理由。値があれば集計から外す。
    unevaluable: str | None = None
    #: 同じ投稿に正解が複数あるとき、応答の作業文がすべて含むべき語。
    match: tuple[str, ...] = ()

    @property
    def key(self) -> str:
        return self.item_key or self.origin_msg_id


#: 応答の作業: 依頼の msg_id だけ、または (依頼の msg_id, 作業文)。
Produced = str | tuple[str, str]


def assign(expected: list[ExpectedItem], produced: list[Produced]) -> tuple[
        dict[str, int], list[Produced]]:
    """応答の作業を正解に対応づける。正解ごとの対応数と、対応しなかった応答を返す。"""
    hits: dict[str, int] = {e.key: 0 for e in expected}
    unassigned: list[Produced] = []
    for p in produced:
        oid, what = (p, "") if isinstance(p, str) else p
        cands = [e for e in expected if e.origin_msg_id == oid]
        # match の語を書いた正解は、候補が 1 つでも語の一致を求める (Round 17 advisory 1)。
        cands = [e for e in cands
                 if (all(w in what for w in e.match) if e.match else len(cands) == 1)]
        if len(cands) != 1:
            unassigned.append(p)
            continue
        hits[cands[0].key] += 1
    return hits, unassigned


@dataclass
class ThreadCase:
    """スレッド 1 本 (または対照試験の 1 場面) の正解と判定。"""

    case_id: str
    expected: list[ExpectedItem]
    #: 判定が新しく載せた作業 (依頼 msg_id、または (依頼 msg_id, 作業文))。
    produced: list[Produced]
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
    #: 作業単位の余計な掲載 (対応しない・重複・載せない作業に対応)。
    extra_items: int = 0
    #: 作業単位の誤掲載率の分母: 採点した掲載作業 (評価不能に対応した応答を除く)。
    shown_items: int = 0
    #: 判別できない正解の数と、それに対応した応答の数 (どちらも上の分母・分子に入れない)。
    unevaluable_items: int = 0
    unevaluable_replies: int = 0


def score(cases: list[ThreadCase]) -> Score:
    """正解と判定を突き合わせて数える。読めなかった場面は見落としとして数える。"""
    s = Score()
    for case in cases:
        evaluable = [e for e in case.expected if not e.unevaluable]
        shown = [e for e in evaluable if e.show]
        s.unevaluable_items += len(case.expected) - len(evaluable)
        expected_ids = {e.origin_msg_id for e in shown}
        should_be_done = {e.origin_msg_id for e in case.expected if e.done_msg_id}
        given = set(case.given_open)
        new_expected = [e for e in shown if e.origin_msg_id not in given]
        s.expected += len(new_expected)
        hits, unassigned = assign(case.expected, [] if case.unreadable else case.produced)
        missed_now = [e for e in new_expected if hits[e.key] == 0]
        for e in new_expected:
            kc = s.by_kind.setdefault(e.kind, KindCount())
            kc.expected += 1
            kc.missed += hits[e.key] == 0
        if case.closed:
            remaining = given - set(case.marked_done) if not case.unreadable else given
            s.closed_threads += 1
            s.closed_open_items += len(given)
            s.closed_remaining += len(remaining)
            s.closed_remaining_done_in_truth += len(remaining & should_be_done)
        s.missed += len(missed_now)
        if missed_now:
            s.missed_cases.append(case.case_id)
        if case.unreadable:
            s.unreadable += 1
            s.done_opportunities += len(given)
            s.seeded_open_in_truth += len(given - should_be_done)
            continue
        unev_hits = sum(hits[e.key] for e in case.expected if e.unevaluable)
        s.unevaluable_replies += unev_hits
        extra = len(unassigned)
        extra += sum(hits[e.key] for e in evaluable if not e.show)
        extra += sum(max(0, hits[e.key] - 1) for e in shown)
        s.extra_items += extra
        s.shown_items += len(case.produced) - unev_hits
        good = any(hits[e.key] for e in shown)
        if len(case.produced) > unev_hits or given:
            s.shown_cards += 1
            if not good and not (given & expected_ids):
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
