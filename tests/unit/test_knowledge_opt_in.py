"""Opt-in knowledge categories (``knowledge.opt_in_categories``).

chatroom spirrow-magickit T-knowledge-category-voxel-mesh-inspection-opt-in
(design msg-2628 / msg-2630 / msg-2632 / msg-2634 / msg-2636, order changed
in msg-2639: this is part "B", built before Prismind's part "A").

What these tests pin is Magickit's side only: which arguments go to
Prismind and what is done with the rows that come back. That Prismind (and
its RAG server) really leave the excluded categories out *before* cutting
the result to ``limit`` is part A's to test, not this file's.
"""

from __future__ import annotations

import ast
import json
import time
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from magickit.adapters import prismind as prismind_module
from magickit.adapters.prismind import (
    OptInPlan,
    PrismindAdapter,
    opt_in_drop,
    split_opt_in,
)
from magickit.mcp.tools import knowledge

VOXEL = "voxel-mesh-inspection"
OPT_IN = frozenset({VOXEL})
SRC = Path(__file__).resolve().parents[2] / "src" / "magickit"


@pytest.fixture(autouse=True)
def _fixed_user(monkeypatch):
    monkeypatch.setattr(knowledge, "get_current_user", lambda: "tester")


@pytest.fixture(autouse=True)
def _empty_schema_cache(monkeypatch):
    monkeypatch.setattr(prismind_module, "_exclude_support_cache", {})


def _row(kid: str, category: str | None, **extra: Any) -> dict[str, Any]:
    row: dict[str, Any] = {"knowledge_id": kid, "content": kid, **extra}
    if category is not None:
        row["category"] = category
    return row


class ToolAdapter(PrismindAdapter):
    """PrismindAdapter with Prismind's ``search_knowledge`` replaced.

    ``server`` is called with the arguments Magickit sent and returns the
    rows Prismind would; ``supports`` answers the schema probe.
    """

    def __init__(self, server, *, supports: bool, opt_in=(VOXEL,)) -> None:
        super().__init__(sse_url="http://prismind.invalid/sse", opt_in_categories=opt_in)
        self.server = server
        self.supports = supports
        self.sent: list[dict[str, Any]] = []

    async def _supports_exclude_categories(self) -> bool:
        return self.supports

    async def _call_tool_safe(self, name: str, arguments: dict[str, Any]):
        assert name == "search_knowledge"
        self.sent.append(dict(arguments))
        # Prismind answers with JSON text, as call_tool hands it over.
        return True, json.dumps({"success": True, "knowledge": self.server(arguments)})


def contract_server(store: list[dict[str, Any]]):
    """A Prismind that keeps the ``exclude_categories`` contract (part A):
    excluded rows leave before the ranking is cut to ``limit``."""

    def serve(arguments: dict[str, Any]) -> list[dict[str, Any]]:
        excluded = set(arguments.get("exclude_categories") or [])
        rows = [r for r in store if r.get("category") not in excluded]
        if arguments.get("category"):
            rows = [r for r in rows if r.get("category") == arguments["category"]]
        return rows[: arguments["limit"]]

    return serve


def ignoring_server(store: list[dict[str, Any]]):
    """A Prismind that advertises ``exclude_categories`` and takes it, but
    returns the excluded rows anyway (a broken part A or RAG server)."""

    def serve(arguments: dict[str, Any]) -> list[dict[str, Any]]:
        return store[: arguments["limit"]]

    return serve


REFUSAL = "Unexpected keyword argument 'exclude_categories'"
ECHO = (
    "Backend timeout while executing search_knowledge("
    "arguments={'exclude_categories': ['voxel-mesh-inspection']})"
)
#: A Prismind that takes the argument but refuses the value sent (gate round
#: 3 #1 on PR #178): not a refusal of the argument itself.
INVALID_VALUE = "Invalid argument: exclude_categories must contain at most 10 categories"


class RolledBackAdapter(PrismindAdapter):
    """A Prismind whose schema said ``exclude_categories`` but whose calls
    carrying it now fail with ``error``.

    ``as_reply`` False: the call itself fails (``_call_tool_safe`` gives
    ``(False, error)``). True: the call goes through and Prismind answers
    ``{"success": false, "error": error}`` (gate objection round 2 #1).
    With the default ``error`` this is a Prismind rolled back at the same
    URL; with :data:`ECHO` it is an unrelated failure that echoes the name.
    """

    def __init__(
        self,
        store: list[dict[str, Any]],
        *,
        error: str = REFUSAL,
        as_reply: bool = False,
    ) -> None:
        super().__init__(sse_url="http://prismind.invalid/sse", opt_in_categories=[VOXEL])
        self.store = store
        self.error = error
        self.as_reply = as_reply
        self.sent: list[dict[str, Any]] = []

    async def get_tool_schemas(self):
        return [
            {
                "name": "search_knowledge",
                "inputSchema": {"properties": {"query": {}, "exclude_categories": {}}},
            }
        ]

    async def _call_tool_safe(self, name: str, arguments: dict[str, Any]):
        self.sent.append(dict(arguments))
        if "exclude_categories" in arguments:
            if self.as_reply:
                return True, json.dumps({"success": False, "error": self.error})
            return False, self.error
        return True, json.dumps(
            {"success": True, "knowledge": self.store[: arguments["limit"]]}
        )


def old_server(store: list[dict[str, Any]]):
    """A Prismind before part A: cuts to ``limit``, knows no exclusion."""

    def serve(arguments: dict[str, Any]) -> list[dict[str, Any]]:
        assert "exclude_categories" not in arguments
        return store[: arguments["limit"]]

    return serve


# --- the rule ---


@pytest.mark.parametrize(
    "row_category, requested, dropped",
    [
        (VOXEL, "", True),  # category left empty: opt-in rows go
        (VOXEL, VOXEL, False),  # named: they come back
        (VOXEL, "velocity", True),  # another category named: they go too
        ("decision", "", False),
        ("", "", False),  # no category: kept
    ],
)
def test_opt_in_drop(row_category, requested, dropped):
    assert opt_in_drop(row_category, requested, OPT_IN) is dropped


def test_split_keeps_rows_without_a_category_key():
    rows = [_row("a", VOXEL), _row("b", None), _row("c", ""), _row("d", "decision")]
    kept, dropped = split_opt_in(rows, "", OPT_IN)
    assert [r["knowledge_id"] for r in kept] == ["b", "c", "d"]
    assert dropped == 1


# --- the plan ---


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "opt_in, requested, supports, status, sent",
    [
        ((VOXEL,), "", True, "server", {"exclude_categories": [VOXEL]}),
        ((VOXEL,), "", False, "post_filter", {}),
        ((VOXEL,), "decision", True, "server", {"exclude_categories": [VOXEL]}),
        # the only opt-in category named: nothing left to exclude
        ((VOXEL,), VOXEL, True, "none_needed", {}),
        # opt-in turned off (YAML [])
        ((), "", True, "none_needed", {}),
        (("b-cat", VOXEL), VOXEL, True, "server", {"exclude_categories": ["b-cat"]}),
    ],
)
async def test_plan(opt_in, requested, supports, status, sent):
    adapter = ToolAdapter(lambda a: [], supports=supports, opt_in=opt_in)
    plan = await adapter.opt_in_plan(requested)
    assert plan.status == status
    assert plan.arguments() == sent


@pytest.mark.asyncio
async def test_plan_never_sends_an_empty_list():
    assert OptInPlan("server", (), OPT_IN).arguments() == {}
    for status in ("post_filter", "none_needed", "not_applied"):
        assert OptInPlan(status, (VOXEL,), OPT_IN).arguments() == {}


@pytest.mark.asyncio
async def test_include_opt_in_sends_nothing_and_returns_everything():
    store = [_row("v1", VOXEL), _row("d1", "decision")]
    adapter = ToolAdapter(old_server(store), supports=True)
    rows = await adapter.search_knowledge("q", include_opt_in=True)
    assert [r["knowledge_id"] for r in rows] == ["v1", "d1"]
    assert "exclude_categories" not in adapter.sent[0]


# --- adapter paths ---


@pytest.mark.asyncio
async def test_search_knowledge_server_path_keeps_normal_results_unchanged():
    """Acceptance, Magickit's half: put limit+10 opt-in rows above the
    normal rows; with a Prismind that keeps the contract, the normal search
    returns the same ids in the same order as before they were added."""
    normal = [_row(f"d{i}", "decision") for i in range(5)]
    before = await ToolAdapter(contract_server(normal), supports=True).search_knowledge(
        "q", limit=5
    )
    flooded = [_row(f"v{i}", VOXEL) for i in range(15)] + normal
    adapter = ToolAdapter(contract_server(flooded), supports=True)
    after = await adapter.search_knowledge("q", limit=5)
    assert [r["knowledge_id"] for r in after] == [r["knowledge_id"] for r in before]
    assert adapter.sent[0]["exclude_categories"] == [VOXEL]


@pytest.mark.asyncio
async def test_search_knowledge_post_filter_drops_what_came_back():
    store = [_row("v1", VOXEL), _row("d1", "decision"), _row("n1", None)]
    adapter = ToolAdapter(old_server(store), supports=False)
    rows = await adapter.search_knowledge("q", limit=3)
    assert [r["knowledge_id"] for r in rows] == ["d1", "n1"]


@pytest.mark.asyncio
async def test_search_knowledge_named_opt_in_category_comes_back():
    store = [_row("v1", VOXEL), _row("v2", VOXEL)]
    adapter = ToolAdapter(contract_server(store), supports=True)
    rows = await adapter.search_knowledge("q", category=VOXEL)
    assert [r["knowledge_id"] for r in rows] == ["v1", "v2"]
    assert "exclude_categories" not in adapter.sent[0]


@pytest.mark.asyncio
async def test_search_knowledge_server_path_still_drops_what_came_back():
    """Gate objection round 1 #5: Prismind advertises and takes
    exclude_categories but returns an excluded row anyway; the after-cut
    check still drops it."""
    store = [_row("v1", VOXEL), _row("d1", "decision"), _row("n1", None)]
    adapter = ToolAdapter(ignoring_server(store), supports=True)
    rows = await adapter.search_knowledge("q", limit=3)
    assert [r["knowledge_id"] for r in rows] == ["d1", "n1"]
    assert adapter.sent[0]["exclude_categories"] == [VOXEL]


@pytest.mark.parametrize(
    "error",
    [
        REFUSAL,
        "search_knowledge() got an unexpected keyword argument 'exclude_categories'",
        "Additional properties are not allowed ('exclude_categories' was unexpected)",
        "1 validation error for search_knowledgeArguments\nexclude_categories\n"
        "  Extra inputs are not permitted [type=extra_forbidden]",
        "exclude_categories: extra fields not permitted",
        "Unknown argument: exclude_categories",
    ],
)
def test_is_exclusion_rejection(error):
    assert prismind_module.is_exclusion_rejection(error)


@pytest.mark.parametrize(
    "error",
    [
        ECHO,
        INVALID_VALUE,
        "invalid parameter exclude_categories: expected a list",
        "connection refused",
        "Unexpected keyword argument 'limit'",
        "RAG error: collection missing (request had exclude_categories)",
    ],
)
def test_is_not_exclusion_rejection(error):
    assert not prismind_module.is_exclusion_rejection(error)


@pytest.mark.asyncio
@pytest.mark.parametrize("as_reply", [False, True], ids=["call_failed", "negative_reply"])
async def test_rolled_back_prismind_is_retried_without_exclusion(as_reply):
    """Gate objection round 1 #2 (and round 2 #1 for ``negative_reply``): a
    cached "yes" and a Prismind that now refuses the argument. The search is
    retried once without it, the rows are filtered after the cut, and the
    cached answer is gone."""
    store = [_row("v1", VOXEL), _row("d1", "decision")]
    adapter = RolledBackAdapter(store, as_reply=as_reply)
    rows = await adapter.search_knowledge("q", limit=2)
    assert [r["knowledge_id"] for r in rows] == ["d1"]
    assert ["exclude_categories" in a for a in adapter.sent] == [True, False]
    assert adapter.sse_url not in prismind_module._exclude_support_cache


@pytest.mark.asyncio
@pytest.mark.parametrize("as_reply", [False, True], ids=["call_failed", "negative_reply"])
@pytest.mark.parametrize("error", [ECHO, INVALID_VALUE], ids=["echo", "invalid_value"])
async def test_echoed_argument_in_other_failure_is_not_retried(as_reply, error):
    """Gate objection round 2 #2: a timeout whose text echoes the argument
    is not a refusal of it; round 3 #1: neither is a refusal of the value
    sent for a supported argument. No retry, and the cached "yes" stays."""
    adapter = RolledBackAdapter([_row("d1", "decision")], error=error, as_reply=as_reply)
    if as_reply:
        await adapter.search_knowledge("q", limit=1)
    else:
        with pytest.raises(RuntimeError):
            await adapter.search_knowledge("q", limit=1)
    assert len(adapter.sent) == 1
    assert prismind_module._exclude_support_cache[adapter.sse_url][0] is True


@pytest.mark.asyncio
async def test_other_failures_are_not_retried():
    class Down(ToolAdapter):
        async def _call_tool_safe(self, name, arguments):
            self.sent.append(dict(arguments))
            return False, "connection refused"

    adapter = Down(lambda a: [], supports=True)
    with pytest.raises(RuntimeError):
        await adapter.search_knowledge("q")
    assert len(adapter.sent) == 1


@pytest.mark.asyncio
async def test_search_and_get_context_go_through_the_same_rule():
    store = [_row("v1", VOXEL, content="voxel"), _row("d1", "decision", content="dec")]
    adapter = ToolAdapter(old_server(store), supports=False)
    docs = await adapter.search("q", n=2)
    assert [d.id for d in docs] == ["d1"]
    assert await adapter.get_context("q") == "dec"


# --- knowledge_search tool ---


def _settings(tmp_path, opt_in=(VOXEL,)) -> SimpleNamespace:
    return SimpleNamespace(
        knowledge_writable_categories=[VOXEL],
        knowledge_opt_in_categories=list(opt_in),
        prismind_url="http://prismind.invalid/sse",
        prismind_timeout=5.0,
        db_path=str(tmp_path / "magickit.db"),
    )


@pytest.mark.asyncio
async def test_tool_empty_category_leaves_opt_in_out(tmp_path):
    store = [_row("v1", VOXEL), _row("d1", "decision")]
    adapter = ToolAdapter(old_server(store), supports=False)
    out = await knowledge.search_impl(_settings(tmp_path), query="q", adapter=adapter)
    assert [r["knowledge_id"] for r in out["results"]] == ["d1"]
    assert out["dropped_opt_in"] == 1
    assert out["dropped_other_category"] == 0
    assert out["opt_in_exclusion"] == "post_filter"


@pytest.mark.asyncio
async def test_tool_server_path_reports_server_and_nothing_dropped(tmp_path):
    store = [_row("v1", VOXEL), _row("d1", "decision")]
    adapter = ToolAdapter(contract_server(store), supports=True)
    out = await knowledge.search_impl(_settings(tmp_path), query="q", adapter=adapter)
    assert [r["knowledge_id"] for r in out["results"]] == ["d1"]
    assert out["opt_in_exclusion"] == "server"
    assert out["dropped_opt_in"] == 0
    assert adapter.sent[0]["exclude_categories"] == [VOXEL]


@pytest.mark.asyncio
async def test_tool_server_path_still_drops_what_came_back(tmp_path):
    """Gate objection round 1 #5, through the MCP search implementation."""
    store = [_row("v1", VOXEL), _row("d1", "decision")]
    adapter = ToolAdapter(ignoring_server(store), supports=True)
    out = await knowledge.search_impl(_settings(tmp_path), query="q", adapter=adapter)
    assert [r["knowledge_id"] for r in out["results"]] == ["d1"]
    assert out["opt_in_exclusion"] == "server"
    assert out["dropped_opt_in"] == 1
    assert adapter.sent[0]["exclude_categories"] == [VOXEL]


@pytest.mark.asyncio
@pytest.mark.parametrize("as_reply", [False, True], ids=["call_failed", "negative_reply"])
async def test_tool_rolled_back_prismind_is_retried_without_exclusion(tmp_path, as_reply):
    store = [_row("v1", VOXEL), _row("d1", "decision")]
    adapter = RolledBackAdapter(store, as_reply=as_reply)
    out = await knowledge.search_impl(_settings(tmp_path), query="q", adapter=adapter)
    assert out["ok"] is True
    assert [r["knowledge_id"] for r in out["results"]] == ["d1"]
    assert out["opt_in_exclusion"] == "post_filter"
    assert out["dropped_opt_in"] == 1
    assert ["exclude_categories" in a for a in adapter.sent] == [True, False]
    assert adapter.sse_url not in prismind_module._exclude_support_cache


@pytest.mark.asyncio
@pytest.mark.parametrize("as_reply", [False, True], ids=["call_failed", "negative_reply"])
@pytest.mark.parametrize("error", [ECHO, INVALID_VALUE], ids=["echo", "invalid_value"])
async def test_tool_echoed_argument_in_other_failure_is_not_retried(tmp_path, as_reply, error):
    """Gate objection round 2 #2 and round 3 #1, through the MCP search
    implementation."""
    adapter = RolledBackAdapter([_row("d1", "decision")], error=error, as_reply=as_reply)
    out = await knowledge.search_impl(_settings(tmp_path), query="q", adapter=adapter)
    assert out["ok"] is False
    assert len(adapter.sent) == 1
    assert prismind_module._exclude_support_cache[adapter.sse_url][0] is True


@pytest.mark.asyncio
async def test_tool_named_opt_in_category_returns_it(tmp_path):
    store = [_row("v1", VOXEL), _row("d1", "decision")]
    adapter = ToolAdapter(old_server(store), supports=True)
    out = await knowledge.search_impl(
        _settings(tmp_path), query="q", category=VOXEL, adapter=adapter
    )
    assert [r["knowledge_id"] for r in out["results"]] == ["v1"]
    assert out["opt_in_exclusion"] == "none_needed"
    assert out["dropped_other_category"] == 1 and out["dropped_opt_in"] == 0
    assert "exclude_categories" not in adapter.sent[0]


@pytest.mark.asyncio
async def test_tool_with_opt_in_turned_off_sends_nothing(tmp_path):
    store = [_row("v1", VOXEL), _row("d1", "decision")]
    adapter = ToolAdapter(old_server(store), supports=True, opt_in=())
    out = await knowledge.search_impl(_settings(tmp_path, opt_in=()), query="q", adapter=adapter)
    assert [r["knowledge_id"] for r in out["results"]] == ["v1", "d1"]
    assert out["opt_in_exclusion"] == "none_needed"
    assert "exclude_categories" not in adapter.sent[0]


@pytest.mark.asyncio
async def test_tool_does_not_drop_fetched_rows_before_the_category_check(tmp_path):
    """Gate Obj-1-2 / Obj-2-5. Prismind before prismind#44 ignores the
    category when a project is set. If it hands back four rows for limit=2,
    the two velocity rows are kept: nothing is cut before the category
    check. This does NOT show that an old Prismind returns enough rows --
    a real one cuts to two first, and those may be the wrong two."""
    store = [
        _row("d1", "decision"),
        _row("c1", "catalog"),
        _row("v1", "velocity"),
        _row("v2", "velocity"),
    ]
    adapter = ToolAdapter(lambda a: list(store), supports=False)
    out = await knowledge.search_impl(
        _settings(tmp_path), query="q", category="velocity", limit=2, adapter=adapter
    )
    assert [r["knowledge_id"] for r in out["results"]] == ["v1", "v2"]
    assert out["dropped_other_category"] == 2


@pytest.mark.asyncio
async def test_tool_counts_each_row_once(tmp_path):
    store = [_row("x1", VOXEL), _row("d1", "decision"), _row("v1", "velocity")]
    adapter = ToolAdapter(lambda a: list(store), supports=False)
    out = await knowledge.search_impl(
        _settings(tmp_path), query="q", category="velocity", adapter=adapter
    )
    # the voxel row is in another category: counted there, not twice
    assert out["dropped_other_category"] == 2 and out["dropped_opt_in"] == 0


# --- schema probe ---


class ProbeAdapter(PrismindAdapter):
    def __init__(self, answers: list[Any]) -> None:
        super().__init__(sse_url="http://prismind.invalid/sse", opt_in_categories=[VOXEL])
        self.answers = answers
        self.probes = 0

    async def get_tool_schemas(self):
        self.probes += 1
        answer = self.answers.pop(0)
        if isinstance(answer, Exception):
            raise answer
        return answer


def _schema(*props: str) -> list[dict[str, Any]]:
    return [
        {"name": "add_knowledge", "inputSchema": {"properties": {"exclude_categories": {}}}},
        {"name": "search_knowledge", "inputSchema": {"properties": {p: {} for p in props}}},
    ]


@pytest.mark.asyncio
async def test_probe_yes_is_kept_for_a_while_then_asked_again(monkeypatch):
    adapter = ProbeAdapter([_schema("query", "exclude_categories")])
    assert await adapter._supports_exclude_categories() is True
    # a second adapter on the same url does not ask again within the TTL
    again = ProbeAdapter([_schema("query")])
    assert await again._supports_exclude_categories() is True
    assert again.probes == 0
    # after it, a rolled-back Prismind is noticed (gate objection round 1 #2)
    real = time.monotonic
    monkeypatch.setattr(
        prismind_module.time, "monotonic", lambda: real() + prismind_module._SCHEMA_TTL + 1
    )
    assert await again._supports_exclude_categories() is False
    assert again.probes == 1


@pytest.mark.asyncio
async def test_probe_no_is_kept_for_a_while_then_asked_again(monkeypatch):
    adapter = ProbeAdapter([_schema("query"), _schema("query", "exclude_categories")])
    assert await adapter._supports_exclude_categories() is False
    assert await adapter._supports_exclude_categories() is False
    assert adapter.probes == 1
    real = time.monotonic
    monkeypatch.setattr(
        prismind_module.time,
        "monotonic",
        lambda: real() + prismind_module._SCHEMA_TTL + 1,
    )
    assert await adapter._supports_exclude_categories() is True
    assert adapter.probes == 2


@pytest.mark.asyncio
async def test_probe_failure_is_a_no_that_is_not_kept():
    adapter = ProbeAdapter([RuntimeError("down"), _schema("exclude_categories")])
    assert await adapter._supports_exclude_categories() is False
    assert await adapter._supports_exclude_categories() is True


# --- who passes include_opt_in ---


def _include_opt_in(call: ast.Call) -> Any:
    for kw in call.keywords:
        if kw.arg == "include_opt_in":
            return kw.value.value if isinstance(kw.value, ast.Constant) else kw.value
    return None


def _bypassing_functions(path: Path) -> list[str]:
    """Innermost enclosing function of every search_knowledge call that
    passes include_opt_in (a literal True is asserted)."""
    tree = ast.parse(path.read_text(encoding="utf-8"))
    found: list[str] = []

    def walk(node: ast.AST, func: str) -> None:
        for child in ast.iter_child_nodes(node):
            inner = (
                child.name
                if isinstance(child, (ast.FunctionDef, ast.AsyncFunctionDef))
                else func
            )
            if (
                isinstance(child, ast.Call)
                and isinstance(child.func, ast.Attribute)
                and child.func.attr == "search_knowledge"
            ):
                value = _include_opt_in(child)
                if value is not None:
                    assert value is True, f"{path}:{child.lineno} include_opt_in={value!r}"
                    found.append(func)
            walk(child, inner)

    walk(tree, "<module>")
    return found


def test_only_the_count_copy_export_and_orphan_reads_include_opt_in():
    """msg-2628 §3b: exactly these five operations pass include_opt_in=True
    (a literal), once each; every other search_knowledge call in Magickit
    leaves it out. Named by function, so moving the bypass to another
    operation in the same file fails (gate advisory round 1 #6)."""
    expected = {
        ("mcp/tools/project.py", "get_project_status"),
        ("mcp/tools/project.py", "clone_project"),
        ("mcp/tools/project.py", "_export_project_impl"),
        ("mcp/tools/document_maintenance.py", "_smart_delete_document_impl"),
        ("mcp/tools/document_maintenance.py", "_detect_orphan_knowledge_impl"),
    }
    found: list[tuple[str, str]] = []
    for path in SRC.rglob("*.py"):
        rel = path.relative_to(SRC).as_posix()
        found.extend((rel, func) for func in _bypassing_functions(path))
    assert sorted(found) == sorted(expected)


def test_no_mcp_tool_takes_include_opt_in():
    """include_opt_in is an adapter argument only (gate Obj-1-6): no
    function under magickit/mcp -- where every MCP tool is defined -- has
    a parameter by that name."""
    for path in (SRC / "mcp").rglob("*.py"):
        tree = ast.parse(path.read_text(encoding="utf-8"))
        for node in ast.walk(tree):
            if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
                names = {a.arg for a in node.args.args + node.args.kwonlyargs}
                assert "include_opt_in" not in names, f"{path}:{node.lineno}"


@pytest.mark.asyncio
async def test_knowledge_search_schema_has_no_opt_in_switch(tmp_path):
    from fastmcp import Client, FastMCP

    mcp = FastMCP(name="t")
    knowledge.register_tools(mcp, _settings(tmp_path), allow_write=True)
    async with Client(mcp) as c:
        for tool in await c.list_tools():
            props = set((tool.inputSchema or {}).get("properties") or {})
            assert not props & {"include_opt_in", "exclude_categories"}, tool.name


# --- settings ---


def test_default_opt_in_is_voxel_mesh_inspection():
    from magickit.config import Settings

    assert Settings().knowledge_opt_in_categories == [VOXEL]


def test_yaml_empty_list_turns_opt_in_off(tmp_path):
    from magickit.config import Settings

    path = tmp_path / "c.yaml"
    path.write_text("knowledge:\n  opt_in_categories: []\n", encoding="utf-8")
    assert Settings.from_yaml(path).knowledge_opt_in_categories == []


@pytest.mark.parametrize(
    "yaml_value",
    [
        "voxel-mesh-inspection",  # a scalar: was split into characters
        "null",  # would silently fall back or turn it off
        "~",
        '[""]',  # blank entry
        '[" voxel-mesh-inspection"]',  # padded entry never matches
        "[1]",
        "{a: b}",
    ],
)
def test_yaml_opt_in_refuses_malformed_values(tmp_path, yaml_value):
    """Gate objection round 1 #1."""
    from magickit.config import Settings

    path = tmp_path / "c.yaml"
    path.write_text(f"knowledge:\n  opt_in_categories: {yaml_value}\n", encoding="utf-8")
    with pytest.raises(ValueError):
        Settings.from_yaml(path)


def test_yaml_opt_in_list_is_taken_as_given(tmp_path):
    from magickit.config import Settings

    path = tmp_path / "c.yaml"
    path.write_text(
        "knowledge:\n  opt_in_categories: [voxel-mesh-inspection, b-cat]\n",
        encoding="utf-8",
    )
    assert Settings.from_yaml(path).knowledge_opt_in_categories == [VOXEL, "b-cat"]


def test_adapter_refuses_a_bare_string():
    """Gate advisory round 1 #8: a str is iterable, but not a list of names."""
    with pytest.raises(TypeError):
        PrismindAdapter(sse_url="http://prismind.invalid/sse", opt_in_categories=VOXEL)


def test_adapter_reads_the_setting_once(monkeypatch):
    import magickit.config as config

    calls = []

    def fake_settings():
        calls.append(1)
        return SimpleNamespace(knowledge_opt_in_categories=["a", "b"])

    monkeypatch.setattr(config, "get_settings", fake_settings)
    adapter = PrismindAdapter(sse_url="http://prismind.invalid/sse")
    assert adapter.opt_in_categories == frozenset({"a", "b"})
    assert adapter.opt_in_categories == frozenset({"a", "b"})
    assert len(calls) == 1


def test_adapter_freezes_a_generator_once():
    adapter = PrismindAdapter(
        sse_url="http://prismind.invalid/sse", opt_in_categories=(c for c in ["a"])
    )
    assert adapter.opt_in_categories == frozenset({"a"})
    assert adapter.opt_in_categories == frozenset({"a"})
