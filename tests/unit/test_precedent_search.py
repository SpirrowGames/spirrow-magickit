"""類似の判例を探し、引用を検証する (判例による一次対応 単位 2 §B / 単位 6a §F)。

カードの背景タスクと MCP の ``precedent_search`` が共有する
:func:`magickit.web.precedent_search.search_precedents` を、Prismind と Lexora を
差し替えて試す。

- 当たりあり / 当たりなし / 引用が裁定の文面に一致しないものは捨てる。
- 退役は返さない (Lexora にも渡さない)。raw と standing は両方返し status で区別。
- 範囲: project は同じ project だけ、thread は同じスレッドだけ、global はどこにでも。
- Prismind / Lexora の失敗・時間切れは ``unavailable`` (「当たりなし」と言わない)。
"""

from __future__ import annotations

import asyncio
import json
from typing import Any

import pytest

from magickit.adapters.prismind import PrismindAdapter
from magickit.config import Settings
from magickit.web import precedent_search as ps
from tests.unit.conftest import REAL_SEARCH_PRECEDENTS

PROJECT = "spirrow-magickit"
THREAD = "T-now"
OPTIONS = [
    {"id": "A", "label": "merge する", "gain": "早い", "loss": "なし"},
    {"id": "B", "label": "待つ", "gain": "安全", "loss": "遅い"},
]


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
        "options": OPTIONS,
        "chosen_option": "A",
        "freeform": "CI が緑なら merge してよい。",
        "status": "raw",
        "scope": "project",
    }
    row.update(kw)
    return await store_factory().append(row)


def entry(pid: int, project: str = PROJECT) -> dict[str, Any]:
    return {
        "knowledge_id": f"k{pid}",
        "content": f"判例 P-{pid}",
        "category": "precedent",
        "project": project,
        "tags": ["precedent", f"precedent:{pid}", "status:raw"],
        "source": f"magickit:precedent:{pid}",
        "relevance_score": 0.9,
    }


@pytest.fixture
def prismind(monkeypatch):
    """Prismind の検索を差し替える。``.entries`` を返し、``.calls`` に引数を残す。"""

    class Fake:
        entries: list[dict[str, Any]] = []
        error: BaseException | None = None
        delay: float = 0.0
        calls: list[dict[str, Any]] = []

    fake = Fake()
    fake.calls = []

    async def search(self, **kw):
        fake.calls.append(kw)
        if fake.delay:
            await asyncio.sleep(fake.delay)
        if fake.error is not None:
            raise fake.error
        return list(fake.entries)

    monkeypatch.setattr(PrismindAdapter, "search_knowledge_checked", search)
    return fake


@pytest.fixture
def lexora(monkeypatch):
    """Lexora の chat を差し替える。``.reply`` (dict か文字列) を返し、``.calls`` に残す。"""

    class Fake:
        reply: Any = {"matches": []}
        error: BaseException | None = None
        delay: float = 0.0
        calls: list[dict[str, Any]] = []

    fake = Fake()
    fake.calls = []

    async def chat(self, messages, max_tokens=1000, temperature=0.7, model="medium", **kw):
        fake.calls.append({"messages": messages, "model": model, **kw})
        if fake.delay:
            await asyncio.sleep(fake.delay)
        if fake.error is not None:
            raise fake.error
        return fake.reply if isinstance(fake.reply, str) else json.dumps(fake.reply)

    monkeypatch.setattr(ps.LexoraAdapter, "chat", chat)
    return fake


def hit(pid: int, quote: str, *, option: str = "A", applies: bool = True) -> dict[str, Any]:
    return {
        "precedent_id": pid,
        "applies": applies,
        "option_id": option,
        "draft_freeform": "前例どおり merge してよい。",
        "quote": quote,
    }


async def search(**kw: Any) -> ps.PrecedentSearchResult:
    args = {"project": PROJECT, "question": "PR #12 を merge してよいか", "settings": settings()}
    args.update(kw)
    return await REAL_SEARCH_PRECEDENTS(**args)


# ===========================================================================
# 当たりあり / 当たりなし / 引用の検証
# ===========================================================================


@pytest.mark.asyncio
async def test_a_hit_returns_the_precedent_with_its_verified_quote(
    isolated_precedent_store, prismind, lexora
):
    row = await add(isolated_precedent_store, status="standing", principle="CI 緑なら進める")
    prismind.entries = [entry(row["id"])]
    lexora.reply = {"matches": [hit(row["id"], "CI が緑なら merge してよい")]}

    result = await search(options=OPTIONS, thread_id=THREAD)

    assert result.outcome == ps.OUTCOME_HITS
    [match] = result.matches
    assert match.option_id == "A"
    assert match.draft_freeform == "前例どおり merge してよい。"
    assert match.summary() == {
        "id": row["id"],
        "label": f"P-{row['id']}",
        "status": "standing",
        "scope": "project",
        "principle": "CI 緑なら進める",
        "quote": "CI が緑なら merge してよい",
        "project": PROJECT,
        "thread_id": "T-old",
        "decide_msg_id": "msg-9",
    }
    # Prismind は precedent カテゴリを問いで、この project で引く。
    [call] = prismind.calls
    assert call["category"] == "precedent" and call["project"] == PROJECT
    assert call["query"] == "PR #12 を merge してよいか"
    # Lexora には設定の tier と、判例 id・選択肢 id で縛った schema。
    [chat] = lexora.calls
    assert chat["model"] == "medium"
    schema = chat["response_format"]["json_schema"]["schema"]
    item = schema["properties"]["matches"]["items"]["properties"]
    assert item["precedent_id"]["enum"] == [row["id"]]
    assert item["option_id"]["enum"] == ["A", "B", ""]


@pytest.mark.asyncio
async def test_no_candidates_is_no_hits_without_asking_lexora(
    isolated_precedent_store, prismind, lexora
):
    prismind.entries = []
    result = await search()
    assert result.outcome == ps.OUTCOME_NO_HITS and result.matches == ()
    assert lexora.calls == []


@pytest.mark.asyncio
async def test_a_precedent_that_does_not_apply_is_no_hits(
    isolated_precedent_store, prismind, lexora
):
    row = await add(isolated_precedent_store)
    prismind.entries = [entry(row["id"])]
    lexora.reply = {"matches": [hit(row["id"], "CI が緑なら", applies=False)]}
    result = await search()
    assert result.outcome == ps.OUTCOME_NO_HITS and result.candidates == 1


@pytest.mark.asyncio
async def test_a_quote_not_in_the_ruling_is_dropped(isolated_precedent_store, prismind, lexora):
    good = await add(isolated_precedent_store)
    bad = await add(isolated_precedent_store, freeform="待つ。", chosen_option="B")
    prismind.entries = [entry(good["id"]), entry(bad["id"])]
    lexora.reply = {
        "matches": [
            hit(good["id"], "CI が緑なら  merge\nしてよい"),  # 空白の違いは正規化で一致
            # 当時の問いの文面は裁定ではない ∴ 引用として認めない。
            hit(bad["id"], "PR #3 を merge してよいか"),
        ]
    }
    result = await search()
    assert [m.precedent["id"] for m in result.matches] == [good["id"]]
    assert result.rejected == 1


@pytest.mark.asyncio
async def test_only_mismatched_quotes_is_no_hits(isolated_precedent_store, prismind, lexora):
    row = await add(isolated_precedent_store)
    prismind.entries = [entry(row["id"])]
    lexora.reply = {"matches": [hit(row["id"], "そのような文はない")]}
    result = await search()
    assert result.outcome == ps.OUTCOME_NO_HITS and result.rejected == 1


@pytest.mark.parametrize(
    "quote,expected",
    [
        ("A: merge する", True),  # 選んだ選択肢
        ("緑なら merge", True),  # 人の自由記述の一部
        ("CI 緑なら進める", True),  # 原則
        ("PR #3 を merge", False),  # 当時の問い
        ("", False),
        ("あ" * 201, False),  # ラベルの basis_quote と同じ上限
    ],
)
def test_quote_is_checked_against_the_ruling_only(quote, expected):
    row = {
        "question": "PR #3 を merge してよいか",
        "options": OPTIONS,
        "chosen_option": "A",
        "freeform": "CI が緑なら merge してよい。" + "あ" * 300,
        "principle": "CI 緑なら進める",
    }
    assert ps.quote_verified(quote, row) is expected


@pytest.mark.asyncio
async def test_unknown_ids_and_options_from_lexora_are_not_trusted(
    isolated_precedent_store, prismind, lexora
):
    row = await add(isolated_precedent_store)
    prismind.entries = [entry(row["id"])]
    lexora.reply = {
        "matches": [
            hit(999, "CI が緑なら"),  # 渡していない判例
            hit(row["id"], "CI が緑なら", option="Z"),  # 知らない選択肢 → 選択肢なし
        ]
    }
    result = await search(options=OPTIONS)
    [match] = result.matches
    assert match.precedent["id"] == row["id"] and match.option_id is None


# ===========================================================================
# 状態と範囲
# ===========================================================================


@pytest.mark.asyncio
async def test_retired_is_never_returned_raw_and_standing_are(
    isolated_precedent_store, prismind, lexora
):
    raw = await add(isolated_precedent_store)
    standing = await add(isolated_precedent_store, status="standing", principle="CI 緑なら進める")
    retired = await add(isolated_precedent_store, status="retired")
    prismind.entries = [entry(retired["id"]), entry(raw["id"]), entry(standing["id"])]
    lexora.reply = {"matches": [hit(r["id"], "CI が緑なら") for r in (raw, standing, retired)]}
    result = await search()
    assert [(m.precedent["id"], m.precedent["status"]) for m in result.matches] == [
        (raw["id"], "raw"),
        (standing["id"], "standing"),
    ]
    # 退役は Lexora にも渡さない。
    assert retired["id"] not in result.candidate_ids


@pytest.mark.asyncio
async def test_scope_is_kept(isolated_precedent_store, prismind, lexora):
    store = isolated_precedent_store
    mine = await add(store)
    other_project = await add(store, project="spirrow-lexora")
    other_global = await add(store, project="spirrow-lexora", scope="global")
    this_thread = await add(store, scope="thread", thread_id=THREAD)
    other_thread = await add(store, scope="thread", thread_id="T-elsewhere")
    ids = [r["id"] for r in (mine, other_project, other_global, this_thread, other_thread)]
    prismind.entries = [entry(i) for i in ids]
    lexora.reply = {"matches": [hit(i, "CI が緑なら") for i in ids]}

    with_thread = await search(thread_id=THREAD)
    assert sorted(with_thread.candidate_ids) == sorted(
        [mine["id"], other_global["id"], this_thread["id"]]
    )
    # スレッドを渡さない呼び手 (MCP) にはスレッド限定の判例を返さない。
    without_thread = await search(thread_id=None)
    assert sorted(without_thread.candidate_ids) == sorted([mine["id"], other_global["id"]])


@pytest.mark.asyncio
async def test_same_project_comes_first_and_limit_applies(
    isolated_precedent_store, prismind, lexora
):
    store = isolated_precedent_store
    global_first = await add(store, project="spirrow-lexora", scope="global")
    mine = [await add(store) for _ in range(3)]
    prismind.entries = [entry(global_first["id"], ""), *[entry(r["id"]) for r in mine]]
    result = await search(limit=2)
    assert list(result.candidate_ids) == [mine[0]["id"], mine[1]["id"]]
    # 範囲外を落としても足りるように、Prismind には多めに聞く。
    assert prismind.calls[0]["limit"] == 2 * 3


# ===========================================================================
# 失敗は「当たりなし」と区別する
# ===========================================================================


@pytest.mark.asyncio
async def test_prismind_failure_is_unavailable_not_no_hits(
    isolated_precedent_store, prismind, lexora
):
    prismind.error = RuntimeError("prismind down")
    result = await search()
    assert result.outcome == ps.OUTCOME_UNAVAILABLE
    assert result.stage == ps.STAGE_PRISMIND and "prismind down" in (result.error or "")
    assert result.timed_out is False and lexora.calls == []


@pytest.mark.asyncio
async def test_prismind_timeout_is_unavailable(isolated_precedent_store, prismind, lexora):
    prismind.delay = 1.0
    result = await search(settings=settings(precedent_search_timeout_seconds=0.05))
    assert (result.outcome, result.stage, result.timed_out) == (
        ps.OUTCOME_UNAVAILABLE,
        ps.STAGE_PRISMIND,
        True,
    )


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "reply,error",
    [
        (None, RuntimeError("lexora 503")),
        ("申し訳ありません", None),  # JSON でない
        ({"something": []}, None),  # 形が違う
    ],
)
async def test_lexora_failure_is_unavailable(
    isolated_precedent_store, prismind, lexora, reply, error
):
    row = await add(isolated_precedent_store)
    prismind.entries = [entry(row["id"])]
    lexora.reply = reply
    lexora.error = error
    result = await search()
    assert result.outcome == ps.OUTCOME_UNAVAILABLE and result.stage == ps.STAGE_LEXORA
    assert result.candidates == 1 and result.matches == ()


@pytest.mark.asyncio
async def test_lexora_timeout_is_unavailable(isolated_precedent_store, prismind, lexora):
    row = await add(isolated_precedent_store)
    prismind.entries = [entry(row["id"])]
    lexora.delay = 1.0
    result = await search(settings=settings(precedent_match_timeout_seconds=0.05))
    assert (result.outcome, result.stage, result.timed_out) == (
        ps.OUTCOME_UNAVAILABLE,
        ps.STAGE_LEXORA,
        True,
    )


@pytest.mark.asyncio
async def test_store_failure_is_unavailable(
    isolated_precedent_store, prismind, lexora, monkeypatch
):
    prismind.entries = [entry(1)]

    class Broken:
        async def get(self, _pid):
            raise RuntimeError("database is locked")

    monkeypatch.setattr(ps.precedents_module, "_get_precedent_store", lambda: Broken())
    result = await search()
    assert result.outcome == ps.OUTCOME_UNAVAILABLE and result.stage == ps.STAGE_STORE


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "answer",
    [
        json.dumps(
            {"success": False, "total_count": 0, "knowledge": [], "message": "無効なカテゴリ"}
        ),
        {"error_type": "McpToolError", "error": "boom", "details": {}},
        "not json",
        json.dumps({"success": True}),
    ],
)
async def test_checked_prismind_search_raises_instead_of_answering_empty(monkeypatch, answer):
    """既存の ``search_knowledge`` は失敗を ``[]`` にしてしまう。照合はこちらを使う。"""

    async def call_tool(self, name, arguments):
        return answer

    monkeypatch.setattr(PrismindAdapter, "call_tool", call_tool)
    adapter = PrismindAdapter(sse_url="http://127.0.0.1:1/sse")
    with pytest.raises(RuntimeError):
        await adapter.search_knowledge_checked(query="q", category="precedent")


@pytest.mark.asyncio
async def test_checked_prismind_search_returns_the_entries(monkeypatch):
    async def call_tool(self, name, arguments):
        assert name == "search_knowledge"
        assert arguments == {
            "query": "q",
            "limit": 15,
            "category": "precedent",
            "project": PROJECT,
            "user": "u",
        }
        return json.dumps({"success": True, "total_count": 1, "knowledge": [entry(4)]})

    monkeypatch.setattr(PrismindAdapter, "call_tool", call_tool)
    adapter = PrismindAdapter(sse_url="http://127.0.0.1:1/sse")
    got = await adapter.search_knowledge_checked(
        query="q", category="precedent", project=PROJECT, limit=15, user="u"
    )
    assert [ps.precedent_id_of(e) for e in got] == [4]


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "kw",
    [
        {"project": ""},
        {"question": "  "},
        {"limit": 0},
        {"limit": ps.LIMIT_MAX + 1},
        {"limit": True},
    ],
)
async def test_bad_arguments_raise(isolated_precedent_store, prismind, lexora, kw):
    with pytest.raises(ValueError):
        await search(**kw)


def test_precedent_id_from_tag_or_source():
    assert ps.precedent_id_of({"tags": ["precedent", "precedent:12"]}) == 12
    assert ps.precedent_id_of({"tags": [], "source": "magickit:precedent:5"}) == 5
    assert ps.precedent_id_of({"tags": ["precedent"], "source": "other"}) is None
