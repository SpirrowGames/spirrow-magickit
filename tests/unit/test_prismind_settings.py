"""Prismind endpoint settings: legacy config, YAML keys, startup refusal (Q-1)."""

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
