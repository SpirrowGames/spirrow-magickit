"""判例 (判例による一次対応 単位 1 = A).

設計: 「判例による一次対応 設計」(2026-12-09) §3 A。

- store: 追記、standing の拒否 (第 1・3・6 条 / 原則なし)、絞り込み。
- 判断ページの送信: 成功の後に 1 行、送信時点の材料・答え・経路・ラベルを写す。
- 常設の検査は送信の前 (400、裁定は送らない)。記録の失敗は 303 を変えない。
- Prismind の索引は裏で 1 回、失敗しても何も変わらない。
"""

from __future__ import annotations

import asyncio
from typing import Any
from unittest.mock import AsyncMock, patch

import httpx
import pytest

from magickit.config import Settings
from magickit.core.precedents import (
    PRINCIPLE_MAX,
    STATUS_RAW,
    STATUS_RETIRED,
    STATUS_STANDING,
    PrecedentRefusedError,
    PrecedentStore,
    standing_blockers,
)
from magickit.main import create_app
from magickit.mcp.tools import chatroom as chatroom_tools
from magickit.web import escalation_labels as el
from magickit.web import precedents as pm

PROJECT = "spirrow-magickit"
THREAD = "T-prec"
AUTHORS = frozenset({"bohr", "einstein", "heisenberg", "fermi"})

OPTIONS = [
    {"id": "A", "label": "merge する", "gain": "早い", "loss": "なし"},
    {"id": "B", "label": "待つ", "gain": "安全", "loss": "遅い"},
]


@pytest.fixture(autouse=True)
def _configured():
    chatroom_tools.configure(Settings())
    yield
    chatroom_tools._settings = None


@pytest.fixture(autouse=True)
def _authors(monkeypatch):
    monkeypatch.setattr(el, "_label_authors", lambda: AUTHORS)


def m(msg_id: str, author: str, content: str, **extra: Any) -> dict[str, Any]:
    return {"msg_id": msg_id, "author": author, "content": content, **extra}


def esc(msg_id: str, author: str = "Einstein") -> dict[str, Any]:
    return m(msg_id, author, "判断をお願いします。\n\nNEXT: human")


def fake_adapter(messages: list[dict[str, Any]] | None, *, post_ok: bool = True):
    adapter = AsyncMock()
    if messages is None:
        adapter.get_thread = AsyncMock(side_effect=RuntimeError("conclair down"))
    else:
        adapter.get_thread = AsyncMock(
            return_value={
                "thread": {
                    "status": "active",
                    "title": THREAD,
                    "last_msg_id": messages[-1]["msg_id"] if messages else None,
                    "msg_count": len(messages),
                },
                "messages": messages,
            }
        )
    adapter.post_message = AsyncMock(
        return_value=(
            {"msg": {"msg_id": "msg-answer", "type": "decide"}}
            if post_ok
            else {"error_type": "ChatroomStateError", "error": "nope"}
        )
    )
    adapter.close = AsyncMock()
    return adapter


async def _request(method: str, path: str, **kw: Any) -> httpx.Response:
    app = create_app()
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app),
        base_url="http://testserver",
        follow_redirects=False,
    ) as client:
        return await client.request(method, path, **kw)


async def decision_post(adapter, form: dict[str, Any]) -> httpx.Response:
    data = {
        "_decision_form": "1",
        "type": "decide",
        "author": "human",
        "content": "A: merge する",
        "next_participant": "Heisenberg",
        # 判例の欄を描いたフォームは適用範囲の radio (既定 checked) を必ず送る。
        "_prec_scope": "project",
        **form,
    }
    data = {k: v for k, v in data.items() if v is not None}
    gate = AsyncMock(return_value=chatroom_tools._RoleDecision(error=None, role=None))
    with (
        patch.object(chatroom_tools, "_check_role_allowed", gate),
        patch.object(chatroom_tools, "_check_next_participant", AsyncMock(return_value=None)),
        patch.object(chatroom_tools, "_adapter", return_value=adapter),
    ):
        return await _request(
            "POST", f"/ui/projects/{PROJECT}/threads/{THREAD}/messages", data=data
        )


async def page_get(adapter) -> httpx.Response:
    with patch.object(chatroom_tools, "_adapter", return_value=adapter):
        return await _request("GET", f"/dashboard/decisions/{PROJECT}/{THREAD}")


async def put_material(material_store_factory, head: str, **kw: Any) -> None:
    values = {
        "signature": None,
        "question": "PR #12 を merge してよいか",
        "options": OPTIONS,
        "recommendation": "A",
        "recommendation_reason": "CI 緑",
        "unknowns": ["deploy の時期"],
    }
    values.update(kw)
    await material_store_factory().put_material(
        project=PROJECT, thread_id=THREAD, head_msg_id=head, **values
    )


async def rows(store_factory) -> list[dict[str, Any]]:
    return await store_factory().list_precedents()


def base_row(**kw: Any) -> dict[str, Any]:
    row = {"project": PROJECT, "thread_id": THREAD, "decide_msg_id": "msg-9"}
    row.update(kw)
    return row


# ===========================================================================
# store
# ===========================================================================


@pytest.mark.asyncio
async def test_store_appends_and_reads_back(tmp_path):
    store = PrecedentStore(str(tmp_path / "p.db"))
    stored = await store.append(
        base_row(
            question="q?", options=OPTIONS, unknowns=["u"], chosen_option="A",
            followed_recommendation=True, tags=["proceed_check"], label="should_not_ask",
        )
    )
    assert stored["id"] == 1
    assert stored["status"] == STATUS_RAW and stored["scope"] == "project"
    assert stored["options"] == OPTIONS and stored["unknowns"] == ["u"]
    assert stored["tags"] == ["proceed_check"]
    assert stored["followed_recommendation"] is True
    assert stored["created_at"].endswith("Z")
    assert await store.get(1) == stored
    assert await store.get(2) is None


@pytest.mark.parametrize("tag", ["rule_1", "rule_3", "rule_6"])
@pytest.mark.asyncio
async def test_store_refuses_standing_with_rule_1_3_6(tmp_path, tag):
    store = PrecedentStore(str(tmp_path / "p.db"))
    with pytest.raises(PrecedentRefusedError):
        await store.append(
            base_row(status=STATUS_STANDING, principle="進めてよい", tags=["rule_2", tag])
        )
    assert await store.list_precedents() == []
    # raw なら同じタグでも書ける (記録は残す)。
    stored = await store.append(base_row(status=STATUS_RAW, tags=[tag]))
    assert stored["tags"] == [tag]


@pytest.mark.asyncio
async def test_store_standing_needs_principle_and_known_values(tmp_path):
    store = PrecedentStore(str(tmp_path / "p.db"))
    for bad in (
        base_row(status=STATUS_STANDING, principle="  "),
        base_row(status="bogus"),
        base_row(scope="planet"),
        base_row(principle="x" * (PRINCIPLE_MAX + 1)),
    ):
        with pytest.raises(PrecedentRefusedError):
            await store.append(bad)
    assert await store.list_precedents() == []
    ok = await store.append(
        base_row(status=STATUS_STANDING, principle=" 進めてよい ", tags=["rule_2"])
    )
    assert ok["status"] == STATUS_STANDING and ok["principle"] == "進めてよい"


def test_standing_blockers_are_rules_1_3_6_only():
    tags = ["rule_6", "rule_2", "rule_1", "proceed_check"]
    assert standing_blockers(tags) == ["rule_1", "rule_6"]
    assert standing_blockers(None) == []
    assert standing_blockers(["rule_10", "rule_3x"]) == []


@pytest.mark.asyncio
async def test_store_list_filters(tmp_path):
    store = PrecedentStore(str(tmp_path / "p.db"))
    await store.append(base_row())
    await store.append(base_row(project="other"))
    await store.append(base_row(status=STATUS_STANDING, principle="p"))
    await store.append(base_row(status=STATUS_RETIRED))
    assert [r["id"] for r in await store.list_precedents(project=PROJECT)] == [1, 3, 4]
    assert [r["id"] for r in await store.list_precedents(statuses=["standing", "raw"])] == [1, 2, 3]
    newest = await store.list_precedents(project=PROJECT, newest_first=True, limit=2)
    assert [r["id"] for r in newest] == [4, 3]


@pytest.mark.asyncio
async def test_store_shares_the_db_file_with_labels(tmp_path):
    """別 DB を作らない: ラベル・材料と同じ SQLite に並ぶ。"""
    from magickit.core.decision_materials import DecisionMaterialStore
    from magickit.core.escalation_labels import EscalationLabelStore

    path = str(tmp_path / "magickit.db")
    await DecisionMaterialStore(path).put_material(
        project=PROJECT, thread_id=THREAD, head_msg_id="msg-1", signature=None,
        question="q", options=None, recommendation=None, recommendation_reason=None,
        unknowns=None,
    )
    await EscalationLabelStore(path).list_labels()
    await PrecedentStore(path).append(base_row())
    import sqlite3

    names = {r[0] for r in sqlite3.connect(path).execute("SELECT name FROM sqlite_master")}
    assert {"decision_materials", "escalation_labels", "precedents"} <= names


# ===========================================================================
# 判断ページの送信 → 判例の記録
# ===========================================================================


@pytest.mark.asyncio
async def test_decision_post_records_precedent_from_material_and_answer(
    isolated_precedent_store, isolated_material_store
):
    await put_material(
        isolated_material_store, "msg-2", rules_hash="sha256:r", stop_reason="human",
        jev={"should_ask_human": 0.7, "rule": "rule_2", "model_version": "v2"},
    )
    adapter = fake_adapter([m("msg-1", "Bohr", "x\n\nNEXT: Einstein"), esc("msg-2")])
    r = await decision_post(adapter, {"_freeform": "CI 緑を確認済み"})
    assert r.status_code == 303
    adapter.post_message.assert_called_once()
    [row] = await rows(isolated_precedent_store)
    assert row["project"] == PROJECT and row["thread_id"] == THREAD
    assert row["decide_msg_id"] == "msg-answer"
    assert row["head_msg_id"] == "msg-2"
    assert row["question"] == "PR #12 を merge してよいか"
    assert row["options"] == OPTIONS and row["unknowns"] == ["deploy の時期"]
    assert row["recommendation"] == "A"
    assert row["chosen_option"] == "A"
    assert row["followed_recommendation"] is True
    assert row["freeform"] == "CI 緑を確認済み"
    assert row["next_participant"] == "Heisenberg"
    assert row["route"] == el.ROUTE_NEXT_HUMAN
    assert row["stop_reason"] == "human"
    assert row["jev_p"] == 0.7 and row["jev_rule"] == "rule_2"
    assert row["rules_hash"] == "sha256:r"
    assert row["label"] is None and row["tags"] == []
    assert row["status"] == STATUS_RAW and row["scope"] == "project"
    assert row["principle"] is None
    assert row["actor_via"] == el.ACTOR_VIA_DASHBOARD


@pytest.mark.asyncio
async def test_freeform_only_answer_has_no_option(
    isolated_precedent_store, isolated_material_store
):
    await put_material(isolated_material_store, "msg-2")
    r = await decision_post(
        fake_adapter([esc("msg-2")]),
        {
            "content": "(自由記述のみ)",
            "_freeform": "B の方向で\n\nNEXT: Bohr",
            "next_participant": "",
        },
    )
    assert r.status_code == 303
    [row] = await rows(isolated_precedent_store)
    assert row["chosen_option"] is None and row["followed_recommendation"] is None
    # 宛先を送らないときは本文の最後の NEXT: 行が実効宛先。
    assert row["next_participant"] == "Bohr"


@pytest.mark.asyncio
async def test_not_following_the_recommendation_is_recorded(
    isolated_precedent_store, isolated_material_store
):
    await put_material(isolated_material_store, "msg-2")
    await decision_post(fake_adapter([esc("msg-2")]), {"content": "B: 待つ"})
    [row] = await rows(isolated_precedent_store)
    assert row["chosen_option"] == "B" and row["followed_recommendation"] is False


@pytest.mark.asyncio
async def test_stale_material_is_not_copied(isolated_precedent_store, isolated_material_store):
    """材料が新鮮でなければ (人は材料を見ていない) 問いを写さない。"""
    await put_material(isolated_material_store, "msg-1")
    msgs = [esc("msg-1"), m("msg-2", "Bohr", "続報\n\nNEXT: human")]
    r = await decision_post(fake_adapter(msgs), {"content": "A: merge する"})
    assert r.status_code == 303
    [row] = await rows(isolated_precedent_store)
    assert row["question"] is None and row["options"] is None
    assert row["chosen_option"] is None and row["followed_recommendation"] is None
    assert row["head_msg_id"] == "msg-2"


@pytest.mark.asyncio
async def test_precedent_copies_the_label_written_with_the_answer(
    isolated_precedent_store, isolated_material_store
):
    await put_material(isolated_material_store, "msg-2")
    r = await decision_post(
        fake_adapter([esc("msg-2")]),
        {
            "_esc_label": el.LABEL_SHOULD_NOT_ASK,
            "_esc_tags": ["proceed_check"],
            "_esc_target": "msg-2",
        },
    )
    assert r.status_code == 303
    [row] = await rows(isolated_precedent_store)
    assert row["label"] == el.LABEL_SHOULD_NOT_ASK
    assert row["tags"] == ["proceed_check"]
    assert row["cause"] is None


@pytest.mark.asyncio
async def test_precedent_copies_an_earlier_label_when_none_is_sent(
    isolated_precedent_store, isolated_material_store, isolated_label_store
):
    await put_material(isolated_material_store, "msg-2")
    await isolated_label_store().append(
        {
            "project": PROJECT, "thread_id": THREAD, "target_msg_id": "msg-2",
            "escalated_by": "Einstein", "label": el.LABEL_SHOULD_ASK,
            "reason_tags": ["rule_2"], "snapshot_source": el.SNAPSHOT_FRESH,
            "cause": el.CAUSE_HUMAN_ONLY,
        }
    )
    await decision_post(
        fake_adapter([esc("msg-2")]), {"_esc_label": el.LABEL_NONE, "_esc_target": "msg-2"}
    )
    [row] = await rows(isolated_precedent_store)
    assert row["label"] == el.LABEL_SHOULD_ASK and row["tags"] == ["rule_2"]
    assert row["cause"] == el.CAUSE_HUMAN_ONLY


# --- 常設 -----------------------------------------------------------------


@pytest.mark.asyncio
async def test_standing_with_principle_is_recorded_as_standing(
    isolated_precedent_store, isolated_material_store
):
    await put_material(isolated_material_store, "msg-2")
    r = await decision_post(
        fake_adapter([esc("msg-2")]),
        {
            "_prec_standing": "1",
            "_prec_principle": "CI 緑の patch 更新は merge してよい",
            "_prec_scope": "global",
        },
    )
    assert r.status_code == 303
    [row] = await rows(isolated_precedent_store)
    assert row["status"] == STATUS_STANDING
    assert row["principle"] == "CI 緑の patch 更新は merge してよい"
    assert row["scope"] == "global"


@pytest.mark.asyncio
async def test_standing_without_principle_is_refused_before_posting(
    isolated_precedent_store, isolated_material_store
):
    await put_material(isolated_material_store, "msg-2")
    adapter = fake_adapter([esc("msg-2")])
    r = await decision_post(adapter, {"_prec_standing": "1", "_freeform": "残す本文"})
    assert r.status_code == 400
    assert pm.ERR_PRINCIPLE_REQUIRED in r.text
    adapter.post_message.assert_not_called()
    assert await rows(isolated_precedent_store) == []
    # 入力は保持される (D-31)。
    assert "残す本文" in r.text
    assert 'name="_prec_standing" value="1"\n           checked' in r.text


@pytest.mark.parametrize("tag", ["rule_1", "rule_3", "rule_6"])
@pytest.mark.asyncio
async def test_standing_with_rule_1_3_6_tag_is_refused_before_posting(
    isolated_precedent_store, isolated_material_store, isolated_label_store, tag
):
    await put_material(isolated_material_store, "msg-2")
    adapter = fake_adapter([esc("msg-2")])
    r = await decision_post(
        adapter,
        {
            "_esc_label": el.LABEL_SHOULD_ASK,
            "_esc_tags": [tag],
            "_esc_target": "msg-2",
            "_prec_standing": "1",
            "_prec_principle": "進めてよい",
        },
    )
    assert r.status_code == 400
    assert "常設の判例にできません" in r.text
    adapter.post_message.assert_not_called()
    assert await rows(isolated_precedent_store) == []
    # ラベルも書かない (裁定を送っていない)。
    assert await isolated_label_store().list_labels() == []
    # 原則は保持される。
    assert 'value="進めてよい"' in r.text


@pytest.mark.asyncio
async def test_standing_is_refused_when_the_current_label_has_rule_6(
    isolated_precedent_store, isolated_material_store, isolated_label_store
):
    """ラベル欄が「変更しない」でも、今のラベルの条で拒否する。"""
    await put_material(isolated_material_store, "msg-2")
    await isolated_label_store().append(
        {
            "project": PROJECT, "thread_id": THREAD, "target_msg_id": "msg-2",
            "label": el.LABEL_SHOULD_ASK, "reason_tags": ["rule_6"],
            "snapshot_source": el.SNAPSHOT_FRESH,
        }
    )
    adapter = fake_adapter([esc("msg-2")])
    r = await decision_post(
        adapter,
        {
            "_esc_label": el.LABEL_NONE,
            "_esc_target": "msg-2",
            "_prec_standing": "1",
            "_prec_principle": "進めてよい",
        },
    )
    assert r.status_code == 400
    assert "第 6 条" in r.text
    adapter.post_message.assert_not_called()


@pytest.mark.asyncio
async def test_standing_is_refused_when_the_label_cannot_be_read(
    isolated_precedent_store, isolated_material_store, monkeypatch
):
    await put_material(isolated_material_store, "msg-2")

    class Broken:
        async def history(self, **kw):
            raise RuntimeError("db locked")

    monkeypatch.setattr(el, "_get_label_store", lambda: Broken())
    adapter = fake_adapter([esc("msg-2")])
    r = await decision_post(
        adapter, {"_prec_standing": "1", "_prec_principle": "進めてよい"}
    )
    assert r.status_code == 400
    assert pm.ERR_STANDING_UNVERIFIABLE in r.text
    adapter.post_message.assert_not_called()


@pytest.mark.asyncio
async def test_standing_is_refused_when_the_thread_cannot_be_read(isolated_precedent_store):
    adapter = fake_adapter(None)
    r = await decision_post(
        adapter, {"_prec_standing": "1", "_prec_principle": "進めてよい"}
    )
    assert r.status_code == 400
    adapter.post_message.assert_not_called()


@pytest.mark.asyncio
async def test_unknown_scope_is_refused(isolated_precedent_store, isolated_material_store):
    await put_material(isolated_material_store, "msg-2")
    adapter = fake_adapter([esc("msg-2")])
    r = await decision_post(adapter, {"_prec_scope": "planet"})
    assert r.status_code == 400
    assert pm.ERR_SCOPE_INVALID in r.text
    adapter.post_message.assert_not_called()


# --- fail-open --------------------------------------------------------------


@pytest.mark.asyncio
async def test_store_failure_does_not_change_the_303(isolated_material_store, monkeypatch):
    await put_material(isolated_material_store, "msg-2")

    class Broken:
        async def append(self, row):
            raise RuntimeError("disk full")

    monkeypatch.setattr(pm, "_get_precedent_store", lambda: Broken())
    adapter = fake_adapter([esc("msg-2")])
    r = await decision_post(adapter, {"_return_to": "/dashboard/decisions?tab=all"})
    assert r.status_code == 303
    assert r.headers["location"].startswith("/dashboard/decisions?tab=all&posted_project=")
    adapter.post_message.assert_called_once()


@pytest.mark.asyncio
async def test_unreadable_thread_without_standing_still_posts(isolated_precedent_store):
    """常設を求めていなければ、判例のための読み取りの失敗で裁定を止めない。"""
    adapter = fake_adapter(None)
    r = await decision_post(adapter, {})
    assert r.status_code == 303
    adapter.post_message.assert_called_once()
    assert await rows(isolated_precedent_store) == []


@pytest.mark.asyncio
async def test_failed_post_records_nothing(isolated_precedent_store, isolated_material_store):
    await put_material(isolated_material_store, "msg-2")
    r = await decision_post(fake_adapter([esc("msg-2")], post_ok=False), {})
    assert r.status_code == 400
    assert await rows(isolated_precedent_store) == []


@pytest.mark.asyncio
async def test_not_waiting_thread_records_nothing(isolated_precedent_store):
    """「判断待ちではありません」の書き足しは問いへの答えではない。"""
    msgs = [m("msg-1", "Bohr", "作業中\n\nNEXT: Heisenberg")]
    r = await decision_post(fake_adapter(msgs), {"content": "(自由記述のみ)", "_freeform": "メモ"})
    assert r.status_code == 303
    assert await rows(isolated_precedent_store) == []


@pytest.mark.asyncio
async def test_a_form_without_the_precedent_fields_reads_and_records_nothing(
    isolated_precedent_store, isolated_material_store
):
    """判例の欄を描いていないフォーム (deploy 前のページ・書き足しのフォーム) は opt-in の外。"""
    await put_material(isolated_material_store, "msg-2")
    adapter = fake_adapter([esc("msg-2")])
    r = await decision_post(adapter, {"_prec_scope": None})
    assert r.status_code == 303
    adapter.post_message.assert_called_once()
    adapter.get_thread.assert_not_called()
    assert await rows(isolated_precedent_store) == []


@pytest.mark.asyncio
async def test_an_unlabeled_answer_reads_the_thread_once(
    isolated_precedent_store, isolated_material_store
):
    """判例のための読み取りは送信 1 回につき 1 回 (未ラベルのとき、ラベルは何も読まない)。"""
    await put_material(isolated_material_store, "msg-2")
    adapter = fake_adapter([esc("msg-2")])
    r = await decision_post(adapter, {})
    assert r.status_code == 303
    assert adapter.get_thread.call_count == 1
    assert len(await rows(isolated_precedent_store)) == 1


@pytest.mark.asyncio
async def test_plain_ui_post_records_nothing(isolated_precedent_store):
    """判断ページ由来でない /ui の投稿 (G-1) は判例にしない。"""
    adapter = fake_adapter([esc("msg-2")])
    gate = AsyncMock(return_value=chatroom_tools._RoleDecision(error=None, role=None))
    with (
        patch.object(chatroom_tools, "_check_role_allowed", gate),
        patch.object(chatroom_tools, "_check_next_participant", AsyncMock(return_value=None)),
        patch.object(chatroom_tools, "_adapter", return_value=adapter),
    ):
        r = await _request(
            "POST",
            f"/ui/projects/{PROJECT}/threads/{THREAD}/messages",
            data={"type": "decide", "author": "human", "content": "ok"},
        )
    assert r.status_code == 200
    assert await rows(isolated_precedent_store) == []


# ===========================================================================
# 画面
# ===========================================================================


@pytest.mark.asyncio
async def test_judgement_form_has_the_precedent_fields(isolated_material_store):
    await put_material(isolated_material_store, "msg-2")
    r = await page_get(fake_adapter([esc("msg-2")]))
    assert r.status_code == 200
    html = r.text
    for name in (pm.FIELD_STANDING, pm.FIELD_PRINCIPLE, pm.FIELD_SCOPE):
        assert f'name="{name}"' in html
    # 既定: 印なし、適用範囲はこのプロジェクト。
    assert 'value="1"\n           checked' not in html
    scope_radio = html.split(f'name="{pm.FIELD_SCOPE}" value="project"')[1].split(">")[0]
    assert "checked" in scope_radio
    # 送信ボタンの前 (フォームの中)。
    assert html.index(f'name="{pm.FIELD_STANDING}"') < html.index('class="decision-submit"')
    assert "|safe" not in open(
        "src/magickit/templates/partials/precedent_fields.html", encoding="utf-8"
    ).read()


# ===========================================================================
# Prismind の索引
# ===========================================================================


@pytest.mark.asyncio
async def test_index_writes_category_precedent_with_source(monkeypatch):
    calls: list[dict[str, Any]] = []

    async def fake_add(self, **kw):
        calls.append(kw)
        return {"success": True, "knowledge_id": "k1"}

    monkeypatch.setattr(pm.PrismindAdapter, "add_knowledge", fake_add)
    row = {
        "id": 7, "project": PROJECT, "thread_id": THREAD, "decide_msg_id": "msg-9",
        "status": STATUS_STANDING, "scope": "project", "question": "merge?",
        "options": OPTIONS, "chosen_option": "A", "freeform": "ok", "principle": "進めてよい",
    }
    assert await pm.index_precedent(row, settings=Settings()) is True
    [call] = calls
    assert call["category"] == "precedent"
    assert call["project"] == PROJECT
    assert call["source"] == "magickit:precedent:7"
    assert "precedent:7" in call["tags"] and "status:standing" in call["tags"]
    assert call["content"].splitlines()[0].startswith("判例 P-7")
    assert "問い: merge?" in call["content"] and "原則: 進めてよい" in call["content"]


@pytest.mark.asyncio
async def test_a_global_precedent_is_indexed_without_a_project(monkeypatch):
    """Prismind の検索は「その project + project が空」しか返さない ∴ global は空で索引する。"""
    calls: list[dict[str, Any]] = []

    async def fake_add(self, **kw):
        calls.append(kw)
        return {"success": True}

    monkeypatch.setattr(pm.PrismindAdapter, "add_knowledge", fake_add)
    row = {"id": 3, "project": PROJECT, "thread_id": THREAD, "status": "standing",
           "scope": "global", "principle": "p"}
    assert await pm.index_precedent(row, settings=Settings()) is True
    assert calls[0]["project"] == ""
    assert PROJECT in calls[0]["content"].splitlines()[0]
    calls.clear()
    assert await pm.index_precedent({**row, "scope": "thread"}, settings=Settings()) is True
    assert calls[0]["project"] == PROJECT


@pytest.mark.asyncio
async def test_index_refusal_or_error_returns_false(monkeypatch):
    async def refused(self, **kw):
        return {"success": False, "message": "無効なカテゴリです"}

    async def broken(self, **kw):
        raise RuntimeError("prismind down")

    row = {"id": 1, "project": PROJECT, "thread_id": THREAD, "status": "raw", "scope": "project"}
    for fake in (refused, broken):
        monkeypatch.setattr(pm.PrismindAdapter, "add_knowledge", fake)
        assert await pm.index_precedent(row, settings=Settings()) is False


@pytest.mark.asyncio
async def test_commit_schedules_the_index_and_index_failure_keeps_the_303(
    isolated_material_store, monkeypatch
):
    from tests.unit.conftest import REAL_SCHEDULE_INDEX

    async def broken(self, **kw):
        raise RuntimeError("prismind down")

    monkeypatch.setattr(pm, "schedule_index", REAL_SCHEDULE_INDEX)
    monkeypatch.setattr(pm.PrismindAdapter, "add_knowledge", broken)
    await put_material(isolated_material_store, "msg-2")
    adapter = fake_adapter([esc("msg-2")])
    r = await decision_post(adapter, {})
    assert r.status_code == 303
    await asyncio.gather(*pm.drain_for_tests(), return_exceptions=True)


# ===========================================================================
# export
# ===========================================================================


@pytest.mark.asyncio
async def test_export_lists_rows_and_filters_by_status(isolated_precedent_store):
    store = isolated_precedent_store()
    await store.append(base_row())
    await store.append(base_row(status=STATUS_STANDING, principle="p"))
    r = await _request("GET", "/v1/precedents?project=spirrow-magickit&status=standing")
    assert r.status_code == 200
    body = r.json()
    assert body["count"] == 1 and body["rows"][0]["status"] == STATUS_STANDING
    bad = await _request("GET", "/v1/precedents?status=nope")
    assert bad.status_code == 400
