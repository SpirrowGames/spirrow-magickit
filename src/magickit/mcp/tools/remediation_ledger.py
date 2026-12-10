"""Remediation ledger write tool — OAuth instance only.

thread: spirrow-magickit ``T-human-work-labels-and-discretion-precedents``
(Bohr 設計 v1 A-4 msg-2312、v2 の A-4 改 / A-7 改 msg-2314、Einstein の go
msg-2317)。

``remediation_ledger_write`` records a root fix and the causes / routes it is
meant to remove, so the label-stats page can compare the weeks before and
after its deploy. The ledger is written only from the dashboard and from this
OAuth-only tool: on the unauthenticated loop instance the tool is not
registered, and there is no read tool there either
(``tests/unit/test_label_stats.py::test_ledger_tool_absent_without_auth``).
This keeps the loop from writing the baseline date of its own fix; it does not
guarantee that the implementer and the recorder are different people.

The writer is the verified OAuth subject, taken the same way as
``escalation_label_write``; without one the call is refused and nothing is
written (``tests/unit/test_label_stats.py::test_ledger_tool_refuses_without_verified_subject``).
"""

from __future__ import annotations

from typing import Any

from fastmcp import FastMCP

from magickit.config import Settings
from magickit.mcp.tools.escalation_label import _token_actor
from magickit.utils.logging import get_logger
from magickit.web import escalation_labels as labels
from magickit.web import label_stats

logger = get_logger(__name__)


async def ledger_write(
    *,
    actor: dict[str, Any] | None,
    fix_ref: str,
    causes: list[str],
    routes: list[str] | None = None,
    deploy_request_id: str = "",
    deployed_on: str = "",
    status: str = "active",
    note: str = "",
) -> dict[str, Any]:
    """The tool body: actor first, then the shared checks in ``write_ledger``."""
    if actor is None:
        return {
            "ok": False,
            "error_type": labels.ERR_ACTOR_UNVERIFIED,
            "message": "OAuth の主体 (sub) を確認できないため、書き込みを拒否しました。",
        }
    stored, error = await label_stats.write_ledger(
        actor=actor,
        fix_ref=fix_ref,
        causes=list(causes or []),
        routes=list(routes or []),
        deploy_request_id=deploy_request_id,
        deployed_on=deployed_on,
        status=status,
        note=note,
    )
    if error is not None:
        return {
            "ok": False,
            "error_type": error,
            "message": label_stats.LEDGER_ERROR_MESSAGES.get(error, labels.ERROR_UNKNOWN_MESSAGE),
        }
    return {"ok": True, "row": stored}


def register_tools(mcp: FastMCP, settings: Settings, *, allow_write: bool) -> None:
    """Register ``remediation_ledger_write`` when ``allow_write`` is true."""
    del settings
    if not allow_write:
        logger.info("Remediation ledger tool not registered (unauthenticated instance)")
        return

    @mcp.tool()
    async def remediation_ledger_write(
        fix_ref: str,
        causes: list[str],
        routes: list[str] | None = None,
        deploy_request_id: str = "",
        deployed_on: str = "",
        status: str = "active",
        note: str = "",
    ) -> dict[str, Any]:
        """Record (or revise) a root fix in the remediation ledger.

        Each call appends a new revision for `fix_ref`; the latest revision is
        the one the label-stats page judges.

        Args:
            fix_ref: the thread of the fix, "<project>/<thread_id>".
            causes: the causes this fix is meant to remove (one or more of
                cross_thread_post, thread_open, readonly_check, redecided,
                mechanism_false_positive, discretion, human_only, other).
            routes: the card routes it covers; empty means every route.
                next_human is not accepted (stats cards never carry it).
            deploy_request_id: a magickit deploy request; its succeeded time
                becomes the deploy date. Give this or `deployed_on`, not both.
            deployed_on: the deploy date (YYYY-MM-DD, JST) for fixes that did
                not go through magickit's Deploy.
            status: "active" or "retired".
            note: one line, up to 200 characters.

        Returns:
            {"ok": true, "row": {...}} or {"ok": false, "error_type", "message"}.
        """
        return await ledger_write(
            actor=_token_actor(),
            fix_ref=fix_ref,
            causes=causes,
            routes=routes,
            deploy_request_id=deploy_request_id,
            deployed_on=deployed_on,
            status=status,
            note=note,
        )
