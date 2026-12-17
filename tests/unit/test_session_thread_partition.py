"""Thread dimension of ``checkpoint`` / ``resume`` (PR-M).

Chatroom ``T-checkpoint-partition-has-no-thread-dimension``: design msg-1871
§B (test rows M2-M9, M13, M14), revised by msg-2449 (B-Δ1-B-Δ4, M15, M16)
and msg-2451 (M15 case c).  The Prismind side (PR-P) is spirrow-prismind
#35 / #38, merged and live at ``b1fe454``.

Every test goes through the real ``PrismindAdapter`` code; only its two
transport methods (``call_tool`` / ``get_tool_schemas``) are replaced by
``FakePrismind``, which records every call (the spy) and answers with the
response shapes of Prismind ``b1fe454``.  Tests marked "MCP tool" go through
the registered tool functions, not the adapter.

FIXTURE SOURCES (msg-1871 M13, msg-2451 §1): every Prismind response shape
below is copied from merged Prismind ``b1fe454``; the source is named next to
each one.
"""

from __future__ import annotations

import json
from typing import Any
from unittest.mock import MagicMock

import pytest
from fastmcp.exceptions import ToolError

from magickit.adapters.prismind import (
    THREAD_SESSION_TOOLS,
    PrismindAdapter,
    PrismindThreadUnsupportedError,
    check_partition,
)
from magickit.config import Settings
from magickit.mcp.tools import lifecycle as lifecycle_tools
from magickit.mcp.tools import session as session_tools

PROJECT = "proj"
FIXED_USER = "fixed-user"  # what get_current_user() answers in these tests
PRISMIND_USER = "sgadmin"  # what Prismind resolves every user to today (F1)
AUTHOR = "Heisenberg"
SAVE_TOOLS = ("save_session", "end_session", "update_session_progress")

# --- Fixtures copied from Prismind b1fe454 ---------------------------------

# tests/test_session_thread_partition.py::TestT10UnreadOnMissingConfig::
# test_unregistered_project_with_thread_is_unread (shape: server.py start_session
# dispatch, ``thread_state`` / ``reason`` / ``resolved``; no ``partition``).
T10_UNREAD = {
    "success": True,
    "project": "unregistered",
    "project_name": "",
    "author": AUTHOR,
    "current_phase": "",
    "current_task": "",
    "last_completed": "",
    "blockers": [],
    "recommended_docs": [],
    "notes": "",
    "last_summary": "",
    "next_action": "",
    "thread_state": "unread",
    "reason": "project_config_not_found",
    "resolved": {"project": "unregistered"},
}

# server.py ``_partition_error_response`` as pinned by
# tests/test_session_thread_partition.py::TestT16UnknownAuthorRejected
# (message text: partition_resolver.py ``PartitionNotFoundError``).
T16_NOT_FOUND = {
    "success": False,
    "error": "author 'nobody' does not match a registered identity "
    "(candidates: Bohr, Heisenberg)",
    "error_kind": "partition_not_found",
    "candidates": ["Bohr", "Heisenberg"],
}

# Same function, as pinned by ::TestT17NormalisationCollisionRejected
# (``store.register("bohr")`` next to the registered "Bohr", author "BOHR").
T17_COLLISION = {
    "success": False,
    "error": "author 'BOHR' is ambiguous: it matches Bohr, bohr",
    "error_kind": "partition_not_found",
    "candidates": ["Bohr", "Heisenberg", "bohr"],
    "collisions": ["Bohr", "bohr"],
}

# server.py ``_dispatch_tool_sync`` final ``else`` branch.
UNKNOWN_TOOL = {"success": False, "error": "Unknown tool: update_progress"}


def _schema(with_thread: bool) -> dict[str, Any]:
    props: dict[str, Any] = {"project": {"type": "string"}, "author": {"type": "string"}}
    if with_thread:
        props["thread"] = {"type": "string"}
    return {"type": "object", "properties": props}


class FakePrismind:
    """Prismind b1fe454 session dispatch over an in-memory store.

    Partition keys are ``(author, thread)``; ``thread == ""`` is the legacy
    key.  The echo is ``{"user": "sgadmin", "author", "thread"}`` as built
    from the resolved key (T11 / T12).  ``override`` replaces the answer of
    one tool with a canned response, to exercise malformed answers.
    """

    def __init__(self, *, missing_thread: tuple[str, ...] = ()) -> None:
        self.calls: list[tuple[str, dict[str, Any]]] = []
        self.schema_reads = 0
        self.missing_thread = missing_thread
        self.store: dict[tuple[str, str], dict[str, Any]] = {}
        self.override: dict[str, Any] = {}
        self.echo_author: str | None = None  # canonicalise the echo (M16)
        self.echo_user = PRISMIND_USER

    def session_calls(self) -> list[tuple[str, dict[str, Any]]]:
        return [c for c in self.calls if c[0] != "search_knowledge"]

    def save_calls(self) -> list[tuple[str, dict[str, Any]]]:
        return [c for c in self.calls if c[0] in SAVE_TOOLS]

    async def get_tool_schemas(self) -> list[dict[str, Any]]:
        self.schema_reads += 1
        return [
            {"name": t, "description": "", "inputSchema": _schema(t not in self.missing_thread)}
            for t in THREAD_SESSION_TOOLS
        ]

    def _partition(self, author: str, thread: str) -> dict[str, str]:
        return {
            "user": self.echo_user,
            "author": self.echo_author if self.echo_author is not None else author,
            "thread": thread,
        }

    async def call_tool(self, name: str, arguments: dict[str, Any]) -> Any:
        self.calls.append((name, dict(arguments)))
        if name == "search_knowledge":
            return "[]"
        if name in self.override:
            return json.dumps(self.override[name])
        author = arguments.get("author", "")
        thread = arguments.get("thread", "")
        key = (author, thread)
        if name == "start_session":
            state = self.store.get(key)
            resp: dict[str, Any] = {
                "success": True,
                "project": arguments.get("project", ""),
                "project_name": "",
                "author": author,
                "current_phase": "",
                "current_task": "",
                "last_completed": "",
                "blockers": [],
                "recommended_docs": [],
                "notes": "",
                "last_summary": "",
                "next_action": "",
            }
            if state:
                resp.update(state)
            if thread:
                resp["thread_state"] = "found" if state else "none"
                resp["partition"] = self._partition(author, thread)
            return json.dumps(resp)
        if name in SAVE_TOOLS:
            state = self.store.setdefault(key, {})
            for field_name in ("current_phase", "current_task", "next_action", "blockers", "notes"):
                if field_name in arguments:
                    state[field_name] = arguments[field_name]
            if "summary" in arguments:
                state["last_summary"] = arguments["summary"]
            resp = {"success": True, "saved_to": ["memory"], "message": "saved"}
            if name == "end_session":
                resp["session_duration"] = "0:00:01"
            if thread:
                resp["partition"] = self._partition(author, thread)
            return json.dumps(resp)
        return json.dumps({"success": False, "error": f"Unknown tool: {name}"})


@pytest.fixture
def fake(monkeypatch: pytest.MonkeyPatch) -> FakePrismind:
    server = FakePrismind()
    monkeypatch.setattr(PrismindAdapter, "call_tool", lambda self, n, a: server.call_tool(n, a))
    monkeypatch.setattr(PrismindAdapter, "get_tool_schemas", lambda self: server.get_tool_schemas())
    monkeypatch.setattr(session_tools, "get_current_user", lambda: FIXED_USER)
    monkeypatch.setattr(lifecycle_tools, "get_current_user", lambda: FIXED_USER)
    return server


def _capture(module: Any) -> dict[str, Any]:
    registered: dict[str, Any] = {}

    def fake_tool(*args: Any, **kwargs: Any):
        def decorator(fn):
            registered[fn.__name__] = fn
            return fn

        return decorator

    mcp = MagicMock()
    mcp.tool = fake_tool
    module.register_tools(mcp, Settings(prismind_url="http://localhost:8112", prismind_timeout=5.0))
    return registered


@pytest.fixture
def tools() -> dict[str, Any]:
    return _capture(session_tools)


async def _checkpoint(tools: dict[str, Any], **kw: Any) -> dict[str, Any]:
    args: dict[str, Any] = dict(
        summary="s", next_action="n", blockers=[], project=PROJECT,
        auto_extract=False, author=AUTHOR,
    )
    args.update(kw)
    return await tools["checkpoint"](**args)


async def _handoff(tools: dict[str, Any], **kw: Any) -> dict[str, Any]:
    args: dict[str, Any] = dict(
        next_action="n", blockers=[], project=PROJECT, save_insights=False, author=AUTHOR,
    )
    args.update(kw)
    return await tools["handoff"](**args)


async def _update(tools: dict[str, Any], **kw: Any) -> dict[str, Any]:
    args: dict[str, Any] = dict(project=PROJECT, current_phase="p", author=AUTHOR)
    args.update(kw)
    return await tools["update_progress"](**args)


async def _resume(tools: dict[str, Any], **kw: Any) -> dict[str, Any]:
    args: dict[str, Any] = dict(project=PROJECT, author=AUTHOR)
    args.update(kw)
    return await tools["resume"](**args)


# --- B1: validation before any I/O ----------------------------------------


class TestB1ThreadValidation:
    @pytest.mark.parametrize("author,thread", [
        (AUTHOR, "   "), (AUTHOR, "T:1"), ("", "T-1"),
    ])
    @pytest.mark.parametrize("call", [_checkpoint, _handoff, _update, _resume])
    @pytest.mark.asyncio
    async def test_rejected_before_any_call(self, tools, fake, call, author, thread):
        with pytest.raises(ToolError, match="rejected: .*Nothing was"):
            await call(tools, author=author, thread=thread)
        assert fake.calls == []
        assert fake.schema_reads == 0


# --- M2-M4: thread partitions kept apart, legacy unchanged (tool level) ----


class TestM2ToM4ThroughTheTools:
    @pytest.mark.asyncio
    async def test_m2_threads_are_kept_apart(self, tools, fake):
        await _checkpoint(tools, thread="A", current_phase="P-A", summary="sum-A")
        await _checkpoint(tools, thread="B", summary="sum-B")

        a = await _resume(tools, thread="A")
        b = await _resume(tools, thread="B")

        assert (a["current_phase"], a["last_summary"]) == ("P-A", "sum-A")
        assert (b["current_phase"], b["last_summary"]) == ("", "sum-B")
        assert a["partition"]["thread"] == "A" and b["partition"]["thread"] == "B"

    @pytest.mark.asyncio
    async def test_m3_unwritten_thread_is_none_and_empty(self, tools, fake):
        await _checkpoint(tools, thread="A", current_phase="P-A", summary="sum-A")
        await _checkpoint(tools, summary="legacy")

        c = await _resume(tools, thread="C")

        assert c["success"] is True
        assert c["thread_state"] == "none"
        assert c["state_read"] is True
        assert (c["current_phase"], c["last_summary"], c["next_action"]) == ("", "", "")

    @pytest.mark.asyncio
    async def test_m4_without_thread_nothing_changes_but_partition_scope(self, tools, fake):
        saved = await _checkpoint(tools, summary="legacy")
        got = await _resume(tools)

        assert all("thread" not in args for _, args in fake.session_calls())
        assert fake.schema_reads == 0
        assert saved["success"] is True and "partition" not in saved
        assert got["last_summary"] == "legacy"
        assert got["partition_scope"] == "author"
        for key in ("success", "thread_state", "state_read", "partition"):
            assert key not in got


# --- M5: server without ``thread`` -----------------------------------------


class TestM5ServerWithoutThread:
    @pytest.mark.parametrize("missing", [
        pytest.param(SAVE_TOOLS, id="save-side-only"),
        pytest.param(("start_session",), id="read-side-only"),
    ])
    @pytest.mark.parametrize("call", [_checkpoint, _handoff, _update])
    @pytest.mark.asyncio
    async def test_save_tools_error_with_no_save_call(self, tools, fake, call, missing):
        fake.missing_thread = missing
        result = await call(tools, thread="A")
        assert result["success"] is False
        assert "thread" in result["message"]
        assert fake.session_calls() == []

    @pytest.mark.parametrize("missing", [SAVE_TOOLS, ("start_session",)])
    @pytest.mark.asyncio
    async def test_resume_errors_with_no_call(self, tools, fake, missing):
        fake.missing_thread = missing
        with pytest.raises(RuntimeError, match="does not support thread"):
            await _resume(tools, thread="A")
        assert fake.session_calls() == []

    @pytest.mark.asyncio
    async def test_same_adapter_stays_rejected(self, fake):
        fake.missing_thread = ("start_session",)
        adapter = PrismindAdapter(sse_url="http://localhost:8112")
        for _ in range(2):
            with pytest.raises(PrismindThreadUnsupportedError):
                await adapter.save_session(summary="s", author=AUTHOR, thread="A")
        assert fake.schema_reads == 1  # cached per adapter instance
        assert fake.save_calls() == []


# --- M6 / M7 / M8 / M14: judging the echo ----------------------------------


class TestM6M7M8M14Judgment:
    @pytest.mark.asyncio
    async def test_m6_save_without_partition_fails(self, tools, fake):
        fake.override["save_session"] = {"success": True, "saved_to": ["memory"], "message": "ok"}
        result = await _checkpoint(tools, thread="A")
        assert result["success"] is False
        assert "session" not in result["saved_to"]

    @pytest.mark.parametrize("with_echo", [True, False])
    @pytest.mark.asyncio
    async def test_m6_resume_without_thread_state_fails(self, tools, fake, with_echo):
        resp = {"success": True, "author": AUTHOR, "current_phase": "leak"}
        if with_echo:
            resp["partition"] = {"user": PRISMIND_USER, "author": AUTHOR, "thread": "A"}
        fake.override["start_session"] = resp
        result = await _resume(tools, thread="A")
        assert result["success"] is False
        assert result["state_read"] is False
        assert "current_phase" not in result

    @pytest.mark.asyncio
    async def test_m7_thread_mismatch_fails_and_names_both(self, tools, fake):
        fake.override["save_session"] = {
            "success": True, "saved_to": ["memory"], "message": "ok",
            "partition": {"user": PRISMIND_USER, "author": AUTHOR, "thread": "B"},
        }
        result = await _checkpoint(tools, thread="A")
        assert result["success"] is False
        assert "'A'" in result["message"] and "'B'" in result["message"]
        assert result["actual_partition"]["thread"] == "B"

    @pytest.mark.asyncio
    async def test_m8_matching_echo_succeeds_and_sends_callers_values(self, tools, fake):
        result = await _checkpoint(tools, thread="A")
        (name, args), = fake.save_calls()
        assert name == "save_session"
        assert (args["author"], args["thread"]) == (AUTHOR, "A")
        assert result["success"] is True
        assert result["partition"] == {"user": PRISMIND_USER, "author": AUTHOR, "thread": "A"}

    @pytest.mark.asyncio
    async def test_m14_save_with_partition_and_no_thread_state(self, tools, fake):
        result = await _checkpoint(tools, thread="A")
        assert result["success"] is True
        assert result["persisted"] is True

    @pytest.mark.parametrize("call,tool", [
        (_handoff, "end_session"), (_update, "update_session_progress"),
    ])
    @pytest.mark.asyncio
    async def test_other_save_tools_judge_the_echo(self, tools, fake, call, tool):
        ok = await call(tools, thread="A")
        assert ok["success"] is True
        assert ok["partition"]["thread"] == "A"
        fake.override[tool] = {"success": True, "saved_to": ["memory"], "message": "ok"}
        assert (await call(tools, thread="A"))["success"] is False


# --- M9: user_explicit ------------------------------------------------------


class TestM9UserExplicit:
    """``get_current_user`` is fixed to FIXED_USER; Prismind echoes ``sgadmin``."""

    @pytest.mark.asyncio
    async def test_a_auto_user_is_not_compared(self, tools, fake):
        saved = await _checkpoint(tools, thread="A", user="")
        got = await _resume(tools, thread="A", user="")
        assert saved["success"] is True and got["success"] is True
        assert saved["partition"]["user"] == PRISMIND_USER
        assert got["partition"]["user"] == PRISMIND_USER
        assert got["user"] == FIXED_USER  # the existing field keeps its meaning

    @pytest.mark.asyncio
    async def test_b_explicit_user_is_compared(self, tools, fake):
        saved = await _checkpoint(tools, thread="A", user=FIXED_USER)
        assert saved["success"] is False
        assert saved["persisted"] is False
        assert saved["actual_partition"]["user"] == PRISMIND_USER
        assert FIXED_USER in saved["message"] and PRISMIND_USER in saved["message"]
        assert len(fake.save_calls()) == 1  # the write is not hidden

        got = await _resume(tools, thread="A", user=FIXED_USER)
        assert got["success"] is False
        assert got["actual_partition"]["user"] == PRISMIND_USER
        assert "last_summary" not in got

    def test_c_adapter_default_is_explicit(self):
        echo = {"user": PRISMIND_USER, "author": AUTHOR, "thread": "A"}
        assert check_partition(echo, user=FIXED_USER, author=AUTHOR, thread="A") is not None
        assert check_partition(
            echo, user=FIXED_USER, author=AUTHOR, thread="A", user_explicit=False
        ) is None


# --- M13: found / none / unread ----------------------------------------------


class TestM13ThreadStates:
    @pytest.mark.asyncio
    async def test_found(self, tools, fake):
        # Shape: Prismind ::TestT11PartitionMatchesKey::test_found_partition_is_the_key_read
        await _checkpoint(tools, thread="A", summary="sum-A")
        got = await _resume(tools, thread="A")
        assert (got["success"], got["state_read"], got["thread_state"]) == (True, True, "found")

    @pytest.mark.asyncio
    async def test_none(self, tools, fake):
        # Shape: ::TestT11PartitionMatchesKey::test_none_partition_is_the_key_read_and_no_fallback
        got = await _resume(tools, thread="C")
        assert (got["success"], got["state_read"], got["thread_state"]) == (True, True, "none")

    @pytest.mark.asyncio
    async def test_unread(self, tools, fake):
        fake.override["start_session"] = T10_UNREAD
        got = await _resume(tools, thread="T-10")
        assert (got["success"], got["state_read"], got["thread_state"]) == (False, False, "unread")
        assert got["message"] == "project_config_not_found"
        assert got["resolved"] == {"project": "unregistered"}
        assert "last_summary" not in got
        assert not any(c[0] == "search_knowledge" for c in fake.calls)


# --- M15: Prismind refusals reach the caller (B-Δ2) --------------------------


class TestM15FailurePassThrough:
    @pytest.mark.asyncio
    async def test_a_unknown_tool_is_failure(self, tools, fake):
        fake.override["update_session_progress"] = UNKNOWN_TOOL
        result = await _update(tools)
        assert result["success"] is False
        assert result["error"] == UNKNOWN_TOOL["error"]

    @pytest.mark.asyncio
    async def test_adapter_calls_update_session_progress(self, tools, fake):
        await _update(tools)
        assert [c[0] for c in fake.session_calls()] == ["update_session_progress"]

    @pytest.mark.parametrize("fixture", [
        pytest.param(T16_NOT_FOUND, id="b-partition-not-found"),
        pytest.param(T17_COLLISION, id="c-collision"),
    ])
    @pytest.mark.asyncio
    async def test_bc_diagnostics_pass_through_unchanged(self, tools, fake, fixture):
        for tool in ("save_session", "start_session"):
            fake.override[tool] = fixture
        saved = await _checkpoint(tools, thread="A")
        got = await _resume(tools, thread="A")
        for result in (saved, got):
            assert result["success"] is False
            for key in ("error", "error_kind", "candidates", "collisions"):
                assert result.get(key) == fixture.get(key)
            assert "thread_state" not in result["message"]
        assert saved["persisted"] is False

    @pytest.mark.parametrize("tool_name,kwargs", [
        ("advance_phase", {"force": True}),
        ("set_phase", {"phase": "P2"}),
    ])
    @pytest.mark.asyncio
    async def test_d_lifecycle_paths_fail(self, fake, monkeypatch, tool_name, kwargs):
        fake.override["update_session_progress"] = UNKNOWN_TOOL
        monkeypatch.setattr(
            PrismindAdapter, "get_progress",
            lambda self, **kw: _async({"current_phase": "P1", "phases": [
                {"phase": "P1", "tasks": []}, {"phase": "P2", "tasks": []},
            ]}),
        )
        lifecycle = _capture(lifecycle_tools)
        result = await lifecycle[tool_name](project=PROJECT, **kwargs)
        assert result["success"] is False
        assert "Unknown tool" in result["message"]


async def _async(value: Any) -> Any:
    return value


# --- M16: canonicalised author is a mismatch (B-Δ3) --------------------------


class TestM16AuthorCanonicalisation:
    @pytest.mark.asyncio
    async def test_canonicalised_echo_fails_and_shows_the_write(self, tools, fake):
        fake.echo_author = "Bohr"
        result = await _checkpoint(tools, author="bohr", thread="A")
        assert result["success"] is False
        assert result["persisted"] is False
        assert result["actual_partition"]["author"] == "Bohr"
        assert len(fake.save_calls()) == 1

    @pytest.mark.asyncio
    async def test_canonical_author_succeeds(self, tools, fake):
        fake.echo_author = "Bohr"
        result = await _checkpoint(tools, author="Bohr", thread="A")
        assert result["success"] is True


# --- M17: echo judged even when saved_to is absent (PR #173 gate round 1) ----


class TestM17EchoWithoutSavedTo:
    """A thread save answer without ``saved_to`` still has its echo judged.

    PR #173 gate round 1: ``persisted is None`` used to skip the echo check,
    hiding a write Prismind addressed to another partition.
    """

    @pytest.mark.parametrize("call,tool", [
        (_checkpoint, "save_session"), (_handoff, "end_session"),
    ])
    @pytest.mark.asyncio
    async def test_mismatching_echo_without_saved_to_shows_actual_partition(
        self, tools, fake, call, tool,
    ):
        echo = {"user": PRISMIND_USER, "author": AUTHOR, "thread": "B"}
        fake.override[tool] = {"success": True, "partition": echo}
        result = await call(tools, thread="A")
        assert result["success"] is False
        assert result["persisted"] is False
        assert result["actual_partition"] == echo
        assert "'A'" in result["message"] and "'B'" in result["message"]
        assert len(fake.save_calls()) == 1

    @pytest.mark.parametrize("call,tool", [
        (_checkpoint, "save_session"), (_handoff, "end_session"),
    ])
    @pytest.mark.asyncio
    async def test_matching_echo_without_saved_to_keeps_persistence_unknown(
        self, tools, fake, call, tool,
    ):
        echo = {"user": PRISMIND_USER, "author": AUTHOR, "thread": "A"}
        fake.override[tool] = {"success": True, "partition": echo}
        result = await call(tools, thread="A")
        assert result["success"] is False
        assert result["persisted"] is None
        assert "actual_partition" not in result
        assert "saved_to missing" in result["message"]
