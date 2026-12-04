"""The host tools' registration and their delegation to ``hosts.probes``."""

from __future__ import annotations

from typing import Any
from unittest.mock import MagicMock

from magickit.config import Settings
from magickit.hosts import probes
from magickit.hosts.limits import RateLimiter
from magickit.mcp.tools import host as host_tools


def _capture() -> dict[str, Any]:
    registered: dict[str, Any] = {}

    def fake_tool(*args: Any, **kwargs: Any):
        def decorator(fn):
            registered[fn.__name__] = fn
            return fn

        return decorator

    mcp = MagicMock()
    mcp.tool = fake_tool
    host_tools.register_tools(mcp, Settings())
    return registered


def test_step_one_registers_exactly_two_read_only_tools():
    # Step 1 of the design: no request / approve / apply tool exists yet.
    assert set(_capture()) == {"host_task_targets", "host_probe"}


async def test_host_probe_tool_delegates_to_run_probe(monkeypatch):
    seen: dict[str, Any] = {}

    async def fake_run(host, probe, target, params, *, limiter):
        seen.update(host=host, probe=probe, target=target, params=params, limiter=limiter)
        return {"ok": True}

    monkeypatch.setattr(probes, "run_probe", fake_run)
    tools = _capture()
    assert await tools["host_probe"]("services", "unit_state", "spirrow-lexora", None) == {
        "ok": True
    }
    assert seen["host"] == "services" and isinstance(seen["limiter"], RateLimiter)


async def test_host_task_targets_tool():
    out = await _capture()["host_task_targets"]()
    assert out["ok"] and out["hosts"][0]["name"] == "services"


def test_mcp_server_registers_the_host_tools():
    # Both instances: registration is not conditional on auth. Read from the
    # source rather than imported -- importing mcp_server builds the server
    # (same approach as test_mcp_deploy_tools).
    from pathlib import Path

    src = (Path(__file__).resolve().parents[2] / "src" / "magickit" / "mcp_server.py").read_text(
        encoding="utf-8"
    )
    assert "    host.register_tools(mcp, settings)\n" in src
