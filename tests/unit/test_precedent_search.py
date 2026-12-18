"""判例の検索 — 6a (T-precedent-hints-on-decision-cards、Bohr msg-2884)。"""

from __future__ import annotations

import asyncio
import json
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

import pytest

from magickit.config import Settings
from magickit.web import decision_precedent_hints as ph
from magickit.web import precedent_search as ps

PROJECT = "spirrow-magickit"


def _prec(pid: str, kind: str = "no_ask", **over) -> dict:
    row = {
        "precedent_id": pid, "version": 1, "kind": kind, "narrows": None,
        "principle": f"{pid} の原則：細かい実装の選択は担当が決める",
        "applies_when": [f"{pid} 当たる条件"],
        "does_not_apply_when": [f"{pid} 除外条件"],
        "source_project": PROJECT, "source_thread_id": "T-x", "source_msg_id": "msg-1",
        "basis_project": PROJECT, "basis_thread_id": "T-b", "basis_msg_id": "msg-9",
        "basis_quote": "Takahito の言葉", "created_by": "someone@example",
        "status": "active", "projects": [PROJECT],
    }
    row.update(over)
    return row


class _Store:
    def __init__(self, rows=None, exc=None):
        self.rows, self.exc, self.asked = rows or [], exc, []

    async def active_for_project(self, project):
        self.asked.append(project)
        if self.exc is not None:
            raise self.exc
        return list(self.rows)


class _Lexora:
    """問いの文面に応じて返事を変える Lexora の差し替え。"""

    calls: list[dict] = []

    def __init__(self, *, answer=None, reply=None, exc=None, **kw):
        self.answer, self.reply, self.exc = answer, reply, exc

    async def chat(self, **kw):
        _Lexora.calls.append(kw)
        if self.exc is not None:
            raise self.exc
        if self.reply is not None:
            return self.reply
        return json.dumps(self.answer(kw["messages"][1]["content"]), ensure_ascii=False)

    async def close(self):
        pass


def _patch(monkeypatch, **behaviour):
    _Lexora.calls = []
    monkeypatch.setattr(ph, "LexoraAdapter", lambda **kw: _Lexora(**behaviour, **kw))


def _settings(enabled=True):
    return Settings(
        decision_precedent_hint_enabled=enabled, decision_precedent_hint_timeout_seconds=2.0
    )


def _el(pid, applies, quote=""):
    return {"precedent_id": pid, "version": 1, "applies": applies,
            "excluded_by": None, "quote": quote}


def _by_question(user_prompt: str) -> dict:
    """「本番 deploy」の問いには P-2、それ以外には P-1 が当たると答える。"""
    deploy = "本番 deploy" in user_prompt
    return {"results": [
        _el("P-1", not deploy, "" if deploy else "P-1 当たる条件"),
        _el("P-2", deploy, "P-2 当たる条件" if deploy else ""),
    ]}


async def _search(question, store, **kw):
    return await ps.search(PROJECT, question, settings=_settings(**kw), store=store)


@pytest.mark.asyncio
async def test_search_depends_on_the_question(monkeypatch):
    """同じ project・同じ候補でも、問いが違えば結果が違う (Obj-7-1)。"""
    store = _Store([_prec("P-1"), _prec("P-2")])
    _patch(monkeypatch, answer=_by_question)
    a = await _search("本番 deploy をしてよいか", store)
    b = await _search("テスト名を変えてよいか", store)
    assert a["ok"] and b["ok"]
    assert [x["precedent_id"] for x in a["matches"]] == ["P-2"]
    assert [x["precedent_id"] for x in b["matches"]] == ["P-1"]
    assert a["considered"] == b["considered"] == 2
    assert a["precedents_hash"] == b["precedents_hash"]


@pytest.mark.asyncio
async def test_search_prompt_carries_the_question_and_light_tier(monkeypatch):
    _patch(monkeypatch, answer=_by_question)
    await _search("テスト名を  変えてよいか", _Store([_prec("P-1")]))
    (call,) = _Lexora.calls
    assert call["model"] == ph.REQUESTED_TIER == "light"
    assert call["messages"][0]["content"] == ph.SYSTEM_PROMPT
    user = call["messages"][1]["content"]
    assert "Question:\nテスト名を  変えてよいか" in user
    assert "Options:\n\n" in user  # 選択肢は空で渡す


@pytest.mark.asyncio
async def test_search_returns_only_verified_matches(monkeypatch):
    """引用が本文に部分一致しない判例は捨てる。返す欄は公開の欄と検証済みの引用だけ。"""
    store = _Store([_prec("P-1"), _prec("P-2"), _prec("P-3")])
    _patch(monkeypatch, answer=lambda _u: {"results": [
        _el("P-1", True, "P-1  当たる条件"),          # 空白の違いは正規化で通る
        _el("P-2", True, "本文にない言葉"),           # 引用の検証で落ちる
        _el("P-3", True, "P-3 除外条件"),             # 除外条件だけに一致 → 落ちる
    ]})
    r = await _search("何か", store)
    assert r["ok"] and r["ask_broken"] is False
    (hit,) = r["matches"]
    assert hit == {
        "precedent_id": "P-1", "version": 1, "kind": "no_ask", "narrows": None,
        "principle": "P-1 の原則：細かい実装の選択は担当が決める",
        "applies_when": ["P-1 当たる条件"], "does_not_apply_when": ["P-1 除外条件"],
        "status": "active", "quote": "P-1 当たる条件",
        "source_msg": f"{PROJECT}/T-x#msg-1",
    }
    for leaked in ("basis_quote", "basis_msg_id", "created_by", "projects"):
        assert leaked not in hit


@pytest.mark.asyncio
async def test_search_reads_only_active_precedents_of_the_project(monkeypatch, tmp_path):
    """候補は store の ``active_for_project`` (カードと同じ選び方) だけ。"""
    store = _Store([_prec("P-1")])
    _patch(monkeypatch, answer=_by_question)
    await ps.search("  spirrow-magickit ", "q", settings=_settings(), store=store)
    assert store.asked == [PROJECT]
    # 本物の store でも、candidate / 他 project の判例は候補に入らない
    from magickit.core import discretion_precedents as dp

    real = dp.DiscretionPrecedentStore(db_path=str(tmp_path / "p.sqlite"))
    captured: list[list[dict]] = []
    orig = ph.infer

    async def spy(material, precedents, *, settings):
        captured.append(precedents)
        return await orig(material, precedents, settings=settings)

    monkeypatch.setattr(ph, "infer", spy)
    with patch.object(real, "list_rows", AsyncMock(return_value=[
        _prec("A-1"), _prec("C-1", status="candidate"),
        _prec("W-1", status="withdrawn"), _prec("O-1", projects=["other"]),
    ])):
        r = await ps.search(PROJECT, "q", settings=_settings(), store=real)
    assert r["ok"] and r["considered"] == 1
    assert [p["precedent_id"] for p in captured[0]] == ["A-1"]


@pytest.mark.asyncio
@pytest.mark.parametrize("behaviour", [
    {"reply": "not json"},
    {"reply": '{"results": [], "results": []}'},
    {"reply": '{"results": "x"}'},
    {"exc": TimeoutError()},
    {"exc": RuntimeError("lexora down")},
])
async def test_search_inference_failure_is_an_error(monkeypatch, behaviour):
    """Lexora の失敗・形の崩れは「該当なし」ではなくエラー (Obj-7-1、PR-2 Obj-1-1 と同じ区別)。"""
    _patch(monkeypatch, **behaviour)
    r = await _search("q", _Store([_prec("P-1")]))
    assert r["ok"] is False and r["error_type"] == ps.ERR_INFERENCE
    assert "matches" not in r


@pytest.mark.asyncio
async def test_search_malformed_detail_is_malformed_response(monkeypatch):
    from magickit.core import decision_precedent_hints as core

    _patch(monkeypatch, reply="{broken")
    r = await _search("q", _Store([_prec("P-1")]))
    assert r["detail"] == core.MALFORMED_RESPONSE


@pytest.mark.asyncio
async def test_search_store_failure_and_disabled_are_errors(monkeypatch):
    _patch(monkeypatch, answer=_by_question)
    r = await _search("q", _Store(exc=RuntimeError("db locked")))
    assert r["ok"] is False and r["error_type"] == ps.ERR_STORE
    r = await _search("q", _Store([_prec("P-1")]), enabled=False)
    assert r["ok"] is False and r["error_type"] == ps.ERR_DISABLED
    assert _Lexora.calls == []


@pytest.mark.asyncio
async def test_search_no_active_precedents_is_empty_without_lexora(monkeypatch):
    _patch(monkeypatch, answer=_by_question)
    r = await _search("q", _Store([]))
    assert r["ok"] is True and r["matches"] == [] and r["considered"] == 0
    assert _Lexora.calls == []


@pytest.mark.asyncio
async def test_search_no_match_is_ok_and_empty(monkeypatch):
    _patch(monkeypatch, answer=lambda _u: {"results": [_el("P-1", False)]})
    r = await _search("q", _Store([_prec("P-1")]))
    assert r["ok"] is True and r["matches"] == [] and r["ask_broken"] is False


@pytest.mark.asyncio
async def test_search_ask_broken_is_reported(monkeypatch):
    """An applicable ``ask`` whose quote fails is not "no precedent applies":
    ``matches`` is empty but ``ask_broken`` stays true (round-1 Obj-1-1)."""
    _patch(monkeypatch, answer=lambda _u: {"results": [_el("P-1", True, "本文にない")]})
    r = await _search("q", _Store([_prec("P-1", kind="ask")]))
    assert r["ok"] is True and r["matches"] == [] and r["ask_broken"] is True


@pytest.mark.asyncio
@pytest.mark.parametrize("project,question,err", [
    ("", "q", ps.ERR_PROJECT), ("  ", "q", ps.ERR_PROJECT), (None, "q", ps.ERR_PROJECT),
    (PROJECT, "", ps.ERR_QUESTION), (PROJECT, "   ", ps.ERR_QUESTION),
    (PROJECT, None, ps.ERR_QUESTION), (PROJECT, "x" * (ps.MAX_QUESTION_CHARS + 1), ps.ERR_QUESTION),
])
async def test_search_rejects_bad_input(monkeypatch, project, question, err):
    _patch(monkeypatch, answer=_by_question)
    r = await ps.search(project, question, settings=_settings(), store=_Store([_prec("P-1")]))
    assert r["ok"] is False and r["error_type"] == err
    assert _Lexora.calls == []


@pytest.mark.asyncio
async def test_search_writes_nothing(monkeypatch):
    """ヒントの表・使用の記録・送信権・表示の記録のどれにも書かない。"""
    from magickit.core import decision_precedent_hints as core
    from magickit.core import precedent_usages

    def boom(*_a, **_k):
        raise AssertionError("search must not write")

    # The mutation methods by name (round-1 advisory 3): reads such as ``get`` /
    # ``list_rows`` and value objects stay usable, so a future read path does not
    # trip this guard.
    writes = {
        core.DecisionPrecedentHintStore: ("put",),
        core.DecisionProposalClaimStore: (
            "claim", "_update", "release", "set_subject", "mark_unknown", "mark_sent",
        ),
        core.DecisionPrecedentShownStore: ("record",),
        precedent_usages.PrecedentUsageStore: ("record",),
    }
    for cls, names in writes.items():
        for name in names:
            assert callable(getattr(cls, name)), (cls, name)
            monkeypatch.setattr(cls, name, boom)
    monkeypatch.setattr(ph, "_compute_and_store", boom)
    _patch(monkeypatch, answer=_by_question)
    r = await _search("テスト名を変えてよいか", _Store([_prec("P-1"), _prec("P-2")]))
    assert r["ok"] and [x["precedent_id"] for x in r["matches"]] == ["P-1"]


def _tool_names(mcp) -> set[str]:
    return set(asyncio.run(mcp.get_tools()))


def test_search_tool_only_on_oauth_instance():
    """ループのインスタンス (認証無し) には登録しない (Obj-7-2)。"""
    from fastmcp import FastMCP

    from magickit.mcp.tools import precedents as tools

    loop = FastMCP(name="loop")
    tools.register_tools(loop, SimpleNamespace(), allow_write=False, allow_search=False)
    assert "precedent_search" not in _tool_names(loop)
    oauth = FastMCP(name="oauth")
    tools.register_tools(oauth, SimpleNamespace(), allow_write=True, allow_search=True)
    assert "precedent_search" in _tool_names(oauth)
