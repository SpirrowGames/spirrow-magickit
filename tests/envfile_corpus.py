"""Generated env files for checking ``magickit.hosts.envfile`` against the real readers.

``generate()`` builds small env files out of the pieces the readers disagree
on: quotes, backslashes before quotes and line ends, ``export``, quoted keys,
comments, ``\\r``, a name set and then unset or set again. The same seed
gives the same files on every Python (``random.Random`` with ``random`` /
``randrange`` / ``choice`` is stable), so systemd's answers can be recorded
once on the host and checked in CI:

- python-dotenv is checked live (``tests/unit/test_host_envfile.py``);
- systemd is checked against ``RECORD`` in the unit tests, and live on the
  host in ``tests/host/test_envfile_systemd.py``.

Re-record (on the host, after a systemd upgrade)::

    uv run python -m tests.envfile_corpus --record
"""

from __future__ import annotations

import random
import subprocess
import sys
import tempfile
from pathlib import Path

SEED = 143
COUNT = 400
RECORD = Path(__file__).parent / "data" / "envfile_systemd.txt"

_KEY_FORMS = (
    "ZQ{n}",
    "ZQ{n}",
    "ZQ{n}",
    "export ZQ{n}",
    "'ZQ{n}'",
    '"ZQ{n}"',
    "  ZQ{n}",
    "ZQ{n} ",
    "ZQ{n}\t",
    "1ZQ{n}",
    ";ZQ{n}",
    "#ZQ{n}",
    "ZQ {n}",
)
_SEPARATORS = ("=", "=", " = ", "= ", "=\t")
_BITS = (
    "a",
    "b c",
    " ",
    "\t",
    "#",
    " #x",
    "=",
    "'",
    '"',
    "\\",
    "\\\\",
    "\\'",
    '\\"',
    "\\\\'",
    '\\\\"',
    "\\\\\\'",
    "\\\n",
    "\n",
    "\nZQ{n}=v",
    "\nZQ{n}='v",
    "\n'",
    '\n"',
    "\n#c",
    "\r",
    "$X",
)
_OTHER = (
    "",
    "# note",
    "# note \\",
    "; note",
    "just text",
    "'",
    '"',
    "=x",
    "  ",
    "ZQ{n}",
    "ZQ{n}",
    "ZQ{n}",
    "export ZQ{n}",
    "'ZQ{n}'",
    "ZQ{n} # c",
    "ZQ{n}=v",
    "ZQ{n}=",
    "export ZQ{n}=v",
)
_TAILS = ("", "", "", " # c", " junk", "'", '"')
_BREAKS = ("\n",) * 6 + ("\r\n", "\r")


def generate(count: int = COUNT, *, seed: int = SEED) -> list[str]:
    """``count`` env files, the same ones for the same seed."""
    rng = random.Random(seed)
    files = []
    for _ in range(count):
        used: list[int] = []

        def name(reuse: float) -> int:
            # Reuse names: a later line can undo or repeat an earlier one
            # (msg-1986: a bare NAME after NAME=1).
            if used and rng.random() < reuse:
                return rng.choice(used)
            used.append(len(used) + 1)
            return used[-1]

        lines = []
        for _ in range(rng.randrange(1, 9)):
            if rng.random() < 0.4:
                line = rng.choice(_OTHER).format(n=name(0.9))
            else:
                quote = rng.choice(("", "", "'", '"'))
                bits = "".join(
                    rng.choice(_BITS).format(n=name(0.3)) for _ in range(rng.randrange(0, 4))
                )
                close = quote if rng.random() < 0.7 else ""
                line = (
                    rng.choice(_KEY_FORMS).format(n=name(0.4))
                    + rng.choice(_SEPARATORS)
                    + quote
                    + bits
                    + close
                    + rng.choice(_TAILS)
                )
            lines.append(line)
        text = rng.choice(_BREAKS).join(lines)
        if rng.random() < 0.7:
            text += "\n"
        files.append(text)
    return files


def systemd_names(path: Path) -> list[str]:
    """The ``ZQ*`` names systemd sets from ``path`` as an ``EnvironmentFile=``.

    Runs ``env -0`` in a transient user unit (``--user`` is enough: the
    parsing is the same code, and nothing here needs a sandbox).
    """
    proc = subprocess.run(
        [
            "systemd-run",
            "--user",
            "--quiet",
            "--wait",
            "--collect",
            "--pipe",
            "-p",
            "MemoryMax=256M",
            "-p",
            f"EnvironmentFile={path}",
            "/usr/bin/env",
            "-0",
        ],
        capture_output=True,
        timeout=60,
        check=True,
    )
    names = {item.split(b"=", 1)[0].decode() for item in proc.stdout.split(b"\0") if item}
    return sorted(n for n in names if n.startswith("ZQ"))


def read_record() -> list[list[str]]:
    """The recorded systemd answer for each generated file, in order."""
    out = []
    for line in RECORD.read_text(encoding="utf-8").splitlines():
        if line.startswith("#"):
            continue
        _, names = line.split("\t")
        out.append(names.split(",") if names else [])
    return out


def _record() -> None:
    version = subprocess.run(
        ["systemctl", "--version"], capture_output=True, text=True, check=True
    ).stdout.splitlines()[0]
    rows = []
    with tempfile.TemporaryDirectory() as tmp:
        for i, text in enumerate(generate()):
            path = Path(tmp) / f"{i}.env"
            path.write_text(text, encoding="utf-8", newline="")
            rows.append(f"{i}\t{','.join(systemd_names(path))}")
    RECORD.write_text(
        "# ZQ* names systemd sets from each file of tests/envfile_corpus.generate()\n"
        f"# (seed {SEED}, {COUNT} files) as an EnvironmentFile=. {version}.\n"
        "# Re-record with: uv run python -m tests.envfile_corpus --record\n"
        + "\n".join(rows)
        + "\n",
        encoding="utf-8",
    )


if __name__ == "__main__":
    if sys.argv[1:] != ["--record"]:
        sys.exit("usage: python -m tests.envfile_corpus --record")
    _record()
