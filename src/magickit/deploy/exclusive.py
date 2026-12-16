"""A target's own exclusive lock, held by the runner for the whole deploy.

Some services run work of their own that must not overlap a deploy -- a
nightly batch that reads the code tree, say -- and serialise it with a
lock file they own. :attr:`DeployTarget.exclusive_lock
<magickit.deploy.registry.DeployTarget.exclusive_lock>` names that file,
and :func:`hold` takes it for the runner: non-blocking, and refusing in
every case it cannot prove it holds the *same* file the service locks.

The lock is the service's, not magickit's. The runner never creates it,
never writes it, and never replaces it; a missing file is a refusal, not
a cue to make one.

Assumption the mechanism rests on (it cannot check it): every ancestor
directory of the lock path, and the lock's own directory, is writable
only by principals the service already trusts to run unserialised work.
Whoever can write the lock's directory can unlink the file and create a
new one, after which the runner and the service lock different inodes.
:func:`hold` detects a swap that happens between opening and checking,
but nothing a reader does can stop one made after the check; that part
is the directory permissions' job, and confirming them belongs to
registering a target, not to this module.
"""

from __future__ import annotations

import os
import stat
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path

from magickit.utils.logging import get_logger

logger = get_logger(__name__)


class ExclusiveLockError(Exception):
    """The target's exclusive lock could not be taken. Nothing was held.

    Deliberately not an :class:`OSError` subclass, so a caller catching
    this cannot mistake an ``OSError`` raised while the lock was *held*
    for a failure to take it.
    """


@contextmanager
def hold(path: Path) -> Iterator[None]:
    """Take ``path``'s ``flock`` exclusively without waiting, and hold it.

    Refuses, with :class:`ExclusiveLockError`, when the path is relative,
    missing, a symlink, not a regular file (a FIFO included -- it is
    opened ``O_NONBLOCK`` so a writerless FIFO cannot stall the open), not
    readable, already locked, swapped for another inode between the open
    and the check, hard-linked elsewhere, or when the host has no
    ``fcntl`` at all. Pinned by ``tests/unit/test_deploy_exclusive.py``.

    Only the taking is translated into :class:`ExclusiveLockError`. An
    exception raised by the body of the ``with`` propagates unchanged
    (``tests/unit/test_deploy_exclusive.py::
    test_an_oserror_while_held_is_not_turned_into_a_refusal``), and the
    descriptor is closed -- releasing the lock -- on every way out,
    including a refusal after the ``flock`` succeeded
    (``tests/unit/test_deploy_exclusive.py::
    test_a_refusal_after_the_flock_releases_it_while_the_process_lives``).

    The descriptor is ``O_CLOEXEC``, which closes it in a child at a
    successful ``exec``. It does nothing for a child that forks without
    exec'ing: such a child keeps the open file description, and the lock
    with it, after the runner closes its descriptor. Measured at the
    commit that added this paragraph, on 2026-12-16, by searching
    ``src/magickit/deploy/`` for ``os.fork`` and ``multiprocessing``: no
    hits, so the deploy code started children only through
    :mod:`subprocess`, which execs.

    An error from closing the descriptor is logged, not raised. Linux
    releases the descriptor even when ``close`` reports an error
    (close(2)), and raising here would replace the body's own exception -- or turn a
    deploy whose result is already recorded into a crash
    (``tests/unit/test_deploy_exclusive.py::
    test_a_failing_close_does_not_replace_what_the_body_did``).
    """
    try:
        import fcntl
    except ImportError as exc:
        raise ExclusiveLockError(
            f"cannot take {path}: this host has no fcntl.flock, so the exclusion "
            "the target relies on cannot be provided"
        ) from exc

    if not path.is_absolute():
        raise ExclusiveLockError(f"exclusive lock path {path} is not absolute")

    flags = os.O_RDONLY | os.O_NOFOLLOW | os.O_CLOEXEC | os.O_NONBLOCK
    try:
        fd = os.open(path, flags)
    except OSError as exc:
        raise ExclusiveLockError(f"cannot open {path}: {exc}") from exc

    try:
        try:
            opened = os.fstat(fd)
            if not stat.S_ISREG(opened.st_mode):
                raise ExclusiveLockError(f"{path} is not a regular file")
            try:
                fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError as exc:
                raise ExclusiveLockError(
                    f"{path} is held by another process; the target is busy"
                ) from exc
            # Checked after the flock, on what the path names *now*: a
            # file swapped in after our open, or a hard link added at any
            # point up to here, means the lock we hold may not be the one
            # the service takes.
            current = os.lstat(path)
            if (current.st_dev, current.st_ino) != (opened.st_dev, opened.st_ino):
                raise ExclusiveLockError(
                    f"{path} was replaced while it was being locked; refusing to "
                    "hold a lock on a file the service no longer uses"
                )
            if current.st_nlink != 1:
                raise ExclusiveLockError(
                    f"{path} has {current.st_nlink} links; a lock file reachable "
                    "under another name is refused"
                )
        except OSError as exc:
            raise ExclusiveLockError(f"cannot lock {path}: {exc}") from exc
        yield
    finally:
        try:
            os.close(fd)
        except OSError:
            logger.exception("Closing the exclusive lock descriptor failed", path=str(path))
