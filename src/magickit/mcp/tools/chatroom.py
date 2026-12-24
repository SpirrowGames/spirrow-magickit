"""Chatroom MCP tools — thin wrappers around ChatroomAdapter.

Exposes spirrow-conclair's HTTP endpoints as MCP tools so AI sessions
(Claude.ai / Claude Code) can post / read chatroom messages without
hand-crafting HTTP calls. Each tool delegates to ChatroomAdapter and
forwards the response as-is, including conclair's structured error
envelope (`{error_type, error, details}`) when the upstream returned
4xx/5xx.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import TYPE_CHECKING, Any, Literal, NamedTuple

import httpx
from fastmcp import FastMCP

from magickit.adapters.chatroom import ChatroomAdapter
from magickit.adapters.prismind_factory import prismind_adapter

if TYPE_CHECKING:  # annotations only; build adapters with prismind_adapter()
    from magickit.adapters.prismind import PrismindAdapter
from magickit.config import Settings
from magickit.core.identity_normalize import normalize_identity_key
from magickit.mcp.disposition import (
    HUMAN_ARM,
    KIND_DONE,
    DispositionError,
    owner_unresolved_fallback,
    parse_disposition,
)
from magickit.mcp.confined_principal import caller_is_confined
from magickit.mcp.tools.chatroom_relay import current_principal
from magickit.mcp.pr_gate_ledger import (
    LedgerVerdict,
    fetch_ledger_verdict,
    format_ledger_close_note,
    is_pr_gate_ledger_thread,
    ledger_close_sanction,
    parse_pr_ref,
)
from magickit.mcp.settled_disposition import (
    REASON_CLOSER_LOOKUP_UNAVAILABLE,
    REASON_CLOSER_NOT_CONFIGURED,
    REASON_CLOSER_UNREGISTERED,
    REASON_GATE_DISABLED,
    REASON_HUMAN_CALLER,
    REASON_OWNER_HUMAN,
    REASON_OWNER_IS_AUTHOR,
    REASON_OWNER_LOOKUP_UNAVAILABLE,
    REASON_OWNER_UNRESOLVED,
    REASON_SETTINGS_UNAVAILABLE,
    REASON_THREAD_UNREADABLE,
    assess_settled_disposition,
    format_settled_close_note,
    settled_close_reason,
    settled_close_sanction,
)
from magickit.mcp.system_alert_self_close import (
    REASON_CALLER_UNVERIFIED as REASON_SYSTEM_ALERT_CALLER_UNVERIFIED,
)
from magickit.mcp.system_alert_self_close import (
    REASON_THREAD_UNREADABLE as REASON_SYSTEM_ALERT_THREAD_UNREADABLE,
    assess_system_alert_self_close,
)
from magickit.utils.logging import get_logger

logger = get_logger(__name__)

_settings: Settings | None = None

# ADR-2026-05-29-12 §3: identity_names that are exempt from the
# mandatory embodiment declaration on state-transitioning msgs
# ({handoff, ack, decide} per §4). The "human" identity does not
# operate Magickit as a calling agent (ADR-10 §2.7 "human is the
# above-loop approval layer"); they normally act via Bohr / Heisenberg /
# Einstein. The set is intentionally tiny -- if other actor classes
# need the exemption later, treat that as a separate ADR.
#
# What the key is (T-magickit-product-owner-role, Bohr msg-1801 §A): an exact
# match on the *caller-declared* ``author`` string -- not role, not
# independence_class, and not an identity the server resolved. Magickit has no
# server-side resolution of the chatroom author (``magickit/auth`` is the API
# v2 JWT and is not bound to it), so ADR-2026-11-28-25 D-5's "server-resolved
# identity ``human`` only" is NOT met here and has been returned as unmet to
# spirrow-mindwire T-human-role-registry. Every site that tests membership of
# this tuple inherits that limit: the MCP post / close embodiment checks, the
# web ``_embodiment_missing``, and the I-8 close exemption.
HUMAN_IDENTITY_NAMES = ("human",)

# The role reserved for the identity ``human`` (ADR-2026-11-28-25 D-4 stage 1 /
# D-6). No other identity may newly claim it on a write (``_check_role_allowed``)
# or be granted it (``upsert_identity`` in ``session.py``). Already-stored
# messages that carry it stay readable: nothing on the read path checks roles.
# Since Q-2b, ``upsert_identity`` is refused on Magickit's MCP entry points.
HUMAN_ROLE = "human"

# Roles whose holder's thread is never closed by the machine, alongside the
# identity ``human`` itself and ``independence_class == "human"``. The same
# protection keys as spirrow-mindwire#615's ``settled_close``. Compared
# verbatim: ADR-2026-11-28-25 D-2 makes role names exact lowercase matches.
HUMAN_PROTECTED_ROLES = ("product_owner", HUMAN_ROLE)
HUMAN_INDEPENDENCE_CLASS = "human"

# msg types whose post requires an embodiment declaration (state-
# transitioning per msg-325 §4 N-2 取り込み). close_thread emits a
# decide internally so it's enforced separately by the close wrapper.
#
# G-01 (Einstein, msg-014 / accepted msg-015, msg-016 §1): why `ack` is in
# the mandatory set is not self-evident, so record it here rather than let a
# future reader infer "ack is passive, make it optional". All three entries
# move thread.status (msg-325 §4 / ADR-2026-05-29-12):
#   handoff: active          -> awaiting_reply
#   ack:     awaiting_reply  -> active          (the reverse transition)
#   decide:  active/awaiting_reply -> resolved  (paired with closes_thread)
# `ack` earns its place by being a state transition, not by being effortful.
MANDATORY_EMBODIMENT_MSG_TYPES = ("handoff", "ack", "decide")

# --- second-stage close gate (P3) --------------------------------------
#
# F-07 (Einstein): record *why* this set is what it is, next to the set, so a
# later reader does not have to reconstruct it from a 37-message thread.
#
# Decided in T-magickit-identity-extension msg-003 D-3 / msg-005: closing a
# thread is an integrative act, so it belongs to the roles that carry the work
# forward. `reviewer` and `dogfooder` are deliberately excluded -- both observe
# rather than integrate, and neither should be able to declare a thread
# settled. `Einstein` is excluded structurally rather than by name: its record
# is `allowed_roles=["naysayer"]`, which does not intersect this set, so the
# advisory naysayer cannot close the threads it reviews (the same separation
# the naysayer gate enforces from the other direction).
#
# `human` is NOT in this set and must never be added to it. The human record is
# `allowed_roles=["human"]` (verified live 2026-08-02), which intersects
# nothing here -- so the human is exempted from this stage explicitly (I-8,
# see `_check_close_permitted`) rather than by widening the set. Widening it
# would put "human" into every identity's closeable vocabulary; the exemption
# keeps the effect on the one identity it is meant for.
#
# What this stage is, precisely (msg-041 Q5): a misconfiguration guard, not an
# authorization boundary. `author` is an unauthenticated string at the MCP
# layer, so anyone determined to bypass this can pass a name that is exempt.
# It stops a correctly-behaving actor from closing what its role does not
# cover; it does not stop a dishonest one, and no wording here should suggest
# otherwise. Authenticating `author` is a separate, pre-existing concern and
# is deliberately not in this change's scope.
#
# `product_owner` (T-magickit-product-owner-role, ADR-2026-11-28-25) is the
# role that is to succeed `human` for the person who owns the product. It is
# added here so that a holder can close, and it is granted to no identity by
# this change, so today it changes no traffic. That is not a reversal of the
# rule above: `human` itself is still NOT in this set and still must never be.
# Note the double effect -- this set is read for closer capability (here and in
# `_settled_identity_refusal`), while `product_owner` on an *owner* is a
# protection key (`HUMAN_PROTECTED_ROLES`) that stops the machine closing the
# holder's thread.
CLOSEABLE_ROLES = ("implementer", "integrator", "product_owner", "proposer")


# --- close detection (T-close-detection-truthiness-seam) --------------
#
# "Does this ``chatroom_post_message`` call resolve its thread?" is a
# yes/no question whose answer decides which role gate fires
# (``_check_close_permitted`` vs ``_check_role_allowed``) and whether the
# close policies run (``_enforce_close_policies``). The answer had been
# expressed inline as ``msg_type == "decide" and bool(closes_thread)`` at
# two ingress sites (MCP tool and the browser POST handler). Two copies
# of the same predicate is dual management (Principle 2) — the two can
# drift, and a drift here is the "gate exists but the caller-path never
# reaches it" class of defect the close gate exists to prevent.
#
# Einstein's advisory (msg-244): don't paper over the seam by measuring
# and mimicking Conclair's own string-parsing rules on the far side of
# the wire — remove the ambiguity at Magickit's ingress instead. Human
# direction (msg-779) and the PR-gate advisory (msg-731): eliminate the
# residual dual-management where a predicate normalized internally *and*
# the caller normalized again for the adapter forward. Einstein's
# blocking on the tuple design (msg-783): the return value itself must
# be structurally safe against Python's default "non-empty container →
# truthy" trap so that ``if _classify_closes(...):`` cannot silently
# misroute the gate.
#
# The resulting SSOT is one function returning one dataclass, and it is
# the only place close detection lives on the Magickit side:
#
#   ``_classify_closes`` takes the raw ingress ``msg_type`` and
#   ``closes_thread`` string and returns a ``_CloseClassification`` in
#   a single pass. The two outputs — the gate-routing boolean
#   (``is_close``) and the canonical ``str | None`` forwarded to Conclair
#   (``closes_thread_norm``) — are computed together, so they cannot
#   drift, and the normalization knowledge lives at exactly one
#   evaluation site. Callers unpack the object and use both attributes;
#   they never re-derive either one, so no dual-management remains.
#
#   ``_CloseClassification`` is a ``frozen=True`` dataclass with
#   ``__bool__`` overridden to return ``is_close``. That means:
#     - ``frozen=True``: the object cannot mutate between the gate
#       decision and the adapter-forward step (structural invariant, not
#       caller discipline).
#     - ``__bool__`` returns ``is_close``: even an accidental direct
#       truthiness check (``if _classify_closes(...):``) degrades to the
#       gate decision instead of Python's default "non-empty object →
#       True" — which would invariantly route to the close gate. This
#       pins msg-783's blocking objection at the type layer, not the
#       caller-discipline layer.
#   (No ``slots=True``: Einstein's msg-785 advisory correctly noted that
#   ``slots`` protects only against runtime attribute injection — which
#   ``frozen=True`` already prevents — and does not stop a source-level
#   field addition. Human direction (msg following msg-789) instructed
#   removing it as unnecessary boilerplate for this goal.)
#
# Conclair-side baseline (spirrow-conclair @ current main, recorded here
# so a future reader can see the "what we chose not to mimic"):
#   - ``services.integrity.assert_closes_thread_rule``: ``closes_thread is
#     None`` short-circuits as "not a close"; anything else (including
#     the empty string ``""``) is treated as a close attempt and then
#     checked against ``thread_id``.
#   - ``services.status_transition.compute_transition``:
#     ``new_msg.type == "decide" and new_msg.closes_thread ==
#     thread.thread_id`` — only an exact thread_id match actually
#     resolves the thread.
#   - ``schemas.message.PostMessageRequest``: ``closes_thread: str | None
#     = None`` with ``str_strip_whitespace=True``.
# Because ``_classify_closes`` collapses ``""`` to ``None`` before either
# output is produced, and callers forward ``closes_thread_norm``
# verbatim, Conclair only ever sees ``None`` or a non-empty string —
# never ``""`` — so the empty-string edge case Conclair tolerates cannot
# arise on this wire in the first place. That is what lets this helper
# stop where it stops: it does not need to know what Conclair does with
# ``""`` because Magickit never sends it.


@dataclass(frozen=True)
class _CloseClassification:
    """SSOT result of ``_classify_closes``: gate routing + wire value.

    ``is_close`` decides which role gate fires (``_check_close_permitted``
    when true, ``_check_role_allowed`` otherwise). ``closes_thread_norm``
    is the ``str | None`` forwarded to the adapter (and thus to Conclair)
    as the ``closes_thread`` field. Both are computed together in one
    pass so they cannot drift.

    ``__bool__`` returns ``is_close`` so an accidental direct truthiness
    check (``if classification:``) degrades to the gate decision rather
    than Python's default "non-empty object → True" — which would
    invariantly route to the close gate regardless of input. Defense-in-
    depth for an authorization-routing return value (msg-783 blocking).
    ``frozen=True`` pins the object against mutation between the gate
    decision and the adapter-forward step.
    """

    is_close: bool
    closes_thread_norm: str | None

    def __bool__(self) -> bool:
        return self.is_close


def _classify_closes(msg_type: str, raw: str | None) -> _CloseClassification:
    """Single-source-of-truth close classifier.

    Takes the raw ingress ``msg_type`` and ``closes_thread`` string and
    returns a ``_CloseClassification`` carrying both the gate-routing
    boolean and the canonical ``str | None`` wire value. One evaluation,
    two outputs — structurally impossible to drift, and normalization
    knowledge lives in exactly one place.

    Empty ``str`` and ``None`` collapse to ``None`` (Magickit's canonical
    "not a close" marker). Any non-empty string is preserved verbatim as
    data (Conclair compares this against ``thread.thread_id``; the
    string's *meaning* is Conclair's to judge, not ours at this seam).
    A close is exactly a ``decide`` msg carrying a non-None normalized
    ``closes_thread``.

    Both ingress paths (the MCP ``chatroom_post_message`` tool and the
    browser POST handler in ``web/chatroom_writes.py``) call this and no
    other. A second copy elsewhere is the dual-management fault this
    helper exists to prevent; ``test_close_detection_ssot.py`` pins
    that neither ingress site contains a stray truthiness-on-the-
    closes-thread copy or a re-introduction of the retired
    two-function API.
    """
    normalized = raw or None
    return _CloseClassification(
        is_close=(msg_type == "decide" and normalized is not None),
        closes_thread_norm=normalized,
    )


# --- design-decide naysayer gate ---------------------------------------
#
# Binding design threads (those carrying the configured gate tag) may only
# be closed (decide) when a *fresh* independent-naysayer review approves, or
# a human supplies an explicit override. This enforces "proposer cannot
# silently overrule the advisory naysayer to land a binding design
# decision" structurally, at Magickit's single role/enforcement point.
#
# A "substantive" message — one whose appearance *after* a review makes that
# review stale — is any proposer/implementer-origin message except a bare
# `ack` / read-cursor bookkeeping. We approximate "proposer/implementer
# origin" as "not the naysayer and not the human": the naysayer's own
# follow-ups and human override notes must not invalidate their own review.
SUBSTANTIVE_MSG_TYPES = (
    "propose", "question", "answer", "decide", "report", "handoff",
)

# Reserved per-message tag carrying the naysayer's verdict (messages have a
# `tags` list but no free-form metadata dict in the Conclair schema, so the
# verdict rides on a reserved tag; a `VERDICT:` body line is the fallback).
VERDICT_TAG_PREFIX = "verdict:"

_VERDICT_APPROVE = "approve"
_VERDICT_REQUEST_CHANGES = "request_changes"
_VERDICT_SYNONYMS = {
    "approve": _VERDICT_APPROVE,
    "approved": _VERDICT_APPROVE,
    "endorse": _VERDICT_APPROVE,
    "endorsed": _VERDICT_APPROVE,
    "request_changes": _VERDICT_REQUEST_CHANGES,
    "request-changes": _VERDICT_REQUEST_CHANGES,
    "changes": _VERDICT_REQUEST_CHANGES,
    "reject": _VERDICT_REQUEST_CHANGES,
    "rejected": _VERDICT_REQUEST_CHANGES,
}


def _normalize_verdict(raw: str) -> str | None:
    """Map a raw verdict token to ``approve`` / ``request_changes`` / None."""
    return _VERDICT_SYNONYMS.get(raw.strip().lower())


def _parse_msg_verdict(msg: dict[str, Any]) -> str | None:
    """Extract a naysayer verdict from a message, or None if absent.

    Primary form: a reserved tag ``verdict:<value>`` on the message.
    Fallback: the last ``VERDICT: <value>`` line in the body (case-
    insensitive). Returns the normalized verdict or None when neither a
    tag nor a body line yields a recognized verdict.
    """
    for tag in msg.get("tags") or []:
        if isinstance(tag, str) and tag.strip().lower().startswith(VERDICT_TAG_PREFIX):
            verdict = _normalize_verdict(tag.split(":", 1)[1])
            if verdict is not None:
                return verdict
    # Body fallback: scan lines bottom-up for a `VERDICT: x` marker.
    content = msg.get("content") or ""
    for line in reversed(content.splitlines()):
        stripped = line.strip()
        if stripped.lower().startswith("verdict:"):
            verdict = _normalize_verdict(stripped.split(":", 1)[1])
            if verdict is not None:
                return verdict
    return None


# The persisted role the latest naysayer APPROVE must carry to authorize an
# ``allow``. Must equal the role Conclair checks for kind="naysayer_approved"
# (W-6 D-2a/D-2b-ii). Not used to find the latest verdict (D-2b-i).
NAYSAYER_ROLE = "naysayer"


def _latest_naysayer_review(
    messages: list[dict[str, Any]], naysayer_identities: tuple[str, ...]
) -> tuple[int, dict[str, Any], str] | None:
    """Return (index, msg, verdict) of the latest naysayer verdict msg.

    The latest message authored by an identity in ``naysayer_identities`` that
    carries a parseable verdict; None when there is none. Messages are assumed
    to be in chronological (msg_id) order.

    The persisted role is deliberately NOT part of this search (W-6 D-2b-i,
    msg-1162): a later verdict must always shadow an earlier one, so a
    role-less REQUEST_CHANGES still invalidates a prior APPROVE. The role is
    checked only when the latest verdict would authorize an ``allow`` (D-2b-ii,
    in :func:`_assess_naysayer_review`).
    """
    found: tuple[int, dict[str, Any], str] | None = None
    for idx, msg in enumerate(messages):
        if msg.get("author") in naysayer_identities:
            verdict = _parse_msg_verdict(msg)
            if verdict is not None:
                found = (idx, msg, verdict)
    return found


def _first_substantive_after(
    messages: list[dict[str, Any]],
    after_index: int,
    naysayer_identities: tuple[str, ...],
    human_identities: tuple[str, ...],
) -> dict[str, Any] | None:
    """First proposer/implementer substantive msg after ``after_index``.

    Used for freshness: such a message means the review predates new
    substantive discussion and must be re-issued. Naysayer and human
    messages are ignored (they don't invalidate the naysayer's own review).
    """
    for msg in messages[after_index + 1:]:
        if msg.get("type") not in SUBSTANTIVE_MSG_TYPES:
            continue
        author = msg.get("author")
        if author in naysayer_identities or author in human_identities:
            continue
        return msg
    return None


def _gate_error(error_type: str, message: str, **details: Any) -> dict[str, Any]:
    """Build a naysayer-gate rejection envelope (project error_type convention)."""
    return {"error_type": error_type, "error": message, "details": details}


def _format_override_note(author: str, reason: str) -> str:
    """Machine-readable override line appended to the decide msg body.

    Recorded in the persisted decide message (and thus the audit trail) so a
    human override of the gate is never silent (req: override は理由付きで
    decide msg / 監査イベントに記録).
    """
    return (
        f"\n\n---\n[naysayer-gate-override] author={author} "
        f"reason={reason.strip()}"
    )


def _assess_naysayer_gate(
    *,
    thread: dict[str, Any],
    messages: list[dict[str, Any]],
    naysayer_identities: tuple[str, ...],
    gate_tag: str,
    human_identities: tuple[str, ...],
    author: str,
    override_reason: str,
) -> dict[str, Any]:
    """Pure decision for the naysayer gate on a close/decide.

    Returns one of:
    - ``{"action": "allow", "gated": bool, ...}`` — proceed unchanged. When
      ``gated`` is True the dict also carries ``review_msg_id``: the fresh
      APPROVE that justified the close.
    - ``{"action": "override", "note": str}`` — human override engaged;
      caller appends ``note`` to the decide body, then proceeds.
    - ``{"action": "block", "envelope": {...}}`` — return the error envelope.

    A human's override reason no longer short-circuits the review (W-6 D-4a).
    The review is evaluated first; a fresh APPROVE yields ``allow`` with no
    ``[naysayer-gate-override]`` note, because nothing was bypassed. Only when
    there is no fresh APPROVE does the reason engage the override, so whether
    prose was written no longer decides which evidence is looked at.
    """
    if gate_tag not in (thread.get("tags") or []):
        return {"action": "allow", "gated": False}

    # Gated thread. An override must come from a human identity and carry a
    # reason; a non-human passing one is refused first, as before (an agent
    # cannot self-override, even when a review would pass).
    if override_reason and override_reason.strip():
        if author not in human_identities:
            return {
                "action": "block",
                "envelope": _gate_error(
                    "NaysayerOverrideForbiddenError",
                    "naysayer-gate override is restricted to human identities "
                    f"(author={author!r} is not in {list(human_identities)}); "
                    "a proposer/implementer agent cannot self-override",
                    author=author,
                    human_identities=list(human_identities),
                ),
            }
        assessed = _assess_naysayer_review(
            messages=messages, naysayer_identities=naysayer_identities,
            gate_tag=gate_tag, human_identities=human_identities,
        )
        if assessed["action"] == "allow":
            return assessed
        return {"action": "override", "note": _format_override_note(author, override_reason)}

    return _assess_naysayer_review(
        messages=messages, naysayer_identities=naysayer_identities,
        gate_tag=gate_tag, human_identities=human_identities,
    )


def _assess_naysayer_review(
    *,
    messages: list[dict[str, Any]],
    naysayer_identities: tuple[str, ...],
    gate_tag: str,
    human_identities: tuple[str, ...],
) -> dict[str, Any]:
    """The review half of the gate: ``allow`` on a fresh APPROVE, else ``block``.

    Split out so the override path (D-4a) runs exactly the same evaluation as
    the no-override path rather than a second copy of it.
    """
    review = _latest_naysayer_review(messages, naysayer_identities)
    if review is None:
        return {
            "action": "block",
            "envelope": _gate_error(
                "NaysayerReviewRequiredError",
                "this binding-design thread requires a fresh independent "
                "naysayer review before it can be closed; none was found. "
                "Summon a naysayer to review, or pass naysayer_override_reason "
                "as a human identity.",
                gate_tag=gate_tag,
                naysayer_identities=list(naysayer_identities),
            ),
        }

    review_index, review_msg, verdict = review
    stale_by = _first_substantive_after(
        messages, review_index, naysayer_identities, human_identities
    )
    if stale_by is not None:
        return {
            "action": "block",
            "envelope": _gate_error(
                "NaysayerReviewStaleError",
                f"the naysayer review ({review_msg.get('msg_id')}) is stale: "
                f"substantive message {stale_by.get('msg_id')} "
                f"(type={stale_by.get('type')}, author={stale_by.get('author')}) "
                "was posted after it. Re-request a naysayer review of the "
                "current state, or pass a human override.",
                review_msg_id=review_msg.get("msg_id"),
                stale_by_msg_id=stale_by.get("msg_id"),
            ),
        }

    if verdict == _VERDICT_APPROVE:
        # W-6 D-2b-ii/iii: an APPROVE authorizes ``allow`` only when the msg
        # persists role == "naysayer" -- the same predicate Conclair checks on
        # a kind="naysayer_approved" review_msg_id (D-2a), so an ``allow``
        # here can never become a 422 on the write. A role-less latest
        # APPROVE does not fall back to an earlier role-carrying one: the
        # latest verdict decides.
        if review_msg.get("role") != NAYSAYER_ROLE:
            return {
                "action": "block",
                "envelope": _gate_error(
                    "NaysayerReviewRequiredError",
                    f"the latest naysayer verdict ({review_msg.get('msg_id')}) "
                    f"is an APPROVE but does not carry role={NAYSAYER_ROLE!r} "
                    f"(role={review_msg.get('role')!r}), so it cannot sanction "
                    "the close. Have the naysayer re-post the review with its "
                    "role, or pass naysayer_override_reason as a human identity.",
                    gate_tag=gate_tag,
                    review_msg_id=review_msg.get("msg_id"),
                    naysayer_identities=list(naysayer_identities),
                ),
            }
        return {"action": "allow", "gated": True, "review_msg_id": review_msg.get("msg_id")}

    # Fresh review exists but requested changes.
    return {
        "action": "block",
        "envelope": _gate_error(
            "NaysayerChangesRequestedError",
            f"the naysayer review ({review_msg.get('msg_id')}) requested changes "
            "and they are not yet approved. Address them and obtain a fresh "
            "approving review, or pass naysayer_override_reason as a human "
            "identity.",
            review_msg_id=review_msg.get("msg_id"),
            verdict=verdict,
        ),
    }


def _format_approved_close_note(author: str, review_msg_id: str, reason: str) -> str:
    """Machine-readable line keeping a human's reason on an approved close.

    W-6 D-4a: a fresh APPROVE means nothing was bypassed, so the close carries
    no ``[naysayer-gate-override]`` note. The prose the human wrote must still
    land somewhere durable; on a non-owner force-close it rides the
    ``[owner-override-by-human]`` note and ``owner_override_reason``, and on
    every other approved close (the owner closing their own gated thread) it
    lands here, in the persisted decide body.
    """
    return (
        f"\n\n---\n[naysayer-approved-close] author={author} "
        f"review={review_msg_id} reason={reason.strip()}"
    )


def _format_owner_override_note(author: str, thread_owner: str | None, reason: str) -> str:
    """Machine-readable line recording a human force-close of a non-owned thread.

    Mirrors the naysayer-override note (ADR-2026-06-04-19 D-5 audit
    requirement): the decide body carries "who force-closed whose thread, and
    why" in addition to the structured Conclair audit event.
    """
    return (
        f"\n\n---\n[owner-override-by-human] author={author} "
        f"owner={thread_owner} reason={reason.strip()}"
    )


def _now() -> datetime:
    """The clock the settled-disposition grace is measured against (patchable)."""
    return datetime.now(UTC)


def _settled_refusal(reason: str, detail: str, **details: Any) -> dict[str, Any]:
    """Refusal envelope for close carve-out (4) ``settled_disposition``.

    ``details.reason`` is the machine-readable code (the ``REASON_*`` constants
    in :mod:`magickit.mcp.settled_disposition`); the prose is for a human.
    """
    return {
        "action": "block",
        "envelope": _gate_error(
            "SettledDispositionNotClosableError",
            f"this thread cannot be closed as settled: {detail}",
            reason=reason,
            **details,
        ),
    }


# --- close authority: the permission half of the close policies ----------
#
# PR-C0 (T-unit4-turn-request-idempotency, Bohr msg-2290 §3 / msg-2292 §1,
# human ruling msg-2224 A). Every "who may close this" check on the close path
# lives in this section, and nowhere else in ``_enforce_close_policies``:
#
# - ``_author_is_human``                  -- the human may force-close (2)
# - ``_settled_caller_refusal``           -- carve-out (4): not the human,
#                                            settings loaded, configured closer
# - ``_settled_owner_is_author_refusal``  -- carve-out (4): not the owner
# - ``_settled_identity_refusal``         -- carve-out (4): registered closer,
#                                            non-human owner (Prismind)
# - ``_ledger_carve_out_applies``         -- carve-out (3): non-human non-owner
#                                            on a driver-opened ledger thread
#
# ``_enforce_close_policies`` calls each of them at the point it always made
# that check, because the order in which a refusal wins is part of its
# contract (pinned by tests/unit/test_close_policy_golden.py::
# test_close_policies_match_the_pre_refactor_golden). What it keeps
# for itself is the state: the fresh APPROVE, whether a reason is required, the
# ledger verdict, the settled head and the audit notes.
#
# ``_close_authority`` runs the same predicates for one stored close, with no
# state proof at all. It is what an idempotent replay (PR-C) runs every time:
# the ruling keeps the permission checks on a replay and skips only the state
# checks.
#
# The author is self-declared today: Magickit has no authenticated caller, so
# these checks compare names (ADR-2026-06-04-18 L73, as cited in ruling
# msg-2224; I cannot read that ADR's text and have not verified the line). The
# split keeps the trust boundary where it was rather than widening it, and puts
# the checks in one place so that an authenticated posting path (mindwire
# T-role-sessions-cannot-post-to-related-threads ruling C) can swap the
# principal here once. One check is not here yet: a non-human passing
# ``naysayer_override_reason`` is refused inside the pure
# ``_assess_naysayer_gate``, which takes the human set as an argument.


def _author_is_human(author: str) -> bool:
    """Whether ``author`` is the human identity (by name; self-declared)."""
    return author in HUMAN_IDENTITY_NAMES


def _settled_caller_refusal(author: str) -> dict[str, Any] | None:
    """Carve-out (4), the checks that need no thread: who may ask for it.

    The human closes with ``owner_override_reason`` instead; a deployment with
    no settings cannot say who is configured; and only a configured closer may
    use the carve-out (``settled_close.closers`` ships empty).
    """
    if _author_is_human(author):
        return _settled_refusal(
            REASON_HUMAN_CALLER,
            "the human closes with owner_override_reason, not this carve-out.",
            author=author,
        )
    if _settings is None:
        return _settled_refusal(
            REASON_SETTINGS_UNAVAILABLE, "magickit settings are not loaded."
        )
    if author not in _settings.settled_close_closers:
        # Ships empty: no closer is configured until the Tier-C enablement.
        return _settled_refusal(
            REASON_CLOSER_NOT_CONFIGURED,
            f"{author!r} is not a configured settled_close closer "
            f"(configured: {list(_settings.settled_close_closers)}).",
            author=author,
        )
    return None


def _settled_owner_is_author_refusal(author: str, owner: Any) -> dict[str, Any] | None:
    """Carve-out (4): the owner needs no carve-out to close their own thread."""
    if isinstance(owner, str) and owner == author:
        return _settled_refusal(
            REASON_OWNER_IS_AUTHOR,
            "the closer owns this thread and needs no carve-out; close it "
            "without settled_head_msg_id.",
            author=author,
        )
    return None


def _ledger_carve_out_applies(author: str, thread: dict[str, Any]) -> bool:
    """Carve-out (3)'s caller: a non-human closing someone else's ledger thread.

    The human already has (2), and the owner never needed a bypass at all.
    """
    return (
        not _author_is_human(author)
        and author != thread.get("owner")
        and is_pr_gate_ledger_thread(thread)
    )


#: The ``close_sanction.kind`` values Conclair stores. Conclair records a
#: sanction only for a close whose author is not the owner, and then ``None``
#: on the wire is recorded as ``unspecified``; an owner's close and a post
#: that does not close carry no sanction, which replay-check returns as
#: ``close_sanction_kind: null`` (spirrow-conclair ``api/messages.py`` at
#: ``5cc7534``).
SANCTION_UNSPECIFIED = "unspecified"
SANCTION_HUMAN_OVERRIDE = "human_override"
SANCTION_NAYSAYER_APPROVED = "naysayer_approved"
SANCTION_PR_GATE_LEDGER = "pr_gate_ledger"
SANCTION_SETTLED_DISPOSITION = "settled_disposition"

REPLAY_AUTHORITY_UNPROVABLE = "ReplayAuthorityUnprovable"
CLOSE_AUTHORITY_REFUSED = "CloseAuthorityRefusedError"


def _unprovable(detail: str, **details: Any) -> dict[str, Any]:
    return _gate_error(
        REPLAY_AUTHORITY_UNPROVABLE,
        f"the authority for this stored close cannot be checked: {detail}",
        **details,
    )


def _authority_refused(detail: str, **details: Any) -> dict[str, Any]:
    return _gate_error(
        CLOSE_AUTHORITY_REFUSED, f"this author may not make this close: {detail}", **details
    )


async def _close_authority(
    *,
    author: str,
    thread: dict[str, Any] | None,
    kind: Any,
    owner_override: Any,
) -> dict[str, Any] | None:
    """The permission checks for one stored close, and no state proof.

    ``kind`` and ``owner_override`` are what the stored close recorded;
    ``thread`` is the thread as read *now*, so every check is made against the
    current owner and tags (Einstein msg-2293: a changed owner refuses the
    former owner's replay). Returns an error envelope, or ``None`` to allow.

    ``kind`` and ``owner_override`` are the values Conclair's replay-check
    returns, which are the values it *recorded*, not the ones Magickit sent:
    Conclair stores ``owner_override`` as ``bool(sent) and author != owner``
    (spirrow-conclair ``api/messages.py`` lines 247 and 363 at ``5cc7534``,
    older than the idempotency work). So a human closing a thread they own,
    sent with ``owner_override=True`` and no sanction, comes back as
    ``owner_override=False`` with kind ``None``.

    The table is Bohr msg-2292 §1 as amended by msg-2326 §2 and msg-2541 §2;
    each row runs the same predicates the first post ran for that kind (pinned
    per row by
    tests/unit/test_close_authority.py::test_each_kind_allows_and_refuses):

    ================================  =========================================
    stored close                      permission checked now
    ================================  =========================================
    ``owner_override=False``,         ``author`` is the current owner, or
    kind ``None`` / unspecified       ``_author_is_human(author)``
    ``owner_override=True``,          ``_author_is_human(author)``, or
    kind unspecified                  ``_ledger_carve_out_applies``
    ``human_override``,               ``author`` is the human
    ``naysayer_approved``
    ``pr_gate_ledger``                ``_ledger_carve_out_applies``
    ``settled_disposition``           ``_settled_caller_refusal``, not the
                                      owner, ``_settled_identity_refusal``
    anything else                     refused, ``ReplayAuthorityUnprovable``
    ================================  =========================================

    The two unspecified rows are the closes the first post makes without a
    sanction: a human closing their own thread or an ownerless one (first
    post: ``owner_override = is_human``), and a ledger close whose GitHub
    evidence was short (first post: the ledger carve-out). Each row checks
    the predicate that first post checked, so a replay is never allowed more
    than the first post was. A non-human former owner is still refused once
    the owner changes (Einstein msg-2293). Every close the first post can
    store passes on Conclair's recorded values, pinned by
    tests/unit/test_close_authority.py::test_it_agrees_with_the_close_policies_on_every_allowed_close.

    "Anything else" includes ``owner_override=True`` with kind ``None``, a
    claimed kind with ``owner_override=False``, an unknown or non-string
    kind, a non-bool ``owner_override`` and a thread that could not be read:
    fail-closed (pinned by
    tests/unit/test_close_authority.py::test_unprovable_stored_closes_are_refused).

    A post that does not close the thread has no close authority to check;
    callers do not call this for one. The closeable-role stage
    (``_check_close_permitted``) is not repeated here: it is one of the gates
    every post runs, replay or not.
    """
    if not isinstance(thread, dict):
        return _unprovable("the thread could not be read.", author=author)
    owner = thread.get("owner")
    if not isinstance(owner_override, bool):
        return _unprovable(
            f"owner_override is {owner_override!r}, not a bool.", author=author
        )
    if kind is not None and not isinstance(kind, str):
        return _unprovable(f"close_sanction kind is {kind!r}.", author=author)

    if owner_override is False:
        if kind not in (None, SANCTION_UNSPECIFIED):
            return _unprovable(
                f"a close without owner_override records kind {kind!r}.",
                author=author, kind=kind,
            )
        if (isinstance(owner, str) and owner == author) or _author_is_human(author):
            return None
        return _authority_refused(
            f"{author!r} is not the thread's owner ({owner!r}) and not the human.",
            author=author, owner=owner, kind=kind,
        )

    if kind == SANCTION_UNSPECIFIED:
        if _author_is_human(author) or _ledger_carve_out_applies(author, thread):
            return None
        return _authority_refused(
            "a close with no recorded sanction is the human's, or a PR-gate "
            f"ledger close; {author!r} is neither here.",
            author=author, owner=owner, kind=kind,
        )

    if kind in (SANCTION_HUMAN_OVERRIDE, SANCTION_NAYSAYER_APPROVED):
        if not _author_is_human(author):
            return _authority_refused(
                f"a {kind} close is the human's; {author!r} is not.",
                author=author, kind=kind,
            )
        return None
    if kind == SANCTION_PR_GATE_LEDGER:
        if not _ledger_carve_out_applies(author, thread):
            return _authority_refused(
                "the PR-gate ledger carve-out is for a non-human, non-owner "
                "author on a driver-opened PR-review thread.",
                author=author, owner=owner, kind=kind,
            )
        return None
    if kind == SANCTION_SETTLED_DISPOSITION:
        refusal = _settled_caller_refusal(author) or _settled_owner_is_author_refusal(
            author, owner
        )
        if refusal is None:
            if not isinstance(owner, str) or not owner.strip():
                return _unprovable("the thread has no owner to check.", author=author)
            refusal = await _settled_identity_refusal(author=author, owner=owner)
        return None if refusal is None else refusal["envelope"]
    return _unprovable(
        f"owner_override is set and the close records kind {kind!r}, which "
        "names no permission to check.",
        author=author, kind=kind,
    )


async def _settled_identity_refusal(*, author: str, owner: str) -> dict[str, Any] | None:
    """The Prismind half of carve-out (4): who closes, and whose thread it is.

    - the closer must be a *registered* identity able to act as a closeable
      role. The closeable_roles stage that already ran exempts unregistered
      authors (legacy traffic); this carve-out does not inherit that.
    - the owner must be a registered identity that is not the human. A human
      owner closes with one force-close (msg-8172 §3), so the machine never
      closes their thread; an owner the registry cannot place is not provably
      non-human, so it is refused too.

    Any lookup that does not answer is a refusal (fail-closed).
    """
    closer = await _lookup_identity(author)
    if closer.is_unavailable:
        return _settled_refusal(
            REASON_CLOSER_LOOKUP_UNAVAILABLE,
            f"the closer {author!r} could not be looked up ({closer.reason_or_raise()}).",
            author=author,
        )
    if not closer.found or not (set(closer.allowed_roles) & set(CLOSEABLE_ROLES)):
        return _settled_refusal(
            REASON_CLOSER_UNREGISTERED,
            f"the closer {author!r} is not a registered identity able to act as one "
            f"of {list(CLOSEABLE_ROLES)}.",
            author=author,
        )

    if owner in HUMAN_IDENTITY_NAMES or normalize_identity_key(owner) in HUMAN_IDENTITY_NAMES:
        return _settled_refusal(
            REASON_OWNER_HUMAN,
            f"the owner {owner!r} is the human; a human-owned thread is never "
            "closed by the machine.",
            owner=owner,
            protection_keys=["identity_name"],
        )
    lookup = await _lookup_identity_normalized(owner)
    if lookup.is_unavailable:
        return _settled_refusal(
            REASON_OWNER_LOOKUP_UNAVAILABLE,
            f"the owner {owner!r} could not be looked up ({lookup.reason_or_raise()}).",
            owner=owner,
        )
    if not lookup.found:
        return _settled_refusal(
            REASON_OWNER_UNRESOLVED,
            f"the owner {owner!r} is not a registered identity, so it cannot be "
            "shown not to be the human.",
            owner=owner,
        )
    protection_keys = _human_protection_keys(lookup)
    if protection_keys:
        return _settled_refusal(
            REASON_OWNER_HUMAN,
            f"the owner {owner!r} is registered as the human "
            f"({', '.join(protection_keys)}); a human-owned thread is never "
            "closed by the machine.",
            owner=owner,
            protection_keys=protection_keys,
        )
    return None


def _human_protection_keys(lookup: _IdentityLookup) -> list[str]:
    """Which recorded attributes mark this owner as the human, if any.

    The same keys as spirrow-mindwire#615's ``settled_close`` (Bohr msg-1799
    §5): ``independence_class == "human"``, or ``allowed_roles`` holding one
    of ``HUMAN_PROTECTED_ROLES``. The identity-name key is checked by the
    caller before any lookup. Either recorded key is enough, which is what
    keeps an owner such as Fermi protected both before and after ``human`` is
    removed from its ``allowed_roles`` (its record carries
    ``independence_class=human``).

    A record with no readable ``independence_class`` (``None``) does not
    match that key and is judged on the other one (Einstein msg-1800).
    """
    keys: list[str] = []
    if lookup.independence_class == HUMAN_INDEPENDENCE_CLASS:
        keys.append("independence_class")
    held = sorted(set(lookup.allowed_roles) & set(HUMAN_PROTECTED_ROLES))
    keys.extend(f"allowed_roles:{role}" for role in held)
    return keys


async def _enforce_close_policies(
    adapter: ChatroomAdapter,
    *,
    project: str,
    thread_id: str,
    author: str,
    body_content: str,
    naysayer_override_reason: str,
    owner_override_reason: str,
    settled_head_msg_id: str = "",
) -> dict[str, Any]:
    """Apply the naysayer gate AND the ownership policies for a close/decide.

    Four independent policies on the same close path, in this order:

    1. **naysayer gate (#9)** — a gated thread needs a fresh approving review
       or a human gate-override. Unchanged semantics. It runs *first* so that
       neither ownership bypass below can double as a gate bypass.
    2. **human owner-override (ADR-2026-06-04-19 D-5)** — a human may
       force-close a non-owned thread. Magickit is the decision point; Conclair
       honours the flag without deciding who may set it.
    3. **PR-gate ledger carve-out (T-pr-gate-ledger-debt, msg-1001 §2)** — a
       non-human ``closeable_roles`` identity may close a *driver-opened
       PR-review thread* when GitHub proves the PR merged with an APPROVED
       review at the merged head. See :mod:`magickit.mcp.pr_gate_ledger` for
       why the artifact — not the relayed critique text — is the evidence.
    4. **settled-disposition carve-out (mindwire T-done-disposition-auto-close
       msg-8185 / msg-8218 §3)** — only when the caller names the head it
       judged (``settled_head_msg_id``). A configured, registered closer may
       close a non-human-owned thread whose current head is a proposer's
       stored ``done`` that has stood unanswered for the grace. Conclair
       re-checks the head under its row lock. Anything unprovable refuses with
       ``SettledDispositionNotClosableError``; it never falls back to the
       owner check, because the caller asked for this carve-out by name. See
       :mod:`magickit.mcp.settled_disposition`.

    (2), (3) and (4) are the same mechanism (set ``owner_override``) reached by two
    different proofs: "you are the human" and "the state is provable". (3) is
    scoped so narrowly that it cannot widen (2): it requires the driver's own
    owner *and* tag, and it refuses on any uncertainty.

    Returns ``{"action": "block", "envelope": {...}}`` or
    ``{"action": "proceed", "content": str, "owner_override": bool,
    "owner_override_reason": str | None, "close_sanction": dict | None}``.

    Since PR-C0 every permission check above is one of the predicates in the
    "close authority" section (``_author_is_human``, ``_settled_caller_refusal``,
    ``_settled_owner_is_author_refusal``, ``_settled_identity_refusal``,
    ``_ledger_carve_out_applies``), called at the position it always had; this
    function keeps the state proofs and the order. ``_close_authority`` runs
    the same predicates for a stored close without the state proofs.

    ``close_sanction`` (D-2) carries *which* of (2) and (3) applied, so the
    audit can tell a sanctioned close from a corrupt row instead of seeing one
    boolean for both. It is the same knowledge the two branches below already
    have at the moment they decide; it used to be projected onto
    ``owner_override`` and thrown away. None means "no claim", which Conclair
    records as ``kind="unspecified"`` -- never a partial claim, because the
    wire refuses those and a refused close would stop the loop.
    """
    is_human = _author_is_human(author)
    gate_enabled = _settings is not None and _settings.naysayer_gate_enabled
    content = body_content
    # Humans may force-close; the flag is harmless when the human is the owner
    # (Conclair only records a bypass when author != owner).
    owner_override = is_human

    # 4) is opt-in by argument: an empty value leaves every path below exactly
    #    as it was. A supplied one -- even blank -- is a request for the
    #    carve-out, and every way it can fail is a refusal (fail-closed).
    settled_requested = settled_head_msg_id != ""
    if settled_requested:
        caller_refusal = _settled_caller_refusal(author)
        if caller_refusal is not None:
            return caller_refusal

    # The thread is needed to run the gate, to resolve a human force-close, and
    # to recognise a PR-gate ledger thread — which is every non-trivial case,
    # so the read is now unconditional (it used to be skipped for a non-human
    # author on a deployment with the gate off).
    if _settings is None:
        return {
            "action": "proceed", "content": content,
            "owner_override": owner_override, "owner_override_reason": None,
            "close_sanction": None,
        }

    view = await adapter.get_thread(project=project, thread_id=thread_id, mode="full")
    if "error_type" in view:
        if settled_requested:
            return _settled_refusal(
                REASON_THREAD_UNREADABLE,
                f"the thread could not be read ({view.get('error_type')}).",
                upstream_error_type=view.get("error_type"),
            )
        if gate_enabled or is_human:
            # fail-closed: a gated/forced close must prove its preconditions.
            return {"action": "block", "envelope": view}
        # Legacy path (gate off, non-human): an unreadable thread was never a
        # block here — Conclair's own owner check answers the call. Preserved
        # verbatim so adding the ledger read changes no pre-existing outcome.
        return {
            "action": "proceed", "content": content,
            "owner_override": owner_override, "owner_override_reason": None,
            "close_sanction": None,
        }
    thread = view.get("thread") or {}
    messages = view.get("messages") or []
    gate_tag = _settings.naysayer_gate_tag
    gated = gate_tag in (thread.get("tags") or [])
    # The fresh APPROVE the gate confirmed, if it confirmed one. This -- not
    # the tag -- is what exempts a human force-close from needing a reason
    # (W-6 D-5) and what the close records as its sanction (D-4b). It stays
    # None when the gate is disabled, so a tag alone never justifies a close.
    approved_review_msg_id: str | None = None

    # 1) naysayer gate (ownership-independent; runs first so owner bypass
    #    never doubles as a gate bypass).
    if gate_enabled:
        gate = _assess_naysayer_gate(
            thread=thread, messages=messages,
            naysayer_identities=tuple(_settings.naysayer_identities),
            gate_tag=gate_tag, human_identities=HUMAN_IDENTITY_NAMES,
            author=author, override_reason=naysayer_override_reason,
        )
        if gate["action"] == "block":
            return {"action": "block", "envelope": gate["envelope"]}
        if gate["action"] == "override":
            content = content + gate["note"]
        if gate["action"] == "allow" and gate.get("gated") and gate.get("review_msg_id"):
            approved_review_msg_id = str(gate["review_msg_id"])

    # 2) human owner-override (force-close of a non-owned thread).
    forwarded_reason: str | None = None
    close_sanction: dict[str, str] | None = None
    # Whether the human's prose already landed in an audit note (step 2).
    reason_recorded = False
    if is_human:
        thread_owner = thread.get("owner")
        # Only a *confirmed* force-close (owner known and not the author)
        # requires a reason / audit note. An absent owner is not assertable.
        if thread_owner is not None and author != thread_owner:
            # gated force-close reuses the naysayer override reason (D-5);
            # a non-gated force-close requires its own reason.
            reason = (naysayer_override_reason if gated else owner_override_reason) or ""
            # Exempt from a reason only when the gate actually confirmed a
            # fresh APPROVE (D-5). Keying this on the tag let a deployment with
            # the gate disabled pass an empty-reason force-close that no review
            # had ever justified.
            if approved_review_msg_id is None and not reason.strip():
                return {
                    "action": "block",
                    "envelope": _gate_error(
                        "OwnerOverrideReasonRequiredError",
                        "force-closing a non-owned thread as a human requires "
                        "owner_override_reason for the audit trail. Provide a reason.",
                        thread_owner=thread_owner, author=author,
                    ),
                }
            forwarded_reason = reason or None
            # The sanction is the strongest evidence confirmed, not whether
            # prose was written (D-4b). A confirmed fresh APPROVE records
            # kind='naysayer_approved' with the review's msg_id -- re-derivable
            # from the thread, the same shape as pr_gate_ledger -- and any
            # prose rides the sibling owner_override_reason field, because the
            # wire refuses a `reason` inside this kind. Without an APPROVE the
            # reason is non-empty here (the blank case was blocked above), so
            # it is a human_override. No human force-close claims nothing any
            # more, which is what lets `unclassified_override` mean "defect".
            if approved_review_msg_id is not None:
                close_sanction = {
                    "kind": "naysayer_approved",
                    "review_msg_id": approved_review_msg_id,
                }
            elif reason.strip():
                close_sanction = {"kind": "human_override", "reason": reason.strip()}
            content = content + _format_owner_override_note(author, thread_owner, reason)
            reason_recorded = bool(reason.strip())

    # A human's naysayer_override_reason on an approved close that step 2 did
    # not record (the owner closing their own gated thread) would otherwise
    # vanish: ``allow`` carries no note. Keep it in the decide body (W-6 D-4a
    # forbids only the *override* note here, not the prose).
    if (
        approved_review_msg_id is not None
        and not reason_recorded
        and naysayer_override_reason
        and naysayer_override_reason.strip()
    ):
        content = content + _format_approved_close_note(
            author, approved_review_msg_id, naysayer_override_reason
        )

    # 4) settled-disposition carve-out. Reached only after the gate (1) has
    #    allowed the close, so it is an owner bypass and never a gate bypass
    #    (ADR-2026-06-04-19 D-5). The human never gets here (refused above),
    #    and a PR-gate ledger thread is refused by the predicate, so (3) below
    #    is never reached on this request.
    if settled_requested:
        assert _settings is not None  # checked when the request was recognised
        owner = thread.get("owner")
        if gated and not gate_enabled:
            # The tag says this thread needs a fresh APPROVE, and with the gate
            # off nothing checked one. Do not let the carve-out be the reason a
            # gated thread closes unreviewed.
            return _settled_refusal(
                REASON_GATE_DISABLED,
                f"the thread carries {gate_tag!r} but the naysayer gate is disabled, "
                "so no approving review was checked.",
            )
        owner_refusal = _settled_owner_is_author_refusal(author, owner)
        if owner_refusal is not None:
            return owner_refusal
        grace = timedelta(seconds=_settings.settled_close_grace_seconds)
        settled = assess_settled_disposition(
            thread=thread,
            messages=messages,
            head_msg_id=settled_head_msg_id,
            is_ledger_thread=is_pr_gate_ledger_thread(thread),
            now=_now(),
            grace=grace,
        )
        if not settled.closable:
            return _settled_refusal(
                settled.reason,
                settled.detail,
                head_msg_id=settled.head_msg_id,
                last_msg_id=thread.get("last_msg_id"),
            )
        assert settled.head_msg_id is not None and settled.owner is not None
        identity_refusal = await _settled_identity_refusal(author=author, owner=settled.owner)
        if identity_refusal is not None:
            return identity_refusal
        return {
            "action": "proceed",
            "content": content
            + format_settled_close_note(
                author=author,
                owner=settled.owner,
                head_msg_id=settled.head_msg_id,
                grace=grace,
            ),
            "owner_override": True,
            "owner_override_reason": settled_close_reason(settled.head_msg_id, grace),
            "close_sanction": settled_close_sanction(settled.head_msg_id),
        }

    # 3) PR-gate ledger carve-out (T-pr-gate-ledger-debt msg-1001 §2). Only for
    #    a non-human closing someone else's thread — the human already has (2),
    #    and the owner never needed a bypass at all.
    if _ledger_carve_out_applies(author, thread):
        pr = parse_pr_ref(str(thread.get("title") or ""))
        verdict = (
            await fetch_ledger_verdict(pr)
            if pr is not None
            else LedgerVerdict(
                False,
                "this PR-review thread's title carries no parseable "
                "owner/repo#number, so the PR it records cannot be checked.",
            )
        )
        if not verdict.closable:
            return {
                "action": "block",
                "envelope": _gate_error(
                    "PrGateLedgerNotClosableError",
                    f"this PR-gate ledger thread is not mechanically closable: "
                    f"{verdict.reason} Filing it anyway is a judgement call, which "
                    f"is a human's to make (close it as the human identity with "
                    f"owner_override_reason).",
                    thread_owner=thread.get("owner"),
                    author=author,
                    pr=verdict.pr_slug,
                    merged_head=verdict.merged_head,
                ),
            }
        owner_override = True
        # `owner_override_reason` keeps carrying the prose, unchanged. It is a
        # sibling wire field, not part of the sanction: kind='pr_gate_ledger'
        # refuses a `reason` *inside* close_sanction, since evidence that is
        # re-derivable and a sentence explaining a refusal are different kinds
        # of thing and only the first is what makes a carve-out checkable.
        forwarded_reason = verdict.reason
        close_sanction = ledger_close_sanction(verdict)
        content = content + format_ledger_close_note(verdict, author)

    return {
        "action": "proceed", "content": content,
        "owner_override": owner_override, "owner_override_reason": forwarded_reason,
        "close_sanction": close_sanction,
    }


# --- thread digests on the read path ----------------------------------
#
# Conclair stores an LLM digest per thread and Magickit produces it
# (`core/digest_producer.py`: Cognilens -> Lexora light, PUT back). Until
# now the only readers were the dashboard and the browser view, so an MCP
# caller had to pull the whole thread -- 130KB on a 15-msg thread measured
# 2026-09-13 -- to learn what it was about. These helpers are what lets
# `chatroom_get_thread` hand back the ~200-char digest instead.
#
# Two rules shape them, and both are about not lying to the reader:
#
# 1. **A missing digest is not an error.** Conclair answers 200 with
#    `present: false`, and short threads are *deliberately* never digested
#    (`digest.min_msg_count` / `min_input_chars`: a propose plus one reply
#    is already the shortest accurate account of itself). So `digest="only"`
#    degrades to the full thread rather than returning an empty read --
#    the same shape `smart_read` uses when Cognilens fails.
#
# 2. **Elision is always declared.** When messages are dropped, the response
#    says how many and up to which msg the digest covers. A summary silently
#    standing in for a thread is how a reader ends up acting on messages
#    they never saw.
#
# What these helpers deliberately do NOT do is decide *for* the caller
# whether the digest is enough. The gates in this module (verdict parsing,
# `_latest_naysayer_review`) read raw message bodies, so a digest can never
# substitute for the read that precedes a close -- see the tool docstring.


def _digest_body(view: dict[str, Any]) -> dict[str, Any] | None:
    """The stored digest object from a `include_digest=true` response.

    None when the envelope is absent, reports `present: false`, or carries
    an empty string -- all three mean "there is nothing to read instead of
    the messages", which is the only distinction the callers need.
    """
    envelope = view.get("digest")
    if not isinstance(envelope, dict) or not envelope.get("present"):
        return None
    body = envelope.get("digest")
    if not isinstance(body, dict) or not str(body.get("digest") or "").strip():
        return None
    return body


def _uncovered_tail(
    messages: list[dict[str, Any]], source_last_msg_id: Any
) -> list[dict[str, Any]] | None:
    """Messages posted after the ones the digest covers, or None.

    Located by *position in the returned list*, not by parsing the number
    out of the msg_id: `messages` is append-only and already in msg_id
    order, so the index is exact and needs no assumption about the id
    format. None means the coverage point is not in this list (a filtered
    `mode="summary"` read, or a digest written against a msg the caller
    did not receive) -- the caller must then keep every message rather
    than guess which ones are already summarized.
    """
    if not isinstance(source_last_msg_id, str) or not source_last_msg_id:
        return None
    for idx, msg in enumerate(messages):
        if msg.get("msg_id") == source_last_msg_id:
            return messages[idx + 1:]
    return None


def _adapter() -> ChatroomAdapter:
    if _settings is None:
        raise RuntimeError("Settings not initialized")
    return ChatroomAdapter(
        base_url=_settings.conclair_url,
        timeout=_settings.conclair_timeout,
        principal_socket=_settings.conclair_principal_socket or None,
    )


def _prismind_adapter() -> PrismindAdapter:
    """Build the identity-lookup adapter for the role gate.

    Deliberately NOT paired with a ``close()`` the way ``_adapter()`` is in
    every write path below. The two adapters have different lifetimes and the
    asymmetry is load-bearing, so it is written down here rather than left to
    look like an omission (T-pr-review-11 msg-020 read it as one):

    - ``ChatroomAdapter`` extends ``BaseAdapter``, which holds an
      ``httpx.AsyncClient`` on ``self._client`` across calls. That client is a
      real resource with a real ``async def close()``; leaving it open leaks a
      connection pool, hence ``try/finally: await adapter.close()``.
    - ``PrismindAdapter`` extends ``MCPBaseAdapter``, which stores only
      ``sse_url`` (str) and ``timeout`` (float). Construction opens nothing.
      Each call enters ``_get_session()``, whose ``async with sse_client(...)``
      / ``async with ClientSession(...)`` open **and close** the SSE connection
      within that one call. There is nothing left to release afterwards.

    ``MCPBaseAdapter`` therefore has no ``close()`` anywhere in its MRO, and
    none of the ~30 ``PrismindAdapter(...)`` sites in this codebase close one.
    Adding ``await prismind.close()`` here would not be a no-op either: the
    base class routes unknown attributes through ``__getattr__`` to dynamic MCP
    tool dispatch, so it would issue ``call_tool("close", {})`` -- an extra SSE
    connect + initialize + Unknown-tool round trip on every validated post.
    ``test_role_gate.py::test_mcp_adapter_has_no_close_to_call`` pins this.
    """
    if _settings is None:
        raise RuntimeError("Settings not initialized")
    return prismind_adapter(_settings, None)


# --- role × allowed_roles gate -----------------------------------------
#
# msg-002 §2.3 / msg-017 I-1..I-4. Magickit is the sole enforcement point
# (F-04): Prismind persists the identity record, Conclair persists the
# per-message `role` column, neither validates.
#
# The gate is deliberately opt-in on the *supply* side and mandatory on the
# *validation* side:
#
#   role omitted   -> no lookup, no check, record null. This is I-3
#                     (legacy compatibility): every caller predating this
#                     change keeps working, and the identity service is not
#                     on the critical path of an unrelated post.
#   role supplied  -> the check MUST actually run. A supplied role that
#                     reaches Conclair is therefore a role that passed
#                     validation -- `messages.role IS NOT NULL` implies "an
#                     allowed_roles check succeeded", with no third state
#                     where the value was recorded but unverified.
#
# That second half is why a failed lookup blocks instead of falling through.
# msg-017 §2 diagnosed the shape of failure this design has to avoid: a gate
# that ships, looks armed, and silently never fires. "Prismind was
# unreachable so we let it through" would reintroduce exactly that, and be
# invisible in the data afterwards (an unverified role is byte-identical to a
# verified one). Callers that genuinely cannot reach the identity service can
# still post -- by omitting `role`, which records the absence honestly.
#
# The unregistered-author case (I-3) is resolved the same way, and this is the
# one place where the gate's two halves pull against each other (T-pr-review-11
# msg-026): the post must still go through (msg-002 §2.3 "legacy actors are
# always let through"), but the role it claimed was never checked. Writing that
# claim into `messages.role` would create exactly the third state the invariant
# above rules out -- and it would be *reachable by choosing an unregistered
# author name*, i.e. the check would bind only the cooperative. So the post is
# allowed and the unverified role is dropped: `role=null`, the same honest
# "unverified" marker every pre-gate message carries. Nothing a legacy caller
# could previously do is refused -- a legacy caller cannot supply `role` at
# all, since this change is what introduces the parameter.
#
# Second-order property, load-bearing enough to write down: this makes
# identity-partition drift *visible*. If Prismind is later restarted resolving
# a different `user_name`, every lookup answers found=false, so main-chain
# roles stop being recorded rather than being recorded unverified -- the
# absence shows up directly in the thread (I-6's own falsification condition)
# instead of degrading into silent all-pass.


def _role_not_allowed_error(
    *, author: str, role: str, allowed_roles: list[str]
) -> dict[str, Any]:
    """I-2 rejection: a registered identity used a role it may not assume.

    ``error_type`` is ``RoleNotAllowed`` verbatim per msg-002 §2.3 and
    msg-017 I-2 (both name that exact string as the falsification target).
    Note it lacks the ``Error`` suffix the sibling envelopes in this module
    use; the spec's literal is preserved over local naming symmetry.
    """
    return {
        "error_type": "RoleNotAllowed",
        "error": (
            f"identity {author!r} is not allowed to act as role {role!r} "
            f"(allowed_roles={allowed_roles}). Post under one of the allowed "
            "roles, or ask the human to record a request to change the "
            "identity record."
        ),
        "details": {
            "author": author,
            "role": role,
            "allowed_roles": list(allowed_roles),
        },
    }


def _human_role_reserved_error(*, author: str) -> dict[str, Any]:
    """Role ``human`` claimed by an identity other than ``human``.

    Same ``error_type`` as any other refused role claim, so callers that
    already branch on ``RoleNotAllowed`` need nothing new; ``details.reason``
    tells this case apart from "not in your allowed_roles", which matters
    because this one is refused whatever the record says.
    """
    return {
        "error_type": "RoleNotAllowed",
        "error": (
            f"identity {author!r} may not act as role {HUMAN_ROLE!r}: that role "
            "is reserved for the identity 'human' (ADR-2026-11-28-25). Post "
            "under another role, or omit role."
        ),
        "details": {
            "author": author,
            "role": HUMAN_ROLE,
            "reason": "human_role_reserved",
        },
    }


def _role_validation_unavailable_error(*, author: str, role: str, reason: str) -> dict[str, Any]:
    """The gate could not run, so the write is refused rather than waved through.

    Distinct ``error_type`` from ``RoleNotAllowed``: this is not a verdict
    about the author, it is the absence of one. Retrying without ``role``
    succeeds and records ``role=null`` -- an honest "unverified" marker --
    which is the intended fallback when the identity service is down.

    That remedy is only true where this envelope is produced, so the close
    path must not produce it: there the second stage refuses the retry it
    invites (msg-041 Q3). ``_check_close_permitted`` answers an unusable
    lookup with ``_close_validation_unavailable_error`` for exactly that
    reason -- if a future change routes a close back through here, this
    docstring becomes false again.
    """
    return {
        "error_type": "RoleValidationUnavailableError",
        "error": (
            f"cannot validate role {role!r} for identity {author!r}: the identity "
            f"lookup failed ({reason}). The role is not recorded unverified; "
            "retry, or post without `role` to record role=null."
        ),
        "details": {"author": author, "role": role, "reason": reason},
    }


def _role_not_allowed_to_close_error(
    *, author: str, allowed_roles: list[str]
) -> dict[str, Any]:
    """I-7 rejection: a registered identity whose roles cannot close a thread.

    Distinct ``error_type`` from ``RoleNotAllowed`` on purpose. That one means
    "you claimed a role you may not assume"; this one means "the roles you may
    assume do not include a closing role". Same author can hit either, and the
    remedy differs, so they must not collapse into one string.

    It is also distinct from the *first* stage of the close check in msg-002
    §3.1 -- the owner check, which lives in Conclair (``assert_owner_can_close``
    -> 403). This envelope is produced in Magickit before Conclair is contacted
    at all, so "which stage rejected me" is answerable from the error alone.
    """
    return {
        "error_type": "RoleNotAllowedToClose",
        "error": (
            f"identity {author!r} may not close threads: none of its "
            f"allowed_roles={allowed_roles} is a closing role "
            f"({list(CLOSEABLE_ROLES)}). Closing is reserved for the roles "
            "that integrate the work; ask one of them to close, or have a "
            "human close it."
        ),
        "details": {
            "author": author,
            "allowed_roles": list(allowed_roles),
            "closeable_roles": list(CLOSEABLE_ROLES),
        },
    }


def _close_validation_unavailable_error(*, author: str, reason: str) -> dict[str, Any]:
    """The close gate could not run, so the close is refused (fail-closed).

    Separate from ``RoleValidationUnavailableError`` because that envelope's
    remedy -- "retry, or post without `role`" -- is wrong here: this stage does
    not read ``role`` at all, so dropping it changes nothing. There is no
    escape hatch by design; a stage that could be bypassed by making the
    identity service unreachable would only bind callers who cannot.

    Matches the close path's existing posture: ``_enforce_close_policies``
    already fails closed when it cannot read the thread ("a gated/forced close
    must prove its preconditions").
    """
    return {
        "error_type": "CloseRoleValidationUnavailableError",
        "error": (
            f"cannot determine whether identity {author!r} may close threads: "
            f"the identity lookup failed ({reason}). The close is refused "
            "rather than allowed unchecked; retry once the identity service is "
            "reachable."
        ),
        "details": {"author": author, "reason": reason},
    }


_IDENTITY_LOOKUP_CONTRACT = (
    '{"success": bool, "found": bool, "identity": '
    '{"allowed_roles": list[str], ...}|None, "message": str}'
)

_REGISTRATION_UNDETERMINED = "whether the identity is registered"
_ROLES_UNDETERMINED = "which roles the identity may claim"


def _malformed_lookup_reason(*, field: str, undetermined: str) -> str:
    """Reason text for a ``200 OK`` that does not satisfy the documented shape.

    A noun phrase, because both unavailable envelopes interpolate it into
    "the identity lookup failed (...)".

    Names the offending field on purpose: from ``error_type`` alone this is
    indistinguishable from an outage -- which is correct, the gate owes the
    same refusal either way -- but the remedies differ (wait for the service
    vs. reconcile a Prismind that no longer speaks the contract), and nothing
    else in the response tells the operator which one they are looking at.

    ``undetermined`` is required rather than fixed because the fields are not
    interchangeable: a broken ``found`` leaves registration unknown, while a
    broken ``allowed_roles`` arrives on a record that *did* confirm
    registration and leaves only the claimable roles unknown. Stating the
    wrong one would send the operator looking at the wrong half of the
    record.
    """
    return (
        "the identity service returned a success response that does not satisfy "
        f"the documented contract {_IDENTITY_LOOKUP_CONTRACT}: {field!r} is "
        f"missing or of the wrong type, so {undetermined} could not be determined"
    )


class _IdentityLookup(NamedTuple):
    """One Prismind identity lookup, shared by both stages of the close gate.

    Extracted so a close performs a single round-trip even though two
    independent questions are asked of the same record ("may you claim this
    role" and "may you close at all").

    - ``unavailable_reason`` set -> the lookup produced no usable verdict.
    - ``found`` False            -> a *confirmed* "no such identity" (legacy).
    - otherwise                  -> ``allowed_roles`` is the record's value.

    ``found=False`` is only ever set from an answer that said so. Both gates
    read it as "unregistered, skip the check" (I-3 / I-9), so a shape that
    merely fails to say "yes" must not land here -- see ``_lookup_identity``.

    Consumers branch on ``is_unavailable`` and take the reason string from
    ``reason_or_raise()``. Outside this class body, ``unavailable_reason``
    must not be read at all -- which is a checked rule, not a convention:
    ``test_no_consumer_reads_the_raw_unavailable_reason_field`` (in
    ``tests/unit/test_identity_lookup_unavailable_seam.py``) parses every
    module in the ``magickit`` package and rejects every read of the field
    spelled as an attribute. The scanned set is deliberately not
    enumerated here: the first version of this sentence named the two
    files the scan then covered, and the next commit widened the scan and
    left the sentence describing a coverage that had ceased to exist.

    The rule is "never read the raw field" rather than "never use
    truthiness" because only the former is decidable. Once a consumer may
    legitimately bind the reason to a local, a later ``if r:`` on that
    local is indistinguishable from correct diagnostic handling without
    tracking dataflow (T-unavailable-reason-empty-diagnostic msg-245 §3,
    Bohr msg-558 §3.2(iii)).
    """

    unavailable_reason: str | None
    found: bool
    allowed_roles: tuple[str, ...]
    # The record's ``independence_class`` when it is a string, else None. Read
    # only by ``_human_protection_keys``; unlike ``allowed_roles`` it is not a
    # gate input, so a missing or odd value is not a contract violation here
    # (it simply does not match ``"human"``).
    independence_class: str | None = None

    @property
    def is_unavailable(self) -> bool:
        """True iff the lookup produced no usable verdict.

        The ONLY predicate a consumer should branch on. Together with
        ``reason_or_raise()`` it means no consumer ever needs to touch
        ``unavailable_reason``, and that is what makes the seam
        machine-checkable: "outside the ``_IdentityLookup`` class body,
        the attribute ``unavailable_reason`` is never read" is one rule
        with no exception list, enforced by
        ``test_no_consumer_reads_the_raw_unavailable_reason_field``.

        Attribute reads are the rule's reach, and that reach is a ceiling
        rather than an oversight: on a public ``NamedTuple`` the field is
        also reachable through ``getattr``, indexing, unpacking and
        ``_asdict``, and an unavailable value is also constructible
        through ``_replace``, ``_make`` or an alias, none of which the
        guard inspects. All of those forms occur zero times in the
        package today (Einstein msg-571 §4, Bohr msg-572 §3.1); widening
        the guard one node kind at a time would only move the same
        objection one level down, because no total rule over a public
        tuple's field is decidable.

        This property does NOT make a misread structurally impossible. An
        earlier version of this docstring said it did, and that was false:
        ``unavailable_reason`` is a public field on a public NamedTuple,
        every consumer can still reach it, and nothing in the type system
        prevents it. The named test is the only thing that prevents it,
        which is why it is named here instead of left implicit (msg-319
        objection ①, sustained in Bohr msg-558 §2 after measuring that the
        line-oriented guard this replaced missed eight of ten forms).

        The original fail-open motivation is also no longer live. Because
        ``_lookup_unusable`` normalises the reason, the reachable values
        are ``None`` or a non-empty string, so a truthiness slip would
        today agree with ``is not None`` on every reachable value -- the
        naysayer was right about that (msg-558 §3.1). What justifies the
        property now is decidability, not fail-open avoidance.
        """
        return self.unavailable_reason is not None

    def reason_or_raise(self) -> str:
        """Return the non-empty diagnostic string for the "unavailable" case.

        The only legal way for a consumer to obtain the reason, and that is
        the whole justification: consumers are forbidden from reading
        ``unavailable_reason`` directly (see ``is_unavailable``), so the
        design that forbids the field owes them an accessor in its place.

        An earlier version of this docstring justified the method as saving
        a defensive ``or ""`` at each call site. That was wrong, and it is
        recorded rather than quietly deleted because it was load-bearing in
        review. Writing ``lookup.unavailable_reason is not None`` narrows
        ``str | None`` to ``str`` on its own, so under that idiom no
        ``or ""`` was ever needed. Measured on this file: the ``is not
        None`` form type-checks with 2 pre-existing errors and no new ones,
        while branching on the property and then reading the field directly
        adds three ``arg-type`` errors. This method pays back exactly the
        narrowing the property costs, no more (Bohr msg-558 §3.1(3)).

        Raises ``AssertionError`` if invoked on a usable verdict. That is a
        programming error -- the property must be checked first -- and never
        a data-driven condition, so an assertion is the right shape.
        """
        if self.unavailable_reason is None:
            raise AssertionError(
                "reason_or_raise() requires is_unavailable to be True; "
                "check the property before calling this method"
            )
        return self.unavailable_reason


_LOOKUP_UNREGISTERED = _IdentityLookup(None, False, ())


def _lookup_unusable(reason: str) -> _IdentityLookup:
    """No usable verdict: neither "registered" nor "not registered".

    ``found=False`` in the returned tuple is filler, never read: every caller
    branches on ``is_unavailable`` first. Constructed through one helper so a
    new failure mode cannot accidentally be spelled as the legacy skip.

    The reason string is normalised here (whitespace stripped; empty becomes
    the placeholder ``"unspecified"``) so that the two properties the type
    now promises stay in sync: ``is_unavailable`` is True and the diagnostic
    payload the error envelope carries is a non-empty human-readable string.
    Callers *should* still supply a meaningful reason -- the transport branch
    of ``_lookup_identity`` uses the exception type name, which is stronger
    than "unspecified" -- but the defence is here too so that a future call
    site that forgets cannot regress the invariant Bohr msg-245 §5 pinned.
    """
    normalised = reason.strip() or "unspecified"
    return _IdentityLookup(normalised, False, ())


class _RoleDecision(NamedTuple):
    """What the gate decided: block, or the role value that may be recorded.

    Two fields rather than a bare ``error | None`` so that the write paths
    cannot forward the caller's raw ``role``: the only value they are given
    is ``role``, which is non-null exclusively on the verified branch.

    - ``error`` set   -> return it, write nothing.
    - ``role`` str    -> validated against ``allowed_roles``; record it.
    - ``role`` None   -> the write proceeds, recording ``role=null``.
    """

    error: dict[str, Any] | None
    role: str | None


_ALLOW_WITHOUT_ROLE = _RoleDecision(error=None, role=None)


async def _lookup_identity(author: str) -> _IdentityLookup:
    """Fetch one identity record, normalising every failure into one shape.

    Resolution goes through Prismind's ``get_identity`` (single-record,
    cross-project) rather than ``list_context_authors``. The latter is
    project-scoped and enumerates saved session state, so an identity that is
    registered but has never checkpointed in this project is absent from it --
    ``Einstein`` in ``spirrow-magickit`` is exactly that case. Reading the
    gate's input from the project-scoped listing would classify the actor the
    gate exists to stop as "unregistered" and skip the check.

    "Could not answer" (``unavailable_reason``) and "answered: no such record"
    (``found=False``) are kept apart here rather than at each call site,
    because the two gates built on this react to them differently and
    conflating them is what turns a gate into a no-op.

    Which is why a ``200 OK`` is not by itself an answer. ``get_identity`` is
    documented to return ``{"success": bool, "found": bool, "identity":
    dict|None, "message": str}``, so a success response that does not carry
    those fields has not answered the question the gates ask -- and the only
    two things this function may say about a real record are both verdicts.
    Reading a verdict out of a violated contract is what produced the reachable
    fail-open of msg-044 §6.4: ``.get("found", False)`` returned the legacy
    skip for a response that never mentioned ``found``, and ``Einstein``
    (``allowed_roles=["naysayer"]``) passed the close gate it exists to stop.
    Note the direction -- the missing field defaulted to the *permissive*
    branch, so the malformed answer was strictly weaker than an outage.

    So: parse, do not coerce. Anything that does not satisfy the contract is
    the same "no verdict" a dead service gives, and both gates already know
    what to do with that (post: refuse the role, offer role=null; close:
    refuse, fail-closed). The rule is one rule, applied to every field this
    function reads, so neither direction gets a second policy: a malformed
    negative must not skip the check, and a malformed positive must not
    manufacture ``allowed_roles=[]`` and reject in the name of a record that
    was never received.

    ``allowed_roles`` is one of those fields, and it is the one the rule is
    load-bearing on, because it is the value both gates actually compare
    against (msg-048, first-hand reproduced msg-052). The producer emits it
    as ``list[str]`` unconditionally (``IdentityInfo.to_dict``), so anything
    else is a contract violation, and coercing it had three distinct
    outcomes, none of them a verdict: ``tuple(True)`` raised an uncaught
    ``TypeError`` past the ``except`` above; ``tuple("naysayer")`` became
    ``('n', 'a', ...)`` and let an actor claim and *record* the role ``"n"``
    while denying it the role the record actually granted; and a missing key
    became ``()``, the manufactured rejection the paragraph above forbids.
    Element types are checked too -- an element that is not a string can
    never equal a role, so it can only misreport ``allowed_roles`` in the
    error the caller reads.

    An explicitly empty ``[]`` is *not* a violation: Prismind documents it as
    a legal declaration of "no allowed roles", so it stays a verdict and
    still yields ``RoleNotAllowed`` -- which is the discrimination the rule
    is for. ``()`` is now reachable only from a record that said ``[]``.
    """
    prismind = _prismind_adapter()
    try:
        result = await prismind.get_identity(identity_name=author)
    except Exception as e:  # transport failure, unknown tool, timeout, ...
        # An exception raised without a message (``raise Timeout()``, some
        # wrapped adapter errors) produces ``str(e) == ""``; whitespace-only
        # messages are equally useless. Fall back to the exception's *type*
        # name in either case so the ``reason`` field carried into the error
        # envelope (``RoleValidationUnavailableError`` etc.) never degrades
        # to an empty parenthetical -- Bohr msg-245 §1 diagnosed this as the
        # single remaining path to an empty ``unavailable_reason``, Einstein
        # msg-246 asked specifically for the ``.strip()`` guard so a message
        # of ``" "`` cannot slip past the ``or``. The full string is still
        # logged separately for the rare exception whose informative bit is
        # in the type-name rather than the message.
        reason = str(e).strip() or type(e).__name__
        logger.warning(
            "Identity lookup failed", author=author, error=str(e), reason=reason
        )
        return _lookup_unusable(reason)

    if not isinstance(result, dict):
        return _lookup_unusable("unexpected response from Prismind")
    if "error_type" in result:
        return _lookup_unusable(f"{result['error_type']}: {result.get('error', '')}")
    if result.get("success") is not True:
        return _lookup_unusable(
            result.get("message") or "identity lookup did not report success"
        )

    # Below here the response claimed success, so every remaining branch is a
    # statement about the record -- and may only be taken on the field that
    # actually carries it. ``isinstance(..., bool)`` and not truthiness: JSON
    # null / 0 / "" are all falsy, and each would otherwise be read as a
    # confirmed "not registered".
    found = result.get("found")
    if not isinstance(found, bool):
        return _lookup_unusable(
            _malformed_lookup_reason(
                field="found", undetermined=_REGISTRATION_UNDETERMINED
            )
        )
    if not found:
        return _LOOKUP_UNREGISTERED

    identity = result.get("identity")
    if not isinstance(identity, dict):
        return _lookup_unusable(
            _malformed_lookup_reason(
                field="identity", undetermined=_REGISTRATION_UNDETERMINED
            )
        )

    # The value both gates compare against. ``isinstance(..., list)`` and not
    # "is iterable": a bare string is iterable and coerces to its characters,
    # which is the bypass -- not a type error that would announce itself.
    allowed_roles = identity.get("allowed_roles")
    if not isinstance(allowed_roles, list) or not all(
        isinstance(candidate, str) for candidate in allowed_roles
    ):
        return _lookup_unusable(
            _malformed_lookup_reason(
                field="allowed_roles", undetermined=_ROLES_UNDETERMINED
            )
        )
    independence_class = identity.get("independence_class")
    return _IdentityLookup(
        None,
        True,
        tuple(allowed_roles),
        independence_class if isinstance(independence_class, str) else None,
    )


async def _check_role_allowed(
    *, author: str, role: str, lookup: _IdentityLookup | None = None
) -> _RoleDecision:
    """Run the role × allowed_roles gate and decide what may be recorded.

    Outcomes:
    - ``role`` empty -> caller opted out (I-3); no lookup, record null.
    - identity confirmed not registered -> legacy actor: the write is allowed
      (I-3) but the unverified role is **not** recorded (see the section
      comment above). Confirmed, not merely unproven: ``_lookup_identity``
      routes an answer it cannot read to ``unavailable_reason`` instead.
    - role present in ``allowed_roles`` -> record the role.
    - role absent from ``allowed_roles`` -> ``RoleNotAllowed``, write nothing.
    - lookup unusable -> ``RoleValidationUnavailableError``, write nothing.

    ``lookup`` lets a caller that has already fetched the record reuse it (the
    close path asks two questions of one record). When omitted the record is
    fetched here -- and only if ``role`` was supplied, which is what keeps an
    ordinary post off the identity service's critical path (I-3).

    Asymmetry with ``_check_close_permitted`` (post fails closed on an
    unusable lookup, close silently degrades to null; recorded here at the
    site where the choice is made, T-human-outage-degrade-close-only
    msg-951 / msg-964). Rationale: see ``_check_close_permitted``. This
    docstring records only the two facts a reader on the post path needs
    on the way in — the *why* is not duplicated here:

    - This gate makes the post/open path **deliberately dependent on
      Prismind** for any call that carries a ``role``. Ordinary posts
      refuse rather than silently mutating the caller's ``role`` claim to
      null while the lookup is unusable.
    - Cost of that choice, named rather than left implicit: a role-carrying
      post cannot be written while Prismind is unreachable. The mitigation
      lives one call away and is named in the ``RoleValidationUnavailableError``
      envelope's ``error`` field: **retry with ``role`` omitted**, which
      takes the "caller opted out" branch above, records null, and does not
      consult Prismind. For the human specifically, msg-244 §2 measured
      that today's traffic already lands in that branch (3/3 human posts on
      T-magickit-identity-extension carried ``role=null``), so the wall is
      latent — the pin below keeps it visible if that changes.
    """
    if not role:
        return _ALLOW_WITHOUT_ROLE

    # ADR-2026-11-28-25 D-4 stage 1: only the identity ``human`` may newly
    # claim role ``human``. Checked before the record is read, so an identity
    # whose ``allowed_roles`` still holds ``human`` (Fermi, until it is
    # removed) is refused too, and no Prismind round-trip is spent on it. The
    # key is ADR-11's, so ``Human`` is the same identity. Same caller-declared
    # ``author`` limit as ``HUMAN_IDENTITY_NAMES``.
    if role == HUMAN_ROLE and normalize_identity_key(author) not in HUMAN_IDENTITY_NAMES:
        return _RoleDecision(_human_role_reserved_error(author=author), None)

    if lookup is None:
        lookup = await _lookup_identity(author)

    if lookup.is_unavailable:
        return _RoleDecision(
            _role_validation_unavailable_error(
                author=author, role=role, reason=lookup.reason_or_raise()
            ),
            None,
        )

    if not lookup.found:
        # Legacy / unregistered author: the post is allowed (I-3), but the
        # role was never validated, so it is dropped rather than persisted as
        # if it had been. WARNING, not INFO: the caller asked for something
        # that did not happen, and if this fires for a main-chain identity it
        # is the signature of identity-partition drift, not of legacy traffic.
        logger.warning(
            "Role not recorded: identity not registered",
            author=author,
            requested_role=role,
            recorded_role=None,
        )
        return _ALLOW_WITHOUT_ROLE

    if role not in lookup.allowed_roles:
        return _RoleDecision(
            _role_not_allowed_error(
                author=author, role=role, allowed_roles=list(lookup.allowed_roles)
            ),
            None,
        )
    return _RoleDecision(None, role)


def _check_can_close(*, author: str, lookup: _IdentityLookup) -> dict[str, Any] | None:
    """Second stage (I-7): may this identity close a thread at all?

    Pure given the record. Returns an error envelope to return to the caller,
    or None to proceed.

    - unusable lookup -> refuse (fail-closed, see
      ``_close_validation_unavailable_error``).
    - confirmed unregistered -> skip (I-9). msg-002 §3.2: legacy actors keep
      working. This is the branch a malformed success used to reach, which is
      what made it a bypass rather than a nuisance (msg-044 §6.4); it is now
      reachable only from a response that said ``found=false``.
      Load-bearing, but not for the reason first written here: unregistered
      identities do close threads (``claude-code`` has no identity record --
      verified live 2026-08-02 -- and closed ``T-T183-plan-scope`` / msg-037 in
      spirrow-voxelworld), so binding them changes traffic that exists. The
      earlier justification named the naysayer driver instead, and that was
      false (msg-041 Q4): spirrow-mindwire@4ed9eb4 has no call site for
      ``chatroom_close_thread`` / ``closes_thread`` at all, and the
      ``orchestrator``-owned PR-review threads it opens are closed by ``human``
      under the Tier-C owner-override (e.g. T-pr-review-24 / msg-202).
      **Updated (T-pr-gate-ledger-debt):** those PR-review threads are now also
      closable by a ``closeable_roles`` identity when GitHub proves the PR
      merged with an APPROVED review at the merged head. That makes this stage
      load-bearing for a second population — it is the gate the ledger carve-out
      is layered on top of, not a stage the carve-out skips.
    - allowed_roles ∩ CLOSEABLE_ROLES = ∅ -> ``RoleNotAllowedToClose``.

    The human never reaches here: ``_check_close_permitted`` exempts it (I-8)
    before the lookup, so the exemption is written once, at the layer that can
    also keep the close off the identity service's critical path.

    Note what this deliberately does not read: the ``role`` the caller claimed
    on *this* call. The decided form (msg-002 §3.1) binds the identity's
    standing capability, so a naysayer-only identity cannot close by simply
    omitting ``role``. D-14 asked whether to re-base it on the claimed role;
    the independent review (msg-041 Q1) endorsed keeping the standing form --
    stage 1 already proves claimed ⊆ standing, which makes a claim-based
    capability check equivalent but bypassable by omitting ``role``. The
    recorded decide is Tier-C's (msg-032 §2); this is the baseline it acts on.
    """
    if lookup.is_unavailable:
        return _close_validation_unavailable_error(
            author=author, reason=lookup.reason_or_raise()
        )
    if not lookup.found:
        return None
    if set(lookup.allowed_roles) & set(CLOSEABLE_ROLES):
        return None
    return _role_not_allowed_to_close_error(
        author=author, allowed_roles=list(lookup.allowed_roles)
    )


async def _check_close_permitted(*, author: str, role: str) -> _RoleDecision:
    """Both role stages for a close, on a single identity lookup.

    Stage order is claim-then-capability: a role the identity may not assume is
    ``RoleNotAllowed`` regardless of whether it could have closed, so that the
    error names the thing the caller got wrong first.

    Both stages complete before Conclair is contacted, which is what makes them
    distinguishable from the *owner* check -- that one lives in Conclair
    (``assert_owner_can_close``) and is only reachable after these pass.

    Two things are decided here rather than inside either stage, because both
    are properties of *closing* and neither stage can see the other:

    - An unusable lookup is terminal. Stage 1 would answer it with "retry, or
      post without ``role``", which stage 2 then refuses -- a remedy the code
      knows in advance will fail (msg-041 Q3). The close answers with the
      stage-2 envelope whether or not ``role`` was supplied.
    - The human is exempt (I-8) and its close never depends on Prismind. Not
      only when ``role`` is omitted: a claim that cannot be validated during an
      outage degrades to the value the system already means by "unverified"
      (null), so the above-loop Tier-C force-close of ADR-2026-06-04-19 D-5
      cannot be blocked by a downstream service over an optional argument
      (msg-041 Q6). A claim the record *denies* is still a verdict, not an
      outage, so it stays rejected.

    Asymmetry with ``_check_role_allowed`` (this close path degrades an
    unusable human lookup; the post path fails closed on the same outcome;
    T-human-outage-degrade-close-only msg-951). This is the primary site
    of the rationale — the post-side docstring cross-references here:

    - The close path silently strips a human's unverifiable ``role`` to null
      and proceeds; the post path refuses instead. The difference is
      intentional: the mandate that authorises silently stripping the role
      here is specific to the above-loop Tier-C force-close of
      ADR-2026-06-04-19 D-5 (msg-041 Q6), and ordinary posts do not carry
      that mandate. So they correctly refuse rather than unilaterally
      mutate the caller's ``role`` claim.
    - Framing note (msg-951 Einstein advisory): the trade-off between the
      two answers is *not* "invariant vs. availability" — a null recorded
      ``role`` is not an unverified role — it is "silently strip the
      caller's input to save availability" vs. "fail the request and let
      the caller drop the role themselves". Both branches preserve the
      "recorded role is verified" invariant; the split is over who owns the
      choice to drop the claim.
    - Cost/mitigation footprint: on this close side the human needs no
      mitigation — the degrade lives here so the force-close can complete.
      On the post side the mitigation is to retry with ``role`` omitted;
      see ``_check_role_allowed``, which names it in the
      ``RoleValidationUnavailableError`` envelope. Today the post-side
      refusal is latent for the human (msg-244 §2).
    """
    if author in HUMAN_IDENTITY_NAMES:
        # I-8. See the note on CLOSEABLE_ROLES: the human record is
        # allowed_roles=["human"], which intersects the closing roles nowhere,
        # so without the exemption the decided form would lock the human out of
        # closing anything. The human is the above-loop approval layer; this
        # gate is about roles inside the loop.
        if not role:
            return _ALLOW_WITHOUT_ROLE  # nothing to validate, nothing to ask
        human_lookup = await _lookup_identity(author)
        if human_lookup.is_unavailable:
            logger.warning(
                "Role not recorded: identity lookup unavailable on a human close",
                author=author,
                requested_role=role,
                recorded_role=None,
                reason=human_lookup.reason_or_raise(),
            )
            return _ALLOW_WITHOUT_ROLE
        return await _check_role_allowed(
            author=author, role=role, lookup=human_lookup
        )

    # The role-``human`` reservation (see ``_check_role_allowed``) answers
    # before the lookup here too, so the verdict never depends on the record
    # and a Prismind outage cannot turn it into a different envelope.
    if role == HUMAN_ROLE and normalize_identity_key(author) not in HUMAN_IDENTITY_NAMES:
        return _RoleDecision(_human_role_reserved_error(author=author), None)

    lookup = await _lookup_identity(author)

    # Stage 2 is computed up front for the one outcome stage 1 must not answer.
    # It is pure given the record, so this costs nothing and keeps the
    # fail-closed posture in one place rather than duplicating the condition.
    close_error = _check_can_close(author=author, lookup=lookup)
    if lookup.is_unavailable:
        return _RoleDecision(close_error, None)

    # Verdict ordering is unchanged: claim-then-capability, so a role the
    # identity may not assume is reported as such even when it also could not
    # have closed.
    decision = await _check_role_allowed(author=author, role=role, lookup=lookup)
    if decision.error is not None:
        return decision
    if close_error is not None:
        return _RoleDecision(close_error, None)
    return decision


def _caller_is_confined() -> bool:
    """Whether the request's verified principal is a confined one.

    Reads only ``system_alert_self_close.confined_principals``, never
    ``enabled`` or ``principals`` (design v0.4 Obj-2-1). Pinned by
    tests/unit/test_confined_principal.py::test_a_confined_caller_cannot_take_an_ordinary_close.
    """
    return caller_is_confined(_settings, current_principal())


def _confined_close_refusal(*, author: str) -> dict[str, Any]:
    """The close a confined credential asked for is not a carve-out close.

    Returned only when no earlier stage refused, i.e. the close would
    otherwise have gone on as an ordinary close. A close that an earlier
    stage refused keeps that refusal (the carve-out's original refusal).
    """
    logger.warning("confined credential close refused", author=author)
    return {
        "error_type": "ConfinedCredentialCloseRefused",
        "error": (
            "this credential is confined to the system-alert self-close "
            "carve-out; it may close only its own system-alert thread through "
            "that carve-out."
        ),
        "details": {"author": author},
    }


async def _system_alert_self_close_admits(
    *,
    gate_error: dict[str, Any],
    project: str,
    thread_id: str,
    author: str,
    role: str,
    summary_content: str,
    settled_head_msg_id: str,
    owner_override_reason: str,
    naysayer_override_reason: str,
) -> bool:
    """Whether the system-alert self-close carve-out overrides ``gate_error``.

    SpirrowGames/spirrow-magickit#180, design
    T-system-alert-self-close-carve-out v0.3 §1. True means "skip stage 2 and
    continue to ``_enforce_close_policies`` with ``role=None``"; False means
    "return ``gate_error`` unchanged". The response contract is untouched:
    the reason for a False is logged, never added to the envelope (v0.2
    Obj-1-3).

    Not evaluated at all (no thread read) unless every one of these holds:
    the refusal is ``RoleNotAllowedToClose`` (never a lookup outage or a
    ``RoleNotAllowed`` claim), no ``role`` was named, none of
    ``settled_head_msg_id`` / ``owner_override_reason`` /
    ``naysayer_override_reason`` was supplied, and the setting is the bool
    True. Pinned by
    tests/unit/test_system_alert_self_close.py::test_outside_its_preconditions_the_original_refusal_is_returned_unread
    and ``::test_lookup_outage_and_role_claim_refusals_are_not_evaluated``.

    A failed read (an error envelope or a raised exception), or a read that
    does not carry a thread mapping, is ``thread_unreadable``: the predicate
    is not called and False is returned. Pinned by
    tests/unit/test_system_alert_self_close.py::test_an_unreadable_thread_keeps_the_original_refusal
    and ``::test_a_raising_read_or_close_keeps_the_original_refusal``.

    The claimed ``author`` is not trusted on its own (PR-gate #188 rounds 1
    and 2, objection: attribution). Before the thread is read, the request's
    verified principal (``current_principal()``, read only from the verified
    access token) must equal the principal configured for that closer in
    ``system_alert_self_close.principals``. No principal, a different one,
    or no entry for the closer (the default is empty) is
    ``caller_unverified`` and returns False, so a caller that merely claims
    to be the sweeper gets the original refusal even with a valid trailer.
    On an instance without auth there is never a principal, so the
    carve-out never applies there. Pinned by
    tests/unit/test_system_alert_self_close.py::test_an_impersonated_sweeper_with_a_valid_trailer_is_refused_unread.
    """
    if gate_error.get("error_type") != "RoleNotAllowedToClose":
        return False
    if role != "":
        return False
    if settled_head_msg_id != "" or owner_override_reason != "" or naysayer_override_reason != "":
        return False
    if _settings is None or _settings.system_alert_self_close_enabled is not True:
        return False

    expected_principal = _settings.system_alert_self_close_principals.get(author)
    if expected_principal is None or current_principal() != expected_principal:
        logger.info(
            "system-alert self-close not applied",
            reason=REASON_SYSTEM_ALERT_CALLER_UNVERIFIED,
            project=project,
            thread_id=thread_id,
            author=author,
        )
        return False

    # Fail-closed on every way the read can go wrong, a raised exception
    # included: the caller must get the original refusal, never a traceback
    # (PR-gate #188 round 1 objection 1). A failure to release the adapter is
    # cleanup only and does not change the verdict.
    view: Any = None
    read_error: str | None = None
    adapter = _adapter()
    try:
        view = await adapter.get_thread(project=project, thread_id=thread_id, mode="full")
    except Exception as exc:  # noqa: BLE001 -- any read failure is "unreadable"
        read_error = type(exc).__name__
    finally:
        try:
            await adapter.close()
        except Exception as exc:  # noqa: BLE001 -- cleanup must not leak
            logger.warning(
                "system-alert self-close: adapter close failed",
                error=type(exc).__name__,
                project=project,
                thread_id=thread_id,
            )
    thread = view.get("thread") if isinstance(view, dict) and "error_type" not in view else None
    if read_error is not None or not isinstance(thread, dict):
        logger.info(
            "system-alert self-close not applied",
            reason=REASON_SYSTEM_ALERT_THREAD_UNREADABLE,
            project=project,
            thread_id=thread_id,
            author=author,
            upstream_error_type=(
                read_error
                if read_error is not None
                else view.get("error_type") if isinstance(view, dict) else None
            ),
        )
        return False

    verdict = assess_system_alert_self_close(
        author=author,
        thread=thread,
        summary_content=summary_content,
        closers=list(_settings.system_alert_self_close_closers),
        kinds=_settings.system_alert_self_close_kinds,
    )
    if not verdict.closable:
        logger.info(
            "system-alert self-close not applied",
            reason=verdict.reason,
            project=project,
            thread_id=thread_id,
            author=author,
        )
        return False
    logger.info(
        "system-alert self-close admitted past closeable_roles",
        project=project,
        thread_id=thread_id,
        author=author,
    )
    return True


# D3 of spirrow-magickit T-reject-fermi-posts-without-role-embodiment, verbatim.
# A `duet_app` clause added by spirrow-magickit T-magickit-embodiment-duet-app
# (PR #194) was withdrawn by spirrow-magickit
# T-magickit-embodiment-duet-app-correction: under D-6 of spirrow-mindwire
# T-noether-duet-background-identity (msg-12638) Fermi does not post from Duet.
# The one copy: the MCP tools and the browser write routes both return it
# through ``_check_role_embodiment_declared``.
_ROLE_EMBODIMENT_REQUIRED_MESSAGE = (
    "Fermi の投稿には `role` と `embodiment` の明示が必要です"
    "（spirrow-mindwire T-fermi-declares-role）。"
    "`role` は投稿の内容で選びます。照合・計測・報告は `reviewer`、"
    "起票・提案・依頼は `proposer` です。`human` は使いません。"
    "`embodiment` は Claude Code なら `terminal_coding_agent`、"
    "claude.ai なら `web_ai_chat` です。"
    "規則の全文は、Claude Code では `~/.claude/CLAUDE.md` の"
    "「Fermi: the `role` on chatroom posts」、"
    "claude.ai ではユーザー設定の同じ節にあります。"
    "この投稿は保存されていません。値を付けて送り直してください。"
)


def _declared(value: object) -> bool:
    """Whether a role / embodiment argument carries a value.

    ``None``, a non-string, ``""`` and whitespace-only all count as missing;
    ``strip()`` is only reached on a ``str`` (Einstein msg-2268 Obj-1-1).
    """
    return isinstance(value, str) and bool(value.strip())


def _role_embodiment_required_authors() -> list[str]:
    if _settings is not None:
        return list(_settings.role_embodiment_required_authors)
    # Unconfigured module (only tests reach this): fall back to the field's
    # own default rather than to "nobody", so the check cannot fail open.
    return list(Settings().role_embodiment_required_authors)


def _check_role_embodiment_declared(
    *, author: object, role: object, embodiment: object
) -> dict[str, Any] | None:
    """Refuse a write by a configured author that lacks ``role`` / ``embodiment``.

    spirrow-magickit T-reject-fermi-posts-without-role-embodiment D1-D3.
    Pure: no I/O, so every write path calls it before its first side effect
    (owner lookup, role gate, adapter construction). The values are only
    inspected; callers forward what they received, unchanged.

    The author match is ``strip().casefold()`` on both sides against
    ``Settings.role_embodiment_required_authors``; no identity lookup is
    involved. This is a guard against a missing setting, not against
    impersonation: ``author`` is not authenticated on these paths.

    Returns ``None`` when the write may continue, else a
    ``RoleEmbodimentRequired`` envelope (HTTP 400 on the browser routes).
    Pinned by tests/unit/test_fermi_role_embodiment.py.
    """
    if not isinstance(author, str):
        return None
    targets = {a.strip().casefold() for a in _role_embodiment_required_authors()}
    if author.strip().casefold() not in targets:
        return None
    missing = [
        name
        for name, value in (("role", role), ("embodiment", embodiment))
        if not _declared(value)
    ]
    if not missing:
        return None
    return {
        "error_type": "RoleEmbodimentRequired",
        "error": _ROLE_EMBODIMENT_REQUIRED_MESSAGE,
        "details": {"author": author, "missing": missing},
    }


def _embodiment_required_error(*, msg_kind: str) -> dict[str, Any]:
    """Magickit-side embodiment-required rejection envelope.

    Shape matches the project ``error_type`` convention (msg-002 §1.4 /
    msg-010 D-9) so callers can branch on the error class without
    parsing the human-readable message.
    """
    return {
        "error_type": "EmbodimentRequiredError",
        "error": (
            f"embodiment is required for {msg_kind} "
            "(ADR-2026-05-29-12 mandatory-on-state-transition; "
            "humans are exempt)"
        ),
        "details": {
            "msg_kind": msg_kind,
            "mandatory_msg_types": list(MANDATORY_EMBODIMENT_MSG_TYPES),
            "exempt_identity_names": list(HUMAN_IDENTITY_NAMES),
        },
    }


# --- one identity-existence lookup (T-conclair-persist-disposition-and-d8-readback) ---
#
# Bohr msg-1300 §2 B-1 / msg-1302 §2, endorsed by Einstein. Every gate that
# asks "does this name resolve to a registered identity?" (next_participant,
# disposition wake, the D-8 (2) owner audit, and later the D-8 (1) owner check
# and the D-8 (3) done rewrite) goes through this one function, so ADR-11
# normalisation is applied the same way on every path (Einstein msg-2145
# ADVISORY on spirrow-mindwire T-next-line-carries-who-not-why).
#
# Why two lookups and not "normalise, then look up once": Prismind's
# ``get_identity`` reads the record at ``prismind:identity:{user}:{name}``
# with the name verbatim (spirrow-prismind ``memory_client.get_identity`` @
# ``00e5e9f``), and the registry holds display names (``Einstein``,
# ``Heisenberg``). Looking up only the ADR-11 key (``einstein``) would report
# every registered identity as unknown and refuse every handoff. So the name
# is tried as given and, only on a confirmed "not registered", by its ADR-11
# key. The two-step is an external constraint of the registry, kept inside
# this function so callers see one path (msg-1302 §2, "exact match only"
# branch). Teaching the registry to resolve by key is Prismind work.


async def _lookup_identity_normalized(name: str) -> _IdentityLookup:
    """Registry lookup for ``name``: as given, then by its ADR-11 key.

    The second lookup only runs when the first one confirms "not registered"
    and the key differs from the spelling given. An unusable first answer is
    returned as is, so callers stay fail-closed on an outage.
    """
    lookup = await _lookup_identity(name)
    if lookup.is_unavailable or lookup.found:
        return lookup
    key = normalize_identity_key(name)
    if not key or key == name:
        return lookup
    return await _lookup_identity(key)


# --- next_participant gate (T-handoff-target-structured-field) ---------
#
# msg-068 §4-1 and the review chain that shaped it (msg-069 / msg-070 /
# msg-071 / msg-072 / msg-078). The structured handoff target: a supplied
# value must resolve to a registered identity, an unresolved one is refused
# before any write, and an omitted one is forwarded as null (backwards
# compatibility).
#
# Placement is by explicit decision (msg-072 §1). Identity resolution is
# Magickit's subject -- Prismind holds the registry, Conclair only persists
# a nullable text column -- so validation belongs here. The consumer's
# routing vocabulary (spirrow-mindwire's `NEXT: <token>` line, its
# `pr-review <ref>` sentinel) is deliberately NOT known to this layer: the
# module contains no reference to that syntax and no reserved word (msg-072
# §2 -- "the vocabulary is not shared between owners"). ``human`` is a
# registered identity like any other and needs no special case here; a
# terminal "no next actor" state is represented by closing the thread, not
# by a token this gate has to recognise (msg-072 §2 / msg-078 §3).
#
# Policy differs from the role gate on the one axis msg-072 §3 spells out:
# an unregistered target is REJECTED, not passed through. The role gate
# tolerates unregistered *authors* because refusing them would break legacy
# traffic; there is no legacy caller here (the field is new), and a
# tolerant rule would let a typo (`Einstien`) leak into the routing state
# the whole feature exists to make trustworthy. The lookup-unavailable
# path stays fail-closed but honestly: the caller can retry after omitting
# the field, which is not the "certain-to-fail retry" that ``msg-041 Q3``
# ruled out for the close gate -- omission is a real escape hatch here
# because it degrades to the previous behaviour (routing falls back to the
# consumer's body-line parser).
#
# The lookup itself is reused verbatim: ``_lookup_identity`` carries a
# hard-won contract check (msg-044 §6.4 -- a truthy read of a missing
# ``found`` field turned the close gate into a bypass), and a second
# implementation would drift from it at exactly the field-level detail the
# gate turns on (msg-072 §1 "not `equivalent` -- the function itself").

_NEXT_PARTICIPANT_CONTRACT_URL = "T-handoff-target-structured-field msg-068 / msg-072"


def _next_participant_unknown_error(*, name: str) -> dict[str, Any]:
    """A supplied handoff target does not resolve to a registered identity.

    Fail-fast rejection per msg-072 §3. The remedy is either to name a
    registered identity or to ask the human to record a request to register
    the intended actor (``upsert_identity`` is refused on Magickit's MCP entry
    points since Q-2b). Registering the actor is what closes the
    "``claude-code`` has no record" gap msg-072 §3 called out as a
    precondition of this policy.

    Distinct ``error_type`` from every other envelope in this module so a
    caller can branch on it without parsing the human message. Includes an
    ``Error`` suffix (unlike ``RoleNotAllowed``, which preserves the spec's
    literal string): there is no msg-002-era spec literal to preserve here,
    so the module's default naming applies.
    """
    return {
        "error_type": "NextParticipantUnknownError",
        "error": (
            f"next_participant {name!r} is not a registered identity. "
            "Name a registered actor, or ask the human to record a request "
            "to register the intended identity before handing off. Omit the "
            "field to fall "
            "back on the consumer's body-line handoff parser."
        ),
        "details": {"next_participant": name},
    }


def _next_participant_unavailable_error(*, name: str, reason: str) -> dict[str, Any]:
    """The registry lookup for the target could not run; refuse the write.

    Fail-closed (msg-072 §3): a permissive fallback here would let a
    Prismind outage silently disarm the very gate that exists to prevent a
    typo from leaking downstream. Unlike the close gate's equivalent
    envelope, the retry-with-the-field-omitted remedy is genuinely
    available (msg-070 §3 escape hatch): omission lands the message with
    the field null, and routing degrades to the consumer's body-line
    parser exactly as before this feature shipped.
    """
    return {
        "error_type": "NextParticipantValidationUnavailableError",
        "error": (
            f"cannot validate next_participant {name!r}: the identity "
            f"lookup failed ({reason}). The target is not recorded "
            "unvalidated; retry, or omit next_participant to fall back on "
            "the consumer's body-line handoff parser."
        ),
        "details": {"next_participant": name, "reason": reason},
    }


async def _check_next_participant(name: str) -> dict[str, Any] | None:
    """Resolve a supplied handoff target against the identity registry.

    Returns None to signal "proceed with the write"; returns an error
    envelope to signal "refuse before the write". An empty ``name`` is
    caller opt-out and returns None without touching Prismind, which is
    what keeps ordinary posts off the identity service's critical path
    (the same shape as the role gate's opt-out branch).

    Reuses ``_lookup_identity`` through ``_lookup_identity_normalized`` (so
    an ADR-11 key spelling of a registered name resolves too; acceptance only
    widens) -- see the section comment above for why the lookup is not
    reimplemented. Only the ``found`` / ``unavailable_reason``
    verdicts are read here; ``allowed_roles`` is deliberately ignored
    (msg-072 §3 "validate existence only", so the target is not required to
    carry any particular role capability).
    """
    if not name:
        return None
    lookup = await _lookup_identity_normalized(name)
    if lookup.is_unavailable:
        return _next_participant_unavailable_error(
            name=name, reason=lookup.reason_or_raise()
        )
    if not lookup.found:
        return _next_participant_unknown_error(name=name)
    return None


# --- D-8 (1): owner existence on thread open ----------------------------
#
# spirrow-mindwire T-next-line-carries-who-not-why msg-2144 D-8 (1):
# ``chatroom_open_thread`` puts ``owner`` through the SAME existence check as
# ``next_participant`` -- the check already existed and was simply not applied
# to ``owner``. Only threads opened from now on are affected (the D-6'
# no-retroactivity rule): the existing debt is listed by the D-8 (2) audit
# and parked at stop time by D-8 (3), not refused here. Sequenced after the
# generators that write a service name as owner were registered (Bohr
# msg-1300 / msg-1341 step 3; ``operator`` / ``claude-code`` registered in
# msg-1355).
#
# Same lookup (``_lookup_identity_normalized``, so ADR-11 normalisation is
# applied before the registry is consulted -- Einstein msg-2145 ADVISORY) and
# the same policy: an unregistered owner is refused, and a registry that
# cannot answer refuses too (fail-closed). Unlike ``next_participant`` there
# is no "omit the field" escape -- ``owner`` is required -- so the remedy on
# an outage is to retry.


def _owner_unknown_error(*, owner: str) -> dict[str, Any]:
    return {
        "error_type": "OwnerUnknownError",
        "error": (
            f"owner {owner!r} is not a registered identity (checked as given "
            "and by its ADR-11 key). Name a registered identity as owner, or "
            "ask the human to record a request to register the intended "
            "identity."
        ),
        "details": {"owner": owner},
    }


def _owner_unavailable_error(*, owner: str, reason: str) -> dict[str, Any]:
    return {
        "error_type": "OwnerValidationUnavailableError",
        "error": (
            f"cannot validate owner {owner!r}: the identity lookup failed "
            f"({reason}). The thread was not opened; retry."
        ),
        "details": {"owner": owner, "reason": reason},
    }


async def _check_owner_exists(owner: str) -> dict[str, Any] | None:
    """Refuse a thread whose ``owner`` does not resolve to an identity.

    Returns None to proceed, or an error envelope to refuse before the
    write. A blank ``owner`` is left to Conclair, which refuses it on its
    own validation; it is not a name this gate can look up.
    """
    if not owner or not owner.strip():
        return None
    lookup = await _lookup_identity_normalized(owner)
    if lookup.is_unavailable:
        return _owner_unavailable_error(owner=owner, reason=lookup.reason_or_raise())
    if not lookup.found:
        return _owner_unknown_error(owner=owner)
    return None


# --- disposition gate (T-magickit-stop-disposition-intake) ------------
#
# Bohr DESIGN v8 §2 (input table), endorsed by Einstein msg-1007. Of that
# table this gate enforces the two rows that are decided by the
# ``disposition`` value alone:
#
#   agent       + ``human`` trigger arm / wake -> refused (the spec's 422)
#   role=human  + ``human`` trigger arm / wake -> accepted
#
# The exemption is keyed on ``role = human`` as recorded in the identity
# registry (``"human" in allowed_roles``), never on ``independence_class``
# (DESIGN v7 §2: ADR-2026-05-31-15 made that axis a gradation). The record is
# fetched with ``_lookup_identity``, reused for the same reason the
# next_participant gate reuses it.
#
# DESIGN v11 §1 adds the wake existence check: ``wake`` is an identity, so it
# is checked against the registry the way ``next_participant`` is, and an
# unregistered wake is refused. That is also how ``wake = none`` is refused --
# by not being a registered identity, not by this layer knowing the word.
# ADR-11 normalisation is applied first: the stripped wake is looked up, and if
# the registry does not know that spelling, its ADR-11 key is tried as well.
#
# When the registry is consulted and cannot answer, the post is refused
# (fail-closed, like next_participant): a Prismind outage must not open the
# bypass this gate exists to close. The remedy is to retry; omitting
# ``disposition`` also lands the post, recorded as before this feature. A post
# without ``disposition`` never consults Prismind. ``{kind: done}`` passes this
# gate without a lookup, then takes the D-8 (3) owner check below
# (``_apply_owner_fallback``), which does one.
#
# Which ``NEXT:`` line a disposition belongs to, and the ``unclassified`` /
# ``human_close`` classification of a stop without one, are NOT decided here
# (DESIGN v11 §1, option (b)): that vocabulary is the consumer's (msg-072 §1).

_DISPOSITION_CONTRACT = "T-magickit-stop-disposition-intake (DESIGN v8 §2 / v11 §1)"
_HUMAN_ROLE = "human"


def _disposition_invalid_error(*, reason: str) -> dict[str, Any]:
    return {
        "error_type": "DispositionInvalidError",
        "error": f"disposition does not fit the schema: {reason}.",
        "details": {"contract": _DISPOSITION_CONTRACT, "reason": reason},
    }


def _disposition_human_not_allowed_error(*, author: str) -> dict[str, Any]:
    return {
        "error_type": "DispositionHumanNotAllowedError",
        "error": (
            f"{author!r} may not name 'human' as a disposition trigger arm or "
            "wake: only an identity whose registered roles include 'human' "
            "may. An agent hands a decision to the human through the "
            "Decider, not through a parked disposition."
        ),
        "details": {"author": author, "contract": _DISPOSITION_CONTRACT},
    }


def _disposition_validation_unavailable_error(*, subject: str, reason: str) -> dict[str, Any]:
    return {
        "error_type": "DispositionValidationUnavailableError",
        "error": (
            f"cannot validate the disposition: the identity lookup for "
            f"{subject!r} failed ({reason}). Nothing was written; retry."
        ),
        "details": {"subject": subject, "reason": reason, "contract": _DISPOSITION_CONTRACT},
    }


def _disposition_wake_unknown_error(*, wake: str) -> dict[str, Any]:
    return {
        "error_type": "DispositionWakeUnknownError",
        "error": (
            f"disposition wake {wake!r} is not a registered identity (checked "
            "as given and by its ADR-11 key). Name a registered identity."
        ),
        "details": {"wake": wake, "contract": _DISPOSITION_CONTRACT},
    }


class _DispositionDecision(NamedTuple):
    error: dict[str, Any] | None
    wire: dict[str, Any] | None


async def _check_disposition(*, author: str, raw: Any) -> _DispositionDecision:
    """Validate an optional ``disposition`` and apply the ``human`` rule.

    ``raw is None`` -> nothing supplied; forward nothing (backward compatible).
    """
    if raw is None:
        return _DispositionDecision(None, None)
    try:
        disposition = parse_disposition(raw)
    except DispositionError as e:
        return _DispositionDecision(_disposition_invalid_error(reason=str(e)), None)

    # Whether the wake is a human is read from the wake's own registry record
    # (``"human" in allowed_roles``), the same source the author exemption
    # uses. A static name list would be a second spelling of "who is human"
    # and would let an agent wake any human it does not list (PR-gate on #98
    # @62bb567: ``wake="Takahito"`` passed).
    wake_is_human = False
    if disposition.wake is not None:
        wake_lookup = await _lookup_identity_normalized(disposition.wake)
        if wake_lookup.is_unavailable:
            return _DispositionDecision(
                _disposition_validation_unavailable_error(
                    subject=disposition.wake, reason=wake_lookup.reason_or_raise()
                ),
                None,
            )
        if not wake_lookup.found:
            return _DispositionDecision(
                _disposition_wake_unknown_error(wake=disposition.wake), None
            )
        wake_is_human = _HUMAN_ROLE in wake_lookup.allowed_roles

    if disposition.arm != HUMAN_ARM and not wake_is_human:
        return _DispositionDecision(None, disposition.wire)

    lookup = await _lookup_identity(author)
    if lookup.is_unavailable:
        return _DispositionDecision(
            _disposition_validation_unavailable_error(
                subject=author, reason=lookup.reason_or_raise()
            ),
            None,
        )
    if lookup.found and _HUMAN_ROLE in lookup.allowed_roles:
        return _DispositionDecision(None, disposition.wire)
    return _DispositionDecision(_disposition_human_not_allowed_error(author=author), None)


# --- D-8 (3): owner-unresolved ``done`` fallback ---------------------
#
# spirrow-mindwire T-next-line-carries-who-not-why msg-2144 D-8 (3), as
# designed in this thread by Bohr msg-1337 / msg-1341 (Einstein msg-1342): a
# ``done`` posted on a thread whose owner does not resolve to an identity is
# stored as ``blocked_on(trigger: human, wake: human)`` with a ``fallback``
# record of the original claim. No crash, no automatic close.
#
# The owner is looked up through ``_lookup_identity_normalized`` like every
# other existence check. A registry (or thread read) that cannot answer does
# NOT rewrite: the ``done`` is stored as sent and the response says the owner
# was not verified -- the same split ``owner_audit.unverified`` makes, so an
# outage never parks correctly-owned threads (Einstein msg-1338).
#
# A post that closes its thread is left alone: the close is the resolution
# itself, not a claim waiting on an owner, and Conclair refuses any kind other
# than ``done`` on a closing row (migration 0010
# ``messages_disposition_close_check``), so rewriting it would turn a valid
# close into a refused write.

OWNER_CHECK_REWRITTEN = "rewritten"
OWNER_CHECK_UNVERIFIED = "unverified"


class _OwnerFallback(NamedTuple):
    wire: dict[str, Any] | None
    #: ``None`` when nothing needs reporting (no done, a close, or owned).
    report: dict[str, Any] | None


async def _apply_owner_fallback(
    adapter: ChatroomAdapter,
    *,
    project: str,
    thread_id: str,
    wire: dict[str, Any] | None,
    is_close: bool,
) -> _OwnerFallback:
    """Rewrite a non-closing ``done`` whose thread owner does not resolve."""
    if wire is None or wire.get("kind") != KIND_DONE or is_close:
        return _OwnerFallback(wire, None)
    view = await adapter.get_thread(project=project, thread_id=thread_id, mode="summary")
    if "error_type" in view:
        return _OwnerFallback(
            wire,
            {
                "status": OWNER_CHECK_UNVERIFIED,
                "owner": None,
                "reason": f"thread read failed: {view.get('error_type')}",
            },
        )
    owner = (view.get("thread") or {}).get("owner")
    if not isinstance(owner, str) or not owner.strip():
        return _OwnerFallback(
            wire,
            {"status": OWNER_CHECK_UNVERIFIED, "owner": None, "reason": "thread has no owner"},
        )
    lookup = await _lookup_identity_normalized(owner)
    if lookup.is_unavailable:
        return _OwnerFallback(
            wire,
            {
                "status": OWNER_CHECK_UNVERIFIED,
                "owner": owner,
                "reason": lookup.reason_or_raise(),
            },
        )
    if lookup.found:
        return _OwnerFallback(wire, None)
    rewritten = owner_unresolved_fallback(owner=owner, thread_id=thread_id)
    return _OwnerFallback(
        rewritten,
        {
            "status": OWNER_CHECK_REWRITTEN,
            "owner": owner,
            "declared": wire,
            "stored_as": rewritten,
        },
    )


# --- C-1: disposition read-back after the write -----------------------
#
# Bohr msg-1337 / msg-1341 C-1: a post that carried a disposition is read
# back after Conclair accepts it. A stored value that differs from what was
# sent is reported as ``mismatch``; a read-back that cannot be done as
# ``unverified``. Neither turns the (already written) post into an error. A
# match adds nothing to the response. "Sent" is what Magickit forwarded --
# after a D-8 (3) rewrite, the rewritten value.

READBACK_MISMATCH = "mismatch"
READBACK_UNVERIFIED = "unverified"


async def _read_back_disposition(
    adapter: ChatroomAdapter,
    *,
    project: str,
    thread_id: str,
    result: dict[str, Any],
    sent: dict[str, Any],
) -> dict[str, Any] | None:
    """Compare the stored disposition of the just-posted msg with ``sent``."""

    def unverified(reason: str) -> dict[str, Any]:
        return {"status": READBACK_UNVERIFIED, "sent": sent, "reason": reason}

    msg_id = (result.get("msg") or {}).get("msg_id")
    if not msg_id:
        return unverified("post response has no msg_id")
    try:
        view = await adapter.get_thread(project=project, thread_id=thread_id, mode="full")
    except Exception as e:  # noqa: BLE001 -- the post is written; never fail it here
        return unverified(f"thread read raised {type(e).__name__}")
    if "error_type" in view:
        return unverified(f"thread read failed: {view.get('error_type')}")
    stored_msg = next(
        (m for m in (view.get("messages") or []) if m.get("msg_id") == msg_id), None
    )
    if stored_msg is None:
        return unverified(f"msg {msg_id} not found on read-back")
    stored = stored_msg.get("disposition")
    if stored != sent:
        return {"status": READBACK_MISMATCH, "sent": sent, "stored": stored}
    return None


# --- D-8 (2): owner audit for chatroom_check_integrity --------------
#
# spirrow-mindwire T-next-line-carries-who-not-why msg-2144 D-8 (2): add the
# issue class "owner does not resolve as an identity" to
# ``chatroom_check_integrity`` so the existing debt shows up once, as a finite
# list, instead of as a write-time crash. Conclair does no identity lookups
# (D-3), so the audit runs here and its findings are appended to Conclair's
# report (Bohr msg-1300 §2).
#
# An owner the registry could not answer for is NOT counted as unresolved:
# that would put an outage into the debt list. It is reported separately in
# ``owner_audit.unverified``. This is a report endpoint, so neither an outage
# nor a failed thread listing turns into an error envelope.

OWNER_UNRESOLVED_ISSUE = "owner_unresolved_identity"
_OWNER_AUDIT_PAGE = 1000  # Conclair's ``limit`` ceiling for list_threads


async def _audit_thread_owners(adapter: ChatroomAdapter, project: str) -> dict[str, Any]:
    """Check every thread owner of ``project`` against the registry.

    Returns ``{"issues": [...], "audit": {...}}``. Each owner name is looked
    up once per call, however many threads carry it.

    Threads are processed one page at a time and only the findings are kept,
    so memory held across pages is bounded by the distinct owners and the
    issues found, not by the project's thread count (PR-gate on #108
    @b960ab4). If a later page cannot be listed, the findings so far are
    dropped and the audit reports ``unavailable``: a partial list would read
    as a complete one.
    """
    verdicts: dict[str, _IdentityLookup] = {}
    issues: list[dict[str, Any]] = []
    unverified: list[dict[str, Any]] = []
    threads_checked = 0
    offset = 0
    while True:
        try:
            page = await adapter.list_threads(
                project=project, limit=_OWNER_AUDIT_PAGE, offset=offset
            )
        except httpx.HTTPError as e:
            reason = str(e).strip() or type(e).__name__
            return {
                "issues": [],
                "audit": {"status": "unavailable", "reason": reason},
            }
        if not isinstance(page, dict):
            page = {}
        items = page.get("items")
        if "error_type" in page or not isinstance(items, list):
            reason = (
                f"{page.get('error_type')}: {page.get('error', '')}"
                if "error_type" in page
                else "unexpected list_threads response"
            )
            return {
                "issues": [],
                "audit": {"status": "unavailable", "reason": reason},
            }
        for thread in items:
            if not isinstance(thread, dict):
                continue
            threads_checked += 1
            thread_id = thread.get("thread_id")
            owner = thread.get("owner")
            owner = owner.strip() if isinstance(owner, str) else ""
            if not owner:
                issues.append({
                    "type": OWNER_UNRESOLVED_ISSUE,
                    "thread_id": thread_id,
                    "msg_id": None,
                    "details": "thread has no owner; an empty owner is not an identity",
                })
                continue
            if owner not in verdicts:
                verdicts[owner] = await _lookup_identity_normalized(owner)
            lookup = verdicts[owner]
            if lookup.is_unavailable:
                unverified.append({
                    "thread_id": thread_id,
                    "owner": owner,
                    "reason": lookup.reason_or_raise(),
                })
            elif not lookup.found:
                issues.append({
                    "type": OWNER_UNRESOLVED_ISSUE,
                    "thread_id": thread_id,
                    "msg_id": None,
                    "details": (
                        f"owner {owner!r} is not a registered identity (checked as "
                        "given and by its ADR-11 key)"
                    ),
                })
        total = page.get("total")
        offset += len(items)
        if not items or not isinstance(total, int) or offset >= total:
            break

    return {
        "issues": issues,
        "audit": {
            "status": "complete",
            "threads_checked": threads_checked,
            "owners_checked": len(verdicts),
            "unresolved": len(issues),
            "unverified": unverified,
        },
    }


# --- idempotent posts (T-unit4-turn-request-idempotency PR-C) ----------
#
# Design: Bohr msg-2290 §3, msg-2292 §1-§2, msg-2294 §2, msg-2326 §2,
# msg-2541 §2; Einstein's go on each; human ruling msg-2224 A (permission
# checks run on every replay, state checks only are skipped). Conclair owns
# the key: it stores the msg, the key row and both hashes in one transaction
# (spirrow-conclair PR #41, ``5cc7534``). Magickit never hashes; it sends the
# caller's request as ``idempotency_request`` and asks the read-only
# replay-check whether that request was already written.
#
# Every success answered from a stored post -- the replay-check before the
# state gates, the one after a state gate refused, the one after the post
# route's 409, and a post the route itself answered with ``replayed: true``
# -- passes ``_authorize_replay`` first. Pinned by
# tests/unit/test_chatroom_idempotency.py::test_every_stored_answer_runs_the_authority_check.

IDEMPOTENCY_KEY_REUSED = "IdempotencyKeyReused"
REPLAY_CHECK_UNEXPECTED = "ReplayCheckUnexpectedResponse"


def _idempotency_request(
    *,
    msg_type: str,
    author: str,
    content: str,
    reply_to: str,
    references_threads: list[str] | None,
    related_tasks: list[str] | None,
    closes_thread_norm: str | None,
    tags: list[str] | None,
    commit_ref: str,
    embodiment: str,
    role: str,
    naysayer_override_reason: str,
    owner_override_reason: str,
    next_participant: str,
    disposition: dict[str, Any] | None,
) -> dict[str, Any]:
    """The request a key stands for: ``chatroom_post_message``'s arguments.

    Everything but ``project`` / ``thread_id`` (the path) and
    ``idempotency_key`` itself; never ``timestamp`` or
    ``settled_head_msg_id`` (msg-2292 §2, msg-2326 §3), which Conclair refuses
    with 422 ``IdempotencyRequestMismatch``. The values are the caller's,
    before any gate rewrites the content or the disposition, so a retry of the
    same call hashes the same whatever the state was.

    Two values are the ones forwarded on the wire, not the raw strings:
    ``closes_thread`` and ``next_participant``. Conclair's first-write check
    compares them for equality with the stored post (spirrow-conclair
    ``services/idempotency.py`` ``FIXED_FIELDS`` at ``5cc7534``), and Magickit
    forwards ``""`` as ``None`` for both. The mapping is a pure function of
    the arguments, so the hash is still stable across retries. Pinned by
    tests/unit/test_chatroom_idempotency.py::test_the_request_is_the_callers_arguments.
    """
    return {
        "msg_type": msg_type,
        "author": author,
        "content": content,
        "reply_to": reply_to,
        "references_threads": references_threads,
        "related_tasks": related_tasks,
        "closes_thread": closes_thread_norm,
        "tags": tags,
        "commit_ref": commit_ref,
        "embodiment": embodiment,
        "role": role,
        "naysayer_override_reason": naysayer_override_reason,
        "owner_override_reason": owner_override_reason,
        "next_participant": next_participant or None,
        "disposition": disposition,
    }


class _StoredPost(NamedTuple):
    """One replay-check answer: exactly one of the three is set."""

    match: dict[str, Any] | None
    envelope: dict[str, Any] | None
    absent: bool


async def _look_up_stored_post(
    adapter: ChatroomAdapter,
    *,
    project: str,
    thread_id: str,
    key: str,
    request: dict[str, Any],
) -> _StoredPost:
    """Call Conclair's replay-check and sort the answer.

    Conclair's own envelopes (409 ``IdempotencyKeyReused``, 404, 422) come
    back unchanged; an answer that is neither ``match`` nor ``absent`` is an
    error, never a guess (fail-closed). Pinned by
    tests/unit/test_chatroom_idempotency.py::test_a_conclair_error_from_replay_check_is_returned
    and ::test_an_unexpected_replay_check_answer_is_an_error.
    """
    answer = await adapter.replay_check(
        project=project, thread_id=thread_id,
        idempotency_key=key, idempotency_request=request,
    )
    if "error_type" in answer:
        return _StoredPost(None, answer, False)
    if answer.get("absent") is True:
        return _StoredPost(None, None, True)
    match = answer.get("match")
    if isinstance(match, dict) and isinstance(match.get("msg_id"), str):
        return _StoredPost(match, None, False)
    return _StoredPost(
        None,
        _gate_error(
            REPLAY_CHECK_UNEXPECTED,
            "Conclair's replay-check answered with neither a match nor absent.",
            idempotency_key=key,
        ),
        False,
    )


async def _authorize_replay(
    adapter: ChatroomAdapter,
    *,
    project: str,
    thread_id: str,
    author: str,
    match: dict[str, Any],
) -> dict[str, Any] | None:
    """The permission check every answer from a stored post runs (msg-2292 §1).

    The always-run gates (role, embodiment, next_participant, disposition)
    have already passed for this call. What is left is the stored close's
    authority, judged against the thread as read *now* by
    ``_close_authority``. A stored post that does not close needs nothing
    more. The stored author must be this call's author: the request hash
    already says so, and a disagreement is refused rather than trusted.
    Returns an error envelope, or ``None`` to allow. Pinned by
    tests/unit/test_chatroom_idempotency.py::test_a_replay_without_the_authority_is_refused.
    """
    if match.get("author") != author:
        return _unprovable(
            "the stored post's author is not this caller.",
            author=author, stored_author=match.get("author"),
        )
    if "closes_thread" not in match:
        return _unprovable("the stored post does not say whether it closed.", author=author)
    if match["closes_thread"] is None:
        return None
    view = await adapter.get_thread(project=project, thread_id=thread_id, mode="summary")
    thread = None if "error_type" in view else view.get("thread")
    return await _close_authority(
        author=author,
        thread=thread,
        kind=match.get("close_sanction_kind"),
        owner_override=match.get("owner_override"),
    )


def _replay_response(thread_id: str, match: dict[str, Any]) -> dict[str, Any]:
    """The answer to a call that was already written: its msg-id, no write.

    replay-check returns no content, so ``msg`` carries the stored post's id
    and the values the check returned, not the full stored message.
    """
    return {
        "msg": {
            "msg_id": match["msg_id"],
            "thread_id": thread_id,
            "author": match.get("author"),
            "closes_thread": match.get("closes_thread"),
        },
        "thread_status_changed_to": None,
        "replayed": True,
    }


async def _answer_from_stored_post(
    adapter: ChatroomAdapter,
    *,
    project: str,
    thread_id: str,
    author: str,
    key: str,
    request: dict[str, Any],
    otherwise: dict[str, Any] | None,
) -> dict[str, Any] | None:
    """Answer from the stored post if there is one; else ``otherwise``.

    ``match`` -> ``_authorize_replay``, then the stored msg-id (no post is
    made). A Conclair error (409 included) is returned as is. ``absent``
    returns ``otherwise``: ``None`` before the state gates (go on and post),
    the gate's refusal after it refused, the 409 after the post route's.
    """
    stored = await _look_up_stored_post(
        adapter, project=project, thread_id=thread_id, key=key, request=request
    )
    if stored.envelope is not None:
        return stored.envelope
    if stored.match is None:
        return otherwise
    refusal = await _authorize_replay(
        adapter, project=project, thread_id=thread_id, author=author, match=stored.match
    )
    return refusal if refusal is not None else _replay_response(thread_id, stored.match)


def configure(settings: Settings) -> None:
    """Bind the settings every gate helper in this module reads.

    ``register_tools`` is the MCP process's entry point and calls this, but
    the gates are not MCP-specific: the FastAPI process that serves the human
    chatroom UI enforces the same ones on browser writes and never registers
    an MCP tool. Both processes must call this before any gate runs --
    ``_adapter()`` / ``_prismind_adapter()`` raise without it, and
    ``_enforce_close_policies`` reads ``naysayer_gate_enabled`` off it.
    """
    global _settings
    _settings = settings


def register_tools(mcp: FastMCP, settings: Settings) -> None:
    """Register chatroom MCP tools."""
    configure(settings)

    @mcp.tool()
    async def chatroom_open_thread(
        project: str,
        thread_id: str,
        title: str,
        owner: str,
        propose_content: str,
        tags: list[str] | None = None,
        commit_ref: str = "",
        embodiment: str = "",
        role: str = "",
        next_participant: str = "",
    ) -> dict[str, Any]:
        """Open a new chatroom thread (creates the thread + propose msg).

        USE THIS WHEN: you want to start a new discussion / handoff /
        decision thread between AI sessions.

        Args:
            project: project identifier (e.g. "spirrow-voxelworld").
            thread_id: thread id, must be unique within the project
                (convention: "T-" prefix + descriptive slug, e.g.
                "T-D4-radius").
            title: 1-line thread title.
            owner: registered identity name (e.g. "Bohr" / "operator" /
                "human"). The owner is the only one allowed to close.
                Must resolve in the identity registry (D-8 (1), below).
            propose_content: markdown body of the propose message.
            tags: optional thread-level tags.
            commit_ref: optional git hash to record on the propose msg.
            embodiment: ADR-2026-05-29-12 self-declared runtime form
                (web_ai_chat / terminal_coding_agent / duet_app / unknown). Optional
                for ``propose`` (Einstein N-3 / msg-325 §4: propose is
                covered by the receiver here but not in the mandatory
                set). Recorded on the propose msg if supplied.
            role: role ``owner`` is acting under for the propose msg (e.g.
                "proposer"). Optional. When supplied it is validated
                against the identity's ``allowed_roles`` and recorded on
                the msg; when omitted nothing is checked or recorded.
                (An unregistered ``owner`` no longer opens a thread at all:
                see the D-8 (1) owner check below.) Validated against
                ``owner``, who authors the propose msg.
            next_participant: structured handoff target for the propose msg
                (T-handoff-target-structured-field). Optional. When
                supplied it must resolve to an identity Prismind knows;
                otherwise the write is refused with
                ``NextParticipantUnknownError`` (fail-fast) before the
                thread is created. Only existence is checked -- roles are
                not required of the target. Omit to fall back on the
                consumer's body-line handoff parser.

        Returns:
            On success: {"thread": {...}, "msg": {...}}.
            On failure: conclair error envelope
            {"error_type": "ChatroomIntegrityError", "error": "...",
             "details": {...}}, "RoleNotAllowed" /
            "RoleValidationUnavailableError" from the role gate, or
            "NextParticipantUnknownError" /
            "NextParticipantValidationUnavailableError" from the
            next_participant gate, or "OwnerUnknownError" /
            "OwnerValidationUnavailableError" from the owner check.

        owner existence (D-8 (1)): ``owner`` must resolve to a registered
        identity (as given, or by its ADR-11 key), the same check
        ``next_participant`` takes. An unregistered owner is refused with
        ``OwnerUnknownError`` before the thread is created; a registry that
        cannot answer refuses with ``OwnerValidationUnavailableError``
        (retry). Existing threads are not affected.
        """
        # Pure argument check, ahead of every lookup and write
        # (T-reject-fermi-posts-without-role-embodiment D2).
        declared_error = _check_role_embodiment_declared(
            author=owner, role=role, embodiment=embodiment
        )
        if declared_error is not None:
            return declared_error

        # D-8 (1): first, because every later stage is about this thread and
        # a thread with an unresolvable owner must not be created at all.
        owner_error = await _check_owner_exists(owner)
        if owner_error is not None:
            return owner_error

        gate = await _check_role_allowed(author=owner, role=role)
        if gate.error is not None:
            return gate.error

        # Structured handoff target check. Runs after the role gate on
        # purpose: both stages fail-fast before any write, so ordering is
        # semantic rather than performance. The role gate is about ``owner``
        # (who authors the propose msg); this one is about the *target* of
        # the handoff, a different identity. Both can round-trip to Prismind
        # when supplied; there is no shared lookup to reuse.
        next_error = await _check_next_participant(next_participant)
        if next_error is not None:
            return next_error

        adapter = _adapter()
        try:
            return await adapter.open_thread(
                project=project,
                thread_id=thread_id,
                title=title,
                owner=owner,
                propose_content=propose_content,
                tags=tags,
                commit_ref=commit_ref or None,
                embodiment=embodiment or None,
                role=gate.role,
                next_participant=next_participant or None,
                authenticated_principal=current_principal(),
            )
        finally:
            await adapter.close()

    @mcp.tool()
    async def chatroom_post_message(
        project: str,
        thread_id: str,
        msg_type: Literal[
            "propose", "question", "answer", "decide", "report", "handoff", "ack"
        ],
        author: str,
        content: str,
        reply_to: str = "",
        references_threads: list[str] | None = None,
        related_tasks: list[str] | None = None,
        closes_thread: str = "",
        tags: list[str] | None = None,
        commit_ref: str = "",
        embodiment: str = "",
        role: str = "",
        naysayer_override_reason: str = "",
        owner_override_reason: str = "",
        next_participant: str = "",
        disposition: dict[str, Any] | None = None,
        idempotency_key: str = "",
    ) -> dict[str, Any]:
        """Post a message to an existing thread.

        USE THIS WHEN: replying inside a thread, asking a question,
        reporting progress, or handing off / acknowledging a handoff.
        For closing a thread (decide + closes_thread), prefer
        chatroom_close_thread which also enforces the owner check.

        msg_type semantics (per chatroom spec):
        - propose: rejected here (only the first msg of a thread can be
          propose; that one is created by chatroom_open_thread)
        - question / answer: normal Q&A
        - report: progress / outcome notes
        - handoff: thread.status -> awaiting_reply
        - ack: thread.status (awaiting_reply) -> active
        - decide: declarative decision; with closes_thread set, must be
          authored by the owner and resolves the thread

        embodiment (ADR-2026-05-29-12 self-declared runtime form):
        - mandatory for msg_type in {handoff, ack, decide} (state-
          transitioning posts per msg-325 §4 N-2)
        - exempt when ``author`` is the human identity (msg-325 §3:
          humans don't operate Magickit as a calling agent)
        - optional for question / answer / report (recorded if supplied)

        role (ADR-2026-05-27-09 / msg-002 §2.3): the role ``author`` is
        acting under for THIS message (e.g. "proposer" / "implementer" /
        "naysayer"). Optional, but not merely decorative:
        - omitted -> nothing is validated and ``role`` is recorded as null.
        - supplied -> checked against the identity's ``allowed_roles``
          before anything is written. A role the identity may not assume is
          rejected with ``RoleNotAllowed`` and no message is created.
        - supplied by an author with no registered identity -> the message is
          posted (legacy actors are never refused) but the unverified role is
          dropped, i.e. recorded as null.
        A recorded role therefore always means "this was verified".

        NOTE: this parameter is named `msg_type` (not `type`) because
        some MCP clients reject schemas that use `type` as a property
        name — they collide with JSON Schema's own `type` keyword.

        Naysayer gate + owner-override + closeable_roles: a ``decide`` with
        ``closes_thread`` set resolves the thread, so it carries the same
        policies as ``chatroom_close_thread`` — a gated thread requires a fresh
        approving naysayer review unless ``naysayer_override_reason`` (human
        only) is supplied, a human may force-close a non-owned thread (set
        ``owner_override_reason``; required when non-gated, see
        chatroom_close_thread), and the author's identity must be able to act
        as a closing role (``RoleNotAllowedToClose`` otherwise). One caller-
        visible difference from an ordinary post: while the identity service is
        unreachable a closing ``decide`` is refused with
        ``CloseRoleValidationUnavailableError`` whether or not ``role`` was
        supplied -- dropping ``role`` is a remedy on a post, not on a close.

        next_participant (T-handoff-target-structured-field): the identity
        expected to take the next turn on this thread. Optional. When
        supplied it must resolve to an identity Prismind knows; a name that
        does not is refused with ``NextParticipantUnknownError`` and no
        message is created. A registry outage refuses with
        ``NextParticipantValidationUnavailableError``; the remedy is to
        retry, or to omit the field and let the consumer fall back on its
        body-line handoff parser. Only existence is checked -- roles are
        not required of the target.

        disposition (T-magickit-stop-disposition-intake): optional, one of
        ``{"kind": "done"}`` or ``{"kind": "blocked_on", "trigger": {"arm",
        "ref"}, "wake": <identity>}``; ``arm`` is one of ``thread`` / ``pr``
        / ``deploy`` / ``queue-empty`` / ``human``. Omitted -> the post is
        handled exactly as before. A value that does not fit is refused with
        ``DispositionInvalidError``. Naming ``human`` as arm or wake is
        refused with ``DispositionHumanNotAllowedError`` unless the author's
        registered roles include ``human``. A ``wake`` that is not a
        registered identity (checked as given and by its ADR-11 key) is
        refused with ``DispositionWakeUnknownError``. If the registry cannot
        answer either check, ``DispositionValidationUnavailableError``. Forwarded to Conclair as
        ``disposition`` (a Conclair that predates the field ignores it).

        D-8 (3) owner fallback: a ``{"kind": "done"}`` on a post that does not
        close the thread is checked against the thread owner. An owner that is
        not a registered identity (as given or by its ADR-11 key) makes the
        stored value ``{"kind": "blocked_on", "trigger": {"arm": "human",
        "ref": <thread_id>}, "wake": "human", "fallback": {"reason":
        "owner_unresolved", "owner": <owner>, "declared": "done"}}``, and the
        response carries ``disposition_owner_check: {"status": "rewritten",
        ...}``. If the owner cannot be checked (registry or thread read
        unavailable) the ``done`` is stored as sent and the response carries
        ``disposition_owner_check: {"status": "unverified", ...}``. Never an
        error, never a close.

        Read-back (C-1): after a post that carried a disposition, the stored
        value is read back. A difference adds ``disposition_readback:
        {"status": "mismatch", "sent", "stored"}``; a read-back that cannot be
        done adds ``{"status": "unverified", "sent", "reason"}``. Neither
        turns the post into an error.

        idempotency_key (T-unit4-turn-request-idempotency): optional. Empty ->
        exactly the post it always was. Supplied -> the first post with this
        key in this thread is written; a retry of the same call gets that
        post's msg-id back with ``replayed: true`` and nothing is written,
        even after the post closed the thread. The role, embodiment,
        next_participant and disposition gates run on every retry, and so
        does the close permission of the stored post (the current owner, the
        human, or the carve-out it used); only the state checks (fresh
        APPROVE, reason required, ledger evidence, settled head) are not made
        again. The same key with different arguments is refused with
        ``IdempotencyKeyReused``. A replayed answer's ``msg`` carries
        ``msg_id``, ``thread_id``, ``author`` and ``closes_thread`` only,
        unless Conclair answered the post itself.

        Returns:
            On success: {"msg": {...}, "thread_status_changed_to":
            null|"awaiting_reply"|"active"|"resolved"}, plus
            ``"replayed": true`` when the call was answered from a stored post.
            On failure (embodiment missing, role not allowed, not allowed to
            close, naysayer gate, next_participant unknown / unavailable,
            disposition invalid / human not allowed / unavailable,
            conclair error, ...): error_type envelope.
        """
        # Magickit-side enforcement (F-04: Magickit is the sole role/
        # embodiment validation point; Conclair only persists).
        # Ordered cheapest-first: the embodiment rule is a pure parameter
        # check, the role gate costs one Prismind round-trip, and the close
        # policies cost a Conclair read. All three precede any write.
        # The role/embodiment declaration check (T-reject-fermi-posts-without-
        # role-embodiment D2) is pure too and runs first of all.
        declared_error = _check_role_embodiment_declared(
            author=author, role=role, embodiment=embodiment
        )
        if declared_error is not None:
            return declared_error

        if (
            msg_type in MANDATORY_EMBODIMENT_MSG_TYPES
            and author not in HUMAN_IDENTITY_NAMES
            and not embodiment
        ):
            return _embodiment_required_error(msg_kind=f"msg_type={msg_type}")

        # A decide that closes the thread IS a close, so it takes the close
        # gate (both role stages), not just the per-message one. Anything less
        # would leave `closes_thread` as the documented way around the second
        # stage -- the same reasoning that already routes this path through
        # `_enforce_close_policies` below.
        #
        # ``_classify_closes`` fuses normalization and the close-post
        # decision in one pass and returns both outputs on a single
        # ``_CloseClassification`` object (msg-782 / msg-784). The gate
        # switch reads ``closes.is_close``; the adapter forward below
        # sends ``closes.closes_thread_norm`` verbatim. No dual-management
        # of the truthiness / normalization state (T-close-detection-
        # truthiness-seam / Einstein msg-244 / msg-731 / msg-783).
        closes = _classify_closes(msg_type, closes_thread)
        gate = await (
            _check_close_permitted(author=author, role=role)
            if closes.is_close
            else _check_role_allowed(author=author, role=role)
        )
        if gate.error is not None:
            return gate.error

        # Structured handoff target check. Runs after the role gate so a
        # rejected role is still reported as such (both are fail-fast
        # pre-write; there is no traffic in which one masks the other).
        next_error = await _check_next_participant(next_participant)
        if next_error is not None:
            return next_error

        # Disposition schema + the agent-``human`` refusal. Pre-write, after
        # the cheaper gates; a post without a disposition skips it entirely.
        disposition_decision = await _check_disposition(author=author, raw=disposition)
        if disposition_decision.error is not None:
            return disposition_decision.error

        # Keyed post (msg-2294 §2): the gates above always run; from here a
        # stored post with this key and request answers the call instead of
        # the state gates, after its close permission is checked again.
        key = idempotency_key or None
        idem_request = (
            None
            if key is None
            else _idempotency_request(
                msg_type=msg_type, author=author, content=content, reply_to=reply_to,
                references_threads=references_threads, related_tasks=related_tasks,
                closes_thread_norm=closes.closes_thread_norm, tags=tags,
                commit_ref=commit_ref, embodiment=embodiment, role=role,
                naysayer_override_reason=naysayer_override_reason,
                owner_override_reason=owner_override_reason,
                next_participant=next_participant, disposition=disposition,
            )
        )

        adapter = _adapter()
        try:
            if key is not None and idem_request is not None:
                answered = await _answer_from_stored_post(
                    adapter, project=project, thread_id=thread_id, author=author,
                    key=key, request=idem_request, otherwise=None,
                )
                if answered is not None:
                    return answered

            # A decide that closes the thread is a close path; apply the same
            # naysayer gate + owner-override policies as chatroom_close_thread
            # so it can't be a bypass.
            owner_override = False
            owner_override_reason_out: str | None = None
            close_sanction_out: dict[str, str] | None = None
            if closes.is_close:
                policy = await _enforce_close_policies(
                    adapter,
                    project=project,
                    thread_id=thread_id,
                    author=author,
                    body_content=content,
                    naysayer_override_reason=naysayer_override_reason,
                    owner_override_reason=owner_override_reason,
                )
                if policy["action"] == "block":
                    if key is None or idem_request is None:
                        return policy["envelope"]
                    # msg-2213 C-3: before refusing, look again -- the first
                    # post may have committed (and closed the thread) since
                    # the look above.
                    return await _answer_from_stored_post(
                        adapter, project=project, thread_id=thread_id, author=author,
                        key=key, request=idem_request, otherwise=policy["envelope"],
                    )
                content = policy["content"]
                owner_override = policy["owner_override"]
                owner_override_reason_out = policy["owner_override_reason"]
                close_sanction_out = policy["close_sanction"]

            # D-8 (3): a done on a thread whose owner does not resolve is
            # parked for the human instead. After the close policies, so a
            # blocked close never pays for the extra lookup.
            fallback = await _apply_owner_fallback(
                adapter,
                project=project,
                thread_id=thread_id,
                wire=disposition_decision.wire,
                is_close=closes.is_close,
            )

            result = await adapter.post_message(
                project=project,
                thread_id=thread_id,
                type=msg_type,
                author=author,
                content=content,
                reply_to=reply_to or None,
                references_threads=references_threads,
                related_tasks=related_tasks,
                closes_thread=closes.closes_thread_norm,
                tags=tags,
                commit_ref=commit_ref or None,
                embodiment=embodiment or None,
                role=gate.role,
                owner_override=owner_override,
                owner_override_reason=owner_override_reason_out,
                close_sanction=close_sanction_out,
                next_participant=next_participant or None,
                disposition=fallback.wire,
                authenticated_principal=current_principal(),
                idempotency_key=key,
                idempotency_request=idem_request,
            )
            if key is not None and idem_request is not None:
                if result.get("error_type") == IDEMPOTENCY_KEY_REUSED:
                    # msg-2294 §2 step 4: a first post that committed in
                    # between may differ in body (another note, another
                    # fallback) while the request is the same.
                    answered = await _answer_from_stored_post(
                        adapter, project=project, thread_id=thread_id, author=author,
                        key=key, request=idem_request, otherwise=result,
                    )
                    return answered if answered is not None else result
                if result.get("replayed") is True:
                    # Conclair answered from the stored post itself; its
                    # permission is checked like every other stored answer.
                    stored = await _look_up_stored_post(
                        adapter, project=project, thread_id=thread_id,
                        key=key, request=idem_request,
                    )
                    if stored.envelope is not None:
                        return stored.envelope
                    if stored.match is None:
                        return _gate_error(
                            REPLAY_CHECK_UNEXPECTED,
                            "Conclair replayed the post but its replay-check "
                            "finds no stored post for the key.",
                            idempotency_key=key,
                        )
                    refusal = await _authorize_replay(
                        adapter, project=project, thread_id=thread_id,
                        author=author, match=stored.match,
                    )
                    return refusal if refusal is not None else result
            if "error_type" in result or fallback.wire is None:
                return result
            if fallback.report is not None:
                result["disposition_owner_check"] = fallback.report
            # C-1: read the stored disposition back.
            readback = await _read_back_disposition(
                adapter,
                project=project,
                thread_id=thread_id,
                result=result,
                sent=fallback.wire,
            )
            if readback is not None:
                result["disposition_readback"] = readback
            return result
        finally:
            await adapter.close()

    @mcp.tool()
    async def chatroom_close_thread(
        project: str,
        thread_id: str,
        summary_content: str,
        author: str,
        affects_threads: list[str] | None = None,
        related_tasks: list[str] | None = None,
        tags: list[str] | None = None,
        commit_ref: str = "",
        embodiment: str = "",
        role: str = "",
        naysayer_override_reason: str = "",
        owner_override_reason: str = "",
        settled_head_msg_id: str = "",
    ) -> dict[str, Any]:
        """Close an active thread by posting a decide msg (owner-only).

        USE THIS WHEN: the thread reaches a conclusion and the owner
        wants to record a summary post. Only the original owner may
        call this; non-owner attempts return ChatroomPermissionError.

        Two bypasses of that ownership rule exist, both decided here rather
        than in Conclair: a human's Tier-C force-close
        (``owner_override_reason`` below), and the PR-gate ledger carve-out —
        a driver-opened PR-review thread whose PR GitHub reports as merged
        **with an APPROVED review at the merged head** may be filed by any
        ``closeable_roles`` identity (T-pr-gate-ledger-debt msg-1001 §2; see
        :mod:`magickit.mcp.pr_gate_ledger`). A PR-review thread that fails
        that proof returns ``PrGateLedgerNotClosableError`` and stays open
        for a human — which is the point of it.

        Who may close (two independent stages, both before the owner check):
        1. ``role`` × ``allowed_roles`` -- as on every write path.
        2. ``closeable_roles`` -- the author's identity must be able to act
           as one of {implementer, integrator, proposer}; otherwise
           ``RoleNotAllowedToClose``. This binds the identity's standing
           ``allowed_roles``, not the ``role`` claimed on this call, so it
           cannot be sidestepped by omitting ``role``. Unregistered authors
           are exempt (legacy compatibility) and so is the human identity.
           It is a misconfiguration guard rather than an authorization
           boundary: ``author`` is not authenticated here (see the note on
           ``CLOSEABLE_ROLES``).
        When the identity service cannot be reached, a close is refused with
        ``CloseRoleValidationUnavailableError`` regardless of ``role`` -- stage
        2 does not read ``role``, so there is no "retry without it" remedy on
        this path. The human is unaffected: its close does not consult the
        identity service, and a role it cannot validate is recorded as null.

        embodiment (ADR-2026-05-29-12 self-declared runtime form):
        - mandatory because close emits a ``decide`` msg internally
          (msg-325 §4 mandatory set)
        - exempt when ``author`` is the human identity

        Naysayer gate: if the thread carries the configured gate tag
        (default ``gate:naysayer``), the close is blocked unless a fresh
        independent-naysayer review approves it. Pass
        ``naysayer_override_reason`` (human identity only) to override a
        missing / changes-requested review; the reason is recorded in the
        decide msg. Non-gated threads are unaffected.

        Args:
            summary_content: markdown body of the decide msg. Should
                contain a clear conclusion + decision points so the
                summary stands on its own.
            affects_threads: optional list of thread_ids this decision
                impacts; recorded on the thread row.
            embodiment: see above. Mandatory for non-human authors.
            role: role ``author`` is acting under. Optional; when supplied
                it is validated against the identity's ``allowed_roles``
                and recorded on the emitted decide msg. Close emits a
                decide, so it carries the same role gate as post_message
                (msg-017 I-4) -- an out-of-allowed_roles close is rejected
                with ``RoleNotAllowed``, and an unregistered author's
                unvalidated role is recorded as null rather than as given.
            naysayer_override_reason: human-only override of the naysayer
                gate. The review is evaluated first either way: with a fresh
                APPROVE the close is allowed as ``naysayer_approved`` and this
                text is kept only as prose (no override note: on a non-owner
                force-close in ``owner_override_reason`` and the
                ``[owner-override-by-human]`` note, otherwise in a
                ``[naysayer-approved-close]`` note); without
                one, non-empty engages the override (reason mandatory).
                Ignored on non-gated threads. A non-human author supplying
                it is rejected with NaysayerOverrideForbiddenError.
            owner_override_reason: reason for a human Tier-C force-close of a
                NON-owned thread (ADR-2026-06-04-19 D-5). Required when a
                human closes a thread they do not own, unless the naysayer
                gate confirmed a fresh APPROVE (gated force-close reuses
                naysayer_override_reason; a gated tag with the gate disabled
                does not exempt the reason). Recorded
                in the decide msg + Conclair audit event. Has no effect for
                non-human authors — their routes past ownership are the
                PR-gate ledger carve-out and the settled-disposition
                carve-out, both of which supply their own machine-derived
                reason and take no caller-provided one.
            settled_head_msg_id: request the settled-disposition carve-out
                (mindwire T-done-disposition-auto-close). The msg_id of the
                head the caller judged settled. Empty (default) changes
                nothing. When set, the close proceeds only if the author is a
                configured (``settled_close.closers``, empty by default) and
                registered closeable identity, the thread is open, not a
                PR-gate ledger thread and not human-owned, and its current
                head is exactly this msg: a ``role=proposer`` post storing
                ``disposition.kind == "done"`` with no next_participant, older
                than ``settled_close.grace_seconds`` (24h). The naysayer gate
                runs first. Every other outcome is
                ``SettledDispositionNotClosableError`` with a machine-readable
                ``details.reason`` (e.g. ``head_moved``, ``grace_pending``,
                ``closer_not_configured``). Conclair re-checks the head under
                its row lock and answers 422 ``head_moved`` if it changed in
                between.

        Returns:
            On success: {"thread": {... status=resolved ...},
                         "decide_msg": {...}}.
            On failure (embodiment missing -> EmbodimentRequiredError,
            role gate -> RoleNotAllowed,
            closeable_roles gate -> RoleNotAllowedToClose /
            CloseRoleValidationUnavailableError (this path never returns
            RoleValidationUnavailableError -- an unusable lookup is answered
            by the close-specific envelope),
            naysayer gate -> NaysayerReviewRequiredError /
            NaysayerReviewStaleError / NaysayerChangesRequestedError /
            NaysayerOverrideForbiddenError, owner-override reason missing ->
            OwnerOverrideReasonRequiredError, PR-review thread without a
            provable APPROVE at its merged head ->
            PrGateLedgerNotClosableError, settled_head_msg_id not provably
            settled -> SettledDispositionNotClosableError, non-owner
            (non-human) -> 403,
            already resolved -> 409, etc.): error_type envelope.

        System-alert self-close carve-out (SpirrowGames/spirrow-magickit#180,
        ``system_alert_self_close.enabled``, off by default): when stage 2
        above refuses with ``RoleNotAllowedToClose``, a close that names no
        ``role`` and no other carve-out or override is admitted past stage 2
        only if the request's verified principal equals the one configured for
        the author in ``system_alert_self_close.principals`` (empty by default;
        an empty map, an unauthenticated request or an instance without auth
        admits nothing), and the author owns the thread, is a configured
        closer, the thread is
        tagged ``system-alert`` plus exactly one configured kind, and the last
        non-empty line of ``summary_content`` is the
        ``[system-alert-self-close] author=… kind=… verdict=… ref=… sha=…``
        trailer agreeing with all of that (see
        :mod:`magickit.mcp.system_alert_self_close`). The naysayer gate and
        Conclair's owner check still run. Magickit checks the trailer's form
        and its agreement with the caller and the thread only; whether
        ``.mindwire-gate`` is really at that ref and sha is mindwire's
        ``gate_bootstrap.py``'s to guarantee. When the carve-out does not
        apply, the response is the unchanged ``RoleNotAllowedToClose``
        envelope.

        A caller whose verified principal is in
        ``system_alert_self_close.confined_principals`` (empty by default)
        may close only through that carve-out: any close it did not admit is
        refused, with the earlier refusal or ``ConfinedCredentialCloseRefused``
        (see :mod:`magickit.mcp.confined_principal`).
        """
        # T-reject-fermi-posts-without-role-embodiment D2: pure, first.
        declared_error = _check_role_embodiment_declared(
            author=author, role=role, embodiment=embodiment
        )
        if declared_error is not None:
            return declared_error

        # close_thread emits a decide msg internally; same mandatory
        # rule as msg_type="decide" on post_message.
        if author not in HUMAN_IDENTITY_NAMES and not embodiment:
            return _embodiment_required_error(msg_kind="close_thread (emits decide)")

        # I-4: the emitted decide is a message like any other, so the role
        # gate applies here too -- otherwise close would be a bypass. I-7 adds
        # the second stage (closeable_roles) on the same lookup. Both run
        # before any Conclair call, so a rejection here is unambiguously not
        # the owner check.
        gate = await _check_close_permitted(author=author, role=role)
        if gate.error is not None:
            # System-alert self-close carve-out (#180): may override this one
            # refusal and nothing else; every other outcome returns it as is.
            admitted = await _system_alert_self_close_admits(
                gate_error=gate.error,
                project=project,
                thread_id=thread_id,
                author=author,
                role=role,
                summary_content=summary_content,
                settled_head_msg_id=settled_head_msg_id,
                owner_override_reason=owner_override_reason,
                naysayer_override_reason=naysayer_override_reason,
            )
            if not admitted:
                return gate.error
            gate = _ALLOW_WITHOUT_ROLE
        elif _caller_is_confined():
            # Stage 2 of the confinement (design v0.4 Obj-2-1): a confined
            # credential closes only through the carve-out above. A close
            # that passed closeable_roles on its own (a closeable, human or
            # unregistered author) is not one, so it is refused here.
            return _confined_close_refusal(author=author)

        adapter = _adapter()
        try:
            policy = await _enforce_close_policies(
                adapter,
                project=project,
                thread_id=thread_id,
                author=author,
                body_content=summary_content,
                naysayer_override_reason=naysayer_override_reason,
                owner_override_reason=owner_override_reason,
                settled_head_msg_id=settled_head_msg_id,
            )
            if policy["action"] == "block":
                return policy["envelope"]

            return await adapter.close_thread(
                project=project,
                thread_id=thread_id,
                summary_content=policy["content"],
                author=author,
                affects_threads=affects_threads,
                related_tasks=related_tasks,
                tags=tags,
                commit_ref=commit_ref or None,
                embodiment=embodiment or None,
                role=gate.role,
                owner_override=policy["owner_override"],
                owner_override_reason=policy["owner_override_reason"],
                close_sanction=policy["close_sanction"],
                authenticated_principal=current_principal(),
            )
        finally:
            await adapter.close()

    @mcp.tool()
    async def chatroom_list_threads(
        project: str,
        status_filter: list[str] | None = None,
        owner: str = "",
        limit: int = 100,
        offset: int = 0,
        identity_name: str = "",
    ) -> dict[str, Any]:
        """List threads in a project with optional filters.

        USE THIS WHEN: starting a session and you want the list of
        active / awaiting_reply threads owned by you, or surveying the
        project's open work.

        Sorted by **last activity** — the thread holding the newest msg
        comes first — not by when the thread was opened: an old thread
        posted to today is above a younger silent one. The rank is the
        server-allocated msg sequence, so `last_activity_at` (a
        caller-supplied timestamp) is a display value, not the order.

        Args:
            status_filter: optional list of statuses to include
                (active / awaiting_reply / resolved / superseded /
                parked). Empty = all.
            owner: optional owner filter (exact match).
            limit: 1..1000, default 100.
            offset: pagination, default 0.
            identity_name: who is reading (e.g. "Heisenberg"). Passed to
                Conclair as-is; empty = sent without a reader. A listing
                moves no read cursor (source record: docs/mcp-tools.md,
                "Read cursor").

        Returns:
            {"items": [Thread...], "total": int, "limit": int,
             "offset": int}, where each Thread is:
            {project, thread_id, title, owner, status, created_at,
             created_by_msg, resolved_by_msg, affects_threads, tags,
             last_msg_id, msg_count, last_activity_at}.

            **`created_by_msg` is the FIRST msg (the propose), not the
            latest.** It never moves, and it is not a measure of how
            much is in the thread -- read `msg_count` /
            `last_msg_id` / `last_activity_at` for that. A listing row
            showing `created_by_msg: "msg-867"` says nothing about
            whether the thread has 1 msg or 40; assuming the former is
            how a live thread got taken for a leftover on 2026-08-15.

            `last_msg_id` is the same value the inbox reports as
            `latest_msg_id`.
        """
        adapter = _adapter()
        try:
            return await adapter.list_threads(
                project=project,
                status_filter=status_filter,
                owner=owner or None,
                limit=limit,
                offset=offset,
                identity_name=identity_name or None,
            )
        finally:
            await adapter.close()

    @mcp.tool()
    async def chatroom_get_thread(
        project: str,
        thread_id: str,
        mode: Literal["full", "summary"] = "full",
        digest: Literal["off", "include", "only"] = "off",
        identity_name: str = "",
    ) -> dict[str, Any]:
        """Fetch a thread plus its messages, optionally as an LLM digest.

        USE THIS WHEN: you need to read the conversation. For resolved
        threads use mode="summary" to load only the decide msg
        (saves tokens). To find out what a long thread is about without
        paying for it, use digest="only".

        Args:
            mode: which **messages** come back. "full" (default) returns
                every msg in numeric msg_id order. "summary" on a
                resolved thread returns only the decide msg; on active /
                awaiting_reply / superseded / parked it behaves the same
                as "full".
            digest: whether to include the stored **LLM summary** of the
                thread. Orthogonal to `mode` -- `mode` filters messages,
                `digest` adds (or substitutes for) a separate object.
                - "off" (default): unchanged behaviour, no digest.
                - "include": messages *and* the digest.
                - "only": the digest plus the messages it does NOT yet
                  cover, i.e. "what this thread is about, and what has
                  happened since that was written".
            identity_name: who is reading (e.g. "Heisenberg"). Passed to
                Conclair as-is; empty = sent without a reader. Conclair
                decides what that marks read -- Magickit keeps no read
                logic. It advances that identity's cursor over the msgs
                whose body it returned, and moves nothing when no reader
                is named (source record: docs/mcp-tools.md, "Read
                cursor"). **Not forwarded with digest="only"**: that mode
                drops the msgs the digest covers after Conclair has
                returned them, so forwarding would mark read msgs whose
                body you never received. Do not follow it with
                `chatroom_mark_read` either: the cursor is one position
                per thread, so marking up to the last msg_id this call
                returned also marks read the covered msgs before it.
                To mark the thread read, fetch it again with
                mode="full" and `identity_name`, which advances the
                cursor over the bodies it returns.

        Digest semantics (digest != "off"):
            `digest` is Conclair's envelope: `{present, style,
            thread_last_msg_id, thread_msg_count, digest: {...}}`, where
            the inner object carries the summary text plus
            `source_last_msg_id` / `behind_by` / `stale` / `producer` /
            `generated_at`. **`present: false` is a normal answer**, not
            an outage: threads below `digest.min_msg_count` /
            `min_input_chars` are deliberately never digested, and a
            freshly opened one has not been swept yet.

            `digest_status` says what you got, in one word:
            - "fresh": a digest covering the newest msg in the thread.
            - "stale": a digest plus newer messages it does not cover.
            - "absent": no digest exists -- with digest="only" the full
              read is returned instead, so you are never left with
              nothing.
            - "coverage_unknown": a digest exists but the msg it was
              written against is not in this response (e.g. combined
              with mode="summary"). Nothing is elided in that case.

            With digest="only", `messages` holds only the uncovered tail
            and `messages_omitted` counts what was dropped. `thread`'s
            `msg_count` still counts the whole thread, so the two
            disagreeing is expected -- the same way it already does in
            mode="summary".

        DO NOT decide from the digest alone. It is a ~200-char `concise`
        summary produced by Lexora `light`; it cites msg ids but drops
        most of the argument. Closing a thread, issuing or reading a
        naysayer verdict, and anything else this module gates on reads
        the raw message bodies -- so re-read with digest="off" (or
        "include") before acting, and treat digest="only" as triage.

        Returns:
            {"thread": Thread, "messages": [Message...], "mode":
             "full"|"summary"}, plus `digest` / `digest_mode` /
            `digest_status` (and `messages_omitted` when digest="only"
            elided anything) when a digest was requested.

            `thread` carries the same activity rollup as the listing
            (`msg_count` / `last_msg_id` / `last_activity_at`). In
            `summary` mode `messages` is filtered to the decide msg
            while `msg_count` still counts the whole thread -- so the
            two disagreeing is expected, not a bug.
        """
        adapter = _adapter()
        try:
            view = await adapter.get_thread(
                project=project,
                thread_id=thread_id,
                mode=mode,
                include_digest=digest != "off",
                # digest="only" elides msgs below, after Conclair has already
                # returned them; forwarding the reader would mark read msgs
                # the caller never receives. Pinned by
                # tests/unit/test_mcp_chatroom_tools.py::
                # test_get_thread_digest_only_does_not_forward_identity.
                identity_name=(identity_name or None) if digest != "only" else None,
            )
        finally:
            await adapter.close()

        if digest == "off" or not isinstance(view, dict) or "error_type" in view:
            # Conclair's error envelope is forwarded as-is, like every other
            # tool in this module: a failed read must not come back wearing
            # the shape of a successful one.
            return view

        view["digest_mode"] = digest
        body = _digest_body(view)
        if body is None:
            view["digest_status"] = "absent"
            return view

        messages = view.get("messages")
        tail = (
            _uncovered_tail(messages, body.get("source_last_msg_id"))
            if isinstance(messages, list)
            else None
        )
        if tail is None:
            view["digest_status"] = "coverage_unknown"
            return view

        # `stale` is Conclair's own derivation (digest vs the thread's
        # current last_msg_id) and is the authority; the tail is only the
        # fallback for a store that did not compute it.
        stale = body.get("stale")
        view["digest_status"] = (
            "stale" if (bool(tail) if stale is None else bool(stale)) else "fresh"
        )
        if digest == "only":
            view["messages"] = tail
            view["messages_omitted"] = len(messages) - len(tail)
        return view

    @mcp.tool()
    async def chatroom_list_events(
        project: str,
        thread_id: str = "",
        action: Literal[
            "", "open_thread", "post_message", "status_transition", "mark_read",
        ] = "",
        since: str = "",
        until: str = "",
        limit: int = 100,
        offset: int = 0,
        identity_name: str = "",
    ) -> dict[str, Any]:
        """List audit log events (thread / message activity).

        USE THIS WHEN: tracing what changed in the chatroom over a time
        window, or auditing a specific thread's history.

        Args:
            thread_id: optional filter to a single thread.
            action: optional filter — "open_thread" / "post_message" /
                "status_transition" / "mark_read". Empty = all actions.
            since: ISO 8601 inclusive lower bound (e.g.
                "2026-05-01T00:00:00Z"). Empty = no lower bound.
            until: ISO 8601 exclusive upper bound. Empty = no upper bound.
            limit: 1..1000, default 100.
            identity_name: who is reading (e.g. "Heisenberg"). Passed to
                Conclair as-is; empty = sent without a reader. It moves
                no read cursor (source record: docs/mcp-tools.md, "Read
                cursor").

        Returns:
            {"items": [Event...], "total": int, "limit": int,
             "offset": int}, ordered (timestamp DESC, id DESC).
        """
        adapter = _adapter()
        try:
            return await adapter.list_events(
                project=project,
                thread_id=thread_id or None,
                action=action or None,
                since=since or None,
                until=until or None,
                limit=limit,
                offset=offset,
                identity_name=identity_name or None,
            )
        finally:
            await adapter.close()

    @mcp.tool()
    async def chatroom_check_integrity(project: str) -> dict[str, Any]:
        """Audit chatroom invariants for a project.

        USE THIS WHEN: troubleshooting suspected data corruption, or
        running a periodic health audit.

        Returns:
            {"issues": [IntegrityIssue...], "issue_count": int,
             "checked_at": ISO 8601 timestamp, "owner_audit": {...}}.
             Always 200 even when issues exist (this is a report endpoint,
             not enforcement).

        Conclair's checks are extended here with D-8 (2): every thread
        whose ``owner`` does not resolve to a registered identity is listed
        as an ``owner_unresolved_identity`` issue. ``owner_audit`` says
        whether that audit ran (``status``: ``complete`` / ``unavailable``)
        and lists under ``unverified`` the owners the registry could not
        answer for -- those are not counted as issues.
        """
        adapter = _adapter()
        try:
            report = await adapter.check_integrity(project=project)
            if not isinstance(report, dict) or "error_type" in report:
                return report
            owner_audit = await _audit_thread_owners(adapter, project)
            issues = list(report.get("issues") or [])
            issues.extend(owner_audit["issues"])
            report["issues"] = issues
            report["issue_count"] = len(issues)
            report["owner_audit"] = owner_audit["audit"]
            return report
        finally:
            await adapter.close()

    @mcp.tool()
    async def chatroom_mark_read(
        project: str,
        thread_id: str,
        identity_name: str,
        up_to_msg_id: str = "",
    ) -> dict[str, Any]:
        """Advance my read cursor on a thread to an explicit point.

        USE THIS WHEN: I've finished reading a thread (or up to a point in
        it) and want to record that, so a later `chatroom_my_unread` call
        doesn't surface it again.

        Cursor model (see CLAUDE.md "Read cursor" section):
        - per (project, identity_name, thread_id), records
          `last_read_msg_id`.
        - this is not the only way the cursor moves. Conclair decides the
          rest (T-chatroom-ops-pass-identity D-1; source record:
          docs/mcp-tools.md, "Read cursor"): `chatroom_get_thread` with
          `identity_name` advances it over the msgs whose body was
          returned; a post by a registered author advances the author's
          cursor to that post; `chatroom_mark_all_read` advances every
          thread of the project. `chatroom_get_thread` with
          digest="only" does not forward `identity_name` (see there).
        - monotonic forward only: a request older than the current cursor
          is a silent no-op (`advanced=false`); the response always
          reflects the *current* cursor state.

        Args:
            project: chatroom project (e.g. "spirrow-magickit").
            thread_id: target thread.
            identity_name: whose cursor (e.g. "Heisenberg"). The cursor
                is per-identity; another identity's cursor is unaffected.
            up_to_msg_id: optional. Empty (default) = catch up to the
                thread's current latest msg. Pass a specific msg_id to
                bookmark "I've read up to here".

        Returns:
            {"project", "identity_name", "thread_id", "last_read_msg_id",
             "updated_at", "advanced"}. `advanced=true` means the cursor
            moved and a `mark_read` audit event was emitted; `false` is
            the same-position-or-rewind no-op.
            On failure (thread not found / msg_id not in thread):
            conclair error envelope.
        """
        adapter = _adapter()
        try:
            return await adapter.mark_read(
                project=project,
                thread_id=thread_id,
                identity_name=identity_name,
                # Empty string at the MCP surface -> None on the wire so
                # the server interprets "catch up to latest". Matches the
                # pattern already used in this file for `commit_ref` etc.
                up_to_msg_id=up_to_msg_id or None,
            )
        finally:
            await adapter.close()

    @mcp.tool()
    async def chatroom_mark_all_read(
        project: str,
        identity_name: str,
    ) -> dict[str, Any]:
        """Mark every thread of a project read, up to its newest msg.

        USE THIS WHEN: you want to clear your whole inbox for a project at
        once -- e.g. after a long absence, where reading each thread is not
        the point and a fresh inbox from here on is.

        Passed straight to Conclair's ``POST /read-all``
        (T-identity-required-and-auto-read-cursor D-4). Which cursors move
        is Conclair's decision; Magickit keeps no read logic. Resolved
        threads are included. It advances only the cursors that are
        behind their thread's latest msg at the moment it runs. A msg
        posted or a thread opened after a previous call can therefore be
        marked read by a re-run (unless your own post or an
        identity-bearing get_thread already moved that cursor), so do
        not retry this call to recover from an ambiguous response unless
        that is what you want.

        Args:
            project: chatroom project (e.g. "spirrow-magickit").
            identity_name: whose cursors (e.g. "Heisenberg"). Required.

        Returns:
            {"project", "identity_name", "threads_seen", "advanced",
             "skipped"}. `skipped="unknown"` means the identity is not in
            Conclair's registry copy and nothing was written -- check the
            spelling. On failure: conclair error envelope.
        """
        adapter = _adapter()
        try:
            return await adapter.mark_all_read(
                project=project, identity_name=identity_name,
            )
        finally:
            await adapter.close()

    @mcp.tool()
    async def chatroom_my_unread(
        project: str,
        identity_name: str,
        include_resolved: bool = False,
        limit: int = 100,
        offset: int = 0,
    ) -> dict[str, Any]:
        """Inbox: threads with at least one msg I have not read.

        USE THIS WHEN: starting a session, to triage what needs
        attention before doing anything else. Pair with
        `chatroom_get_thread` to read the new msgs, then
        `chatroom_mark_read` to advance the cursor once handled.

        Inbox semantics:
        - a thread the identity has never `mark_read`'d shows up with
          `last_read_msg_id=null` and `unread_count` = the whole thread
          size (handoff-safety default). Catch up with
          `chatroom_mark_read(thread_id=..., up_to_msg_id="")`.
        - results are sorted most unread first, then by the newest msg
          in the thread (not by when the thread was created), so the
          first page is the actionable surface.
        - resolved threads are excluded by default. Pass
          `include_resolved=True` to see them (e.g. for archive review).

        Args:
            project: chatroom project to triage.
            identity_name: whose inbox (e.g. "Heisenberg"). Required --
                there is no implicit "current actor" at the MCP layer.
            include_resolved: include `status="resolved"` threads.
                Default False.
            limit: 1..1000, default 100.
            offset: pagination, default 0.

        Returns:
            {"items": [{thread_id, title, status, owner, latest_msg_id,
             last_read_msg_id, unread_count}, ...], "total", "limit",
             "offset"}.
        """
        adapter = _adapter()
        try:
            return await adapter.list_unread(
                project=project,
                identity_name=identity_name,
                include_resolved=include_resolved,
                limit=limit,
                offset=offset,
            )
        finally:
            await adapter.close()
