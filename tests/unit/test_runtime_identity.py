"""Runtime identity reported in /health (T-magickit-runs-as-dedicated-service-user r7 §F5)."""

from __future__ import annotations

from pathlib import Path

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


async def test_health_carries_pid_revision_and_module_path(monkeypatch):
    import os

    from magickit.api import routes

    monkeypatch.setattr(
        routes.runtime_identity,
        "STARTUP",
        ri.RuntimeIdentity(pid=os.getpid(), revision=SHA, module_path="magickit/__init__.py"),
    )

    class _Dead:
        async def __aenter__(self):
            raise RuntimeError("offline")

        async def __aexit__(self, *a):
            return False

    monkeypatch.setattr(routes, "get_settings", lambda: routes.Settings())
    monkeypatch.setattr(routes, "LexoraAdapter", lambda *a, **k: _Dead())
    monkeypatch.setattr(routes, "CognilensAdapter", lambda *a, **k: _Dead())
    monkeypatch.setattr(routes, "prismind_adapter", lambda *a, **k: _Dead())
    resp = await routes.health_check()
    assert resp.pid == os.getpid()
    assert resp.revision == SHA
    assert resp.module_path == "magickit/__init__.py"
