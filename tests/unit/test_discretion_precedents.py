"""裁量の判例の表・検査・MCP tool・hash — B1 (B-1 / B-2 / B-3 / B-5).

thread: spirrow-magickit ``T-human-work-labels-and-discretion-precedents``。
正本: Bohr 設計 v1 (msg-2312) B-1/B-2/B-3/B-5、v2 (msg-2314) B-1/B-2 改・B-3 改・
B-5 改、B1 の指示 (msg-2425)。go は msg-2426。
"""

from __future__ import annotations

import asyncio
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock, patch

import pytest

from magickit.core import discretion_precedents as dp
from magickit.mcp.tools import chatroom as chatroom_tools
from magickit.web import escalation_labels as el
from magickit.web import precedents as pw
from tests.unit.test_escalation_labels import thread_result

BASIS_PROJECT = "spirrow-magickit"
BASIS_THREAD = "T-basis"
TAKAHITO = "それは聞かなくて\nよかった。テストを足すだけなら進めてよい。"
QUOTE = "聞かなくて よかった。"
ACTOR = el.oauth_actor({"sub": "sub-1", "email": "fermi@example.com"}, "client-f")


def _content(**over: Any) -> dict[str, Any]:
    kw: dict[str, Any] = dict(
        kind=dp.KIND_NO_ASK,
        narrows=dp.NARROWS_RULE_2,
        principle="テストのケースや回数を足すだけなら聞かない。",
        applies_when=["既存のテストにケースを足す"],
        does_not_apply_when=["人が裁定で決めた要件を外す"],
        projects=["spirrow-mindwire"],
    )
    kw.update(over)
    return kw


def _adapter(messages: list[dict[str, Any]] | None = None, *, down: bool = False):
    msgs = messages if messages is not None else [
        {"msg_id": "msg-b", "author": "human", "content": TAKAHITO}
    ]

    async def get_thread(*, project, thread_id, mode):
        if down:
            raise RuntimeError("conclair down")
        if thread_id != BASIS_THREAD:
            return thread_result([{"msg_id": "msg-x", "author": "Bohr", "content": "other"}])
        return thread_result(msgs)

    adapter = AsyncMock()
    adapter.get_thread = AsyncMock(side_effect=get_thread)
    adapter.close = AsyncMock()
    return adapter


async def _propose(adapter=None, actor=ACTOR, **over: Any) -> dict[str, Any]:
    kw: dict[str, Any] = dict(
        actor=actor,
        **_content(),
        basis_project=BASIS_PROJECT,
        basis_thread_id=BASIS_THREAD,
        basis_msg_id="msg-b",
        basis_quote=QUOTE,
        source_label_id=7,
    )
    kw.update(over)
    with patch.object(chatroom_tools, "_adapter", return_value=adapter or _adapter()):
        return await pw.propose(**kw)


@pytest.fixture
def store(monkeypatch, tmp_path):
    s = dp.DiscretionPrecedentStore(db_path=str(tmp_path / "precedents.db"))
    monkeypatch.setattr(pw, "_get_store", lambda: s)
    monkeypatch.setattr(pw, "_max_active", lambda: dp.DEFAULT_MAX_ACTIVE)
    return s


async def _approve(row: dict[str, Any], **over: Any) -> dict[str, Any]:
    kw: dict[str, Any] = dict(
        precedent_id=row["precedent_id"], expected_rev=row["rev"],
        to_status=dp.STATUS_ACTIVE, approver="takahito", approved_via="dashboard_tailnet",
    )
    kw.update(over)
    return await pw.transition(**kw)


async def _candidate(**over: Any) -> dict[str, Any]:
    out = await _propose(**over)
    assert out["ok"] is True, out
    return out["row"]


# ===========================================================================
# B-2 保存時の検査
# ===========================================================================


@pytest.mark.parametrize(
    ("over", "expected"),
    [
        ({"kind": "maybe"}, dp.ERR_KIND),
        ({"narrows": "rule_4"}, dp.ERR_NARROWS),  # no_ask は rule_2 / none だけ
        ({"narrows": "rule_1"}, dp.ERR_NARROWS),
        ({"narrows": "rule_3"}, dp.ERR_NARROWS),
        ({"narrows": "rule_6"}, dp.ERR_NARROWS),
        ({"kind": dp.KIND_NO_HUMAN_TASK, "narrows": "rule_2"}, dp.ERR_NARROWS),
        ({"kind": dp.KIND_NO_HUMAN_TASK, "narrows": "none"}, dp.ERR_NARROWS),
        ({"kind": dp.KIND_ASK, "narrows": "rule_2"}, dp.ERR_NARROWS),
        ({"principle": "  "}, dp.ERR_PRINCIPLE),
        ({"principle": "あ" * (dp.PRINCIPLE_MAX + 1)}, dp.ERR_PRINCIPLE),
        ({"applies_when": []}, dp.ERR_APPLIES_WHEN),
        ({"applies_when": ["ok", " "]}, dp.ERR_APPLIES_WHEN),
        ({"applies_when": "not a list"}, dp.ERR_APPLIES_WHEN),
        ({"does_not_apply_when": []}, dp.ERR_DOES_NOT_APPLY_WHEN),
        ({"does_not_apply_when": [""]}, dp.ERR_DOES_NOT_APPLY_WHEN),
        ({"projects": []}, dp.ERR_PROJECTS),
        ({"projects": None}, dp.ERR_PROJECTS),
        ({"projects": ["*"]}, dp.ERR_PROJECTS),
        ({"projects": ["spirrow-mindwire", "*"]}, dp.ERR_PROJECTS),
    ],
)
def test_validate_content_refusals(over, expected):
    content, error = dp.validate_content(**_content(**over))
    assert (content, error) == (None, expected)


@pytest.mark.parametrize(
    ("kind", "narrows"),
    [
        (dp.KIND_NO_ASK, "rule_2"),
        (dp.KIND_NO_ASK, "none"),
        (dp.KIND_NO_HUMAN_TASK, "rule_4"),
        (dp.KIND_ASK, "none"),
    ],
)
def test_validate_content_accepts_the_table(kind, narrows):
    content, error = dp.validate_content(**_content(kind=kind, narrows=narrows))
    assert error is None and content is not None


@pytest.mark.asyncio
async def test_propose_refusals_write_nothing(store):
    out = await _propose(projects=["*"])
    assert (out["ok"], out["error_type"]) == (False, dp.ERR_PROJECTS)
    out = await _propose(source_label_id=None)
    assert (out["ok"], out["error_type"]) == (False, pw.ERR_SOURCE)
    assert await store.list_rows(history=True) == []


# ===========================================================================
# B-3 改: 主体と根拠
# ===========================================================================


@pytest.mark.asyncio
async def test_propose_records_actor_basis_and_starts_as_candidate(store):
    row = await _candidate()
    assert (row["precedent_id"], row["rev"], row["version"], row["status"]) == (
        "PRC-0001", 1, 1, dp.STATUS_CANDIDATE,
    )
    assert (row["actor_via"], row["actor_sub"], row["actor_client_id"]) == (
        el.ACTOR_VIA_MCP_OAUTH, "sub-1", "client-f",
    )
    assert (row["drafted_by"], row["drafted_via"]) == ("fermi@example.com", el.ACTOR_VIA_MCP_OAUTH)
    assert (row["basis_project"], row["basis_thread_id"], row["basis_msg_id"]) == (
        BASIS_PROJECT, BASIS_THREAD, "msg-b",
    )
    assert row["basis_quote"] == QUOTE and row["basis_declared"] is True
    assert row["source_label_id"] == 7
    assert row["approved_by"] is None


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("over", "adapter_kw", "expected"),
    [
        ({"basis_msg_id": ""}, {}, el.ERR_BASIS_MISSING),  # 根拠が無い
        ({"basis_quote": ""}, {}, el.ERR_BASIS_MISSING),
        ({"basis_quote": "そんなことは言っていない"}, {}, el.ERR_BASIS_QUOTE_MISMATCH),
        ({"basis_thread_id": "T-other"}, {}, el.ERR_BASIS_REJECTED),  # thread が一致しない
        ({}, {"down": True}, el.ERR_BASIS_UNVERIFIABLE),  # Conclair が落ちている
    ],
)
async def test_propose_basis_refusals(store, over, adapter_kw, expected):
    out = await _propose(_adapter(**adapter_kw), **over)
    assert (out["ok"], out["error_type"]) == (False, expected)
    assert await store.list_rows(history=True) == []


@pytest.mark.asyncio
async def test_propose_without_actor_writes_nothing(store):
    out = await _propose(actor=None)
    assert (out["ok"], out["error_type"]) == (False, el.ERR_ACTOR_UNVERIFIED)
    assert await store.list_rows(history=True) == []


# ===========================================================================
# B-1 / B-3: candidate 以外は propose で直せない、版と rev
# ===========================================================================


@pytest.mark.asyncio
async def test_propose_revises_a_candidate_and_bumps_version_only_on_content(store):
    row = await _candidate()
    # projects だけを変える → rev だけ増える
    out = await _propose(precedent_id=row["precedent_id"], expected_rev=1,
                         projects=["spirrow-mindwire", "spirrow-magickit"])
    assert out["ok"], out
    r2 = out["row"]
    assert (r2["rev"], r2["version"], r2["content_hash"]) == (2, 1, row["content_hash"])
    assert r2["drafted_by"] == "fermi@example.com"  # 引き継ぐ
    # 本文を変える → version も増える
    out = await _propose(precedent_id=row["precedent_id"], expected_rev=2,
                         principle="直した原則。")
    r3 = out["row"]
    assert (r3["rev"], r3["version"], r3["status"]) == (3, 2, dp.STATUS_CANDIDATE)
    assert r3["content_hash"] != row["content_hash"]


@pytest.mark.asyncio
async def test_propose_cannot_touch_non_candidates(store):
    for to_status in (dp.STATUS_ACTIVE, dp.STATUS_REJECTED):
        row = await _candidate()
        moved = await _approve(row, to_status=to_status)
        assert moved["ok"], moved
        out = await _propose(precedent_id=row["precedent_id"], expected_rev=2)
        assert (out["ok"], out["error_type"]) == (False, dp.ERR_TRANSITION)
        current = await store.current(row["precedent_id"])
        assert (current["rev"], current["status"]) == (2, to_status)


@pytest.mark.asyncio
async def test_propose_unknown_id_and_stale_rev(store):
    out = await _propose(precedent_id="PRC-9999", expected_rev=1)
    assert out["error_type"] == dp.ERR_NOT_FOUND
    row = await _candidate()
    out = await _propose(precedent_id=row["precedent_id"], expected_rev=None)
    assert out["error_type"] == dp.ERR_REV_CONFLICT


@pytest.mark.asyncio
async def test_transitions(store):
    """許す遷移だけが通る (設計 v1 B-1)。終わりの状態からは移れない。"""
    row = await _candidate()
    active = (await _approve(row))["row"]
    assert (active["approved_by"], active["approved_via"]) == ("takahito", "dashboard_tailnet")
    assert active["approved_at"]
    # active → candidate / rejected は無い
    for bad in (dp.STATUS_CANDIDATE, dp.STATUS_REJECTED):
        out = await _approve(active, to_status=bad)
        assert out["error_type"] == dp.ERR_TRANSITION
    withdrawn = (await _approve(active, to_status=dp.STATUS_WITHDRAWN))["row"]
    for any_status in dp.STATUS_VALUES:
        out = await _approve(withdrawn, to_status=any_status)
        assert out["error_type"] == dp.ERR_TRANSITION
    # promoted と rejected も終わり
    other = await _candidate()
    promoted = (await _approve((await _approve(other))["row"], to_status=dp.STATUS_PROMOTED))["row"]
    assert (await _approve(promoted))["error_type"] == dp.ERR_TRANSITION
    rejected = (await _approve(await _candidate(), to_status=dp.STATUS_REJECTED))["row"]
    assert (await _approve(rejected))["error_type"] == dp.ERR_TRANSITION
    # 何も書かれていない: withdrawn は rev 3 のまま
    assert (await store.current(row["precedent_id"]))["rev"] == 3


@pytest.mark.asyncio
async def test_basis_survives_approval_and_withdrawal(store):
    """承認・修正して承認・撤回の行は根拠を渡さないが、今の行に確かめ済みの根拠が残る。"""
    basis = ("basis_project", "basis_thread_id", "basis_msg_id", "basis_quote", "basis_declared")
    expected = (BASIS_PROJECT, BASIS_THREAD, "msg-b", QUOTE, True)
    row = await _candidate()
    active = (await _approve(row))["row"]
    withdrawn = (await _approve(active, to_status=dp.STATUS_WITHDRAWN))["row"]
    for r in (active, withdrawn, await store.current(row["precedent_id"])):
        assert tuple(r[name] for name in basis) == expected
    # 修正して承認 (content あり) でも根拠は残る
    other = await _candidate()
    edited = dp.Content(**{**_content(), "principle": "直した原則"})
    approved = (await _approve(other, content=edited))["row"]
    assert approved["principle"] == "直した原則"
    assert tuple(approved[name] for name in basis) == expected


@pytest.mark.asyncio
async def test_stale_expected_rev_conflicts(store):
    """古い rev で承認すると 409 相当で、最新の行を出し直す (設計 v2 B-1/B-2 改)。"""
    row = await _candidate()
    edited = (await _propose(precedent_id=row["precedent_id"], expected_rev=1,
                             principle="新しい本文。"))["row"]
    out = await _approve(row)  # rev 1 のまま承認しようとする
    assert (out["ok"], out["error_type"]) == (False, dp.ERR_REV_CONFLICT)
    assert out["current"]["rev"] == edited["rev"]
    assert out["current"]["principle"] == "新しい本文。"


# ===========================================================================
# B-1/B-2 改: 上限
# ===========================================================================


async def _fill_active(store, n: int) -> None:
    for _ in range(n):
        assert (await _approve(await _candidate()))["ok"]


@pytest.mark.asyncio
async def test_limit_applies_only_to_increasing_transitions(store, monkeypatch):
    monkeypatch.setattr(pw, "_max_active", lambda: 3)
    await _fill_active(store, 3)
    extra = await _candidate()
    out = await _approve(extra)
    assert (out["ok"], out["error_type"]) == (False, dp.ERR_LIMIT)
    assert (await store.current(extra["precedent_id"]))["status"] == dp.STATUS_CANDIDATE
    # 上限ちょうどでも active → active の修正 (修正して承認) は通る
    first = (await store.list_rows())[0]
    content, _ = dp.validate_content(**_content(principle="狭めた原則。"))
    fixed = await _approve(first, content=content)
    assert fixed["ok"], fixed
    assert (fixed["row"]["status"], fixed["row"]["version"]) == (dp.STATUS_ACTIVE, 2)
    # 撤回して 1 つ空けば承認できる
    assert (await _approve(fixed["row"], to_status=dp.STATUS_WITHDRAWN))["ok"]
    extra = await store.current(extra["precedent_id"])
    assert (await _approve(extra))["ok"]


@pytest.mark.asyncio
async def test_limit_default_is_thirty(store):
    await _fill_active(store, dp.DEFAULT_MAX_ACTIVE - 1)
    last = await _candidate()
    assert (await _approve(last))["ok"]  # 30 件目は通る
    over = await _candidate()
    assert (await _approve(over))["error_type"] == dp.ERR_LIMIT


@pytest.mark.asyncio
async def test_concurrent_approvals_at_limit_minus_one(store, monkeypatch):
    """29 件のとき 2 つの承認を同時に出すと、片方だけが通る (設計 v2 B-1/B-2 改)。"""
    await _fill_active(store, dp.DEFAULT_MAX_ACTIVE - 1)
    a = await _candidate()
    b = await _candidate()
    outs = await asyncio.gather(_approve(a), _approve(b))
    assert sorted(o["ok"] for o in outs) == [False, True]
    assert [o["error_type"] for o in outs if not o["ok"]] == [dp.ERR_LIMIT]
    rows = await store.list_rows()
    assert sum(r["status"] == dp.STATUS_ACTIVE for r in rows) == dp.DEFAULT_MAX_ACTIVE


@pytest.mark.asyncio
async def test_concurrent_approve_and_edit_of_one_candidate(store):
    """同じ candidate への承認と修正が同時に来ても、古い本文は承認されない。"""
    row = await _candidate()
    outs = await asyncio.gather(
        _approve(row),
        _propose(precedent_id=row["precedent_id"], expected_rev=1, principle="直した。"),
    )
    assert sorted(o["ok"] for o in outs) == [False, True]
    assert [o["error_type"] for o in outs if not o["ok"]] == [dp.ERR_REV_CONFLICT]
    history = [r for r in await store.list_rows(history=True)
               if r["precedent_id"] == row["precedent_id"]]
    assert [r["rev"] for r in history] == [1, 2]


# ===========================================================================
# B-5: 読む tool と hash
# ===========================================================================


def _public(pid: str, **over: Any) -> dict[str, Any]:
    row = {"precedent_id": pid, "version": 1, **_content()}
    row.pop("projects")
    row.update(over)
    return row


def test_precedents_hash_shape_and_stability():
    rows = [_public("PRC-0002"), _public("PRC-0001", principle="別の原則。")]
    h = dp.precedents_hash("spirrow-mindwire", rows)
    assert dp.PRECEDENTS_HASH_RE.fullmatch(h)
    # 同じ集合なら並びが違っても同じ
    assert dp.precedents_hash("spirrow-mindwire", list(reversed(rows))) == h
    # NFC と前後の空白は正規化される
    decomposed = [_public("PRC-0002", principle="  " + "テストのケースや回数を足すだけなら聞かない。"
                                                   .replace("だ", "た\u3099") + " "),
                  rows[1]]
    assert dp.precedents_hash("spirrow-mindwire", decomposed) == h
    # project・版・条件の順序が違えば変わる
    assert dp.precedents_hash("spirrow-magickit", rows) != h
    assert dp.precedents_hash("spirrow-mindwire", [_public("PRC-0002", version=2), rows[1]]) != h
    swapped = [_public("PRC-0002", applies_when=["b", "a"]), rows[1]]
    assert dp.precedents_hash(
        "spirrow-mindwire", [_public("PRC-0002", applies_when=["a", "b"]), rows[1]]
    ) != dp.precedents_hash("spirrow-mindwire", swapped)
    # 0 件でも決まる
    assert dp.PRECEDENTS_HASH_RE.fullmatch(dp.precedents_hash("spirrow-mindwire", []))


@pytest.mark.asyncio
async def test_active_filters_by_project_and_hash_ignores_other_projects(store):
    row = await _candidate()
    active = (await _approve(row))["row"]
    await _candidate()  # candidate は出ない
    mw = await pw.active("spirrow-mindwire")
    assert mw["ok"] and [p["precedent_id"] for p in mw["precedents"]] == [row["precedent_id"]]
    assert (await pw.active("spirrow-magickit"))["precedents"] == []
    # ほかの project を足しても (rev だけ増える) mindwire の hash は変わらない
    content, _ = dp.validate_content(**_content(projects=["spirrow-mindwire", "spirrow-magickit"]))
    widened = (await _approve(active, content=content))["row"]
    assert (widened["rev"], widened["version"]) == (3, 1)
    assert (await pw.active("spirrow-mindwire"))["precedents_hash"] == mw["precedents_hash"]
    mk = await pw.active("spirrow-magickit")
    assert [p["precedent_id"] for p in mk["precedents"]] == [row["precedent_id"]]
    # 撤回すると集合が変わり hash も変わる
    await _approve(widened, to_status=dp.STATUS_WITHDRAWN)
    after = await pw.active("spirrow-mindwire")
    assert after["precedents"] == []
    assert after["precedents_hash"] != mw["precedents_hash"]
    assert after["precedents_hash"] == dp.precedents_hash("spirrow-mindwire", [])


@pytest.mark.asyncio
async def test_active_tool_returns_public_fields_only(store):
    await _approve(await _candidate())
    out = await pw.active("spirrow-mindwire")
    assert set(out) == {"ok", "project", "precedents", "precedents_hash", "invariant"}
    assert out["invariant"] == dp.INVARIANT
    [p] = out["precedents"]
    assert tuple(p) == dp.PUBLIC_FIELDS
    assert out["precedents_hash"] == dp.precedents_hash(
        "spirrow-mindwire", [await store.current(p["precedent_id"])]
    )


@pytest.mark.asyncio
async def test_active_refuses_empty_project_and_store_failure(store, monkeypatch):
    assert (await pw.active("  "))["error_type"] == pw.ERR_PROJECT

    class Broken:
        async def active_for_project(self, project):
            raise RuntimeError("disk")

    monkeypatch.setattr(pw, "_get_store", lambda: Broken())
    out = await pw.active("spirrow-mindwire")
    assert (out["ok"], out["error_type"]) == (False, pw.ERR_STORE)
    assert "precedents_hash" not in out


# ===========================================================================
# MCP の登録と主体
# ===========================================================================


def _tool_names(mcp) -> set[str]:
    return set(asyncio.run(mcp.get_tools()))


def test_propose_tool_absent_without_auth():
    from fastmcp import FastMCP

    from magickit.mcp.tools import precedents as tools

    loop = FastMCP(name="loop")
    tools.register_tools(loop, SimpleNamespace(), allow_write=False)
    assert _tool_names(loop) == {"precedents_active"}
    oauth = FastMCP(name="oauth")
    tools.register_tools(oauth, SimpleNamespace(), allow_write=True)
    assert _tool_names(oauth) == {"precedents_active", "precedent_propose"}


def test_no_approval_tool_on_any_instance(monkeypatch):
    """どちらの MCP にも、書く (loop) / 承認・撤回・昇格する tool が無い (裁定 2)。

    本番の ``create_mcp_server()`` を、ループ用 (認証無効) と OAuth 版の両方で
    組み立てて、名前に precedent を含む tool を数える。
    """
    import importlib
    import sys

    from magickit import config

    monkeypatch.setenv("MAGICKIT_AUTH_DISABLED", "1")  # import 時の組み立て用
    monkeypatch.delenv("GITHUB_MCP_PAT", raising=False)
    config.get_settings.cache_clear()
    sys.modules.pop("magickit.mcp_server", None)
    try:
        mcp_server = importlib.import_module("magickit.mcp_server")
        for disabled in (True, False):
            with patch.object(mcp_server, "auth_disabled", return_value=disabled), \
                    patch.object(mcp_server, "_build_auth_provider", return_value=None):
                names = {n for n in _tool_names(mcp_server.create_mcp_server())
                         if "precedent" in n}
            expected = {"precedents_active"} | (
                set() if disabled else {"precedent_propose", "precedent_search"}
            )
            assert names == expected, (disabled, names)
    finally:
        sys.modules.pop("magickit.mcp_server", None)
        config.get_settings.cache_clear()


def _access_token(claims: dict[str, Any]):
    from fastmcp.server.auth.auth import AccessToken

    return AccessToken(token="t", client_id="client-f", scopes=[], claims=claims)


async def _call_propose(get_access_token) -> dict[str, Any]:
    from fastmcp import Client, FastMCP

    import fastmcp.server.dependencies as deps
    from magickit.mcp.tools import precedents as tools

    mcp = FastMCP(name="oauth")
    tools.register_tools(mcp, SimpleNamespace(), allow_write=True)
    args = {
        **_content(),
        "basis_project": BASIS_PROJECT, "basis_thread_id": BASIS_THREAD,
        "basis_msg_id": "msg-b", "basis_quote": QUOTE, "source_label_id": 7,
    }
    with patch.object(deps, "get_access_token", get_access_token), \
            patch.object(chatroom_tools, "_adapter", return_value=_adapter()):
        async with Client(mcp) as c:
            out = await c.call_tool("precedent_propose", args)
    return out.data


@pytest.mark.asyncio
async def test_propose_tool_records_the_token_subject(store):
    out = await _call_propose(lambda: _access_token({"sub": "sub-9", "email": "f@example.com"}))
    assert out["ok"] is True, out
    [row] = await store.list_rows(history=True)
    assert (row["actor_via"], row["actor_sub"], row["actor_client_id"]) == (
        el.ACTOR_VIA_MCP_OAUTH, "sub-9", "client-f",
    )


def _raise_no_context():
    raise RuntimeError("no active HTTP request")


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "get_access_token",
    [
        pytest.param(lambda: _access_token({"email": "x@example.com"}), id="token-without-sub"),
        pytest.param(lambda: None, id="no-token"),
        pytest.param(_raise_no_context, id="token-context-unavailable"),
    ],
)
async def test_propose_tool_refuses_without_verified_subject(store, get_access_token):
    out = await _call_propose(get_access_token)
    assert (out["ok"], out["error_type"]) == (False, el.ERR_ACTOR_UNVERIFIED)
    assert await store.list_rows(history=True) == []
