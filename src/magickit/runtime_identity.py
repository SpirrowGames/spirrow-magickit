"""What the running Magickit process reports about itself in ``/health``.

Design: spirrow-magickit/T-magickit-runs-as-dedicated-service-user, r5 §F''',
r6 §F4 and r7 §F5. The operator compares these three values against systemd
and the drop-in after every switch:

* ``pid`` -- must equal ``systemctl show -p MainPID`` (and its starttime must
  not change across the query). It is read live, per request, by the
  ``/health`` handler and is not part of the startup snapshot: a worker
  forked after import would otherwise report its parent's pid (PR #208
  finding 4, ``tests/unit/test_runtime_identity.py::test_health_pid_is_read_live_not_from_the_snapshot``);
* ``revision`` -- must equal the ``REVISION`` of the slot the drop-in points at
  and the sha the operator asked for;
* ``module_path`` -- where ``magickit/__init__.py`` was actually imported from,
  relative to the slot's import root.

Slot layout written by ``ops/service_user/install_slot.py``::

    <slot>/REVISION          the 40-hex sha, written by root
    <slot>/src/              ``git archive`` of that sha (the repository tree)
    <slot>/src/src/          the import root (the repository is a src layout)
    <slot>/venv/             ``sys.prefix`` of the service interpreter

The revision is located from ``sys.prefix`` and never by walking up from the
package (r6 §F4, Obj-5-4). Outside a slot -- a developer checkout, the test
suite -- there is no ``REVISION`` next to the venv and both slot-derived
fields are ``None`` (``tests/unit/test_runtime_identity.py::test_no_revision_file_means_none``).
"""

from __future__ import annotations

import os
import re
import sys
from dataclasses import dataclass
from pathlib import Path

import magickit

_SHA_RE = re.compile(r"[0-9a-f]{40}")

#: Path of the import root inside a slot, relative to the slot root.
IMPORT_ROOT_IN_SLOT = Path("src") / "src"


@dataclass(frozen=True)
class RuntimeIdentity:
    revision: str | None
    module_path: str | None


def slot_root(prefix: str | None = None) -> Path:
    """The slot root: the parent of ``sys.prefix`` (``<slot>/venv``)."""
    return Path(prefix if prefix is not None else sys.prefix).parent


def read_revision(prefix: str | None = None) -> str | None:
    """The slot's ``REVISION``, or ``None`` when absent or not a 40-hex sha."""
    try:
        text = (slot_root(prefix) / "REVISION").read_text(encoding="ascii").strip()
    except (OSError, UnicodeDecodeError):
        return None
    return text if _SHA_RE.fullmatch(text) else None


def module_path(prefix: str | None = None, module_file: str | None = None) -> str | None:
    """``magickit/__init__.py`` relative to the slot import root, or ``None``.

    ``None`` means the package was not imported from under the import root of
    the slot ``sys.prefix`` belongs to -- which, inside a slot, is a failed
    check (r6 §F4). Pinned by
    ``tests/unit/test_runtime_identity.py::test_module_outside_the_import_root_is_none``
    and ``::test_module_in_another_slot_is_none``.

    The slot root is canonicalised on its own, and the import root must then
    sit at ``<canonical slot>/src/src`` with no symlink on the way: an import
    root that is a symlink into another slot is ``None``, not that slot's
    module under this slot's revision (PR #208 finding 5,
    ``::test_import_root_symlinked_into_another_slot_is_none``).
    """
    slot = Path(os.path.realpath(slot_root(prefix)))
    root = slot / IMPORT_ROOT_IN_SLOT
    if Path(os.path.realpath(root)) != root:
        return None
    actual = Path(os.path.realpath(module_file or magickit.__file__))
    try:
        return actual.relative_to(root).as_posix()
    except ValueError:
        return None


def current(prefix: str | None = None, module_file: str | None = None) -> RuntimeIdentity:
    revision = read_revision(prefix)
    return RuntimeIdentity(
        revision=revision,
        module_path=module_path(prefix, module_file) if revision is not None else None,
    )


# The revision is read once, at import (= service start): a slot is never
# rewritten after the installer finishes, and reading it per request would let
# a later on-disk change masquerade as the running code.
STARTUP = current()
