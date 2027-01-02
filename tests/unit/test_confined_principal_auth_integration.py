"""Confinement of the sweeper credential, end to end through the production
auth provider and a real HTTP request (design T-system-alert-self-close-carve-out
v0.4 msg-3328 Obj-2-2).

The server, the Google provider stand-in, token minting and the streamable-HTTP
client are those of test_chatroom_relay_auth_integration.py: the production
``create_mcp_server()`` builds the server with OAuth on, the Bearer token goes
through FastMCP's real token validation, and the verified principal that both
the middleware and ``chatroom_close_thread`` read is the one derived from that
token -- nothing here replaces ``current_principal()``. Only Google, Conclair
and the identity registry are faked.
"""

from __future__ import annotations

import json
from typing import Any
from unittest.mock import patch

import pytest
from fastmcp.exceptions import ToolError
from mcp.shared.exceptions import McpError

from magickit.core.chatroom_relay import RELAY_TOOL_NAME
from tests.unit import oauth_harness
from tests.unit.test_chatroom_relay_auth_integration import (
    _RELAY_ARGS,
    ALLOWLIST_NAME,
    HUMAN_EMAIL,
    _client,
    _mint,
    _serving,
    authed_mcp,  # noqa: F401 -- the fixture this module builds on
)
from tests.unit.test_system_alert_self_close import (
    TAGS,
    FakeConclair,
    _golden_cases,
    _prismind,
    _thread,
)

SWEEPER_EMAIL = "sweeper@example.com"
SWEEPER = f"google:{SWEEPER_EMAIL}"

_CLOSEABLE = {
    "Bohr": {
        "success": True,
        "found": True,
        "message": "ok",
        "identity": {"allowed_roles": ["proposer"]},
    },
}


@pytest.fixture
def sweeper_mcp(monkeypatch: pytest.MonkeyPatch, request: pytest.FixtureRequest) -> Any:
    """The production server, built with the sweeper principal confined.

    The environment is set first and ``authed_mcp`` is built only after it,
    through ``request.getfixturevalue``: the order is explicit here, not left
    to the order of a test's fixture arguments (review round 1, advisory 4).
    """
    monkeypatch.setitem(oauth_harness._GOOGLE_USERS, "g-sweeper", (SWEEPER_EMAIL, True))
    monkeypatch.setenv(
        "MAGICKIT_SYSTEM_ALERT_SELF_CLOSE_CONFINED_PRINCIPALS", json.dumps([SWEEPER])
    )
    return request.getfixturevalue("authed_mcp")


def _list_sweeper(tmp_path: Any) -> None:
    """The sweeper passes the OAuth allowlist (step 2 of the v0.4 order)."""
    path = tmp_path / ALLOWLIST_NAME
    path.write_text(path.read_text(encoding="utf-8") + f"{SWEEPER}\n", encoding="utf-8")


def _configure_carve_out(*, enabled: bool, bound: bool) -> None:
    from magickit.mcp.tools import chatroom as ch

    assert ch._settings is not None
    assert ch._settings.system_alert_self_close_confined_principals == [SWEEPER]
    object.__setattr__(ch._settings, "system_alert_self_close_enabled", enabled)
    object.__setattr__(
        ch._settings,
        "system_alert_self_close_principals",
        {"orchestrator": SWEEPER} if bound else {},
    )


async def _assert_confined_outside_close(c: Any) -> None:
    with pytest.raises(ToolError, match="may only call chatroom_close_thread"):
        await c.call_tool("whoami", {})
    with pytest.raises(ToolError, match="may only call chatroom_close_thread"):
        await c.call_tool("chatroom_post_message", {})
    with pytest.raises(ToolError, match="may only call chatroom_close_thread"):
        await c.call_tool(RELAY_TOOL_NAME, _RELAY_ARGS)
    with pytest.raises(McpError, match="may not read resources"):
        await c.read_resource("test://relay-confinement")
    with pytest.raises(McpError, match="may not fetch prompts"):
        await c.get_prompt("probe_prompt")


async def _ordinary_close_by_bohr(c: Any, store: FakeConclair) -> dict[str, Any]:
    return (
        await c.call_tool(
            "chatroom_close_thread",
            {
                "project": store.project,
                "thread_id": store.thread["thread_id"],
                "summary_content": "plain close",
                "author": "Bohr",
                "embodiment": "claude-code",
            },
        )
    ).data


@pytest.mark.parametrize("case", _golden_cases(), ids=lambda c: c["name"])
async def test_confined_credential_reaches_close_only(
    sweeper_mcp: Any, tmp_path: Any, case: dict[str, Any]
) -> None:
    from magickit.mcp.tools import chatroom as ch

    _list_sweeper(tmp_path)
    _configure_carve_out(enabled=True, bound=True)
    payload = case["payload"]
    store = FakeConclair(
        _thread(thread_id=payload["thread_id"], owner=payload["author"], tags=list(TAGS)),
        project=payload["project"],
    )
    with (
        patch.object(ch, "_adapter", return_value=store),
        patch.object(ch, "_prismind_adapter", return_value=_prismind(_CLOSEABLE)),
    ):
        async with _serving(sweeper_mcp) as app:
            token = await _mint(sweeper_mcp.auth, "g-sweeper")
            async with _client(app, token) as c:
                await _assert_confined_outside_close(c)

                # Refused through both stages: the middleware lets the tool
                # through, the close-side stage refuses an ordinary close.
                bohr_store = FakeConclair(_thread(thread_id="T-bohr", owner="Bohr"),
                                          project=payload["project"])
                with patch.object(ch, "_adapter", return_value=bohr_store):
                    refused = await _ordinary_close_by_bohr(c, bohr_store)
                assert refused["error_type"] == "ConfinedCredentialCloseRefused"
                bohr_store.close_thread.assert_not_awaited()

                # Admitted through both stages: mindwire's golden payload.
                out = (await c.call_tool("chatroom_close_thread", payload)).data

    assert "error_type" not in out, out
    assert store.thread["status"] == "resolved"
    assert store.close_thread.await_args.kwargs["authenticated_principal"] == SWEEPER


@pytest.mark.parametrize(
    ("enabled", "bound"), [(False, True), (True, False), (False, False)],
    ids=["disabled", "unbound", "disabled-unbound"],
)
async def test_confinement_holds_with_the_carve_out_disabled(
    sweeper_mcp: Any, tmp_path: Any, enabled: bool, bound: bool
) -> None:
    """``enabled: false`` or a dropped binding does not free the credential."""
    from magickit.mcp.tools import chatroom as ch

    _list_sweeper(tmp_path)
    _configure_carve_out(enabled=enabled, bound=bound)
    payload = _golden_cases()[0]["payload"]
    store = FakeConclair(
        _thread(thread_id=payload["thread_id"], owner=payload["author"], tags=list(TAGS)),
        project=payload["project"],
    )
    bohr_store = FakeConclair(_thread(thread_id="T-bohr", owner="Bohr"), project=payload["project"])
    with patch.object(ch, "_prismind_adapter", return_value=_prismind(_CLOSEABLE)):
        async with _serving(sweeper_mcp) as app:
            token = await _mint(sweeper_mcp.auth, "g-sweeper")
            async with _client(app, token) as c:
                await _assert_confined_outside_close(c)
                with patch.object(ch, "_adapter", return_value=bohr_store):
                    refused = await _ordinary_close_by_bohr(c, bohr_store)
                with patch.object(ch, "_adapter", return_value=store):
                    golden = (await c.call_tool("chatroom_close_thread", payload)).data

    assert refused["error_type"] == "ConfinedCredentialCloseRefused"
    bohr_store.close_thread.assert_not_awaited()
    # The carve-out does not apply, so the original refusal comes back.
    assert golden["error_type"] == "RoleNotAllowedToClose"
    store.close_thread.assert_not_awaited()


async def test_ordinary_and_relay_credentials_are_unchanged_by_confinement(
    sweeper_mcp: Any, tmp_path: Any
) -> None:
    """With a principal confined, the other two credentials behave as before."""
    from magickit.mcp.tools import chatroom as ch

    _list_sweeper(tmp_path)
    _configure_carve_out(enabled=True, bound=True)
    bohr_store = FakeConclair(_thread(thread_id="T-bohr", owner="Bohr"), project="spirrow-example")
    with (
        patch.object(ch, "_adapter", return_value=bohr_store),
        patch.object(ch, "_prismind_adapter", return_value=_prismind(_CLOSEABLE)),
    ):
        async with _serving(sweeper_mcp) as app:
            human = await _mint(sweeper_mcp.auth, "g-human")
            async with _client(app, human) as c:
                assert (await c.call_tool("whoami", {})).data == f"google:{HUMAN_EMAIL}"
                assert (await c.read_resource("test://relay-confinement"))[0].text == "resource-ok"
                prompt = await c.get_prompt("probe_prompt")
                assert prompt.messages[0].content.text == "prompt-ok"
                closed = await _ordinary_close_by_bohr(c, bohr_store)
                assert "error_type" not in closed, closed
                out = (await c.call_tool(RELAY_TOOL_NAME, _RELAY_ARGS)).data
                # msg-365: no longer refused to other callers; the call reaches
                # the principal surface (unset here).
                assert out["error_type"] == "RelayPrincipalSurfaceUnavailable"

            relay = await _mint(sweeper_mcp.auth, "g-relay")
            async with _client(app, relay) as c:
                with pytest.raises(ToolError, match="may only call chatroom_relay_post"):
                    await c.call_tool("chatroom_close_thread", {})
                with pytest.raises(McpError, match="may not read resources"):
                    await c.read_resource("test://relay-confinement")
