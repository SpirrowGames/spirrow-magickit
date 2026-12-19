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


def test_startup_accepts_tcp_refuses_uds_until_principal():
    """Every site is migrated, so tcp: is honoured; uds: waits for the
    principal on the wire (Bohr msg-3220 DECIDED, security-tighten)."""
    from magickit.adapters.prismind_factory import check_startup_settings

    ep = check_startup_settings(Settings(prismind_url="http://localhost:8112"))
    assert (ep.kind, ep.target) == ("tcp", "http://localhost:8112")
    ep = check_startup_settings(Settings(prismind_endpoint="tcp:http://other:8112"))
    assert (ep.kind, ep.target) == ("tcp", "http://other:8112")
    with pytest.raises(PrismindConfigError, match="uds: is not accepted yet"):
        check_startup_settings(
            Settings(prismind_endpoint="uds:/run/p.sock", prismind_peer_uid=4242)
        )


def _entry(monkeypatch, entry):
    if entry == "mcp":
        monkeypatch.setenv("MAGICKIT_AUTH_DISABLED", "1")
        import magickit.mcp_server as mod

        return mod, mod.create_mcp_server
    import magickit.main as mod

    return mod, mod.create_app


@pytest.mark.parametrize("entry", ["mcp", "api"])
def test_startup_refuses_uds_endpoint_in_both_entry_points(monkeypatch, entry):
    mod, create = _entry(monkeypatch, entry)
    uds = Settings(prismind_endpoint="uds:/run/p.sock", prismind_peer_uid=4242)
    monkeypatch.setattr(mod, "get_settings", lambda: uds)
    with pytest.raises(PrismindConfigError, match="uds: is not accepted yet"):
        create()


@pytest.mark.parametrize("entry", ["mcp", "api"])
def test_startup_accepts_explicit_tcp_endpoint_in_both_entry_points(monkeypatch, entry):
    mod, create = _entry(monkeypatch, entry)
    explicit = Settings(prismind_endpoint="tcp:http://other:8112")
    monkeypatch.setattr(mod, "get_settings", lambda: explicit)
    assert create() is not None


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
