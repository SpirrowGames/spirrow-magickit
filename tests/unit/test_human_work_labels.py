"""人手タスクのラベル・cause・HUMAN-TASK の文面・OAuth の書き込み — A1.

thread: spirrow-magickit ``T-human-work-labels-and-discretion-precedents``。
正本: Bohr 設計 v1 (msg-2312) の A-1/A-2/A-3/A-6/A-7、v2 (msg-2314) の
A-7 改 / B-3 改。Einstein の go は msg-2317 (objections なし)。
"""

from __future__ import annotations

import re
from types import SimpleNamespace
from typing import Any
from unittest.mock import patch

import pytest

from magickit.mcp.tools import chatroom as chatroom_tools
from magickit.web import escalation_labels as el
from tests.unit.test_escalation_fallback_labels import STAND_DOWN, relay_shape
from tests.unit.test_escalation_labels import (
    AUTHORS,
    PROJECT,
    THREAD,
    _request,
    decision_post,
    esc,
    fake_adapter,
    label_get,
    label_post,
    m,
    page_get,
    put_material,
)

HUMAN_TASK_BODY = (
    "PR を開きました。\n\n"
    "HUMAN-TASK: GitHub の branch protection に required check を足す\n"
    "TIER-C-CHECK: none\n"
    "NEXT: human"
)
TASK_TEXT = "GitHub の branch protection に required check を足す"


def human_task_shape() -> list[dict[str, Any]]:
    return [m("msg-1", "Bohr", "x\n\nNEXT: Heisenberg"), m("msg-2", "Heisenberg", HUMAN_TASK_BODY)]


async def events(store_factory, target: str, anchor: str | None = None):
    return await store_factory().history(
        project=PROJECT, thread_id=THREAD, target_msg_id=target, anchor_msg_id=anchor
    )


# ===========================================================================
# A-2: cause の入力規則 (設計 v1 の表)
# ===========================================================================


def test_cause_rules_table():
    r = el._resolve_cause
    nh, fb = el.ROUTE_NEXT_HUMAN, el.ROUTE_HUMAN_GATE
    # should_ask: 未入力なら human_only、human_only 以外は不正
    assert r(el.LABEL_SHOULD_ASK, "", "", fb) == (el.CAUSE_HUMAN_ONLY, None)
    assert r(el.LABEL_SHOULD_ASK, "", "", nh) == (el.CAUSE_HUMAN_ONLY, None)
    assert r(el.LABEL_SHOULD_ASK, el.CAUSE_HUMAN_ONLY, "", fb) == (el.CAUSE_HUMAN_ONLY, None)
    assert r(el.LABEL_SHOULD_ASK, el.CAUSE_DISCRETION, "", fb) == (None, el.ERR_CAUSE_INVALID)
    # should_not_ask: 必須 (next_human 以外)、human_only は矛盾
    assert r(el.LABEL_SHOULD_NOT_ASK, "", "", fb) == (None, el.ERR_CAUSE_REQUIRED)
    assert r(el.LABEL_SHOULD_NOT_ASK, "", "", nh) == (None, None)
    assert r(el.LABEL_SHOULD_NOT_ASK, "", "", nh, True) == (None, el.ERR_CAUSE_REQUIRED)
    assert r(el.LABEL_SHOULD_NOT_ASK, el.CAUSE_HUMAN_ONLY, "", nh) == (None, el.ERR_CAUSE_INVALID)
    assert r(el.LABEL_SHOULD_NOT_ASK, el.CAUSE_THREAD_OPEN, "", fb) == (el.CAUSE_THREAD_OPEN, None)
    # borderline: 必須、どの値でもよい
    assert r(el.LABEL_BORDERLINE, "", "", fb) == (None, el.ERR_CAUSE_REQUIRED)
    assert r(el.LABEL_BORDERLINE, el.CAUSE_HUMAN_ONLY, "", fb) == (el.CAUSE_HUMAN_ONLY, None)
    # other はメモ必須
    assert r(el.LABEL_BORDERLINE, el.CAUSE_OTHER, "", fb) == (None, el.ERR_CAUSE_NOTE_REQUIRED)
    assert r(el.LABEL_BORDERLINE, el.CAUSE_OTHER, "なにか", fb) == (el.CAUSE_OTHER, None)
    # 知らない値
    assert r(el.LABEL_BORDERLINE, "nope", "", fb) == (None, el.ERR_CAUSE_INVALID)
    # cleared は cause を持たない
    assert r(el.LABEL_CLEARED, el.CAUSE_DISCRETION, "", fb) == (None, None)


def test_cause_values_are_the_closed_set():
    assert el.CAUSE_VALUES == frozenset({
        "cross_thread_post", "thread_open", "readonly_check", "redecided",
        "mechanism_false_positive", "discretion", "human_only", "other",
    })
    # route の値の集合には足していない (A-3)
    assert not (el.CAUSE_VALUES & el.ROUTE_VALUES - {"other"})


def test_template_has_no_cause_literals():
    from pathlib import Path

    import magickit

    text = (
        Path(magickit.__file__).parent / "templates" / "partials" / "escalation_label_fields.html"
    ).read_text(encoding="utf-8")
    for value in el.CAUSE_VALUES:
        assert f'value="{value}"' not in text, value


# ===========================================================================
# A-2: 保存 (fallback / next_human / 人手タスク)
# ===========================================================================


@pytest.mark.asyncio
async def test_fallback_without_cause_is_refused(isolated_material_store, isolated_label_store):
    await put_material(isolated_material_store, "msg-3", stop_reason="human")
    r = await label_post(fake_adapter(relay_shape()), {
        "_esc_label": el.LABEL_SHOULD_NOT_ASK, "_esc_target": "msg-2", "_esc_anchor": "msg-3",
    })
    assert r.status_code == 400
    assert el.ERROR_MESSAGES[el.ERR_CAUSE_REQUIRED] in r.text
    assert await events(isolated_label_store, "msg-2", "msg-3") == []


@pytest.mark.asyncio
async def test_fallback_cause_is_stored_in_its_own_column(isolated_material_store, isolated_label_store):
    await put_material(isolated_material_store, "msg-3", stop_reason="human")
    r = await label_post(fake_adapter(relay_shape()), {
        "_esc_label": el.LABEL_SHOULD_NOT_ASK, "_esc_target": "msg-2", "_esc_anchor": "msg-3",
        "_esc_tags": ["impl_detail"], "_esc_cause": el.CAUSE_MECHANISM_FALSE_POSITIVE,
    })
    assert r.status_code == 303, r.text
    [row] = await events(isolated_label_store, "msg-2", "msg-3")
    assert row["cause"] == el.CAUSE_MECHANISM_FALSE_POSITIVE
    # 理由タグの列には混ぜない (A-3)
    assert row["reason_tags"] == ["impl_detail"]
    assert row["actor_via"] == el.ACTOR_VIA_DASHBOARD


@pytest.mark.asyncio
async def test_next_human_cause_is_optional(isolated_material_store, isolated_label_store):
    msgs = [m("msg-1", "Bohr", "x\n\nNEXT: Einstein"), esc("msg-2")]
    await put_material(isolated_material_store, "msg-2")
    r = await label_post(fake_adapter(msgs), {
        "_esc_label": el.LABEL_SHOULD_NOT_ASK, "_esc_target": "msg-2",
        "_esc_tags": ["impl_detail"],
    })
    assert r.status_code == 303, r.text
    [row] = await events(isolated_label_store, "msg-2")
    assert row["cause"] is None
    assert row["route_at_save"] == el.ROUTE_NEXT_HUMAN


@pytest.mark.asyncio
async def test_should_ask_defaults_to_human_only(isolated_material_store, isolated_label_store):
    await put_material(isolated_material_store, "msg-3", stop_reason="human")
    r = await label_post(fake_adapter(relay_shape()), {
        "_esc_label": el.LABEL_SHOULD_ASK, "_esc_target": "msg-2", "_esc_anchor": "msg-3",
    })
    assert r.status_code == 303, r.text
    [row] = await events(isolated_label_store, "msg-2", "msg-3")
    assert row["cause"] == el.CAUSE_HUMAN_ONLY


@pytest.mark.asyncio
async def test_changing_only_the_cause_writes_a_new_row(isolated_material_store, isolated_label_store):
    await put_material(isolated_material_store, "msg-3", stop_reason="human")
    adapter = fake_adapter(relay_shape())
    form = {"_esc_label": el.LABEL_BORDERLINE, "_esc_target": "msg-2", "_esc_anchor": "msg-3"}
    for cause in (el.CAUSE_DISCRETION, el.CAUSE_DISCRETION, el.CAUSE_REDECIDED):
        r = await label_post(adapter, {**form, "_esc_cause": cause})
        assert r.status_code == 303, r.text
    rows = await events(isolated_label_store, "msg-2", "msg-3")
    assert [r["cause"] for r in rows] == [el.CAUSE_DISCRETION, el.CAUSE_REDECIDED]


@pytest.mark.asyncio
async def test_cause_round_trips_through_the_error_redirect(isolated_material_store, isolated_label_store):
    """判断ページから書けなかったとき、cause もラベル画面に持ち帰る。"""
    url = el.label_page_url(
        PROJECT, THREAD, "msg-2", error=el.ERR_CAUSE_NOTE_REQUIRED,
        submitted=el.LabelInput(label=el.LABEL_BORDERLINE, target="msg-2", anchor="msg-3",
                                cause=el.CAUSE_OTHER),
    )
    assert "cause=other" in url
    await put_material(isolated_material_store, "msg-3", stop_reason="human")
    r = await label_get(fake_adapter(relay_shape()), url[url.index("?"):])
    assert r.status_code == 200
    assert el.ERROR_MESSAGES[el.ERR_CAUSE_NOTE_REQUIRED] in r.text
    assert re.search(r'name="_esc_cause" value="other"\s*checked', r.text)


# ===========================================================================
# A-1 / A-6: 人手タスクのカード
# ===========================================================================


@pytest.mark.asyncio
async def test_human_task_card_with_next_human_is_operator_work(
    isolated_material_store, isolated_label_store
):
    """HUMAN-TASK の 3 行は NEXT: human で終わる: route は next_human のまま、
    カードは lane で人手タスクとして扱う (表示・cause 必須・文面)。"""
    await put_material(
        isolated_material_store, "msg-2", parked_lane="operator_work", operator_task=TASK_TEXT,
    )
    r = await page_get(fake_adapter(human_task_shape()))
    assert r.status_code == 200
    html = r.text
    for value in (el.LABEL_SHOULD_ASK, el.LABEL_SHOULD_NOT_ASK, el.LABEL_BORDERLINE):
        assert el.LABEL_DISPLAY_OPERATOR_WORK[value] in html
    assert "この人手タスクに人が必要だったか" in html
    assert TASK_TEXT in html
    assert "のとき必須" in html

    adapter = fake_adapter(human_task_shape())
    r = await label_post(adapter, {
        "_esc_label": el.LABEL_SHOULD_NOT_ASK, "_esc_target": "msg-2",
    })
    assert r.status_code == 400
    r = await label_post(adapter, {
        "_esc_label": el.LABEL_SHOULD_NOT_ASK, "_esc_target": "msg-2",
        "_esc_cause": el.CAUSE_THREAD_OPEN,
    })
    assert r.status_code == 303, r.text
    [row] = await events(isolated_label_store, "msg-2")
    assert row["route_at_save"] == el.ROUTE_NEXT_HUMAN  # #159 の route は変えない
    assert row["cause"] == el.CAUSE_THREAD_OPEN


@pytest.mark.asyncio
async def test_label_page_shows_human_task_text(isolated_material_store, isolated_label_store):
    await put_material(
        isolated_material_store, "msg-2", parked_lane="operator_work", operator_task=TASK_TEXT,
    )
    r = await label_get(fake_adapter(human_task_shape()), "?msg=msg-2")
    assert r.status_code == 200
    assert TASK_TEXT in r.text
    assert el.LABEL_DISPLAY_OPERATOR_WORK[el.LABEL_SHOULD_ASK] in r.text


@pytest.mark.asyncio
async def test_decision_card_keeps_the_jev_wording(isolated_material_store, isolated_label_store):
    msgs = [m("msg-1", "Bohr", "x\n\nNEXT: Einstein"), esc("msg-2")]
    await put_material(isolated_material_store, "msg-2")
    r = await page_get(fake_adapter(msgs))
    assert "聞かなくてよかった" in r.text
    assert el.LABEL_DISPLAY_OPERATOR_WORK[el.LABEL_SHOULD_ASK] not in r.text
    assert "不要だった理由（任意）" in r.text


@pytest.mark.asyncio
async def test_operator_task_of_a_stale_head_is_not_shown(isolated_material_store, isolated_label_store):
    msgs = human_task_shape() + [m("msg-3", "human", "済みました")]
    await put_material(
        isolated_material_store, "msg-2", parked_lane="operator_work", operator_task=TASK_TEXT,
    )
    r = await label_get(fake_adapter(msgs), "?msg=msg-2")
    assert r.status_code == 200
    # 文面は今の材料の head が着くカードのときだけ (今の材料の head は msg-2 のまま)
    assert TASK_TEXT in r.text
    # 材料の head がこの target に着かない (別 target) なら出さない
    other = [m("msg-1", "Bohr", HUMAN_TASK_BODY), m("msg-2", "Heisenberg", "x\n\nNEXT: human")]
    r = await label_get(fake_adapter(other), "?msg=msg-1")
    assert TASK_TEXT not in r.text


# ---------------------------------------------------------------------------
# PR #163 gate round 2: anchor row が material head の lane を隠さない
# (用語は escalation_labels の「カードの lane — 用語の定義」)
# ---------------------------------------------------------------------------


def relay_stop_shape() -> list[dict[str, Any]]:
    """明示的な NEXT: human (msg-2) の後に relay の停止 (msg-3) が末尾に来た形。"""
    return [
        m("msg-1", "Bohr", "x\n\nNEXT: Einstein"),
        esc("msg-2"),
        m("msg-3", "conductor-relay", "Conductor STALLED\n\nNEXT: human"),
    ]


@pytest.mark.asyncio
async def test_relay_head_operator_work_reaches_target_card(
    isolated_material_store, isolated_label_store
):
    """anchor row (msg-2) は lane なし、material head (relay の msg-3) が
    operator_work で同じ target に着く → 人手タスク (表示・文面・cause 必須)。
    判断ページとラベル画面で同じ分類になる。"""
    await put_material(isolated_material_store, "msg-2")
    await put_material(
        isolated_material_store, "msg-3", parked_lane="operator_work", operator_task=TASK_TEXT,
    )
    r = await page_get(fake_adapter(relay_stop_shape()))
    assert r.status_code == 200
    assert "この人手タスクに人が必要だったか" in r.text and TASK_TEXT in r.text
    r = await label_get(fake_adapter(relay_stop_shape()), "?msg=msg-2")
    assert r.status_code == 200
    assert "この人手タスクに人が必要だったか" in r.text and TASK_TEXT in r.text

    # cause 無しの「不要だった」は、ラベル画面からも判断ページからも書けない
    adapter = fake_adapter(relay_stop_shape())
    r = await label_post(adapter, {"_esc_label": el.LABEL_SHOULD_NOT_ASK, "_esc_target": "msg-2"})
    assert r.status_code == 400
    assert el.ERROR_MESSAGES[el.ERR_CAUSE_REQUIRED] in r.text
    r = await decision_post(adapter, {"_esc_label": el.LABEL_SHOULD_NOT_ASK, "_esc_target": "msg-2"})
    assert await events(isolated_label_store, "msg-2") == []
    r = await label_post(adapter, {
        "_esc_label": el.LABEL_SHOULD_NOT_ASK, "_esc_target": "msg-2",
        "_esc_cause": el.CAUSE_CROSS_THREAD_POST,
    })
    assert r.status_code == 303, r.text
    [row] = await events(isolated_label_store, "msg-2")
    assert row["cause"] == el.CAUSE_CROSS_THREAD_POST
    assert row["route_at_save"] == el.ROUTE_NEXT_HUMAN


@pytest.mark.asyncio
async def test_relay_head_operator_work_unknown_target_fails_closed(
    isolated_material_store, isolated_label_store
):
    """material head が operator_work で、着く先を決められない (窓に無い)
    → 人手タスクとして cause を必須にする。文面は出さない。"""
    msgs = [m("msg-1", "Bohr", "x\n\nNEXT: Einstein"), esc("msg-2")]
    await put_material(isolated_material_store, "msg-2")
    await put_material(
        isolated_material_store, "msg-9", parked_lane="operator_work", operator_task=TASK_TEXT,
    )
    r = await label_get(fake_adapter(msgs), "?msg=msg-2")
    assert r.status_code == 200
    assert "この人手タスクに人が必要だったか" in r.text
    assert TASK_TEXT not in r.text
    r = await label_post(fake_adapter(msgs), {
        "_esc_label": el.LABEL_SHOULD_NOT_ASK, "_esc_target": "msg-2",
    })
    assert r.status_code == 400
    assert await events(isolated_label_store, "msg-2") == []


@pytest.mark.asyncio
async def test_relay_head_operator_work_of_another_target_is_not_this_card(
    isolated_material_store, isolated_label_store
):
    """material head が ID で別の target に着く → このカードは人手タスクではない。"""
    msgs = [
        m("msg-1", "Bohr", "x\n\nNEXT: Einstein"),
        esc("msg-2"),
        m("msg-3", "Heisenberg", HUMAN_TASK_BODY),
    ]
    await put_material(isolated_material_store, "msg-2")
    await put_material(
        isolated_material_store, "msg-3", parked_lane="operator_work", operator_task=TASK_TEXT,
    )
    r = await label_get(fake_adapter(msgs), "?msg=msg-2")
    assert r.status_code == 200
    assert "この人手タスクに人が必要だったか" not in r.text
    assert "聞かなくてよかった" in r.text
    assert TASK_TEXT not in r.text
    r = await label_post(fake_adapter(msgs), {
        "_esc_label": el.LABEL_SHOULD_NOT_ASK, "_esc_target": "msg-2",
    })
    assert r.status_code == 303, r.text


def test_material_head_resolves_to_by_id():
    f = el._material_head_resolves_to
    relay = relay_stop_shape()
    assert f(relay, "msg-3", "msg-2", AUTHORS) == el._HEAD_SAME
    assert f(relay, "msg-2", "msg-2", AUTHORS) == el._HEAD_SAME
    # 別の msg に着く (ID が違う)
    assert f(relay, "msg-3", "msg-1", AUTHORS) == el._HEAD_OTHER
    # head が target より古い
    assert f(relay, "msg-1", "msg-2", AUTHORS) == el._HEAD_OTHER
    # 間に境界 (人の返信)
    bounded = relay[:2] + [m("msg-3", "human", "A"), m("msg-4", "conductor-relay", "x")]
    assert f(bounded, "msg-4", "msg-2", AUTHORS) == el._HEAD_OTHER
    # 決められない → unknown
    assert f(None, "msg-3", "msg-2", AUTHORS) == el._HEAD_UNKNOWN
    assert f([], "msg-3", "msg-2", AUTHORS) == el._HEAD_UNKNOWN
    assert f(relay, "msg-9", "msg-2", AUTHORS) == el._HEAD_UNKNOWN
    assert f(relay, "", "msg-2", AUTHORS) == el._HEAD_UNKNOWN
    assert f(relay, "msg-3", "", AUTHORS) == el._HEAD_UNKNOWN
    only_relay = [m("msg-5", "conductor-relay", "x")]
    assert f(only_relay, "msg-5", "msg-2", AUTHORS) == el._HEAD_UNKNOWN
    no_id = [{"author": "Einstein", "content": "x\n\nNEXT: human"}, m("msg-6", "pr-gate-relay", "y")]
    assert f(no_id, "msg-6", "msg-2", AUTHORS) == el._HEAD_UNKNOWN


@pytest.mark.asyncio
async def test_put_with_only_operator_task_is_accepted(isolated_material_store):
    """A-6: head_msg_id + parked_lane + operator_task だけの PUT を受ける。"""
    path = f"/v1/decisions/{PROJECT}/{THREAD}/material"
    r = await _request("PUT", path, json={
        "head_msg_id": "msg-2", "parked_lane": "operator_work", "operator_task": TASK_TEXT,
    })
    assert r.status_code == 200, r.text
    g = await _request("GET", path)
    assert g.json()["operator_task"] == TASK_TEXT


@pytest.mark.asyncio
async def test_operator_task_over_limit_is_refused(isolated_material_store):
    path = f"/v1/decisions/{PROJECT}/{THREAD}/material"
    ok = "あ" * el.decisions_module.OPERATOR_TASK_MAX
    r = await _request("PUT", path, json={"head_msg_id": "msg-2", "operator_task": ok})
    assert r.status_code == 200, r.text
    r = await _request("PUT", path, json={"head_msg_id": "msg-3", "operator_task": ok + "い"})
    assert r.status_code == 400
    # 途中で切って保存していない (前の値のまま)
    g = await _request("GET", path)
    assert g.json()["head_msg_id"] == "msg-2"
    assert g.json()["operator_task"] == ok


@pytest.mark.asyncio
async def test_decision_post_passes_cause_through(isolated_material_store, isolated_label_store):
    await put_material(
        isolated_material_store, "msg-2", parked_lane="operator_work", operator_task=TASK_TEXT,
    )
    r = await decision_post(fake_adapter(human_task_shape()), {
        "_esc_label": el.LABEL_SHOULD_NOT_ASK, "_esc_target": "msg-2",
        "_esc_cause": el.CAUSE_READONLY_CHECK,
    })
    assert r.status_code == 303, r.text
    [row] = await events(isolated_label_store, "msg-2")
    assert row["cause"] == el.CAUSE_READONLY_CHECK
    assert row["actor_via"] == el.ACTOR_VIA_DASHBOARD


@pytest.mark.asyncio
async def test_dashboard_records_tailnet_login(isolated_material_store, isolated_label_store):
    msgs = [m("msg-1", "Bohr", "x\n\nNEXT: Einstein"), esc("msg-2")]
    await put_material(isolated_material_store, "msg-2")
    with patch.object(chatroom_tools, "_adapter", return_value=fake_adapter(msgs)):
        r = await _request(
            "POST", f"/dashboard/decisions/{PROJECT}/{THREAD}/label",
            data={"_esc_label": el.LABEL_SHOULD_ASK, "_esc_target": "msg-2"},
            headers={"Tailscale-User-Login": "Someone@Example.com"},
        )
    assert r.status_code == 303, r.text
    [row] = await events(isolated_label_store, "msg-2")
    assert row["actor_email"] == "someone@example.com"
    assert row["actor_sub"] is None


# ===========================================================================
# A-7: OAuth 版の MCP の書き込み
# ===========================================================================

BASIS_THREAD = "T-basis"
TAKAHITO = "この件は  聞かなくて\nよかった。起票はエージェントで済む"


def _adapter_by_thread(threads: dict[str, list[dict[str, Any]] | None]):
    """get_thread を thread_id ごとに返す adapter。None は読めない。"""
    from unittest.mock import AsyncMock

    from tests.unit.test_escalation_labels import thread_result

    async def get_thread(*, project, thread_id, mode):
        msgs = threads.get(thread_id)
        if msgs is None:
            raise RuntimeError("conclair down")
        return thread_result(msgs)

    adapter = AsyncMock()
    adapter.get_thread = AsyncMock(side_effect=get_thread)
    adapter.close = AsyncMock()
    return adapter


ACTOR = el.oauth_actor({"sub": "1234", "email": "t@example.com"}, "client-x")


async def _oauth_write(adapter, actor=ACTOR, **over: Any) -> dict[str, Any]:
    kw: dict[str, Any] = dict(
        actor=actor, project=PROJECT, thread_id=THREAD, target_msg_id="msg-2",
        label=el.LABEL_SHOULD_NOT_ASK, cause=el.CAUSE_THREAD_OPEN,
        basis_project=PROJECT, basis_thread_id=BASIS_THREAD, basis_msg_id="msg-b",
        basis_quote="聞かなくて よかった。",
    )
    kw.update(over)
    with patch.object(chatroom_tools, "_adapter", return_value=adapter):
        return await el.oauth_label_write(**kw)


def _threads() -> dict[str, Any]:
    return {
        THREAD: human_task_shape(),
        BASIS_THREAD: [m("msg-b", "human", TAKAHITO)],
    }


@pytest.mark.asyncio
async def test_oauth_write_records_actor_and_basis(isolated_material_store, isolated_label_store):
    await put_material(isolated_material_store, "msg-2", parked_lane="operator_work")
    out = await _oauth_write(_adapter_by_thread(_threads()))
    assert out["ok"] is True, out
    [row] = await events(isolated_label_store, "msg-2")
    assert row["actor_via"] == el.ACTOR_VIA_MCP_OAUTH
    assert (row["actor_sub"], row["actor_email"], row["actor_client_id"]) == (
        "1234", "t@example.com", "client-x",
    )
    assert (row["basis_project"], row["basis_thread_id"], row["basis_msg_id"]) == (
        PROJECT, BASIS_THREAD, "msg-b",
    )
    assert row["basis_quote"] == "聞かなくて よかった。"
    assert row["basis_declared"] is True
    assert row["cause"] == el.CAUSE_THREAD_OPEN


def test_oauth_write_refused_without_sub():
    assert el.oauth_actor({}, "c") is None
    assert el.oauth_actor({"sub": "  ", "email": "x@y"}, "c") is None
    assert el.oauth_actor(None, None) is None


@pytest.mark.asyncio
async def test_oauth_write_without_actor_writes_nothing(isolated_material_store, isolated_label_store):
    await put_material(isolated_material_store, "msg-2", parked_lane="operator_work")
    out = await _oauth_write(_adapter_by_thread(_threads()), actor=None)
    assert out == {"ok": False, "error_type": el.ERR_ACTOR_UNVERIFIED, "message": out["message"]}
    assert await events(isolated_label_store, "msg-2") == []


@pytest.mark.asyncio
async def test_two_subs_are_distinguished(isolated_material_store, isolated_label_store):
    await put_material(isolated_material_store, "msg-2", parked_lane="operator_work")
    adapter = _adapter_by_thread(_threads())
    a = el.oauth_actor({"sub": "aaa"}, "c")
    b = el.oauth_actor({"sub": "bbb"}, "c")
    assert (await _oauth_write(adapter, actor=a))["ok"]
    assert (await _oauth_write(adapter, actor=b, cause=el.CAUSE_REDECIDED))["ok"]
    rows = await events(isolated_label_store, "msg-2")
    assert [r["actor_sub"] for r in rows] == ["aaa", "bbb"]


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("over", "threads_over", "expected"),
    [
        ({"basis_msg_id": ""}, {}, el.ERR_BASIS_MISSING),
        ({"basis_quote": "   "}, {}, el.ERR_BASIS_MISSING),
        ({"basis_quote": "あ" * (el.BASIS_QUOTE_MAX + 1)}, {}, el.ERR_BASIS_MISSING),
        ({"basis_quote": "そんなことは言っていない"}, {}, el.ERR_BASIS_QUOTE_MISMATCH),
        ({"basis_thread_id": THREAD}, {}, el.ERR_BASIS_REJECTED),  # thread が一致しない
        ({}, {BASIS_THREAD: None}, el.ERR_BASIS_UNVERIFIABLE),  # Conclair が落ちている
    ],
)
async def test_oauth_basis_refusals(
    isolated_material_store, isolated_label_store, over, threads_over, expected
):
    await put_material(isolated_material_store, "msg-2", parked_lane="operator_work")
    threads = {**_threads(), **threads_over}
    out = await _oauth_write(_adapter_by_thread(threads), **over)
    assert out["ok"] is False
    assert out["error_type"] == expected
    assert await events(isolated_label_store, "msg-2") == []


@pytest.mark.asyncio
async def test_oauth_write_runs_the_dashboard_checks(isolated_material_store, isolated_label_store):
    await put_material(isolated_material_store, "msg-2", parked_lane="operator_work")
    out = await _oauth_write(_adapter_by_thread(_threads()), cause="")
    assert (out["ok"], out["error_type"]) == (False, el.ERR_CAUSE_REQUIRED)
    out = await _oauth_write(_adapter_by_thread(_threads()), target_msg_id="msg-1")
    assert (out["ok"], out["error_type"]) == (False, el.VERIFY_REJECTED)
    assert await events(isolated_label_store, "msg-2") == []


def _tool_names(mcp) -> set[str]:
    import asyncio

    tools = asyncio.run(mcp.get_tools()) if hasattr(mcp, "get_tools") else {}
    return set(tools)


def test_label_write_tool_absent_without_auth():
    from fastmcp import FastMCP

    from magickit.mcp.tools import escalation_label

    settings = SimpleNamespace()
    closed = FastMCP(name="loop")
    escalation_label.register_tools(closed, settings, allow_write=False)
    assert "escalation_label_write" not in _tool_names(closed)
    opened = FastMCP(name="oauth")
    escalation_label.register_tools(opened, settings, allow_write=True)
    assert "escalation_label_write" in _tool_names(opened)


# --- PR #163 gate round 1: the registered tool, through _token_actor() ---
# The tests above hand oauth_label_write() a constructed actor. These call the
# tool that register_tools() registers, through a real FastMCP client, so the
# token -> actor step (_token_actor) is what supplies the identity. Only the
# access-token dependency is controlled: get_access_token() is what FastMCP's
# auth backend fills in on the OAuth instance (the end-to-end provider path is
# pinned for the relay in test_chatroom_relay_auth_integration.py).


def _access_token(claims: dict[str, Any], client_id: str = "client-x"):
    from fastmcp.server.auth.auth import AccessToken

    return AccessToken(token="t", client_id=client_id, scopes=[], claims=claims)


def _raise_no_context():
    raise RuntimeError("no active HTTP request")


_TOOL_ARGS: dict[str, Any] = {
    "project": PROJECT, "thread_id": THREAD, "target_msg_id": "msg-2",
    "label": el.LABEL_SHOULD_NOT_ASK, "cause": el.CAUSE_THREAD_OPEN,
    "basis_project": PROJECT, "basis_thread_id": BASIS_THREAD,
    "basis_msg_id": "msg-b", "basis_quote": "聞かなくて よかった。",
}


async def _call_registered_tool(get_access_token) -> dict[str, Any]:
    from fastmcp import Client, FastMCP

    import fastmcp.server.dependencies as deps
    from magickit.mcp.tools import escalation_label

    mcp = FastMCP(name="oauth")
    escalation_label.register_tools(mcp, SimpleNamespace(), allow_write=True)
    adapter = _adapter_by_thread(_threads())
    with patch.object(deps, "get_access_token", get_access_token), patch.object(
        chatroom_tools, "_adapter", return_value=adapter
    ):
        async with Client(mcp) as c:
            out = await c.call_tool("escalation_label_write", _TOOL_ARGS)
    return out.data


@pytest.mark.asyncio
async def test_registered_tool_records_the_token_subject(isolated_material_store, isolated_label_store):
    await put_material(isolated_material_store, "msg-2", parked_lane="operator_work")
    token = _access_token({"sub": "sub-777", "email": "fermi@example.com"}, "client-f")
    out = await _call_registered_tool(lambda: token)
    assert out["ok"] is True, out
    [row] = await events(isolated_label_store, "msg-2")
    assert row["actor_via"] == el.ACTOR_VIA_MCP_OAUTH
    assert (row["actor_sub"], row["actor_email"], row["actor_client_id"]) == (
        "sub-777", "fermi@example.com", "client-f",
    )


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "get_access_token",
    [
        pytest.param(lambda: _access_token({"email": "fermi@example.com"}), id="token-without-sub"),
        pytest.param(lambda: _access_token({"sub": "   "}), id="blank-sub"),
        pytest.param(lambda: None, id="no-token"),
        pytest.param(_raise_no_context, id="token-context-unavailable"),
    ],
)
async def test_registered_tool_refuses_without_verified_subject(
    isolated_material_store, isolated_label_store, get_access_token
):
    await put_material(isolated_material_store, "msg-2", parked_lane="operator_work")
    out = await _call_registered_tool(get_access_token)
    assert out["ok"] is False
    assert out["error_type"] == el.ERR_ACTOR_UNVERIFIED
    assert await events(isolated_label_store, "msg-2") == []


def test_relay_stand_down_constant_is_shared():
    # relay_shape を共有している (形がずれたら両方のテストが同時に落ちる)
    assert relay_shape()[-1]["content"] == STAND_DOWN
