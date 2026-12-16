"""Read the Tier-C rules (六ヶ条) from the spirrow-docs checkout Prismind syncs.

Design: spirrow-magickit ``T-tierc-rules-served-by-magickit`` rev.2
(Bohr msg-2476, Einstein go msg-2477), under the rulings D-1..D-4 of
msg-2472. In short:

* Magickit does not hold, edit or parse the rules (D-2). It reads one blob
  out of a git checkout that Prismind keeps in sync, and returns its bytes
  as text together with the version: the commit sha it was read at and the
  sha256 of the blob bytes.
* Only read-only git plumbing is run: ``config --get``, ``rev-parse``,
  ``merge-base --is-ancestor``, ``cat-file``. No fetch, no checkout, no
  write. Syncing is Prismind's job. ``GIT_OPTIONAL_LOCKS=0`` keeps git from
  taking the index lock Prismind's own sync may want. Partial / promisor
  checkouts are refused (a missing object would be fetched and written;
  tests/unit/test_tierc_rules_source.py::test_partial_clone_is_refused_without_fetching),
  and replacement objects are ignored (tests/unit/test_tierc_rules_source.py::
  test_replacement_objects_are_ignored).
* One call resolves the ref **once** (``base``) and every later step uses
  that sha, so a sync that moves the ref in the middle of a call cannot
  make the returned commit and the returned text come from two versions
  (Obj-1-2 of msg-2474, answered in msg-2476).
* When a read fails, nothing is returned: there is no "last good" copy in
  memory and no cache at all (Obj-1-6). The fallback path for clients is
  their own clone (mindwire side), not a stale answer from here.
* Error reasons are a closed set of codes. They never carry the checkout
  path or the configured ref: those are host values, and these errors are
  returned to MCP and HTTP clients.
"""

from __future__ import annotations

import asyncio
import hashlib
import os
import re
import subprocess
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path, PurePosixPath
from typing import Any

#: Default ref and path (msg-2476 §1). The path is the canonical file's place
#: in spirrow-docs, the same default mindwire uses (spirrow-mindwire
#: T-tierc-rules-source-in-spirrow-docs msg-12397 (b); this thread msg-2790).
#: ``magickit.config.Settings.tierc_docs_path`` takes its default from here;
#: both are pinned to the literal by
#: tests/unit/test_tierc_rules_source.py::test_default_path_is_the_canonical_place.
DEFAULT_REF = "origin/main"
DEFAULT_PATH = "docs/platform/tierc_rules.toml"

#: Per git invocation. Pinned by
#: tests/unit/test_tierc_rules_source.py::test_git_timeout_is_unavailable.
GIT_TIMEOUT_S = 5.0

#: A full lowercase commit sha. Short forms are refused (msg-2476 Obj-1-2).
_SHA40 = re.compile(r"[0-9a-f]{40}")

#: Closed set of reasons for :class:`TierCRulesUnavailable`.
REASON_NOT_CONFIGURED = "not_configured"
REASON_GIT_MISSING = "git_missing"
REASON_GIT_TIMEOUT = "git_timeout"
REASON_GIT_FAILED = "git_failed"
REASON_PATH_MISSING = "path_missing"
REASON_NOT_UTF8 = "not_utf8"
#: The checkout is a partial clone / has a promisor remote: reading a missing
#: object there would fetch it over the network and write it (PR #174 gate
#: objection 2). Refused rather than relying on the git version honouring
#: ``GIT_NO_LAZY_FETCH``.
REASON_PARTIAL_CLONE = "partial_clone"

#: Closed set of reasons for :class:`TierCRulesCommitRejected`.
REASON_MALFORMED_COMMIT = "malformed_commit"
REASON_COMMIT_NOT_ON_REF = "commit_not_on_ref"


class TierCRulesUnavailable(Exception):
    """The rules could not be read. ``reason`` is one of the REASON_* codes."""

    def __init__(self, reason: str) -> None:
        super().__init__(reason)
        self.reason = reason


class TierCRulesCommitRejected(Exception):
    """The requested ``commit`` is malformed or not in the ref's history."""

    def __init__(self, reason: str) -> None:
        super().__init__(reason)
        self.reason = reason


@dataclass(frozen=True)
class TierCRulesSource:
    """Where to read: the checkout, the ref, and the path inside the repo."""

    docs_dir: str
    ref: str = DEFAULT_REF
    path: str = DEFAULT_PATH

    @classmethod
    def from_settings(cls, settings: Any) -> TierCRulesSource | None:
        """Build from settings; ``None`` when no checkout is configured."""
        docs_dir = getattr(settings, "tierc_docs_dir", "") or ""
        if not docs_dir:
            return None
        return cls(
            docs_dir=docs_dir,
            ref=getattr(settings, "tierc_docs_ref", "") or DEFAULT_REF,
            path=getattr(settings, "tierc_docs_path", "") or DEFAULT_PATH,
        )


def _child_env() -> dict[str, str]:
    """Environment for git: not the service's own (it may hold tokens)."""
    env = {
        "PATH": os.environ.get("PATH", "/usr/bin:/bin"),
        "LANG": "C.UTF-8",
        "LC_ALL": "C.UTF-8",
        "GIT_TERMINAL_PROMPT": "0",
        "GIT_OPTIONAL_LOCKS": "0",
        # Local refs/replace/* must not substitute content or ancestry for an
        # approved commit (PR #174 gate objection 1). Also passed as
        # ``--no-replace-objects`` in :func:`_git`.
        "GIT_NO_REPLACE_OBJECTS": "1",
        # git >= 2.44: never lazily fetch a missing promised object. Older git
        # ignores it, which is why partial clones are also refused outright.
        "GIT_NO_LAZY_FETCH": "1",
    }
    # HOME lets git read the service user's own global config exactly as it
    # does today; nothing here adds to it (no safe.directory, msg-2476 Obj-1-1).
    for key in ("HOME", "SYSTEMROOT"):
        if key in os.environ:
            env[key] = os.environ[key]
    return env


def _git(source: TierCRulesSource, *args: str) -> subprocess.CompletedProcess[bytes]:
    """Run one fixed git command in the checkout. No shell; stderr dropped."""
    try:
        return subprocess.run(
            ["git", "--no-replace-objects", "-C", source.docs_dir, *args],
            stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL,
            env=_child_env(),
            timeout=GIT_TIMEOUT_S,
            check=False,
        )
    except FileNotFoundError as e:
        raise TierCRulesUnavailable(REASON_GIT_MISSING) from e
    except subprocess.TimeoutExpired as e:
        raise TierCRulesUnavailable(REASON_GIT_TIMEOUT) from e
    except OSError as e:
        raise TierCRulesUnavailable(REASON_GIT_FAILED) from e


def _is_partial_clone(source: TierCRulesSource) -> bool:
    """True when the checkout could lazily fetch objects (partial / promisor).

    ``extensions.partialClone`` is set by every partial clone; a
    ``remote.<name>.promisor`` set to true makes a remote a promisor even
    without it. Either one means a missing object is fetched on read, so the
    checkout is refused. Pinned by
    tests/unit/test_tierc_rules_source.py::test_partial_clone_is_refused_without_fetching.
    """
    ext = _git(source, "config", "--get", "extensions.partialClone")
    if ext.returncode == 0 and ext.stdout.strip():
        return True
    promisor = _git(source, "config", "--bool", "--get-regexp", r"^remote\..*\.promisor$")
    if promisor.returncode == 0:
        for line in promisor.stdout.decode("utf-8", "replace").splitlines():
            if line.rsplit(" ", 1)[-1].strip() == "true":
                return True
    return False


def _valid_repo_path(path: str) -> bool:
    p = PurePosixPath(path)
    return bool(path) and not p.is_absolute() and ".." not in p.parts and ":" not in path


def _fetch_head_mtime(source: TierCRulesSource) -> str | None:
    """mtime of FETCH_HEAD: when *a* fetch last ran, as a hint only.

    It is not when the ref was updated (a fetch that changes nothing still
    touches it, and a sync that does not fetch never does). It is never used
    to compare versions (msg-2476 Obj-1-7).
    """
    try:
        proc = _git(source, "rev-parse", "--git-path", "FETCH_HEAD")
    except TierCRulesUnavailable:
        return None
    if proc.returncode != 0:
        return None
    rel = proc.stdout.decode("utf-8", "replace").strip()
    fetch_head = Path(rel)
    if not fetch_head.is_absolute():
        fetch_head = Path(source.docs_dir) / fetch_head
    try:
        mtime = fetch_head.stat().st_mtime
    except OSError:
        return None
    return datetime.fromtimestamp(mtime, tz=timezone.utc).isoformat()


def read_rules(source: TierCRulesSource | None, commit: str = "") -> dict[str, Any]:
    """Read the rules at the ref, or at ``commit`` if it is in the ref's history.

    Steps (msg-2476 Obj-1-2), all inside one call:

    1. ``base = rev-parse --verify <ref>^{commit}`` -- resolved once.
    2. If ``commit`` is given: it must be 40 lowercase hex, and
       ``merge-base --is-ancestor <commit> <base>`` against that fixed
       ``base``.
    3. ``cat-file blob <sha>:<path>`` with the sha to read (``commit`` if
       given, else ``base``).

    Returns:
        ``{commit_sha, sha256, path, content, ref, ref_sha, fetch_head_mtime}``.
        ``commit_sha`` is the sha the blob was read at; ``content`` is the blob
        decoded as strict UTF-8, so ``content.encode("utf-8")`` hashes to
        ``sha256``.

    Raises:
        TierCRulesUnavailable: nothing could be read (see REASON_*).
        TierCRulesCommitRejected: ``commit`` is malformed or not on the ref.
    """
    if commit and not _SHA40.fullmatch(commit):
        raise TierCRulesCommitRejected(REASON_MALFORMED_COMMIT)
    if source is None or not source.docs_dir:
        raise TierCRulesUnavailable(REASON_NOT_CONFIGURED)
    if not _valid_repo_path(source.path) or source.ref.startswith("-"):
        raise TierCRulesUnavailable(REASON_NOT_CONFIGURED)

    if _is_partial_clone(source):
        raise TierCRulesUnavailable(REASON_PARTIAL_CLONE)

    proc = _git(source, "rev-parse", "--verify", "--quiet", f"{source.ref}^{{commit}}")
    base = proc.stdout.decode("ascii", "replace").strip()
    if proc.returncode != 0 or not _SHA40.fullmatch(base):
        raise TierCRulesUnavailable(REASON_GIT_FAILED)

    read_sha = base
    if commit:
        anc = _git(source, "merge-base", "--is-ancestor", commit, base)
        if anc.returncode != 0:
            if anc.returncode == 1:
                raise TierCRulesCommitRejected(REASON_COMMIT_NOT_ON_REF)
            # 128 and others: an unknown object is "not on the ref"; anything
            # else is a git failure, told apart by whether the commit exists.
            exists = _git(source, "cat-file", "-e", f"{commit}^{{commit}}")
            if exists.returncode != 0:
                raise TierCRulesCommitRejected(REASON_COMMIT_NOT_ON_REF)
            raise TierCRulesUnavailable(REASON_GIT_FAILED)
        read_sha = commit

    blob = _git(source, "cat-file", "blob", f"{read_sha}:{source.path}")
    if blob.returncode != 0:
        raise TierCRulesUnavailable(REASON_PATH_MISSING)
    data = blob.stdout
    try:
        content = data.decode("utf-8", errors="strict")
    except UnicodeDecodeError as e:
        raise TierCRulesUnavailable(REASON_NOT_UTF8) from e

    return {
        "commit_sha": read_sha,
        "sha256": hashlib.sha256(data).hexdigest(),
        "path": source.path,
        "content": content,
        "ref": source.ref,
        "ref_sha": base,
        "fetch_head_mtime": _fetch_head_mtime(source),
    }


async def read_rules_async(
    source: TierCRulesSource | None, commit: str = ""
) -> dict[str, Any]:
    """:func:`read_rules` off the event loop (git is a blocking subprocess)."""
    return await asyncio.to_thread(read_rules, source, commit)


def error_payload(exc: TierCRulesUnavailable | TierCRulesCommitRejected) -> dict[str, str]:
    """``{error_type, error}`` for clients. Only the reason code, never a path."""
    error_type = (
        "TierCRulesUnavailable"
        if isinstance(exc, TierCRulesUnavailable)
        else "TierCRulesCommitRejected"
    )
    return {"error_type": error_type, "error": exc.reason}


#: ``rules_verified`` values (msg-2476 Obj-1-3). NULL (``None``) = not checked.
VERIFIED_MATCH = "match"
VERIFIED_MISMATCH = "mismatch"
VERIFIED_UNVERIFIABLE = "unverifiable"

_HASH64 = re.compile(r"[0-9a-f]{64}")


def normalise_rules_hash(rules_hash: str) -> str | None:
    """``<hex64>`` or ``sha256:<hex64>`` -> ``<hex64>``; any other shape -> ``None``."""
    bare = rules_hash.removeprefix("sha256:")
    return bare if _HASH64.fullmatch(bare) else None


async def verify_rules_commit(
    source: TierCRulesSource | None, rules_commit: str, rules_hash: str
) -> str:
    """Check that ``rules_commit``'s blob hashes to ``rules_hash`` (msg-2476 §3).

    Reads with :func:`read_rules` (``commit=rules_commit``: ancestry against a
    once-resolved base, then the blob at that commit). Never raises:

    - ``match``: the sha256 of the blob at the commit equals ``rules_hash``.
    - ``mismatch``: it does not, or ``rules_hash`` is not a sha256 at all.
    - ``unverifiable``: the blob could not be read -- the checkout is not
      configured or git failed, or the commit is not (yet) in the
      checkout's ref history. The last is not ``mismatch``: the sender's
      clone may be ahead of the checkout Prismind syncs.

    Pinned by tests/unit/test_tierc_rules_material.py::test_verification_states.
    """
    try:
        out = await read_rules_async(source, rules_commit)
    except (TierCRulesUnavailable, TierCRulesCommitRejected):
        return VERIFIED_UNVERIFIABLE
    except Exception:  # noqa: BLE001 - verification must never block the PUT
        return VERIFIED_UNVERIFIABLE
    expected = normalise_rules_hash(rules_hash)
    if expected is None or out["sha256"] != expected:
        return VERIFIED_MISMATCH
    return VERIFIED_MATCH
