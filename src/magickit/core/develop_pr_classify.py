"""Classify an open PR into an unprotected base: who acts next, and why.

Thread ``spirrow-magickit/T-pr-page-splits-loop-and-ownerless-waits``
(spec: msg-2722, the verbatim filing of spirrow-mindwire msg-12411; design
settled across msg-2745 … msg-2755 and Einstein's go, msg-2756).

The PR page used to list every approved PR into ``develop`` as *ループの
merge 待ち*, including PRs nobody in the loop owns (#249, #678). This module
holds the **pure** half of the fix: given what was read, decide the row.
Nothing here does I/O; the reads live in :mod:`magickit.web.develop_prs`.

Three inputs, each a :class:`Read` so that "read and empty" and "could not
read" never collapse into one another (Obj-1-4):

- the gate's verdict at the current head (:func:`gate_verdict_at_head`);
- the ownership evidence from ``mindwire pr-ownership`` (mindwire PR #704),
  validated by :func:`parse_ownership` (Obj-1-6);
- GitHub's state for that same head: ``statusCheckRollup`` and
  ``mergeable_state``, plus a second read of the head taken *after* the
  ownership read (Obj-2-2).

:func:`classify` then walks msg-2722's table top to bottom.

Identifying the gate's review (Obj-1-1 … Obj-6-1)
-------------------------------------------------

A GitHub review is counted as the gate's only when the gate's own ledger
record names its GitHub **review id** and that id matches a review on the
current head. A login is not enough (the account may also submit ordinary
reviews), and neither is the ``mindwire:verdict`` marker (a human can quote
it into an ordinary review).

Today's ledger records carry no review id (measured on
``T-pr-review-spirrow-playproof-262``, msg-2749 §1), so in stage 1 every
recorded verdict is ``unidentifiable`` and the page never says ``merge`` or
``changes``. The id is read through ``review_id_of``, an argument, so that
stage 2 only has to supply the parser once mindwire records the id.

Records whose id is missing are never ordered by time against identified
ones: any unidentifiable record at the head makes the verdict
``unidentifiable`` (Obj-6-1, fix_cut). A ledger timestamp and a GitHub
``submitted_at`` come from two clocks whose skew nobody bounds, so a time
comparison between them cannot prove which review came last. The
consequence, stated rather than implied: a head that carries an id-less
record stays unidentifiable until a new head is gated.
"""

from __future__ import annotations

import re
from collections.abc import Callable, Sequence
from dataclasses import dataclass
from datetime import datetime
from typing import Any, Generic, TypeVar

T = TypeVar("T")


# --- Read ---------------------------------------------------------------------


@dataclass(frozen=True)
class Read(Generic[T]):
    """One read's outcome: ``ok`` with a value, or failed (no value)."""

    ok: bool
    value: T | None = None

    @staticmethod
    def of(value: T) -> Read[T]:
        return Read(True, value)

    @staticmethod
    def failed() -> Read[Any]:
        return Read(False, None)


# --- gate verdict -------------------------------------------------------------

#: The ledger post's verdict marker (written by the mindwire PR-gate driver).
_VERDICT_MARKER = re.compile(
    r"<!--\s*mindwire:verdict\s+head_sha=([0-9a-fA-F]{40})\b[^>]*-->"
)
#: Author of the gate's ledger post (``T-pr-review-<repo>-<n>``).
GATE_LEDGER_AUTHOR = "naysayer-pr-review"

_APPROVED = "APPROVED"
_CHANGES_REQUESTED = "CHANGES_REQUESTED"

GV_READ_FAILED = "read_failed"
GV_NO_LEDGER = "no_ledger"
GV_NO_VERDICT_AT_HEAD = "no_verdict_at_head"
GV_UNIDENTIFIABLE = "unidentifiable"
GV_APPROVE = "APPROVE"
GV_RC = "RC"
GV_ORDER_UNKNOWN = "order_unknown"


@dataclass(frozen=True)
class GateVerdict:
    """The gate's verdict at one head, with the review it was read from.

    ``review_id`` / ``html_url`` are set for ``APPROVE`` and ``RC`` only,
    so the ``changes`` row links the review this function chose instead of
    the caller choosing again (Obj-1-2).
    """

    kind: str
    review_id: int | None = None
    html_url: str | None = None


def no_review_id(_content: str) -> str | None:
    """Stage 1's ``review_id_of``: today's ledger records carry no id."""
    return None


def _parse_ts(value: Any) -> datetime | None:
    if not isinstance(value, str) or not value:
        return None
    text = value[:-1] + "+00:00" if value.endswith("Z") else value
    try:
        ts = datetime.fromisoformat(text)
    except ValueError:
        return None
    return ts if ts.tzinfo is not None else None


def gate_verdict_at_head(
    reviews: Read[list[dict[str, Any]]],
    ledger: Read[list[dict[str, Any]] | None],
    head: str,
    *,
    review_id_of: Callable[[str], str | None] = no_review_id,
) -> GateVerdict:
    """The gate's verdict on ``head`` (msg-2751 D1''' with Obj-6-1's cut).

    ``ledger`` is the gate ledger thread's messages, ``Read.of(None)`` when
    the search succeeded and found no ledger thread. ``reviews`` is the
    PR's ``/reviews`` payload.

    1. A failed read of either → ``read_failed``.
    2. No ledger thread → ``no_ledger``; no gate record for ``head`` →
       ``no_verdict_at_head``.
    3. Any record for ``head`` whose review id is missing, or names no
       APPROVED / CHANGES_REQUESTED review on ``head`` → ``unidentifiable``.
    4. Otherwise the matched reviews are ordered by GitHub's
       ``submitted_at`` alone: a tie at the latest, or an unreadable
       ``submitted_at`` → ``order_unknown``; else the latest one's state.

    Pinned by ``tests/unit/test_develop_pr_classify.py`` (the
    ``test_gate_*`` cases).
    """
    if not reviews.ok or not ledger.ok:
        return GateVerdict(GV_READ_FAILED)
    if ledger.value is None:
        return GateVerdict(GV_NO_LEDGER)
    head_l = head.lower()
    records: list[str | None] = []
    for msg in ledger.value:
        if not isinstance(msg, dict) or msg.get("author") != GATE_LEDGER_AUTHOR:
            continue
        content = msg.get("content")
        if not isinstance(content, str):
            continue
        if any(m.group(1).lower() == head_l for m in _VERDICT_MARKER.finditer(content)):
            records.append(review_id_of(content))
    if not records:
        return GateVerdict(GV_NO_VERDICT_AT_HEAD)

    by_id: dict[str, dict[str, Any]] = {}
    for r in reviews.value or []:
        if (
            isinstance(r, dict)
            and r.get("id") is not None
            and str(r.get("commit_id") or "").lower() == head_l
            and r.get("state") in (_APPROVED, _CHANGES_REQUESTED)
        ):
            by_id[str(r["id"])] = r
    matched: list[dict[str, Any]] = []
    for rid in records:
        if rid is None or str(rid) not in by_id:
            return GateVerdict(GV_UNIDENTIFIABLE)
        matched.append(by_id[str(rid)])

    stamped = [(_parse_ts(r.get("submitted_at")), r) for r in matched]
    if any(ts is None for ts, _ in stamped):
        return GateVerdict(GV_ORDER_UNKNOWN)
    latest = max(ts for ts, _ in stamped)  # type: ignore[type-var]
    top = {str(r["id"]): r for ts, r in stamped if ts == latest}
    if len(top) != 1:
        return GateVerdict(GV_ORDER_UNKNOWN)
    (review,) = top.values()
    rid_raw = review.get("id")
    return GateVerdict(
        GV_APPROVE if review.get("state") == _APPROVED else GV_RC,
        review_id=rid_raw if isinstance(rid_raw, int) else None,
        html_url=str(review.get("html_url") or "") or None,
    )


# --- ownership ----------------------------------------------------------------

ROUTE_CONFIRMED = "confirmed"
ROUTE_REVIEWING = "reviewing"
ROUTE_HANDED = "handed_to_human"
_ROUTES = frozenset({ROUTE_CONFIRMED, ROUTE_REVIEWING, ROUTE_HANDED})
_SHA = re.compile(r"^[0-9a-fA-F]{7,40}$")


@dataclass(frozen=True)
class Evidence:
    thread: str
    route: str
    evidence_head: str | None


@dataclass(frozen=True)
class Ownership:
    unread: bool
    evidence: tuple[Evidence, ...] = ()


#: What every contract violation becomes: the whole answer is unread.
OWNERSHIP_UNREAD = Ownership(unread=True)


def parse_ownership(payload: Any) -> Ownership:
    """Validate ``mindwire pr-ownership``'s JSON against PR #704's contract.

    Any deviation — not an object, ``unread`` not a bool, ``evidence`` not
    a list, a row with an empty ``thread``, an unknown ``route``, or an
    ``evidence_head`` that is neither null nor 7–40 hex — makes the whole
    answer unread (Obj-1-6 fix_cut). ``evidence_head: null`` is valid.
    Pinned by ``tests/unit/test_develop_pr_classify.py::
    test_ownership_contract_violations_are_unread``.
    """
    if not isinstance(payload, dict):
        return OWNERSHIP_UNREAD
    unread = payload.get("unread")
    rows = payload.get("evidence")
    if not isinstance(unread, bool) or not isinstance(rows, list):
        return OWNERSHIP_UNREAD
    out: list[Evidence] = []
    for row in rows:
        if not isinstance(row, dict):
            return OWNERSHIP_UNREAD
        thread, route = row.get("thread"), row.get("route")
        if "evidence_head" not in row:
            return OWNERSHIP_UNREAD
        head = row.get("evidence_head")
        if not isinstance(thread, str) or not thread.strip():
            return OWNERSHIP_UNREAD
        if route not in _ROUTES:
            return OWNERSHIP_UNREAD
        if head is not None and (not isinstance(head, str) or not _SHA.match(head)):
            return OWNERSHIP_UNREAD
        out.append(Evidence(thread, route, head))
    return Ownership(unread=unread, evidence=tuple(out))


# --- classification -----------------------------------------------------------

KIND_HOLD = "hold"
KIND_OWNED = "owned"
KIND_HANDED = "handed_to_human"
KIND_CONFLICT = "conflict"
KIND_CHANGES = "changes"
KIND_MERGE = "merge"

R_READ_FAILED = "読み取り失敗"
R_REVIEWING = "審査中"
R_CONFLICT_TOO = "衝突あり"
R_NO_ROUTE = "現在の head に対する担当経路を確認できない"
R_NO_ROUTE_OLD = R_NO_ROUTE + "（旧 head 宛て）"
R_NO_GATE = "現在の head に gate の判定なし"
R_GATE_UNCONFIRMED = "現在の head に対する gate の判定を確認できない"
R_ORDER = "判定の順序を確定できない"
R_CI = "CI が SUCCESS でない"
R_MERGEABLE_UNKNOWN = "mergeable が未確定"


@dataclass(frozen=True)
class GithubState:
    """GitHub's reads for one PR, each bound to ``head`` (Obj-1-5, Obj-2-2).

    ``rollup`` is ``(commit oid, statusCheckRollup.state or None)``;
    ``head_after`` is the PR's head read again after the ownership read.
    """

    head: str
    rollup: Read[tuple[str, str | None]]
    mergeable: Read[str]
    head_after: Read[str]


@dataclass(frozen=True)
class Classification:
    kind: str
    reasons: tuple[str, ...] = ()
    #: ``(label, url-or-thread)`` pairs; threads are chatroom thread ids.
    links: tuple[tuple[str, str], ...] = ()


def _head_matches(evidence_head: str | None, head: str) -> bool:
    return evidence_head is not None and head.lower().startswith(evidence_head.lower())


def classify(
    gh: GithubState, ownership: Read[Ownership], gate: GateVerdict
) -> Classification:
    """Walk msg-2722's table top to bottom; the first matching row wins.

    Pinned row by row by ``tests/unit/test_develop_pr_classify.py``.
    """
    head = gh.head
    head_l = head.lower()
    if (
        not ownership.ok
        or ownership.value is None
        or ownership.value.unread
        or gate.kind == GV_READ_FAILED
        or not gh.rollup.ok
        or gh.rollup.value is None
        or gh.rollup.value[0].lower() != head_l
        or not gh.mergeable.ok
        or not gh.head_after.ok
        or str(gh.head_after.value or "").lower() != head_l
    ):
        return Classification(KIND_HOLD, (R_READ_FAILED,))

    # Step 1: confirmed / handed_to_human must name the current head;
    # reviewing is kept whatever head it names.
    kept: list[Evidence] = []
    dropped_old = False
    for ev in ownership.value.evidence:
        if ev.route == ROUTE_REVIEWING or _head_matches(ev.evidence_head, head):
            kept.append(ev)
        elif ev.evidence_head is not None:
            dropped_old = True
    mergeable = gh.mergeable.value or ""
    reviewing = [e for e in kept if e.route == ROUTE_REVIEWING]
    if reviewing:
        reasons = (R_REVIEWING,) + ((R_CONFLICT_TOO,) if mergeable == "dirty" else ())
        return Classification(
            KIND_HOLD, reasons, tuple(("審査中", e.thread) for e in reviewing)
        )
    if any(e.route == ROUTE_CONFIRMED for e in kept):
        return Classification(KIND_OWNED)
    handed = [e for e in kept if e.route == ROUTE_HANDED]
    if handed:
        return Classification(
            KIND_HANDED, ("人に引き渡し済み",), tuple(("引き渡し", e.thread) for e in handed)
        )
    if mergeable == "dirty":
        return Classification(KIND_CONFLICT, ("conflict（人の処置を確認）",))
    if gate.kind == GV_RC:
        return Classification(
            KIND_CHANGES,
            ("gate の判定が RC",),
            (("gate のレビュー", gate.html_url),) if gate.html_url else (),
        )
    ci_ok = gh.rollup.value[1] == "SUCCESS"
    if gate.kind == GV_APPROVE and ci_ok and mergeable == "clean":
        return Classification(KIND_MERGE)

    reasons_l = [R_NO_ROUTE_OLD if dropped_old else R_NO_ROUTE]
    if gate.kind in (GV_NO_LEDGER, GV_NO_VERDICT_AT_HEAD):
        reasons_l.append(R_NO_GATE)
    elif gate.kind == GV_UNIDENTIFIABLE:
        reasons_l.append(R_GATE_UNCONFIRMED)
    elif gate.kind == GV_ORDER_UNKNOWN:
        reasons_l.append(R_ORDER)
    if not ci_ok:
        reasons_l.append(R_CI)
    if mergeable != "clean":
        reasons_l.append(
            R_MERGEABLE_UNKNOWN if mergeable in ("", "unknown")
            else f"mergeable が clean でない（{mergeable}）"
        )
    return Classification(KIND_HOLD, tuple(reasons_l))


def card_eligible(classification: Classification, stale: bool) -> bool:
    """Whether the ループ merge 停滞 card may be shown (Obj-1-7).

    Only ``merge`` rows past the stale cutoff: the card's fixed reason
    ("gate は現在の head を承認済みで conflict もありません") is true of
    those and of nothing else. Pinned by
    ``tests/unit/test_develop_pr_classify.py::test_card_only_for_stale_merge``.
    """
    return classification.kind == KIND_MERGE and stale


__all__: Sequence[str] = (
    "Classification", "Evidence", "GateVerdict", "GithubState", "Ownership",
    "Read", "card_eligible", "classify", "gate_verdict_at_head", "no_review_id",
    "parse_ownership",
)
