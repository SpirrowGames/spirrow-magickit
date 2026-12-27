"""Writes by a configured author must declare ``role`` and ``embodiment``.

spirrow-magickit T-reject-fermi-posts-without-role-embodiment (Fermi msg-2262
D1-D4; design Bohr msg-2267 / msg-2269, Einstein msg-2268 / go).

- D1: the author list (default ``["Fermi"]``) is matched after strip +
  casefold; no identity lookup is involved.
- D2: a missing / empty / whitespace-only / ``None`` ``role`` or
  ``embodiment`` is refused with ``RoleEmbodimentRequired`` (HTTP 400 on the
  browser routes), before any lookup or write.
- D3: the refusal carries the agreed text verbatim.

Every write entry point is covered: the MCP tools ``chatroom_open_thread`` /
``chatroom_post_message`` (incl. ``decide`` + ``closes_thread``) /
``chatroom_close_thread`` and the browser routes for the same three. The
"nothing changed" checks run against a small stateful fake of Conclair, so a
refusal is shown to leave thread / message / event state exactly as it was.
"""

from __future__ import annotations

import copy
from pathlib import Path
from typing import Any
from unittest.mock import AsyncMock, MagicMock, patch

import httpx
import pytest

from magickit.config import Settings
from magickit.mcp.tools import chatroom as chatroom_tools

# D3 (Fermi msg-2262), split only at points where the original has no space,
# so the adjacent literals concatenate to the exact agreed text.
# The `duet_app` clause PR #194 added was withdrawn by
# T-magickit-embodiment-duet-app-correction (see the constant's comment).
D3_TEXT = (
    "Fermi の投稿には `role` と `embodiment` の明示が必要です"
    "（spirrow-mindwire T-fermi-declares-role）。"
    "`role` は投稿の内容で選びます。照合・計測・報告は `reviewer`、"
    "起票・提案・依頼は `proposer` です。`human` は使いません。"
    "`embodiment` は Claude Code なら `terminal_coding_agent`、"
    "claude.ai なら `web_ai_chat` です。"
    "規則の全文は、Claude Code では `~/.claude/CLAUDE.md` の"
    "「Fermi: the `role` on chatroom posts」、"
    "claude.ai ではユーザー設定の同じ節にあります。"
    "この投稿は保存されていません。値を付けて送り直してください。"
)


# --------------------------------------------------------------------------
# A stateful stand-in for Conclair: just enough state to see a write.
# --------------------------------------------------------------------------


class FakeConclair:
    def __init__(self) -> None:
        self.threads: dict[str, dict[str, Any]] = {}
        self.messages: list[dict[str, Any]] = []
        self.events: list[dict[str, Any]] = []
        self._clock = 0

    # state ---------------------------------------------------------------

    def snapshot(self) -> dict[str, Any]:
        return copy.deepcopy(
            {"threads": self.threads, "messages": self.messages, "events": self.events}
        )

    def event_count(self, action: str) -> int:
        return sum(1 for e in self.events if e["action"] == action)

    def _tick(self) -> str:
        self._clock += 1
        return f"2026-12-08T00:00:{self._clock:02d}Z"

    def _append(self, thread_id: str, msg: dict[str, Any]) -> dict[str, Any]:
        thread = self.threads[thread_id]
        msg_id = f"msg-{len(self.messages) + 1}"
        msg = {"msg_id": msg_id, "thread_id": thread_id, **msg}
        self.messages.append(msg)
        thread["msg_count"] += 1
        thread["last_msg_id"] = msg_id
        thread["last_activity_at"] = self._tick()
        self.events.append({"action": "post_message", "thread_id": thread_id})
        return msg

    def _resolve(self, thread_id: str, msg_id: str) -> None:
        thread = self.threads[thread_id]
        thread["status"] = "resolved"
        thread["resolved_by_msg"] = msg_id
        self.events.append({"action": "status_transition", "thread_id": thread_id})

    # adapter surface -----------------------------------------------------

    async def open_thread(self, *, project: str, thread_id: str, owner: str, **kw: Any):
        if thread_id in self.threads:
            return {"error_type": "ChatroomIntegrityError", "error": "exists"}
        self.threads[thread_id] = {
            "thread_id": thread_id,
            "owner": owner,
            "status": "active",
            "tags": list(kw.get("tags") or []),
            "msg_count": 0,
            "last_msg_id": None,
            "last_activity_at": None,
            "resolved_by_msg": None,
        }
        self.events.append({"action": "open_thread", "thread_id": thread_id})
        msg = self._append(
            thread_id,
            {
                "type": "propose",
                "author": owner,
                "content": kw.get("propose_content"),
                "role": kw.get("role"),
                "embodiment": kw.get("embodiment"),
            },
        )
        return {"thread": dict(self.threads[thread_id]), "msg": msg}

    async def post_message(self, *, project: str, thread_id: str, **kw: Any):
        msg = self._append(
            thread_id,
            {
                "type": kw.get("type"),
                "author": kw.get("author"),
                "content": kw.get("content"),
                "role": kw.get("role"),
                "embodiment": kw.get("embodiment"),
                "closes_thread": kw.get("closes_thread"),
                "disposition": kw.get("disposition"),
            },
        )
        changed = None
        if kw.get("type") == "decide" and kw.get("closes_thread"):
            self._resolve(kw["closes_thread"], msg["msg_id"])
            changed = "resolved"
        return {"msg": msg, "thread_status_changed_to": changed}

    async def close_thread(self, *, project: str, thread_id: str, **kw: Any):
        msg = self._append(
            thread_id,
            {
                "type": "decide",
                "author": kw.get("author"),
                "content": kw.get("summary_content"),
                "role": kw.get("role"),
                "embodiment": kw.get("embodiment"),
                "closes_thread": thread_id,
            },
        )
        self._resolve(thread_id, msg["msg_id"])
        return {"thread": dict(self.threads[thread_id]), "decide_msg": msg}

    async def get_thread(self, *, project: str, thread_id: str, **_: Any):
        if thread_id not in self.threads:
            return {"error_type": "ChatroomNotFoundError", "error": "no thread"}
        return {
            "thread": dict(self.threads[thread_id]),
            "messages": [m for m in self.messages if m["thread_id"] == thread_id],
        }

    async def close(self) -> None:
        return None


def _identity(name: str) -> dict[str, Any]:
    return {
        "success": True,
        "found": True,
        "identity": {
            "identity_name": name,
            "user": "sgadmin",
            "allowed_roles": ["proposer", "reviewer"],
            "independence_class": "main-chain",
            "persona_description": "",
        },
        "message": "ok",
    }


def _registry() -> AsyncMock:
    known = {"Fermi", "Bohr"}

    async def _fn(*, identity_name: str, **_: Any) -> dict[str, Any]:
        if identity_name in known:
            return _identity(identity_name)
        return {"success": True, "found": False, "identity": None, "message": "none"}

    return AsyncMock(side_effect=_fn)


def _settings(**overrides: Any) -> Settings:
    return Settings(
        conclair_url="http://localhost:8115",
        conclair_timeout=5.0,
        prismind_url="http://localhost:8002",
        prismind_timeout=5.0,
        **overrides,
    )


class World:
    """Fake Conclair + Prismind, with a count of adapter constructions."""

    def __init__(self) -> None:
        self.conclair = FakeConclair()
        self.prismind = MagicMock()
        self.prismind.get_identity = _registry()
        self.adapters_built = 0

    def adapter(self) -> FakeConclair:
        self.adapters_built += 1
        return self.conclair

    def seed_thread(self, thread_id: str = "T-1", owner: str = "Fermi") -> None:
        # Seeded directly so a test's refusal runs against a thread that has
        # real state (one propose msg, an open_thread event).
        self.conclair.threads[thread_id] = {
            "thread_id": thread_id,
            "owner": owner,
            "status": "active",
            "tags": [],
            "msg_count": 0,
            "last_msg_id": None,
            "last_activity_at": None,
            "resolved_by_msg": None,
        }
        self.conclair.events.append({"action": "open_thread", "thread_id": thread_id})
        self.conclair._append(thread_id, {"type": "propose", "author": owner})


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
def world():
    w = World()
    with (
        patch.object(chatroom_tools, "_adapter", side_effect=w.adapter),
        patch.object(chatroom_tools, "_prismind_adapter", return_value=w.prismind),
    ):
        yield w
    chatroom_tools._settings = None


@pytest.fixture
def tools(world):
    return _capture_tools(_settings())


def _assert_untouched(world: World, before: dict[str, Any]) -> None:
    assert world.conclair.snapshot() == before
    assert world.adapters_built == 0
    world.prismind.get_identity.assert_not_awaited()


def _assert_refused(result: dict[str, Any], *, missing: list[str]) -> None:
    assert result["error_type"] == "RoleEmbodimentRequired"
    assert result["error"] == chatroom_tools._ROLE_EMBODIMENT_REQUIRED_MESSAGE
    assert result["details"]["missing"] == missing


# --------------------------------------------------------------------------
# The check itself (pure).
# --------------------------------------------------------------------------


def test_message_is_d3_verbatim() -> None:
    # Exact comparison: no normalisation, so a dropped or added space fails.
    assert chatroom_tools._ROLE_EMBODIMENT_REQUIRED_MESSAGE == D3_TEXT


@pytest.mark.parametrize("bad", [None, "", "  \t", 1])
def test_missing_values_are_refused_without_raising(bad: Any) -> None:
    chatroom_tools.configure(_settings())
    try:
        role_missing = chatroom_tools._check_role_embodiment_declared(
            author="Fermi", role=bad, embodiment="terminal_coding_agent"
        )
        emb_missing = chatroom_tools._check_role_embodiment_declared(
            author="Fermi", role="reviewer", embodiment=bad
        )
        both = chatroom_tools._check_role_embodiment_declared(
            author="Fermi", role=bad, embodiment=bad
        )
    finally:
        chatroom_tools._settings = None
    assert role_missing is not None and role_missing["details"]["missing"] == ["role"]
    assert emb_missing is not None and emb_missing["details"]["missing"] == ["embodiment"]
    assert both is not None and both["details"]["missing"] == ["role", "embodiment"]


@pytest.mark.parametrize("author", ["Fermi", " fermi ", "FERMI", "fErMi\t"])
def test_author_match_ignores_case_and_surrounding_space(author: str) -> None:
    chatroom_tools.configure(_settings())
    try:
        result = chatroom_tools._check_role_embodiment_declared(
            author=author, role="", embodiment=""
        )
    finally:
        chatroom_tools._settings = None
    assert result is not None
    assert result["details"]["author"] == author


@pytest.mark.parametrize("author", ["Bohr", "human", "Fermi2", "", None])
def test_other_authors_are_not_checked(author: Any) -> None:
    chatroom_tools.configure(_settings())
    try:
        result = chatroom_tools._check_role_embodiment_declared(
            author=author, role="", embodiment=""
        )
    finally:
        chatroom_tools._settings = None
    assert result is None


def test_declared_values_pass_unchanged() -> None:
    chatroom_tools.configure(_settings())
    try:
        assert (
            chatroom_tools._check_role_embodiment_declared(
                author="Fermi", role="reviewer", embodiment="web_ai_chat"
            )
            is None
        )
    finally:
        chatroom_tools._settings = None


def test_author_list_comes_from_settings() -> None:
    chatroom_tools.configure(_settings(role_embodiment_required_authors=[" Curie "]))
    try:
        assert chatroom_tools._check_role_embodiment_declared(
            author="curie", role="", embodiment=""
        ) is not None
        assert chatroom_tools._check_role_embodiment_declared(
            author="Fermi", role="", embodiment=""
        ) is None
    finally:
        chatroom_tools._settings = None


def test_unconfigured_module_falls_back_to_default_list() -> None:
    chatroom_tools._settings = None
    assert chatroom_tools._check_role_embodiment_declared(
        author="Fermi", role="", embodiment=""
    ) is not None


# --------------------------------------------------------------------------
# Settings.
# --------------------------------------------------------------------------


def test_default_author_list_is_fermi() -> None:
    assert Settings().role_embodiment_required_authors == ["Fermi"]


def test_yaml_overrides_author_list(tmp_path: Path) -> None:
    cfg = tmp_path / "c.yaml"
    cfg.write_text("role_embodiment_required_authors: [Fermi, Curie]\n", encoding="utf-8")
    assert Settings.from_yaml(cfg).role_embodiment_required_authors == ["Fermi", "Curie"]


def test_yaml_absent_key_keeps_default(tmp_path: Path) -> None:
    cfg = tmp_path / "c.yaml"
    cfg.write_text("mcp:\n  port: 8114\n", encoding="utf-8")
    assert Settings.from_yaml(cfg).role_embodiment_required_authors == ["Fermi"]


def test_yaml_scalar_is_refused(tmp_path: Path) -> None:
    cfg = tmp_path / "c.yaml"
    cfg.write_text("role_embodiment_required_authors: Fermi\n", encoding="utf-8")
    with pytest.raises(ValueError):
        Settings.from_yaml(cfg)


def test_blank_entry_is_refused() -> None:
    with pytest.raises(ValueError):
        Settings(role_embodiment_required_authors=["Fermi", "  "])


# --------------------------------------------------------------------------
# MCP: chatroom_open_thread
# --------------------------------------------------------------------------


async def _mcp_open(tools, **kw: Any) -> dict[str, Any]:
    args = {
        "project": "p",
        "thread_id": "T-new",
        "title": "t",
        "owner": "Fermi",
        "propose_content": "hi",
    }
    args.update(kw)
    return await tools["chatroom_open_thread"](**args)


@pytest.mark.parametrize(
    ("kw", "missing"),
    [
        ({}, ["role", "embodiment"]),  # both omitted
        ({"embodiment": "terminal_coding_agent"}, ["role"]),
        ({"role": "proposer"}, ["embodiment"]),
        ({"role": "", "embodiment": ""}, ["role", "embodiment"]),
        ({"role": " ", "embodiment": "terminal_coding_agent"}, ["role"]),
        ({"role": "proposer", "embodiment": "\t"}, ["embodiment"]),
    ],
)
@pytest.mark.asyncio
async def test_mcp_open_thread_refused_leaves_nothing(world, tools, kw, missing) -> None:
    before = world.conclair.snapshot()
    result = await _mcp_open(tools, **kw)
    _assert_refused(result, missing=missing)
    _assert_untouched(world, before)
    assert "T-new" not in world.conclair.threads
    assert world.conclair.event_count("open_thread") == 0


@pytest.mark.asyncio
async def test_mcp_open_thread_same_id_can_be_reopened_after_refusal(world, tools) -> None:
    refused = await _mcp_open(tools, owner=" FERMI ")
    assert refused["error_type"] == "RoleEmbodimentRequired"
    ok = await _mcp_open(tools, role="proposer", embodiment="terminal_coding_agent")
    assert "error_type" not in ok
    assert world.conclair.threads["T-new"]["msg_count"] == 1
    assert world.conclair.event_count("open_thread") == 1
    msg = world.conclair.messages[-1]
    assert (msg["role"], msg["embodiment"]) == ("proposer", "terminal_coding_agent")


@pytest.mark.asyncio
async def test_mcp_open_thread_other_author_unchanged(world, tools) -> None:
    result = await _mcp_open(tools, owner="Bohr")
    assert "error_type" not in result
    assert world.conclair.threads["T-new"]["owner"] == "Bohr"


# --------------------------------------------------------------------------
# MCP: chatroom_post_message
# --------------------------------------------------------------------------


async def _mcp_post(tools, **kw: Any) -> dict[str, Any]:
    args = {
        "project": "p",
        "thread_id": "T-1",
        "msg_type": "report",
        "author": "Fermi",
        "content": "measured",
    }
    args.update(kw)
    return await tools["chatroom_post_message"](**args)


@pytest.mark.parametrize(
    ("kw", "missing"),
    [
        ({}, ["role", "embodiment"]),
        ({"embodiment": "web_ai_chat"}, ["role"]),
        ({"role": "reviewer"}, ["embodiment"]),
        ({"role": "", "embodiment": ""}, ["role", "embodiment"]),
        ({"role": "  ", "embodiment": "web_ai_chat"}, ["role"]),
        ({"author": "fermi", "role": "reviewer", "embodiment": " "}, ["embodiment"]),
    ],
)
@pytest.mark.asyncio
async def test_mcp_post_refused_leaves_nothing(world, tools, kw, missing) -> None:
    world.seed_thread()
    before = world.conclair.snapshot()
    result = await _mcp_post(tools, **kw)
    _assert_refused(result, missing=missing)
    _assert_untouched(world, before)
    thread = world.conclair.threads["T-1"]
    assert (thread["msg_count"], thread["last_msg_id"]) == (1, "msg-1")
    assert len(world.conclair.messages) == 1
    assert world.conclair.event_count("post_message") == 1


@pytest.mark.asyncio
async def test_mcp_post_declared_succeeds(world, tools) -> None:
    world.seed_thread()
    result = await _mcp_post(tools, role="reviewer", embodiment="web_ai_chat")
    assert "error_type" not in result
    assert world.conclair.threads["T-1"]["msg_count"] == 2
    msg = world.conclair.messages[-1]
    assert (msg["role"], msg["embodiment"]) == ("reviewer", "web_ai_chat")


@pytest.mark.asyncio
async def test_mcp_post_duet_app_is_forwarded_and_read_back_unchanged(world, tools) -> None:
    """R-2a (a), T-magickit-embodiment-duet-app: a post (author Noether) declaring
    ``embodiment=duet_app`` is accepted, handed to Conclair as ``duet_app``
    and read back as ``duet_app`` -- no default replaces it on either path.

    Evidence boundary: this shows Magickit forwards the value and reads it
    back unchanged, checked against ``FakeConclair`` (Magickit's in-memory
    stand-in for Conclair). It is not a cross-project integration test;
    actual storage in Conclair is R-2b's evidence
    (spirrow-conclair/T-conclair-embodiment-duet-app).

    The author is Noether, not Fermi: under D-6 of spirrow-mindwire
    T-noether-duet-background-identity Fermi does not post from Duet, so this
    test pins neither acceptance nor refusal of a Fermi ``duet_app`` post
    (T-magickit-embodiment-duet-app-correction). Fermi's declared ``role`` and
    ``embodiment`` surviving the write is pinned by
    ``test_mcp_post_declared_succeeds`` / ``test_ui_post_declared_succeeds``.
    """
    world.seed_thread(owner="Noether")
    result = await _mcp_post(tools, author="Noether", embodiment="duet_app")
    assert "error_type" not in result
    sent = world.conclair.messages[-1]
    assert (sent["author"], sent["embodiment"]) == ("Noether", "duet_app")
    view = await tools["chatroom_get_thread"](project="p", thread_id="T-1")
    assert "error_type" not in view
    read_back = [m for m in view["messages"] if m["msg_id"] == sent["msg_id"]]
    assert [m["embodiment"] for m in read_back] == ["duet_app"]


@pytest.mark.asyncio
async def test_mcp_post_other_author_unchanged(world, tools) -> None:
    world.seed_thread(owner="Bohr")
    result = await _mcp_post(tools, author="Bohr")
    assert "error_type" not in result
    assert world.conclair.messages[-1]["author"] == "Bohr"


# --------------------------------------------------------------------------
# "decide": post_message(decide, closes_thread) and chatroom_close_thread
# --------------------------------------------------------------------------


def _decide_state(world: World) -> dict[str, Any]:
    thread = world.conclair.threads["T-1"]
    return {
        "status": thread["status"],
        "resolved_by_msg": thread["resolved_by_msg"],
        "closes_thread_targets": [
            m.get("closes_thread") for m in world.conclair.messages if m.get("closes_thread")
        ],
        "dispositions": [
            m.get("disposition") for m in world.conclair.messages if m.get("disposition")
        ],
        "msg_count": thread["msg_count"],
        "last_msg_id": thread["last_msg_id"],
        "last_activity_at": thread["last_activity_at"],
        "messages": len(world.conclair.messages),
        "status_transition_events": world.conclair.event_count("status_transition"),
        "post_message_events": world.conclair.event_count("post_message"),
    }


@pytest.mark.parametrize(
    ("kw", "missing"),
    [
        ({}, ["role", "embodiment"]),
        ({"embodiment": "terminal_coding_agent"}, ["role"]),
        ({"role": "proposer"}, ["embodiment"]),
        ({"role": "", "embodiment": "  "}, ["role", "embodiment"]),
    ],
)
@pytest.mark.asyncio
async def test_mcp_decide_closing_post_refused_leaves_nothing(world, tools, kw, missing) -> None:
    world.seed_thread()
    before = world.conclair.snapshot()
    decide_before = _decide_state(world)
    result = await _mcp_post(
        tools,
        msg_type="decide",
        closes_thread="T-1",
        disposition={"kind": "done"},
        **kw,
    )
    _assert_refused(result, missing=missing)
    _assert_untouched(world, before)
    assert _decide_state(world) == decide_before
    assert decide_before["status"] == "active"


@pytest.mark.asyncio
async def test_mcp_decide_closing_post_declared_resolves(world, tools) -> None:
    world.seed_thread()
    result = await _mcp_post(
        tools,
        msg_type="decide",
        closes_thread="T-1",
        role="proposer",
        embodiment="terminal_coding_agent",
    )
    assert "error_type" not in result, result
    state = _decide_state(world)
    assert state["status"] == "resolved"
    assert state["resolved_by_msg"] == "msg-2"
    assert state["status_transition_events"] == 1


@pytest.mark.parametrize(
    ("kw", "missing"),
    [
        ({}, ["role", "embodiment"]),
        ({"embodiment": "terminal_coding_agent"}, ["role"]),
        ({"role": "proposer"}, ["embodiment"]),
        ({"role": "\t", "embodiment": ""}, ["role", "embodiment"]),
    ],
)
@pytest.mark.asyncio
async def test_mcp_close_thread_refused_leaves_nothing(world, tools, kw, missing) -> None:
    world.seed_thread()
    before = world.conclair.snapshot()
    decide_before = _decide_state(world)
    result = await tools["chatroom_close_thread"](
        project="p", thread_id="T-1", summary_content="done", author="Fermi", **kw
    )
    _assert_refused(result, missing=missing)
    _assert_untouched(world, before)
    assert _decide_state(world) == decide_before


@pytest.mark.asyncio
async def test_mcp_close_thread_declared_resolves(world, tools) -> None:
    world.seed_thread()
    result = await tools["chatroom_close_thread"](
        project="p",
        thread_id="T-1",
        summary_content="done",
        author="Fermi",
        role="proposer",
        embodiment="terminal_coding_agent",
    )
    assert "error_type" not in result, result
    assert world.conclair.threads["T-1"]["status"] == "resolved"
    msg = world.conclair.messages[-1]
    assert (msg["role"], msg["embodiment"]) == ("proposer", "terminal_coding_agent")


@pytest.mark.asyncio
async def test_mcp_close_thread_other_author_takes_existing_rules(world, tools) -> None:
    # Bohr without role / embodiment: this check stays out of the way and the
    # existing embodiment rule answers, as before.
    world.seed_thread(owner="Bohr")
    result = await tools["chatroom_close_thread"](
        project="p", thread_id="T-1", summary_content="done", author="Bohr"
    )
    assert result["error_type"] == "EmbodimentRequiredError"


# --------------------------------------------------------------------------
# Browser routes
# --------------------------------------------------------------------------


@pytest.fixture
async def client(world):
    from magickit.main import create_app

    chatroom_tools.configure(_settings())
    app = create_app()
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://testserver"
    ) as c:
        yield c


def _assert_ui_refused(response: httpx.Response) -> None:
    assert response.status_code == 400
    assert "RoleEmbodimentRequired" in response.text
    assert "この投稿は保存されていません" in response.text


@pytest.mark.parametrize(
    "extra",
    [
        {},  # fields omitted
        {"role": "", "embodiment": ""},
        {"role": "proposer", "embodiment": " "},
        {"role": " ", "embodiment": "terminal_coding_agent"},
    ],
)
@pytest.mark.asyncio
async def test_ui_open_thread_refused_leaves_nothing(world, client, extra) -> None:
    before = world.conclair.snapshot()
    response = await client.post(
        "/ui/projects/p/threads",
        data={"thread_id": "T-new", "title": "t", "owner": "Fermi", "propose_content": "c"}
        | extra,
    )
    _assert_ui_refused(response)
    _assert_untouched(world, before)


@pytest.mark.asyncio
async def test_ui_open_thread_declared_succeeds(world, client) -> None:
    response = await client.post(
        "/ui/projects/p/threads",
        data={
            "thread_id": "T-new",
            "title": "t",
            "owner": "Fermi",
            "propose_content": "c",
            "role": "proposer",
            "embodiment": "web_ai_chat",
        },
    )
    assert response.status_code == 200, response.text
    assert "T-new" in world.conclair.threads


@pytest.mark.parametrize(
    "extra",
    [
        {},
        {"role": "", "embodiment": ""},
        {"role": "reviewer", "embodiment": "  "},
        {"type": "decide", "closes_thread": "T-1"},
        {"type": "decide", "closes_thread": "T-1", "role": "proposer"},
    ],
)
@pytest.mark.asyncio
async def test_ui_post_refused_leaves_nothing(world, client, extra) -> None:
    world.seed_thread()
    before = world.conclair.snapshot()
    response = await client.post(
        "/ui/projects/p/threads/T-1/messages",
        data={"type": "report", "author": "FERMI", "content": "c"} | extra,
    )
    _assert_ui_refused(response)
    _assert_untouched(world, before)


@pytest.mark.asyncio
async def test_ui_post_declared_succeeds(world, client) -> None:
    world.seed_thread()
    response = await client.post(
        "/ui/projects/p/threads/T-1/messages",
        data={
            "type": "report",
            "author": "Fermi",
            "content": "c",
            "role": "reviewer",
            "embodiment": "web_ai_chat",
        },
    )
    assert response.status_code == 200, response.text
    assert world.conclair.threads["T-1"]["msg_count"] == 2
    msg = world.conclair.messages[-1]
    assert (msg["author"], msg["role"], msg["embodiment"]) == (
        "Fermi",
        "reviewer",
        "web_ai_chat",
    )


@pytest.mark.asyncio
async def test_ui_post_duet_app_is_stored_as_given(world, client) -> None:
    """R-2a (a), browser route: ``embodiment=duet_app`` reaches the (fake)
    Conclair unchanged. Same evidence boundary, and the same reason for the
    Noether author, as the MCP test above."""
    world.seed_thread(owner="Noether")
    response = await client.post(
        "/ui/projects/p/threads/T-1/messages",
        data={
            "type": "report",
            "author": "Noether",
            "content": "c",
            "embodiment": "duet_app",
        },
    )
    assert response.status_code == 200, response.text
    msg = world.conclair.messages[-1]
    assert (msg["author"], msg["embodiment"]) == ("Noether", "duet_app")


@pytest.mark.asyncio
async def test_ui_post_other_author_unchanged(world, client) -> None:
    world.seed_thread(owner="Bohr")
    response = await client.post(
        "/ui/projects/p/threads/T-1/messages",
        data={"type": "report", "author": "Bohr", "content": "c"},
    )
    assert response.status_code == 200, response.text
    assert world.conclair.threads["T-1"]["msg_count"] == 2


@pytest.mark.parametrize(
    "extra",
    [{}, {"role": "", "embodiment": ""}, {"role": "proposer", "embodiment": "\t"}],
)
@pytest.mark.asyncio
async def test_ui_close_refused_leaves_nothing(world, client, extra) -> None:
    world.seed_thread()
    before = world.conclair.snapshot()
    response = await client.post(
        "/ui/projects/p/threads/T-1/close",
        data={"author": " Fermi", "summary_content": "done"} | extra,
    )
    _assert_ui_refused(response)
    _assert_untouched(world, before)


@pytest.mark.asyncio
async def test_ui_close_declared_succeeds(world, client) -> None:
    world.seed_thread()
    response = await client.post(
        "/ui/projects/p/threads/T-1/close",
        data={
            "author": "Fermi",
            "summary_content": "done",
            "role": "proposer",
            "embodiment": "terminal_coding_agent",
        },
    )
    assert response.status_code == 200, response.text
    assert world.conclair.threads["T-1"]["status"] == "resolved"
