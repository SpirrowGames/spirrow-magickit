"""Keyed ``chatroom_post_message``: PR-C of T-unit4-turn-request-idempotency.

Design: Bohr msg-2290 §3, msg-2292 §1-§3, msg-2294 §2-§3, msg-2326 §2-§3,
msg-2541 §2-§3 (Einstein's go on each); human ruling msg-2224 A. Conclair
(PR-B, spirrow-conclair ``5cc7534``) owns the key and both hashes; this side
sends the caller's request, asks the read-only replay-check, and runs the
close permission on every answer that comes from a stored post.

The Conclair here is a fake adapter whose ``replay_check`` answers are
scripted in order. A script of ``absent`` then ``match`` is the sync point
msg-2213 C-3 asks for: the first post commits between the first look and the
look made just before a refusal.
"""

from __future__ import annotations

import json
from typing import Any
from unittest.mock import AsyncMock, MagicMock, patch

import httpx
import pytest

from magickit.adapters.chatroom import ChatroomAdapter
from magickit.config import Settings
from magickit.mcp.tools import chatroom as chatroom_tools

GATE_TAG = "gate:naysayer"
P = "p"
T = "T-1"
KEY = "turn-42"
EMB = "terminal_coding_agent"

ABSENT: dict[str, Any] = {"absent": True}
REUSED: dict[str, Any] = {
    "error_type": "IdempotencyKeyReused",
    "error": "idempotency_key 'turn-42' already names a different post",
    "details": {"idempotency_key": KEY},
}
REFUSED = chatroom_tools.CLOSE_AUTHORITY_REFUSED
UNPROVABLE = chatroom_tools.REPLAY_AUTHORITY_UNPROVABLE


def _match(
    *,
    author: str,
    closes_thread: str | None = None,
    owner_override: bool = False,
    kind: str | None = None,
    msg_id: str = "msg-7",
) -> dict[str, Any]:
    return {
        "match": {
            "msg_id": msg_id,
            "author": author,
            "closes_thread": closes_thread,
            "owner_override": owner_override,
            "close_sanction_kind": kind,
        }
    }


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
def tools() -> dict[str, Any]:
    return _capture_tools(
        Settings(
            conclair_url="http://localhost:8115",
            conclair_timeout=5.0,
            naysayer_gate_enabled=True,
            naysayer_gate_tag=GATE_TAG,
            naysayer_identities=["Einstein"],
        )
    )


def _conclair(
    *,
    owner: str = "Heisenberg",
    tags: list[str] | None = None,
    checks: list[dict[str, Any]] | None = None,
    post: dict[str, Any] | None = None,
) -> MagicMock:
    adapter = MagicMock()
    adapter.get_thread = AsyncMock(
        return_value={
            "thread": {"thread_id": T, "owner": owner, "tags": tags or ["design"],
                       "title": "a design thread"},
            "messages": [],
            "mode": "full",
        }
    )
    adapter.replay_check = AsyncMock(side_effect=list(checks or [ABSENT]))
    adapter.post_message = AsyncMock(
        return_value=post
        if post is not None
        else {"msg": {"msg_id": "msg-9"}, "thread_status_changed_to": None, "replayed": False}
    )
    adapter.close = AsyncMock()
    return adapter


def _prismind() -> MagicMock:
    adapter = MagicMock()
    adapter.get_identity = AsyncMock(
        return_value={
            "success": True,
            "found": True,
            "identity": {"allowed_roles": ["proposer", "implementer", "naysayer"]},
            "message": "ok",
        }
    )
    return adapter


async def _call(tools: dict[str, Any], adapter: MagicMock, **kwargs: Any) -> dict[str, Any]:
    args: dict[str, Any] = {"project": P, "thread_id": T, "idempotency_key": KEY}
    args.update(kwargs)
    with patch.object(chatroom_tools, "_adapter", return_value=adapter), \
         patch.object(chatroom_tools, "_prismind_adapter", return_value=_prismind()):
        return await tools["chatroom_post_message"](**args)


def _report(**kw: Any) -> dict[str, Any]:
    return {"msg_type": "report", "author": "Bohr", "content": "progress", **kw}


def _owner_close(author: str = "Heisenberg", **kw: Any) -> dict[str, Any]:
    return {"msg_type": "decide", "author": author, "content": "done here",
            "closes_thread": T, "embodiment": EMB, **kw}


# --------------------------------------------------------------------------- #
# The wire: un-keyed posts are unchanged; keyed ones carry the request.
# --------------------------------------------------------------------------- #


def _recording_adapter() -> tuple[ChatroomAdapter, list[httpx.Request]]:
    seen: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        if request.url.path.endswith("/replay-check"):
            return httpx.Response(200, json=ABSENT)
        return httpx.Response(201, json={"msg": {"msg_id": "msg-1"}, "replayed": False})

    adapter = ChatroomAdapter("http://conclair")
    adapter._client = httpx.AsyncClient(
        transport=httpx.MockTransport(handler), base_url="http://conclair"
    )
    return adapter, seen


async def test_unkeyed_post_sends_no_idempotency_fields() -> None:
    adapter, seen = _recording_adapter()
    await adapter.post_message(project=P, thread_id=T, type="report", author="a", content="c")
    body = json.loads(seen[0].content)
    assert body == {"type": "report", "author": "a", "content": "c"}

    await adapter.post_message(
        project=P, thread_id=T, type="report", author="a", content="c",
        idempotency_key=KEY, idempotency_request={"author": "a"},
    )
    body = json.loads(seen[1].content)
    assert body["idempotency_key"] == KEY
    assert body["idempotency_request"] == {"author": "a"}
    await adapter.close()


async def test_replay_check_posts_key_and_request_to_its_route() -> None:
    adapter, seen = _recording_adapter()
    answer = await adapter.replay_check(
        project=P, thread_id=T, idempotency_key=KEY, idempotency_request={"x": 1}
    )
    assert answer == ABSENT
    assert seen[0].method == "POST"
    assert seen[0].url.path == f"/v1/projects/{P}/threads/{T}/messages/replay-check"
    assert json.loads(seen[0].content) == {
        "idempotency_key": KEY, "idempotency_request": {"x": 1},
    }
    await adapter.close()


async def test_an_unkeyed_tool_call_never_asks_replay_check(tools: dict[str, Any]) -> None:
    adapter = _conclair()
    result = await _call(tools, adapter, idempotency_key="", **_report())
    assert "error_type" not in result
    adapter.replay_check.assert_not_awaited()
    kwargs = adapter.post_message.await_args.kwargs
    assert kwargs["idempotency_key"] is None
    assert kwargs["idempotency_request"] is None


async def test_the_request_is_the_callers_arguments(tools: dict[str, Any]) -> None:
    """The content is the caller's even when a gate adds a note to the body;
    ``closes_thread`` / ``next_participant`` are the forwarded values; nothing
    Conclair refuses (``timestamp``, ``settled_head_msg_id``,
    ``idempotency_key``) is in it."""
    adapter = _conclair(owner="Bohr")
    result = await _call(
        tools, adapter, msg_type="decide", author="human", content="closing",
        closes_thread=T, owner_override_reason="stale; closing",
    )
    assert "error_type" not in result, result
    kwargs = adapter.post_message.await_args.kwargs
    assert kwargs["content"] != "closing"          # the force-close note was added
    assert kwargs["idempotency_key"] == KEY
    assert kwargs["idempotency_request"] == {
        "msg_type": "decide",
        "author": "human",
        "content": "closing",
        "reply_to": "",
        "references_threads": None,
        "related_tasks": None,
        "closes_thread": T,
        "tags": None,
        "commit_ref": "",
        "embodiment": "",
        "role": "",
        "naysayer_override_reason": "",
        "owner_override_reason": "stale; closing",
        "next_participant": None,
        "disposition": None,
    }
    # The replay-check was asked with the very same request.
    assert adapter.replay_check.await_args.kwargs["idempotency_request"] == (
        kwargs["idempotency_request"]
    )

    adapter = _conclair()
    await _call(tools, adapter, **_report())
    request = adapter.post_message.await_args.kwargs["idempotency_request"]
    assert request["closes_thread"] is None
    assert request["next_participant"] is None
    for forbidden in ("timestamp", "settled_head_msg_id", "idempotency_key"):
        assert forbidden not in request


async def test_an_owner_fallback_rewrites_the_body_not_the_request(
    tools: dict[str, Any],
) -> None:
    """msg-2292 §3 C: a post whose disposition the owner fallback rewrote is
    still keyed by the caller's disposition, so its retry matches."""
    declared = {"kind": "done"}
    rewritten = {
        "kind": "blocked_on", "trigger": {"arm": "human", "ref": T}, "wake": "human",
        "fallback": {"reason": "owner_unresolved", "owner": "Ghost", "declared": "done"},
    }
    adapter = _conclair()
    with patch.object(
        chatroom_tools, "_apply_owner_fallback",
        AsyncMock(return_value=chatroom_tools._OwnerFallback(rewritten, None)),
    ):
        await _call(tools, adapter, **_report(disposition=declared))
    kwargs = adapter.post_message.await_args.kwargs
    assert kwargs["disposition"] == rewritten
    assert kwargs["idempotency_request"]["disposition"] == declared


# --------------------------------------------------------------------------- #
# Step 1-2: the always-run gates, then replay-check.
# --------------------------------------------------------------------------- #


async def test_the_always_run_gates_come_before_replay_check(tools: dict[str, Any]) -> None:
    adapter = _conclair(checks=[_match(author="Heisenberg", closes_thread=T)])
    result = await _call(tools, adapter, **_owner_close(embodiment=""))
    assert result["error_type"] == "EmbodimentRequiredError", result
    adapter.replay_check.assert_not_awaited()
    adapter.post_message.assert_not_awaited()


async def test_a_match_returns_the_stored_id_without_posting(tools: dict[str, Any]) -> None:
    adapter = _conclair(checks=[_match(author="Bohr")])
    result = await _call(tools, adapter, **_report())
    assert result == {
        "msg": {"msg_id": "msg-7", "thread_id": T, "author": "Bohr", "closes_thread": None},
        "thread_status_changed_to": None,
        "replayed": True,
    }
    adapter.post_message.assert_not_awaited()


async def test_a_replayed_close_is_answered_after_the_thread_closed(
    tools: dict[str, Any],
) -> None:
    """The retry that matters most: the close went through, its answer was lost."""
    adapter = _conclair(owner="Heisenberg", checks=[_match(author="Heisenberg", closes_thread=T)])
    result = await _call(tools, adapter, **_owner_close())
    assert result["replayed"] is True
    assert result["msg"]["msg_id"] == "msg-7"
    adapter.post_message.assert_not_awaited()


@pytest.mark.parametrize(
    "answer",
    [
        REUSED,
        {"error_type": "ChatroomNotFoundError", "error": "no such thread"},
        {"error_type": "IdempotencyUnencodable", "error": "x", "details": {"path": "$"}},
    ],
)
async def test_a_conclair_error_from_replay_check_is_returned(
    tools: dict[str, Any], answer: dict[str, Any]
) -> None:
    adapter = _conclair(checks=[answer])
    result = await _call(tools, adapter, **_report())
    assert result == answer
    adapter.post_message.assert_not_awaited()


async def test_an_unexpected_replay_check_answer_is_an_error(tools: dict[str, Any]) -> None:
    adapter = _conclair(checks=[{"match": "msg-7"}])
    result = await _call(tools, adapter, **_report())
    assert result["error_type"] == chatroom_tools.REPLAY_CHECK_UNEXPECTED
    adapter.post_message.assert_not_awaited()


# --------------------------------------------------------------------------- #
# The permission check on a replay (msg-2292 §1, msg-2541 §2).
# --------------------------------------------------------------------------- #


async def test_a_replay_without_the_authority_is_refused(tools: dict[str, Any]) -> None:
    """Heisenberg closed its own thread; the owner is now Bohr. A non-human former
    owner's replay is refused (Einstein msg-2293), and no post is made."""
    adapter = _conclair(owner="Bohr", checks=[_match(author="Heisenberg", closes_thread=T)])
    result = await _call(tools, adapter, **_owner_close())
    assert result["error_type"] == REFUSED, result
    adapter.post_message.assert_not_awaited()


async def test_the_humans_replay_passes_after_the_owner_changed(
    tools: dict[str, Any],
) -> None:
    """msg-2541: the human closed a thread they owned; Conclair recorded
    ``owner_override=False`` and no sanction. The owner has changed since."""
    adapter = _conclair(owner="Bohr", checks=[_match(author="human", closes_thread=T)])
    result = await _call(
        tools, adapter, msg_type="decide", author="human", content="x", closes_thread=T
    )
    assert result["replayed"] is True, result
    adapter.post_message.assert_not_awaited()


async def test_a_stored_close_with_an_unknown_kind_is_unprovable(
    tools: dict[str, Any],
) -> None:
    adapter = _conclair(
        checks=[_match(author="Heisenberg", closes_thread=T, owner_override=True, kind="mystery")]
    )
    result = await _call(tools, adapter, **_owner_close())
    assert result["error_type"] == UNPROVABLE


async def test_an_unreadable_thread_makes_a_close_replay_unprovable(
    tools: dict[str, Any],
) -> None:
    adapter = _conclair(checks=[_match(author="Heisenberg", closes_thread=T)])
    adapter.get_thread = AsyncMock(return_value={"error_type": "ConclairUpstreamError"})
    result = await _call(tools, adapter, **_owner_close())
    assert result["error_type"] == UNPROVABLE


async def test_a_stored_author_that_is_not_the_caller_is_refused(
    tools: dict[str, Any],
) -> None:
    adapter = _conclair(checks=[_match(author="Einstein")])
    result = await _call(tools, adapter, **_report())
    assert result["error_type"] == UNPROVABLE


# --------------------------------------------------------------------------- #
# Step 5 (msg-2213 C-3): look again just before a state gate refuses.
# --------------------------------------------------------------------------- #


def _gated_close() -> dict[str, Any]:
    # Heisenberg owns a gated thread with no fresh APPROVE: the naysayer gate refuses.
    return _owner_close()


async def test_a_state_refusal_with_no_stored_post_stands(tools: dict[str, Any]) -> None:
    adapter = _conclair(tags=[GATE_TAG], checks=[ABSENT, ABSENT])
    result = await _call(tools, adapter, **_gated_close())
    assert result["error_type"] == "NaysayerReviewRequiredError", result
    assert adapter.replay_check.await_count == 2
    adapter.post_message.assert_not_awaited()


async def test_a_first_post_that_committed_meanwhile_answers_the_refused_retry(
    tools: dict[str, Any],
) -> None:
    """absent at the first look; the first post commits; the gate refuses;
    the second look matches and the stored id comes back."""
    adapter = _conclair(
        tags=[GATE_TAG], checks=[ABSENT, _match(author="Heisenberg", closes_thread=T)]
    )
    result = await _call(tools, adapter, **_gated_close())
    assert result["replayed"] is True, result
    adapter.post_message.assert_not_awaited()


async def test_the_second_look_still_checks_the_authority(tools: dict[str, Any]) -> None:
    adapter = _conclair(
        owner="Bohr", tags=[GATE_TAG],
        checks=[ABSENT, _match(author="Heisenberg", closes_thread=T)],
    )
    # The thread's owner is now Bohr. The policies are patched to refuse so
    # the call reaches the look made just before a refusal.
    with patch.object(
        chatroom_tools, "_enforce_close_policies",
        AsyncMock(return_value={
            "action": "block", "envelope": {"error_type": "NaysayerGateError"},
        }),
    ):
        result = await _call(tools, adapter, **_gated_close())
    assert result["error_type"] == REFUSED, result


async def test_a_409_at_the_second_look_is_returned(tools: dict[str, Any]) -> None:
    adapter = _conclair(tags=[GATE_TAG], checks=[ABSENT, REUSED])
    result = await _call(tools, adapter, **_gated_close())
    assert result == REUSED


# --------------------------------------------------------------------------- #
# Step 4: the post route's 409, and a post Conclair answered as a replay.
# --------------------------------------------------------------------------- #


async def test_a_409_from_the_post_route_is_answered_by_a_matching_request(
    tools: dict[str, Any],
) -> None:
    """A concurrent first post with the same request but another body (a
    different note) committed in between."""
    adapter = _conclair(checks=[ABSENT, _match(author="Bohr")], post=REUSED)
    result = await _call(tools, adapter, **_report())
    assert result["replayed"] is True
    assert result["msg"]["msg_id"] == "msg-7"


async def test_a_409_from_the_post_route_with_no_match_is_returned(
    tools: dict[str, Any],
) -> None:
    adapter = _conclair(checks=[ABSENT, REUSED], post=REUSED)
    assert await _call(tools, adapter, **_report()) == REUSED
    adapter = _conclair(checks=[ABSENT, ABSENT], post=REUSED)
    assert await _call(tools, adapter, **_report()) == REUSED


async def test_a_409_then_match_without_the_authority_is_refused(
    tools: dict[str, Any],
) -> None:
    adapter = _conclair(
        owner="Bohr", checks=[ABSENT, _match(author="Heisenberg", closes_thread=T)], post=REUSED
    )
    with patch.object(
        chatroom_tools, "_enforce_close_policies",
        AsyncMock(return_value={
            "action": "proceed", "content": "done here", "owner_override": False,
            "owner_override_reason": None, "close_sanction": None,
        }),
    ):
        result = await _call(tools, adapter, **_owner_close())
    assert result["error_type"] == REFUSED, result


async def test_a_post_conclair_replayed_is_returned_after_the_authority_check(
    tools: dict[str, Any],
) -> None:
    replayed = {"msg": {"msg_id": "msg-7", "content": "progress"},
                "thread_status_changed_to": None, "replayed": True}
    adapter = _conclair(checks=[ABSENT, _match(author="Bohr")], post=replayed)
    assert await _call(tools, adapter, **_report()) == replayed

    adapter = _conclair(checks=[ABSENT, ABSENT], post=replayed)
    result = await _call(tools, adapter, **_report())
    assert result["error_type"] == chatroom_tools.REPLAY_CHECK_UNEXPECTED


# --------------------------------------------------------------------------- #
# Every success from a stored post runs ``_authorize_replay``.
# --------------------------------------------------------------------------- #


@pytest.mark.parametrize(
    ("checks", "post", "block"),
    [
        ([_match(author="Heisenberg", closes_thread=T)], None, False),           # step 2
        ([ABSENT, _match(author="Heisenberg", closes_thread=T)], None, True),    # step 5
        ([ABSENT, _match(author="Heisenberg", closes_thread=T)], REUSED, False),  # step 4
        ([ABSENT, _match(author="Heisenberg", closes_thread=T)],
         {"msg": {"msg_id": "msg-7"}, "replayed": True}, False),              # route replay
    ],
    ids=["first-look", "before-refusal", "after-409", "route-replayed"],
)
async def test_every_stored_answer_runs_the_authority_check(
    tools: dict[str, Any],
    checks: list[dict[str, Any]],
    post: dict[str, Any] | None,
    block: bool,
) -> None:
    refusal = {"error_type": "SpyRefusal", "error": "refused by the spy"}
    adapter = _conclair(checks=checks, post=post)
    policy = (
        {"action": "block", "envelope": {"error_type": "NaysayerGateError"}}
        if block
        else {"action": "proceed", "content": "done here", "owner_override": False,
              "owner_override_reason": None, "close_sanction": None}
    )
    spy = AsyncMock(return_value=refusal)
    with patch.object(chatroom_tools, "_authorize_replay", spy), \
         patch.object(chatroom_tools, "_enforce_close_policies", AsyncMock(return_value=policy)):
        result = await _call(tools, adapter, **_owner_close())
    assert result == refusal
    assert spy.await_count == 1
