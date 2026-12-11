"""``get_stored_decision_material``: one thread's stored decision material, read only.

thread: spirrow-magickit ``T-decision-material-readonly-tool``. The contract
(five fixed keys, three fixed error codes) lives in
:mod:`magickit.core.decision_material_read`.

The store is created and its schema ensured once, here, when the MCP server
is built (this process has no async startup hook); the tool then only reads
through it. Registered on both instances: a call makes no logical write
(``tests/unit/test_decision_material_read.py::test_registered_tool_returns_the_contract``,
``::test_tool_makes_no_logical_writes``).
"""

from __future__ import annotations

from typing import Any

from fastmcp import FastMCP

from magickit.config import Settings
from magickit.core.decision_material_read import read_stored_decision_material
from magickit.core.decision_materials import DecisionMaterialStore
from magickit.utils.logging import get_logger

logger = get_logger(__name__)


def register_tools(mcp: FastMCP, settings: Settings) -> DecisionMaterialStore:
    """Ensure the schema once and register ``get_stored_decision_material``.

    Returns the store the tool reads through (for tests).
    """
    store = DecisionMaterialStore(db_path=settings.db_path)
    store.ensure_schema()

    @mcp.tool()
    async def get_stored_decision_material(project: str, thread_id: str) -> dict[str, Any]:
        """Read the decision material Magickit has stored for one thread.

        USE THIS WHEN: you need the stored `rules_hash` of a thread's decision
        material and the rule choices derived from it (e.g. the post-merge
        check), without opening the label page.

        Reads stored data only: it never reads the live thread, freshness or
        label history, and it writes nothing.

        Args:
            project: the chatroom project.
            thread_id: the thread.

        Returns:
            Exactly {"stored", "head_msg_id", "rules_hash",
            "rules_catalog_ids", "stored_rule_choices"}:
            - stored: false only when the tables exist but this thread has
              no row (then the rest are null and stored_rule_choices is []).
            - head_msg_id: "msg-<1-12 digits>" or null.
            - rules_hash: 64 lowercase hex or null.
            - rules_catalog_ids: null (no catalog under the hash) or 1-50
              distinct "rule_<n>" ids, in catalog order.
            - stored_rule_choices: 0-50 distinct "rule_<n>" ids derived from
              the stored material (legacy rule_1..rule_5 when no catalog). It
              does not say whether the label page applies.
            On failure: {"error": "schema_unsupported" | "read_failed" |
            "value_out_of_shape"} and nothing else.
        """
        return await read_stored_decision_material(
            store, project=project, thread_id=thread_id
        )

    logger.info("Decision material read tool registered")
    return store
