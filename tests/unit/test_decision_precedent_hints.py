"""判例のヒントの照合規則 (T-precedent-hints-on-decision-cards、設計 v2〜v5)。"""

from __future__ import annotations

import pytest

from magickit.core import decision_precedent_hints as h

SYSTEM = frozenset({"pr-gate-relay", "conductor-relay", "ci-window-state"})


def _p(pid: str, kind: str, *, version: int = 1, dnaw: list[str] | None = None) -> dict:
    return {
        "precedent_id": pid,
        "version": version,
        "kind": kind,
        "principle": f"{pid} の原則：細かい  実装の選択は担当が決める",
        "applies_when": [f"{pid} 当たる条件"],
        "does_not_apply_when": dnaw if dnaw is not None else [f"{pid} 除外条件"],
        "source_project": "spirrow-magickit",
        "source_thread_id": "T-x",
        "source_msg_id": "msg-1",
    }


def _el(pid: str, *, version: int = 1, applies=True, excluded_by=None, quote=None) -> dict:
    return {
        "precedent_id": pid,
        "version": version,
        "applies": applies,
        "excluded_by": excluded_by,
        "quote": f"{pid} 当たる条件" if quote is None else quote,
    }


# --- classify (設計 v4 B) ---------------------------------------------------


@pytest.mark.parametrize(
    ("human_stop", "next_human", "route", "gate"),
    [
        ("already_reviewed", True, "human_gate", h.GATE_TEMPLATE),
        ("guard_i_redirect", True, "human_gate", h.GATE_TEMPLATE),
        ("something_new", True, "operator_work", h.GATE_TEMPLATE),
        (None, False, "absent_next", h.GATE_TEMPLATE),
        (None, False, "human_gate", h.GATE_TEMPLATE),
        (None, True, "operator_work", h.GATE_MATCH_OPERATOR_WORK),
        (None, True, "human_gate", h.GATE_MATCH_DECISION),
        (None, True, "unrecorded", h.GATE_MATCH_DECISION),
        (None, True, "protocol_violation", h.GATE_NONE),
        (None, True, "merge_wait", h.GATE_NONE),
        (None, True, "misroute", h.GATE_NONE),
        (None, True, "absent_next", h.GATE_NONE),
        (None, True, "other", h.GATE_NONE),
    ],
)
def test_classify_card_order(human_stop, next_human, route, gate) -> None:
    assert h.classify_card(human_stop=human_stop, next_human=next_human, route=route) == gate


# --- templates ---------------------------------------------------------------


def _tpl(**kw):
    base = dict(
        human_stop=None,
        human_stop_pr_ref=None,
        next_human=False,
        route="absent_next",
        head_author="Bohr",
        participant_choices=["Bohr", "Heisenberg"],
        system_authors=SYSTEM,
    )
    base.update(kw)
    return h.template_for(**base)


def test_template_table() -> None:
    r6 = _tpl(human_stop="already_reviewed", human_stop_pr_ref="SpirrowGames/x#12",
              next_human=True, route="human_gate")
    assert r6 == h.Template(route=h.TEMPLATE_R6, body="NEXT: pr-review SpirrowGames/x#12", target="")
    # R6 で pr_ref が欠ける・形が違う
    assert _tpl(human_stop="already_reviewed", human_stop_pr_ref=None, next_human=True,
                route="human_gate") is None
    assert _tpl(human_stop="already_reviewed", human_stop_pr_ref="x#0", next_human=True,
                route="human_gate") is None
    # guard (i) と知らない値は出さない
    assert _tpl(human_stop="guard_i_redirect", next_human=True, route="human_gate") is None
    assert _tpl(human_stop="unknown_value", next_human=True, route="human_gate") is None
    # 矛盾: human_stop が既知なのに absent_next
    assert _tpl(human_stop="already_reviewed", human_stop_pr_ref="a/b#1") is None
    # absent_next: 宛先は head の作者
    t = _tpl()
    assert t is not None and t.route == h.TEMPLATE_ABSENT_NEXT and t.target == "Bohr"
    assert t.body == h.ABSENT_NEXT_BODY
    # 作者が参加者にない / システムの作者 / 空
    assert _tpl(head_author="Fermi") is None
    assert _tpl(head_author="pr-gate-relay", participant_choices=["pr-gate-relay"]) is None
    assert _tpl(head_author="") is None
    # next_human なら absent_next の定型文は出さない
    assert _tpl(next_human=True) is None
    assert _tpl(route="human_gate") is None


# --- verify --------------------------------------------------------------------


def test_verify_only_input_precedents_and_valid_quotes() -> None:
    ps = [_p("P-1", "no_ask"), _p("P-2", "no_ask"), _p("P-3", "no_ask"), _p("P-4", "no_ask")]
    payload = {
        "results": [
            _el("P-1"),
            _el("P-2", applies=False),
            _el("P-3", excluded_by=0),
            _el("P-4", quote="P-4 除外条件"),  # does_not_apply_when にしか一致しない
            _el("P-9"),  # 入力に無い
            _el("P-1", version=2),  # version が違う
        ]
    }
    v = h.verify_response(payload, ps)
    assert [m.ref() for m in v.matches] == ["P-1@1"]
    assert v.ask_broken is False
    assert v.matches[0].source_msg == "spirrow-magickit/T-x#msg-1"


def test_verify_quote_normalisation_and_empty() -> None:
    p = _p("P-1", "no_ask")
    assert h.quote_ok("細かい 実装の選択", p)  # 空白の並びをまとめる
    assert not h.quote_ok("   ", p)
    assert not h.quote_ok(None, p)
    v = h.verify_response({"results": [_el("P-1", quote="")]}, [p])
    assert v.matches == ()


def test_verify_strict_applies_and_excluded_by_shape() -> None:
    p = _p("P-1", "no_ask")
    for bad in (
        _el("P-1", applies="true"),
        _el("P-1", applies=1),
        _el("P-1", excluded_by="0"),
        _el("P-1", excluded_by=True),
        _el("P-1", excluded_by=5),  # 範囲外
    ):
        assert h.verify_response({"results": [bad]}, [p]).matches == ()


@pytest.mark.parametrize(
    "ask_el",
    [
        None,  # 欠ける
        "dup",
        {"precedent_id": "P-2", "version": 1, "applies": "yes", "excluded_by": None, "quote": ""},
        _el("P-2", quote="判例に無い文"),  # applies=true なのに引用が不正
    ],
)
def test_verify_ask_broken_suppresses(ask_el) -> None:
    ps = [_p("P-1", "no_ask"), _p("P-2", "ask")]
    results = [_el("P-1")]
    if ask_el == "dup":
        results += [_el("P-2", applies=False), _el("P-2", applies=False)]
    elif ask_el is not None:
        results.append(ask_el)
    v = h.verify_response({"results": results}, ps)
    assert v.ask_broken is True
    d = h.decide(v, h.GATE_MATCH_DECISION)
    assert not d.proposes
    assert [m.ref() for m in d.reference] == ["P-1@1"]


def _drop(el: dict, field: str) -> dict:
    return {k: v for k, v in el.items() if k != field}


@pytest.mark.parametrize(
    "ask_el",
    [
        # PR #179 gate round 1 の例: 版が文字列、excluded_by が欠ける
        {"precedent_id": "P-2", "version": "1", "applies": False, "quote": ""},
        _drop(_el("P-2", applies=False), "excluded_by"),
        _drop(_el("P-2", applies=False), "quote"),
        _drop(_el("P-2", applies=False), "applies"),
        _el("P-2", version=True, applies=False),  # bool は int ではない
        {**_el("P-2", applies=False), "version": 1.0},
        {**_el("P-2", applies=False), "precedent_id": 2},
    ],
)
def test_verify_ask_with_string_version_or_missing_field_is_broken(ask_el) -> None:
    ps = [_p("P-1", "no_ask"), _p("P-2", "ask")]
    v = h.verify_response({"results": [_el("P-1"), ask_el]}, ps)
    assert v.ask_broken is True
    assert not h.decide(v, h.GATE_MATCH_DECISION).proposes


def test_verify_ask_with_extra_field_is_broken() -> None:
    """欄が 5 つちょうどでない (余分がある) ``ask`` は形の崩れ (PR #179 gate round 2)。"""
    ps = [_p("P-1", "no_ask"), _p("P-2", "ask")]
    extra = {**_el("P-2", applies=False), "unexpected": True}
    v = h.verify_response({"results": [_el("P-1"), extra]}, ps)
    assert v.ask_broken is True
    assert not h.decide(v, h.GATE_MATCH_DECISION).proposes
    # ask 以外なら、その要素だけを捨てる
    v2 = h.verify_response({"results": [{**_el("P-1"), "unexpected": 1}]}, [_p("P-1", "no_ask")])
    assert v2.matches == () and not v2.ask_broken


def test_verify_contradictory_applies_with_exclusion_is_malformed() -> None:
    """``applies=true`` と除外条件の添字が並ぶ要素は形の崩れ (引用を見る前に)。"""
    ps = [_p("P-1", "no_ask"), _p("P-2", "ask")]
    bad_ask = _el("P-2", applies=True, excluded_by=0, quote="作った引用")
    v = h.verify_response({"results": [_el("P-1"), bad_ask]}, ps)
    assert v.ask_broken is True
    assert not h.decide(v, h.GATE_MATCH_DECISION).proposes
    # ask 以外では、その要素だけを捨てる
    v = h.verify_response(
        {"results": [_el("P-1", applies=True, excluded_by=0)]}, [_p("P-1", "no_ask")]
    )
    assert v.matches == () and not v.ask_broken
    # applies=false と除外条件の添字は矛盾しない
    v = h.verify_response({"results": [_el("P-1"), _el("P-2", applies=False, excluded_by=0)]}, ps)
    assert not v.ask_broken and h.decide(v, h.GATE_MATCH_DECISION).proposes


def test_verify_ask_not_applying_is_fine() -> None:
    ps = [_p("P-1", "no_ask"), _p("P-2", "ask")]
    v = h.verify_response({"results": [_el("P-1"), _el("P-2", applies=False)]}, ps)
    assert v.ask_broken is False
    assert h.decide(v, h.GATE_MATCH_DECISION).proposes


def test_verify_non_ask_missing_only_drops_that_element() -> None:
    ps = [_p("P-1", "no_ask"), _p("P-2", "no_ask")]
    v = h.verify_response({"results": [_el("P-1")]}, ps)
    assert [m.ref() for m in v.matches] == ["P-1@1"] and not v.ask_broken


def test_verify_garbage_payload() -> None:
    ps = [_p("P-1", "no_ask")]
    # 外側の形が崩れた応答は「当たらない」ではなく照合の失敗 (置かない)
    for payload in (
        "nope", None, {"results": "x"}, {}, [], [{"results": []}],
        {"results": [], "error": "inference incomplete"},
    ):
        v = h.verify_response(payload, ps)
        assert v.matches == () and v.error == h.MALFORMED_RESPONSE
    v = h.verify_response({"results": "x"}, [_p("P-2", "ask")])
    assert v.error == h.MALFORMED_RESPONSE
    assert not h.decide(v, h.GATE_MATCH_DECISION).proposes
    # 当たる要素が正しくても、外側に余分な欄があれば応答ごと失敗 (Obj-3-2)
    hit = {"precedent_id": "P-1", "version": 1, "applies": True, "excluded_by": None,
           "quote": "x"}
    v = h.verify_response({"results": [hit], "error": "x"}, ps)
    assert v.matches == () and v.error == h.MALFORMED_RESPONSE
    # results が空の配列は正しい形 (どれも当たらない)
    assert h.verify_response({"results": []}, ps).error is None


# --- decide ----------------------------------------------------------------------


def _v(*kinds: tuple[str, str]) -> h.Verified:
    return h.Verified(
        matches=tuple(h.Match(precedent_id=p, version=1, kind=k, quote="q") for p, k in kinds)
    )


def test_decide_kind_must_match_card() -> None:
    # no_human_task だけが当たる判断依頼 → 提案しない
    d = h.decide(_v(("P-1", "no_human_task")), h.GATE_MATCH_DECISION)
    assert not d.proposes and [m.precedent_id for m in d.reference] == ["P-1"]
    # no_ask だけが当たる人手作業 → 提案しない
    d = h.decide(_v(("P-1", "no_ask")), h.GATE_MATCH_OPERATOR_WORK)
    assert not d.proposes
    # 合う kind
    d = h.decide(_v(("P-2", "no_ask"), ("P-1", "no_ask"), ("P-3", "no_human_task")),
                 h.GATE_MATCH_DECISION)
    assert [m.precedent_id for m in d.basis] == ["P-1", "P-2"]
    assert [m.precedent_id for m in d.reference] == ["P-3"]
    assert d.basis_kind == "no_ask"


def test_decide_ask_hit_is_reference_only() -> None:
    d = h.decide(_v(("P-1", "no_ask"), ("P-2", "ask")), h.GATE_MATCH_DECISION)
    assert not d.proposes and len(d.reference) == 2


@pytest.mark.parametrize("gate", [h.GATE_TEMPLATE, h.GATE_NONE])
def test_decide_no_match_gate_shows_nothing(gate) -> None:
    d = h.decide(_v(("P-1", "no_ask")), gate)
    assert d == h.Decision()


def test_draft_body_by_kind() -> None:
    basis = (h.Match(precedent_id="P-1", version=2, kind="no_ask", quote="q"),
             h.Match(precedent_id="P-3", version=1, kind="no_ask", quote="q"))
    assert h.draft_body("no_ask", basis) == (
        "判例 P-1@2, P-3@1 により、この件は担当の判断で決めて進めてよい。"
    )
    assert "人手で行う必要はない" in h.draft_body("no_human_task", basis[:1])
    assert "判断で決めて" not in h.draft_body("no_human_task", basis[:1])


def test_proposal_id_and_plan_hash_stable() -> None:
    plan = h.make_plan(project="p", thread_id="t", head_msg_id="m", material_fp="f",
                       precedents_hash="pv1:x", option_id="__freeform__", target="Bohr",
                       body="本文 \r\n")
    plan2 = dict(plan, body=h.norm_body("本文"))
    assert h.plan_hash(plan) == h.plan_hash(plan2)
    assert h.proposal_id(plan, ["P-2@1", "P-1@1"]) == h.proposal_id(plan, ["P-1@1", "P-2@1"])
    assert h.proposal_id(plan, ["P-1@1"]) != h.proposal_id(plan, ["P-1@2"])


# --- store ----------------------------------------------------------------------------


async def test_store_reads_only_exact_key(tmp_path) -> None:
    store = h.DecisionPrecedentHintStore(str(tmp_path / "db.sqlite"))
    v = _v(("P-1", "no_ask"))
    key = dict(project="p", thread_id="t", head_msg_id="m1", material_fp="f1",
               precedents_hash="pv1:a")
    await store.put(**key, verified=v, tier="light")
    got = await store.get(**key)
    assert got is not None and got.verified == v
    for change in ({"head_msg_id": "m2"}, {"material_fp": "f2"}, {"precedents_hash": "pv1:b"}):
        assert await store.get(**dict(key, **change)) is None


# --- 送信権 (設計 v4 / v5) ----------------------------------------------------------


def _claim_key() -> dict:
    return dict(project="p", thread_id="t", head_msg_id="m1")


async def test_claim_concurrent_only_one_wins(tmp_path) -> None:
    import asyncio

    store = h.DecisionProposalClaimStore(str(tmp_path / "db.sqlite"))
    results = await asyncio.gather(
        *[
            store.claim(**_claim_key(), proposal_id=f"pp1:{i}", subject="g", plan_hash="x")
            for i in range(5)
        ]
    )
    assert sorted(results) == [False, False, False, False, True]


async def test_claim_pending_is_committed_and_visible_to_another_connection(tmp_path) -> None:
    import sqlite3

    db = str(tmp_path / "db.sqlite")
    store = h.DecisionProposalClaimStore(db)
    assert await store.claim(**_claim_key(), proposal_id="pp1:a", subject="g", plan_hash="x")
    with sqlite3.connect(db) as raw:
        assert raw.execute(
            "SELECT state FROM decision_proposal_send_claims"
        ).fetchall() == [("pending",)]


async def test_claim_release_only_pending_then_reclaimable(tmp_path) -> None:
    store = h.DecisionProposalClaimStore(str(tmp_path / "db.sqlite"))
    assert await store.claim(**_claim_key(), proposal_id="a", subject="g", plan_hash="x")
    await store.release(**_claim_key())
    assert await store.get(**_claim_key()) is None
    assert await store.claim(**_claim_key(), proposal_id="a", subject="g", plan_hash="x")
    await store.mark_unknown(**_claim_key())
    await store.release(**_claim_key())  # unknown は消さない
    row = await store.get(**_claim_key())
    assert row is not None and row["state"] == "unknown"
    assert not await store.claim(**_claim_key(), proposal_id="a", subject="g", plan_hash="x")


async def test_claim_mark_sent_single_update(tmp_path) -> None:
    store = h.DecisionProposalClaimStore(str(tmp_path / "db.sqlite"))
    await store.claim(**_claim_key(), proposal_id="a", subject="g", plan_hash="x")
    await store.mark_sent(**_claim_key(), msg_id="msg-9", outcome="changed")
    row = await store.get(**_claim_key())
    assert row["state"] == "sent" and row["msg_id"] == "msg-9" and row["outcome"] == "changed"
    assert row["settled_at"]


async def test_shown_subject_unique_and_stats(tmp_path) -> None:
    db = str(tmp_path / "db.sqlite")
    shown = h.DecisionPrecedentShownStore(db)
    key = dict(project="p", thread_id="t", head_msg_id="m1", material_fp="f",
               precedents_hash="pv1:a")
    subjects = ["proposal:pp1:x|precedent:no_ask", "precedent:P-1@1:basis",
                "precedent:P-2@1:basis", "precedent:P-3@1:reference"]
    await shown.record(**key, subjects=subjects)
    await shown.record(**key, subjects=subjects)  # 2 回目は数えない
    rows = await shown.list_rows()
    assert len(rows) == 4
    claims = h.DecisionProposalClaimStore(db)
    await claims.claim(**_claim_key(), proposal_id="pp1:x", subject="precedent:no_ask",
                       plan_hash="x")
    await claims.mark_sent(**_claim_key(), msg_id="msg-2", outcome="as_suggested")
    st = h.shown_stats(rows, await claims.list_rows())
    # 複数の判例を根拠にした提案を 1 回送っても、提案ごとに 1 件
    assert st["proposals"]["precedent:no_ask"] == {
        "shown": 1, "sent": 1, "as_suggested": 1, "unsettled": 0
    }
    assert st["precedents"]["P-1@1"] == {"basis": 1, "reference": 0}
    assert st["precedents"]["P-3@1"] == {"basis": 0, "reference": 1}
