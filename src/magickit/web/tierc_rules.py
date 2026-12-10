"""``GET /api/tierc-rules``: the Tier-C rules (六ヶ条) and their version, over HTTP.

Design: spirrow-magickit ``T-tierc-rules-served-by-magickit`` rev.2
(msg-2476 §2). Same body as the MCP tool ``get_tierc_rules``
(:mod:`magickit.mcp.tools.tierc_rules`).

Authentication: ``get_current_user`` is required, and the path is not in
``AuthMiddleware.PUBLIC_PATHS``. Without credentials it answers 401 where
auth is enabled (tests/unit/test_tierc_rules_api.py::test_http_requires_auth).
No new port, bind or public route is added: it is served by the existing
web app only (ADR-2026-06-04-18 is cited in msg-2476 Obj-1-9 for this).

Status codes: 200 the rules; 400 malformed ``commit``; 404 ``commit`` not
in the ref's history; 503 the rules could not be read. Error bodies carry
only a reason code (never the checkout path or the configured ref).
"""

from __future__ import annotations

from typing import Annotated, Any

from fastapi import APIRouter, Depends
from fastapi.responses import JSONResponse

from magickit.auth.dependencies import get_current_user
from magickit.config import get_settings
from magickit.core.tierc_rules_source import (
    REASON_MALFORMED_COMMIT,
    TierCRulesCommitRejected,
    TierCRulesSource,
    TierCRulesUnavailable,
    error_payload,
    read_rules_async,
)

router = APIRouter(tags=["tierc-rules"])


@router.get("/api/tierc-rules")
async def get_tierc_rules(
    _user: Annotated[dict[str, Any], Depends(get_current_user)],
    commit: str = "",
) -> JSONResponse:
    """Return ``{commit_sha, sha256, path, content, ref, ref_sha, fetch_head_mtime}``."""
    source = TierCRulesSource.from_settings(get_settings())
    try:
        body = await read_rules_async(source, commit)
    except TierCRulesUnavailable as e:
        return JSONResponse(status_code=503, content=error_payload(e))
    except TierCRulesCommitRejected as e:
        status = 400 if e.reason == REASON_MALFORMED_COMMIT else 404
        return JSONResponse(status_code=status, content=error_payload(e))
    return JSONResponse(status_code=200, content=body)
