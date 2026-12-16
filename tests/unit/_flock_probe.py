"""Ask a *separate process* whether a file's flock is free.

flock is per open file description, so an independent open in the same
process would conflict too; a separate process is used because it is
what the service is -- another program locking the same file -- and it
cannot share anything with the runner by accident. Used by the
exclusive-lock tests.
"""

from __future__ import annotations

import subprocess
import sys
from pathlib import Path

_PROBE = """
import errno, fcntl, os, sys
fd = os.open(sys.argv[1], os.O_RDONLY | os.O_CLOEXEC)
try:
    fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
except BlockingIOError:
    print("busy")
else:
    print("free")
"""

#: How long a :class:`Holder` keeps the lock at most. Bounded on purpose:
#: if the code under test ever waited for the lock instead of refusing
#: it, the holder lets go after this long, the waiter gets the lock, and
#: the test fails on that -- rather than both sides waiting forever.
HOLDER_LIFETIME_S = 15.0

#: The holder mimics the service side: opens read-write, as a service's
#: own run lock would, takes the flock, says so, and keeps it until its
#: stdin closes or HOLDER_LIFETIME_S passes, whichever is first.
_HOLDER = """
import fcntl, os, select, sys
fd = os.open(sys.argv[1], os.O_RDWR | os.O_CLOEXEC)
fcntl.flock(fd, fcntl.LOCK_EX)
print("held", flush=True)
select.select([sys.stdin], [], [], float(sys.argv[2]))
"""


def probe(path: Path) -> str:
    """``"free"`` or ``"busy"``, as seen from another process."""
    out = subprocess.run(
        [sys.executable, "-I", "-c", _PROBE, str(path)],
        capture_output=True,
        text=True,
        timeout=30,
        check=True,
    )
    return out.stdout.strip()


class Holder:
    """Another process holding ``path``'s flock for the ``with`` block."""

    def __init__(self, path: Path) -> None:
        self.path = path
        self.proc: subprocess.Popen | None = None

    def __enter__(self) -> Holder:
        self.proc = subprocess.Popen(
            [sys.executable, "-I", "-c", _HOLDER, str(self.path), str(HOLDER_LIFETIME_S)],
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            text=True,
        )
        assert self.proc.stdout is not None
        assert self.proc.stdout.readline().strip() == "held"
        return self

    def __exit__(self, *exc) -> None:
        assert self.proc is not None
        assert self.proc.stdin is not None
        self.proc.stdin.close()
        self.proc.wait(timeout=30)
        if self.proc.stdout is not None:
            self.proc.stdout.close()
