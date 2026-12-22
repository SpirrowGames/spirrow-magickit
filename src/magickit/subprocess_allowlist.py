"""Every place Magickit starts a child process (service-user r3 Obj-2-11).

Design: spirrow-magickit/T-magickit-runs-as-dedicated-service-user, r2 §C
(msg-3146) and r3 Obj-2-11 (msg-3280). The list lives here, once. The
runbook points at this file; it does not copy it.

``tests/unit/test_subprocess_allowlist.py::test_every_call_site_is_listed``
scans ``src/magickit`` with ``ast`` and fails when a call site exists that
is not listed here, or a listed one no longer exists.

Keys are ``(path relative to src/magickit, enclosing function)``; the value
says what the child is. P1 (the inventory) and steps 4 / 7 compare the
process tree of the ``spirrow-magickit`` uid against this list. Python
children are started through ``sys.executable`` (r5 §E''' 5): a slot has no
console scripts.
"""

from __future__ import annotations

SUBPROCESS_CALL_SITES: dict[tuple[str, str], str] = {
    ("core/tierc_rules_source.py", "_git"): "git, read-only, in the tier-C rules docs checkout",
    ("utils/user.py", "get_git_user_email"): "git config user.email",
    ("deploy/pin.py", "git"): "git in a deploy target's checkout (deploy runner)",
    ("deploy/pin.py", "_is_tracked"): "git ls-files in a deploy target's checkout (deploy runner)",
    ("deploy/launcher.py", "launch"): "systemd-run of `sys.executable -m magickit.deploy.runner` in its own unit",
    ("deploy/runner.py", "_run_alembic"): "the target repo's alembic, read-only (deploy runner unit)",
    ("deploy/runner.py", "_run_backup"): "/bin/bash <registry backup script> (deploy runner unit)",
    ("deploy/runner.py", "_run_hook"): "/bin/bash <registry hook script> (deploy runner unit)",
    ("deploy/runner.py", "_restart"): "sudo -n systemctl restart <target unit> (deploy runner unit)",
    ("deploy/runner.py", "_is_active"): "systemctl is-active <unit> (deploy runner unit)",
    ("deploy/agent.py", "run_agent"): "the deploy agent, in its own systemd unit (deploy runner unit)",
    ("deploy/agent.py", "_stop_unit"): "sudo -n systemctl stop <agent unit> (deploy runner unit)",
    ("hosts/execution.py", "stream_lines"): "typed host probe commands from the probe registry",
    ("web/develop_prs.py", "run_ownership"): "the configured PR-ownership command (no shell)",
}
