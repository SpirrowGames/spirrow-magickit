"""knowledge_search / knowledge_add / knowledge_delete.

chatroom spirrow-magickit T-knowledge-category-voxel-mesh-inspection
(plan msg-2417, Takahito 承認済み 2026-12-10).
"""

from __future__ import annotations

import json
from types import SimpleNamespace
from typing import Any
from unittest.mock import patch

import pytest

from magickit.adapters.prismind import PrismindAdapter, PrismindCallError
from magickit.core import knowledge_deletions as deletions
from magickit.mcp.tools import knowledge

VOXEL = "voxel-mesh-inspection"
PROJECT = "spirrow-voxelworld"
ACTOR = {
    "actor_via": "mcp_oauth",
    "actor_sub": "sub-1",
    "actor_email": "fermi@example.com",
    "actor_client_id": "client-1",
}
WRITABLE = ["問題解決", "その他", VOXEL]


class FakePrismind(PrismindAdapter):
    """A PrismindAdapter whose Prismind is a dict of replies.

    Only ``call_knowledge_tool`` and the ``exclude_categories`` schema probe
    are replaced; the opt-in plan is the adapter's own.
    """

    def __init__(
        self,
        replies: dict[str, Any] | None = None,
        *,
        opt_in: list[str] | None = None,
        supports_exclude: bool = False,
    ) -> None:
        super().__init__(
            sse_url="http://prismind.invalid/sse",
            opt_in_categories=[VOXEL] if opt_in is None else opt_in,
        )
        self.replies = replies or {}
        self.calls: list[tuple[str, dict[str, Any]]] = []
        self.supports_exclude = supports_exclude

    async def _supports_exclude_categories(self) -> bool:
        return self.supports_exclude

    async def call_knowledge_tool(self, name: str, arguments: dict[str, Any]) -> dict[str, Any]:
        self.calls.append((name, dict(arguments)))
        reply = self.replies.get(name)
        if isinstance(reply, Exception):
            raise reply
        if reply is None:
            raise AssertionError(f"unexpected call {name}")
        return reply

    def names(self) -> list[str]:
        return [n for n, _ in self.calls]


def _settings(tmp_path, writable: list[str] | None = None) -> SimpleNamespace:
    return SimpleNamespace(
        knowledge_writable_categories=WRITABLE if writable is None else writable,
        knowledge_opt_in_categories=[VOXEL],
        prismind_url="http://prismind.invalid/sse",
        prismind_timeout=5.0,
        db_path=str(tmp_path / "magickit.db"),
    )


@pytest.fixture(autouse=True)
def _fixed_user(monkeypatch):
    monkeypatch.setattr(knowledge, "get_current_user", lambda: "tester")


def _entry(**overrides: Any) -> dict[str, Any]:
    entry = {
        "knowledge_id": "knowledge:1",
        "content": "rule 3: fold < 2deg on bg_floor is harmless",
        "category": VOXEL,
        "project": PROJECT,
        "tags": ["fold", "reg0"],
        "source": "ledger:rule-3",
        "created_at": "2026-12-10T00:00:00",
        "type": "knowledge",
    }
    entry.update(overrides)
    return entry


def _found(**overrides: Any) -> dict[str, Any]:
    return {"success": True, "found": True, "knowledge": _entry(**overrides), "message": ""}


DELETED = {"success": True, "knowledge_id": "knowledge:1", "rag_deleted": True, "category": VOXEL}


async def _rows(store: deletions.KnowledgeDeletionStore) -> list[dict[str, Any]]:
    out = []
    row_id = 1
    while (row := await store.get(row_id)) is not None:
        out.append(row)
        row_id += 1
    return out


# --- registration ---


async def _tool_names(allow_write: bool, tmp_path) -> set[str]:
    from fastmcp import Client, FastMCP

    mcp = FastMCP(name="t")
    knowledge.register_tools(mcp, _settings(tmp_path), allow_write=allow_write)
    async with Client(mcp) as c:
        return {t.name for t in await c.list_tools()}


@pytest.mark.asyncio
async def test_unauthenticated_instance_has_search_only(tmp_path):
    names = await _tool_names(False, tmp_path)
    assert "knowledge_search" in names
    assert "knowledge_add" not in names
    assert "knowledge_delete" not in names


@pytest.mark.asyncio
async def test_authenticated_instance_has_all_three(tmp_path):
    names = await _tool_names(True, tmp_path)
    assert {"knowledge_search", "knowledge_add", "knowledge_delete"} <= names


# --- search ---


@pytest.mark.asyncio
async def test_search_returns_rows_and_drops_other_categories(tmp_path):
    fake = FakePrismind(
        {
            "search_knowledge": {
                "success": True,
                "knowledge": [
                    {
                        "knowledge_id": "k1",
                        "content": "a",
                        "category": VOXEL,
                        "project": PROJECT,
                        "tags": ["fold"],
                        "source": "ledger:1",
                        "relevance_score": 0.9,
                    },
                    {
                        "knowledge_id": "k2",
                        "content": "b",
                        "category": "decision",
                        "project": PROJECT,
                        "tags": [],
                        "source": None,
                        "relevance_score": 0.8,
                    },
                ],
            }
        }
    )
    out = await knowledge.search_impl(
        _settings(tmp_path), query="fold", category=VOXEL, project=PROJECT, adapter=fake
    )
    assert out["ok"] is True
    assert [r["knowledge_id"] for r in out["results"]] == ["k1"]
    assert out["results"][0] == {
        "knowledge_id": "k1",
        "content": "a",
        "category": VOXEL,
        "project": PROJECT,
        "tags": ["fold"],
        "source": "ledger:1",
        "score": 0.9,
    }
    assert out["dropped_other_category"] == 1
    name, args = fake.calls[0]
    assert name == "search_knowledge"
    assert args["category"] == VOXEL and args["project"] == PROJECT and args["user"] == "tester"


@pytest.mark.asyncio
async def test_search_without_category_keeps_everything(tmp_path):
    fake = FakePrismind(
        {
            "search_knowledge": {
                "success": True,
                "knowledge": [
                    {"knowledge_id": "k2", "content": "b", "category": "decision"},
                ],
            }
        }
    )
    out = await knowledge.search_impl(_settings(tmp_path), query="x", adapter=fake)
    assert out["count"] == 1 and out["dropped_other_category"] == 0
    assert "category" not in fake.calls[0][1]


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "reply",
    [
        PrismindCallError("down"),
        {"success": False, "message": "RAG down"},
        {"success": True},  # no result list
    ],
)
async def test_search_failure_is_not_an_empty_result(tmp_path, reply):
    fake = FakePrismind({"search_knowledge": reply})
    out = await knowledge.search_impl(_settings(tmp_path), query="x", adapter=fake)
    assert out["ok"] is False
    assert out["error_type"] == "KnowledgeUnavailable"


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "kwargs",
    [
        {"query": ""},
        {"query": "x" * (knowledge.QUERY_MAX_CHARS + 1)},
        {"query": "x", "limit": 0},
        {"query": "x", "limit": knowledge.SEARCH_LIMIT_MAX + 1},
        {"query": "x", "limit": True},
        {"query": "x", "tags": ["ok", " "]},
    ],
)
async def test_search_rejects_bad_arguments_without_calling(tmp_path, kwargs):
    fake = FakePrismind()
    out = await knowledge.search_impl(_settings(tmp_path), adapter=fake, **kwargs)
    assert out["error_type"] == "InvalidArgument"
    assert fake.calls == []


# --- add ---


@pytest.mark.asyncio
async def test_add_passes_the_entry_through(tmp_path):
    fake = FakePrismind(
        {
            "add_knowledge": {
                "success": True,
                "knowledge_id": "knowledge:9",
                "tags": ["fold"],
                "message": "ok",
            }
        }
    )
    out = await knowledge.add_impl(
        _settings(tmp_path),
        actor=ACTOR,
        content=" body ",
        category=VOXEL,
        project=PROJECT,
        tags=["fold"],
        source="ledger:rule-3",
        adapter=fake,
    )
    assert out == {"ok": True, "knowledge_id": "knowledge:9", "tags": ["fold"], "message": "ok"}
    assert fake.calls == [
        (
            "add_knowledge",
            {
                "content": "body",
                "category": VOXEL,
                "project": PROJECT,
                "tags": ["fold"],
                "source": "ledger:rule-3",
                "user": "tester",
            },
        )
    ]


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "kwargs, error_type",
    [
        ({"actor": None}, "ActorUnverified"),
        ({"category": "decision"}, "CategoryNotWritable"),
        ({"category": "precedent"}, "CategoryNotWritable"),
        ({"category": ""}, "CategoryNotWritable"),
        ({"project": ""}, "InvalidArgument"),
        ({"content": "  "}, "InvalidArgument"),
        ({"content": "x" * (knowledge.CONTENT_MAX_CHARS + 1)}, "InvalidArgument"),
        ({"tags": ["t"] * (knowledge.TAGS_MAX + 1)}, "InvalidArgument"),
        ({"source": "s" * (knowledge.SOURCE_MAX_CHARS + 1)}, "InvalidArgument"),
    ],
)
async def test_add_refusals_write_nothing(tmp_path, kwargs, error_type):
    fake = FakePrismind()
    args = {"actor": ACTOR, "content": "body", "category": VOXEL, "project": PROJECT}
    args.update(kwargs)
    out = await knowledge.add_impl(_settings(tmp_path), adapter=fake, **args)
    assert out["ok"] is False and out["error_type"] == error_type
    assert fake.calls == []


@pytest.mark.asyncio
async def test_empty_writable_list_turns_writing_off(tmp_path):
    fake = FakePrismind()
    out = await knowledge.add_impl(
        _settings(tmp_path, writable=[]),
        actor=ACTOR,
        content="b",
        category=VOXEL,
        project=PROJECT,
        adapter=fake,
    )
    assert out["error_type"] == "CategoryNotWritable"
    assert fake.calls == []


@pytest.mark.asyncio
async def test_add_reports_prismind_refusal_and_unknown_outcome(tmp_path):
    refused = FakePrismind({"add_knowledge": {"success": False, "message": "無効なカテゴリです"}})
    out = await knowledge.add_impl(
        _settings(tmp_path),
        actor=ACTOR,
        content="b",
        category=VOXEL,
        project=PROJECT,
        adapter=refused,
    )
    assert out["error_type"] == "PrismindRefused" and "無効なカテゴリ" in out["message"]

    silent = FakePrismind({"add_knowledge": PrismindCallError("timeout")})
    out = await knowledge.add_impl(
        _settings(tmp_path),
        actor=ACTOR,
        content="b",
        category=VOXEL,
        project=PROJECT,
        adapter=silent,
    )
    assert out["error_type"] == "AddOutcomeUnknown"


# --- delete ---


def _delete_args(**overrides: Any) -> dict[str, Any]:
    args = {
        "actor": ACTOR,
        "knowledge_id": "knowledge:1",
        "category": VOXEL,
        "project": PROJECT,
        "reason": "rule 3 was withdrawn in the ledger",
    }
    args.update(overrides)
    return args


@pytest.mark.asyncio
async def test_delete_archives_then_deletes(tmp_path):
    store = deletions.KnowledgeDeletionStore(str(tmp_path / "m.db"))
    fake = FakePrismind({"get_knowledge": _found(), "delete_knowledge": DELETED})

    out = await knowledge.delete_impl(
        _settings(tmp_path), adapter=fake, store=store, **_delete_args()
    )

    assert out == {
        "ok": True,
        "deleted": True,
        "knowledge_id": "knowledge:1",
        "archive_id": 1,
        "archive_status_recorded": True,
    }
    assert fake.names() == ["get_knowledge", "delete_knowledge"]
    assert fake.calls[1][1] == {
        "knowledge_id": "knowledge:1",
        "project": PROJECT,
        "category": VOXEL,
        "user": "tester",
    }
    [row] = await _rows(store)
    assert row["status"] == deletions.STATUS_DELETED
    assert row["content"] == _entry()["content"]
    assert row["tags"] == ["fold", "reg0"]
    assert (row["category"], row["project"], row["source"]) == (VOXEL, PROJECT, "ledger:rule-3")
    assert row["reason"] == "rule 3 was withdrawn in the ledger"
    assert (row["actor_sub"], row["actor_email"]) == ("sub-1", "fermi@example.com")
    assert row["finished_at"]


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "found, error_type",
    [
        ({"success": True, "found": False, "knowledge": None}, "NotFound"),
        ({"success": False, "message": "RAG down"}, "KnowledgeUnavailable"),
        (PrismindCallError("down"), "KnowledgeUnavailable"),
        ({"success": True, "found": True, "knowledge": None}, "KnowledgeUnavailable"),
        (_found(category="decision"), "EntryMismatch"),
        (_found(category=""), "EntryMismatch"),
        (_found(project="spirrow-mindwire"), "EntryMismatch"),
        (_found(project=""), "EntryMismatch"),
        (_found(type="catalog"), "EntryMismatch"),
    ],
)
async def test_delete_stops_before_the_archive(tmp_path, found, error_type):
    store = deletions.KnowledgeDeletionStore(str(tmp_path / "m.db"))
    fake = FakePrismind({"get_knowledge": found})

    out = await knowledge.delete_impl(
        _settings(tmp_path), adapter=fake, store=store, **_delete_args()
    )

    assert out["ok"] is False and out["error_type"] == error_type
    assert fake.names() == ["get_knowledge"]
    assert await _rows(store) == []


def _found_without(key: str) -> dict[str, Any]:
    reply = _found()
    del reply["knowledge"][key]
    return reply


# PR #171 gate round 1: the archive row is the only copy after the delete, so
# a read that lacks something knowledge_add needs to put the entry back must
# stop before the archive, not archive a default ("" content, [] tags).
@pytest.mark.asyncio
@pytest.mark.parametrize(
    "found",
    [
        pytest.param(_found_without("content"), id="content-missing"),
        pytest.param(_found(content=None), id="content-null"),
        pytest.param(_found(content=["x"]), id="content-not-a-string"),
        pytest.param(_found_without("tags"), id="tags-missing"),
        pytest.param(_found(tags=None), id="tags-null"),
        pytest.param(_found(tags="fold"), id="tags-not-a-list"),
        pytest.param(_found(tags=["fold", 3]), id="tag-not-a-string"),
        pytest.param(_found_without("source"), id="source-missing"),
        pytest.param(_found(source=None), id="source-null"),
        pytest.param(_found_without("category"), id="category-missing"),
        pytest.param(_found_without("project"), id="project-missing"),
        pytest.param(_found_without("type"), id="type-missing"),
        pytest.param(_found_without("knowledge_id"), id="id-missing"),
        pytest.param(_found(knowledge_id="knowledge:2"), id="another-entry"),
    ],
)
async def test_unrestorable_read_stops_before_the_archive(tmp_path, found):
    store = deletions.KnowledgeDeletionStore(str(tmp_path / "m.db"))
    fake = FakePrismind({"get_knowledge": found, "delete_knowledge": DELETED})

    out = await knowledge.delete_impl(
        _settings(tmp_path), adapter=fake, store=store, **_delete_args()
    )

    assert out["ok"] is False and out["error_type"] == "KnowledgeUnavailable", out
    assert "nothing was deleted" in out["message"]
    assert fake.names() == ["get_knowledge"]
    assert await _rows(store) == []


@pytest.mark.asyncio
async def test_empty_content_and_tags_are_archived_as_they_are(tmp_path):
    # "" and [] that Prismind actually returned are the stored values, not gaps.
    store = deletions.KnowledgeDeletionStore(str(tmp_path / "m.db"))
    fake = FakePrismind(
        {"get_knowledge": _found(content="", tags=[], source=""), "delete_knowledge": DELETED}
    )
    out = await knowledge.delete_impl(
        _settings(tmp_path), adapter=fake, store=store, **_delete_args()
    )
    assert out["ok"] is True
    [row] = await _rows(store)
    assert (row["content"], row["tags"], row["source"]) == ("", [], "")


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "overrides, error_type",
    [
        ({"actor": None}, "ActorUnverified"),
        ({"category": "decision"}, "CategoryNotWritable"),
        ({"reason": " "}, "InvalidArgument"),
        ({"reason": "r" * (knowledge.REASON_MAX_CHARS + 1)}, "InvalidArgument"),
        ({"project": ""}, "InvalidArgument"),
        ({"knowledge_id": ""}, "InvalidArgument"),
    ],
)
async def test_delete_refusals_touch_nothing(tmp_path, overrides, error_type):
    store = deletions.KnowledgeDeletionStore(str(tmp_path / "m.db"))
    fake = FakePrismind()
    out = await knowledge.delete_impl(
        _settings(tmp_path), adapter=fake, store=store, **_delete_args(**overrides)
    )
    assert out["error_type"] == error_type
    assert fake.calls == []
    assert await _rows(store) == []


@pytest.mark.asyncio
async def test_no_archive_row_no_delete(tmp_path):
    class BrokenStore:
        async def record_pending(self, **_: Any) -> int:
            raise OSError("disk full")

    fake = FakePrismind({"get_knowledge": _found(), "delete_knowledge": DELETED})
    out = await knowledge.delete_impl(
        _settings(tmp_path), adapter=fake, store=BrokenStore(), **_delete_args()
    )
    assert out["error_type"] == "ArchiveUnavailable"
    assert fake.names() == ["get_knowledge"]


@pytest.mark.asyncio
async def test_prismind_refusal_is_recorded_as_not_deleted(tmp_path):
    store = deletions.KnowledgeDeletionStore(str(tmp_path / "m.db"))
    fake = FakePrismind(
        {
            "get_knowledge": _found(),
            "delete_knowledge": {
                "success": False,
                "message": "カテゴリが一致しません",
                "rag_deleted": False,
            },
        }
    )
    out = await knowledge.delete_impl(
        _settings(tmp_path), adapter=fake, store=store, **_delete_args()
    )
    assert out["error_type"] == "NotDeleted" and out["deleted"] is False
    [row] = await _rows(store)
    assert row["status"] == deletions.STATUS_NOT_DELETED
    assert "カテゴリが一致しません" in row["status_detail"]


@pytest.mark.asyncio
async def test_silent_delete_is_recorded_as_unknown(tmp_path):
    store = deletions.KnowledgeDeletionStore(str(tmp_path / "m.db"))
    fake = FakePrismind(
        {"get_knowledge": _found(), "delete_knowledge": PrismindCallError("timeout")}
    )
    out = await knowledge.delete_impl(
        _settings(tmp_path), adapter=fake, store=store, **_delete_args()
    )
    assert out["error_type"] == "DeleteOutcomeUnknown"
    [row] = await _rows(store)
    assert row["status"] == deletions.STATUS_UNKNOWN
    assert row["content"] == _entry()["content"]


@pytest.mark.asyncio
async def test_outcome_not_recorded_still_reports_the_delete(tmp_path):
    class HalfStore(deletions.KnowledgeDeletionStore):
        async def finish(self, row_id: int, *, status: str, detail: str | None) -> None:
            raise OSError("locked")

    store = HalfStore(str(tmp_path / "m.db"))
    fake = FakePrismind({"get_knowledge": _found(), "delete_knowledge": DELETED})
    out = await knowledge.delete_impl(
        _settings(tmp_path), adapter=fake, store=store, **_delete_args()
    )
    assert out["ok"] is True and out["archive_status_recorded"] is False
    [row] = await _rows(store)
    assert row["status"] == deletions.STATUS_PENDING
    assert row["content"] == _entry()["content"]


@pytest.mark.asyncio
async def test_finish_only_moves_pending_rows(tmp_path):
    store = deletions.KnowledgeDeletionStore(str(tmp_path / "m.db"))
    row_id = await store.record_pending(
        entry=deletions.DeletedEntry("k", "c", VOXEL, PROJECT, [], "", "", "knowledge"),
        reason="r",
        actor=ACTOR,
    )
    await store.finish(row_id, status=deletions.STATUS_DELETED, detail=None)
    await store.finish(row_id, status=deletions.STATUS_UNKNOWN, detail="late")
    assert (await store.get(row_id))["status"] == deletions.STATUS_DELETED
    with pytest.raises(ValueError):
        await store.finish(row_id, status=deletions.STATUS_PENDING, detail=None)


# --- the registered tools take the actor from the OAuth token ---


def _access_token(claims: dict[str, Any]):
    from fastmcp.server.auth.auth import AccessToken

    return AccessToken(token="t", client_id="client-f", scopes=[], claims=claims)


async def _call(tool: str, args: dict[str, Any], get_access_token, fake, store, tmp_path):
    import fastmcp.server.dependencies as deps
    from fastmcp import Client, FastMCP

    mcp = FastMCP(name="oauth")
    knowledge.register_tools(mcp, _settings(tmp_path), allow_write=True)
    with (
        patch.object(deps, "get_access_token", get_access_token),
        patch.object(knowledge, "_adapter", return_value=fake),
        patch.object(knowledge, "_store", return_value=store),
    ):
        async with Client(mcp) as c:
            out = await c.call_tool(tool, args)
    return out.data


@pytest.mark.asyncio
async def test_registered_delete_records_the_token_subject(tmp_path):
    store = deletions.KnowledgeDeletionStore(str(tmp_path / "m.db"))
    fake = FakePrismind({"get_knowledge": _found(), "delete_knowledge": DELETED})
    token = _access_token({"sub": "sub-777", "email": "fermi@example.com"})
    args = {k: v for k, v in _delete_args().items() if k != "actor"}

    out = await _call("knowledge_delete", args, lambda: token, fake, store, tmp_path)

    assert out["ok"] is True, out
    [row] = await _rows(store)
    assert (row["actor_sub"], row["actor_email"], row["actor_client_id"]) == (
        "sub-777",
        "fermi@example.com",
        "client-f",
    )


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "get_access_token",
    [
        pytest.param(lambda: None, id="no-token"),
        pytest.param(lambda: _access_token({"email": "x@example.com"}), id="no-sub"),
    ],
)
@pytest.mark.parametrize(
    "tool, args",
    [
        ("knowledge_add", {"content": "b", "category": VOXEL, "project": PROJECT}),
        (
            "knowledge_delete",
            {"knowledge_id": "knowledge:1", "category": VOXEL, "project": PROJECT, "reason": "r"},
        ),
    ],
)
async def test_registered_writers_refuse_without_a_verified_subject(
    tmp_path, get_access_token, tool, args
):
    store = deletions.KnowledgeDeletionStore(str(tmp_path / "m.db"))
    fake = FakePrismind()
    out = await _call(tool, args, get_access_token, fake, store, tmp_path)
    assert out["error_type"] == "ActorUnverified"
    assert fake.calls == []
    assert await _rows(store) == []


# --- adapter ---


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "raw, expected",
    [
        (
            json.dumps({"success": False, "error": "name 'user' is not defined"}),
            {"success": False, "error": "name 'user' is not defined"},
        ),
        ({"success": True, "found": False}, {"success": True, "found": False}),
    ],
)
async def test_call_knowledge_tool_returns_answers(raw, expected):
    adapter = PrismindAdapter(sse_url="http://prismind.invalid/sse")

    async def safe(name: str, arguments: dict[str, Any]):
        return True, raw

    with patch.object(adapter, "_call_tool_safe", safe):
        assert await adapter.call_knowledge_tool("delete_knowledge", {}) == expected


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "safe_result",
    [
        (False, "connection refused"),
        (True, "not json"),
        (True, json.dumps([1, 2])),
        (True, json.dumps({"message": "no success flag"})),
    ],
)
async def test_call_knowledge_tool_raises_when_there_is_no_answer(safe_result):
    adapter = PrismindAdapter(sse_url="http://prismind.invalid/sse")

    async def safe(name: str, arguments: dict[str, Any]):
        return safe_result

    with patch.object(adapter, "_call_tool_safe", safe):
        with pytest.raises(PrismindCallError):
            await adapter.call_knowledge_tool("get_knowledge", {})


# --- settings ---


def test_default_writable_categories_exclude_machine_records():
    from magickit.config import Settings

    allowed = Settings().knowledge_writable_categories
    assert VOXEL in allowed
    for machine in (
        "decision",
        "velocity",
        "milestone",
        "quality_gate",
        "task",
        "task_completion",
        "precedent",
        "session_insight",
    ):
        assert machine not in allowed


def test_yaml_empty_list_means_nothing_writable(tmp_path):
    from magickit.config import Settings

    path = tmp_path / "c.yaml"
    path.write_text("knowledge:\n  writable_categories: []\n", encoding="utf-8")
    assert Settings.from_yaml(path).knowledge_writable_categories == []
