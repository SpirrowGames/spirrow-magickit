"""Shared JSON-object body reading for the whole-set PUT intakes.

thread: spirrow-magickit/T-main-stops-and-stop-ledger-watch-defects (Bohr
msg-1950 / msg-1952). ``PUT /v1/stops/{host}`` and ``PUT
/v1/decisions/{project}/parked`` promise 400 for every malformed body, but a
``body: Annotated[Any, Body()]`` parameter is validated by FastAPI before the
handler runs, so a missing body, a JSON ``null`` and broken JSON came back as
FastAPI's 422 instead. Both handlers now take the ``Request`` and read the body
here.

Which bodies are read as JSON reproduces FastAPI 0.128.0
(``fastapi/routing.py``, the ``body_bytes`` branch of ``get_request_handler``):
no ``Content-Type`` header, or a main type ``application`` whose subtype is
``json`` or ends in ``+json``. Anything else (``text/plain`` and so on) was
never a JSON object to the old intake either; it is now an explicit 400.

Pinned by ``tests/unit/test_json_body_intakes.py``.
"""

from __future__ import annotations

import email.message
import json
import math
from typing import Any

from fastapi import Request
from fastapi.responses import JSONResponse

#: Largest value SQLite stores in an INTEGER column (signed 64-bit). The
#: ``stale_after_seconds`` of both intakes is bound into SQLite as-is, so a
#: larger int raised ``OverflowError`` inside the store and came back as 503.
#: The downstream readers (``is_stale``, the board's stale check, the stale
#: notice text) only compare / floor-divide it as a Python int, so the SQLite
#: bind is the only bound (Bohr msg-1952).
SQLITE_INT_MAX = 2**63 - 1


def bad_request(error_type: str, error: str, **details: Any) -> JSONResponse:
    """Return a Conclair-style error envelope as JSON (400).

    The judgement page and MCP tools both talk in ``{error_type, error,
    details}`` envelopes; mindwire's push is a callback from the loop,
    which reads envelopes in the same shape. Same schema, one renderer.
    """
    return JSONResponse(
        status_code=400,
        content={
            "error_type": error_type,
            "error": error,
            "details": details,
        },
    )


def _is_json_content_type(value: str | None) -> bool:
    if not value:
        return True
    message = email.message.Message()
    message["content-type"] = value
    if message.get_content_maintype() != "application":
        return False
    subtype = message.get_content_subtype()
    return subtype == "json" or subtype.endswith("+json")


def _reject_constant(name: str) -> Any:
    raise ValueError(f"non-finite JSON constant {name}")


def _finite_float(text: str) -> float:
    value = float(text)
    if not math.isfinite(value):
        raise ValueError("JSON number overflows to a non-finite float")
    return value


def _loads_strict(raw: bytes) -> Any:
    """``json.loads`` that refuses ``NaN`` / ``Infinity`` / ``-Infinity``.

    Two different inputs end up as non-finite floats. ``NaN`` / ``Infinity``
    / ``-Infinity`` are not JSON at all; Python's decoder accepts them as an
    extension. ``1e999`` is valid JSON number syntax, but its magnitude is
    beyond Python float's finite range, so the decoder turns it into ``inf``.
    Either way, a non-finite float echoed into a 400 envelope's ``details``
    made Starlette's ``JSONResponse`` raise, so the request came back 500
    (PR #138 gate). Both are refused here as undecodable JSON: the constants
    by ``parse_constant``, the out-of-range numbers by ``parse_float``.
    Pinned by ``tests/unit/test_json_body_intakes.py::
    test_nonfinite_numbers_are_400_and_keep_the_set``.
    """
    return json.loads(raw, parse_constant=_reject_constant, parse_float=_finite_float)


async def read_json_object(
    request: Request, *, error_type: str
) -> tuple[dict[str, Any] | None, JSONResponse | None]:
    """Read the request body as a JSON object: ``(body, None)`` or ``(None, 400)``.

    Checked in this order, each refusal a 400 envelope with ``error_type``:
    Content-Type, empty body, undecodable JSON (``ValueError`` covers
    ``JSONDecodeError``, ``UnicodeDecodeError`` and the non-finite numbers
    :func:`_loads_strict` refuses; ``RecursionError`` is nesting deeper than
    the decoder's recursion limit, pinned by
    ``tests/unit/test_json_body_intakes.py::
    test_a_malformed_body_is_400_not_422_and_keeps_the_set[deep-nesting]``),
    not an object.
    """
    content_type = request.headers.get("content-type")
    if not _is_json_content_type(content_type):
        return None, bad_request(
            error_type, "Content-Type must be application/json", content_type=content_type
        )
    raw = await request.body()
    if not raw:
        return None, bad_request(error_type, "request body is required")
    try:
        body = _loads_strict(raw)
    except (ValueError, RecursionError):
        return None, bad_request(error_type, "request body must be valid JSON")
    if not isinstance(body, dict):
        return None, bad_request(error_type, "request body must be a JSON object")
    return body, None


def is_stale_after_seconds(value: Any) -> bool:
    """``stale_after_seconds`` is a non-bool int in ``1..SQLITE_INT_MAX``."""
    return (
        not isinstance(value, bool)
        and isinstance(value, int)
        and 1 <= value <= SQLITE_INT_MAX
    )


__all__ = [
    "SQLITE_INT_MAX",
    "bad_request",
    "is_stale_after_seconds",
    "read_json_object",
]
