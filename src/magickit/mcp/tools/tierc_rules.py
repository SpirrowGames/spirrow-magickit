"""``get_tierc_rules``: the Tier-C rules (六ヶ条) and their version, over MCP.

Design: spirrow-magickit ``T-tierc-rules-served-by-magickit`` rev.2
(msg-2476 §2, go msg-2477). The HTTP twin is ``GET /api/tierc-rules``
(:mod:`magickit.web.tierc_rules`); both call
:func:`magickit.core.tierc_rules_source.read_rules_async` and return the
same body (tests/unit/test_tierc_rules_api.py::test_mcp_and_http_return_the_same_body).

Read-only: it runs ``rev-parse`` / ``merge-base`` / ``cat-file`` and
nothing else, so it is registered on both MCP instances. It is deliberately
NOT in the mindwire readonly proxy's tool set (msg-2476 Obj-1-9): that
proxy redacts responses, and a rewritten ``content`` would no longer hash
to ``sha256``.
"""

from __future__ import annotations

from typing import Any

from fastmcp import FastMCP

from magickit.config import Settings
from magickit.core.tierc_rules_source import (
    TierCRulesCommitRejected,
    TierCRulesSource,
    TierCRulesUnavailable,
    error_payload,
    read_rules_async,
)

#: The client guidance (D-4 of msg-2472), shared by the MCP docstring, the
#: HTTP route and docs/tierc-rules.md.
CLIENT_GUIDANCE = """\
How to use the rules (D-4):
- Do not summarise or copy the rules. Read them each time from this tool
  (or HTTP GET /api/tierc-rules), or from the `rules` attached to a
  decision card.
- Write the version as the pair (commit_sha, sha256).
- The rules change only by a pull request to spirrow-docs; Takahito's merge
  is the approval. Magickit neither holds nor edits them."""


def register_tools(mcp: FastMCP, settings: Settings) -> None:
    """Register ``get_tierc_rules``."""
    source = TierCRulesSource.from_settings(settings)

    async def get_tierc_rules(commit: str = "") -> dict[str, Any]:
        try:
            return await read_rules_async(source, commit)
        except (TierCRulesUnavailable, TierCRulesCommitRejected) as e:
            return error_payload(e)

    get_tierc_rules.__doc__ = f"""Read the Tier-C rules (六ヶ条) and their version.

        USE THIS WHEN: you need the text of the Tier-C rules, or the rules
        that were in force at a given commit (e.g. the commit attached to a
        decision card).

        Args:
            commit: optional full 40-hex commit sha. Only commits in the
                history of the configured ref (main) are served; short shas
                and other commits are refused.

        Returns:
            {{"commit_sha", "sha256", "path", "content", "ref", "ref_sha",
              "fetch_head_mtime"}} -- commit_sha is the commit the text was
            read at, sha256 is of the file bytes (content encoded as UTF-8),
            ref_sha is what the ref pointed at for this call.
            fetch_head_mtime is when a fetch last ran in the checkout, as a
            hint only (not when the ref changed; may be null).
            On failure: {{"error_type": "TierCRulesUnavailable" |
            "TierCRulesCommitRejected", "error": <reason code>}}. No stale
            copy is ever returned.

        {CLIENT_GUIDANCE}
        """
    mcp.tool()(get_tierc_rules)
