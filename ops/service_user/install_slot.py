"""Install one Magickit slot as root, without running any code from it.

Design: spirrow-magickit/T-magickit-runs-as-dedicated-service-user --
r5 §E''' (msg-3284) 1, 4, 5, 6; r6 §E4 (msg-3286); r7 §E5 2-3 (msg-3288);
r8 §E6 3 (msg-3290); r9 §E7 (msg-3292); r7 §F5 for ``verify``. Part 2 of the
split of PR #207 (msg-3354), handed on in msg-3415.

Only Takahito runs this (ADR-2026-10-22-24), from a reviewed copy of this
file *and* ``gen_manifest.py`` placed together in one root-owned directory
(never a checkout ``sgadmin`` can write), with the root-owned base python in
isolated, no-site mode::

    /usr/bin/python3.12 -I -S /usr/local/lib/magickit-install-slot/install_slot.py install \
        --sha <40-hex merge commit> --mirror /srv/git/spirrow-magickit.git \
        --slots /opt/spirrow-magickit/slots --wheels /var/cache/magickit-wheels/<sha>

Execution boundary (r6 §E4 1, Einstein's DECIDED [security-tighten] in
msg-3287): the Python work runs only in this interpreter, with ``-I -S`` so
neither site-packages nor any ``.pth`` file is processed, and with a cwd
outside the slot. By design (r6 §E4 1) no step here starts the slot's
interpreter: its first start is the service itself, under the dedicated uid.
Besides itself, it runs only ``git`` (archive / ls-tree / merge-base) and,
in ``switch``/``verify``, ``systemctl``.

Shared rules with the generator (msg-3414, msg-3415): the manifest checks,
the package set, wheel compatibility, wheel identity and the target checks
are **the generator's own code**, loaded from ``gen_manifest.py`` next to this
file -- never from the slot being installed, which would run the installed
tree's code as root. The installer re-generates the manifest from the
slot's lockfile and target and requires the slot's committed manifest to be
byte-identical (r8 §E6 3), so the two halves cannot drift apart. This
replaces r9 §E7 3's "share test data, not code" for these rules; the
shared cases in ``tests/data/service_user/`` are still run through the
installer's entry points.
"""

from __future__ import annotations

import argparse
import base64
import csv
import hashlib
import importlib.util
import io
import json
import os
import platform
import re
import secrets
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
MODULE_PATH = "magickit/__init__.py"  # what /health must report (r7 §F5 4)
MANIFEST = PurePosixPath("ops/service_user/manifest.json")
TARGET = PurePosixPath("ops/service_user/target.json")
RECORD_NAME = "INSTALL-RECORD.json"  # written last; ``switch`` requires it
STAGING_PREFIX = ".staging-"
ROOT_UID = 0  # production owner; there is no command-line override (PR #207 finding 20)
HERE = Path(__file__).resolve().parent

# Git reads no system or global configuration and no replacement objects:
# only the mirror's own (root-owned, checked) config and objects count
# (PR #207 finding 6, mirror half).
GIT_ENV = {
    "PATH": "/usr/bin:/bin",
    "GIT_CONFIG_NOSYSTEM": "1",
    "GIT_CONFIG_GLOBAL": os.devnull,
    "GIT_NO_REPLACE_OBJECTS": "1",
    "GIT_TERMINAL_PROMPT": "0",
    "LC_ALL": "C",
}


class Refused(Exception):
    """The installer refuses; nothing after the failing step runs."""


# ===========================================================================
# The generator, loaded from beside this file.
# ===========================================================================

_GEN = None


def gen():
    """``gen_manifest`` from this file's own directory (lazy).

    ``-I`` keeps the script directory off ``sys.path``, so the module is
    loaded by path. The CLI checks that directory before the first call
    (``check_trusted_dir`` in ``main``).
    """
    global _GEN
    if _GEN is None:
        path = HERE / "gen_manifest.py"
        spec = importlib.util.spec_from_file_location("_magickit_install_gen_manifest", path)
        if spec is None or spec.loader is None:
            raise Refused(f"cannot load {path}")
        mod = importlib.util.module_from_spec(spec)
        sys.modules[spec.name] = mod
        spec.loader.exec_module(mod)
        _GEN = mod
    return _GEN


def _wrap(fn, *args):
    try:
        return fn(*args)
    except gen().ManifestError as exc:
        raise Refused(str(exc)) from exc


# ``lock_package_set`` and ``wheel_is_for`` are not on the install path (which
# regenerates the whole manifest in ``check_manifest``). They stay as the
# installer's entry points for the shared fixture's package-set and identity
# cases, which msg-3414 requires the installer to run.
def lock_package_set(lock: dict, target: dict) -> dict[str, dict]:
    """The runtime package set for ``target`` -- the generator's rule."""
    return _wrap(gen().runtime_packages, lock, target)


def wheel_fits(filename: str, target: dict) -> bool:
    """Complete tag triples against the generator's ranking (PR #207 finding 14)."""
    return _wrap(gen().wheel_fits, filename, target)


def wheel_is_for(filename: str, name: str, version: str) -> bool:
    return _wrap(gen().wheel_is_for, filename, name, version)


def check_manifest(manifest_text: bytes, lock_bytes: bytes, target_text: bytes) -> dict:
    """r8 §E6 3: the slot's manifest is exactly what its lockfile generates.

    Re-generating with the generator's code covers name, version, sha256,
    URL-derived filename and the package set (nothing missing, nothing
    extra) in one comparison. Returns the parsed manifest.
    """
    try:
        target = json.loads(target_text)
    except ValueError as exc:
        raise Refused(f"target.json is not JSON: {exc}") from exc
    _wrap(gen().check_target, target)
    expected = _wrap(lambda: gen().render(gen().build_manifest(lock_bytes, target)))
    if manifest_text != expected.encode("ascii"):
        raise Refused("manifest.json is not what this lockfile and target.json generate")
    manifest = json.loads(manifest_text)
    for w in manifest["wheels"]:
        name = w["filename"]
        if "/" in name or name.startswith(".") or not wheel_fits(name, target):
            raise Refused(f"{name}: not a wheel filename for the target")
    return manifest


# ===========================================================================
# Interpreter (r7 §E5 2).
# ===========================================================================


def _running_identity() -> dict:
    v = sys.version_info
    glibc = os.confstr("CS_GNU_LIBC_VERSION") if hasattr(os, "confstr") else None
    return {
        "implementation": sys.implementation.name,
        "python_full_version": f"{v.major}.{v.minor}.{v.micro}",
        # The ABI flags are part of the ABI: a debug build is cp312d, not cp312
        # (PR #212 finding 5). Pinned by
        # tests/unit/test_service_user_installer.py::test_running_abi_carries_the_abi_flags.
        "abi": f"cp{v.major}{v.minor}{getattr(sys, 'abiflags', '')}",
        "machine": platform.machine(),
        "sys_platform": sys.platform,
        "glibc": (glibc or "").replace("glibc ", ""),
    }


def check_interpreter(target: dict, running: dict | None = None) -> None:
    """Every target fact, glibc included, must equal the running interpreter's.

    glibc is an exact deployment gate, not a floor (PR #207 finding 18): a
    host whose glibc differs from ``target.json`` needs a corrected target,
    recorded at P1. Pinned by
    ``tests/unit/test_service_user_installer.py::test_interpreter_must_match_the_target``.
    """
    running = running or _running_identity()
    for key in ("implementation", "python_full_version", "abi", "machine", "sys_platform", "glibc"):
        if running.get(key) != target.get(key):
            raise Refused(f"base python {key}={running.get(key)!r}, target wants {target.get(key)!r}")


# ===========================================================================
# Trusted paths (PR #207 findings 6, 7 and 9).
# ===========================================================================


def check_trusted_dir(path: Path, owner_uid: int = ROOT_UID, chain_from: Path = Path("/"),
                      *, service_facing: bool = False) -> None:
    """``path`` and every directory above it are trusted.

    Each component from ``chain_from`` down to ``path`` must be a real
    directory (not a symlink), owned by ``owner_uid`` and not writable by
    group or other. ``path`` must be absolute (finding 9). Production uses
    the defaults; ``chain_from`` exists for the unit tests, whose temporary
    directories sit below the world-writable ``/tmp``. Pinned by
    ``tests/unit/test_service_user_installer.py::test_untrusted_directory_chains_are_refused``.

    With ``service_facing`` (the slots directory only; the mirror, wheel
    cache and installer stay private) every component must also carry
    both the group- and the other-execute bit (PR #212 round 2 finding 2,
    round 3 finding 2). The policy does not depend on the service
    account's groups: the kernel applies the group bits, not the other
    bits, to a member of the owning group, so ``0701`` is refused too.
    Pinned by
    ``tests/unit/test_service_user_installer.py::test_an_untraversable_slots_chain_is_refused``.
    """
    if not path.is_absolute():
        raise Refused(f"{path} is not an absolute path")
    if ".." in path.parts:
        raise Refused(f"{path} contains '..'")
    try:
        rel = path.relative_to(chain_from)
    except ValueError as exc:
        raise Refused(f"{path} is not below {chain_from}") from exc
    current = chain_from
    for part in ("", *rel.parts):
        current = current / part if part else current
        try:
            st = current.lstat()
        except OSError as exc:
            raise Refused(f"cannot stat {current}: {exc}") from exc
        if not stat.S_ISDIR(st.st_mode):
            raise Refused(f"{current} is not a directory (symlinks are refused)")
        if st.st_uid != owner_uid:
            raise Refused(f"{current} is owned by uid {st.st_uid}, not {owner_uid}")
        if st.st_mode & 0o022:
            raise Refused(f"{current} is group- or other-writable")
        if service_facing and st.st_mode & 0o011 != 0o011:
            raise Refused(f"{current} is not traversable by group and other; "
                          "the service user may not reach its slots")


def _refuse_walk_error(exc: OSError) -> None:
    raise Refused(f"cannot list {exc.filename}: {exc}") from exc


def walk_all(top: Path):
    """``os.walk`` that refuses instead of skipping a subtree.

    Plain ``os.walk`` drops a ``scandir`` failure silently (PR #212 round 2
    finding 1), and it files an entry whose ``is_dir()`` raised under
    ``filenames`` without descending into it (round 3 finding 1). Either
    would let a trust check or an inventory treat an unlisted subtree as
    inspected. So a listing failure refuses, and every name yielded in
    ``filenames`` is ``lstat``-ed and refused if it is a directory or
    cannot be read. Pinned by
    ``tests/unit/test_service_user_installer.py::test_a_listing_failure_stops_every_recursive_check``
    and ``tests/unit/test_service_user_installer.py::test_a_directory_misfiled_as_a_file_stops_every_recursive_check``.
    """
    for dirpath, dirnames, filenames in os.walk(top, onerror=_refuse_walk_error):
        for name in filenames:
            full = os.path.join(dirpath, name)
            try:
                mode = os.lstat(full).st_mode
            except OSError as exc:
                raise Refused(f"cannot stat {full}: {exc}") from exc
            if stat.S_ISDIR(mode):
                raise Refused(f"{full} is a directory the walk did not enter")
        yield dirpath, dirnames, filenames


def check_trusted_file(path: Path, owner_uid: int = ROOT_UID) -> None:
    st = path.lstat()
    if not stat.S_ISREG(st.st_mode) or st.st_uid != owner_uid or st.st_mode & 0o022:
        raise Refused(f"{path} is not a regular file owned by uid {owner_uid} without group/other write")


# Characters a slot path may contain. It is written unquoted into the unit's
# WorkingDirectory= and ExecStart= and into the .pth file, so whitespace,
# ``%`` (systemd specifiers), ``$`` (variable expansion), quotes, backslashes
# and line breaks are refused (PR #212 finding 4).
UNIT_SAFE_PATH = re.compile(r"/[A-Za-z0-9._@+/-]*")
UNIT_SAFE_NAME = re.compile(r"[a-z_][a-z0-9_-]{0,31}")


def check_unit_safe_path(path: Path) -> None:
    """Pinned by ``tests/unit/test_service_user_installer.py::test_slot_paths_systemd_would_misread_are_refused``."""
    text = path.as_posix()
    if not UNIT_SAFE_PATH.fullmatch(text):
        raise Refused(f"{text!r}: a slot path may contain only A-Z a-z 0-9 . _ @ + - and /")


def check_unit_name(value: str, what: str) -> None:
    if not UNIT_SAFE_NAME.fullmatch(value):
        raise Refused(f"--{what} {value!r} is not a plain account name")


def _absolute(value: str, what: str) -> Path:
    p = Path(value)
    if not p.is_absolute():
        raise Refused(f"--{what} must be an absolute path: {value!r}")
    return p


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
            if rel.parts[0].endswith(".data"):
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
    """All files to place, keyed by path, refused before anything is written when
    a path is claimed twice or one planned file is a directory of another
    (``ns`` and ``ns/m.py``, PR #207 finding 15). Shared directories are fine.
    Pinned by ``tests/unit/test_service_user_installer.py::test_a_file_that_another_wheel_needs_as_a_directory_is_refused_before_extraction``.
    """
    plan: dict[str, tuple[bytes, bool, str]] = {PTH_NAME: (pth_text.encode(), False, "installer")}
    for wheel_name, files in sorted(wheels.items()):
        for rel, (data, exe) in files.items():
            if rel in plan:
                raise Refused(f"{rel} is placed by both {plan[rel][2]} and {wheel_name}")
            plan[rel] = (data, exe, wheel_name)
    for rel in plan:
        parts = PurePosixPath(rel).parts
        for i in range(1, len(parts)):
            ancestor = "/".join(parts[:i])
            if ancestor in plan:
                raise Refused(
                    f"{ancestor} is a file of {plan[ancestor][2]} but a directory of {plan[rel][2]}"
                )
    return plan


def _create(dest: Path, data: bytes, mode: int) -> None:
    fd = os.open(dest, os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, "O_NOFOLLOW", 0), 0o600)
    with os.fdopen(fd, "wb") as fh:
        fh.write(data)
    os.chmod(dest, mode)


def write_site_packages(site: Path, plan: dict[str, tuple[bytes, bool, str]]) -> None:
    for rel, (data, exe, _) in sorted(plan.items()):
        dest = site.joinpath(*PurePosixPath(rel).parts)
        dest.parent.mkdir(parents=True, exist_ok=True, mode=0o755)
        _create(dest, data, 0o755 if exe else 0o644)


def verify_site_packages(site: Path, plan: dict[str, tuple[bytes, bool, str]]) -> list[str]:
    """After all extraction: exactly the planned files, byte for byte.

    Returns the top-level ``.pth`` files that came from wheels (recorded, r6
    §E4 5).
    """
    seen: set[str] = set()
    for dirpath, dirnames, filenames in walk_all(site):
        for name in dirnames + filenames:
            if stat.S_ISLNK(Path(dirpath, name).lstat().st_mode):
                raise Refused(f"symlink in site-packages: {Path(dirpath, name)}")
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


def _git(mirror: Path, *args: str) -> subprocess.CompletedProcess:
    return subprocess.run(
        ["git", "--no-replace-objects", f"--git-dir={mirror}", *args],
        check=False, capture_output=True, cwd="/", env=GIT_ENV,
    )


def _git_out(mirror: Path, *args: str) -> bytes:
    out = _git(mirror, *args)
    if out.returncode != 0:
        raise Refused(f"git {args[0]} failed: {out.stderr.decode(errors='replace').strip()}")
    return out.stdout


# Files that would make git read objects, history or the repository itself
# from somewhere the walk below does not cover (PR #212 finding 2).
MIRROR_INDIRECTIONS = (
    "objects/info/alternates",
    "objects/info/http-alternates",
    "info/grafts",
    "shallow",
    "commondir",
    "gitdir",
)


def check_mirror(mirror: Path, owner_uid: int = ROOT_UID, chain_from: Path = Path("/")) -> None:
    """The mirror is a trust anchor (PR #207 finding 6, PR #212 finding 2).

    ``refs/heads/main`` in it decides which commits may be installed, so
    the whole repository is checked, not only its top directories: the
    mirror's parents, and every directory and file in it (loose and packed
    refs, the object database, config, HEAD), must be owned by
    ``owner_uid``, not group- or other-writable, and not symlinks. A
    mirror with alternates, grafts, a shallow file, a ``commondir`` or
    replacement refs is refused. Pinned by
    ``tests/unit/test_service_user_installer.py::test_an_untrusted_mirror_is_refused``.
    """
    check_trusted_dir(mirror, owner_uid, chain_from)
    check_trusted_file(mirror / "config", owner_uid)
    for dirpath, dirnames, filenames in walk_all(mirror):
        for name in [*dirnames, *filenames]:
            full = Path(dirpath, name)
            st = full.lstat()
            if stat.S_ISLNK(st.st_mode):
                raise Refused(f"symlink in the mirror: {full}")
            if not (stat.S_ISDIR(st.st_mode) or stat.S_ISREG(st.st_mode)):
                raise Refused(f"{full} in the mirror is not a file or directory")
            if st.st_uid != owner_uid:
                raise Refused(f"{full} in the mirror is owned by uid {st.st_uid}, not {owner_uid}")
            if st.st_mode & 0o022:
                raise Refused(f"{full} in the mirror is group- or other-writable")
    for rel in MIRROR_INDIRECTIONS:
        if os.path.lexists(mirror / rel):
            raise Refused(f"the mirror has {rel}; indirections are refused")
    if _git_out(mirror, "for-each-ref", "refs/replace/").strip():
        raise Refused("the mirror carries refs/replace/; replacement objects are refused")


def check_sha_on_main(mirror: Path, sha: str) -> None:
    if not SHA_RE.fullmatch(sha):
        raise Refused("sha must be 40 lowercase hex")
    if _git(mirror, "merge-base", "--is-ancestor", sha, "refs/heads/main").returncode != 0:
        raise Refused(f"{sha} is not on main of the mirror")


def _blob_id(data: bytes) -> str:
    return hashlib.sha1(b"blob %d\0" % len(data) + data).hexdigest()


def extract_tree(mirror: Path, sha: str, dest: Path) -> None:
    """``git archive`` into ``dest`` and require an exact match with the tree."""
    tree: dict[str, tuple[str, str]] = {}
    for line in _git_out(mirror, "ls-tree", "-r", "-z", "--full-tree", sha).decode().split("\0"):
        if not line:
            continue
        meta, path = line.split("\t", 1)
        mode, kind, oid = meta.split()
        if kind != "blob" or mode not in ("100644", "100755"):
            raise Refused(f"tree entry {path} has mode {mode} ({kind}); only plain files allowed")
        tree[path] = (mode, oid)
    data = _git_out(mirror, "archive", "--format=tar", sha)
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
            _create(target, blob, 0o755 if tree[key][0] == "100755" else 0o644)
            got.add(key)
    if got != set(tree):
        raise Refused(f"archive is missing tree files: {sorted(set(tree) - got)[:5]}")


# ===========================================================================
# venv (r6 §E4 2) and final slot check (r5 §E''' 4).
# ===========================================================================


def make_venv(venv: Path, base_python: Path, full_version: str) -> Path:
    major_minor = ".".join(full_version.split(".")[:2])
    (venv / "bin").mkdir(parents=True, mode=0o755)
    _create(
        venv / "pyvenv.cfg",
        (
            f"home = {base_python.parent}\n"
            "include-system-site-packages = false\n"
            f"version = {full_version}\n"
        ).encode("ascii"),
        0o644,
    )
    os.symlink(base_python, venv / "bin" / "python")
    site = venv / "lib" / f"python{major_minor}" / "site-packages"
    site.mkdir(parents=True, mode=0o755)
    return site


VENV_PYTHON = PurePosixPath("venv/bin/python")


def check_final_slot(slot: Path, base_python: Path, owner_uid: int) -> dict[str, str]:
    """Every entry in the slot is owned by ``owner_uid`` and not group- or
    other-writable; every directory is group- and other-readable and
    traversable and every file group- and other-readable, so the dedicated
    user can run it whether or not it is in the owning group (PR #212
    finding 3, round 3 finding 2);
    the only symlink is ``venv/bin/python``, pointing at the base python.
    Returns the sha256 of every regular file, keyed by slot-relative path.
    """
    base_real = str(Path(os.path.realpath(base_python)))
    digests: dict[str, str] = {}
    for dirpath, dirnames, filenames in walk_all(slot):
        for name in [*dirnames, *filenames, ""]:
            full = Path(dirpath, name) if name else Path(dirpath)
            rel = full.relative_to(slot).as_posix()
            st = full.lstat()
            if st.st_uid != owner_uid:
                raise Refused(f"{full} is not owned by uid {owner_uid}")
            if stat.S_ISLNK(st.st_mode):
                if rel != VENV_PYTHON.as_posix() or os.readlink(full) != base_real:
                    raise Refused(f"symlink {full} is not venv/bin/python -> {base_real}")
                continue
            if st.st_mode & 0o022:
                raise Refused(f"{full} is group- or other-writable")
            if stat.S_ISDIR(st.st_mode):
                if st.st_mode & 0o055 != 0o055:
                    raise Refused(f"{full} is not readable and traversable by group and other")
            elif stat.S_ISREG(st.st_mode):
                if st.st_mode & 0o044 != 0o044:
                    raise Refused(f"{full} is not readable by group and other")
                digests[rel] = hashlib.sha256(full.read_bytes()).hexdigest()
            else:
                raise Refused(f"{full} is not a file, directory or the interpreter symlink")
    if VENV_PYTHON.as_posix() in digests or not os.path.islink(slot / Path(*VENV_PYTHON.parts)):
        raise Refused(f"{slot} has no venv/bin/python symlink")
    return digests


# ===========================================================================
# Commands.
# ===========================================================================


def _require_isolated() -> None:
    if not (sys.flags.isolated and sys.flags.no_site):
        raise Refused("run with the base python as `python -I -S` (r6 §E4 1)")


def install(
    *, sha: str, mirror: Path, slots: Path, wheels: Path, base_python: Path,
    owner_uid: int = ROOT_UID, chain_from: Path = Path("/"),
) -> dict:
    """Build ``slots/<sha>`` in a private staging directory and publish it by
    rename only after every check passed (PR #207 finding 8).

    A refused or interrupted run leaves at most ``slots/.staging-<sha>-*``,
    which ``switch`` never accepts (it requires ``slots/<sha>/INSTALL-RECORD.json``)
    and which does not block a retry of the same sha. Pinned by
    ``tests/unit/test_service_user_installer.py::test_a_refused_install_publishes_nothing``.
    """
    for p in (mirror, wheels):
        check_trusted_dir(p, owner_uid, chain_from)
    check_trusted_dir(slots, owner_uid, chain_from, service_facing=True)
    check_mirror(mirror, owner_uid, chain_from)
    base_python = Path(os.path.realpath(base_python))
    cwd_real = Path(os.path.realpath(Path.cwd()))
    slots_real = Path(os.path.realpath(slots))
    if cwd_real == slots_real or slots_real in cwd_real.parents:
        raise Refused("run with a cwd outside the slots directory (r6 §E4 1)")

    check_sha_on_main(mirror, sha)
    final = slots / sha
    check_unit_safe_path(final)
    if final.exists() or final.is_symlink():
        raise Refused(f"{final} already exists; slots are never rewritten")
    # Directory modes below are exact only under this umask; the caller's
    # (root's 0077, say) would publish a slot the service user cannot reach
    # (PR #212 finding 3). Restored on every exit. Pinned by
    # tests/unit/test_service_user_installer.py::test_a_restrictive_umask_still_publishes_a_usable_slot.
    old_umask = os.umask(0o022)
    try:
        return _build(sha=sha, mirror=mirror, slots=slots, wheels=wheels,
                      base_python=base_python, owner_uid=owner_uid, final=final)
    finally:
        os.umask(old_umask)


def _build(*, sha: str, mirror: Path, slots: Path, wheels: Path, base_python: Path,
           owner_uid: int, final: Path) -> dict:
    staging = slots / f"{STAGING_PREFIX}{sha}-{secrets.token_hex(8)}"
    staging.mkdir(mode=0o700)  # exclusive: fails if the name exists

    src = staging / "src"
    extract_tree(mirror, sha, src)
    manifest = check_manifest(
        (src / Path(*MANIFEST.parts)).read_bytes(),
        (src / "uv.lock").read_bytes(),
        (src / Path(*TARGET.parts)).read_bytes(),
    )
    target = manifest["target"]
    check_interpreter(target)

    read: dict[str, dict[str, tuple[bytes, bool]]] = {}
    for w in manifest["wheels"]:
        read[w["filename"]] = read_wheel(wheels / w["filename"], w["sha256"])

    if not (staging / Path(*IMPORT_ROOT.parts) / "magickit" / "__init__.py").is_file():
        raise Refused("the tree has no src/magickit package")
    # The .pth names the *published* path: the staging name never reaches
    # the slot's configuration.
    plan = plan_site_packages(read, f"{final / Path(*IMPORT_ROOT.parts)}\n")
    site = make_venv(staging / "venv", base_python, target["python_full_version"])
    write_site_packages(site, plan)
    wheel_pth = verify_site_packages(site, plan)
    _create(staging / "REVISION", (sha + "\n").encode("ascii"), 0o644)
    os.chmod(staging, 0o755)
    digests = check_final_slot(staging, base_python, owner_uid)
    record = {"sha": sha, "wheel_pth_files": wheel_pth, "file_sha256": digests}
    _create(staging / RECORD_NAME,
            (json.dumps(record, indent=2, sort_keys=True) + "\n").encode("utf-8"), 0o644)
    if final.exists() or final.is_symlink():
        raise Refused(f"{final} appeared during the install")
    os.rename(staging, final)
    return {"slot": str(final), "wheel_pth_files": wheel_pth}


def check_complete_slot(slot: Path, sha: str, owner_uid: int = ROOT_UID) -> None:
    """``switch`` accepts only a published, completed slot (finding 8)."""
    if not SHA_RE.fullmatch(sha):
        raise Refused("sha must be 40 lowercase hex")
    if slot.is_symlink() or not slot.is_dir():
        raise Refused(f"{slot} is not a slot directory")
    for name in (RECORD_NAME, "REVISION"):
        if not (slot / name).exists():
            raise Refused(f"{slot} has no {name}; the install did not complete")
        check_trusted_file(slot / name, owner_uid)
    if (slot / "REVISION").read_text(encoding="ascii").strip() != sha:
        raise Refused("slot REVISION does not match --sha")
    if json.loads((slot / RECORD_NAME).read_text(encoding="utf-8")).get("sha") != sha:
        raise Refused(f"slot {RECORD_NAME} does not match --sha")


def check_installed_slot(slot: Path, sha: str, base_python: Path, owner_uid: int = ROOT_UID) -> None:
    """``switch`` re-establishes trust in the slot it is about to start
    (PR #212 finding 1): the markers, then every entry's owner and mode,
    the interpreter symlink, and the file inventory recorded at install,
    byte for byte. A slot changed since it was published is refused.
    Pinned by
    ``tests/unit/test_service_user_installer.py::test_switch_refuses_a_slot_changed_after_install``.
    """
    check_complete_slot(slot, sha, owner_uid)
    digests = check_final_slot(slot, base_python, owner_uid)
    digests.pop(RECORD_NAME, None)
    recorded = json.loads((slot / RECORD_NAME).read_text(encoding="utf-8")).get("file_sha256")
    if not isinstance(recorded, dict):
        raise Refused(f"{slot}/{RECORD_NAME} has no file_sha256 inventory")
    if digests != recorded:
        changed = sorted(set(digests) ^ set(recorded)) or sorted(
            k for k in digests if digests[k] != recorded.get(k))
        raise Refused(f"{slot} differs from its {RECORD_NAME}: {changed[:5]}")


def dropin_text(slot: Path, user: str, group: str) -> str:
    """The only place the deployed slot is named (r5 Obj-4-10: no active symlink)."""
    py = slot / "venv" / "bin" / "python"
    return (
        "# Written by magickit-install-slot switch. Do not edit by hand.\n"
        "[Service]\n"
        f"User={user}\n"
        f"Group={group}\n"
        f"WorkingDirectory={slot}\n"
        "ExecStart=\n"
        f"ExecStart={py} -I -m magickit.main\n"
    )


def _run(cmd: list[str]) -> subprocess.CompletedProcess:
    return subprocess.run(cmd, check=False, capture_output=True, text=True, cwd="/")


def switch(
    *, sha: str, slots: Path, dropin: Path, unit: str, user: str, group: str,
    base_python: Path, owner_uid: int = ROOT_UID, chain_from: Path = Path("/"),
) -> dict:
    """Point the drop-in at a completed slot, then daemon-reload and restart.

    The temporary file is opened with ``O_CREAT | O_EXCL | O_NOFOLLOW`` in
    the drop-in's own directory, after that directory's chain is checked,
    and renamed over the drop-in (PR #207 finding 7).
    """
    check_unit_name(user, "user")
    check_unit_name(group, "group")
    check_trusted_dir(slots, owner_uid, chain_from, service_facing=True)
    check_trusted_dir(dropin.parent, owner_uid, chain_from)
    slot = slots / sha
    check_unit_safe_path(slot)
    check_installed_slot(slot, sha, base_python, owner_uid)
    tmp = dropin.parent / f".{dropin.name}.{secrets.token_hex(8)}.tmp"
    _create(tmp, dropin_text(slot, user, group).encode("ascii"), 0o644)
    os.replace(tmp, dropin)
    for cmd in (["systemctl", "daemon-reload"], ["systemctl", "restart", unit]):
        out = _run(cmd)
        if out.returncode != 0:
            raise Refused(f"{' '.join(cmd)} failed: {out.stderr.strip()}")
    return {"dropin": str(dropin), "slot": str(slot)}


def _main_pid(unit: str) -> int:
    out = _run(["systemctl", "show", "-p", "MainPID", "--value", unit])
    try:
        pid = int(out.stdout.strip()) if out.returncode == 0 else 0
    except ValueError:
        pid = 0
    if pid <= 0:
        raise Refused(f"{unit} has no MainPID (not running?)")
    return pid


def _starttime(pid: int) -> str:
    try:
        stat_line = Path(f"/proc/{pid}/stat").read_text()
    except OSError as exc:
        raise Refused(f"cannot read /proc/{pid}/stat: {exc}") from exc
    return stat_line.rsplit(")", 1)[1].split()[19]


def _get_health(url: str) -> dict:
    with urllib.request.urlopen(url, timeout=10) as resp:  # noqa: S310 - loopback, operator-given
        return json.loads(resp.read())


def judge_health(health: dict, *, pid_before: int, pid_after: int, start_before: str,
                 start_after: str, dropin_revision: str, expected_sha: str) -> list[str]:
    """r7 §F5: every condition that failed (empty list = pass).

    MainPID is read before and after the request and must be the same
    process (pid and starttime) both times (PR #207 finding 11); the module
    path must be exactly ``magickit/__init__.py`` (finding 10). Pinned by
    ``tests/unit/test_service_user_installer.py::test_judge_fails_on_any_single_mismatch``.
    """
    failures = []
    if pid_before != pid_after:
        failures.append(f"MainPID changed during the query: {pid_before} -> {pid_after}")
    if start_before != start_after:
        failures.append("MainPID starttime changed during the query")
    if health.get("pid") != pid_before or isinstance(health.get("pid"), bool):
        failures.append(f"health pid {health.get('pid')!r} != MainPID {pid_before}")
    if not (health.get("revision") == dropin_revision == expected_sha):
        failures.append(
            f"revision mismatch: health={health.get('revision')!r} "
            f"drop-in slot={dropin_revision!r} expected={expected_sha!r}"
        )
    if health.get("module_path") != MODULE_PATH:
        failures.append(f"module_path {health.get('module_path')!r} != {MODULE_PATH!r}")
    return failures


def verify(*, sha: str, dropin: Path, unit: str, health_url: str) -> dict:
    m = re.search(r"^WorkingDirectory=(.+)$", dropin.read_text(encoding="ascii"), re.M)
    if not m:
        raise Refused("drop-in has no WorkingDirectory")
    dropin_revision = (Path(m.group(1)) / "REVISION").read_text(encoding="ascii").strip()
    pid_before = _main_pid(unit)
    start_before = _starttime(pid_before)
    try:
        health = _get_health(health_url)
    except (OSError, ValueError) as exc:
        raise Refused(f"health query failed: {exc}") from exc
    pid_after = _main_pid(unit)
    start_after = _starttime(pid_after)
    failures = judge_health(
        health, pid_before=pid_before, pid_after=pid_after, start_before=start_before,
        start_after=start_after, dropin_revision=dropin_revision, expected_sha=sha,
    )
    return {"pass": not failures, "failures": failures, "pid": pid_before,
            "revision": health.get("revision"), "module_path": health.get("module_path")}


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(prog="magickit-install-slot")
    sub = ap.add_subparsers(dest="cmd", required=True)
    i = sub.add_parser("install")
    i.add_argument("--sha", required=True)
    i.add_argument("--mirror", required=True)
    i.add_argument("--slots", required=True)
    i.add_argument("--wheels", required=True)
    s = sub.add_parser("switch")
    s.add_argument("--sha", required=True)
    s.add_argument("--slots", required=True)
    s.add_argument("--dropin", required=True)
    s.add_argument("--unit", default="spirrow-magickit.service")
    s.add_argument("--user", default="spirrow-magickit")
    s.add_argument("--group", default=None, help="defaults to --user")
    v = sub.add_parser("verify")
    v.add_argument("--sha", required=True)
    v.add_argument("--dropin", required=True)
    v.add_argument("--unit", default="spirrow-magickit.service")
    v.add_argument("--health-url", default="http://127.0.0.1:8113/health")
    args = ap.parse_args(argv)
    try:
        _require_isolated()
        if args.cmd == "install":
            # This file and gen_manifest.py must come from one root-owned
            # directory before the generator is loaded (msg-3414).
            check_trusted_dir(HERE)
            check_trusted_file(HERE / "gen_manifest.py")
            result = install(
                sha=args.sha, mirror=_absolute(args.mirror, "mirror"),
                slots=_absolute(args.slots, "slots"), wheels=_absolute(args.wheels, "wheels"),
                base_python=Path(sys.executable),
            )
        elif args.cmd == "switch":
            result = switch(
                sha=args.sha, slots=_absolute(args.slots, "slots"),
                dropin=_absolute(args.dropin, "dropin"), unit=args.unit,
                user=args.user, group=args.group or args.user,
                base_python=Path(sys.executable),
            )
        else:
            result = verify(sha=args.sha, dropin=_absolute(args.dropin, "dropin"),
                            unit=args.unit, health_url=args.health_url)
    except Refused as exc:
        print(json.dumps({"refused": str(exc)}), file=sys.stderr)
        return 2
    print(json.dumps(result, indent=2, sort_keys=True))
    return 0 if result.get("pass", True) else 1


if __name__ == "__main__":
    sys.exit(main())
