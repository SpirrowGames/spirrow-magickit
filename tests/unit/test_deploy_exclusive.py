"""``exclusive.hold``: non-blocking, fail-closed, and never leaks the lock.

Lock state is judged from another process (``_flock_probe``), which is
what the service is: another program locking the same file.
"""

from __future__ import annotations

import os
import subprocess
import sys
import time
from pathlib import Path

import pytest

from magickit.deploy import exclusive
from magickit.deploy.exclusive import ExclusiveLockError, hold

from ._deploy_marks import requires_real_flock
from ._flock_probe import HOLDER_LIFETIME_S, Holder, probe

requires_mkfifo = pytest.mark.skipif(
    not hasattr(os, "mkfifo"), reason="FIFOs are a POSIX filesystem object"
)


@pytest.fixture
def lock(tmp_path) -> Path:
    path = tmp_path / "state" / "svc.lock"
    path.parent.mkdir()
    path.write_text("")
    return path


@pytest.fixture
def close_spy(monkeypatch):
    """Record every fd ``hold`` closes, and the fd it opened."""
    opened: list[int] = []
    closed: list[int] = []
    real_open, real_close = os.open, os.close

    def spy_open(*args, **kwargs):
        fd = real_open(*args, **kwargs)
        opened.append(fd)
        return fd

    def spy_close(fd):
        closed.append(fd)
        real_close(fd)

    monkeypatch.setattr(exclusive.os, "open", spy_open)
    monkeypatch.setattr(exclusive.os, "close", spy_close)
    return opened, closed


# ── holding ──────────────────────────────────────────────────────


@requires_real_flock
def test_the_lock_is_held_inside_the_block_and_free_after(lock):
    with hold(lock):
        assert probe(lock) == "busy"
    assert probe(lock) == "free"


@requires_real_flock
def test_a_lock_held_by_the_service_is_refused_without_waiting(lock):
    # Bounded by the holder's lifetime: a hold() that waited would get the
    # lock once the holder gave up, run the body, and fail here.
    with Holder(lock):
        started = time.monotonic()
        with pytest.raises(ExclusiveLockError, match="held by another process"):
            with hold(lock):
                pytest.fail("the body must not run")
        assert time.monotonic() - started < HOLDER_LIFETIME_S / 2
    assert probe(lock) == "free"


@requires_real_flock
def test_an_oserror_while_held_is_not_turned_into_a_refusal(lock, monkeypatch, close_spy):
    opened, closed = close_spy
    with pytest.raises(OSError, match="disk full") as info:
        with hold(lock):
            raise OSError("disk full")
    assert not isinstance(info.value, ExclusiveLockError)
    assert closed == opened
    monkeypatch.undo()
    assert probe(lock) == "free"


# ── fail-closed refusals ─────────────────────────────────────────


@requires_real_flock
def test_a_missing_file_is_refused_and_not_created(lock):
    missing = lock.parent / "absent.lock"
    with pytest.raises(ExclusiveLockError):
        with hold(missing):
            pass
    assert not missing.exists()


@requires_real_flock
def test_a_symlink_is_refused_even_to_the_real_lock(lock):
    link = lock.parent / "link.lock"
    link.symlink_to(lock)
    with pytest.raises(ExclusiveLockError):
        with hold(link):
            pass
    assert probe(lock) == "free"


@requires_real_flock
def test_a_directory_is_refused(lock, close_spy):
    opened, closed = close_spy
    with pytest.raises(ExclusiveLockError, match="not a regular file"):
        with hold(lock.parent):
            pass
    assert closed == opened and opened


@requires_real_flock
def test_a_permission_denial_is_refused(lock, monkeypatch):
    def denied(*args, **kwargs):
        raise PermissionError(13, "Permission denied")

    monkeypatch.setattr(exclusive.os, "open", denied)
    with pytest.raises(ExclusiveLockError, match="Permission denied"):
        with hold(lock):
            pass


def test_a_host_without_fcntl_is_refused(lock, monkeypatch):
    monkeypatch.setitem(sys.modules, "fcntl", None)
    with pytest.raises(ExclusiveLockError, match="no fcntl"):
        with hold(lock):
            pass


@requires_real_flock
def test_a_relative_path_is_refused(monkeypatch):
    with pytest.raises(ExclusiveLockError, match="not absolute"):
        with hold(Path("svc.lock")):
            pass


@requires_real_flock
@requires_mkfifo
def test_a_fifo_without_a_writer_is_refused_in_bounded_time(tmp_path):
    """Run in a child so a regression (a blocking open) cannot hang pytest."""
    fifo = tmp_path / "svc.lock"
    os.mkfifo(fifo)
    script = (
        "import sys\n"
        "from pathlib import Path\n"
        "from magickit.deploy.exclusive import ExclusiveLockError, hold\n"
        "try:\n"
        "    with hold(Path(sys.argv[1])):\n"
        "        print('held')\n"
        "except ExclusiveLockError as exc:\n"
        "    print('ExclusiveLockError', exc)\n"
    )
    # pytest puts src/ on sys.path through its own config; a child does not
    # inherit that, so hand it the same directory explicitly.
    src = Path(exclusive.__file__).resolve().parents[2]
    env = {
        **os.environ,
        "PYTHONPATH": os.pathsep.join(filter(None, [str(src), os.environ.get("PYTHONPATH")])),
    }
    child = subprocess.Popen(
        [sys.executable, "-c", script, str(fifo)],
        env=env,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
    )
    try:
        out, err = child.communicate(timeout=20)
    except subprocess.TimeoutExpired:
        child.kill()
        child.communicate()
        pytest.fail("hold() blocked on a FIFO with no writer")
    assert out.startswith("ExclusiveLockError"), (out, err)
    assert "not a regular file" in out


# ── refusals after the flock release it ──────────────────────────


@requires_real_flock
def test_a_refusal_after_the_flock_releases_it_while_the_process_lives(lock, monkeypatch):
    """The file is swapped between open and check: refused, and the
    original inode -- which this process did flock -- is free again
    without this process exiting."""
    moved = lock.parent / "original.lock"
    real_lstat = os.lstat

    def swap_then_lstat(path, *args, **kwargs):
        os.rename(lock, moved)
        Path(lock).write_text("")
        return real_lstat(path, *args, **kwargs)

    monkeypatch.setattr(exclusive.os, "lstat", swap_then_lstat)
    with pytest.raises(ExclusiveLockError, match="replaced"):
        with hold(lock):
            pass
    monkeypatch.undo()
    assert probe(moved) == "free"


@requires_real_flock
def test_a_hard_linked_lock_is_refused_and_released(lock):
    os.link(lock, lock.parent / "alias.lock")
    with pytest.raises(ExclusiveLockError, match="2 links"):
        with hold(lock):
            pass
    assert probe(lock) == "free"


@requires_real_flock
@pytest.mark.parametrize("seam", ["fstat", "flock", "lstat"])
def test_every_failure_while_taking_closes_the_descriptor(lock, monkeypatch, close_spy, seam):
    import fcntl

    opened, closed = close_spy

    def boom(*args, **kwargs):
        raise OSError(5, f"{seam} failed")

    if seam == "flock":
        monkeypatch.setattr(fcntl, "flock", boom)
    else:
        monkeypatch.setattr(exclusive.os, seam, boom)

    with pytest.raises(ExclusiveLockError, match=f"{seam} failed"):
        with hold(lock):
            pass
    assert opened and closed == opened
    monkeypatch.undo()
    assert probe(lock) == "free"


@requires_real_flock
def test_a_failing_close_does_not_replace_what_the_body_did(lock, monkeypatch):
    """close() releases the descriptor and then reports an error: the body's
    own outcome -- a normal exit, or its exception -- is what the caller sees."""
    real_close = os.close
    lock_st = os.stat(lock)
    failed: list[int] = []

    def close_then_fail(fd):
        # Only the descriptor open on the lock file fails.
        try:
            st = os.fstat(fd)
            is_lock = (st.st_dev, st.st_ino) == (lock_st.st_dev, lock_st.st_ino)
        except OSError:
            is_lock = False
        real_close(fd)
        if is_lock:
            failed.append(fd)
            raise OSError(5, "close reported an error")

    monkeypatch.setattr(exclusive.os, "close", close_then_fail)

    with hold(lock):
        pass

    with pytest.raises(ValueError, match="the body's own"):
        with hold(lock):
            raise ValueError("the body's own error")

    monkeypatch.undo()
    assert len(failed) == 2
    assert probe(lock) == "free"
