"""The repo's ``config/magickit_config.yaml`` names who may approve precedents.

Production reads this git-tracked file after a fast-forward deploy, so the
allowlist is whatever this file says. The key is separate from
``deploy.approver_logins`` (design v1 B-4, msg-2312); this test reads the
file itself, so dropping the section or folding it into ``deploy`` fails CI
instead of silently turning ``/dashboard/precedents`` back to read-only.
"""

from __future__ import annotations

from pathlib import Path

from magickit.config import Settings

_REPO_CONFIG = Path(__file__).resolve().parents[2] / "config" / "magickit_config.yaml"


def test_repo_config_names_a_precedents_approver() -> None:
    settings = Settings.from_yaml(_REPO_CONFIG)

    assert settings.precedents_approver_logins == ["takayan0908@gmail.com"]
    # A user login, never a tagged device: the loop has no login and so
    # can never approve its own precedent.
    assert all("@" in login for login in settings.precedents_approver_logins)
