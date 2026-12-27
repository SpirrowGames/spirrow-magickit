"""Slot installer checks (T-magickit-runs-as-dedicated-service-user, part 2 of PR #207).

The installer reuses the generator's rules (msg-3414, msg-3415); every shared
case in ``tests/data/service_user/package_set_cases.json`` is run through the
installer's own entry points here, next to the generator's run in
``test_service_user_manifest.py``.
"""

from __future__ import annotations

import base64
import hashlib
import importlib.util
import io
import json
import os
import shutil
import subprocess
import sys
import tomllib
import zipfile
from pathlib import Path, PurePosixPath
from types import SimpleNamespace

import pytest

REPO = Path(__file__).resolve().parents[2]
OPS = REPO / "ops" / "service_user"
CASES = json.loads((REPO / "tests/data/service_user/package_set_cases.json").read_text(encoding="utf-8"))
POSIX = pytest.mark.skipif(os.name != "posix", reason="needs POSIX ownership and modes")


def _load(name: str):
    spec = importlib.util.spec_from_file_location(f"_svcuser_inst_{name}", OPS / f"{name}.py")
    mod = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = mod
    spec.loader.exec_module(mod)
    return mod


inst = _load("install_slot")
gen = inst.gen()
TARGET = json.loads((OPS / "target.json").read_text(encoding="utf-8"))
SHA = "a" * 40


# --- the shared fixture, through the installer --------------------------------


@pytest.mark.parametrize("case", CASES["cases"], ids=[c["name"] for c in CASES["cases"]])
def test_installer_on_the_shared_package_set_cases(case):
    lock = tomllib.loads(case["lock"])
    if case["expect"] == "error":
        with pytest.raises(inst.Refused):
            inst.lock_package_set(lock, CASES["target"])
    else:
        assert sorted(inst.lock_package_set(lock, CASES["target"])) == case["expect"]


@pytest.mark.parametrize("case", CASES["tag_cases"], ids=[c["filename"] for c in CASES["tag_cases"]])
def test_installer_on_the_shared_tag_cases(case):
    assert inst.wheel_fits(case["filename"], CASES["target"]) is case["fits"]


@pytest.mark.parametrize(
    "case", CASES["identity_cases"], ids=[f"{c['filename']}@{c['name']}" for c in CASES["identity_cases"]]
)
def test_installer_on_the_shared_identity_cases(case):
    assert inst.wheel_is_for(case["filename"], case["name"], case["version"]) is case["ok"]


def test_installer_uses_the_generator_code_from_its_own_directory():
    assert Path(gen.__file__).resolve() == (OPS / "gen_manifest.py").resolve()


# --- manifest against lockfile (r8 §E6 3) -------------------------------------

LOCK = (REPO / "uv.lock").read_bytes()
MANIFEST = (OPS / "manifest.json").read_bytes()
TARGET_TEXT = (OPS / "target.json").read_bytes()


def test_installer_accepts_the_committed_manifest():
    m = inst.check_manifest(MANIFEST, LOCK, TARGET_TEXT)
    assert len(m["wheels"]) == len(json.loads(MANIFEST)["wheels"])


def _edited(fn) -> bytes:
    m = json.loads(MANIFEST)
    fn(m)
    return gen.render(m).encode("ascii")


@pytest.mark.parametrize(
    "edit",
    [
        lambda m: m["wheels"][0].update(version="0.0.0"),
        lambda m: m["wheels"][0].update(sha256="0" * 64),
        lambda m: m["wheels"].pop(),
        lambda m: m["wheels"].append(dict(m["wheels"][0])),
        lambda m: m.update(lockfile_sha256="0" * 64),
        lambda m: m["wheels"][0].update(filename="other-1-py3-none-any.whl"),
    ],
    ids=["stale-version", "hash-not-in-lock", "missing-package", "extra-package",
         "other-lockfile", "filename"],
)
def test_installer_refuses_any_manifest_the_lockfile_does_not_generate(edit):
    with pytest.raises(inst.Refused, match="not what this lockfile"):
        inst.check_manifest(_edited(edit), LOCK, TARGET_TEXT)


def test_installer_refuses_a_manifest_for_another_target():
    other = json.dumps({**TARGET, "glibc": "2.35"}).encode()
    with pytest.raises(inst.Refused, match="not what this lockfile"):
        inst.check_manifest(MANIFEST, LOCK, other)


@pytest.mark.parametrize("bad", [{"glibc": 2.39}, {"abi": "cp313"}, {"machine": "riscv64"}])
def test_installer_refuses_an_inconsistent_target(bad):
    with pytest.raises(inst.Refused):
        inst.check_manifest(MANIFEST, LOCK, json.dumps({**TARGET, **bad}).encode())


# --- interpreter (r7 §E5 2, PR #207 finding 18) -------------------------------


def test_interpreter_must_match_the_target():
    good = dict(TARGET)
    inst.check_interpreter(TARGET, good)
    for key, bad in [("python_full_version", "3.12.4"), ("abi", "cp311"), ("machine", "aarch64"),
                     ("sys_platform", "darwin"), ("implementation", "pypy"),
                     ("glibc", "2.40"), ("glibc", "2.35")]:
        with pytest.raises(inst.Refused, match=key):
            inst.check_interpreter(TARGET, {**good, key: bad})


def test_running_abi_carries_the_abi_flags(monkeypatch):
    """PR #212 finding 5: a debug build (abiflags "d") is cp3XYd, not cp3XY."""
    v = sys.version_info
    plain = f"cp{v.major}{v.minor}"
    monkeypatch.setattr(inst.sys, "abiflags", "", raising=False)
    assert inst._running_identity()["abi"] == plain
    target = inst._running_identity()
    monkeypatch.setattr(inst.sys, "abiflags", "d", raising=False)
    assert inst._running_identity()["abi"] == plain + "d"
    with pytest.raises(inst.Refused, match="abi"):
        inst.check_interpreter(target)


# --- wheel acceptance, collisions, re-verification ----------------------------


def _digest(data: bytes) -> str:
    return "sha256=" + base64.urlsafe_b64encode(hashlib.sha256(data).digest()).rstrip(b"=").decode()


def make_wheel(files: dict[str, bytes], *, dist="p-1", record_extra=None, symlink=None, recorded=None) -> bytes:
    """``recorded`` overrides the bytes RECORD's hash is computed from."""
    buf = io.BytesIO()
    record_name = f"{dist}.dist-info/RECORD"
    recorded = recorded or {}
    rows = [f"{n},{_digest(recorded.get(n, d))},{len(d)}" for n, d in files.items()]
    rows += record_extra or []
    rows.append(f"{record_name},,")
    with zipfile.ZipFile(buf, "w") as zf:
        for n, d in files.items():
            zf.writestr(n, d)
        if symlink:
            info = zipfile.ZipInfo(symlink)
            info.external_attr = 0o120777 << 16
            zf.writestr(info, b"target")
        zf.writestr(record_name, "\n".join(rows) + "\n")
    return buf.getvalue()


def _write(tmp_path, data: bytes, name="p-1-py3-none-any.whl"):
    p = tmp_path / name
    p.write_bytes(data)
    return p, hashlib.sha256(data).hexdigest()


def test_a_clean_wheel_is_accepted(tmp_path):
    p, h = _write(tmp_path, make_wheel({"p/__init__.py": b"x = 1\n"}))
    assert set(inst.read_wheel(p, h)) == {"p/__init__.py", "p-1.dist-info/RECORD"}


@pytest.mark.parametrize(
    ("files", "kwargs", "match"),
    [
        ({"p-1.data/scripts/x": b"#!"}, {}, ".data"),
        ({"../evil.py": b""}, {}, "unsafe path"),
        ({"/abs.py": b""}, {}, "unsafe path"),
        ({"p/__init__.py": b""}, {"symlink": "p/link"}, "not a regular file"),
        ({"p-1.dist-info/INSTALLER": b"pip\n"}, {}, "installer metadata"),
        ({"p/__init__.py": b""}, {"record_extra": ["p/ghost.py,sha256=AAAA,1"]}, "RECORD and archive"),
    ],
)
def test_wheels_that_break_the_acceptance_rules_are_refused(tmp_path, files, kwargs, match):
    p, h = _write(tmp_path, make_wheel(files, **kwargs))
    with pytest.raises(inst.Refused, match=match):
        inst.read_wheel(p, h)


def test_a_wheel_whose_content_differs_from_record_is_refused(tmp_path):
    p, h = _write(tmp_path, make_wheel({"p/__init__.py": b"x = 2\n"}, recorded={"p/__init__.py": b"x = 1\n"}))
    with pytest.raises(inst.Refused, match="does not match RECORD"):
        inst.read_wheel(p, h)


def test_a_wheel_with_the_wrong_sha256_is_refused(tmp_path):
    p, _ = _write(tmp_path, make_wheel({"p/__init__.py": b""}))
    with pytest.raises(inst.Refused, match="sha256"):
        inst.read_wheel(p, "0" * 64)


def test_two_wheels_placing_the_same_file_are_refused():
    with pytest.raises(inst.Refused, match="placed by both"):
        inst.plan_site_packages(
            {"a.whl": {"shared/m.py": (b"a", False)}, "b.whl": {"shared/m.py": (b"b", False)}}, "/s\n"
        )


def test_a_wheel_file_named_like_the_installer_pth_is_refused():
    with pytest.raises(inst.Refused, match="placed by both"):
        inst.plan_site_packages({"a.whl": {inst.PTH_NAME: (b"x", False)}}, "/s\n")


@pytest.mark.parametrize(
    "wheels",
    [
        {"a.whl": {"ns": (b"a", False)}, "b.whl": {"ns/m.py": (b"b", False)}},
        {"a.whl": {"ns/m.py": (b"a", False)}, "b.whl": {"ns": (b"b", False)}},
        {"a.whl": {"x": (b"a", False)}, "b.whl": {"x/y/z.py": (b"b", False)}},
        {"a.whl": {f"{inst.PTH_NAME}/m.py": (b"a", False)}},
    ],
    ids=["file-then-dir", "dir-then-file", "deep", "installer-pth-as-dir"],
)
def test_a_file_that_another_wheel_needs_as_a_directory_is_refused_before_extraction(wheels):
    """PR #207 finding 15."""
    with pytest.raises(inst.Refused, match="directory of"):
        inst.plan_site_packages(wheels, "/s\n")


def test_shared_directories_are_allowed():
    plan = inst.plan_site_packages(
        {"a.whl": {"ns/a.py": (b"a", False)}, "b.whl": {"ns/b.py": (b"b", False)}}, "/s\n"
    )
    assert {"ns/a.py", "ns/b.py", inst.PTH_NAME} <= set(plan)


def test_site_packages_is_reverified_after_extraction(tmp_path):
    plan = inst.plan_site_packages(
        {"a.whl": {"a/x.py": (b"a", False), "hook.pth": (b"import a\n", False)}}, "/s\n"
    )
    inst.write_site_packages(tmp_path, plan)
    assert inst.verify_site_packages(tmp_path, plan) == ["hook.pth"]
    (tmp_path / "a" / "x.py").write_bytes(b"tampered")
    with pytest.raises(inst.Refused, match="changed"):
        inst.verify_site_packages(tmp_path, plan)
    (tmp_path / "a" / "x.py").write_bytes(b"a")
    (tmp_path / "stray.py").write_bytes(b"")
    with pytest.raises(inst.Refused, match="unexpected"):
        inst.verify_site_packages(tmp_path, plan)


# --- trusted paths (PR #207 findings 6, 7, 9) ---------------------------------


@pytest.mark.parametrize("value", ["slots", "./slots", "../x"])
def test_relative_paths_are_refused(value):
    with pytest.raises(inst.Refused, match="absolute"):
        inst._absolute(value, "slots")


@pytest.mark.parametrize(
    "path",
    ["/srv/Magickit Slots/x", "/srv/a%n/x", "/srv/a\nExecStartPre=/bin/sh", "/srv/$HOME/x",
     "/srv/a\"b/x", "/srv/a'b/x", "/srv/a\\b/x", "/srv/a;b/x", "/srv/a\tb/x", "relative/x"],
)
def test_slot_paths_systemd_would_misread_are_refused(path):
    """PR #212 finding 4: the slot path goes unquoted into the drop-in and the .pth."""
    with pytest.raises(inst.Refused, match="slot path"):
        inst.check_unit_safe_path(PurePosixPath(path))


@pytest.mark.parametrize("path", [f"/opt/spirrow-magickit/slots/{SHA}", f"/srv/magickit-ci/slots/{SHA}",
                                  "/tmp/pytest-of-runner/pytest-0/test_x0/slots/a.b_c@d+e-f"])
def test_plain_slot_paths_are_accepted(path):
    inst.check_unit_safe_path(PurePosixPath(path))


@pytest.mark.parametrize("name", ["", "u g", "u\nExecStart=/bin/sh", "Root", "1u", "u%n", "a" * 33])
def test_unit_account_names_must_be_plain(name):
    with pytest.raises(inst.Refused, match="plain account name"):
        inst.check_unit_name(name, "user")


@POSIX
def test_untrusted_directory_chains_are_refused(tmp_path):
    uid = os.getuid()
    good = tmp_path / "a" / "b"
    good.mkdir(parents=True, mode=0o755)
    inst.check_trusted_dir(good, uid, tmp_path)
    os.chmod(tmp_path / "a", 0o775)
    with pytest.raises(inst.Refused, match="writable"):
        inst.check_trusted_dir(good, uid, tmp_path)
    os.chmod(tmp_path / "a", 0o755)
    (tmp_path / "link").symlink_to(good)
    with pytest.raises(inst.Refused, match="symlink"):
        inst.check_trusted_dir(tmp_path / "link", uid, tmp_path)
    with pytest.raises(inst.Refused, match="owned by uid"):
        inst.check_trusted_dir(good, uid + 1, tmp_path)
    with pytest.raises(inst.Refused, match="absolute"):
        inst.check_trusted_dir(Path("a/b"), uid, tmp_path)


# --- switch and verify orchestration (PR #207 findings 8, 10, 11, 19) ---------


def _judge(**over):
    kw = dict(pid_before=10, pid_after=10, start_before="1", start_after="1",
              dropin_revision=SHA, expected_sha=SHA)
    health = {"pid": 10, "revision": SHA, "module_path": "magickit/__init__.py"}
    health.update(over.pop("health", {}))
    kw.update(over)
    return inst.judge_health(health, **kw)


def test_judge_passes_when_all_four_hold():
    assert _judge() == []


@pytest.mark.parametrize(
    "over",
    [
        {"health": {"pid": 11}},
        {"health": {"pid": True}},
        {"pid_after": 11},                              # MainPID moved, old process still answering
        {"start_after": "2"},
        {"health": {"revision": "b" * 40}},             # old slot still answering
        {"dropin_revision": "b" * 40},
        {"expected_sha": "b" * 40},
        {"health": {"module_path": None}},
        {"health": {"module_path": "/elsewhere/magickit/__init__.py"}},
        {"health": {"module_path": "../other/magickit/__init__.py"}},
        {"health": {"module_path": "other/__init__.py"}},
        {"health": {"module_path": {"x": 1}}},
    ],
)
def test_judge_fails_on_any_single_mismatch(over):
    assert _judge(**over)


def test_dropin_names_the_slot_interpreter_in_isolated_mode():
    text = inst.dropin_text(Path("/opt/s") / SHA, "spirrow-magickit", "spirrow-magickit")
    assert f"ExecStart=/opt/s/{SHA}/venv/bin/python -I -m magickit.main" in text.replace("\\", "/")
    assert "User=spirrow-magickit" in text and "Group=spirrow-magickit" in text


def _complete_slot(slots: Path, sha: str = SHA) -> Path:
    """Only the two markers (enough for ``verify``'s drop-in reading)."""
    slot = slots / sha
    slot.mkdir(mode=0o755)
    (slot / "REVISION").write_text(sha + "\n")
    (slot / inst.RECORD_NAME).write_text(json.dumps({"sha": sha}))
    return slot


BASE = Path(os.path.realpath(sys.executable))


def _published_slot(slots: Path, sha: str = SHA) -> Path:
    """A slot shaped like ``install`` publishes it: markers, a source file, the
    interpreter symlink, and an INSTALL-RECORD.json inventory of every file."""
    slot = slots / sha
    for d in (slot, slot / "src", slot / "venv", slot / "venv" / "bin"):
        d.mkdir(mode=0o755)
        os.chmod(d, 0o755)
    for rel, data in (("REVISION", sha + "\n"), ("src/app.py", "x = 1\n")):
        (slot / rel).write_text(data)
        os.chmod(slot / rel, 0o644)
    os.symlink(BASE, slot / "venv" / "bin" / "python")
    digests = inst.check_final_slot(slot, BASE, os.getuid())
    (slot / inst.RECORD_NAME).write_text(json.dumps({"sha": sha, "file_sha256": digests}))
    os.chmod(slot / inst.RECORD_NAME, 0o644)
    return slot


def _switch(tmp_path, slots, **over):
    # pytest creates tmp_path as 0700; it is the chain root here, as / is in
    # production, so it must be traversable like / is.
    os.chmod(tmp_path, 0o755)
    kw = dict(sha=SHA, slots=slots, dropin=tmp_path / "d.conf", unit="m.service", user="u",
              group="g", base_python=BASE, owner_uid=os.getuid(), chain_from=tmp_path)
    kw.update(over)
    return inst.switch(**kw)


class _Systemctl:
    """Records systemctl calls; ``fail`` names a verb that fails, ``pids`` the MainPID answers."""

    def __init__(self, fail=None, pids=(10,)):
        self.calls, self.fail, self.pids = [], fail, list(pids)

    def __call__(self, cmd):
        self.calls.append(cmd)
        if cmd[1] == "show":
            pid = self.pids.pop(0) if len(self.pids) > 1 else self.pids[0]
            return SimpleNamespace(returncode=0, stdout=f"{pid}\n", stderr="")
        return SimpleNamespace(returncode=1 if cmd[1] == self.fail else 0, stdout="", stderr="boom")


@POSIX
def test_switch_writes_the_dropin_then_reloads_and_restarts(tmp_path, monkeypatch):
    slots, etc = tmp_path / "slots", tmp_path / "etc"
    slots.mkdir(mode=0o755)
    etc.mkdir(mode=0o755)
    slot = _published_slot(slots)
    sc = _Systemctl()
    monkeypatch.setattr(inst, "_run", sc)
    _switch(tmp_path, slots, dropin=etc / "20-slot.conf")
    assert f"WorkingDirectory={slot}" in (etc / "20-slot.conf").read_text()
    assert sc.calls == [["systemctl", "daemon-reload"], ["systemctl", "restart", "m.service"]]
    assert sorted(p.name for p in etc.iterdir()) == ["20-slot.conf"]


@POSIX
@pytest.mark.parametrize("fail", ["daemon-reload", "restart"])
def test_switch_refuses_when_systemctl_fails(tmp_path, monkeypatch, fail):
    slots = tmp_path / "slots"
    slots.mkdir(mode=0o755)
    _published_slot(slots)
    monkeypatch.setattr(inst, "_run", _Systemctl(fail=fail))
    with pytest.raises(inst.Refused, match=fail):
        _switch(tmp_path, slots)


@POSIX
@pytest.mark.parametrize("missing", [inst.RECORD_NAME, "REVISION"])
def test_switch_refuses_an_incomplete_slot(tmp_path, monkeypatch, missing):
    slots = tmp_path / "slots"
    slots.mkdir(mode=0o755)
    (_published_slot(slots) / missing).unlink()
    sc = _Systemctl()
    monkeypatch.setattr(inst, "_run", sc)
    with pytest.raises(inst.Refused, match="did not complete"):
        _switch(tmp_path, slots)
    assert sc.calls == [] and not (tmp_path / "d.conf").exists()


def _make_writable(slot):
    os.chmod(slot / "venv" / "bin", 0o775)


def _replace_interpreter(slot):
    (slot / "venv" / "bin" / "python").unlink()
    (slot / "venv" / "bin" / "python").write_text("#!/bin/sh\n")
    os.chmod(slot / "venv" / "bin" / "python", 0o755)


def _repoint_interpreter(slot):
    (slot / "venv" / "bin" / "python").unlink()
    os.symlink("/bin/sh", slot / "venv" / "bin" / "python")


def _edit_file(slot):
    (slot / "src" / "app.py").write_text("x = 2\n")


def _add_file(slot):
    (slot / "src" / "extra.py").write_text("")
    os.chmod(slot / "src" / "extra.py", 0o644)


def _remove_file(slot):
    (slot / "src" / "app.py").unlink()


def _unreadable_dir(slot):
    os.chmod(slot / "src", 0o750)


def _dir_closed_to_group(slot):
    # Other may traverse, the owning group may not (PR #212 round 4).
    os.chmod(slot / "src", 0o705)


def _file_closed_to_group(slot):
    # Other may read, the owning group may not; the digest is unchanged.
    os.chmod(slot / "src" / "app.py", 0o604)


@POSIX
@pytest.mark.parametrize(
    ("change", "match"),
    [(_make_writable, "writable"), (_replace_interpreter, "venv/bin/python"),
     (_repoint_interpreter, "symlink"), (_edit_file, "differs"), (_add_file, "differs"),
     (_remove_file, "differs"), (_unreadable_dir, "traversable"),
     (_dir_closed_to_group, "traversable by group and other"),
     (_file_closed_to_group, "readable by group and other")],
    ids=["writable-bin", "interpreter-replaced", "interpreter-repointed", "file-edited",
         "file-added", "file-removed", "dir-not-traversable", "dir-0705", "file-0604"],
)
def test_switch_refuses_a_slot_changed_after_install(tmp_path, monkeypatch, change, match):
    """PR #212 finding 1: switch re-checks the slot, not only its two markers."""
    slots = tmp_path / "slots"
    slots.mkdir(mode=0o755)
    slot = _published_slot(slots)
    inst.check_installed_slot(slot, SHA, BASE, os.getuid())
    change(slot)
    sc = _Systemctl()
    monkeypatch.setattr(inst, "_run", sc)
    with pytest.raises(inst.Refused, match=match):
        _switch(tmp_path, slots)
    assert sc.calls == [] and not (tmp_path / "d.conf").exists()


@POSIX
@pytest.mark.parametrize("over", [{"user": "u\nExecStartPre=/bin/sh"}, {"group": "g g"}])
def test_switch_refuses_account_names_systemd_would_misread(tmp_path, monkeypatch, over):
    slots = tmp_path / "slots"
    slots.mkdir(mode=0o755)
    _published_slot(slots)
    sc = _Systemctl()
    monkeypatch.setattr(inst, "_run", sc)
    with pytest.raises(inst.Refused, match="plain account name"):
        _switch(tmp_path, slots, **over)
    assert sc.calls == [] and not (tmp_path / "d.conf").exists()


@POSIX
def test_switch_refuses_a_malformed_inventory_with_a_refusal(tmp_path, monkeypatch):
    """PR #212 round 2 advisory 3: a non-dict inventory is a structured refusal."""
    slots = tmp_path / "slots"
    slots.mkdir(mode=0o755)
    slot = _published_slot(slots)
    (slot / inst.RECORD_NAME).write_text(json.dumps({"sha": SHA, "file_sha256": 1}))
    sc = _Systemctl()
    monkeypatch.setattr(inst, "_run", sc)
    with pytest.raises(inst.Refused, match="no file_sha256 inventory"):
        _switch(tmp_path, slots)
    assert sc.calls == [] and not (tmp_path / "d.conf").exists()


def _close_slots(tmp_path, slots):
    os.chmod(slots, 0o700)


def _close_an_ancestor(tmp_path, slots):
    os.chmod(tmp_path / "opt", 0o700)


def _other_only_ancestor(tmp_path, slots):
    # root:<service group> 0701 — a member of the group gets the group bits (none).
    os.chmod(tmp_path / "opt", 0o701)


def _group_only_slots(tmp_path, slots):
    os.chmod(slots, 0o710)


@POSIX
@pytest.mark.parametrize(
    "close", [_close_slots, _close_an_ancestor, _other_only_ancestor, _group_only_slots],
    ids=["slots-0700", "ancestor-0700", "ancestor-0701", "slots-0710"])
def test_an_untraversable_slots_chain_is_refused(tmp_path, monkeypatch, close):
    """PR #212 round 2 finding 2, round 3 finding 2: a slots directory, or any
    directory above it, without both the group- and the other-execute bit is
    refused before the drop-in changes, whatever groups the service user has."""
    slots = tmp_path / "opt" / "slots"
    slots.mkdir(parents=True, mode=0o755)
    _published_slot(slots)
    os.chmod(tmp_path, 0o755)
    inst.check_trusted_dir(slots, os.getuid(), tmp_path, service_facing=True)
    close(tmp_path, slots)
    sc = _Systemctl()
    monkeypatch.setattr(inst, "_run", sc)
    with pytest.raises(inst.Refused, match="not traversable by group and other"):
        inst.switch(sha=SHA, slots=slots, dropin=tmp_path / "d.conf", unit="m.service", user="u",
                    group="g", base_python=BASE, owner_uid=os.getuid(), chain_from=tmp_path)
    assert sc.calls == [] and not (tmp_path / "d.conf").exists()


def _failing_scandir(monkeypatch, victim: Path):
    """``os.scandir`` fails, as an I/O error would, for ``victim`` only."""
    real = os.scandir

    def scandir(path="."):
        if os.path.abspath(os.fspath(path)) == os.path.abspath(victim):
            raise OSError(5, "Input/output error", os.fspath(path))
        return real(path)

    monkeypatch.setattr(os, "scandir", scandir)


def test_a_listing_failure_stops_every_recursive_check(tmp_path, monkeypatch):
    """PR #212 round 2 finding 1: a nested directory that cannot be listed
    stops the walk with a refusal; plain ``os.walk`` would skip it."""
    (tmp_path / "a" / "b").mkdir(parents=True)
    (tmp_path / "a" / "b" / "hidden").write_text("x")
    _failing_scandir(monkeypatch, tmp_path / "a" / "b")
    assert "hidden" not in [n for _, _, fs in os.walk(tmp_path) for n in fs]
    with pytest.raises(inst.Refused, match="cannot list"):
        list(inst.walk_all(tmp_path))


class _Entry:
    """A ``DirEntry`` whose ``is_dir()`` raises, as a failed metadata lookup would."""

    def __init__(self, entry):
        self._e, self.name, self.path = entry, entry.name, entry.path

    def is_dir(self, *a, **k):
        raise OSError(5, "Input/output error", self.path)

    def __getattr__(self, attr):
        return getattr(self._e, attr)


def _misclassifying_scandir(monkeypatch, victim: Path):
    """``DirEntry.is_dir()`` raises for ``victim`` only; ``lstat`` still works."""
    real = os.scandir

    class _It:
        def __init__(self, it):
            self._it = it

        def __enter__(self):
            return self

        def __exit__(self, *a):
            self._it.close()

        def __iter__(self):
            return self

        def __next__(self):
            e = next(self._it)
            return _Entry(e) if os.path.abspath(e.path) == os.path.abspath(victim) else e

        def close(self):
            self._it.close()

    monkeypatch.setattr(os, "scandir", lambda path=".": _It(real(path)))


def test_a_directory_misfiled_as_a_file_stops_every_recursive_check(tmp_path, monkeypatch):
    """PR #212 round 3 finding 1: ``os.walk`` files an entry whose ``is_dir()``
    raised under ``filenames`` and never enters it; ``walk_all`` refuses."""
    (tmp_path / "a" / "b").mkdir(parents=True)
    (tmp_path / "a" / "b" / "hidden").write_text("x")
    _misclassifying_scandir(monkeypatch, tmp_path / "a" / "b")
    walked = list(os.walk(tmp_path))
    assert any("b" in fs for _, _, fs in walked)
    assert "hidden" not in [n for _, _, fs in walked for n in fs]
    with pytest.raises(inst.Refused, match="did not enter"):
        list(inst.walk_all(tmp_path))


def test_site_packages_reverification_refuses_a_misfiled_directory(tmp_path, monkeypatch):
    site = tmp_path / "site"
    (site / "dep").mkdir(parents=True)
    (site / "dep" / "__init__.py").write_bytes(b"V = 1\n")
    plan = {"dep/__init__.py": (b"V = 1\n", False, "dep-1")}
    inst.verify_site_packages(site, plan)
    _misclassifying_scandir(monkeypatch, site / "dep")
    with pytest.raises(inst.Refused, match="did not enter"):
        inst.verify_site_packages(site, plan)


@POSIX
def test_slot_checks_refuse_a_misfiled_directory(tmp_path, monkeypatch):
    slots = tmp_path / "slots"
    slots.mkdir(mode=0o755)
    slot = _published_slot(slots)
    _misclassifying_scandir(monkeypatch, slot / "src")
    with pytest.raises(inst.Refused, match="did not enter"):
        inst.check_final_slot(slot, BASE, os.getuid())
    sc = _Systemctl()
    monkeypatch.setattr(inst, "_run", sc)
    with pytest.raises(inst.Refused, match="did not enter"):
        _switch(tmp_path, slots)
    assert sc.calls == [] and not (tmp_path / "d.conf").exists()


def test_site_packages_reverification_refuses_an_unlisted_directory(tmp_path, monkeypatch):
    site = tmp_path / "site"
    (site / "dep").mkdir(parents=True)
    (site / "dep" / "__init__.py").write_bytes(b"V = 1\n")
    plan = {"dep/__init__.py": (b"V = 1\n", False, "dep-1")}
    inst.verify_site_packages(site, plan)
    _failing_scandir(monkeypatch, site / "dep")
    with pytest.raises(inst.Refused, match="cannot list"):
        inst.verify_site_packages(site, plan)


@POSIX
def test_slot_checks_refuse_an_unlisted_directory(tmp_path, monkeypatch):
    slots = tmp_path / "slots"
    slots.mkdir(mode=0o755)
    slot = _published_slot(slots)
    _failing_scandir(monkeypatch, slot / "src")
    with pytest.raises(inst.Refused, match="cannot list"):
        inst.check_final_slot(slot, BASE, os.getuid())
    sc = _Systemctl()
    monkeypatch.setattr(inst, "_run", sc)
    with pytest.raises(inst.Refused, match="cannot list"):
        _switch(tmp_path, slots)
    assert sc.calls == [] and not (tmp_path / "d.conf").exists()


@POSIX
def test_switch_refuses_a_staging_directory(tmp_path, monkeypatch):
    slots = tmp_path / "slots"
    slots.mkdir(mode=0o755)
    _published_slot(slots, f"{inst.STAGING_PREFIX}{SHA}-0")
    monkeypatch.setattr(inst, "_run", _Systemctl())
    with pytest.raises(inst.Refused):
        _switch(tmp_path, slots)


def _verify_env(tmp_path, monkeypatch, *, pids=(10,), starts=("1", "1"), health=None):
    slot = _complete_slot(tmp_path)
    dropin = tmp_path / "d.conf"
    dropin.write_text(inst.dropin_text(slot, "u", "g"))
    monkeypatch.setattr(inst, "_run", _Systemctl(pids=pids))
    it = iter(starts)
    monkeypatch.setattr(inst, "_starttime", lambda pid: next(it))
    monkeypatch.setattr(
        inst, "_get_health",
        lambda url: health or {"pid": 10, "revision": SHA, "module_path": "magickit/__init__.py"},
    )
    return dropin


def test_verify_passes_for_the_requested_slot(tmp_path, monkeypatch):
    dropin = _verify_env(tmp_path, monkeypatch)
    out = inst.verify(sha=SHA, dropin=dropin, unit="m.service", health_url="http://x/health")
    assert out["pass"] and out["failures"] == []


def test_verify_rereads_mainpid_after_the_request(tmp_path, monkeypatch):
    """PR #207 finding 11: MainPID changes while the old process keeps answering."""
    dropin = _verify_env(tmp_path, monkeypatch, pids=(10, 11))
    out = inst.verify(sha=SHA, dropin=dropin, unit="m.service", health_url="http://x/health")
    assert not out["pass"] and any("MainPID changed" in f for f in out["failures"])


def test_verify_fails_on_a_changed_starttime(tmp_path, monkeypatch):
    dropin = _verify_env(tmp_path, monkeypatch, starts=("1", "2"))
    assert not inst.verify(sha=SHA, dropin=dropin, unit="m.service", health_url="http://x/h")["pass"]


def test_verify_refuses_when_the_unit_has_no_mainpid(tmp_path, monkeypatch):
    dropin = _verify_env(tmp_path, monkeypatch, pids=(0,))
    with pytest.raises(inst.Refused, match="no MainPID"):
        inst.verify(sha=SHA, dropin=dropin, unit="m.service", health_url="http://x/h")


def test_verify_fails_when_another_revision_answers(tmp_path, monkeypatch):
    dropin = _verify_env(tmp_path, monkeypatch, health={
        "pid": 10, "revision": "b" * 40, "module_path": "magickit/__init__.py"})
    assert not inst.verify(sha=SHA, dropin=dropin, unit="m.service", health_url="http://x/h")["pass"]


# --- install end to end (POSIX + git; the CI workflow repeats it as root) ------


def _repo_with_one_dep(tmp_path, *, app_init="", dep_files=None):
    src = tmp_path / "work"
    (src / "src" / "magickit").mkdir(parents=True)
    (src / "src" / "magickit" / "__init__.py").write_text(app_init)
    wheel = make_wheel(dep_files or {"dep/__init__.py": b"V = 1\n"}, dist="dep-1")
    lock = (
        'version = 1\nrequires-python = ">=3.11"\n\n[[package]]\nname = "app"\nversion = "0"\n'
        'source = { editable = "." }\ndependencies = [{ name = "dep" }]\n\n[[package]]\n'
        'name = "dep"\nversion = "1"\nsource = { registry = "https://r" }\n'
        'wheels = [{ url = "https://x.invalid/dep-1-py3-none-any.whl", '
        f'hash = "sha256:{hashlib.sha256(wheel).hexdigest()}" }}]\n'
    )
    (src / "uv.lock").write_text(lock)
    target = inst._running_identity()
    (src / "ops" / "service_user").mkdir(parents=True)
    (src / "ops" / "service_user" / "target.json").write_text(json.dumps(target))
    (src / "ops" / "service_user" / "manifest.json").write_text(
        gen.render(gen.build_manifest(lock.encode(), target)))

    def git(*a, cwd=src):
        subprocess.run(["git", "-c", "user.email=t@t", "-c", "user.name=t", *a],
                       cwd=cwd, check=True, capture_output=True)

    git("init", "-q", "-b", "main")
    git("add", ".")
    git("commit", "-qm", "x")
    sha = subprocess.run(["git", "rev-parse", "HEAD"], cwd=src, capture_output=True, text=True).stdout.strip()
    mirror = tmp_path / "mirror.git"
    git("clone", "-q", "--bare", str(src), str(mirror), cwd=tmp_path)
    wheels = tmp_path / "wheels"
    wheels.mkdir(mode=0o755)
    (wheels / "dep-1-py3-none-any.whl").write_bytes(wheel)
    slots = tmp_path / "slots"
    slots.mkdir(mode=0o755)
    os.chmod(tmp_path, 0o755)  # the chain root of slots, as / is in production
    return sha, mirror, wheels, slots


def _glibc_linux():
    return sys.platform == "linux" and bool(inst._running_identity()["glibc"]) and shutil.which("git")


E2E = pytest.mark.skipif(not (os.name == "posix" and _glibc_linux()), reason="needs glibc Linux + git")


@E2E
def test_install_end_to_end_without_running_slot_code(tmp_path, monkeypatch):
    sha, mirror, wheels, slots = _repo_with_one_dep(tmp_path)
    monkeypatch.chdir(tmp_path)
    kw = dict(sha=sha, mirror=mirror, slots=slots, wheels=wheels, base_python=Path(sys.executable),
              owner_uid=os.getuid(), chain_from=tmp_path)
    out = inst.install(**kw)
    slot = slots / sha
    assert out["slot"] == str(slot)
    assert sorted(p.name for p in slots.iterdir()) == [sha]          # no staging left behind
    assert (slot / "REVISION").read_text().strip() == sha
    assert json.loads((slot / inst.RECORD_NAME).read_text())["sha"] == sha
    site = next((slot / "venv" / "lib").glob("python*/site-packages"))
    assert sorted(p.name for p in site.iterdir()) == ["dep", "dep-1.dist-info", inst.PTH_NAME]
    assert (site / inst.PTH_NAME).read_text().strip() == str(slot / "src" / "src")
    assert sorted(p.name for p in (slot / "venv" / "bin").iterdir()) == ["python"]
    assert "include-system-site-packages = false" in (slot / "venv" / "pyvenv.cfg").read_text()
    inst.check_complete_slot(slot, sha, os.getuid())
    with pytest.raises(inst.Refused, match="never rewritten"):
        inst.install(**kw)


@E2E
def test_install_runs_no_code_from_the_slot(tmp_path, monkeypatch):
    """PR #212 finding 6 (r6 §E4 1): installing runs none of the slot's code.

    The dependency carries a startup-hook ``.pth`` and an import side effect,
    and the application package an import side effect; each would write a
    sentinel. None exists after ``install``, and every process the
    installer started was ``git``. Starting the slot's interpreter afterwards
    does fire the hook, so the sentinel check can see execution.
    """
    pth_ran, dep_ran, app_ran = tmp_path / "pth-ran", tmp_path / "dep-ran", tmp_path / "app-ran"
    sha, mirror, wheels, slots = _repo_with_one_dep(
        tmp_path,
        app_init=f"open({str(app_ran)!r}, 'w').close()\n",
        dep_files={
            "dep/__init__.py": f"open({str(dep_ran)!r}, 'w').close()\n".encode(),
            "dep_hook.pth": f"import os; open({str(pth_ran)!r}, 'w').close()\n".encode(),
        },
    )
    monkeypatch.chdir(tmp_path)
    started: list[list[str]] = []
    real_popen = subprocess.Popen

    class RecordingPopen(real_popen):
        def __init__(self, args, *a, **k):
            started.append([str(x) for x in ([args] if isinstance(args, (str, bytes)) else args)])
            super().__init__(args, *a, **k)

    monkeypatch.setattr(subprocess, "Popen", RecordingPopen)
    out = inst.install(sha=sha, mirror=mirror, slots=slots, wheels=wheels,
                       base_python=Path(sys.executable), owner_uid=os.getuid(), chain_from=tmp_path)
    monkeypatch.setattr(subprocess, "Popen", real_popen)
    assert out["wheel_pth_files"] == ["dep_hook.pth"]
    assert not pth_ran.exists() and not dep_ran.exists() and not app_ran.exists()
    assert started and all(cmd[0] == "git" for cmd in started), started
    slot = slots / sha
    subprocess.run([str(slot / "venv" / "bin" / "python"), "-c", "pass"], check=True, cwd=tmp_path)
    assert pth_ran.exists()


@E2E
def test_a_restrictive_umask_still_publishes_a_usable_slot(tmp_path, monkeypatch):
    """PR #212 finding 3: under root's umask 0077 every directory of the slot is
    still group- and other-traversable and every file group- and other-readable;
    the umask is restored."""
    sha, mirror, wheels, slots = _repo_with_one_dep(tmp_path)
    monkeypatch.chdir(tmp_path)
    old = os.umask(0o077)
    try:
        inst.install(sha=sha, mirror=mirror, slots=slots, wheels=wheels,
                     base_python=Path(sys.executable), owner_uid=os.getuid(), chain_from=tmp_path)
        assert os.umask(0o077) == 0o077
    finally:
        os.umask(old)
    slot = slots / sha
    for dirpath, dirnames, filenames in os.walk(slot):
        assert os.stat(dirpath).st_mode & 0o055 == 0o055, dirpath
        for name in filenames:
            if not os.path.islink(Path(dirpath, name)):
                assert os.stat(Path(dirpath, name)).st_mode & 0o044 == 0o044, Path(dirpath, name)
    inst.check_installed_slot(slot, sha, Path(sys.executable), os.getuid())


@E2E
def test_a_refused_install_publishes_nothing(tmp_path, monkeypatch):
    """PR #207 finding 8: a failure after extraction leaves no ``<sha>`` slot,
    and the same sha installs once the cause is fixed."""
    sha, mirror, wheels, slots = _repo_with_one_dep(tmp_path)
    monkeypatch.chdir(tmp_path)
    good = (wheels / "dep-1-py3-none-any.whl").read_bytes()
    (wheels / "dep-1-py3-none-any.whl").write_bytes(b"not the wheel")
    kw = dict(sha=sha, mirror=mirror, slots=slots, wheels=wheels, base_python=Path(sys.executable),
              owner_uid=os.getuid(), chain_from=tmp_path)
    with pytest.raises(inst.Refused, match="sha256"):
        inst.install(**kw)
    assert not (slots / sha).exists()
    assert all(p.name.startswith(inst.STAGING_PREFIX) for p in slots.iterdir())
    with pytest.raises(inst.Refused):
        inst.check_complete_slot(next(slots.iterdir()), sha, os.getuid())
    (wheels / "dep-1-py3-none-any.whl").write_bytes(good)
    inst.install(**kw)
    inst.check_complete_slot(slots / sha, sha, os.getuid())


@E2E
def test_a_mirror_whose_refs_cannot_be_listed_is_refused(tmp_path, monkeypatch):
    """PR #212 round 2 finding 1: an unlisted refs/heads is not taken as inspected."""
    _, mirror, _, _ = _repo_with_one_dep(tmp_path)
    (mirror / "refs" / "heads").mkdir(exist_ok=True)
    inst.check_mirror(mirror, os.getuid(), tmp_path)
    _failing_scandir(monkeypatch, mirror / "refs" / "heads")
    with pytest.raises(inst.Refused, match="cannot list"):
        inst.check_mirror(mirror, os.getuid(), tmp_path)


@E2E
def test_a_mirror_with_misfiled_refs_is_refused(tmp_path, monkeypatch):
    """PR #212 round 3 finding 1: a refs/heads the walk did not enter is not taken as inspected."""
    _, mirror, _, _ = _repo_with_one_dep(tmp_path)
    (mirror / "refs" / "heads").mkdir(exist_ok=True)
    inst.check_mirror(mirror, os.getuid(), tmp_path)
    _misclassifying_scandir(monkeypatch, mirror / "refs" / "heads")
    with pytest.raises(inst.Refused, match="did not enter"):
        inst.check_mirror(mirror, os.getuid(), tmp_path)


@E2E
def test_install_refuses_a_slots_directory_the_service_user_cannot_reach(tmp_path, monkeypatch):
    """PR #212 round 2 finding 2: nothing is published into an untraversable slots."""
    sha, mirror, wheels, slots = _repo_with_one_dep(tmp_path)
    monkeypatch.chdir(tmp_path)
    os.chmod(slots, 0o700)
    with pytest.raises(inst.Refused, match="not traversable by group and other"):
        inst.install(sha=sha, mirror=mirror, slots=slots, wheels=wheels,
                     base_python=Path(sys.executable), owner_uid=os.getuid(), chain_from=tmp_path)
    assert list(slots.iterdir()) == []


@E2E
def test_a_mirror_with_replacement_refs_is_refused(tmp_path):
    sha, mirror, _, _ = _repo_with_one_dep(tmp_path)
    subprocess.run(["git", f"--git-dir={mirror}", "update-ref", f"refs/replace/{sha}", sha],
                   check=True, capture_output=True)
    with pytest.raises(inst.Refused, match="refs/replace"):
        inst.check_mirror(mirror, os.getuid(), tmp_path)


def _chmod_ref_storage(mirror):
    packed = mirror / "packed-refs"
    os.chmod(packed if packed.exists() else mirror / "refs" / "heads" / "main", 0o666)


def _chmod_an_object(mirror):
    obj = next(p for p in (mirror / "objects").rglob("*") if p.is_file())
    os.chmod(obj, 0o664)


def _put(mirror, rel, text="x\n"):
    (mirror / rel).parent.mkdir(parents=True, exist_ok=True)
    (mirror / rel).write_text(text)


@E2E
@pytest.mark.parametrize(
    ("change", "match"),
    [
        (lambda m: os.chmod(m / "refs" / "heads", 0o777), "writable"),
        (_chmod_ref_storage, "writable"),
        (_chmod_an_object, "writable"),
        (lambda m: os.symlink(m / "HEAD", m / "refs" / "heads" / "evil"), "symlink"),
        (lambda m: _put(m, "objects/info/alternates", "/elsewhere/objects\n"), "alternates"),
        (lambda m: _put(m, "info/grafts"), "grafts"),
        (lambda m: _put(m, "shallow"), "shallow"),
        (lambda m: _put(m, "commondir", "/elsewhere\n"), "commondir"),
    ],
    ids=["writable-refs-heads", "writable-ref-storage", "writable-object", "symlinked-ref",
         "alternates", "grafts", "shallow", "commondir"],
)
def test_an_untrusted_mirror_is_refused(tmp_path, change, match):
    """PR #212 finding 2: the check covers refs and objects themselves, not only
    their top directories, and refuses indirections to other storage."""
    _, mirror, _, _ = _repo_with_one_dep(tmp_path)
    inst.check_mirror(mirror, os.getuid(), tmp_path)
    change(mirror)
    with pytest.raises(inst.Refused, match=match):
        inst.check_mirror(mirror, os.getuid(), tmp_path)


# --- CLI ---------------------------------------------------------------------


def test_installer_refuses_without_isolated_no_site():
    proc = subprocess.run(
        [sys.executable, str(OPS / "install_slot.py"), "switch", "--sha", SHA,
         "--slots", "/nonexistent", "--dropin", "/nonexistent"],
        capture_output=True, text=True,
    )
    assert proc.returncode == 2 and "-I -S" in proc.stderr


def test_the_cli_has_no_ownership_override():
    """PR #207 finding 20: the root-ownership policy is not a caller argument."""
    with pytest.raises(SystemExit):
        inst.main(["install", "--sha", SHA, "--mirror", "/m", "--slots", "/s", "--wheels", "/w",
                   "--expect-uid", "1000"])


def test_installer_and_generator_import_only_the_standard_library():
    """-I -S means no site-packages: everything either file imports must be stdlib."""
    proc = subprocess.run(
        [sys.executable, "-I", "-S", "-c",
         "import importlib.util,sys;"
         f"s=importlib.util.spec_from_file_location('m', {str(OPS / 'install_slot.py')!r});"
         "m=importlib.util.module_from_spec(s);s.loader.exec_module(m);m.gen();print('ok')"],
        capture_output=True, text=True,
    )
    assert proc.stdout.strip() == "ok", proc.stderr
