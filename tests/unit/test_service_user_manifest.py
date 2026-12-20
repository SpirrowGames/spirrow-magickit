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


@pytest.mark.parametrize("case", CASES["identity_cases"], ids=[c["filename"] for c in CASES["identity_cases"]])
def test_generator_on_the_shared_identity_cases(case):
    assert gen.wheel_is_for(case["filename"], case["name"], case["version"]) is case["ok"]


def test_a_wheel_of_another_distribution_or_version_is_refused():
    """PR #208 finding 3: the hash proves the bytes, not that they are p==1."""
    for other in ("q-2-py3-none-any.whl", "q-1-py3-none-any.whl", "p-2-py3-none-any.whl"):
        with pytest.raises(gen.ManifestError, match="another distribution or version"):
            gen.pick_wheel(_pkg(other), TARGET)


def test_a_normalised_distribution_name_is_accepted():
    pkg = {"name": "pyjwt", "version": "2.8.0",
           "wheels": [{"url": "https://x/PyJWT-2.8.0-py3-none-any.whl", "hash": "sha256:" + "a" * 64}]}
    assert gen.pick_wheel(pkg, TARGET)["url"].endswith("PyJWT-2.8.0-py3-none-any.whl")


@pytest.mark.parametrize(
    "change",
    [
        {"python_full_version": "3.13.0"},  # markers for 3.13, native wheels for cp312
        {"abi": "cp313"},
        {"sys_platform": "win32"},  # Windows markers, Linux platform tags
        {"implementation": "pypy"},
        {"machine": "riscv64"},
        {"glibc": "2"},
        {"glibc": 2.39},  # round 2 finding 2: a JSON number, not a string
        {"python_full_version": 3.12},
        {"python_full_version": "3.12"},
        {"extra_key": "x"},
    ],
)
def test_an_inconsistent_target_is_refused(change):
    """PR #208 finding 2: the target's facts must describe one host."""
    target = {**TARGET, **change}
    with pytest.raises(gen.ManifestError):
        gen.check_target(target)
    with pytest.raises(gen.ManifestError):
        gen.ranked_tags(target)
    with pytest.raises(gen.ManifestError):
        gen.marker_env(target)


def test_the_committed_target_is_consistent():
    gen.check_target(TARGET)


def test_pep600_tag_ranks_before_its_legacy_alias():
    """PR #208 finding 7: as in packaging.tags, not a tie."""
    w = gen.pick_wheel(
        _pkg("p-1-cp312-cp312-manylinux2014_x86_64.whl", "p-1-cp312-cp312-manylinux_2_17_x86_64.whl"),
        TARGET,
    )
    assert w["url"].endswith("manylinux_2_17_x86_64.whl")
    tags = gen.ranked_tags(TARGET)
    pep600 = tags.index(("cp312", "cp312", "manylinux_2_17_x86_64"))
    assert tags[pep600 + 1] == ("cp312", "cp312", "manylinux2014_x86_64")


AARCH64 = {**TARGET, "machine": "aarch64"}


@pytest.mark.parametrize(
    ("filename", "fits"),
    [
        ("p-1-cp312-cp312-manylinux1_aarch64.whl", False),
        ("p-1-cp312-cp312-manylinux2010_aarch64.whl", False),
        ("p-1-cp312-cp312-manylinux_2_12_aarch64.whl", False),
        ("p-1-cp312-cp312-manylinux_2_16_aarch64.whl", False),
        ("p-1-cp312-cp312-manylinux_2_17_aarch64.whl", True),
        ("p-1-cp312-cp312-manylinux2014_aarch64.whl", True),
        ("p-1-cp312-cp312-manylinux_2_28_aarch64.whl", True),
    ],
)
def test_aarch64_has_no_manylinux_tag_below_2_17(filename, fits):
    """PR #208 round 2 finding 1: AArch64's floor is glibc 2.17, as in packaging.tags."""
    assert gen.wheel_fits(filename, AARCH64) is fits


def test_aarch64_platform_list_matches_packaging_floor():
    plats = gen._platforms(AARCH64)
    assert plats[-2:] == ["manylinux_2_17_aarch64", "manylinux2014_aarch64"]
    assert not any(p.startswith(("manylinux1_", "manylinux2010_")) for p in plats)


def test_x86_64_keeps_its_legacy_aliases():
    plats = gen._platforms(TARGET)
    for alias in ("manylinux1_x86_64", "manylinux2010_x86_64", "manylinux2014_x86_64"):
        assert alias in plats
    assert plats[-2:] == ["manylinux_2_5_x86_64", "manylinux1_x86_64"]


@pytest.mark.parametrize(
    "url",
    [
        "https://example.invalid/q-2-py3-none-any.whl#/p-1-py3-none-any.whl",
        "https://example.invalid/q-2-py3-none-any.whl?x=/p-1-py3-none-any.whl",
    ],
)
def test_a_fragment_or_query_cannot_supply_the_filename(url):
    """PR #208 round 2 finding 3: identity is read from the URL path a GET fetches."""
    assert gen.wheel_filename(url) == "q-2-py3-none-any.whl"
    pkg = {"name": "p", "version": "1", "wheels": [{"url": url, "hash": "sha256:" + "a" * 64}]}
    with pytest.raises(gen.ManifestError, match="another distribution or version"):
        gen.pick_wheel(pkg, TARGET)


@pytest.mark.parametrize(
    "url",
    [
        "p-1-py3-none-any.whl",
        "/simple/p-1-py3-none-any.whl",
        "//files.example/p-1-py3-none-any.whl",
        "file:///srv/p-1-py3-none-any.whl",
        "ftp://files.example/p-1-py3-none-any.whl",
        "https:///p-1-py3-none-any.whl",
        "https://[::1/p-1-py3-none-any.whl",
        "https://files.example:invalid/p-1-py3-none-any.whl",
        "https://files.example:65536/p-1-py3-none-any.whl",
        "https://files.example:-1/p-1-py3-none-any.whl",
        None,
    ],
)
def test_a_wheel_url_must_be_absolute_http(url):
    """PR #208 round 3 finding 1: no relative, hostless, non-HTTP or unparseable URL."""
    with pytest.raises(gen.ManifestError):
        gen.wheel_filename(url)
    pkg = {"name": "p", "version": "1", "wheels": [{"url": url, "hash": "sha256:" + "a" * 64}]}
    with pytest.raises(gen.ManifestError):
        gen.pick_wheel(pkg, TARGET)


@pytest.mark.parametrize(
    "url",
    ["https://files.example/p-1-py3-none-any.whl", "http://files.example:8080/a/p-1-py3-none-any.whl"],
)
def test_an_absolute_http_wheel_url_is_accepted(url):
    assert gen.wheel_filename(url) == "p-1-py3-none-any.whl"


def test_the_rendered_filename_comes_from_the_url_path():
    lock = (
        'version = 1\nrequires-python = ">=3.11"\n\n[[package]]\nname = "app"\nversion = "0"\n'
        'source = { editable = "." }\ndependencies = [{ name = "p" }]\n\n[[package]]\nname = "p"\n'
        'version = "1"\nsource = { registry = "r" }\n'
        'wheels = [{ url = "https://x/p-1-py3-none-any.whl#frag", hash = "sha256:' + "a" * 64 + '" }]\n'
    )
    m = gen.build_manifest(lock.encode(), TARGET)
    assert m["wheels"][0]["filename"] == "p-1-py3-none-any.whl"
