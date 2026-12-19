"""Health monitoring tools for Magickit MCP server.

Provides unified health status for all Spirrow Platform services.
"""

from __future__ import annotations

import asyncio
from datetime import datetime
from typing import Any

from fastmcp import FastMCP

from magickit.adapters.chatroom import ChatroomAdapter
from magickit.adapters.cognilens import CognilensAdapter
from magickit.adapters.prismind_factory import prismind_adapter
from magickit.adapters.lexora import LexoraAdapter
from magickit.config import Settings
from magickit.mcp.github_dispatch import upstream_health as _github_upstream_health
from magickit.mcp.pr_gate_ledger import ledger_proof_status
from magickit.mcp.tools import codepyxis as _codepyxis
from magickit.mcp.tools import verimend as _verimend
from magickit.utils.logging import get_logger

logger = get_logger(__name__)

# Module-level settings reference
_settings: Settings | None = None


def register_tools(mcp: FastMCP, settings: Settings) -> None:
    """Register health tools with the MCP server.

    Args:
        mcp: FastMCP server instance.
        settings: Application settings.
    """
    global _settings
    _settings = settings

    @mcp.tool()
    async def service_health() -> dict[str, Any]:
        """Check health status of all Spirrow Platform services in a single call.

        USE THIS WHEN: you need to verify service availability before operations,
        diagnose connectivity issues, or get a quick overview of system status.

        DO NOT USE WHEN:
        - You only need to check one specific service → just call that service directly
        - You're in the middle of an operation that already confirmed connectivity

        Returns:
            Health status for each service including:
            - status: "healthy", "degraded", or "unhealthy"
            - services: Individual service statuses with response times
            - timestamp: When the check was performed
        """
        if _settings is None:
            raise RuntimeError("Settings not initialized")

        results: dict[str, Any] = {
            "timestamp": datetime.utcnow().isoformat(),
            "services": {},
            "status": "healthy",
        }

        # Check all services concurrently
        checks = await asyncio.gather(
            _check_cognilens(_settings),
            _check_prismind(_settings),
            _check_lexora(_settings),
            _check_conclair(_settings),
            _check_github_mcp(),
            _check_verimend(_settings),
            _check_codepyxis(_settings),
            return_exceptions=True,
        )

        service_names = [
            "cognilens",
            "prismind",
            "lexora",
            "conclair",
            "github_mcp",
            "verimend",
            "codepyxis",
        ]
        healthy_count = 0
        active_count = 0  # services that count toward overall status

        for name, result in zip(service_names, checks):
            if isinstance(result, Exception):
                results["services"][name] = {
                    "status": "error",
                    "error": str(result),
                }
                active_count += 1
            else:
                results["services"][name] = result
                # "disabled" services (e.g. github_mcp without a PAT) are
                # reported but excluded from the health ratio.
                if result.get("status") == "disabled":
                    continue
                active_count += 1
                if result.get("status") == "healthy":
                    healthy_count += 1

        # Configuration report for the PR-gate ledger proof credential
        # (T-pr-review-threads-outlive-their-prs msg-8630). Not a liveness
        # probe, so it never counts toward the health ratio.
        results["services"]["ledger_proof"] = ledger_proof_status()

        # Determine overall status (over active, non-disabled services)
        if active_count == 0 or healthy_count == active_count:
            results["status"] = "healthy"
        elif healthy_count > 0:
            results["status"] = "degraded"
        else:
            results["status"] = "unhealthy"

        logger.info(
            "Health check completed",
            status=results["status"],
            healthy_count=healthy_count,
        )

        return results


async def _check_cognilens(settings: Settings) -> dict[str, Any]:
    """Check Cognilens service health."""
    start = asyncio.get_event_loop().time()
    try:
        adapter = CognilensAdapter(
            sse_url=settings.cognilens_url,
            timeout=settings.cognilens_timeout,
        )
        healthy = await adapter.health_check()
        elapsed = asyncio.get_event_loop().time() - start

        if healthy:
            tools = await adapter.list_tools()
            return {
                "status": "healthy",
                "response_time_ms": round(elapsed * 1000, 2),
                "url": settings.cognilens_url,
                "available_tools": tools,
            }
        else:
            return {
                "status": "unhealthy",
                "response_time_ms": round(elapsed * 1000, 2),
                "url": settings.cognilens_url,
                "error": "Health check returned false",
            }
    except Exception as e:
        elapsed = asyncio.get_event_loop().time() - start
        return {
            "status": "error",
            "response_time_ms": round(elapsed * 1000, 2),
            "url": settings.cognilens_url,
            "error": str(e),
        }


async def _check_prismind(settings: Settings) -> dict[str, Any]:
    """Check Prismind service health."""
    start = asyncio.get_event_loop().time()
    # Reported from the adapter the probe uses; if building it fails, the
    # error below reports that failure instead of raising it a second time
    # from the handler (pinned by
    # tests/unit/test_prismind_factory.py::test_health_reports_unresolved_endpoint).
    url = "<unresolved>"
    try:
        adapter = prismind_adapter(settings, None)
        url = adapter.endpoint.display
        healthy = await adapter.health_check()
        elapsed = asyncio.get_event_loop().time() - start

        if healthy:
            tools = await adapter.list_tools()
            return {
                "status": "healthy",
                "response_time_ms": round(elapsed * 1000, 2),
                "url": url,
                "available_tools": tools,
            }
        else:
            return {
                "status": "unhealthy",
                "response_time_ms": round(elapsed * 1000, 2),
                "url": url,
                "error": "Health check returned false",
            }
    except Exception as e:
        elapsed = asyncio.get_event_loop().time() - start
        return {
            "status": "error",
            "response_time_ms": round(elapsed * 1000, 2),
            "url": url,
            "error": str(e),
        }


async def _check_lexora(settings: Settings) -> dict[str, Any]:
    """Check Lexora service health."""
    start = asyncio.get_event_loop().time()
    try:
        adapter = LexoraAdapter(
            base_url=settings.lexora_url,
            timeout=settings.lexora_timeout,
        )
        healthy = await adapter.health_check()
        elapsed = asyncio.get_event_loop().time() - start

        return {
            "status": "healthy" if healthy else "unhealthy",
            "response_time_ms": round(elapsed * 1000, 2),
            "url": settings.lexora_url,
        }
    except Exception as e:
        elapsed = asyncio.get_event_loop().time() - start
        return {
            "status": "error",
            "response_time_ms": round(elapsed * 1000, 2),
            "url": settings.lexora_url,
            "error": str(e),
        }


async def _check_conclair(settings: Settings) -> dict[str, Any]:
    """Check Conclair (chatroom backend) service health."""
    start = asyncio.get_event_loop().time()
    try:
        adapter = ChatroomAdapter(
            base_url=settings.conclair_url,
            timeout=settings.conclair_timeout,
        )
        healthy = await adapter.health_check()
        elapsed = asyncio.get_event_loop().time() - start
        await adapter.close()
        return {
            "status": "healthy" if healthy else "unhealthy",
            "response_time_ms": round(elapsed * 1000, 2),
            "url": settings.conclair_url,
        }
    except Exception as e:
        elapsed = asyncio.get_event_loop().time() - start
        return {
            "status": "error",
            "response_time_ms": round(elapsed * 1000, 2),
            "url": settings.conclair_url,
            "error": str(e),
        }


async def _check_verimend(settings: Settings) -> dict[str, Any]:
    """Check the verimend status API (``GET {board.verimend_url}/health``).

    Counts toward the health ratio: the API is an always-on unit
    (spirrow-verimend msg-428). ``disabled`` (and so outside the ratio) only
    when ``board.verimend_url`` is empty.
    """
    return await _verimend.check_health(settings)


async def _check_codepyxis(settings: Settings) -> dict[str, Any]:
    """Check CodePyxis (``GET /health`` on its Unix socket).

    Counts toward the health ratio: an always-on system unit
    (spirrow-codepyxis T-codepyxis-v1 stage 3). ``disabled`` (outside the
    ratio) only when ``codepyxis.socket`` is empty.
    """
    return await _codepyxis.check_health(settings)


async def _check_github_mcp() -> dict[str, Any]:
    """Check the github-mcp container (proxied by the github dispatcher).

    Returns ``disabled`` when GITHUB_MCP_PAT is unset (no-auth instance),
    so it is reported but excluded from the overall health ratio.
    """
    return await _github_upstream_health()
