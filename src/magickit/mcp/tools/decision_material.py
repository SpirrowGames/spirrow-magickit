"""``decision_material_facts``: one thread's stored decision material, fixed fields.

Design: spirrow-magickit ``T-decision-material-readonly-tool`` (filed at
msg-2495), from spirrow-mindwire ``T-proposer-reads-magickit-decision-material``
rev.6 (msg-11720, go msg-11721) with rev.3 D-2'' / D-6'' (msg-11693), rev.5
D-3⁗ / D-6⁗ (msg-11717) and the human's ruling msg-11697.

**What it returns** -- exactly five keys, checked just before returning
(:func:`check_facts_shape`):

- ``stored``: a row exists for ``(project, thread_id)``.
- ``head_msg_id`` / ``rules_hash``: the stored values, or ``None``.
- ``rules_catalog_ids``: the ids of the catalog stored under ``rules_hash``,
  or ``None`` when there is none.
- ``stored_rule_choices``: the rule boxes derived from the stored material
  alone, by the same pure function the label page uses
  (:func:`magickit.core.rule_choices.derive_rule_choices`). ``[]`` when
  nothing is stored (rev.3 D-6''). It does NOT say whether the label page
  applies to the thread or shows those boxes: the tool never reads the live
  thread, freshness or label history.

**Errors** -- ``{"error": <code>}`` with one of three codes and nothing else
(no value, no exception text, :data:`ERROR_CODES`). An error is never
reported as ``stored=false``.

**No logical writes** (msg-11697 point 1): the tool reads through the
store's SELECT-only path (``get_material`` / ``get_rule_catalog``) on the
store built at registration, whose schema the process creates at startup
(``mcp_server.main``). Pinned by ``tests/unit/test_decision_material_facts.py::
test_no_logical_writes_for_every_case``.
"""

from __future__ import annotations

import re
import sqlite3
from typing import Any

from fastmcp import FastMCP

from magickit.config import Settings
from magickit.core.decision_materials import DecisionMaterialStore
from magickit.core.rule_choices import derive_rule_choices
from magickit.utils.logging import get_logger

logger = get_logger(__name__)

SCHEMA_UNSUPPORTED = "schema_unsupported"
READ_FAILED = "read_failed"
VALUE_OUT_OF_SHAPE = "value_out_of_shape"
#: The whole set of error codes. Nothing else is ever returned as an error.
ERROR_CODES = frozenset({SCHEMA_UNSUPPORTED, READ_FAILED, VALUE_OUT_OF_SHAPE})

#: The exact key set of a success result.
FACT_KEYS = frozenset(
    {"stored", "head_msg_id", "rules_hash", "rules_catalog_ids", "stored_rule_choices"}
)

#: Deliberate narrowings on our side (rev.3 D-2'', rev.4 Obj-3-3). Magickit
#: accepts more at PUT; a stored value outside them is ``value_out_of_shape``.
HEAD_RE = re.compile(r"msg-[0-9]{1,12}")
HASH_RE = re.compile(r"[0-9a-f]{64}")
RULE_ID_RE = re.compile(r"rule_[1-9][0-9]{0,8}")
MAX_RULE_IDS = 50

#: SQLite's own words for a missing table / column (rev.5 D-6⁗). Matched
#: only to pick the code; the text itself is never returned or logged.
_SCHEMA_MARKERS = ("no such table", "no such column")


class FactsError(Exception):
    """A fixed-code failure. ``str()`` is the code and nothing else."""

    def __init__(self, code: str) -> None:
        assert code in ERROR_CODES
        super().__init__(code)
        self.code = code


def classify_read_error(exc: BaseException) -> str:
    """A read exception → ``schema_unsupported`` or ``read_failed``."""
    if isinstance(exc, sqlite3.OperationalError) and any(
        m in str(exc).lower() for m in _SCHEMA_MARKERS
    ):
        return SCHEMA_UNSUPPORTED
    return READ_FAILED


def _check_ids(value: Any, *, min_items: int) -> None:
    if not isinstance(value, list) or not (min_items <= len(value) <= MAX_RULE_IDS):
        raise FactsError(VALUE_OUT_OF_SHAPE)
    if any(not isinstance(v, str) or not RULE_ID_RE.fullmatch(v) for v in value):
        raise FactsError(VALUE_OUT_OF_SHAPE)
    if len(set(value)) != len(value):
        raise FactsError(VALUE_OUT_OF_SHAPE)


def check_facts_shape(result: dict[str, Any]) -> dict[str, Any]:
    """Raise ``FactsError(value_out_of_shape)`` unless ``result`` is exactly D-2''."""
    if not isinstance(result, dict) or set(result) != FACT_KEYS:
        raise FactsError(VALUE_OUT_OF_SHAPE)
    if not isinstance(result["stored"], bool):
        raise FactsError(VALUE_OUT_OF_SHAPE)
    head = result["head_msg_id"]
    if head is not None and not (isinstance(head, str) and HEAD_RE.fullmatch(head)):
        raise FactsError(VALUE_OUT_OF_SHAPE)
    rules_hash = result["rules_hash"]
    if rules_hash is not None and not (
        isinstance(rules_hash, str) and HASH_RE.fullmatch(rules_hash)
    ):
        raise FactsError(VALUE_OUT_OF_SHAPE)
    if result["rules_catalog_ids"] is not None:
        _check_ids(result["rules_catalog_ids"], min_items=1)
    _check_ids(result["stored_rule_choices"], min_items=0)
    return result


async def read_facts(store: DecisionMaterialStore, project: str, thread_id: str) -> dict[str, Any]:
    """The five facts, or ``FactsError``. One SELECT on the material, then the
    catalog by its hash (catalogs are never overwritten, rev.3 D-6'')."""
    try:
        material = await store.get_material(project=project, thread_id=thread_id)
    except Exception as e:  # noqa: BLE001 - every read failure has a fixed code
        raise FactsError(classify_read_error(e)) from None
    if material is None:
        result: dict[str, Any] = {
            "stored": False,
            "head_msg_id": None,
            "rules_hash": None,
            "rules_catalog_ids": None,
            "stored_rule_choices": [],
        }
        return check_facts_shape(result)

    rules_hash = material.get("rules_hash")
    # Every non-NULL stored hash is checked before the lookup, so an empty
    # string or a BLOB is value_out_of_shape, never a legacy success
    # (tests/unit/test_decision_material_facts.py::test_h_empty_or_blob_hash_is_out_of_shape_not_legacy).
    if rules_hash is not None and not (
        isinstance(rules_hash, str) and HASH_RE.fullmatch(rules_hash)
    ):
        raise FactsError(VALUE_OUT_OF_SHAPE)
    catalog: list[dict[str, Any]] | None = None
    if rules_hash is not None:
        try:
            catalog = await store.get_rule_catalog(rules_hash)
        except Exception as e:  # noqa: BLE001
            raise FactsError(classify_read_error(e)) from None
    if catalog is not None and not (
        isinstance(catalog, list) and all(isinstance(r, dict) and "id" in r for r in catalog)
    ):
        raise FactsError(VALUE_OUT_OF_SHAPE)
    choices = derive_rule_choices(catalog)
    result = {
        "stored": True,
        "head_msg_id": material.get("head_msg_id"),
        "rules_hash": rules_hash,
        "rules_catalog_ids": None if catalog is None else [r["id"] for r in catalog],
        "stored_rule_choices": list(choices.ids),
    }
    return check_facts_shape(result)


#: The store built at registration. ``mcp_server.main`` calls
#: :func:`ensure_schema` on it once before serving.
_store: DecisionMaterialStore | None = None


def ensure_schema() -> None:
    """Startup hook: create the schema of the store this tool reads."""
    if _store is not None:
        _store.ensure_schema()


def register_tools(mcp: FastMCP, settings: Settings) -> None:
    """Register ``decision_material_facts``. Read-only, so on both instances."""
    global _store
    _store = DecisionMaterialStore(db_path=settings.db_path)
    store = _store

    async def decision_material_facts(project: str, thread_id: str) -> dict[str, Any]:
        """Read one thread's stored decision material as five fixed fields.

        USE THIS WHEN: you need the stored ``rules_hash`` of a thread's
        decision material and the rule boxes derived from it (e.g. a
        post-merge check), without opening the label page.

        Returns exactly:
            {"stored": bool,
             "head_msg_id": "msg-<1-12 digits>" | null,
             "rules_hash": "<64 lowercase hex>" | null,
             "rules_catalog_ids": null | ["rule_<n>", ...]  (1-50, no duplicates),
             "stored_rule_choices": ["rule_<n>", ...]  (0-50, no duplicates)}

        rules_catalog_ids is null when no catalog is stored under the hash.
        stored_rule_choices is derived from the stored material only: the
        catalog's ids, or the legacy rule_1-rule_5 when the material is
        stored without a matching catalog, or [] when nothing is stored. It
        does not say whether the label page applies to the thread or shows
        those boxes; this tool never reads the live thread, freshness or
        label history.

        On failure: {"error": "schema_unsupported" | "read_failed" |
        "value_out_of_shape"} and nothing else. stored=false only ever means
        "the database and tables exist but there is no row for this thread".
        """
        try:
            return await read_facts(store, project, thread_id)
        except FactsError as e:
            # The code only: no value, no exception text (rev.5 D-6⁗).
            logger.warning("decision_material_facts failed", code=e.code)
            return {"error": e.code}

    mcp.tool()(decision_material_facts)


__all__ = [
    "ERROR_CODES",
    "FACT_KEYS",
    "FactsError",
    "check_facts_shape",
    "classify_read_error",
    "ensure_schema",
    "read_facts",
    "register_tools",
]
