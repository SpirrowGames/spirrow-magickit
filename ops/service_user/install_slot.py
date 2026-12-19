"""Install one Magickit slot as root, without running any code from it.

Design: spirrow-magickit/T-magickit-runs-as-dedicated-service-user --
r5 §E''' (msg-3284) 1, 4, 5, 6; r6 §E4 (msg-3286); r7 §E5 2-3 (msg-3288);
r8 §E6 3 (msg-3290); r9 §E7 3 (msg-3292); r7 §F5 for ``verify``.

Only Takahito runs this (ADR-2026-10-22-24), from a reviewed copy placed in
``/usr/local/sbin`` (never from a checkout ``sgadmin`` can write), with the
root-owned base python in isolated, no-site mode::

    /usr/bin/python3.12 -I -S /usr/local/sbin/magickit-install-slot install \
        --sha <40-hex merge commit> --mirror /srv/git/spirrow-magickit.git \
        --slots /opt/spirrow-magickit/slots --wheels /var/cache/magickit-wheels/<sha>

Execution boundary (r6 §E4 1, Einstein's DECIDED [security-tighten] in
msg-3287): the Python work runs only in this interpreter, with ``-I -S`` so
neither site-packages nor any ``.pth`` file is processed, and with a cwd
outside the slot. This file never starts the slot's interpreter: the first
start of that interpreter is the service itself, under the dedicated uid.
Besides itself, it runs only ``git`` (archive / ls-tree / merge-base) and,
in ``switch``/``verify``, ``systemctl``.

This module shares **no code** with ``gen_manifest.py``; the package-set
derivation below is a second, separately written implementation, and the two
are held together only by the shared cases in ``tests/data/service_user/``
(r9 §E7 3).
"""

from __future__ import annotations

import argparse
import base64
import csv
import hashlib
import io
import json
import os
import platform
import re
import stat
import subprocess
import sys
import tarfile
import tomllib
import urllib.request
import zipfile
from pathlib import Path, PurePosixPath

SHA_RE = re.compile(r"[0-9a-f]{40}")
PTH_NAME = "magickit-src.pth"
IMPORT_ROOT = PurePosixPath("src") / "src"  # = magickit.runtime_identity.IMPORT_ROOT_IN_SLOT
MANIFEST = PurePosixPath("ops/service_user/manifest.json")
LOCKFILE = PurePosixPath("uv.lock")


class Refused(Exception):
    """The installer refuses; nothing after the failing step runs."""


# ===========================================================================
# Package set from the lockfile (independent of gen_manifest.py).
# ===========================================================================

_OPS = ("<=", ">=", "==", "!=", "<", ">")


def _version_tuple(v: str) -> tuple[int, int, int]:
    pieces = v.split(".")
    if not pieces or not all(p.isdigit() for p in pieces) or len(pieces) > 3:
        raise Refused(f"marker version not understood: {v!r}")
    nums = [int(p) for p in pieces] + [0, 0, 0]
    return nums[0], nums[1], nums[2]


def _marker_holds(marker: str, target: dict) -> bool:
    if target.get("implementation") != "cpython":
        raise Refused("target implementation must be cpython")
    values = {
        "sys_platform": target["sys_platform"],
        "platform_python_implementation": "CPython",
        "implementation_name": "cpython",
    }
    tokens = marker.split(" and ")
    if any(w in marker for w in (" or ", "(", ")", '"')):
        raise Refused(f"marker not understood: {marker!r}")
    for token in tokens:
        token = token.strip()
        op = next((o for o in _OPS if f" {o} " in token), None)
        if op is None:
            raise Refused(f"marker clause not understood: {token!r}")
        left, right = (s.strip() for s in token.split(f" {op} ", 1))
        if not (len(right) >= 2 and right[0] == right[-1] == "'"):
            raise Refused(f"marker literal not understood: {token!r}")
        literal = right[1:-1]
        if left == "python_full_version":
            have, want = _version_tuple(target["python_full_version"]), _version_tuple(literal)
            truth = {
                "<": have < want, "<=": have <= want, ">": have > want,
                ">=": have >= want, "==": have == want, "!=": have != want,
            }[op]
        elif left in values and op in ("==", "!="):
            truth = (values[left] == literal) if op == "==" else (values[left] != literal)
        else:
            raise Refused(f"marker clause not understood: {token!r}")
        if not truth:
            return False
    return True


def lock_package_set(lock: dict, target: dict) -> dict[str, dict]:
    """name -> lock entry, for everything the runtime needs on ``target``."""
    if lock.get("version") != 1:
        raise Refused("lockfile version is not 1")
    index: dict[str, dict] = {}
    for entry in lock.get("package", []):
        if entry["name"] in index:
            raise Refused(f"lockfile lists {entry['name']} twice")
        index[entry["name"]] = entry
    editable = [e for e in index.values() if "editable" in e.get("source", {})]
    if len(editable) != 1:
        raise Refused("lockfile must have exactly one editable (project) entry")

    wanted: dict[str, dict] = {}
    queue: list[tuple[str, str | None]] = []
    done: set[tuple[str, str | None]] = set()

    def enqueue(deps: list[dict]) -> None:
        for dep in deps:
            if not set(dep) <= {"name", "marker", "extra"}:
                raise Refused(f"dependency entry not understood: {sorted(dep)}")
            if "marker" in dep and not _marker_holds(dep["marker"], target):
                continue
            if dep["name"] not in index:
                raise Refused(f"{dep['name']} missing from lockfile")
            queue.append((dep["name"], None))
            queue.extend((dep["name"], x) for x in dep.get("extra", []))

    enqueue(editable[0].get("dependencies", []))
    while queue:
        name, extra = queue.pop(0)
        if (name, extra) in done:
            continue
        done.add((name, extra))
        entry = index[name]
        if "registry" not in entry.get("source", {}):
            raise Refused(f"{name} is not a registry package")
        wanted[name] = entry
        if extra is None:
            enqueue(entry.get("dependencies", []))
        else:
            groups = entry.get("optional-dependencies", {})
            if extra not in groups:
                raise Refused(f"{name} has no extra {extra!r}")
            enqueue(groups[extra])
    return wanted


def check_manifest_against_lock(manifest: dict, lock_bytes: bytes) -> None:
    """r8 §E6 3: name, version and sha256 in the lockfile; set equality."""
    if manifest.get("schema") != 1:
        raise Refused("manifest schema is not 1")
    if manifest.get("lockfile_sha256") != hashlib.sha256(lock_bytes).hexdigest():
        raise Refused("manifest was not generated from this lockfile")
    lock = tomllib.loads(lock_bytes.decode("utf-8"))
    expected = lock_package_set(lock, manifest["target"])
    listed = {w["name"] for w in manifest["wheels"]}
    if len(listed) != len(manifest["wheels"]):
        raise Refused("manifest lists a package twice")
    if listed != set(expected):
        missing = sorted(set(expected) - listed)
        extra = sorted(listed - set(expected))
        raise Refused(f"manifest/lockfile package sets differ: missing={missing} extra={extra}")
    for w in manifest["wheels"]:
        entry = expected[w["name"]]
        if entry["version"] != w["version"]:
            raise Refused(f"{w['name']}: manifest version {w['version']} != lockfile")
        if not any(
            lw["hash"] == f"sha256:{w['sha256']}" and lw["url"].rsplit("/", 1)[1] == w["filename"]
            for lw in entry.get("wheels", [])
        ):
            raise Refused(f"{w['name']}: {w['filename']} with that sha256 is not in the lockfile")


# ===========================================================================
# Interpreter and wheel-tag compatibility (r7 §E5 2).
# ===========================================================================


def _running_identity() -> dict:
    v = sys.version_info
    glibc = os.confstr("CS_GNU_LIBC_VERSION") if hasattr(os, "confstr") else None
    return {
        "implementation": sys.implementation.name,
        "python_full_version": f"{v.major}.{v.minor}.{v.micro}",
        "abi": f"cp{v.major}{v.minor}",
        "machine": platform.machine(),
        "sys_platform": sys.platform,
        "glibc": (glibc or "").replace("glibc ", ""),
    }


def check_interpreter(target: dict, running: dict | None = None) -> None:
    running = running or _running_identity()
    for key in ("implementation", "python_full_version", "abi", "machine", "sys_platform"):
        if running[key] != target[key]:
            raise Refused(f"base python {key}={running[key]!r}, target wants {target[key]!r}")
    try:
        have = tuple(int(x) for x in running["glibc"].split("."))
        want = tuple(int(x) for x in target["glibc"].split("."))
    except ValueError as exc:
        raise Refused("cannot read the host glibc version") from exc
    if have < want:
        raise Refused(f"host glibc {running['glibc']} is older than target {target['glibc']}")


def wheel_fits(filename: str, target: dict) -> bool:
    """The filename carries at least one tag this target can load."""
    stem = filename.removesuffix(".whl")
    fields = stem.split("-")
    if stem == filename or len(fields) not in (5, 6):
        return False
    pys, abis, plats = (f.split(".") for f in fields[-3:])
    minor = int(target["abi"][3:])
    glibc_minor = int(target["glibc"].split(".")[1])
    arch = target["machine"]
    legacy = {"manylinux1": 5, "manylinux2010": 12, "manylinux2014": 17}

    def plat_ok(p: str) -> bool:
        if p == "any":
            return True
        for name, m in legacy.items():
            if p == f"{name}_{arch}":
                return m <= glibc_minor
        mm = re.fullmatch(rf"manylinux_2_(\d+)_{re.escape(arch)}", p)
        return bool(mm) and int(mm.group(1)) <= glibc_minor

    def pair_ok(py: str, abi: str) -> bool:
        if abi == target["abi"]:
            return py == target["abi"]
        if abi == "abi3":
            m = re.fullmatch(r"cp3(\d+)", py)
            return bool(m) and 2 <= int(m.group(1)) <= minor
        if abi == "none":
            if py == target["abi"] or py == "py3":
                return True
            m = re.fullmatch(r"py3(\d+)", py)
            return bool(m) and int(m.group(1)) <= minor
        return False

    return any(pair_ok(py, abi) and plat_ok(p) for py in pys for abi in abis for p in plats)


# ===========================================================================
# Wheels: acceptance, collision, extraction, re-verification (r6 §E4 3-4,
# r7 §E5 3).
# ===========================================================================


def _record_digest(data: bytes) -> str:
    return "sha256=" + base64.urlsafe_b64encode(hashlib.sha256(data).digest()).rstrip(b"=").decode()


def _safe_member(name: str) -> PurePosixPath:
    p = PurePosixPath(name)
    if name.startswith("/") or p.is_absolute() or ".." in p.parts or "\\" in name or not p.parts:
        raise Refused(f"unsafe path in wheel: {name!r}")
    return p


def read_wheel(path: Path, sha256: str) -> dict[str, tuple[bytes, bool]]:
    """Accept one wheel (r6 §E4 3) and return ``relpath -> (bytes, executable)``."""
    raw = path.read_bytes()
    if hashlib.sha256(raw).hexdigest() != sha256:
        raise Refused(f"{path.name}: sha256 does not match the manifest")
    files: dict[str, tuple[bytes, bool]] = {}
    with zipfile.ZipFile(io.BytesIO(raw)) as zf:
        for info in zf.infolist():
            rel = _safe_member(info.filename)
            mode = info.external_attr >> 16
            if info.is_dir():
                continue
            # Zip writers often leave the file-type bits at 0; any type that
            # is set must be a regular file (symlinks, devices, fifos refused).
            if stat.S_IFMT(mode) not in (0, stat.S_IFREG):
                raise Refused(f"{path.name}: {info.filename} is not a regular file")
            top = rel.parts[0]
            if top.endswith(".data"):
                raise Refused(f"{path.name}: .data directories are not supported")
            if str(rel) in files:
                raise Refused(f"{path.name}: {info.filename} appears twice")
            files[str(rel)] = (zf.read(info), bool(mode & 0o111))
    records = [n for n in files if re.fullmatch(r"[^/]+\.dist-info/RECORD", n)]
    if len(records) != 1:
        raise Refused(f"{path.name}: expected exactly one dist-info/RECORD")
    record_name = records[0]
    listed: dict[str, str] = {}
    for row in csv.reader(io.StringIO(files[record_name][0].decode("utf-8"))):
        if not row:
            continue
        rel = str(_safe_member(row[0]))
        if rel in listed:
            raise Refused(f"{path.name}: RECORD lists {rel} twice")
        listed[rel] = row[1] if len(row) > 1 else ""
    if set(listed) != set(files):
        raise Refused(f"{path.name}: RECORD and archive contents differ")
    for rel, digest in listed.items():
        if rel == record_name:
            if digest:
                raise Refused(f"{path.name}: RECORD carries a hash for itself")
            continue
        if digest != _record_digest(files[rel][0]):
            raise Refused(f"{path.name}: {rel} does not match RECORD")
    for rel in files:
        if rel.endswith("/INSTALLER") or rel.endswith("/REQUESTED"):
            raise Refused(f"{path.name}: carries installer metadata {rel}")
    return files


def plan_site_packages(
    wheels: dict[str, dict[str, tuple[bytes, bool]]], pth_text: str
) -> dict[str, tuple[bytes, bool, str]]:
    """All files to place, keyed by path; any path claimed twice is refused."""
    plan: dict[str, tuple[bytes, bool, str]] = {PTH_NAME: (pth_text.encode(), False, "installer")}
    for wheel_name, files in sorted(wheels.items()):
        for rel, (data, exe) in files.items():
            if rel in plan:
                raise Refused(f"{rel} is placed by both {plan[rel][2]} and {wheel_name}")
            plan[rel] = (data, exe, wheel_name)
    return plan


def write_site_packages(site: Path, plan: dict[str, tuple[bytes, bool, str]]) -> None:
    for rel, (data, exe, _) in sorted(plan.items()):
        dest = site.joinpath(*PurePosixPath(rel).parts)
        dest.parent.mkdir(parents=True, exist_ok=True, mode=0o755)
        fd = os.open(dest, os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, "O_NOFOLLOW", 0), 0o644)
        with os.fdopen(fd, "wb") as fh:
            fh.write(data)
        os.chmod(dest, 0o755 if exe else 0o644)


def verify_site_packages(site: Path, plan: dict[str, tuple[bytes, bool, str]]) -> list[str]:
    """After all extraction: exactly the planned files, byte for byte.

    Returns the top-level ``.pth`` files that came from wheels (recorded, r6
    §E4 5).
    """
    seen: set[str] = set()
    for dirpath, dirnames, filenames in os.walk(site):
        for name in dirnames + filenames:
            full = Path(dirpath, name)
            st = full.lstat()
            if stat.S_ISLNK(st.st_mode):
                raise Refused(f"symlink in site-packages: {full}")
        for name in filenames:
            full = Path(dirpath, name)
            rel = full.relative_to(site).as_posix()
            if rel not in plan:
                raise Refused(f"unexpected file in site-packages: {rel}")
            if full.read_bytes() != plan[rel][0]:
                raise Refused(f"{rel} changed after extraction")
            seen.add(rel)
    if seen != set(plan):
        raise Refused(f"files missing after extraction: {sorted(set(plan) - seen)}")
    return sorted(r for r in plan if "/" not in r and r.endswith(".pth") and r != PTH_NAME)


# ===========================================================================
# Source tree from the bare mirror (r5 §E''' 1).
# ===========================================================================


def _git(mirror: Path, *args: str, binary: bool = False):
    out = subprocess.run(
        ["git", f"--git-dir={mirror}", *args], check=False, capture_output=True, cwd="/"
    )
    if out.returncode != 0:
        raise Refused(f"git {args[0]} failed: {out.stderr.decode(errors='replace').strip()}")
    return out.stdout if binary else out.stdout.decode()


def check_sha_on_main(mirror: Path, sha: str) -> None:
    if not SHA_RE.fullmatch(sha):
        raise Refused("sha must be 40 lowercase hex")
    proc = subprocess.run(
        ["git", f"--git-dir={mirror}", "merge-base", "--is-ancestor", sha, "refs/heads/main"],
        check=False, capture_output=True, cwd="/",
    )
    if proc.returncode != 0:
        raise Refused(f"{sha} is not on main of the mirror")


def _blob_id(data: bytes) -> str:
    return hashlib.sha1(b"blob %d\0" % len(data) + data).hexdigest()


def extract_tree(mirror: Path, sha: str, dest: Path) -> None:
    """``git archive`` into ``dest`` and require an exact match with the tree."""
    tree: dict[str, tuple[str, str]] = {}
    for line in _git(mirror, "ls-tree", "-r", "-z", "--full-tree", sha).split("\0"):
        if not line:
            continue
        meta, path = line.split("\t", 1)
        mode, kind, oid = meta.split()
        if kind != "blob" or mode not in ("100644", "100755"):
            raise Refused(f"tree entry {path} has mode {mode} ({kind}); only plain files allowed")
        tree[path] = (mode, oid)
    data = _git(mirror, "archive", "--format=tar", sha, binary=True)
    dest.mkdir(mode=0o755)
    got: set[str] = set()
    with tarfile.open(fileobj=io.BytesIO(data), mode="r:") as tf:
        for member in tf.getmembers():
            if member.name == "pax_global_header" or member.type == tarfile.XGLTYPE:
                continue
            rel = _safe_member(member.name.rstrip("/"))
            target = dest.joinpath(*rel.parts)
            if member.isdir():
                target.mkdir(parents=True, exist_ok=True, mode=0o755)
                continue
            if not member.isreg():
                raise Refused(f"archive member {member.name} is not a regular file")
            blob = tf.extractfile(member).read()  # type: ignore[union-attr]
            key = rel.as_posix()
            if key not in tree or _blob_id(blob) != tree[key][1]:
                raise Refused(f"archive member {key} does not match the tree")
            target.parent.mkdir(parents=True, exist_ok=True, mode=0o755)
            fd = os.open(target, os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, "O_NOFOLLOW", 0), 0o644)
            with os.fdopen(fd, "wb") as fh:
                fh.write(blob)
            os.chmod(target, 0o755 if tree[key][0] == "100755" else 0o644)
            got.add(key)
    if got != set(tree):
        raise Refused(f"archive is missing tree files: {sorted(set(tree) - got)[:5]}")


# ===========================================================================
# venv (r6 §E4 2) and final slot check (r5 §E''' 4).
# ===========================================================================


def make_venv(venv: Path, base_python: Path, full_version: str) -> Path:
    major_minor = ".".join(full_version.split(".")[:2])
    (venv / "bin").mkdir(parents=True, mode=0o755)
    (venv / "pyvenv.cfg").write_text(
        f"home = {base_python.parent}\n"
        "include-system-site-packages = false\n"
        f"version = {full_version}\n",
        encoding="ascii",
    )
    os.chmod(venv / "pyvenv.cfg", 0o644)
    os.symlink(base_python, venv / "bin" / "python")
    site = venv / "lib" / f"python{major_minor}" / "site-packages"
    site.mkdir(parents=True, mode=0o755)
    return site


def check_final_slot(slot: Path, base_python: Path, expect_uid: int) -> dict[str, str]:
    """Owner, no group/other write, symlinks only into the slot or base python."""
    slot_real = Path(os.path.realpath(slot))
    base_real = Path(os.path.realpath(base_python))
    digests: dict[str, str] = {}
    for dirpath, dirnames, filenames in os.walk(slot):
        for name in [*dirnames, *filenames, ""]:
            full = Path(dirpath, name) if name else Path(dirpath)
            st = full.lstat()
            if st.st_uid != expect_uid:
                raise Refused(f"{full} is not owned by uid {expect_uid}")
            if stat.S_ISLNK(st.st_mode):
                real = Path(os.path.realpath(full))
                if real != base_real and slot_real not in real.parents:
                    raise Refused(f"symlink {full} leaves the slot")
                continue
            if st.st_mode & 0o022:
                raise Refused(f"{full} is group- or other-writable")
            if name and name in filenames:
                digests[full.relative_to(slot).as_posix()] = hashlib.sha256(full.read_bytes()).hexdigest()
    return digests


# ===========================================================================
# Commands.
# ===========================================================================


def _require_isolated() -> None:
    if not (sys.flags.isolated and sys.flags.no_site):
        raise Refused("run with the base python as `python -I -S` (r6 §E4 1)")


def cmd_install(args: argparse.Namespace) -> dict:
    _require_isolated()
    sha = args.sha
    mirror, slots = Path(args.mirror), Path(args.slots)
    base_python = Path(os.path.realpath(args.base_python))
    if base_python != Path(os.path.realpath(sys.executable)):
        raise Refused("--base-python must be the interpreter running this installer")
    slots_real = Path(os.path.realpath(slots))
    cwd_real = Path(os.path.realpath(Path.cwd()))
    if cwd_real == slots_real or slots_real in cwd_real.parents:
        raise Refused("run with a cwd outside the slots directory (r6 §E4 1)")

    check_sha_on_main(mirror, sha)
    slot = slots / sha
    if slot.exists() or slot.is_symlink():
        raise Refused(f"{slot} already exists; slots are never rewritten")
    slot.mkdir(mode=0o755)
    src = slot / "src"
    extract_tree(mirror, sha, src)
    (slot / "REVISION").write_text(sha + "\n", encoding="ascii")
    os.chmod(slot / "REVISION", 0o644)

    manifest = json.loads((src / Path(*MANIFEST.parts)).read_text(encoding="utf-8"))
    lock_bytes = (src / Path(*LOCKFILE.parts)).read_bytes()
    check_manifest_against_lock(manifest, lock_bytes)
    target = manifest["target"]
    check_interpreter(target)

    wheel_dir = Path(args.wheels)
    wheels: dict[str, dict[str, tuple[bytes, bool]]] = {}
    for w in manifest["wheels"]:
        if not wheel_fits(w["filename"], target):
            raise Refused(f"{w['filename']}: tags do not fit the target")
        wheels[w["filename"]] = read_wheel(wheel_dir / w["filename"], w["sha256"])

    import_root = slot / Path(*IMPORT_ROOT.parts)
    if not (import_root / "magickit" / "__init__.py").is_file():
        raise Refused("the tree has no src/magickit package")
    plan = plan_site_packages(wheels, f"{import_root}\n")
    site = make_venv(slot / "venv", base_python, target["python_full_version"])
    write_site_packages(site, plan)
    wheel_pth = verify_site_packages(site, plan)
    digests = check_final_slot(slot, base_python, args.expect_uid)
    record = {
        "sha": sha,
        "slot": str(slot),
        "wheel_pth_files": wheel_pth,
        "file_sha256": digests,
    }
    record_path = slots / f"{sha}.install-record.json"
    record_path.write_text(json.dumps(record, indent=2, sort_keys=True) + "\n", encoding="utf-8")
    os.chmod(record_path, 0o644)
    return {"slot": str(slot), "record": str(record_path), "wheel_pth_files": wheel_pth}


def dropin_text(slot: Path, user: str) -> str:
    """The only place the deployed slot is named (r5 Obj-4-10: no active symlink)."""
    py = slot / "venv" / "bin" / "python"
    return (
        "# Written by magickit-install-slot switch. Do not edit by hand.\n"
        "[Service]\n"
        f"User={user}\n"
        f"Group={user}\n"
        f"WorkingDirectory={slot}\n"
        "ExecStart=\n"
        f"ExecStart={py} -I -m magickit.main\n"
    )


def cmd_switch(args: argparse.Namespace) -> dict:
    _require_isolated()
    slot = Path(args.slots) / args.sha
    if not SHA_RE.fullmatch(args.sha) or (slot / "REVISION").read_text().strip() != args.sha:
        raise Refused("slot REVISION does not match --sha")
    dropin = Path(args.dropin)
    tmp = dropin.with_suffix(".tmp")
    tmp.write_text(dropin_text(slot, args.user), encoding="ascii")
    os.chmod(tmp, 0o644)
    os.replace(tmp, dropin)
    for cmd in (["systemctl", "daemon-reload"], ["systemctl", "restart", args.unit]):
        if subprocess.run(cmd, check=False, cwd="/").returncode != 0:
            raise Refused(f"{' '.join(cmd)} failed")
    return {"dropin": str(dropin), "slot": str(slot)}


def _starttime(pid: int) -> str:
    stat_line = Path(f"/proc/{pid}/stat").read_text()
    return stat_line.rsplit(")", 1)[1].split()[19]


def judge_health(health: dict, *, main_pid: int, before: str, after: str,
                 dropin_revision: str, expected_sha: str) -> list[str]:
    """r7 §F5: every condition that failed (empty list = pass)."""
    failures = []
    if health.get("pid") != main_pid:
        failures.append(f"health pid {health.get('pid')} != MainPID {main_pid}")
    if before != after:
        failures.append("MainPID starttime changed during the query")
    if not (health.get("revision") == dropin_revision == expected_sha):
        failures.append(
            f"revision mismatch: health={health.get('revision')} "
            f"drop-in slot={dropin_revision} expected={expected_sha}"
        )
    if not health.get("module_path"):
        failures.append("magickit was not imported from the slot import root")
    return failures


def cmd_verify(args: argparse.Namespace) -> dict:
    _require_isolated()
    out = subprocess.run(
        ["systemctl", "show", "-p", "MainPID", "--value", args.unit],
        check=True, capture_output=True, text=True, cwd="/",
    )
    pid = int(out.stdout.strip())
    before = _starttime(pid)
    with urllib.request.urlopen(args.health_url, timeout=10) as resp:  # noqa: S310 - loopback
        health = json.loads(resp.read())
    after = _starttime(pid)
    dropin = Path(args.dropin).read_text()
    m = re.search(r"^WorkingDirectory=(.+)$", dropin, re.M)
    if not m:
        raise Refused("drop-in has no WorkingDirectory")
    dropin_revision = (Path(m.group(1)) / "REVISION").read_text().strip()
    failures = judge_health(health, main_pid=pid, before=before, after=after,
                            dropin_revision=dropin_revision, expected_sha=args.sha)
    return {"pass": not failures, "failures": failures,
            "pid": pid, "revision": health.get("revision"), "module_path": health.get("module_path")}


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(prog="magickit-install-slot")
    sub = ap.add_subparsers(dest="cmd", required=True)
    i = sub.add_parser("install")
    i.add_argument("--sha", required=True)
    i.add_argument("--mirror", required=True)
    i.add_argument("--slots", required=True)
    i.add_argument("--wheels", required=True)
    i.add_argument("--base-python", default=sys.executable)
    i.add_argument("--expect-uid", type=int, default=0)
    s = sub.add_parser("switch")
    s.add_argument("--sha", required=True)
    s.add_argument("--slots", required=True)
    s.add_argument("--dropin", required=True)
    s.add_argument("--unit", default="spirrow-magickit.service")
    s.add_argument("--user", default="spirrow-magickit")
    v = sub.add_parser("verify")
    v.add_argument("--sha", required=True)
    v.add_argument("--dropin", required=True)
    v.add_argument("--unit", default="spirrow-magickit.service")
    v.add_argument("--health-url", default="http://127.0.0.1:8113/health")
    args = ap.parse_args(argv)
    try:
        result = {"install": cmd_install, "switch": cmd_switch, "verify": cmd_verify}[args.cmd](args)
    except Refused as exc:
        print(json.dumps({"refused": str(exc)}), file=sys.stderr)
        return 2
    print(json.dumps(result, indent=2, sort_keys=True))
    return 0 if result.get("pass", True) else 1


if __name__ == "__main__":
    sys.exit(main())
