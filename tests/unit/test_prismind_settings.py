"""Prismind endpoint settings: legacy config, YAML keys, startup checks (Q-1)."""

from __future__ import annotations

import pytest

from magickit.adapters.prismind_transport import PrismindConfigError
from magickit.config import Settings


def test_default_settings_resolve_to_tcp_url():
    ep = Settings().prismind_endpoint_resolved()
    assert ep.kind == "tcp" and ep.target == Settings().prismind_url


def test_existing_yaml_with_url_only_keeps_tcp(tmp_path):
    cfg = tmp_path / "c.yaml"
    cfg.write_text(
        "services:\n  prismind:\n    url: http://localhost:8112\n    timeout: 360.0\n",
        encoding="utf-8",
    )
    s = Settings.from_yaml(cfg)
    ep = s.prismind_endpoint_resolved()
    assert (ep.kind, ep.target) == ("tcp", "http://localhost:8112")
    assert s.prismind_principal_users == {}


def test_yaml_uds_keys_are_read(tmp_path):
    cfg = tmp_path / "c.yaml"
    cfg.write_text(
        "services:\n  prismind:\n    endpoint: uds:/run/p.sock\n    peer_uid: 4242\n"
        "    principal_users:\n      'google:a@example.com': alice\n",
        encoding="utf-8",
    )
    s = Settings.from_yaml(cfg)
    ep = s.prismind_endpoint_resolved()
    assert (ep.kind, ep.target, ep.peer_uid) == ("uds", "/run/p.sock", 4242)
    assert s.prismind_principal_users == {"google:a@example.com": "alice"}


def test_yaml_uds_with_url_still_set_refused(tmp_path):
    cfg = tmp_path / "c.yaml"
    cfg.write_text(
        "services:\n  prismind:\n    url: http://localhost:8112\n"
        "    endpoint: uds:/run/p.sock\n    peer_uid: 4242\n",
        encoding="utf-8",
    )
    with pytest.raises(PrismindConfigError):
        Settings.from_yaml(cfg).prismind_endpoint_resolved()


def test_env_url_counts_as_explicit(monkeypatch):
    monkeypatch.setenv("MAGICKIT_PRISMIND_URL", "http://a:1")
    monkeypatch.setenv("MAGICKIT_PRISMIND_ENDPOINT", "tcp:http://b:2")
    with pytest.raises(PrismindConfigError):
        Settings().prismind_endpoint_resolved()


@pytest.mark.parametrize("value", [True, False])
def test_peer_uid_bool_refused(tmp_path, value):
    """Lax int coercion would turn ``true`` into uid 1 (gate #204 obj 2)."""
    from pydantic import ValidationError

    with pytest.raises(ValidationError):
        Settings(prismind_peer_uid=value)
    cfg = tmp_path / "c.yaml"
    cfg.write_text(
        "services:\n  prismind:\n    endpoint: uds:/run/p.sock\n"
        f"    peer_uid: {str(value).lower()}\n",
        encoding="utf-8",
    )
    with pytest.raises(ValidationError):
        Settings.from_yaml(cfg)


def test_peer_uid_numeric_env_string_still_accepted(monkeypatch):
    monkeypatch.setenv("MAGICKIT_PRISMIND_PEER_UID", "4242")
    assert Settings().prismind_peer_uid == 4242
    assert Settings(prismind_peer_uid=4242).prismind_peer_uid == 4242


def test_startup_accepts_tcp_and_uds():
    """Every site is migrated (#203) and UDS calls carry the principal (#202),
    so both tcp: and uds: are honoured (Bohr msg-3220 §2.2)."""
    from magickit.adapters.prismind_factory import check_startup_settings

    ep = check_startup_settings(Settings(prismind_url="http://localhost:8112"))
    assert (ep.kind, ep.target) == ("tcp", "http://localhost:8112")
    ep = check_startup_settings(Settings(prismind_endpoint="tcp:http://other:8112"))
    assert (ep.kind, ep.target) == ("tcp", "http://other:8112")
    ep = check_startup_settings(
        Settings(prismind_endpoint="uds:/run/p.sock", prismind_peer_uid=4242)
    )
    assert (ep.kind, ep.target, ep.peer_uid) == ("uds", "/run/p.sock", 4242)


@pytest.mark.parametrize("entry", ["mcp", "api"])
async def test_uds_starts_and_enforces_the_principal_in_both_entry_points(
    monkeypatch, entry
):
    """Both entry points start with tcp: and with uds:; under uds: a Prismind
    call built for the process has its principal enforced -- refused locally
    with no principal, before any socket is opened (msg-3220 §2.2, msg-3223)."""
    monkeypatch.setenv("MAGICKIT_AUTH_DISABLED", "1")
    import magickit.adapters.prismind as prismind_mod
    import magickit.main
    import magickit.mcp_server
    from magickit.adapters.prismind import PrismindAdapter, PrismindPrincipalRefused
    from magickit.adapters.prismind_factory import prismind_adapter, request_call_auth

    mod = magickit.mcp_server if entry == "mcp" else magickit.main
    create = mod.create_mcp_server if entry == "mcp" else mod.create_app
    monkeypatch.setattr(mod, "get_settings", lambda: Settings(prismind_endpoint="tcp:http://o:1"))
    assert create() is not None
    uds = Settings(prismind_endpoint="uds:/run/p.sock", prismind_peer_uid=4242)
    monkeypatch.setattr(mod, "get_settings", lambda: uds)
    assert create() is not None
    assert prismind_mod._entry_point == ("mcp-tailnet" if entry == "mcp" else "api-web")

    opened: list[object] = []
    monkeypatch.setattr(PrismindAdapter, "_uds_streams", lambda self, hook, written=None: opened.append(hook))
    adapter = prismind_adapter(uds, request_call_auth(uds))
    assert adapter.endpoint.is_uds and adapter.auth is None
    with pytest.raises(PrismindPrincipalRefused) as refused:
        await adapter.call_tool("search_knowledge", {"query": "q"})
    assert refused.value.reason == "principal_required"
    assert opened == []


def test_mcp_server_startup_refuses_conflicting_settings(monkeypatch):
    # The module builds a server at import time; import it on the no-auth path.
    monkeypatch.setenv("MAGICKIT_AUTH_DISABLED", "1")
    import magickit.mcp_server as mcp_server

    bad = Settings(prismind_url="http://a:1", prismind_endpoint="tcp:http://b:2")
    monkeypatch.setattr(mcp_server, "get_settings", lambda: bad)
    with pytest.raises(PrismindConfigError):
        mcp_server.create_mcp_server()


def test_api_startup_refuses_conflicting_settings(monkeypatch):
    import magickit.main as main

    bad = Settings(prismind_url="http://a:1", prismind_endpoint="tcp:http://b:2")
    monkeypatch.setattr(main, "get_settings", lambda: bad)
    with pytest.raises(PrismindConfigError):
        main.create_app()
