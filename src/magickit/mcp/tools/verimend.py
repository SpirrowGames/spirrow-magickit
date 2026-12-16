"""verimend の status API を MCP から読む: ``get_reconciliation_status`` と health の確認。

spirrow-magickit/T-verimend-m4-b-service-health (親: spirrow-verimend/
T-verimend-m4-nightly-operation msg-428 の「改訂後の (b)」)。

- **URL は 1 本**: ``settings.board_verimend_url`` / ``board_verimend_timeout``。
  board (``magickit.web.board_verimend``) と同じ値を使う。2 本目を置くと board と
  health が別々の verimend を見る状態がありうる。
- **``get_reconciliation_status``**: ``GET {url}/runs/latest`` を 1 回読み、本文を
  項目を選ばずそのまま ``run`` に入れる。形の持ち主は verimend (``verimend.ops.status``)。
  Magickit が項目を選ぶと、verimend が項目を足した日に黙って落ちる。失敗は例外に
  せず ``error`` で返す (``not_configured`` / ``malformed`` / ``http_status`` /
  ``unreachable``)。404 を「run が 0 件」とは読まない (msg-548 の DECIDED: DB が
  無い場合と区別できない)。例外の文字列は応答に入れず log にだけ出す。
- **登録先**: 認証が要る instance だけ (``mcp_server.py`` の ``if not auth_disabled():``)。
  tailnet / loop instance にこの tool は無い
  (tests/unit/test_verimend_tools.py::test_tool_exists_only_on_the_authenticated_instance)。
"""

from __future__ import annotations

import asyncio
from typing import Any

import httpx
from fastmcp import FastMCP

from magickit.config import Settings
from magickit.utils.logging import get_logger

logger = get_logger(__name__)

TOOL_NAME = "get_reconciliation_status"

#: テストが httpx.MockTransport を差し込む口。本番は None (実際のネットワーク)。
_transport: httpx.AsyncBaseTransport | None = None


def _base_url(settings: Settings) -> str:
    return (settings.board_verimend_url or "").strip().rstrip("/")


async def check_health(settings: Settings) -> dict[str, Any]:
    """``GET {url}/health`` → service_health の 1 項目。

    200 → ``healthy``、200 以外 → ``unhealthy``、例外 → ``error``。本文の形には
    依存しない。URL が空なら ``disabled`` (比率の外。github_mcp と同じ扱い)。
    """
    url = _base_url(settings)
    if not url:
        return {"status": "disabled", "reason": "board.verimend_url is empty"}
    loop = asyncio.get_event_loop()
    start = loop.time()
    try:
        async with httpx.AsyncClient(
            base_url=url, timeout=settings.board_verimend_timeout, transport=_transport
        ) as client:
            response = await client.get("/health")
        elapsed = loop.time() - start
        out: dict[str, Any] = {
            "status": "healthy" if response.status_code == 200 else "unhealthy",
            "response_time_ms": round(elapsed * 1000, 2),
            "url": url,
        }
        if response.status_code != 200:
            out["error"] = f"HTTP {response.status_code}"
        return out
    except Exception as e:  # noqa: BLE001 - health は落ちずに報告する
        elapsed = loop.time() - start
        return {
            "status": "error",
            "response_time_ms": round(elapsed * 1000, 2),
            "url": url,
            "error": str(e),
        }


async def read_latest_run(settings: Settings) -> dict[str, Any]:
    """``GET {url}/runs/latest`` を 1 回読む。例外は外に出さない。"""
    url = _base_url(settings)
    if not url:
        return {"error": "not_configured"}
    try:
        async with httpx.AsyncClient(
            base_url=url, timeout=settings.board_verimend_timeout, transport=_transport
        ) as client:
            response = await client.get("/runs/latest")
    except Exception as e:  # noqa: BLE001 - 届かないことは応答で返す
        logger.warning("verimend: /runs/latest unreachable", url=url, error=str(e))
        return {"error": "unreachable", "url": url}
    if response.status_code != 200:
        return {"error": "http_status", "status_code": response.status_code, "url": url}
    # 成功は「本文が JSON の object として読めた」ときだけ。空・HTML・途中で切れた
    # JSON・object 以外は malformed。decode もこの try の内側で行う。
    try:
        body = response.json()
    except Exception as e:  # noqa: BLE001
        logger.warning("verimend: /runs/latest body is not JSON", url=url, error=str(e))
        return {"error": "malformed", "url": url}
    if not isinstance(body, dict):
        return {"error": "malformed", "url": url}
    return {"url": url, "run": body}


def register_tools(mcp: FastMCP, settings: Settings) -> None:
    """``get_reconciliation_status`` を登録する。呼ぶのは認証が要る instance だけ。"""

    @mcp.tool(name=TOOL_NAME)
    async def get_reconciliation_status() -> dict[str, Any]:
        """Read verimend's latest reconciliation run (``GET /runs/latest``). Read-only.

        USE THIS WHEN: you need the state of the last verimend run -- its
        status, liveness, whether it was abandoned, start / finish times,
        the stats summary and the escalation record.

        Returns:
            ``{"url": ..., "run": {...}}`` with verimend's body unchanged
            (verimend owns its shape), or one of:
            - ``{"error": "not_configured"}``: board.verimend_url is empty.
            - ``{"error": "malformed", "url": ...}``: 200 but the body is not
              a JSON object.
            - ``{"error": "http_status", "status_code": n, "url": ...}``:
              any other status. 404 is NOT "no runs": it cannot be told
              apart from a missing database.
            - ``{"error": "unreachable", "url": ...}``: connection failed or
              timed out.
        """
        return await read_latest_run(settings)


__all__ = ["TOOL_NAME", "check_health", "read_latest_run", "register_tools"]
