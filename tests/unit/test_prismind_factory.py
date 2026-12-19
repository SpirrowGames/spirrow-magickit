"""The Prismind adapter factory and PrismindCallAuth (Q-1, r1 §3-2/§3-4)."""

from __future__ import annotations

import dataclasses
from unittest.mock import patch

import pytest

from magickit.adapters import prismind_factory as pf
from magickit.adapters.prismind_factory import (
    PrismindCallAuth,
    call_auth_for_principal,
    prismind_adapter,
    request_call_auth,
)
from magickit.config import Settings

USERS = {"google:alice@example.com": "alice"}


def test_mapping_exact_match_only():
    assert call_auth_for_principal("google:alice@example.com", USERS) == PrismindCallAuth(
        principal="google:alice@example.com", principal_kind="oauth", user="alice"
    )
    for near in ["google:Alice@example.com", "google:alice@example.com ", "alice", ""]:
        assert call_auth_for_principal(near, USERS) is None
    assert call_auth_for_principal(None, USERS) is None
    assert call_auth_for_principal("google:alice@example.com", {}) is None


def test_call_auth_is_immutable():
    auth = call_auth_for_principal("google:alice@example.com", USERS)
    with pytest.raises(dataclasses.FrozenInstanceError):
        auth.user = "mallory"  # type: ignore[misc]


def test_request_call_auth_reads_only_the_verified_principal():
    s = Settings(prismind_principal_users=USERS)
    with patch(
        "magickit.mcp.tools.chatroom_relay.current_principal",
        return_value="google:alice@example.com",
    ):
        assert request_call_auth(s).user == "alice"
    with patch("magickit.mcp.tools.chatroom_relay.current_principal", return_value=None):
        assert request_call_auth(s) is None


def test_request_call_auth_without_request_context_is_none():
    assert request_call_auth(Settings(prismind_principal_users=USERS)) is None


def test_factory_default_is_tcp_with_bound_auth():
    s = Settings()
    auth = call_auth_for_principal("google:alice@example.com", USERS)
    a = prismind_adapter(s, auth)
    assert a.endpoint.kind == "tcp" and a.auth is auth
    assert a.sse_url.startswith(s.prismind_endpoint_resolved().target.rstrip("/"))


def test_factory_uds_endpoint():
    s = Settings(prismind_endpoint="uds:/run/p.sock", prismind_peer_uid=424242)
    a = prismind_adapter(s, None)
    assert a.endpoint.is_uds and a.endpoint.peer_uid == 424242
    assert a.sse_url == "http://prismind/sse"


def test_each_factory_call_builds_a_new_adapter():
    s = Settings()
    assert prismind_adapter(s, None) is not prismind_adapter(s, None)


def test_gate_adapter_carries_no_principal(monkeypatch):
    """GateRead was cut (r2 Obj-1-1): the identity gates build with auth=None."""
    from magickit.mcp.tools import chatroom

    monkeypatch.setattr(chatroom, "_settings", Settings(prismind_principal_users=USERS))
    with patch(
        "magickit.mcp.tools.chatroom_relay.current_principal",
        return_value="google:alice@example.com",
    ):
        assert chatroom._prismind_adapter().auth is None


def test_adapter_refuses_inconsistent_endpoint():
    """One endpoint authority: sse_url and endpoint must agree (gate #204 obj 5)."""
    from magickit.adapters.prismind import PrismindAdapter
    from magickit.adapters.prismind_transport import PrismindEndpoint

    ep = PrismindEndpoint(kind="tcp", target="http://a:1")
    assert PrismindAdapter("http://a:1", endpoint=ep).endpoint is ep
    assert PrismindAdapter("http://a:1/sse/", endpoint=ep).endpoint is ep
    with pytest.raises(ValueError):
        PrismindAdapter("http://b:2", endpoint=ep)
    uds = PrismindEndpoint(kind="uds", target="/run/p.sock", peer_uid=4242)
    with pytest.raises(ValueError):
        PrismindAdapter("http://a:1", endpoint=uds)


def test_factory_module_exports():
    assert pf.prismind_adapter is prismind_adapter


async def test_health_reports_unresolved_endpoint():
    """A resolution failure is reported once, not re-raised by the handler."""
    from magickit.mcp.tools.health import _check_prismind

    s = Settings(prismind_endpoint="uds:/run/p.sock")  # no peer uid
    out = await _check_prismind(s)
    assert out["status"] == "error" and out["url"] == "<unresolved>"
    assert "prismind_peer_uid" in out["error"]
