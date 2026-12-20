"""Confinement of the sweeper credential (design T-system-alert-self-close-carve-out
v0.4 msg-3328 Obj-2-1 / Obj-2-2, v0.5 msg-3330 Obj-3-1).

Unit level: the load errors, the scope predicate, and the close-side stage
inside ``chatroom_close_thread``. The middleware's connection to the real
auth provider over HTTP is in test_confined_principal_auth_integration.py.
"""

from __future__ import annotations

from typing import Any

import pytest
from pydantic import ValidationError

from magickit.config import Settings
from unittest.mock import patch

from magickit.mcp import confined_principal as cp
from magickit.mcp.confined_principal import (
    CONFINED_TOOL_NAME,
    ConfinedCredentialScopeMiddleware,
    confined_scope_refusal,
    is_confined,
)
from tests.unit.test_system_alert_self_close import (
    AUTHOR,
    PRINCIPAL,
    FakeConclair,
    _close,
    _load,
    _prismind,
    _settings,
    _thread,
)

RELAY = "google:relay@example.com"
ORDINARY = "google:human@example.com"


# --- load ------------------------------------------------------------------ #


def test_nobody_is_confined_by_default() -> None:
    assert Settings().system_alert_self_close_confined_principals == []


def test_the_shipped_config_file_confines_nobody() -> None:
    from pathlib import Path

    root = Path(__file__).resolve().parents[2]
    settings = Settings.from_yaml(root / "config" / "magickit_config.yaml")
    assert settings.system_alert_self_close_confined_principals == []


def test_confined_principals_load_from_yaml_without_a_binding(tmp_path: Any) -> None:
    """Confined but not bound: the shape kept after a binding is dropped."""
    settings = _load(tmp_path, f"system_alert_self_close:\n  confined_principals: [{PRINCIPAL}]\n")
    assert settings.system_alert_self_close_confined_principals == [PRINCIPAL]
    assert settings.system_alert_self_close_principals == {}


def test_a_bound_principal_that_is_not_confined_is_a_load_error(tmp_path: Any) -> None:
    with pytest.raises(ValueError, match="not in system_alert_self_close.confined_principals"):
        _load(
            tmp_path,
            f"system_alert_self_close:\n  principals:\n    orchestrator: {PRINCIPAL}\n",
        )
    with pytest.raises(ValidationError, match="confined_principals"):
        Settings(
            system_alert_self_close_principals={AUTHOR: PRINCIPAL},
            system_alert_self_close_confined_principals=["google:other@example.com"],
        )


def test_a_confined_relay_principal_is_a_load_error(monkeypatch: pytest.MonkeyPatch) -> None:
    with pytest.raises(ValidationError, match="may not contain chatroom_relay_principal"):
        Settings(
            chatroom_relay_principal=RELAY,
            system_alert_self_close_confined_principals=[RELAY],
        )
    # The relay principal is set from the environment in production.
    monkeypatch.setenv("MAGICKIT_CHATROOM_RELAY_PRINCIPAL", RELAY)
    with pytest.raises(ValidationError, match="may not contain chatroom_relay_principal"):
        Settings(system_alert_self_close_confined_principals=[RELAY])


@pytest.mark.parametrize(
    "value",
    [f"{PRINCIPAL}", "''", "[1]", "['']", "['google:a b']", "{a: b}"],
)
def test_a_malformed_confined_principals_value_is_refused(tmp_path: Any, value: str) -> None:
    with pytest.raises(ValueError, match="confined_principals"):
        _load(tmp_path, f"system_alert_self_close:\n  confined_principals: {value}\n")


def test_a_present_but_empty_confined_principals_key_is_refused(tmp_path: Any) -> None:
    with pytest.raises(ValueError, match="confined_principals is present but empty"):
        _load(tmp_path, "system_alert_self_close:\n  confined_principals:\n")


# --- the scope predicate --------------------------------------------------- #


def test_scope_refusal() -> None:
    assert confined_scope_refusal(tool_name=CONFINED_TOOL_NAME, caller_confined=True) is None
    for tool in ("chatroom_post_message", "chatroom_open_thread", "chatroom_relay_post", "whoami"):
        assert "may only call" in (
            confined_scope_refusal(tool_name=tool, caller_confined=True) or ""
        )
        # A caller that is not confined is never refused here.
        assert confined_scope_refusal(tool_name=tool, caller_confined=False) is None
    # Membership itself (who counts as confined) is caller_is_confined's job.
    confined = frozenset([PRINCIPAL])
    assert is_confined(PRINCIPAL, confined)
    assert not is_confined(ORDINARY, confined)
    assert not is_confined(None, confined)
    assert not is_confined(PRINCIPAL, frozenset())


def test_both_stages_read_the_same_live_setting() -> None:
    """Review round 1, advisory 3: the middleware and the close-side stage
    decide membership from the same live setting, so an in-process change of
    ``confined_principals`` cannot make them disagree."""
    from magickit.mcp.tools import chatroom as ch

    settings = Settings(system_alert_self_close_confined_principals=[PRINCIPAL])
    middleware = ConfinedCredentialScopeMiddleware(settings)
    saved = ch._settings
    ch.configure(settings)
    try:
        with (
            patch.object(cp, "current_principal", return_value=PRINCIPAL),
            patch.object(ch, "current_principal", return_value=PRINCIPAL),
        ):
            assert middleware._is_confined() is True
            assert ch._caller_is_confined() is True
            object.__setattr__(settings, "system_alert_self_close_confined_principals", [])
            assert middleware._is_confined() is False
            assert ch._caller_is_confined() is False
            object.__setattr__(
                settings, "system_alert_self_close_confined_principals", [PRINCIPAL]
            )
            assert middleware._is_confined() is True
            assert ch._caller_is_confined() is True
    finally:
        ch._settings = saved


# --- the close-side stage -------------------------------------------------- #

_CLOSEABLE = {
    "Bohr": {
        "success": True,
        "found": True,
        "message": "ok",
        "identity": {"allowed_roles": ["proposer"]},
    },
}


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "settings_kw",
    [
        {},  # enabled, bound
        {"enabled": False},  # disabled
        {"principals": {}},  # binding dropped, still confined
        {"enabled": False, "principals": {}},
    ],
    ids=["enabled", "disabled", "unbound", "disabled-unbound"],
)
@pytest.mark.parametrize(
    "payload",
    [
        {"role": "proposer"},
        {"owner_override_reason": "because"},
        {"naysayer_override_reason": "because"},
        {"settled_head_msg_id": "msg-1"},
        {"author": "Bohr"},  # a closeable identity
        {"author": "Bohr", "role": "proposer"},
        {"author": "human"},  # the human identity
        {"author": "human", "owner_override_reason": "because"},
        {"author": "nobody-registered"},  # unregistered: exempt from stage 2
        {"author": "nobody-registered", "summary_content": "plain close"},
    ],
    ids=lambda p: "+".join(f"{k}={v}" for k, v in p.items()),
)
async def test_a_confined_caller_cannot_take_an_ordinary_close(
    settings_kw: dict[str, Any], payload: dict[str, Any]
) -> None:
    """No combination falls through to an ordinary close.

    The thread is owned by whichever author is claimed, so Conclair's owner
    check would let an ordinary close through: only the confinement stops it.
    """
    owner = payload.get("author", AUTHOR)
    store = FakeConclair(_thread(owner=owner))
    result, store = await _close(
        settings=_settings(**settings_kw),
        store=store,
        prismind=_prismind(_CLOSEABLE),
        principal=PRINCIPAL,
        **payload,
    )

    assert "error_type" in result, result
    store.close_thread.assert_not_awaited()
    assert store.thread["status"] == "active"


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "payload",
    [{"author": "Bohr"}, {"author": "human", "owner_override_reason": "because"}],
    ids=["closeable", "human-override"],
)
async def test_an_unconfined_caller_keeps_the_ordinary_close(payload: dict[str, Any]) -> None:
    """The same closes by a principal that is not confined still go through."""
    store = FakeConclair(_thread(owner=payload["author"]))
    result, store = await _close(
        store=store, prismind=_prismind(_CLOSEABLE), principal=ORDINARY, **payload
    )

    assert "error_type" not in result, result
    assert store.thread["status"] == "resolved"


@pytest.mark.asyncio
async def test_a_confined_caller_still_takes_the_carve_out_close() -> None:
    """Both stages pass for a carve-out close (unit level; the HTTP level is in
    test_confined_principal_auth_integration.py)."""
    result, store = await _close(principal=PRINCIPAL)

    assert "error_type" not in result, result
    assert store.thread["status"] == "resolved"
    assert store.close_thread.await_args.kwargs["authenticated_principal"] == PRINCIPAL


@pytest.mark.asyncio
async def test_a_closeable_author_refused_by_confinement_gets_the_confinement_envelope() -> None:
    store = FakeConclair(_thread(owner="Bohr"))
    result, _ = await _close(
        store=store, prismind=_prismind(_CLOSEABLE), principal=PRINCIPAL, author="Bohr"
    )
    assert result["error_type"] == "ConfinedCredentialCloseRefused"
