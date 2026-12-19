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

The installer (``install_slot.py``, added in a follow-up PR) re-derives the same package set with its
own, separately written code; the two share only test data
(``tests/data/service_user/``), never code (r9 §E7 3).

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
    # One to three numeric components only; the installer defines the same
    # set (PR #207 gate finding 13).
    if not re.fullmatch(r"\d+(\.\d+){0,2}", text):
        raise ManifestError(f"unsupported version literal in marker: {text!r}")
    parts = tuple(int(p) for p in text.split("."))
    return parts + (0,) * (3 - len(parts))


def marker_env(target: dict) -> dict[str, str]:
    impl = target["implementation"]
    if impl != "cpython":
        raise ManifestError(f"unsupported implementation: {impl!r}")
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
            a, b = _ver(env[var]), _ver(value)
            ok = {
                "==": a == b, "!=": a != b, "<": a < b,
                "<=": a <= b, ">": a > b, ">=": a >= b,
            }[op]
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
    by_name: dict[str, dict] = {}
    for pkg in lock["package"]:
        if pkg["name"] in by_name:
            raise ManifestError(f"package listed twice (forked resolution): {pkg['name']}")
        by_name[pkg["name"]] = pkg
    roots = [p for p in lock["package"] if "editable" in p.get("source", {})]
    if len(roots) != 1:
        raise ManifestError(f"expected one editable root package, found {len(roots)}")
    root = roots[0]
    env = marker_env(target)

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
            if "marker" in edge and not eval_marker(edge["marker"], env):
                continue
            name = edge["name"]
            if name not in by_name:
                raise ManifestError(f"dependency {name} is not in the lockfile")
            stack.append((name, None))
            for extra in edge.get("extra", []):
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
# --------------------------------------------------------------------------

_LEGACY = {"manylinux1": (2, 5), "manylinux2010": (2, 12), "manylinux2014": (2, 17)}


def _platforms(target: dict) -> list[str]:
    major, minor = (int(x) for x in target["glibc"].split("."))
    if major != 2:
        raise ManifestError("only glibc 2.x targets are supported")
    arch = target["machine"]
    return [f"manylinux_2_{m}_{arch}" for m in range(minor, 4, -1)]


def _canonical_platform(plat: str, arch: str) -> str:
    for legacy, (maj, mnr) in _LEGACY.items():
        if plat == f"{legacy}_{arch}":
            return f"manylinux_{maj}_{mnr}_{arch}"
    return plat


def ranked_tags(target: dict) -> list[tuple[str, str, str]]:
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


def wheel_tags(filename: str, arch: str) -> set[tuple[str, str, str]]:
    if not filename.endswith(".whl"):
        raise ManifestError(f"not a wheel: {filename}")
    parts = filename[:-4].split("-")
    if len(parts) not in (5, 6):
        raise ManifestError(f"malformed wheel filename: {filename}")
    py, abi, plat = parts[-3:]
    return {
        (p, a, _canonical_platform(pl, arch))
        for p in py.split(".")
        for a in abi.split(".")
        for pl in plat.split(".")
    }


def wheel_fits(filename: str, target: dict) -> bool:
    """True when at least one complete tag triple of ``filename`` is ranked."""
    rank = set(ranked_tags(target))
    return any(t in rank for t in wheel_tags(filename, target["machine"]))


def pick_wheel(pkg: dict, target: dict) -> dict:
    rank = {tag: i for i, tag in enumerate(ranked_tags(target))}
    best: list[tuple[int, dict]] = []
    for wheel in pkg.get("wheels", []):
        filename = wheel["url"].rsplit("/", 1)[1]
        ranks = [rank[t] for t in wheel_tags(filename, target["machine"]) if t in rank]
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
                "filename": wheel["url"].rsplit("/", 1)[1],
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
