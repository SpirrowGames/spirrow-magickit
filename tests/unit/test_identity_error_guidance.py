"""Q-2c: identity-related refusals point at a request, not at ``upsert_identity``.

spirrow-magickit T-magickit-asserts-prismind-principal, Bohr msg-3570 (Q-2c r2)
and Einstein msg-3569 Obj-19-1 / Obj-19-2. Since Q-2b, ``upsert_identity`` is
refused on Magickit's MCP entry points, and the operator route that would
replace it (spirrow-mindwire T-identity-registration-operator-path) is not
operational. So the three chatroom errors whose remedy used to be "register /
update with upsert_identity" must instead tell the caller to ask the human to
record a *request*:

- ``RoleNotAllowed`` (``chatroom_post_message`` with a role the identity lacks);
- ``NextParticipantUnknownError`` (handoff to an unregistered identity);
- ``OwnerUnknownError`` (thread opened with an unregistered owner).

Each case drives the real MCP tool and checks the envelope it actually
returns: the text must not mention ``upsert_identity`` and must contain
``record a request``. The full sentence is deliberately not pinned.
"""

from __future__ import annotations

from typing import Any
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from magickit.config import Settings
from magickit.mcp.tools import chatroom as chatroom_tools

_UNREGISTERED = {"success": True, "found": False, "identity": None, "message": "none"}


def _identity(name: str, allowed_roles: list[str]) -> dict:
    return {
        "success": True,
        "found": True,
        "identity": {
            "identity_name": name,
            "user": "sgadmin",
            "allowed_roles": allowed_roles,
            "independence_class": "cooperative",
            "persona_description": "",
        },
        "message": "ok",
    }


def _registry(known: dict[str, list[str]]):
    async def _fn(*, identity_name: str, **_: Any) -> dict:
        if identity_name in known:
            return _identity(identity_name, known[identity_name])
        return _UNREGISTERED

    return AsyncMock(side_effect=_fn)


def _capture_tools(settings: Settings) -> dict[str, Any]:
    registered: dict[str, Any] = {}

    def fake_tool(*args: Any, **kwargs: Any):
        def decorator(fn):
            registered[fn.__name__] = fn
            return fn

        return decorator

    mock_mcp = MagicMock()
    mock_mcp.tool = fake_tool
    chatroom_tools.register_tools(mock_mcp, settings)
    return registered


@pytest.fixture
def wired():
    settings = Settings(
        conclair_url="http://localhost:8115",
        conclair_timeout=5.0,
        prismind_url="http://localhost:8002",
        prismind_timeout=5.0,
    )
    chat = MagicMock()
    chat.open_thread = AsyncMock(return_value={"thread": {}, "msg": {}})
    chat.post_message = AsyncMock(
        return_value={"msg": {}, "thread_status_changed_to": None}
    )
    chat.get_thread = AsyncMock(
        return_value={"thread": {"tags": []}, "messages": [], "mode": "full"}
    )
    chat.close = AsyncMock()
    prismind = MagicMock()
    prismind.get_identity = _registry({"Einstein": ["naysayer"], "Bohr": ["proposer"]})
    tools = _capture_tools(settings)
    with (
        patch.object(chatroom_tools, "_adapter", return_value=chat),
        patch.object(chatroom_tools, "_prismind_adapter", return_value=prismind),
    ):
        yield tools, chat


async def _role_not_allowed(tools) -> dict:
    return await tools["chatroom_post_message"](
        project="p", thread_id="T-1", msg_type="report", author="Einstein",
        content="c", role="implementer",
    )


async def _next_participant_unknown(tools) -> dict:
    return await tools["chatroom_post_message"](
        project="p", thread_id="T-1", msg_type="handoff", author="Bohr",
        content="c", embodiment="web_ai_chat", next_participant="Einstien",
    )


async def _owner_unknown(tools) -> dict:
    return await tools["chatroom_open_thread"](
        project="p", thread_id="T-1", title="t", owner="ghost", propose_content="hi",
    )


@pytest.mark.parametrize(
    ("trigger", "error_type"),
    [
        (_role_not_allowed, "RoleNotAllowed"),
        (_next_participant_unknown, "NextParticipantUnknownError"),
        (_owner_unknown, "OwnerUnknownError"),
    ],
    ids=["RoleNotAllowed", "NextParticipantUnknownError", "OwnerUnknownError"],
)
@pytest.mark.asyncio
async def test_identity_error_asks_for_a_request_not_upsert_identity(
    wired, trigger, error_type: str
) -> None:
    tools, chat = wired

    result = await trigger(tools)

    assert result["error_type"] == error_type
    assert "upsert_identity" not in result["error"]
    assert "record a request" in result["error"]
    assert "ask the human" in result["error"]
    chat.post_message.assert_not_awaited()
    chat.open_thread.assert_not_awaited()
