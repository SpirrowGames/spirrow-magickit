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
        f"    !/usr/bin/c {SECRET}\n"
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
    assert ops["command_paths"] == ["/usr/bin/a", "/usr/bin/b", "!/usr/bin/c"]
    # An include this summary does not follow blocks a passing P1.
    assert {"file": str(etc / "sudoers.d" / "tricky"), "error": "include-not-followed"} in rows
    assert proc.returncode == 3
    assert not any(r.get("user") == "x" for r in rows)


def _sudoers_rows(tmp_path, body):
    etc = _fake_etc(tmp_path)
    (etc / "sudoers.d" / "case").write_text(body)
    cfg = tmp_path / "c.json"
    cfg.write_text("{}")
    proc = subprocess.run(
        [sys.executable, "-I", "-S", str(SCRIPT), "--config", str(cfg),
         "--proc", str(_fake_proc(tmp_path)), "--etc", str(etc)],
        capture_output=True, text=True,
    )
    rows = [r for r in json.loads(proc.stdout)["sudoers"]
            if r["file"] == str(etc / "sudoers.d" / "case")]
    return proc, rows


@pytest.mark.parametrize("body, error", [
    # #218 r1 objection 1: an escaped comma must not turn an argument into a "path".
    ("ops ALL=/usr/bin/tool prefix\\,/private/" + SECRET + "\n", "unsupported-escape"),
    # objection 2: numeric ids in the user and Runas positions.
    ("#1000 ALL=/usr/bin/systemctl\n", "unsupported-numeric-id"),
    ("ops ALL=(#1000) /usr/bin/systemctl\n", "unsupported-numeric-id"),
    # objection 3: several users, several host clauses, an unparsed command.
    ("alice, bob ALL=/usr/bin/id\n", "unsupported-user-spec"),
    ("ops ALL=/usr/bin/a : web=/usr/bin/b\n", "unsupported-host-clauses"),
    ("ops ALL=" + SECRET.lower() + "\n", "unparsed-command"),
])
def test_unsupported_sudoers_syntax_is_an_error_row(tmp_path, body, error):
    proc, rows = _sudoers_rows(tmp_path, body)
    assert rows == [{"file": rows[0]["file"], "error": error}]
    assert SECRET not in proc.stdout and SECRET.lower() not in proc.stdout
    assert proc.returncode == 3


def test_an_unresolved_user_filter_is_not_widened_to_every_process(tmp_path):
    # #218 r1 objection 4.
    proc = _run(tmp_path, {"users": ["no-such-service-account-x"]})
    report = json.loads(proc.stdout)
    assert report["processes"] == []
    assert report["unresolved_users"] == ["no-such-service-account-x"]
    assert proc.returncode == 3


def test_a_substitute_proc_tree_is_never_judged(tmp_path):
    # #218 r1 objection 9: the CLI fixture tree gives unknown, not a verdict.
    proc = _run(tmp_path, {"access": [{"pid": 4242, "path": "/etc/hostname"}]})
    assert json.loads(proc.stdout)["access"][0]["reason"] == "proc-overridden"


def test_process_rows_carry_the_discovery_starttime(tmp_path):
    # #218 r1 objection 6: the identity judged is tied to discovery.
    report = json.loads(_run(tmp_path, {}).stdout)
    assert next(r for r in report["processes"] if r["pid"] == 4242)["starttime"] == "777"


def test_root_judgement_refuses_a_pid_reused_since_discovery():
    if os.geteuid() != 0:
        pytest.skip("judge reaches the starttime check only as root")
    assert _inventory_module().judge(Path("/proc"), os.getpid(), "/etc/hostname", "0") == {
        "verdict": "unknown", "reason": "pid-reused"}


def test_a_relative_path_is_unknown():
    # #218 r1 objection 5.
    assert _inventory_module().judge(Path("/proc"), os.getpid(), "config/key") == {
        "verdict": "unknown", "reason": "relative-path"}


@pytest.mark.parametrize("status", [
    "Uid:\t1000\t1000\t1000\t1000\nGid:\t1000\t1000\t1000\t1000\nGroups:\t\n",
    "Uid:\t1000\t1000\t1000\t1000\nGid:\t1000\t1000\t1000\t1000\nCapEff:\t0\n",
    "Uid:\t1000\nGid:\t1000\nGroups:\t\nCapEff:\t0\n",
    "Uid:\t1000\t1000\t1000\tx\nGid:\t1000\t1000\t1000\t1000\nGroups:\t\nCapEff:\t0\n",
])
def test_incomplete_status_is_unknown(tmp_path, status):
    # #218 r1 objection 8: missing CapEff, missing Groups, short or non-numeric ids.
    proc = _fake_proc(tmp_path)
    (proc / "4242" / "status").write_text(status)
    st, why = _inventory_module()._plain(proc, 4242, {})
    assert st is None and why == "status-incomplete"


@pytest.mark.parametrize("body", [
    # #218 r2 objection 4: comment text is not policy.
    "ops ALL=/usr/bin/id # approved in ticket #1234\n",
    "ops ALL=/usr/bin/id # see C:\\notes\n",
    "# standalone comment with #1234 and a \\ backslash\nops ALL=/usr/bin/id\n",
])
def test_comments_do_not_turn_a_valid_spec_into_an_error(tmp_path, body):
    proc, rows = _sudoers_rows(tmp_path, body)
    assert len(rows) == 1 and "error" not in rows[0], rows
    assert proc.returncode == 0


@pytest.mark.parametrize("pid", ["/tmp/fabricated-process", "../../tmp/x", "4242", True, 0, -1])
def test_a_configured_pid_must_be_a_positive_int(pid):
    # #218 r2 objection 1: a string pid could replace the /proc prefix.
    assert _inventory_module().judge(Path("/proc"), pid, "/etc/hostname") == {
        "verdict": "unknown", "reason": "invalid-pid"}


def test_a_discovery_snapshot_spanning_a_pid_reuse_is_not_judged(tmp_path, monkeypatch):
    # #218 r2 objection 2: starttime changes while the discovery fields are read.
    mod = _inventory_module()
    proc = _fake_proc(tmp_path)
    seen = iter(["777", "778"])
    monkeypatch.setattr(mod, "_starttime", lambda _proc, _pid: next(seen))
    monkeypatch.setattr(mod, "judge", lambda *a: pytest.fail("judged an inconsistent snapshot"))
    report, code = mod.run(
        {"access": [{"unit": "spirrow-magickit.service", "path": "/etc/hostname"}]},
        proc, _fake_etc(tmp_path))
    row = next(r for r in report["processes"] if r["pid"] == 4242)
    assert row["starttime"] is None and row["snapshot"] == "inconsistent"
    assert report["access"][0]["reason"] == "discovery-inconsistent"
    assert code == 3


def test_reaping_gives_up_on_a_child_that_never_exits(monkeypatch):
    # #218 r2 objection 3: a child that stays unreaped does not block the parent.
    mod = _inventory_module()
    flags_seen = []

    def waitpid(pid, flags):
        flags_seen.append(flags)
        return (0, 0)

    monkeypatch.setattr(mod.os, "waitpid", waitpid)
    assert mod._reap(12345, 0.2) is False
    # r3 advisory 4: every wait is non-blocking.
    assert flags_seen and all(f == os.WNOHANG for f in flags_seen)


def test_a_discovery_whose_second_read_fails_is_not_verified(tmp_path, monkeypatch):
    # #218 r3 objection 1: the process exits between the two starttime reads.
    mod = _inventory_module()
    proc = _fake_proc(tmp_path)
    reads = []

    def starttime(_proc, _pid):
        reads.append(1)
        if len(reads) > 1:
            raise FileNotFoundError
        return "777"

    monkeypatch.setattr(mod, "_starttime", starttime)
    monkeypatch.setattr(mod, "judge", lambda *a: pytest.fail("judged an unverified snapshot"))
    report, code = mod.run(
        {"access": [{"unit": "spirrow-magickit.service", "path": "/etc/hostname"}]},
        proc, _fake_etc(tmp_path))
    row = next(r for r in report["processes"] if r["pid"] == 4242)
    assert row["starttime"] is None and row["snapshot"] == "inconsistent"
    assert report["access"][0]["reason"] == "discovery-inconsistent"
    assert code == 3


# --- the privileged access judgement (#207 round 1 finding 19) -------------
#
# These run as root on the `inventory-as-root` job of
# .github/workflows/service-user-inventory.yml, which sets
# INVENTORY_REQUIRE_ROOT=1: there, not being root fails instead of skipping,
# and the job fails unless every selected test passed and none was skipped.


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


def test_root_judgement_calls_a_device_unknown(nobody_process):
    # #218 r1 objection 10: a device's type comes from an O_PATH handle and
    # the device is reported unknown rather than probed.
    assert _inventory_module().judge(Path("/proc"), nobody_process, "/dev/null") == {
        "verdict": "unknown", "reason": "special-file"}
