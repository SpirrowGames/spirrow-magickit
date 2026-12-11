"""The Tier-C rules can be read from the service sandbox (host test, opt-in).

msg-2476 Obj-1-1 / msg-2477: the reader must work for the checkout and ref
that are actually configured, from inside the same sandbox the MCP unit runs
in (``User=`` the service user, ``ProtectSystem=strict``,
``ProtectHome=read-only``). This runs ``read_rules`` in a transient
``--system`` unit with those properties against ``MAGICKIT_TIERC_DOCS_DIR``
/ ``_REF`` / ``_PATH`` from the environment, and prints only the version
(commit sha, sha256, path) -- never the checkout path or the text.

If this fails because the checkout is not readable with the existing
permissions, that is the stop condition of msg-2476 Obj-1-1: do not widen
the sandbox, add ``safe.directory`` or change groups here; raise it as a
security decision instead.

Run on the services host as the service user:
    MAGICKIT_HOST_TESTS=1 MAGICKIT_TIERC_DOCS_DIR=... \
        .venv/bin/python -m pytest tests/host/test_tierc_rules_in_service_sandbox.py -s
"""

from __future__ import annotations

import json
import os
import secrets
import subprocess
from pathlib import Path

import pytest

pytestmark = pytest.mark.skipif(
    os.environ.get("MAGICKIT_HOST_TESTS") != "1", reason="host test; set MAGICKIT_HOST_TESTS=1"
)

ROOT = Path(__file__).resolve().parents[2]

_SCRIPT = (
    "import json,sys\n"
    "from magickit.config import Settings\n"
    "from magickit.core.tierc_rules_source import TierCRulesSource, read_rules,"
    " TierCRulesUnavailable, TierCRulesCommitRejected\n"
    "try:\n"
    "    out = read_rules(TierCRulesSource.from_settings(Settings()))\n"
    "except (TierCRulesUnavailable, TierCRulesCommitRejected) as e:\n"
    "    print('TIERC ' + json.dumps({'ok': False, 'reason': e.reason})); sys.exit(1)\n"
    "print('TIERC ' + json.dumps({'ok': True, 'commit_sha': out['commit_sha'],"
    " 'sha256': out['sha256'], 'path': out['path'],"
    " 'fetch_head_mtime': out['fetch_head_mtime']}))\n"
)


def test_configured_checkout_is_readable_in_the_service_sandbox():
    docs_dir = os.environ.get("MAGICKIT_TIERC_DOCS_DIR", "")
    assert docs_dir, "set MAGICKIT_TIERC_DOCS_DIR to the checkout the service will use"
    env_args: list[str] = ["-E", f"PYTHONPATH={ROOT / 'src'}"]
    for key in ("MAGICKIT_TIERC_DOCS_DIR", "MAGICKIT_TIERC_DOCS_REF", "MAGICKIT_TIERC_DOCS_PATH", "HOME"):
        if os.environ.get(key):
            env_args += ["-E", f"{key}={os.environ[key]}"]
    unit = f"tierc-rules-sandbox-{secrets.token_hex(4)}.service"
    proc = subprocess.run(
        [
            "sudo", "-n", "systemd-run", "--system", "--wait", "--collect", "--pipe",
            f"--unit={unit}",
            f"--uid={os.getuid()}",
            f"--gid={os.getgid()}",
            f"--working-directory={ROOT}",
            "-p", "NoNewPrivileges=true",
            "-p", "ProtectSystem=strict",
            "-p", "ProtectHome=read-only",
            "-p", "PrivateTmp=true",
            *env_args,
            str(ROOT / ".venv" / "bin" / "python"),
            "-c",
            _SCRIPT,
        ],
        capture_output=True,
        text=True,
        timeout=120,
    )
    lines = [json.loads(line[6:]) for line in proc.stdout.splitlines() if line.startswith("TIERC ")]
    for line in lines:
        print(line)
    assert lines, proc.stderr[-2000:]
    assert lines[-1]["ok"], lines[-1]
    assert proc.returncode == 0
