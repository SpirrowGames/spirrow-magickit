"""Shared test setup: a listed principal for in-memory OAuth-instance tests.

T-oauth-principal-allowlist. FastMCP's in-memory ``Client`` carries no access
token, so an OAuth-instance server built in a test has no verified principal
and ``PrincipalAllowlistMiddleware`` refuses every request. Tests that only
need the OAuth instance to answer (tool registration, entry values) call
``allow_in_memory_principal`` to write a real allowlist file listing
``principal`` and to stand that principal in for the entry check.

Tests that exercise how the principal is derived from a real token use the
production provider instead (test_principal_allowlist_integration.py) and must
not use this helper.
"""

from __future__ import annotations

from pathlib import Path

import pytest


def allow_in_memory_principal(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, principal: str
) -> Path:
    """List ``principal`` in a fresh allowlist file and make it the request's
    principal. Returns the file's path."""
    from magickit.mcp import principal_allowlist

    allowlist = Path(tmp_path) / "oauth-principals"
    allowlist.write_text(principal + "\n", encoding="utf-8")
    monkeypatch.setenv("MAGICKIT_OAUTH_PRINCIPALS_FILE", str(allowlist))
    monkeypatch.setattr(principal_allowlist, "current_principal", lambda: principal)
    return allowlist
