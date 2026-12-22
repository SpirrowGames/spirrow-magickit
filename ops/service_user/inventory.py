"""P1 inventory for the service-user move (read-only; run by a human as root).

Design: spirrow-magickit/T-magickit-runs-as-dedicated-service-user --
r1 §3 (msg-3144: collected by hand, not by a new probe), r2 §A/§C/§D
(msg-3146), r3 §D' (msg-3280), r4 §D'' (msg-3282), r5 §D''' (msg-3284),
r4 §J / msg-3265 item 1 (name-service lines).

    sudo /usr/bin/python3 -I -S inventory.py --config inventory.json > p1.json

Output allow-list (r2 §D). Only these ever reach stdout or stderr:

* per process: pid, the four uid and four gid values, supplementary groups,
  the systemd unit (from the cgroup path), the realpath of the executable;
* per path: owner, group, mode;
* sudoers: per user spec, the user and the command *paths* (no arguments,
  never the raw line);
* name service: only the ``passwd:``, ``group:`` and ``initgroups:`` lines;
* group judgement: members of each principal group and the accounts whose
  primary gid is that group;
* access verdicts: ``allowed`` / ``denied`` / ``unknown`` with a reason code.

Never output: environment values, command lines, raw sudoers lines, file
contents. Pinned by
``tests/unit/test_service_user_inventory.py::test_dummy_secret_never_reaches_stdout_or_stderr``.

Access judgement (r4 §D'', r5 §D'''): judged automatically only for a plain
process -- the four uid values equal, the four gid values equal, CapEff 0,
the same user/pid/mnt namespaces as this inspector, LSM label unconfined,
and the same starttime before and after. The check runs in a forked child
that takes exactly the target's gid, groups and uid (an empty Groups line
clears the groups), records its own /proc/self/status, then opens the path
and reads one byte that is discarded. Everything else is ``unknown`` and is
not re-judged by hand (r5 §D'''). Any unknown on a trust-boundary pair makes
the exit status 3: the move does not proceed to step 2.
"""

from __future__ import annotations

import argparse
import grp
import json
import os
import pwd
import re
import select
import signal
import stat
import sys
import time
from pathlib import Path

PROC = Path("/proc")


def _status(proc: Path, pid: int | str) -> dict[str, list[str]]:
    out: dict[str, list[str]] = {}
    for line in (proc / str(pid) / "status").read_text().splitlines():
        key, _, value = line.partition(":")
        if key in ("Uid", "Gid", "Groups", "CapEff", "PPid"):
            out[key] = value.split()
    return out


def _starttime(proc: Path, pid: int | str) -> str:
    return (proc / str(pid) / "stat").read_text().rsplit(")", 1)[1].split()[19]


def _cgroup(proc: Path, pid: int | str) -> str | None:
    """The unified (v2) cgroup path, or the first hierarchy's path."""
    try:
        lines = (proc / str(pid) / "cgroup").read_text().splitlines()
    except OSError:
        return None
    paths = [line.split(":", 2) for line in lines if line.count(":") >= 2]
    for hid, _, path in paths:
        if hid == "0":
            return path
    return paths[0][2] if paths else None


def _unit(proc: Path, pid: int | str) -> str | None:
    path = _cgroup(proc, pid)
    if path is None:
        return None
    for part in reversed(path.split("/")):
        if part.endswith((".service", ".scope")):
            return part
    return None


def processes(proc: Path, uids: set[int] | None) -> list[dict]:
    rows = []
    for entry in sorted(proc.iterdir(), key=lambda p: p.name):
        if not entry.name.isdigit():
            continue
        try:
            # Discovery is one process only if its starttime is the same
            # before and after the fields are read (#218 r2 objection 2).
            first = _starttime(proc, entry.name)
            st = _status(proc, entry.name)
            if uids is not None and int(st["Uid"][0]) not in uids:
                continue
            try:
                exe = os.path.realpath(entry / "exe")
            except OSError:
                exe = None
            row = {
                "pid": int(entry.name),
                "ppid": int(st["PPid"][0]) if st.get("PPid") else None,
                "uid": [int(x) for x in st["Uid"]],
                "gid": [int(x) for x in st["Gid"]],
                "groups": [int(x) for x in st.get("Groups", [])],
                "unit": _unit(proc, entry.name),
                "cgroup": _cgroup(proc, entry.name),
                "exe": exe,
                "starttime": first,
            }
            # A second read that fails (the process exited) is as unverified
            # as one that differs (#218 r3 objection 1).
            try:
                second = _starttime(proc, entry.name)
            except (OSError, IndexError):
                second = None
            if second != first:
                row["starttime"] = None
                row["snapshot"] = "inconsistent"
            rows.append(row)
        except (OSError, KeyError, ValueError):
            continue
    return rows


def path_facts(paths: list[str]) -> list[dict]:
    rows = []
    for p in paths:
        try:
            st = os.lstat(p)
        except OSError as exc:
            rows.append({"path": p, "error": type(exc).__name__})
            continue
        rows.append({
            "path": p,
            "owner": st.st_uid,
            "group": st.st_gid,
            "mode": oct(stat.S_IMODE(st.st_mode)),
            "type": "symlink" if stat.S_ISLNK(st.st_mode) else "dir" if stat.S_ISDIR(st.st_mode) else "file",
        })
    return rows


_RUNAS = re.compile(r"^\([^)]*\)\s*")
_TAGS = re.compile(r"^(?:[A-Z_]+:\s*)+")
_DIGEST = re.compile(r"^(?:sha224|sha256|sha384|sha512):\S+\s+")
_COMMAND_NAME = re.compile(r"^!?(?:/[^\s,]*|[A-Z][A-Z0-9_]*)$")


def _command_name(cmd: str) -> str:
    """The command's path or alias name, never an argument (#207 r1 finding 1).

    Strips a Runas spec, tags (``NOPASSWD:`` with or without a space) and a
    digest, then keeps only the first word, and only if it is a path, an alias
    name or ``ALL``. Anything else is ``unparsed`` rather than echoed. Pinned by
    ``tests/unit/test_service_user_inventory.py::test_sudoers_summary_never_echoes_arguments``.
    """
    cmd = cmd.strip()
    for pattern in (_RUNAS, _TAGS, _DIGEST, _TAGS):
        cmd = pattern.sub("", cmd, count=1)
    word = cmd.split()[0] if cmd.split() else ""
    return word if _COMMAND_NAME.match(word) else "unparsed"


def _logical_lines(text: str) -> list[str]:
    out, cur = [], ""
    for raw in text.splitlines():
        cur += raw
        if cur.endswith("\\"):
            cur = cur[:-1] + " "
            continue
        out.append(cur)
        cur = ""
    if cur:
        out.append(cur)
    return out


_PRINCIPAL = re.compile(r"^%?[A-Za-z_][A-Za-z0-9_.-]*$")


def _user_spec(raw: str) -> tuple[str, str]:
    """The line without its comment, or an error reason.

    A backslash escape (``\\,``) or a numeric id (``#1000``) is not
    supported: either would make the split below wrong, so the line becomes
    an error row instead of names (#218 r1 objections 1, 2).
    """
    # A comment starts at a ``#`` that is not a numeric id, so comment text
    # (``# ticket #1234``, a backslash) is never validated as policy (#218 r2
    # objection 4). ``#1234 ...`` stays an id, and so an error row.
    boundary = re.search(r"#(?!-?[0-9])", raw)
    policy = raw[:boundary.start()] if boundary else raw
    if "\\" in policy:
        return "", "unsupported-escape"
    if re.search(r"#-?[0-9]", policy):
        return "", "unsupported-numeric-id"
    return policy.strip(), ""


def sudoers_summary(files: list[Path], covered_dirs: set[str]) -> list[dict]:
    """User and command names per user spec. Never the raw line or arguments.

    An include this summary does not follow is an ``error`` row, so P1 cannot
    pass with part of the sudo policy unread.
    """
    rows = []
    for f in files:
        try:
            text = f.read_text()
        except OSError as exc:
            rows.append({"file": str(f), "error": type(exc).__name__})
            continue
        for raw in _logical_lines(text):
            stripped = raw.strip()
            if stripped.startswith(("@include", "#include")):
                parts = stripped.split()
                if not (parts[0] in ("@includedir", "#includedir") and len(parts) == 2
                        and parts[1] in covered_dirs):
                    rows.append({"file": str(f), "error": "include-not-followed"})
                continue
            line, why = _user_spec(raw)
            if why:
                rows.append({"file": str(f), "error": why})
                continue
            if not line or line.startswith(("Defaults", "Cmnd_Alias", "User_Alias",
                                             "Host_Alias", "Runas_Alias")):
                continue
            head, _, commands = line.partition("=")
            words = head.split()
            # Only "USER HOST=CMDS" with one user and one host clause is
            # summarised; anything else is an error row that blocks P1, never
            # a partial mapping (#212 #218 r1 objections 2, 3).
            if len(words) != 2 or not _PRINCIPAL.match(words[0]) or "," in head:
                rows.append({"file": str(f), "error": "unsupported-user-spec"})
                continue
            # ``: HOST =`` starts a second host clause; an ``=`` inside an
            # argument (``--token=x``) does not.
            if re.search(r":\s*[^\s,:=()!]+\s*=", commands):
                rows.append({"file": str(f), "error": "unsupported-host-clauses"})
                continue
            who = words[0]
            names = [_command_name(cmd) for cmd in commands.split(",") if cmd.strip()]
            if not names or "unparsed" in names:
                rows.append({"file": str(f), "error": "unparsed-command"})
                continue
            rows.append({"file": str(f), "user": who, "command_paths": names})
    return rows


def _sudoers_files(etc: Path) -> tuple[list[Path], list[dict]]:
    """``sudoers`` and the ``sudoers.d`` entries; a listing failure is an error row."""
    files, errors = [etc / "sudoers"], []
    d = etc / "sudoers.d"
    try:
        names = sorted(os.listdir(d))
    except FileNotFoundError:
        return files, errors
    except OSError as exc:
        return files, [{"file": str(d), "error": type(exc).__name__}]
    # sudo skips names ending in "~" or containing "."; so does this summary.
    files += [d / n for n in names if not n.endswith("~") and "." not in n]
    return files, errors


def nsswitch_lines(path: Path) -> dict[str, str | None]:
    want = {"passwd": None, "group": None, "initgroups": None}
    try:
        for raw in path.read_text().splitlines():
            key, _, value = raw.split("#", 1)[0].partition(":")
            if key.strip() in want and value:
                want[key.strip()] = " ".join(value.split())
    except OSError:
        pass
    return want


def group_facts(names: list[str]) -> list[dict]:
    rows = []
    for name in names:
        try:
            g = grp.getgrnam(name)
        except KeyError:
            rows.append({"group": name, "exists": False})
            continue
        primary = sorted(p.pw_name for p in pwd.getpwall() if p.pw_gid == g.gr_gid)
        rows.append({"group": name, "exists": True, "gid": g.gr_gid,
                     "members": sorted(g.gr_mem), "primary_gid_of": primary})
    return rows


# --- access judgement ------------------------------------------------------


def _complete_status(st: dict) -> bool:
    """Four numeric Uid and Gid values, one hex CapEff, a numeric Groups line.

    Missing evidence is never read as the safe default (#218 r1 objection 8).
    """
    try:
        return (len(st.get("Uid", ())) == 4 and len(st.get("Gid", ())) == 4
                and all(x.isdigit() for x in (*st["Uid"], *st["Gid"]))
                and len(st.get("CapEff", ())) == 1
                and re.fullmatch(r"[0-9a-fA-F]+", st["CapEff"][0]) is not None
                and "Groups" in st and all(x.isdigit() for x in st["Groups"]))
    except (TypeError, AttributeError):
        return False


def _plain(proc: Path, pid: int, me: dict) -> tuple[dict | None, str]:
    try:
        st = _status(proc, pid)
    except OSError:
        return None, "process-gone"
    if not _complete_status(st):
        return None, "status-incomplete"
    if len(set(st["Uid"])) != 1 or len(set(st["Gid"])) != 1:
        return None, "uid-or-gid-values-differ"
    if int(st["Uid"][0]) == 0:
        return None, "root"
    if int(st["CapEff"][0], 16) != 0:
        return None, "capabilities"
    for ns in ("user", "pid", "mnt"):
        try:
            if os.readlink(proc / str(pid) / "ns" / ns) != me[ns]:
                return None, f"namespace-{ns}"
        except OSError:
            return None, f"namespace-{ns}-unreadable"
    # The same mount namespace is not the same view: a chroot changes the
    # root (#207 r1 finding 4, round 11 advisory 1).
    try:
        root = proc / str(pid) / "root"
        target_root = os.stat(root)
        if os.readlink(root) != "/" or (target_root.st_dev, target_root.st_ino) != me["root"]:
            return None, "filesystem-root-differs"
    except OSError:
        return None, "filesystem-root-unreadable"
    try:
        label = (proc / str(pid) / "attr" / "current").read_text().strip("\0\n ")
    except OSError:
        # Unreadable LSM state is unknown, never "unconfined" (#207 r1 finding 3).
        return None, "lsm-unreadable"
    if label not in ("unconfined", ""):
        return None, "lsm-confined"
    return st, ""


PROBE_TIMEOUT_S = 10.0
REAP_TIMEOUT_S = 2.0


def _reap(child: int, timeout: float) -> bool:
    """Reap ``child`` without blocking past ``timeout``; False if it is still there.

    Pinned by
    ``tests/unit/test_service_user_inventory.py::test_reaping_gives_up_on_a_child_that_never_exits``.
    """
    deadline = time.monotonic() + timeout
    while True:
        pid, _ = os.waitpid(child, os.WNOHANG)
        if pid == child:
            return True
        if time.monotonic() >= deadline:
            return False
        time.sleep(0.05)


def _probe(path: str) -> int:
    """0 allowed, 1 denied, 4 not a regular file or directory.

    The type is read from an ``O_PATH`` handle, which opens nothing, so a
    device, FIFO or socket is never opened at all (#218 r1 objection 10).
    The real open goes through ``/proc/self/fd`` of that handle, so it is
    the verified object that gets opened, and its device and inode are
    checked again. The unknown verdict for a FIFO and a device is pinned by
    ``tests/unit/test_service_user_inventory.py::test_root_judgement_does_not_block_on_a_fifo``
    and ``::test_root_judgement_calls_a_device_unknown``.
    """
    try:
        handle = os.open(path, os.O_PATH | os.O_NOFOLLOW)
    except PermissionError:
        return 1
    try:
        seen = os.fstat(handle)
        if stat.S_ISREG(seen.st_mode):
            flags = os.O_RDONLY | os.O_NONBLOCK
        elif stat.S_ISDIR(seen.st_mode):
            flags = os.O_RDONLY | os.O_DIRECTORY
        else:  # FIFO, socket, device, symlink: never opened
            return 4
        try:
            fd = os.open(f"/proc/self/fd/{handle}", flags)
        except PermissionError:
            return 1
        try:
            now = os.fstat(fd)
            if (now.st_dev, now.st_ino) != (seen.st_dev, seen.st_ino):
                return 2
            if stat.S_ISREG(seen.st_mode):
                os.read(fd, 1)
            return 0
        finally:
            os.close(fd)
    finally:
        os.close(handle)


def judge(proc: Path, pid: int, path: str, starttime: str | None = None) -> dict:
    # A real credential transition is never judged against a substitute
    # process tree (#218 r1 objection 9); a relative path would resolve in
    # the inspector's directory, not the target's (objection 5).
    # A configured pid is a positive int, never a string a path join could
    # turn into "/tmp/fabricated" or "../x" (#218 r2 objection 1).
    if type(pid) is not int or pid <= 0:
        return {"verdict": "unknown", "reason": "invalid-pid"}
    if proc != PROC:
        return {"verdict": "unknown", "reason": "proc-overridden"}
    if not os.path.isabs(path):
        return {"verdict": "unknown", "reason": "relative-path"}
    if os.geteuid() != 0:
        return {"verdict": "unknown", "reason": "inspector-not-root"}
    me: dict = {ns: os.readlink(f"/proc/self/ns/{ns}") for ns in ("user", "pid", "mnt")}
    own_root = os.stat("/")
    me["root"] = (own_root.st_dev, own_root.st_ino)
    try:
        before = _starttime(proc, pid)
    except OSError:
        return {"verdict": "unknown", "reason": "process-gone"}
    # The process found at discovery must be the one judged: a pid reused
    # between discovery and here is unknown (#218 r1 objection 6).
    if starttime is not None and before != starttime:
        return {"verdict": "unknown", "reason": "pid-reused"}
    st, why = _plain(proc, pid, me)
    if st is None:
        return {"verdict": "unknown", "reason": why}
    uid, gid = int(st["Uid"][0]), int(st["Gid"][0])
    groups = [int(x) for x in st["Groups"]]
    r, w = os.pipe()
    child = os.fork()
    if child == 0:  # pragma: no cover - needs root
        code = 2
        try:
            os.close(r)
            os.setgroups(groups)
            os.setresgid(gid, gid, gid)
            os.setresuid(uid, uid, uid)
            mine = _status(Path("/proc"), "self")
            if mine["Uid"] != st["Uid"] or mine["Gid"] != st["Gid"] or \
                    sorted(mine.get("Groups", [])) != sorted(st.get("Groups", [])):
                code = 3
            else:
                code = _probe(path)
        except Exception:
            code = 2
        os.write(w, bytes([code]))
        os._exit(0)
    os.close(w)
    # The parent never waits on the child without a bound (#218 r1
    # objection 10): a probe that has not answered in time is killed.
    ready, _, _ = select.select([r], [], [], PROBE_TIMEOUT_S)
    data = os.read(r, 1) if ready else b""
    os.close(r)
    if not ready:
        os.kill(child, signal.SIGKILL)
    # Reaping is bounded too (#218 r2 objection 3): a child stuck in
    # uninterruptible I/O with SIGKILL pending is left behind, not waited on.
    if not _reap(child, REAP_TIMEOUT_S):
        return {"verdict": "unknown", "reason": "probe-unreaped"}
    if not ready:
        return {"verdict": "unknown", "reason": "probe-timeout"}
    try:
        after = _starttime(proc, pid)
    except OSError:
        return {"verdict": "unknown", "reason": "process-gone"}
    if before != after:
        return {"verdict": "unknown", "reason": "pid-reused"}
    # Same pid and starttime is not the same credentials: a target that
    # changed ids, groups, capabilities, namespaces, root or label during
    # the probe is unknown (#218 r1 objection 7).
    st_after, why = _plain(proc, pid, me)
    if st_after is None:
        return {"verdict": "unknown", "reason": why}
    # Only the access-relevant fields: a reparented target (PPid) is not
    # a credential change (#218 r2 advisory 8).
    if any(st_after.get(k) != st.get(k) for k in ("Uid", "Gid", "Groups", "CapEff")):
        return {"verdict": "unknown", "reason": "credentials-changed"}
    code = data[0] if data else 2
    return {0: {"verdict": "allowed"}, 1: {"verdict": "denied"},
            3: {"verdict": "unknown", "reason": "inspector-credentials-differ"},
            4: {"verdict": "unknown", "reason": "special-file"}}.get(
        code, {"verdict": "unknown", "reason": "check-failed"})


def run(config: dict, proc: Path = PROC, etc: Path = Path("/etc")) -> tuple[dict, int]:
    # An absent filter means every process; a requested account that does not
    # resolve is reported and blocks P1, never widened to every process
    # (#218 r1 objection 4).
    requested = config.get("users")
    unresolved = [u for u in requested or [] if not _has_user(u)]
    uids = None if requested is None else {
        pwd.getpwnam(u).pw_uid for u in requested if _has_user(u)}
    sudoers_files, sudoers_errors = _sudoers_files(etc)
    report = {
        "processes": processes(proc, uids),
        "unresolved_users": unresolved,
        "paths": path_facts(config.get("paths", [])),
        "sudoers": sudoers_errors + sudoers_summary(
            sudoers_files, {"/etc/sudoers.d", str(etc / "sudoers.d")}),
        "nsswitch": nsswitch_lines(etc / "nsswitch.conf"),
        "groups": group_facts(config.get("groups", ["prismind-principal", "conclair-principal"])),
        "access": [],
    }
    exit_code = 0
    # A failed inspection stays visible and blocks a passing P1 (round 11
    # advisory 2): an unreadable path or sudoers file is not "nothing there".
    if unresolved or any("error" in row for row in (*report["paths"], *report["sudoers"])):
        exit_code = 3
    for pair in config.get("access", []):
        pids = [(pair["pid"], None)] if "pid" in pair else [
            (p["pid"], p["starttime"]) for p in report["processes"]
            if p["unit"] == pair.get("unit")
        ]
        if not pids:
            row = {"pid": None, "unit": pair.get("unit"), "path": pair["path"],
                   "verdict": "unknown", "reason": "no-process-for-pair",
                   "boundary": pair.get("boundary", True)}
            report["access"].append(row)
            if row["boundary"]:
                exit_code = 3
            continue
        for pid, starttime in pids:
            if "pid" not in pair and starttime is None:
                verdict = {"verdict": "unknown", "reason": "discovery-inconsistent"}
            else:
                verdict = judge(proc, pid, pair["path"], starttime)
            row = {"pid": pid, "path": pair["path"], **verdict,
                   "boundary": pair.get("boundary", True)}
            report["access"].append(row)
            if row["verdict"] == "unknown" and row["boundary"]:
                exit_code = 3
    return report, exit_code


def _has_user(name: str) -> bool:
    try:
        pwd.getpwnam(name)
        return True
    except KeyError:
        return False


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--config", required=True, type=Path)
    ap.add_argument("--proc", type=Path, default=PROC, help=argparse.SUPPRESS)
    ap.add_argument("--etc", type=Path, default=Path("/etc"), help=argparse.SUPPRESS)
    args = ap.parse_args(argv)
    try:
        report, code = run(json.loads(args.config.read_text()), args.proc, args.etc)
    except Exception as exc:  # the error class only: a message could carry data
        print(json.dumps({"error": type(exc).__name__}), file=sys.stderr)
        return 2
    print(json.dumps(report, indent=2, sort_keys=True))
    return code


if __name__ == "__main__":
    sys.exit(main())
