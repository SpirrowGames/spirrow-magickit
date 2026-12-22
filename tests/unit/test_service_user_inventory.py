"""P1 inventory: output allow-list (service-user r2 §D) and unknown handling (r5 §D''')."""

from __future__ import annotations

import json
import os
import subprocess
import sys
from pathlib import Path

import pytest

pytestmark = pytest.mark.skipif(os.name != "posix", reason="pwd/grp and /proc layout are POSIX")

SCRIPT = Path(__file__).resolve().parents[2] / "ops" / "service_user" / "inventory.py"
SECRET = "DUMMY-SECRET-7f3a9c"


def _fake_proc(root: Path) -> Path:
    proc = root / "proc"
    p = proc / "4242"
    (p / "ns").mkdir(parents=True)
    (p / "status").write_text(
        "Name:\tx\nPPid:\t1\nUid:\t1000\t1000\t1000\t1000\nGid:\t1000\t1000\t1000\t1000\n"
        "Groups:\t27 1000\nCapEff:\t0000000000000000\n"
    )
    (p / "stat").write_text("4242 (x) S " + " ".join(["0"] * 18) + " 777 0 0\n")
    (p / "cgroup").write_text("0::/system.slice/spirrow-magickit.service\n")
    (p / "environ").write_bytes(f"DB_PASSWORD={SECRET}\0".encode())
    (p / "cmdline").write_bytes(f"python\0--token\0{SECRET}\0".encode())
    return proc


def _fake_etc(root: Path) -> Path:
    etc = root / "etc"
    (etc / "sudoers.d").mkdir(parents=True)
    (etc / "sudoers").write_text("root ALL=(ALL:ALL) ALL\n")
    (etc / "sudoers.d" / "svc").write_text(
        f"sgadmin ALL=(root) NOPASSWD: /usr/bin/systemctl restart x --token={SECRET}\n"
    )
    (etc / "nsswitch.conf").write_text("passwd: files systemd\ngroup: files\nhosts: dns\n")
    return etc


def _run(tmp_path, config):
    cfg = tmp_path / "c.json"
    cfg.write_text(json.dumps(config))
    env = {**os.environ, "SECRET_IN_ENV": SECRET}
    return subprocess.run(
        [sys.executable, "-I", "-S", str(SCRIPT), "--config", str(cfg),
         "--proc", str(_fake_proc(tmp_path)), "--etc", str(_fake_etc(tmp_path))],
        capture_output=True, text=True, env=env,
    )


def test_dummy_secret_never_reaches_stdout_or_stderr(tmp_path):
    proc = _run(tmp_path, {
        "paths": [str(tmp_path / "proc" / "4242" / "environ")],
        "access": [{"unit": "spirrow-magickit.service", "path": "/etc/shadow"}],
    })
    assert SECRET not in proc.stdout
    assert SECRET not in proc.stderr
    report = json.loads(proc.stdout)
    row = next(r for r in report["processes"] if r["pid"] == 4242)
    assert row["uid"] == [1000] * 4 and row["groups"] == [27, 1000]
    assert row["unit"] == "spirrow-magickit.service"
    sudo = next(r for r in report["sudoers"] if r["user"] == "sgadmin")
    assert sudo["command_paths"] == ["/usr/bin/systemctl"]
    assert report["nsswitch"] == {"passwd": "files systemd", "group": "files", "initgroups": None}


def test_a_boundary_unknown_stops_the_move(tmp_path):
    # Not root here, so every judgement is unknown: exit 3 (do not go to step 2).
    if os.geteuid() == 0:
        pytest.skip("runs as root")
    proc = _run(tmp_path, {"access": [{"pid": 4242, "path": "/etc/hostname"}]})
    assert proc.returncode == 3
    assert json.loads(proc.stdout)["access"][0]["verdict"] == "unknown"


def test_a_non_boundary_unknown_does_not_stop(tmp_path):
    if os.geteuid() == 0:
        pytest.skip("runs as root")
    proc = _run(tmp_path, {"access": [{"pid": 4242, "path": "/etc/hostname", "boundary": False}]})
    assert proc.returncode == 0


def test_a_boundary_pair_with_no_process_fails_instead_of_being_skipped(tmp_path):
    # #207 round 1 finding 2: a missing unit must not let P1 pass silently.
    proc = _run(tmp_path, {"access": [{"unit": "no-such.service", "path": "/etc/hostname"}]})
    assert proc.returncode == 3
    row = json.loads(proc.stdout)["access"][0]
    assert row["verdict"] == "unknown" and row["reason"] == "no-process-for-pair"


def test_process_rows_carry_the_cgroup_path(tmp_path):
    # #207 round 1 finding 17: enough to rebuild the process tree.
    report = json.loads(_run(tmp_path, {}).stdout)
    row = next(r for r in report["processes"] if r["pid"] == 4242)
    assert row["cgroup"] == "/system.slice/spirrow-magickit.service"
    assert row["ppid"] == 1


def test_sudoers_summary_never_echoes_arguments(tmp_path):
    # #207 round 1 finding 1: command names only, whatever the spelling.
    etc = _fake_etc(tmp_path)
    (etc / "sudoers.d" / "tricky").write_text(
        f"ops ALL=(root) NOPASSWD:/usr/bin/a {SECRET}, (svc) SETENV: sha256:abc /usr/bin/b {SECRET}, \\\n"
        f"    !/usr/bin/c {SECRET}, weird={SECRET}\n"
        "@include /etc/elsewhere\n"
    )
    (etc / "sudoers.d" / "skipped.conf").write_text(f"x ALL=(root) /usr/bin/z {SECRET}\n")
    cfg = tmp_path / "c.json"
    cfg.write_text("{}")
    proc = subprocess.run(
        [sys.executable, "-I", "-S", str(SCRIPT), "--config", str(cfg),
         "--proc", str(_fake_proc(tmp_path)), "--etc", str(etc)],
        capture_output=True, text=True,
    )
    assert SECRET not in proc.stdout and SECRET not in proc.stderr
    rows = json.loads(proc.stdout)["sudoers"]
    ops = next(r for r in rows if r.get("user") == "ops")
    assert ops["command_paths"] == ["/usr/bin/a", "/usr/bin/b", "!/usr/bin/c", "unparsed"]
    # An include this summary does not follow blocks a passing P1.
    assert {"file": str(etc / "sudoers.d" / "tricky"), "error": "include-not-followed"} in rows
    assert proc.returncode == 3
    assert not any(r.get("user") == "x" for r in rows)


# --- the privileged access judgement (#207 round 1 finding 19) -------------
#
# These run as root on the `inventory-as-root` job of
# .github/workflows/service-user-inventory.yml, which sets
# INVENTORY_REQUIRE_ROOT=1: there, not being root fails instead of skipping,
# and the job also fails unless both tests report "passed".


def _require_root():
    if os.geteuid() == 0:
        return
    if os.environ.get("INVENTORY_REQUIRE_ROOT") == "1":
        pytest.fail("INVENTORY_REQUIRE_ROOT=1 but not running as root")
    pytest.skip("needs root")


def _inventory_module():
    import importlib.util
    spec = importlib.util.spec_from_file_location("inventory_under_test", SCRIPT)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


@pytest.fixture
def nobody_process():
    _require_root()
    proc = subprocess.Popen(["sleep", "60"], user=65534, group=65534, extra_groups=[])
    try:
        yield proc.pid
    finally:
        proc.kill()
        proc.wait()


@pytest.fixture
def shared_dir():
    import tempfile
    d = Path(tempfile.mkdtemp(dir="/tmp"))
    os.chmod(d, 0o755)
    yield d
    for p in d.iterdir():
        p.unlink()
    d.rmdir()


def test_root_judgement_allows_a_readable_file(nobody_process, shared_dir):
    f = shared_dir / "readable"
    f.write_text("x")
    os.chmod(f, 0o644)
    assert _inventory_module().judge(Path("/proc"), nobody_process, str(f)) == {"verdict": "allowed"}


def test_root_judgement_denies_an_unreadable_file(nobody_process, shared_dir):
    f = shared_dir / "private"
    f.write_text("x")
    os.chmod(f, 0o600)
    assert _inventory_module().judge(Path("/proc"), nobody_process, str(f)) == {"verdict": "denied"}


def test_root_judgement_does_not_block_on_a_fifo(nobody_process, shared_dir):
    # #207 round 1 finding 5: a FIFO with no writer is unknown, not a hang.
    fifo = shared_dir / "fifo"
    os.mkfifo(fifo, 0o644)
    assert _inventory_module().judge(Path("/proc"), nobody_process, str(fifo)) == {
        "verdict": "unknown", "reason": "special-file"}
