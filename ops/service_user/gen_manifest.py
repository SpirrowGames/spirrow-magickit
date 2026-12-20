"""Generate the target-host wheel manifest from ``uv.lock`` (service-user r8 §E6, r9 §E7).

Design: spirrow-magickit/T-magickit-runs-as-dedicated-service-user, msg-3290
§E6 and msg-3292 §E7. The manifest is never edited by hand: CI regenerates it
on every PR and fails unless the result is byte-identical to the committed
file (``--check``).

This script does **not** resolve dependencies. It walks the dependency graph
uv already recorded in the lockfile, from the project's runtime dependencies
(no ``dev`` extra), keeps the edges whose environment marker holds for the
target in ``target.json``, and for each package picks the one recorded wheel
that ranks best for the target. A package with no compatible wheel, or with
two wheels tied for best, fails the run. So does any marker or lockfile shape
this file does not define (r9 §E7 3).

The installer (``install_slot.py``) applies these same rules by loading
this file from beside itself (msg-3414, msg-3415): it regenerates the manifest
from the slot's lockfile and target and requires the committed manifest to be
byte-identical. The shared cases in ``tests/data/service_user/`` are run
through both. Keep this file standard-library only: the installer runs it as
root under ``python -I -S`` (pinned by
``tests/unit/test_service_user_installer.py::test_installer_and_generator_import_only_the_standard_library``).

Usage::

    python ops/service_user/gen_manifest.py            # write manifest.json
    python ops/service_user/gen_manifest.py --check    # CI: compare, exit 1 on drift
"""

from __future__ import annotations

import argparse
import hashlib
import json
import re
import sys
import tomllib
from pathlib import Path
from urllib.parse import urlsplit

HERE = Path(__file__).resolve().parent
REPO = HERE.parent.parent
SCHEMA = 1


class ManifestError(Exception):
    pass


# --------------------------------------------------------------------------
# Environment markers: only the forms the current lockfile uses (r9 §E7 3).
# --------------------------------------------------------------------------

_CLAUSE = re.compile(r"^\s*([a-z_]+)\s*(==|!=|<=|>=|<|>)\s*'([^']*)'\s*$")
_STRING_VARS = {"sys_platform", "platform_python_implementation", "implementation_name"}
_VERSION_VARS = {"python_full_version"}


def _ver(text: str) -> tuple[int, ...]:
    # One to three numeric components only (PR #207 gate finding 13); the
    # installer uses this same function.
    if not re.fullmatch(r"\d+(\.\d+){0,2}", text):
        raise ManifestError(f"unsupported version literal in marker: {text!r}")
    parts = tuple(int(p) for p in text.split("."))
    return parts + (0,) * (3 - len(parts))


_TARGET_KEYS = {"abi", "glibc", "implementation", "machine", "python_full_version", "sys_platform"}


def check_target(target: dict) -> None:
    """Refuse a target whose facts describe no single host (PR #208 finding 2).

    The generator ranks wheels for CPython on glibc Linux only, so
    ``sys_platform`` must be ``linux``, and the ABI must be the one of the
    major.minor in ``python_full_version`` -- otherwise markers would be
    evaluated for one interpreter and native wheels picked for another.
    """
    if set(target) != _TARGET_KEYS:
        raise ManifestError(f"target keys must be exactly {sorted(_TARGET_KEYS)}")
    if target["implementation"] != "cpython":
        raise ManifestError(f"unsupported implementation: {target['implementation']!r}")
    if target["sys_platform"] != "linux":
        raise ManifestError(f"unsupported sys_platform: {target['sys_platform']!r}")
    # Every fact is a string: a JSON number (``"glibc": 2.39``) is refused
    # here, not left to crash later (PR #208 round 2 finding 2).
    for key in sorted(_TARGET_KEYS):
        if not isinstance(target[key], str):
            raise ManifestError(f"target {key} must be a string: {target[key]!r}")
    m = re.fullmatch(r"3\.(\d+)\.\d+", target["python_full_version"])
    if not m:
        raise ManifestError(f"unsupported python_full_version: {target['python_full_version']!r}")
    if target["abi"] != f"cp3{m.group(1)}":
        raise ManifestError(
            f"abi {target['abi']!r} is not the ABI of Python {target['python_full_version']}"
        )
    if not re.fullmatch(r"\d+\.\d+", target["glibc"]):
        raise ManifestError(f"unsupported glibc: {target['glibc']!r}")
    if target["machine"] not in _MANYLINUX_FLOOR:
        raise ManifestError(f"unsupported machine: {target['machine']!r}")


_REQ_PY_CLAUSE = re.compile(r"^\s*(==|!=|<=|>=|<|>)\s*(\d+(?:\.\d+){0,2})\s*$")


def check_requires_python(spec: object, target: dict) -> None:
    """The lockfile's ``requires-python`` must hold for the target (finding 1).

    uv resolves only inside that range, so a target outside it may need
    packages uv never recorded; no marker evaluation can recover them.
    Defined form: comma-separated ``<op> <1-3 numeric components>`` clauses.
    """
    if not isinstance(spec, str) or not spec.strip():
        raise ManifestError(f"lockfile requires-python missing or not a string: {spec!r}")
    have = _ver(target["python_full_version"])
    for clause in spec.split(","):
        m = _REQ_PY_CLAUSE.match(clause)
        if not m:
            raise ManifestError(f"unsupported requires-python clause: {clause!r}")
        op, want = m.group(1), _ver(m.group(2))
        if not _compare(have, op, want):
            raise ManifestError(
                f"target Python {target['python_full_version']} is outside requires-python {spec!r}"
            )


def _compare(a: tuple[int, ...], op: str, b: tuple[int, ...]) -> bool:
    return {
        "==": a == b, "!=": a != b, "<": a < b,
        "<=": a <= b, ">": a > b, ">=": a >= b,
    }[op]


def marker_env(target: dict) -> dict[str, str]:
    check_target(target)
    return {
        "sys_platform": target["sys_platform"],
        "platform_python_implementation": "CPython",
        "implementation_name": "cpython",
        "python_full_version": target["python_full_version"],
    }


def eval_marker(marker: str, env: dict[str, str]) -> bool:
    if " or " in marker or "(" in marker or ")" in marker:
        raise ManifestError(f"unsupported marker: {marker!r}")
    result = True
    for clause in marker.split(" and "):
        m = _CLAUSE.match(clause)
        if not m:
            raise ManifestError(f"unsupported marker clause: {clause!r}")
        var, op, value = m.groups()
        if var in _STRING_VARS:
            if op not in ("==", "!="):
                raise ManifestError(f"unsupported operator for {var}: {op}")
            ok = (env[var] == value) == (op == "==")
        elif var in _VERSION_VARS:
            ok = _compare(_ver(env[var]), op, _ver(value))
        else:
            raise ManifestError(f"unsupported marker variable: {var!r}")
        # Keep going after a false clause: every clause is validated, so an
        # undefined clause is refused whatever precedes it (finding 13).
        result = result and ok
    return result


# --------------------------------------------------------------------------
# The runtime package set.
# --------------------------------------------------------------------------

_DEP_KEYS = {"name", "marker", "extra"}


def runtime_packages(lock: dict, target: dict) -> dict[str, dict]:
    """Packages reachable from the project's runtime deps under ``target``."""
    if lock.get("version") != 1:
        raise ManifestError(f"unsupported lockfile version: {lock.get('version')!r}")
    env = marker_env(target)
    check_requires_python(lock.get("requires-python"), target)
    by_name: dict[str, dict] = {}
    for pkg in lock["package"]:
        if pkg["name"] in by_name:
            raise ManifestError(f"package listed twice (forked resolution): {pkg['name']}")
        by_name[pkg["name"]] = pkg
    roots = [p for p in lock["package"] if "editable" in p.get("source", {})]
    if len(roots) != 1:
        raise ManifestError(f"expected one editable root package, found {len(roots)}")
    root = roots[0]

    selected: dict[str, dict] = {}
    seen: set[tuple[str, str | None]] = set()
    stack: list[tuple[str, str | None]] = []

    def edges(pkg: dict, extra: str | None) -> list[dict]:
        if extra is None:
            return pkg.get("dependencies", [])
        opt = pkg.get("optional-dependencies", {})
        if extra not in opt:
            raise ManifestError(f"{pkg['name']} has no extra {extra!r}")
        return opt[extra]

    def follow(edge_list: list[dict]) -> None:
        for edge in edge_list:
            unknown = set(edge) - _DEP_KEYS
            if unknown:
                raise ManifestError(f"unsupported dependency keys {sorted(unknown)}")
            name = edge.get("name")
            if not isinstance(name, str) or not name:
                raise ManifestError(f"dependency name must be a nonempty string: {name!r}")
            if "marker" in edge and not isinstance(edge["marker"], str):
                raise ManifestError(f"{name}: marker must be a string")
            # uv writes ``extra`` as a nonempty array of nonempty strings; a
            # bare string would otherwise be walked character by character
            # (PR #208 finding 6).
            extras = edge.get("extra", None)
            if extras is not None and (
                not isinstance(extras, list)
                or not extras
                or not all(isinstance(e, str) and e for e in extras)
            ):
                raise ManifestError(f"{name}: extra must be a nonempty list of nonempty strings")
            if "marker" in edge and not eval_marker(edge["marker"], env):
                continue
            if name not in by_name:
                raise ManifestError(f"dependency {name} is not in the lockfile")
            stack.append((name, None))
            for extra in extras or []:
                stack.append((name, extra))

    follow(root.get("dependencies", []))
    while stack:
        key = stack.pop()
        if key in seen:
            continue
        seen.add(key)
        pkg = by_name[key[0]]
        if "registry" not in pkg.get("source", {}):
            raise ManifestError(f"{pkg['name']}: only registry packages are supported")
        selected[pkg["name"]] = pkg
        follow(edges(pkg, key[1]))
    return selected


# --------------------------------------------------------------------------
# Wheel ranking: a fixed subset of packaging.tags.sys_tags() for CPython on
# glibc Linux. ``linux_<arch>`` and musllinux tags are never accepted.
#
# As in packaging.tags, a legacy alias (``manylinux2014_<arch>``) ranks
# directly after its PEP 600 tag (``manylinux_2_17_<arch>``), not level with
# it: two otherwise identical wheels tagged one each are not a tie (PR #208
# finding 7, pinned by
# tests/unit/test_service_user_manifest.py::test_pep600_tag_ranks_before_its_legacy_alias).
# --------------------------------------------------------------------------

# Per architecture, as in packaging.tags (PR #208 round 2 finding 1): the
# oldest glibc minor a manylinux tag exists for, and the legacy aliases the
# architecture has. manylinux1 and manylinux2010 were x86-only; AArch64
# starts at glibc 2.17 (manylinux2014). Pinned by
# tests/unit/test_service_user_manifest.py::test_aarch64_has_no_manylinux_tag_below_2_17.
_MANYLINUX_FLOOR = {"x86_64": 5, "aarch64": 17}
_LEGACY = {
    "x86_64": {5: "manylinux1", 12: "manylinux2010", 17: "manylinux2014"},
    "aarch64": {17: "manylinux2014"},
}


def _platforms(target: dict) -> list[str]:
    major, minor = (int(x) for x in target["glibc"].split("."))
    if major != 2:
        raise ManifestError("only glibc 2.x targets are supported")
    arch = target["machine"]
    legacy = _LEGACY[arch]
    plats: list[str] = []
    for m in range(minor, _MANYLINUX_FLOOR[arch] - 1, -1):
        plats.append(f"manylinux_2_{m}_{arch}")
        if m in legacy:
            plats.append(f"{legacy[m]}_{arch}")
    return plats


def ranked_tags(target: dict) -> list[tuple[str, str, str]]:
    check_target(target)
    abi = target["abi"]
    m = re.fullmatch(r"cp3(\d+)", abi)
    if not m:
        raise ManifestError(f"unsupported abi: {abi!r}")
    minor = int(m.group(1))
    plats = _platforms(target)
    tags: list[tuple[str, str, str]] = []
    tags += [(abi, abi, p) for p in plats]
    tags += [(abi, "abi3", p) for p in plats]
    tags += [(abi, "none", p) for p in plats]
    for v in range(minor - 1, 1, -1):
        tags += [(f"cp3{v}", "abi3", p) for p in plats]
    pys = [f"py3{minor}", "py3"] + [f"py3{v}" for v in range(minor - 1, -1, -1)]
    for py in pys:
        tags += [(py, "none", p) for p in plats]
    tags.append((abi, "none", "any"))
    for py in pys:
        tags.append((py, "none", "any"))
    return tags


def _wheel_parts(filename: str) -> list[str]:
    if not filename.endswith(".whl"):
        raise ManifestError(f"not a wheel: {filename}")
    parts = filename[:-4].split("-")
    if len(parts) not in (5, 6) or not all(parts):
        raise ManifestError(f"malformed wheel filename: {filename}")
    return parts


def wheel_tags(filename: str) -> set[tuple[str, str, str]]:
    py, abi, plat = _wheel_parts(filename)[-3:]
    return {(p, a, pl) for p in py.split(".") for a in abi.split(".") for pl in plat.split(".")}


def normalize_name(name: str) -> str:
    """PEP 503 name normalisation (``PyJWT`` and ``pyjwt`` are one name)."""
    return re.sub(r"[-_.]+", "-", name).lower()


def wheel_filename(url: str) -> str:
    """The wheel filename an HTTP GET of ``url`` fetches (round 2 finding 3).

    Taken from the URL *path*, so a query or fragment
    (``.../q-2-py3-none-any.whl#/p-1-py3-none-any.whl``) cannot supply a
    filename other than the one retrieved. Selection and rendering both use
    this one helper.

    ``url`` must be an absolute ``http`` or ``https`` URL with a hostname
    (round 3 finding 1): a bare filename or other relative reference would
    otherwise pass identity and ranking and reach the manifest as a URL no
    client can fetch without a base the manifest does not carry. An explicit
    port must be numeric and in range (round 4 finding 1): ``urlsplit``
    validates the port only when ``.port`` is read, so it is read here. Pinned
    by ``tests/unit/test_service_user_manifest.py::test_a_wheel_url_must_be_absolute_http``.
    """
    if not isinstance(url, str):
        raise ManifestError(f"wheel url is not a string: {url!r}")
    try:
        parts = urlsplit(url)
        host = parts.hostname
        parts.port  # noqa: B018 -- raises ValueError on a non-numeric or out-of-range port
    except ValueError as exc:
        raise ManifestError(f"unparseable wheel url {url!r}: {exc}") from exc
    if parts.scheme not in ("http", "https") or not host:
        raise ManifestError(f"wheel url is not an absolute http(s) URL with a host: {url!r}")
    return parts.path.rsplit("/", 1)[-1]


def wheel_is_for(filename: str, name: str, version: str) -> bool:
    """True when ``filename`` names distribution ``name`` at ``version`` (finding 3).

    The distribution is compared after PEP 503 normalisation; the version
    must be the lockfile's version string exactly (a wheel filename writes
    ``-`` in a version as ``_``, which is undone first).
    """
    parts = _wheel_parts(filename)
    return (
        normalize_name(parts[0]) == normalize_name(name)
        and parts[1].replace("_", "-") == version
    )


def wheel_fits(filename: str, target: dict) -> bool:
    """True when at least one complete tag triple of ``filename`` is ranked."""
    rank = set(ranked_tags(target))
    return any(t in rank for t in wheel_tags(filename))


def pick_wheel(pkg: dict, target: dict) -> dict:
    rank = {tag: i for i, tag in enumerate(ranked_tags(target))}
    best: list[tuple[int, dict]] = []
    for wheel in pkg.get("wheels", []):
        filename = wheel_filename(wheel["url"])
        if not wheel_is_for(filename, pkg["name"], pkg["version"]):
            raise ManifestError(f"{pkg['name']} {pkg['version']}: wheel {filename} is another distribution or version")
        ranks = [rank[t] for t in wheel_tags(filename) if t in rank]
        if ranks:
            best.append((min(ranks), wheel))
    if not best:
        raise ManifestError(f"{pkg['name']} {pkg['version']}: no wheel for the target")
    best.sort(key=lambda x: x[0])
    if len(best) > 1 and best[0][0] == best[1][0]:
        raise ManifestError(f"{pkg['name']} {pkg['version']}: two wheels tie for the target")
    return best[0][1]


def build_manifest(lock_bytes: bytes, target: dict) -> dict:
    lock = tomllib.loads(lock_bytes.decode("utf-8"))
    wheels = []
    for name, pkg in sorted(runtime_packages(lock, target).items()):
        wheel = pick_wheel(pkg, target)
        algo, _, digest = wheel["hash"].partition(":")
        if algo != "sha256" or not re.fullmatch(r"[0-9a-f]{64}", digest):
            raise ManifestError(f"{name}: unsupported wheel hash {wheel['hash']!r}")
        wheels.append(
            {
                "filename": wheel_filename(wheel["url"]),
                "name": name,
                "sha256": digest,
                "url": wheel["url"],
                "version": pkg["version"],
            }
        )
    return {
        "lockfile_sha256": hashlib.sha256(lock_bytes).hexdigest(),
        "schema": SCHEMA,
        "target": target,
        "wheels": wheels,
    }


def render(manifest: dict) -> str:
    return json.dumps(manifest, indent=2, sort_keys=True, ensure_ascii=True) + "\n"


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("--lock", type=Path, default=REPO / "uv.lock")
    ap.add_argument("--target", type=Path, default=HERE / "target.json")
    ap.add_argument("--out", type=Path, default=HERE / "manifest.json")
    ap.add_argument("--check", action="store_true", help="compare instead of writing")
    args = ap.parse_args(argv)
    try:
        target = json.loads(args.target.read_text(encoding="utf-8"))
        text = render(build_manifest(args.lock.read_bytes(), target))
    except ManifestError as exc:
        print(f"gen_manifest: {exc}", file=sys.stderr)
        return 2
    if args.check:
        current = args.out.read_bytes() if args.out.exists() else b""
        if current != text.encode("ascii"):
            print(f"gen_manifest: {args.out} is not what the lockfile generates", file=sys.stderr)
            return 1
        return 0
    args.out.write_bytes(text.encode("ascii"))
    return 0


if __name__ == "__main__":
    sys.exit(main())
