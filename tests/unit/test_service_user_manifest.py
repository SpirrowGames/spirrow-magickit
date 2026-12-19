"""Manifest generator and installer checks (T-magickit-runs-as-dedicated-service-user r6 §E4 - r9 §E7)."""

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
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parents[2]
OPS = REPO / "ops" / "service_user"
CASES = json.loads((REPO / "tests/data/service_user/package_set_cases.json").read_text(encoding="utf-8"))


def _load(name: str):
    spec = importlib.util.spec_from_file_location(f"_svcuser_{name}", OPS / f"{name}.py")
    mod = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = mod
    spec.loader.exec_module(mod)
    return mod


gen = _load("gen_manifest")
inst = _load("install_slot")
TARGET = json.loads((OPS / "target.json").read_text(encoding="utf-8"))


# --- shared cases: both implementations agree (r9 §E7 3) -------------------


@pytest.mark.parametrize("case", CASES["cases"], ids=[c["name"] for c in CASES["cases"]])
def test_generator_and_installer_agree_on_the_shared_cases(case):
    lock = tomllib.loads(case["lock"])
    target = CASES["target"]
    if case["expect"] == "error":
        with pytest.raises(gen.ManifestError):
            gen.runtime_packages(lock, target)
        with pytest.raises(inst.Refused):
            inst.lock_package_set(lock, target)
    else:
        assert sorted(gen.runtime_packages(lock, target)) == case["expect"]
        assert sorted(inst.lock_package_set(lock, target)) == case["expect"]


def test_generator_and_installer_agree_on_the_real_lockfile():
    lock = tomllib.loads((REPO / "uv.lock").read_text(encoding="utf-8"))
    a = set(gen.runtime_packages(lock, TARGET))
    b = set(inst.lock_package_set(lock, TARGET))
    assert a == b
    assert {"fastapi", "uvicorn", "uvloop", "pydantic-core"} <= a
    assert not a & {"pytest", "ruff", "mypy", "colorama", "pywin32"}


# --- the committed manifest -------------------------------------------------


def test_committed_manifest_is_what_the_lockfile_generates():
    """The same check CI runs on every PR (r9 §E7 1)."""
    assert gen.main(["--check"]) == 0


def test_installer_accepts_the_committed_manifest():
    manifest = json.loads((OPS / "manifest.json").read_text(encoding="utf-8"))
    inst.check_manifest_against_lock(manifest, (REPO / "uv.lock").read_bytes())
    for w in manifest["wheels"]:
        assert inst.wheel_fits(w["filename"], manifest["target"]), w["filename"]


def test_generator_check_fails_on_drift(tmp_path):
    out = tmp_path / "manifest.json"
    out.write_text("{}\n")
    assert gen.main(["--check", "--out", str(out)]) == 1


def _manifest():
    return json.loads((OPS / "manifest.json").read_text(encoding="utf-8"))


LOCK = (REPO / "uv.lock").read_bytes()


def test_installer_refuses_a_stale_version():
    m = _manifest()
    m["wheels"][0]["version"] = "0.0.0"
    with pytest.raises(inst.Refused, match="version"):
        inst.check_manifest_against_lock(m, LOCK)


def test_installer_refuses_a_hash_not_in_the_lockfile():
    m = _manifest()
    m["wheels"][0]["sha256"] = "0" * 64
    with pytest.raises(inst.Refused, match="not in the lockfile"):
        inst.check_manifest_against_lock(m, LOCK)


def test_installer_refuses_a_missing_or_extra_package():
    m = _manifest()
    m["wheels"].pop()
    with pytest.raises(inst.Refused, match="missing="):
        inst.check_manifest_against_lock(m, LOCK)
    m = _manifest()
    m["wheels"].append(dict(m["wheels"][0], name="intruder"))
    with pytest.raises(inst.Refused):
        inst.check_manifest_against_lock(m, LOCK)


def test_installer_refuses_a_manifest_from_another_lockfile():
    with pytest.raises(inst.Refused, match="not generated from this lockfile"):
        inst.check_manifest_against_lock(_manifest(), LOCK + b"\n")


# --- wheel selection (r8 §E6 1) ---------------------------------------------


def _pkg(*filenames):
    return {
        "name": "p",
        "version": "1",
        "wheels": [{"url": f"https://x/{f}", "hash": "sha256:" + "a" * 64} for f in filenames],
    }


def test_exact_abi_beats_abi3_and_pure():
    w = gen.pick_wheel(
        _pkg("p-1-py3-none-any.whl", "p-1-cp38-abi3-manylinux_2_17_x86_64.whl",
             "p-1-cp312-cp312-manylinux_2_17_x86_64.whl"),
        TARGET,
    )
    assert w["url"].endswith("cp312-cp312-manylinux_2_17_x86_64.whl")


def test_wrong_python_or_too_new_glibc_or_musl_is_no_wheel():
    with pytest.raises(gen.ManifestError, match="no wheel"):
        gen.pick_wheel(
            _pkg("p-1-cp311-cp311-manylinux_2_17_x86_64.whl",
                 "p-1-cp312-cp312-manylinux_2_40_x86_64.whl",
                 "p-1-cp312-cp312-musllinux_1_2_x86_64.whl",
                 "p-1-cp312-cp312-linux_x86_64.whl",
                 "p-1-cp312-cp312-manylinux_2_17_aarch64.whl"),
            TARGET,
        )


def test_two_wheels_tied_for_best_fail():
    with pytest.raises(gen.ManifestError, match="tie"):
        gen.pick_wheel(_pkg("p-1-py3-none-any.whl", "p-1-1-py3-none-any.whl"), TARGET)


def test_installer_tag_check():
    assert inst.wheel_fits("p-1-cp312-cp312-manylinux2014_x86_64.whl", TARGET)
    assert inst.wheel_fits("p-1-py2.py3-none-any.whl", TARGET)
    assert not inst.wheel_fits("p-1-cp311-cp311-manylinux_2_17_x86_64.whl", TARGET)
    assert not inst.wheel_fits("p-1-cp312-cp312-manylinux_2_40_x86_64.whl", TARGET)
    assert not inst.wheel_fits("p-1-cp313-abi3-manylinux_2_17_x86_64.whl", TARGET)


def test_interpreter_must_match_the_target():
    good = {**TARGET, "glibc": "2.39"}
    inst.check_interpreter(TARGET, good)
    inst.check_interpreter(TARGET, {**good, "glibc": "2.40"})
    for key, bad in [("python_full_version", "3.12.4"), ("abi", "cp311"), ("machine", "aarch64")]:
        with pytest.raises(inst.Refused, match=key):
            inst.check_interpreter(TARGET, {**good, key: bad})
    with pytest.raises(inst.Refused, match="glibc"):
        inst.check_interpreter(TARGET, {**good, "glibc": "2.35"})


# --- wheel acceptance, collisions, re-verification (r6 §E4 3-4, r7 §E5 3) ---


def _digest(data: bytes) -> str:
    return "sha256=" + base64.urlsafe_b64encode(hashlib.sha256(data).digest()).rstrip(b"=").decode()


def make_wheel(
    files: dict[str, bytes], *, dist="p-1", record_extra=None, symlink=None, recorded=None
) -> bytes:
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
            info.external_attr = (0o120777 << 16)
            zf.writestr(info, b"target")
        zf.writestr(record_name, "\n".join(rows) + "\n")
    return buf.getvalue()


def _write(tmp_path, data: bytes, name="p-1-py3-none-any.whl"):
    p = tmp_path / name
    p.write_bytes(data)
    return p, hashlib.sha256(data).hexdigest()


def test_a_clean_wheel_is_accepted(tmp_path):
    p, h = _write(tmp_path, make_wheel({"p/__init__.py": b"x = 1\n"}))
    files = inst.read_wheel(p, h)
    assert set(files) == {"p/__init__.py", "p-1.dist-info/RECORD"}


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
    data = make_wheel({"p/__init__.py": b"x = 2\n"}, recorded={"p/__init__.py": b"x = 1\n"})
    p, h = _write(tmp_path, data)
    with pytest.raises(inst.Refused, match="does not match RECORD"):
        inst.read_wheel(p, h)


def test_a_wheel_with_the_wrong_sha256_is_refused(tmp_path):
    p, _ = _write(tmp_path, make_wheel({"p/__init__.py": b""}))
    with pytest.raises(inst.Refused, match="sha256"):
        inst.read_wheel(p, "0" * 64)


def test_two_wheels_placing_the_same_file_are_refused():
    a = {"shared/m.py": (b"a", False)}
    b = {"shared/m.py": (b"b", False)}
    with pytest.raises(inst.Refused, match="placed by both"):
        inst.plan_site_packages({"a.whl": a, "b.whl": b}, "/slot/src/src\n")


def test_a_wheel_file_named_like_the_installer_pth_is_refused():
    with pytest.raises(inst.Refused, match="placed by both"):
        inst.plan_site_packages({"a.whl": {inst.PTH_NAME: (b"x", False)}}, "/s\n")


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


# --- r7 §F5 judgement ---------------------------------------------------------

SHA = "a" * 40


def _judge(**over):
    kw = dict(main_pid=10, before="1", after="1", dropin_revision=SHA, expected_sha=SHA)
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
        {"after": "2"},
        {"health": {"revision": "b" * 40}},          # old slot still answering
        {"dropin_revision": "b" * 40},
        {"expected_sha": "b" * 40},
        {"health": {"module_path": None}},
    ],
)
def test_judge_fails_on_any_single_mismatch(over):
    assert _judge(**over)


def test_dropin_names_the_slot_interpreter_in_isolated_mode():
    text = inst.dropin_text(Path("/opt/s") / SHA, "spirrow-magickit")
    assert f"ExecStart=/opt/s/{SHA}/venv/bin/python -I -m magickit.main" in text.replace("\\", "/")
    assert "User=spirrow-magickit" in text


# --- end to end on POSIX (CI) -------------------------------------------------


@pytest.mark.skipif(os.name != "posix" or shutil.which("git") is None, reason="needs POSIX + git")
def test_install_end_to_end_without_running_slot_code(tmp_path):
    src = tmp_path / "work"
    (src / "src" / "magickit").mkdir(parents=True)
    (src / "src" / "magickit" / "__init__.py").write_text("")
    wheel = make_wheel({"dep/__init__.py": b"V = 1\n"}, dist="dep-1")
    lock = (
        'version = 1\n\n[[package]]\nname = "app"\nversion = "0"\nsource = { editable = "." }\n'
        'dependencies = [{ name = "dep" }]\n\n[[package]]\nname = "dep"\nversion = "1"\n'
        'source = { registry = "r" }\nwheels = [{ url = "https://x/dep-1-py3-none-any.whl", '
        f'hash = "sha256:{hashlib.sha256(wheel).hexdigest()}" }}]\n'
    )
    (src / "uv.lock").write_text(lock)
    v = sys.version_info
    target = {
        "abi": f"cp{v.major}{v.minor}",
        "glibc": inst._running_identity()["glibc"] or "2.17",
        "implementation": "cpython",
        "machine": inst._running_identity()["machine"],
        "python_full_version": f"{v.major}.{v.minor}.{v.micro}",
        "sys_platform": sys.platform,
    }
    (src / "ops" / "service_user").mkdir(parents=True)
    (src / "ops" / "service_user" / "target.json").write_text(json.dumps(target))
    manifest = gen.build_manifest(lock.encode(), target)
    (src / "ops" / "service_user" / "manifest.json").write_text(gen.render(manifest))

    def git(*a, cwd=src):
        subprocess.run(["git", *a], cwd=cwd, check=True, capture_output=True)

    git("init", "-q", "-b", "main")
    git("-c", "user.email=t@t", "-c", "user.name=t", "add", ".")
    git("-c", "user.email=t@t", "-c", "user.name=t", "commit", "-qm", "x")
    sha = subprocess.run(["git", "rev-parse", "HEAD"], cwd=src, capture_output=True, text=True).stdout.strip()
    mirror = tmp_path / "mirror.git"
    git("clone", "-q", "--bare", str(src), str(mirror), cwd=tmp_path)
    wheels = tmp_path / "wheels"
    wheels.mkdir()
    (wheels / "dep-1-py3-none-any.whl").write_bytes(wheel)
    slots = tmp_path / "slots"
    slots.mkdir()

    proc = subprocess.run(
        [sys.executable, "-I", "-S", str(OPS / "install_slot.py"), "install", "--sha", sha,
         "--mirror", str(mirror), "--slots", str(slots), "--wheels", str(wheels),
         "--expect-uid", str(os.getuid())],
        cwd=str(tmp_path), capture_output=True, text=True,
    )
    assert proc.returncode == 0, proc.stderr
    slot = slots / sha
    assert (slot / "REVISION").read_text().strip() == sha
    site = next((slot / "venv" / "lib").glob("python*/site-packages"))
    assert sorted(p.name for p in site.iterdir()) == ["dep", "dep-1.dist-info", inst.PTH_NAME]
    assert (site / inst.PTH_NAME).read_text().strip() == str(slot / "src" / "src")
    assert sorted(p.name for p in (slot / "venv" / "bin").iterdir()) == ["python"]
    assert "include-system-site-packages = false" in (slot / "venv" / "pyvenv.cfg").read_text()

    again = subprocess.run(
        [sys.executable, "-I", "-S", str(OPS / "install_slot.py"), "install", "--sha", sha,
         "--mirror", str(mirror), "--slots", str(slots), "--wheels", str(wheels),
         "--expect-uid", str(os.getuid())],
        cwd=str(tmp_path), capture_output=True, text=True,
    )
    assert again.returncode == 2 and "never rewritten" in again.stderr


def test_installer_refuses_without_isolated_no_site():
    proc = subprocess.run(
        [sys.executable, str(OPS / "install_slot.py"), "switch", "--sha", SHA,
         "--slots", "/nonexistent", "--dropin", "/nonexistent"],
        capture_output=True, text=True,
    )
    assert proc.returncode == 2 and "-I -S" in proc.stderr


def test_installer_imports_only_the_standard_library():
    """-I -S means no site-packages: everything it imports must be stdlib."""
    proc = subprocess.run(
        [sys.executable, "-I", "-S", "-c",
         "import importlib.util,sys;"
         f"s=importlib.util.spec_from_file_location('m', {str(OPS / 'install_slot.py')!r});"
         "m=importlib.util.module_from_spec(s);s.loader.exec_module(m);print('ok')"],
        capture_output=True, text=True,
    )
    assert proc.stdout.strip() == "ok", proc.stderr


