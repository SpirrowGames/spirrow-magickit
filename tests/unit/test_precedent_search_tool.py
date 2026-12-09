"""MCP の ``precedent_search`` (判例による一次対応 単位 6a、設計 §F)。

- カードと同じ ``search_precedents`` を呼ぶ (スレッドなし・選択肢なし)。
- 当たりあり / 当たりなし (空配列) / 引用の不一致は返さない。
- Prismind・Lexora の失敗と時間切れは error envelope (``precedents`` キーなし) で、
  「当たりなし」と区別できる。
- 退役は返さない、raw と standing は status で区別、範囲を守る (スレッド限定は返さない)。
- 読み取り専用: 判例を作らず、状態を変えない。
- 両方のインスタンスに登録され、説明文に拘束力の規則が書いてある。
"""

from __future__ import annotations

import asyncio
import json
from typing import Any

import pytest
from fastmcp import Client, FastMCP

from magickit.adapters.prismind import PrismindAdapter
from magickit.config import Settings
from magickit.mcp.tools import precedents as tool_module
from magickit.web import precedent_search as ps
from tests.unit.conftest import REAL_SEARCH_PRECEDENTS

PROJECT = "spirrow-magickit"
QUESTION = "PR #12 を develop へ merge してよいか"


def settings(**kw: Any) -> Settings:
    base = {
        "precedent_match_candidates": 5,
        "precedent_search_timeout_seconds": 5.0,
        "precedent_match_timeout_seconds": 5.0,
    }
    base.update(kw)
    return Settings(**base)


async def add(store_factory, **kw: Any) -> dict[str, Any]:
    row = {
        "project": PROJECT,
        "thread_id": "T-old",
        "decide_msg_id": "msg-9",
        "question": "PR #3 を merge してよいか",
        "options": [{"id": "A", "label": "merge する"}],
        "chosen_option": "A",
        "freeform": "CI が緑なら develop への merge は進めてよい。",
        "status": "raw",
        "scope": "project",
    }
    row.update(kw)
    return await store_factory().append(row)


def entry(pid: int) -> dict[str, Any]:
    return {
        "tags": ["precedent", f"precedent:{pid}"],
        "project": PROJECT,
        "source": f"magickit:precedent:{pid}",
        "content": f"判例 P-{pid}",
    }


@pytest.fixture
def real_search(monkeypatch):
    """conftest が「当たりなし」に差し替えた検索を本物に戻す。"""
    monkeypatch.setattr(ps, "search_precedents", REAL_SEARCH_PRECEDENTS)


@pytest.fixture
def backends(monkeypatch):
    """Prismind と Lexora を差し替える。"""

    class Fake:
        entries: list[dict[str, Any]] = []
        prismind_error: BaseException | None = None
        prismind_delay = 0.0
        reply: Any = {"matches": []}
        lexora_error: BaseException | None = None
        lexora_delay = 0.0
        lexora_calls = 0

    fake = Fake()

    async def search(self, **kw):
        if fake.prismind_delay:
            await asyncio.sleep(fake.prismind_delay)
        if fake.prismind_error is not None:
            raise fake.prismind_error
        return list(fake.entries)

    async def chat(self, messages, max_tokens=1000, temperature=0.7, model="medium", **kw):
        fake.lexora_calls += 1
        if fake.lexora_delay:
            await asyncio.sleep(fake.lexora_delay)
        if fake.lexora_error is not None:
            raise fake.lexora_error
        return json.dumps(fake.reply)

    monkeypatch.setattr(PrismindAdapter, "search_knowledge_checked", search)
    monkeypatch.setattr(ps.LexoraAdapter, "chat", chat)
    return fake


def hit(pid: int, quote: str) -> dict[str, Any]:
    return {
        "precedent_id": pid,
        "applies": True,
        "option_id": "",
        "draft_freeform": "進めてよい。",
        "quote": quote,
    }


async def call(args: dict[str, Any], *, s: Settings | None = None) -> dict[str, Any]:
    mcp = FastMCP(name="t")
    tool_module.register_tools(mcp, s or settings())
    async with Client(mcp) as c:
        out = await c.call_tool("precedent_search", args, raise_on_error=False)
    return out.data if out.data is not None else json.loads(out.content[0].text)


# ===========================================================================
# 登録と説明文
# ===========================================================================


def test_registered_with_the_binding_rules_in_its_description():
    mcp = FastMCP(name="t")
    tool_module.register_tools(mcp, settings())
    tools = asyncio.run(mcp.get_tools())
    assert "precedent_search" in tools
    description = tools["precedent_search"].description
    assert "拘束力を持つのは standing だけ。" in description
    assert "第 1・3・6 条に触れる問いは判例があっても人に聞く" in description


def test_the_server_registers_it_on_both_instances():
    """認証の扱いは既存の読み取り系ツールと同じ (認証の有無で分けない)。"""
    source = open("src/magickit/mcp_server.py", encoding="utf-8").read()
    line = next(ln for ln in source.splitlines() if "precedents.register_tools(" in ln)
    assert line.strip() == "precedents.register_tools(mcp, settings)"


# ===========================================================================
# 当たりあり / 当たりなし / 引用の不一致
# ===========================================================================


@pytest.mark.asyncio
async def test_a_hit_returns_the_verified_precedent(
    isolated_precedent_store, real_search, backends
):
    row = await add(isolated_precedent_store, status="standing", principle="CI 緑なら進める")
    backends.entries = [entry(row["id"])]
    backends.reply = {"matches": [hit(row["id"], "CI 緑なら進める")]}

    out = await call({"project": PROJECT, "question": QUESTION})

    assert out == {
        "precedents": [
            {
                "id": row["id"],
                "label": f"P-{row['id']}",
                "status": "standing",
                "scope": "project",
                "principle": "CI 緑なら進める",
                "quote": "CI 緑なら進める",
                "project": PROJECT,
                "thread_id": "T-old",
                "decide_msg_id": "msg-9",
            }
        ],
        "searched": 1,
    }


@pytest.mark.asyncio
async def test_no_hits_is_an_empty_list(isolated_precedent_store, real_search, backends):
    backends.entries = []
    out = await call({"project": PROJECT, "question": QUESTION})
    assert out == {"precedents": [], "searched": 0}
    assert backends.lexora_calls == 0


@pytest.mark.asyncio
async def test_a_quote_mismatch_is_not_returned(isolated_precedent_store, real_search, backends):
    good = await add(isolated_precedent_store)
    bad = await add(isolated_precedent_store, freeform="今回は待つ。")
    backends.entries = [entry(good["id"]), entry(bad["id"])]
    backends.reply = {
        "matches": [
            hit(good["id"], "develop への merge は進めてよい"),
            hit(bad["id"], "develop への merge は進めてよい"),  # bad の裁定には無い文
        ]
    }
    out = await call({"project": PROJECT, "question": QUESTION})
    assert [p["id"] for p in out["precedents"]] == [good["id"]]


@pytest.mark.asyncio
async def test_retired_and_thread_scoped_are_never_returned_raw_and_standing_are(
    isolated_precedent_store, real_search, backends
):
    store = isolated_precedent_store
    raw = await add(store)
    standing = await add(store, status="standing", principle="進めてよい")
    retired = await add(store, status="retired")
    thread_only = await add(store, scope="thread")
    other_project = await add(store, project="spirrow-lexora")
    rows = [raw, standing, retired, thread_only, other_project]
    backends.entries = [entry(r["id"]) for r in rows]
    backends.reply = {"matches": [hit(r["id"], "進めてよい") for r in rows]}

    out = await call({"project": PROJECT, "question": QUESTION})

    assert [(p["id"], p["status"]) for p in out["precedents"]] == [
        (raw["id"], "raw"),
        (standing["id"], "standing"),
    ]


# ===========================================================================
# 失敗は「当たりなし」と区別できる
# ===========================================================================


@pytest.mark.asyncio
async def test_prismind_failure_is_an_error_not_an_empty_list(
    isolated_precedent_store, real_search, backends
):
    backends.prismind_error = RuntimeError("prismind down")
    out = await call({"project": PROJECT, "question": QUESTION})
    assert "precedents" not in out
    assert out["error_type"] == tool_module.ERR_UNAVAILABLE
    assert out["details"] == {"stage": ps.STAGE_PRISMIND, "timed_out": False}


@pytest.mark.asyncio
async def test_prismind_timeout_is_an_error(isolated_precedent_store, real_search, backends):
    backends.prismind_delay = 1.0
    out = await call(
        {"project": PROJECT, "question": QUESTION},
        s=settings(precedent_search_timeout_seconds=0.05),
    )
    assert "precedents" not in out
    assert out["details"] == {"stage": ps.STAGE_PRISMIND, "timed_out": True}


@pytest.mark.asyncio
async def test_lexora_failure_is_an_error(isolated_precedent_store, real_search, backends):
    row = await add(isolated_precedent_store)
    backends.entries = [entry(row["id"])]
    backends.lexora_error = RuntimeError("lexora 503")
    out = await call({"project": PROJECT, "question": QUESTION})
    assert "precedents" not in out
    assert out["error_type"] == tool_module.ERR_UNAVAILABLE
    assert out["details"] == {"stage": ps.STAGE_LEXORA, "timed_out": False}


@pytest.mark.asyncio
async def test_lexora_timeout_is_an_error(isolated_precedent_store, real_search, backends):
    row = await add(isolated_precedent_store)
    backends.entries = [entry(row["id"])]
    backends.lexora_delay = 1.0
    out = await call(
        {"project": PROJECT, "question": QUESTION},
        s=settings(precedent_match_timeout_seconds=0.05),
    )
    assert out["details"] == {"stage": ps.STAGE_LEXORA, "timed_out": True}


# ===========================================================================
# 読み取り専用・引数・共有の関数
# ===========================================================================


@pytest.mark.asyncio
async def test_it_writes_nothing(isolated_precedent_store, real_search, backends):
    row = await add(isolated_precedent_store)
    backends.entries = [entry(row["id"])]
    backends.reply = {"matches": [hit(row["id"], "develop への merge は進めてよい")]}
    before = await isolated_precedent_store().list_precedents()
    await call({"project": PROJECT, "question": QUESTION})
    assert await isolated_precedent_store().list_precedents() == before


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "args",
    [
        {"project": "", "question": QUESTION},
        {"project": PROJECT, "question": " "},
        {"project": PROJECT, "question": QUESTION, "limit": 0},
        {"project": PROJECT, "question": QUESTION, "limit": 11},
    ],
)
async def test_bad_arguments_are_refused(isolated_precedent_store, real_search, backends, args):
    out = await call(args)
    assert out["error_type"] == tool_module.ERR_INVALID_ARGUMENT and "precedents" not in out


@pytest.mark.asyncio
async def test_it_calls_the_cards_search_without_thread_or_options(isolate_decision_precedents):
    search = isolate_decision_precedents.search
    out = await call({"project": PROJECT, "question": QUESTION, "limit": 3})
    assert out == {"precedents": [], "searched": 0}
    [args] = search.await_args_list
    assert args.kwargs["project"] == PROJECT and args.kwargs["question"] == QUESTION
    assert args.kwargs["thread_id"] is None and args.kwargs["options"] is None
    assert args.kwargs["limit"] == 3
