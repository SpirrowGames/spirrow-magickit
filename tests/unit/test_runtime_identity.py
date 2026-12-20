"""Runtime identity reported in /health (T-magickit-runs-as-dedicated-service-user r7 §F5)."""

from __future__ import annotations

import os
from pathlib import Path

import pytest

from magickit import runtime_identity as ri

SHA = "0123456789abcdef0123456789abcdef01234567"


def _slot(tmp_path: Path, revision: str | None = SHA) -> tuple[Path, Path]:
    slot = tmp_path / "slots" / SHA
    venv = slot / "venv"
    venv.mkdir(parents=True)
    pkg = slot / "src" / "src" / "magickit"
    pkg.mkdir(parents=True)
    (pkg / "__init__.py").write_text("")
    if revision is not None:
        (slot / "REVISION").write_text(revision + "\n")
    return venv, pkg / "__init__.py"


def test_revision_is_read_from_the_parent_of_sys_prefix(tmp_path):
    venv, init = _slot(tmp_path)
    ident = ri.current(prefix=str(venv), module_file=str(init))
    assert ident.revision == SHA
    assert ident.module_path == "magickit/__init__.py"


def test_no_revision_file_means_none(tmp_path):
    venv, init = _slot(tmp_path, revision=None)
    ident = ri.current(prefix=str(venv), module_file=str(init))
    assert ident.revision is None
    assert ident.module_path is None


def test_a_revision_that_is_not_40_hex_is_none(tmp_path):
    venv, _ = _slot(tmp_path, revision="main")
    assert ri.read_revision(str(venv)) is None


def test_module_outside_the_import_root_is_none(tmp_path):
    venv, _ = _slot(tmp_path)
    other = tmp_path / "elsewhere" / "magickit" / "__init__.py"
    other.parent.mkdir(parents=True)
    other.write_text("")
    assert ri.module_path(str(venv), str(other)) is None


def test_module_in_another_slot_is_none(tmp_path):
    venv, _ = _slot(tmp_path)
    other_slot = tmp_path / "slots" / ("f" * 40) / "src" / "src" / "magickit"
    other_slot.mkdir(parents=True)
    (other_slot / "__init__.py").write_text("")
    assert ri.module_path(str(venv), str(other_slot / "__init__.py")) is None


def test_import_root_symlinked_into_another_slot_is_none(tmp_path):
    """Slot A's src/src -> slot B's src/src must not report B's module (PR #208 finding 5)."""
    other = tmp_path / "slots" / ("f" * 40)
    (other / "src" / "src" / "magickit").mkdir(parents=True)
    (other / "src" / "src" / "magickit" / "__init__.py").write_text("")
    slot = tmp_path / "slots" / SHA
    (slot / "venv").mkdir(parents=True)
    (slot / "src").mkdir()
    (slot / "REVISION").write_text(SHA + "\n")
    try:
        os.symlink(other / "src" / "src", slot / "src" / "src", target_is_directory=True)
    except (OSError, NotImplementedError):
        pytest.skip("cannot create symlinks here")
    init = slot / "src" / "src" / "magickit" / "__init__.py"
    assert ri.module_path(str(slot / "venv"), str(init)) is None
    assert ri.current(prefix=str(slot / "venv"), module_file=str(init)).module_path is None


def test_a_symlinked_slot_root_is_canonicalised_first(tmp_path):
    """A link to the whole slot (e.g. slots/current) is fine: the check is inside the slot."""
    venv, init = _slot(tmp_path)
    link = tmp_path / "current"
    try:
        os.symlink(venv.parent, link, target_is_directory=True)
    except (OSError, NotImplementedError):
        pytest.skip("cannot create symlinks here")
    assert ri.module_path(str(link / "venv"), str(init)) == "magickit/__init__.py"


def _offline_routes(monkeypatch):
    from magickit.api import routes

    class _Dead:
        async def __aenter__(self):
            raise RuntimeError("offline")

        async def __aexit__(self, *a):
            return False

    monkeypatch.setattr(routes, "get_settings", lambda: routes.Settings())
    monkeypatch.setattr(routes, "LexoraAdapter", lambda *a, **k: _Dead())
    monkeypatch.setattr(routes, "CognilensAdapter", lambda *a, **k: _Dead())
    monkeypatch.setattr(routes, "prismind_adapter", lambda *a, **k: _Dead())
    return routes


async def test_health_pid_is_read_live_not_from_the_snapshot(monkeypatch):
    """A worker forked after import must report its own pid (PR #208 finding 4)."""
    routes = _offline_routes(monkeypatch)
    assert not hasattr(ri.STARTUP, "pid")
    monkeypatch.setattr(routes.os, "getpid", lambda: 424242)
    resp = await routes.health_check()
    assert resp.pid == 424242


async def test_health_carries_pid_revision_and_module_path(monkeypatch):
    routes = _offline_routes(monkeypatch)
    monkeypatch.setattr(
        routes.runtime_identity,
        "STARTUP",
        ri.RuntimeIdentity(revision=SHA, module_path="magickit/__init__.py"),
    )
    resp = await routes.health_check()
    assert resp.pid == os.getpid()
    assert resp.revision == SHA
    assert resp.module_path == "magickit/__init__.py"
