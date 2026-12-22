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
