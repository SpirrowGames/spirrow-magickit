"""Ask a *separate process* whether a file's flock is free.

flock is per open file description, so the only answer that means "the
runner still holds it" or "the runner let go of it" is one taken from
outside the process under test. Used by the exclusive-lock tests.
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

#: The holder mimics the service side: opens read-write, as a service's
#: own run lock would, takes the flock, says so, and keeps it until its
#: stdin closes.
_HOLDER = """
import fcntl, os, sys
fd = os.open(sys.argv[1], os.O_RDWR | os.O_CLOEXEC)
fcntl.flock(fd, fcntl.LOCK_EX)
print("held", flush=True)
sys.stdin.read()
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
            [sys.executable, "-I", "-c", _HOLDER, str(self.path)],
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
