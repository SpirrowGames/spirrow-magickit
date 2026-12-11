"""One thread's stored decision material, as five fixed fields. Read only.

thread: spirrow-magickit ``T-decision-material-readonly-tool`` (filed msg-2495
from spirrow-mindwire ``T-proposer-reads-magickit-decision-material`` rev.6
msg-11720, go msg-11721; human rulings msg-11677 / msg-11697).

Reader: the mindwire proposer and implementer, through the mindwire readonly
relay. Nothing here is shown to a person directly.

**Result** -- exactly these five keys (:data:`RESULT_KEYS`)::

    stored               bool
    head_msg_id          ^msg-[0-9]{1,12}$ or null
    rules_hash           ^[0-9a-f]{64}$ or null
    rules_catalog_ids    null, or 1-50 ids ^rule_[1-9][0-9]{0,8}$, no duplicates
    stored_rule_choices  0-50 ids, same shape, no duplicates

The head / hash / id patterns are our own narrowing: Magickit accepts more at
PUT. A stored value outside them is ``value_out_of_shape`` and is never shown.

- ``stored=false`` means only "the DB and its tables exist, but there is no
  row for this thread"; then the other fields are null and
  ``stored_rule_choices`` is ``[]`` (rev.3 D-6'').
- ``rules_catalog_ids`` null = no catalog stored under the material's hash
  (or no hash). An empty stored catalog is a violation, not ``[]``.
- ``stored_rule_choices`` comes from :func:`derive_rule_choices` -- the same
  pure function the label page uses -- over the stored catalog, so with no
  catalog it is the legacy ``rule_1``-``rule_5``. It does not say whether the
  label page applies or shows those boxes: this never reads the live thread,
  freshness or label history.

**Errors** -- ``{"error": <code>}``, one key, one of :data:`ERROR_CODES`. No
value and no exception text is returned or logged:

- ``schema_unsupported``: a table or column the read selects is missing.
- ``read_failed``: permissions, corruption, a lock, a missing DB file, any
  other read error.
- ``value_out_of_shape``: a value falls outside the patterns above.

An error never becomes ``stored=false``.

**No logical writes**: the reads go through ``DecisionMaterialStore``'s read
paths, which open the file with ``mode=rw`` (never creating it) and run
SELECT only. Pinned by
``tests/unit/test_decision_material_read.py::test_tool_makes_no_logical_writes``.
"""

from __future__ import annotations

import re
import sqlite3
from typing import Any

from magickit.core.decision_materials import DecisionMaterialStore, derive_rule_choices
from magickit.utils.logging import get_logger

logger = get_logger(__name__)

ERR_SCHEMA_UNSUPPORTED = "schema_unsupported"
ERR_READ_FAILED = "read_failed"
ERR_VALUE_OUT_OF_SHAPE = "value_out_of_shape"
ERROR_CODES: frozenset[str] = frozenset(
    {ERR_SCHEMA_UNSUPPORTED, ERR_READ_FAILED, ERR_VALUE_OUT_OF_SHAPE}
)

RESULT_KEYS: tuple[str, ...] = (
    "stored",
    "head_msg_id",
    "rules_hash",
    "rules_catalog_ids",
    "stored_rule_choices",
)

HEAD_MSG_ID_RE = re.compile(r"msg-[0-9]{1,12}")
RULES_HASH_RE = re.compile(r"[0-9a-f]{64}")
RULE_ID_RE = re.compile(r"rule_[1-9][0-9]{0,8}")
RULE_IDS_MAX = 50


class _FixedError(Exception):
    """Carries one fixed error code and nothing else."""

    def __init__(self, code: str) -> None:
        super().__init__(code)
        self.code = code


def _classify(e: BaseException) -> str:
    """A store exception → a fixed code. The message is read, never kept."""
    if isinstance(e, sqlite3.OperationalError):
        text = str(e)
        if text.startswith(("no such table", "no such column")):
            return ERR_SCHEMA_UNSUPPORTED
    return ERR_READ_FAILED


def _is_str_match(value: Any, pattern: re.Pattern[str]) -> bool:
    return isinstance(value, str) and pattern.fullmatch(value) is not None


def _valid_ids(value: Any, *, min_items: int) -> bool:
    if not isinstance(value, list):
        return False
    if not (min_items <= len(value) <= RULE_IDS_MAX):
        return False
    if not all(_is_str_match(v, RULE_ID_RE) for v in value):
        return False
    return len(set(value)) == len(value)


def check_result_schema(result: Any) -> None:
    """Raise ``_FixedError(value_out_of_shape)`` unless ``result`` is exactly the
    five-key schema. Run just before the result is returned for serialization.
    """
    if not isinstance(result, dict) or tuple(sorted(result)) != tuple(sorted(RESULT_KEYS)):
        raise _FixedError(ERR_VALUE_OUT_OF_SHAPE)
    if not isinstance(result["stored"], bool):
        raise _FixedError(ERR_VALUE_OUT_OF_SHAPE)
    head = result["head_msg_id"]
    if head is not None and not _is_str_match(head, HEAD_MSG_ID_RE):
        raise _FixedError(ERR_VALUE_OUT_OF_SHAPE)
    rules_hash = result["rules_hash"]
    if rules_hash is not None and not _is_str_match(rules_hash, RULES_HASH_RE):
        raise _FixedError(ERR_VALUE_OUT_OF_SHAPE)
    catalog_ids = result["rules_catalog_ids"]
    if catalog_ids is not None and not _valid_ids(catalog_ids, min_items=1):
        raise _FixedError(ERR_VALUE_OUT_OF_SHAPE)
    if not _valid_ids(result["stored_rule_choices"], min_items=0):
        raise _FixedError(ERR_VALUE_OUT_OF_SHAPE)
    if result["stored"] is False and (
        head is not None
        or rules_hash is not None
        or catalog_ids is not None
        or result["stored_rule_choices"]
    ):
        raise _FixedError(ERR_VALUE_OUT_OF_SHAPE)
    if result["stored"] is True and head is None:
        raise _FixedError(ERR_VALUE_OUT_OF_SHAPE)


def _catalog_ids(catalog: Any) -> list[str]:
    """A stored catalog → its ids, or ``_FixedError(value_out_of_shape)``."""
    if not isinstance(catalog, list) or not catalog:
        raise _FixedError(ERR_VALUE_OUT_OF_SHAPE)
    ids: list[str] = []
    for item in catalog:
        if not isinstance(item, dict) or not _is_str_match(item.get("id"), RULE_ID_RE):
            raise _FixedError(ERR_VALUE_OUT_OF_SHAPE)
        ids.append(item["id"])
    if len(ids) > RULE_IDS_MAX or len(set(ids)) != len(ids):
        raise _FixedError(ERR_VALUE_OUT_OF_SHAPE)
    return ids


async def _read(store: DecisionMaterialStore, project: str, thread_id: str) -> dict[str, Any]:
    try:
        if await store.schema_missing():
            raise _FixedError(ERR_SCHEMA_UNSUPPORTED)
        material = await store.get_material(project=project, thread_id=thread_id)
    except _FixedError:
        raise
    except Exception as e:  # noqa: BLE001 - every store error is a fixed code
        raise _FixedError(_classify(e)) from None

    if material is None:
        return {
            "stored": False,
            "head_msg_id": None,
            "rules_hash": None,
            "rules_catalog_ids": None,
            "stored_rule_choices": [],
        }

    head = material.get("head_msg_id")
    if not _is_str_match(head, HEAD_MSG_ID_RE):
        raise _FixedError(ERR_VALUE_OUT_OF_SHAPE)
    rules_hash = material.get("rules_hash")
    if rules_hash is not None and not _is_str_match(rules_hash, RULES_HASH_RE):
        # An empty string is outside the pattern too: it is not silently
        # read as "no hash".
        raise _FixedError(ERR_VALUE_OUT_OF_SHAPE)

    catalog: list[dict[str, str]] | None = None
    if rules_hash is not None:
        try:
            catalog = await store.get_rule_catalog(rules_hash)
        except Exception as e:  # noqa: BLE001
            raise _FixedError(_classify(e)) from None
    catalog_ids = None if catalog is None else _catalog_ids(catalog)

    choices = derive_rule_choices(catalog)
    return {
        "stored": True,
        "head_msg_id": head,
        "rules_hash": rules_hash,
        "rules_catalog_ids": catalog_ids,
        "stored_rule_choices": list(choices.ids),
    }


async def read_stored_decision_material(
    store: DecisionMaterialStore, *, project: str, thread_id: str
) -> dict[str, Any]:
    """The five-key result, or ``{"error": <code>}``. See the module docstring."""
    try:
        result = await _read(store, project, thread_id)
        check_result_schema(result)
    except _FixedError as e:
        # Log the code only: never the stored value, never the exception text.
        logger.warning("decision material read: fixed error", code=e.code)
        return {"error": e.code}
    return result


__all__ = [
    "ERROR_CODES",
    "ERR_READ_FAILED",
    "ERR_SCHEMA_UNSUPPORTED",
    "ERR_VALUE_OUT_OF_SHAPE",
    "RESULT_KEYS",
    "check_result_schema",
    "read_stored_decision_material",
]
