"""Discretion precedent tools — B1 (B-3 / B-5).

thread: spirrow-magickit ``T-human-work-labels-and-discretion-precedents``
(Bohr 設計 v1 B-3/B-5 msg-2312、v2 の B-3 改 / B-5 改 msg-2314、B1 の指示
msg-2425、Einstein の go msg-2426)。

Two tools, split by instance the same way as ``deploy_approve``:

- ``precedents_active`` (read) is registered on **both** instances. The loop
  reads the active precedents of a project, their hash and the fixed
  invariant from it.
- ``precedent_propose`` (write) is registered **only** where the caller
  authenticated (the OAuth instance). It writes ``status=candidate`` only and
  revises only precedents whose current row is a candidate. The writer is the
  verified OAuth subject, taken as in ``escalation_label_write``; without one
  the call is refused and nothing is written. The basis msg and quote are
  checked the same way as for a label.

``precedent_search`` (read, T-precedent-hints-on-decision-cards 6a) is
registered **only** on the OAuth instance (``allow_search``), never on the
loop instance. It returns nothing the OAuth caller cannot already read there:
the precedent fields are ``precedents_active``'s, which that instance already
serves for any ``project``; the quote is a span of those fields; and
``source_msg`` points at a ChatRoom msg that instance's ``chatroom_get_thread``
already reads. It writes nothing.
Pinned by ``tests/unit/test_precedent_search.py::test_search_tool_only_on_oauth_instance``.

No tool on either instance approves, rejects, withdraws or promotes a
precedent (Takahito ruling 2): that is the dashboard's approval form (B2).
Pinned by ``tests/unit/test_discretion_precedents.py::test_no_approval_tool_on_any_instance``.
"""

from __future__ import annotations

from typing import Any

from fastmcp import FastMCP

from magickit.config import Settings
from magickit.mcp.tools.escalation_label import _token_actor
from magickit.utils.logging import get_logger
from magickit.web import precedent_search as precedent_search_impl
from magickit.web import precedents

logger = get_logger(__name__)


def register_tools(
    mcp: FastMCP, settings: Settings, *, allow_write: bool, allow_search: bool = False
) -> None:
    """Register ``precedents_active`` always, ``precedent_propose`` only when ``allow_write``,
    ``precedent_search`` only when ``allow_search``.

    Pinned by ``tests/unit/test_discretion_precedents.py::test_propose_tool_absent_without_auth``
    and ``tests/unit/test_precedent_search.py::test_search_tool_only_on_oauth_instance``.
    """
    del settings

    @mcp.tool()
    async def precedents_active(project: str) -> dict[str, Any]:
        """Read the active discretion precedents that apply to a project.

        Args:
            project: the project name (e.g. "spirrow-mindwire").

        Returns:
            {"ok": true, "project", "precedents": [{precedent_id, version, kind,
            narrows, principle, applies_when, does_not_apply_when}, ...],
            "precedents_hash": "pv1:<sha256 hex>", "invariant": "..."}, or
            {"ok": false, "error_type", "message"} when the table cannot be read.
            The invariant holds whatever the precedents say: a case under
            rule 1, 3 or 6 is still asked.
        """
        return await precedents.active(project)

    if allow_search:

        @mcp.tool()
        async def precedent_search(project: str, question: str) -> dict[str, Any]:
            """Find the active discretion precedents that apply to a question. Read-only.

            The same check as the decision cards: every active precedent of the
            project is judged against the question by Lexora (light), and only
            those judged to apply with a quote verified against their principle
            or applies_when are returned.

            Args:
                project: the project name (e.g. "spirrow-mindwire").
                question: the question as it would be put to a person.

            Returns:
                {"ok": true, "project", "considered", "matches": [{precedent_id,
                version, kind, status, narrows, principle, applies_when,
                does_not_apply_when, quote, source_msg}, ...], "ask_broken",
                "precedents_hash", "question_chars"}. "matches" holds only the verified matches; an
                empty list means zero verified matches, not that no precedent
                applies: an element whose quote failed verification is dropped.
                "ask_broken": true means an "ask" precedent was judged to apply
                (or was missing from the reply) but could not be verified --
                that ask is unresolved, so no negative conclusion may be drawn
                and the question should still be put to a person (the decision
                cards stop proposing in that state). {"ok": false, "error_type", "message"}
                means the check could not be made (store unreadable, Lexora
                failed or replied malformed, or matching disabled) -- it does
                NOT mean no precedent applies.
            """
            return await precedent_search_impl.search(project, question)

    if not allow_write:
        logger.info("Precedent propose tool not registered (unauthenticated instance)")
        return

    @mcp.tool()
    async def precedent_propose(
        kind: str,
        narrows: str,
        principle: str,
        applies_when: list[str],
        does_not_apply_when: list[str],
        projects: list[str],
        basis_project: str,
        basis_thread_id: str,
        basis_msg_id: str,
        basis_quote: str,
        source_label_id: int | None = None,
        source_project: str = "",
        source_thread_id: str = "",
        source_msg_id: str = "",
        precedent_id: str = "",
        expected_rev: int | None = None,
    ) -> dict[str, Any]:
        """Propose a discretion precedent as a candidate, or revise a candidate.

        Use this only where Takahito's words exist for the principle: quote
        them in `basis_quote` and name the msg they are in. A person approves
        candidates on the dashboard; this tool cannot approve anything.

        Args:
            kind: "no_ask" (need not ask), "ask" (should have asked) or
                "no_human_task" (work an agent can do instead of a person).
            narrows: no_ask -> "rule_2" or "none"; no_human_task -> "rule_4";
                ask -> "none".
            principle: the principle, one or two sentences.
            applies_when: one or more conditions under which it applies.
            does_not_apply_when: one or more conditions under which it does not.
            projects: the projects it covers; one or more names, no "*".
            basis_project / basis_thread_id / basis_msg_id: the msg carrying
                Takahito's words.
            basis_quote: Takahito's words, 1-200 characters, copied from that msg.
            source_label_id: the label this came from, or give
                source_project / source_thread_id / source_msg_id instead.
            precedent_id: empty to propose a new candidate; set it (with
                `expected_rev`, the current rev) to revise a candidate.
            expected_rev: the rev you read; a stale rev is refused with the
                current row.

        Returns:
            {"ok": true, "row": {...}} or {"ok": false, "error_type", "message"}.
        """
        return await precedents.propose(
            actor=_token_actor(),
            kind=kind,
            narrows=narrows,
            principle=principle,
            applies_when=applies_when,
            does_not_apply_when=does_not_apply_when,
            projects=projects,
            basis_project=basis_project,
            basis_thread_id=basis_thread_id,
            basis_msg_id=basis_msg_id,
            basis_quote=basis_quote,
            source_label_id=source_label_id,
            source_project=source_project,
            source_thread_id=source_thread_id,
            source_msg_id=source_msg_id,
            precedent_id=precedent_id,
            expected_rev=expected_rev,
        )
