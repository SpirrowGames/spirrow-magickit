"""Refuse an inbound request whose ``_meta`` uses Prismind's reserved keys.

T-magickit-asserts-prismind-principal r1 §3-6. ``prismind/*`` in ``_meta``
is the namespace Magickit itself uses towards Prismind (the principal and
the request id). A caller that sends one to Magickit is refused with an
error it can see, rather than having it silently dropped, so the injection
test can observe the refusal. The Prismind adapter never copies an inbound
``_meta``: it builds a new one for every call
(``adapters/prismind.py`` ``PrismindAdapter.call_tool``). This middleware is
the second, observable line.

Pinned through a real FastMCP server by
tests/unit/test_prismind_principal.py::test_inbound_reserved_meta_refused
and ::test_inbound_other_meta_allowed.
"""

from __future__ import annotations

from typing import Any

from fastmcp.exceptions import ToolError
from fastmcp.server.middleware import Middleware, MiddlewareContext

from magickit.adapters.prismind import RESERVED_PREFIX
from magickit.utils.logging import get_logger

logger = get_logger(__name__)


def reserved_meta_keys(meta: Any) -> list[str]:
    """The ``prismind/*`` keys in an inbound ``_meta`` (a model or a dict)."""
    if meta is None:
        return []
    if isinstance(meta, dict):
        keys = meta.keys()
    else:
        dumped = meta.model_dump(by_alias=True) if hasattr(meta, "model_dump") else {}
        extra = getattr(meta, "model_extra", None) or {}
        keys = {*dumped.keys(), *extra.keys()}
    return sorted(k for k in keys if isinstance(k, str) and k.startswith(RESERVED_PREFIX))


class PrismindReservedMetaMiddleware(Middleware):
    """Refuses every request (tool call, list, read, ...) carrying ``prismind/*`` ``_meta``."""

    async def on_request(self, context: MiddlewareContext, call_next):  # type: ignore[override]
        ctx = context.fastmcp_context
        request_context = None
        if ctx is not None:
            try:
                request_context = ctx.request_context
            except Exception:  # no MCP session yet
                request_context = None
        meta = getattr(request_context, "meta", None) if request_context else None
        keys = reserved_meta_keys(meta)
        if keys:
            logger.warning(
                "inbound reserved _meta refused", method=context.method, keys=keys
            )
            raise ToolError(
                "reserved_meta: _meta keys under 'prismind/' are reserved "
                f"and may not be sent to Magickit ({', '.join(keys)})"
            )
        return await call_next(context)
