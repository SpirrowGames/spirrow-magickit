"""Pure classifier for PRs into unprotected bases (T-pr-page-splits-loop-and-ownerless-waits)."""

from __future__ import annotations

import re

import pytest

from magickit.core import develop_pr_classify as c
from magickit.core.develop_pr_classify import (
    Classification,
    Evidence,
    GateVerdict,
    GithubState,
    Ownership,
    Read,
)

H = "a" * 40
OLD = "b" * 40


def _ledger_post(head: str, rid: str | None = None, author: str = c.GATE_LEDGER_AUTHOR) -> dict:
    body = f"VERDICT\n<!-- mindwire:verdict head_sha={head} event=APPROVE -->\n"
    if rid is not None:
        body += f"<!-- test:review_id {rid} -->\n"
    return {"author": author, "content": body}


def _rid(content: str) -> str | None:
    m = re.search(r"test:review_id (\d+)", content)
    return m.group(1) if m else None


def _review(rid: int, state: str, ts: str | None, commit: str = H) -> dict:
    return {
        "id": rid, "state": state, "commit_id": commit, "submitted_at": ts,
        "html_url": f"https://github.com/o/r/pull/1#pullrequestreview-{rid}",
    }


def _gate(reviews: list, ledger: list | None) -> GateVerdict:
    return c.gate_verdict_at_head(Read.of(reviews), Read.of(ledger), H, review_id_of=_rid)


# --- gate verdict ---------------------------------------------------------


def test_gate_read_failures() -> None:
    assert c.gate_verdict_at_head(Read.failed(), Read.of([]), H).kind == c.GV_READ_FAILED
    assert c.gate_verdict_at_head(Read.of([]), Read.failed(), H).kind == c.GV_READ_FAILED


def test_gate_no_ledger_vs_no_verdict_at_head() -> None:
    assert _gate([], None).kind == c.GV_NO_LEDGER
    assert _gate([], [_ledger_post(OLD, "1")]).kind == c.GV_NO_VERDICT_AT_HEAD
    # a marker in someone else's post is not a gate record
    assert _gate([], [_ledger_post(H, "1", author="someone")]).kind == c.GV_NO_VERDICT_AT_HEAD


def test_gate_stage1_records_without_id_are_unidentifiable() -> None:
    # #249 type with today's records: a real RC at H, but no id in the ledger.
    reviews = [_review(9, "CHANGES_REQUESTED", "2026-12-01T00:00:00Z")]
    v = c.gate_verdict_at_head(Read.of(reviews), Read.of([_ledger_post(H)]), H)
    assert v.kind == c.GV_UNIDENTIFIABLE


def test_gate_quoted_marker_in_ordinary_review_is_not_counted() -> None:
    # Obj-2-1: an ordinary APPROVED quoting the marker has an id no record names.
    reviews = [
        _review(1, "CHANGES_REQUESTED", "2026-12-01T00:00:00Z"),
        _review(2, "APPROVED", "2026-12-01T00:05:00Z"),
    ]
    v = _gate(reviews, [_ledger_post(H, "1")])
    assert (v.kind, v.review_id) == (c.GV_RC, 1)


def test_gate_matched_rc_returns_its_link() -> None:
    v = _gate([_review(7, "CHANGES_REQUESTED", "2026-12-01T00:00:00Z")], [_ledger_post(H, "7")])
    assert v == GateVerdict(c.GV_RC, 7, "https://github.com/o/r/pull/1#pullrequestreview-7")


def test_gate_id_on_other_head_is_unidentifiable() -> None:
    reviews = [_review(7, "APPROVED", "2026-12-01T00:00:00Z", commit=OLD)]
    assert _gate(reviews, [_ledger_post(H, "7")]).kind == c.GV_UNIDENTIFIABLE


def test_gate_matched_approve_then_idless_rc_is_unidentifiable() -> None:
    reviews = [_review(1, "APPROVED", "2026-12-01T00:00:00Z"),
               _review(2, "CHANGES_REQUESTED", "2026-12-01T00:01:00Z")]
    assert _gate(reviews, [_ledger_post(H, "1"), _ledger_post(H)]).kind == c.GV_UNIDENTIFIABLE


def test_gate_delayed_post_inversion_is_unidentifiable() -> None:
    # msg-2754: APPROVE submitted first, id-less RC posted, then APPROVE's record.
    reviews = [_review(1, "APPROVED", "2026-12-01T12:00:00Z"),
               _review(2, "CHANGES_REQUESTED", "2026-12-01T12:01:00Z")]
    assert _gate(reviews, [_ledger_post(H), _ledger_post(H, "1")]).kind == c.GV_UNIDENTIFIABLE


def test_gate_idless_record_never_recovers_by_time_on_same_head() -> None:
    # Obj-6-1 fix_cut: clock skew is unbounded, so no "+5 minutes" recovery.
    reviews = [_review(2, "CHANGES_REQUESTED", "2026-12-02T00:00:00Z")]
    ledger = [{**_ledger_post(H), "timestamp": "2026-12-01T00:00:00Z"}, _ledger_post(H, "2")]
    assert _gate(reviews, ledger).kind == c.GV_UNIDENTIFIABLE


def test_gate_orders_by_submitted_at_not_ledger_order() -> None:
    reviews = [_review(1, "APPROVED", "2026-12-01T00:00:00Z"),
               _review(2, "CHANGES_REQUESTED", "2026-12-01T00:01:00Z")]
    # ledger order reversed relative to submission
    v = _gate(reviews, [_ledger_post(H, "2"), _ledger_post(H, "1")])
    assert (v.kind, v.review_id) == (c.GV_RC, 2)


def test_gate_same_submitted_at_is_order_unknown() -> None:
    reviews = [_review(1, "APPROVED", "2026-12-01T00:00:00Z"),
               _review(2, "CHANGES_REQUESTED", "2026-12-01T00:00:00Z")]
    assert _gate(reviews, [_ledger_post(H, "1"), _ledger_post(H, "2")]).kind == c.GV_ORDER_UNKNOWN


def test_gate_unreadable_submitted_at_is_order_unknown() -> None:
    assert _gate([_review(1, "APPROVED", None)], [_ledger_post(H, "1")]).kind == c.GV_ORDER_UNKNOWN


# --- ownership contract --------------------------------------------------


@pytest.mark.parametrize(
    "payload",
    [
        None, [], {}, {"unread": False}, {"unread": False, "evidence": None},
        {"unread": "no", "evidence": []},
        {"unread": False, "evidence": [{"thread": "", "route": "confirmed", "evidence_head": None}]},
        {"unread": False, "evidence": [{"thread": "T", "route": "merged", "evidence_head": None}]},
        {"unread": False, "evidence": [{"thread": "T", "route": "confirmed", "evidence_head": "xyz"}]},
        {"unread": False, "evidence": [{"thread": "T", "route": "confirmed"}]},
        {"unread": False, "evidence": ["T"]},
        # PR #182 gate round 1: unhashable routes, a SHA with a trailing newline.
        {"unread": False, "evidence": [{"thread": "T", "route": [], "evidence_head": None}]},
        {"unread": False, "evidence": [{"thread": "T", "route": {}, "evidence_head": None}]},
        {"unread": False, "evidence": [{"thread": "T", "route": "confirmed",
                                        "evidence_head": "abcdef0\n"}]},
    ],
)
def test_ownership_contract_violations_are_unread(payload: object) -> None:
    assert c.parse_ownership(payload) == c.OWNERSHIP_UNREAD


def test_ownership_valid_with_null_head() -> None:
    got = c.parse_ownership(
        {"unread": False, "evidence": [{"thread": "T1", "route": "confirmed", "evidence_head": None}]}
    )
    assert got == Ownership(False, (Evidence("T1", "confirmed", None),))


# --- classification (msg-2722 table, msg-12298 / 12300 §5) ---------------

_APPROVE = GateVerdict(c.GV_APPROVE, 1, "u1")
_RC = GateVerdict(c.GV_RC, 2, "https://gh/review/2")


def _gh(rollup: str | None = "SUCCESS", mergeable: str = "clean", head_after: str = H,
        rollup_oid: str = H) -> GithubState:
    return GithubState(H, Read.of((rollup_oid, rollup)), Read.of(mergeable), Read.of(head_after))


def _own(*ev: Evidence, unread: bool = False) -> Read[Ownership]:
    return Read.of(Ownership(unread, tuple(ev)))


def test_merge_when_everything_lines_up() -> None:
    assert c.classify(_gh(), _own(), _APPROVE).kind == c.KIND_MERGE


@pytest.mark.parametrize(
    "gh,own,gate",
    [
        (_gh(), Read.failed(), _APPROVE),
        (_gh(), _own(unread=True), _APPROVE),
        (_gh(), _own(), GateVerdict(c.GV_READ_FAILED)),
        (GithubState(H, Read.failed(), Read.of("clean"), Read.of(H)), _own(), _APPROVE),
        (GithubState(H, Read.of((H, "SUCCESS")), Read.failed(), Read.of(H)), _own(), _APPROVE),
        (GithubState(H, Read.of((H, "SUCCESS")), Read.of("clean"), Read.failed()), _own(), _APPROVE),
        (_gh(rollup_oid=OLD), _own(), _APPROVE),
    ],
)
def test_any_read_failure_holds_first(gh: GithubState, own: Read, gate: GateVerdict) -> None:
    assert c.classify(gh, own, gate) == Classification(c.KIND_HOLD, (c.R_READ_FAILED,))


def test_read_failure_outranks_confirmed() -> None:
    # Obj-1-4: a failed mergeable read must not let a confirmed PR vanish.
    gh = GithubState(H, Read.of((H, "SUCCESS")), Read.failed(), Read.of(H))
    assert c.classify(gh, _own(Evidence("T", "confirmed", H)), _APPROVE).kind == c.KIND_HOLD


def test_push_between_rollup_and_ownership_holds() -> None:
    # Obj-2-2: B's confirmed came back, but the head moved to B after we read A.
    got = c.classify(_gh(head_after=OLD), _own(Evidence("T", "confirmed", OLD)), _APPROVE)
    assert got == Classification(c.KIND_HOLD, (c.R_READ_FAILED,))


def test_reviewing_with_approve_success_clean_holds() -> None:
    got = c.classify(_gh(), _own(Evidence("R", "reviewing", OLD)), _APPROVE)
    assert (got.kind, got.reasons) == (c.KIND_HOLD, (c.R_REVIEWING,))


def test_reviewing_with_conflict_notes_it() -> None:
    got = c.classify(_gh(mergeable="dirty"), _own(Evidence("R", "reviewing", None)), _APPROVE)
    assert got.reasons == (c.R_REVIEWING, c.R_CONFLICT_TOO)


def test_old_confirmed_and_reviewing_does_not_merge() -> None:
    got = c.classify(
        _gh(), _own(Evidence("C", "confirmed", OLD), Evidence("R", "reviewing", OLD)), _APPROVE
    )
    assert (got.kind, got.reasons) == (c.KIND_HOLD, (c.R_REVIEWING,))


def test_confirmed_at_head_is_owned_short_sha_ok() -> None:
    assert c.classify(_gh(), _own(Evidence("C", "confirmed", H[:7])), _RC).kind == c.KIND_OWNED


def test_old_confirmed_and_current_handed_is_handed() -> None:
    got = c.classify(
        _gh(), _own(Evidence("C", "confirmed", OLD), Evidence("X", "handed_to_human", H)), _APPROVE
    )
    assert got.kind == c.KIND_HANDED and got.links == (("引き渡し", "X"),)


def test_handed_at_old_head_is_dropped() -> None:
    got = c.classify(_gh(), _own(Evidence("X", "handed_to_human", OLD)), GateVerdict(c.GV_NO_LEDGER))
    assert got.kind == c.KIND_HOLD and got.reasons[0] == c.R_NO_ROUTE_OLD


def test_null_head_confirmed_stays_listed_without_old_head_label() -> None:
    got = c.classify(_gh(), _own(Evidence("C", "confirmed", None)), _APPROVE)
    assert got.kind == c.KIND_MERGE  # not owned: evidence not at the current head
    got = c.classify(_gh(), _own(Evidence("C", "confirmed", None)), GateVerdict(c.GV_UNIDENTIFIABLE))
    assert got.kind == c.KIND_HOLD and c.R_NO_ROUTE in got.reasons
    assert c.R_NO_ROUTE_OLD not in got.reasons


def test_merge_self_on_old_head_new_head_unreviewed() -> None:
    got = c.classify(_gh(), _own(Evidence("C", "confirmed", OLD)), GateVerdict(c.GV_NO_VERDICT_AT_HEAD))
    assert got.reasons == (c.R_NO_ROUTE_OLD, c.R_NO_GATE)


def test_conflict_outranks_rc() -> None:
    # 12298 §5: old head RC, current head conflict -> conflict only.
    got = c.classify(_gh(mergeable="dirty"), _own(), _RC)
    assert got.kind == c.KIND_CONFLICT


def test_rc_is_changes_with_link() -> None:
    got = c.classify(_gh(), _own(), _RC)
    assert got.kind == c.KIND_CHANGES and got.links == (("gate のレビュー", "https://gh/review/2"),)


def test_check_run_success_but_status_failure_holds_on_ci() -> None:
    got = c.classify(_gh(rollup="FAILURE"), _own(), _APPROVE)
    assert got.kind == c.KIND_HOLD and c.R_CI in got.reasons


def test_no_checks_at_all_is_not_success() -> None:
    assert c.R_CI in c.classify(_gh(rollup=None), _own(), _APPROVE).reasons


def test_stage1_249_type_holds_as_unconfirmed_not_no_verdict() -> None:
    got = c.classify(_gh(), _own(), GateVerdict(c.GV_UNIDENTIFIABLE))
    assert c.R_GATE_UNCONFIRMED in got.reasons and c.R_NO_GATE not in got.reasons


def test_order_unknown_and_mergeable_unknown_reasons() -> None:
    got = c.classify(_gh(mergeable="unknown"), _own(), GateVerdict(c.GV_ORDER_UNKNOWN))
    assert got.reasons == (c.R_NO_ROUTE, c.R_ORDER, c.R_MERGEABLE_UNKNOWN)


def test_mergeable_blocked_is_named() -> None:
    got = c.classify(_gh(mergeable="blocked"), _own(), _APPROVE)
    assert got.reasons[-1] == "mergeable が clean でない（blocked）"
