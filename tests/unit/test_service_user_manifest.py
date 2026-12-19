"""Manifest generator checks (T-magickit-runs-as-dedicated-service-user r8 §E6, r9 §E7).

The installer and the tests that hold it to the same shared cases arrive in a
follow-up PR (the original PR #207 was split for size); the shared cases in
``tests/data/service_user/package_set_cases.json`` are checked here against
the generator alone.
"""

from __future__ import annotations

import importlib.util
import json
import sys
import tomllib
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
TARGET = json.loads((OPS / "target.json").read_text(encoding="utf-8"))


@pytest.mark.parametrize("case", CASES["cases"], ids=[c["name"] for c in CASES["cases"]])
def test_generator_on_the_shared_package_set_cases(case):
    lock = tomllib.loads(case["lock"])
    if case["expect"] == "error":
        with pytest.raises(gen.ManifestError):
            gen.runtime_packages(lock, CASES["target"])
    else:
        assert sorted(gen.runtime_packages(lock, CASES["target"])) == case["expect"]


@pytest.mark.parametrize("case", CASES["tag_cases"], ids=[c["filename"] for c in CASES["tag_cases"]])
def test_generator_on_the_shared_tag_cases(case):
    assert gen.wheel_fits(case["filename"], CASES["target"]) is case["fits"]


def test_generator_on_the_real_lockfile():
    lock = tomllib.loads((REPO / "uv.lock").read_text(encoding="utf-8"))
    a = set(gen.runtime_packages(lock, TARGET))
    assert {"fastapi", "uvicorn", "uvloop", "pydantic-core"} <= a
    assert not a & {"pytest", "ruff", "mypy", "colorama", "pywin32"}


def test_committed_manifest_is_what_the_lockfile_generates():
    """The always-on regeneration check (r9 §E7 1): the gate runs on every PR."""
    assert gen.main(["--check"]) == 0


def test_generator_check_fails_on_drift(tmp_path):
    out = tmp_path / "manifest.json"
    out.write_text("{}\n")
    assert gen.main(["--check", "--out", str(out)]) == 1


def test_every_manifest_wheel_fits_the_target():
    manifest = json.loads((OPS / "manifest.json").read_text(encoding="utf-8"))
    assert manifest["target"] == TARGET
    for w in manifest["wheels"]:
        assert gen.wheel_fits(w["filename"], TARGET), w["filename"]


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
