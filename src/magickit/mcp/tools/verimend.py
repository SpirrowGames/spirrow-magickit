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
import math
from typing import Any
from urllib.parse import urlsplit, urlunsplit

import httpx
from fastmcp import FastMCP

from magickit.config import Settings
from magickit.utils.logging import get_logger

logger = get_logger(__name__)

TOOL_NAME = "get_reconciliation_status"

#: テストが httpx.MockTransport を差し込む口。本番は None (実際のネットワーク)。
_transport: httpx.AsyncBaseTransport | None = None


def _base_url(settings: Settings) -> str:
    # 末尾の "/" はここで落とさない。query の中の "/" まで削ってしまうため。
    # path の末尾の "/" は _endpoint_url / _display_url が path だけを見て落とす。
    return (settings.board_verimend_url or "").strip()


def _endpoint_url(base: str, endpoint: str) -> str:
    """設定の URL の path にだけ ``endpoint`` を足した、実際に読む URL。

    httpx の ``base_url`` に相対 URL を渡すと、設定値に query があるとき endpoint が
    query の後ろに付き、path が変わらない (PR #184 gate round 3 Obj-1)。そのため
    path と query を分けて組み立てる。query はそのまま残し、fragment は送らない。
    userinfo も netloc に残すので、httpx がそれを Basic auth として送る。
    tests/unit/test_verimend_tools.py::test_requests_go_to_endpoint_path_and_keep_query_and_auth
    """
    parts = urlsplit(base)
    path = parts.path.rstrip("/") + endpoint
    return urlunsplit((parts.scheme, parts.netloc, path, parts.query, ""))


def _display_url(url: str) -> str:
    """応答に載せる URL。userinfo・query・fragment を落とし scheme・host・port・path だけ残す。

    ``service_health`` は認証の無い instance にも出るので、設定値に credential が
    埋まっていても応答には出さない (PR #184 gate round 1 Obj-1)。
    tests/unit/test_verimend_tools.py::test_reported_url_drops_userinfo_query_and_fragment

    scheme が http / https でない、または host が空のとき (``https:/user:pw@host`` の
    ように authority が無く credential が path に入る形など) は組み立て直さず
    ``"<unparseable>"`` を返す (PR #184 gate round 2 Obj-1)。
    tests/unit/test_verimend_tools.py::test_malformed_url_is_reported_as_unparseable
    """
    try:
        parts = urlsplit(url)
        if parts.scheme.lower() not in ("http", "https"):
            return "<unparseable>"
        host = parts.hostname or ""
        if not host:
            return "<unparseable>"
        if ":" in host:  # IPv6 literal
            host = f"[{host}]"
        netloc = f"{host}:{parts.port}" if parts.port is not None else host
    except ValueError:
        return "<unparseable>"
    return urlunsplit((parts.scheme, netloc, parts.path.rstrip("/"), "", ""))


def _error_category(e: Exception) -> str:
    """例外を固定の分類名にする。例外の文字列は応答に入れず log にだけ出す。"""
    if isinstance(e, httpx.TimeoutException):
        return "timeout"
    if isinstance(e, httpx.ConnectError):
        return "connect_error"
    if isinstance(e, httpx.HTTPError):
        return "http_error"
    return "unexpected_error"


def _reject_constant(name: str) -> Any:
    """``NaN`` / ``Infinity`` / ``-Infinity`` は標準の JSON ではないので受け取らない。"""
    raise ValueError(f"non-standard JSON constant: {name}")


def _finite_float(literal: str) -> float:
    """JSON の数値で float にすると有限でなくなるもの (``1e400`` など) は受け取らない。

    標準の JSON の数としてそのまま転送できないため (PR #184 gate round 2 Obj-2)。
    整数は Python の int のまま任意精度で読むので、ここを通らない。
    tests/unit/test_verimend_tools.py::test_status_200_that_is_not_a_json_object_is_malformed
    """
    value = float(literal)
    if not math.isfinite(value):
        raise ValueError(f"JSON number is not representable as a finite float: {literal}")
    return value


async def check_health(settings: Settings) -> dict[str, Any]:
    """``GET {url}/health`` → service_health の 1 項目。

    200 → ``healthy``、200 以外 → ``unhealthy``、例外 → ``error``。本文の形には
    依存しない。URL が空なら ``disabled`` (比率の外。github_mcp と同じ扱い)。
    """
    base = _base_url(settings)
    if not base:
        return {"status": "disabled", "reason": "board.verimend_url is empty"}
    url = _display_url(base)
    loop = asyncio.get_event_loop()
    start = loop.time()
    try:
        async with httpx.AsyncClient(
            timeout=settings.board_verimend_timeout, transport=_transport
        ) as client:
            response = await client.get(_endpoint_url(base, "/health"))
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
        logger.warning("verimend: /health failed", url=url, error=str(e))
        return {
            "status": "error",
            "response_time_ms": round(elapsed * 1000, 2),
            "url": url,
            "error": _error_category(e),
        }


async def read_latest_run(settings: Settings) -> dict[str, Any]:
    """``GET {url}/runs/latest`` を 1 回読む。例外は外に出さない。"""
    base = _base_url(settings)
    if not base:
        return {"error": "not_configured"}
    url = _display_url(base)
    try:
        async with httpx.AsyncClient(
            timeout=settings.board_verimend_timeout, transport=_transport
        ) as client:
            response = await client.get(_endpoint_url(base, "/runs/latest"))
    except Exception as e:  # noqa: BLE001 - 届かないことは応答で返す
        logger.warning("verimend: /runs/latest unreachable", url=url, error=str(e))
        return {"error": "unreachable", "url": url}
    if response.status_code != 200:
        return {"error": "http_status", "status_code": response.status_code, "url": url}
    # 成功は「本文が JSON の object として読めた」ときだけ。空・HTML・途中で切れた
    # JSON・object 以外は malformed。decode もこの try の内側で行う。NaN / Infinity /
    # -Infinity は標準の JSON ではなく MCP の応答にもそのまま載らないので、これも
    # malformed (PR #184 gate round 1 Obj-2)。float にすると有限でなくなる数
    # (``1e400`` / ``-1e400``) も同じ理由で malformed (round 2 Obj-2)。
    # tests/unit/test_verimend_tools.py::test_status_200_that_is_not_a_json_object_is_malformed
    try:
        body = response.json(parse_constant=_reject_constant, parse_float=_finite_float)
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
              a standard JSON object (NaN / Infinity, and numbers that
              overflow a finite float such as 1e400, count as not standard).
            - ``{"error": "http_status", "status_code": n, "url": ...}``:
              any other status. 404 is NOT "no runs": it cannot be told
              apart from a missing database.
            - ``{"error": "unreachable", "url": ...}``: connection failed or
              timed out.
        """
        return await read_latest_run(settings)


__all__ = ["TOOL_NAME", "check_health", "read_latest_run", "register_tools"]
