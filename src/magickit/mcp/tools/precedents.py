"""Precedent search MCP tool (判例による一次対応 単位 6a, design §F).

``precedent_search`` lets a session look up the person's past rulings before it
asks them. **Read-only**: it creates no precedent and changes no status.

It calls :func:`magickit.web.precedent_search.search_precedents`, the same function
the decision card's background task uses, so the matching rules (retired never
returned, scope kept, quote verified against the ruling) live in one place
(``tests/unit/test_precedent_search_tool.py``).

Registered on both instances, like the other read tools (``chatroom_get_thread``,
``host_probe``): reading a precedent grants nothing. Nothing in magickit tells a
role session to use it; that is design §F unit 6b, which awaits a ruling.
"""

from __future__ import annotations

from typing import Any

from fastmcp import FastMCP

from magickit.config import Settings, get_settings
from magickit.utils.logging import get_logger
from magickit.web import precedent_search as search_module

logger = get_logger(__name__)

#: ``error_type`` when the search could not run (Prismind / store / Lexora failed
#: or timed out). Never reported as "no precedents".
ERR_UNAVAILABLE = "PrecedentSearchUnavailable"
ERR_INVALID_ARGUMENT = "InvalidArgument"


def _precedent(match: search_module.PrecedentMatch) -> dict[str, Any]:
    summary = match.summary()
    return {
        "id": summary["id"],
        "label": summary["label"],
        "status": summary["status"],
        "scope": summary["scope"],
        "principle": summary["principle"],
        "quote": summary["quote"],
        "project": summary["project"],
        "thread_id": summary["thread_id"],
        "decide_msg_id": summary["decide_msg_id"],
    }


async def precedent_search_impl(
    *, project: str, question: str, limit: int, settings: Settings | None = None
) -> dict[str, Any]:
    """The tool body (separate so tests can call it without a client)."""
    try:
        result = await search_module.search_precedents(
            project=project,
            question=question,
            options=None,
            thread_id=None,
            limit=limit,
            settings=settings or get_settings(),
        )
    except ValueError as e:
        return {"error_type": ERR_INVALID_ARGUMENT, "error": str(e), "details": {}}
    if result.outcome == search_module.OUTCOME_UNAVAILABLE:
        return {
            "error_type": ERR_UNAVAILABLE,
            "error": result.error or "precedent search failed",
            "details": {"stage": result.stage, "timed_out": result.timed_out},
        }
    return {
        "precedents": [_precedent(m) for m in result.matches],
        "searched": result.candidates,
    }


def register_tools(mcp: FastMCP, settings: Settings) -> None:
    """Register ``precedent_search`` (both instances; read-only)."""

    @mcp.tool()
    async def precedent_search(project: str, question: str, limit: int = 5) -> dict[str, Any]:
        """Look up the person's past rulings (precedents) that answer a question.

        USE THIS WHEN: you are about to ask the person (``NEXT: human`` / ``ASK:``)
        and want to know whether they already ruled on the same kind of question.

        拘束力を持つのは standing だけ。raw は参考として返すが、それを根拠に人に
        聞かずに進めてはいけない。第 1・3・6 条に触れる問いは判例があっても人に聞く。
        (Only ``standing`` precedents bind. ``raw`` ones are returned for reference
        and are not grounds to proceed without asking. A question that touches
        rule 1, 3 or 6 goes to the person even when a precedent exists.)

        What it does: finds precedents similar to ``question`` (Prismind), keeps
        those whose scope covers ``project`` (``project``: that project only;
        ``global``: any project; ``thread``-scoped ones are never returned here),
        never returns ``retired`` ones, asks Lexora which ones apply, and returns
        only those whose ``quote`` is verified to appear in the precedent's ruling
        (the chosen option, the person's words, or the principle). Read-only.

        Args:
            project: the project the question belongs to.
            question: the question you would ask the person, in full.
            limit: how many precedents to consider (1..10, default 5).

        Returns:
            On success: ``{"precedents": [{"id", "label" (e.g. "P-12"),
            "status" ("standing" | "raw"), "scope", "principle" (or null),
            "quote", "project", "thread_id", "decide_msg_id"}], "searched": n}``.
            ``precedents`` is ``[]`` when nothing applies.

            When the search could not run (Prismind, the precedent store or
            Lexora failed or timed out): ``{"error_type":
            "PrecedentSearchUnavailable", "error", "details": {"stage",
            "timed_out"}}`` with no ``precedents`` key. Treat it as "no
            precedent" and ask the person as before; it is not "nothing found".

            Bad arguments: ``{"error_type": "InvalidArgument", ...}``.
        """
        return await precedent_search_impl(
            project=project, question=question, limit=limit, settings=settings
        )

    logger.info("Precedent search tool registered")


__all__ = [
    "ERR_INVALID_ARGUMENT",
    "ERR_UNAVAILABLE",
    "precedent_search_impl",
    "register_tools",
]
