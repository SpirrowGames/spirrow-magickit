"""裁量の判例 B2 — B-6 (判断材料の PUT の ``precedents_hash``) と B-3 の画面側。

thread: spirrow-magickit ``T-human-work-labels-and-discretion-precedents``。
正本: Bohr 設計 v1 (msg-2312) B-6、B2 の指示 (msg-2554)。go は Einstein msg-2555。
"""

from __future__ import annotations

from unittest.mock import patch

import pytest

from magickit.mcp.tools import chatroom as chatroom_tools
from magickit.web import escalation_labels as el
from tests.unit.test_escalation_labels import (
    PROJECT,
    THREAD,
    _request,
    decision_post,
    esc,
    fake_adapter,
    m,
    put_material,
)

HASH = "pv1:" + "a" * 64
HASH2 = "pv1:" + "b" * 64
PATH = f"/v1/decisions/{PROJECT}/{THREAD}/material"


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "bad",
    [
        "pv1:" + "A" * 64,  # 大文字
        "pv1:" + "a" * 63,  # 短い
        "pv2:" + "a" * 64,  # 版が違う
        "a" * 64,  # 接頭辞なし
        "",
        123,
    ],
)
async def test_put_precedents_hash_shape_is_checked(isolated_material_store, bad):
    r = await _request("PUT", PATH, json={"head_msg_id": "msg-2", "precedents_hash": bad})
    assert r.status_code == 400, r.text
    # 判断材料も書かない。
    g = await _request("GET", PATH)
    assert g.status_code == 404


@pytest.mark.asyncio
async def test_put_precedents_hash_is_stored_on_material_and_head(isolated_material_store):
    r = await _request("PUT", PATH, json={"head_msg_id": "msg-2", "precedents_hash": HASH})
    assert r.status_code == 200, r.text
    g = await _request("GET", PATH)
    assert g.json()["precedents_hash"] == HASH
    head = await isolated_material_store().get_head(
        project=PROJECT, thread_id=THREAD, head_msg_id="msg-2"
    )
    assert head["precedents_hash"] == HASH
    # 任意: 無ければ NULL。
    r = await _request("PUT", PATH, json={"head_msg_id": "msg-3"})
    assert r.status_code == 200
    assert (await _request("GET", PATH)).json()["precedents_hash"] is None


@pytest.mark.asyncio
async def test_label_snapshot_copies_precedents_hash(isolated_material_store, isolated_label_store):
    await put_material(isolated_material_store, "msg-2", precedents_hash=HASH)
    msgs = [m("msg-1", "Bohr", "x\n\nNEXT: Einstein"), esc("msg-2")]
    r = await decision_post(fake_adapter(msgs), {
        "_esc_label": el.LABEL_SHOULD_ASK, "_esc_target": "msg-2",
    })
    assert r.status_code == 303, r.text
    [row] = await isolated_label_store().history(
        project=PROJECT, thread_id=THREAD, target_msg_id="msg-2", anchor_msg_id=None
    )
    assert row["precedents_hash"] == HASH
    assert row["snapshot_source"] == el.SNAPSHOT_FRESH


@pytest.mark.asyncio
async def test_head_reput_with_new_precedents_hash_bumps_revision(isolated_material_store):
    await put_material(isolated_material_store, "msg-2", precedents_hash=HASH)
    await put_material(isolated_material_store, "msg-2", precedents_hash=HASH2)
    head = await isolated_material_store().get_head(
        project=PROJECT, thread_id=THREAD, head_msg_id="msg-2"
    )
    assert head["precedents_hash"] == HASH2
    assert head["revision"] == 2


@pytest.mark.asyncio
async def test_heads_table_gains_the_column_on_an_old_database(tmp_path):
    """列の無い既存の heads 表に、guarded ADD COLUMN で列が足される。"""
    import aiosqlite

    from magickit.core.decision_materials import DecisionMaterialStore

    db = tmp_path / "old.db"
    async with aiosqlite.connect(db) as conn:
        await conn.execute(
            "CREATE TABLE decision_material_heads (project TEXT NOT NULL, "
            "thread_id TEXT NOT NULL, head_msg_id TEXT NOT NULL, stop_reason TEXT, "
            "parked_lane TEXT, protocol_violation INTEGER, jev_p REAL, jev_rule TEXT, "
            "jev_model_version TEXT, rules_hash TEXT, first_seen_at TEXT NOT NULL, "
            "last_put_at TEXT NOT NULL, revision INTEGER NOT NULL DEFAULT 1, "
            "changed INTEGER NOT NULL DEFAULT 0, PRIMARY KEY (project, thread_id, head_msg_id))"
        )
        await conn.commit()
    store = DecisionMaterialStore(db_path=str(db))
    await store.put_material(
        project=PROJECT, thread_id=THREAD, head_msg_id="msg-1", signature=None,
        question=None, options=None, recommendation=None, recommendation_reason=None,
        unknowns=None, precedents_hash=HASH,
    )
    head = await store.get_head(project=PROJECT, thread_id=THREAD, head_msg_id="msg-1")
    assert head["precedents_hash"] == HASH


# ===========================================================================
# B-3 の画面側 (ラベル欄の判例の印と判例 ID)
# ===========================================================================


def _human_task_msgs():
    return [m("msg-1", "Bohr", "x\n\nNEXT: Einstein"), esc("msg-2")]


async def _label(isolated_label_store):
    return await isolated_label_store().history(
        project=PROJECT, thread_id=THREAD, target_msg_id="msg-2", anchor_msg_id=None
    )


@pytest.mark.asyncio
async def test_label_records_propose_mark_and_principle(isolated_material_store, isolated_label_store):
    await put_material(isolated_material_store, "msg-2")
    r = await decision_post(fake_adapter(_human_task_msgs()), {
        "_esc_label": el.LABEL_SHOULD_NOT_ASK, "_esc_target": "msg-2",
        "_esc_cause": el.CAUSE_READONLY_CHECK,
        "_esc_propose_precedent": "1",
        "_esc_precedent_principle": "読み取りだけの確認は自分で実行する",
    })
    assert r.status_code == 303, r.text
    [row] = await _label(isolated_label_store)
    assert row["propose_precedent"] is True
    assert row["precedent_principle"] == "読み取りだけの確認は自分で実行する"
    assert row["existing_precedent_id"] is None
    # 印はラベルに記録するだけ: 判例の候補の行は作らない。
    from magickit.web import precedents as pw

    assert await pw._get_store().list_rows() == []


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "form",
    [
        {"_esc_propose_precedent": "1"},  # 印だけで原則が無い
        {"_esc_precedent_principle": "あ" * (el.PRECEDENT_PRINCIPLE_MAX + 1)},
    ],
)
async def test_label_precedent_fields_validation(isolated_material_store, isolated_label_store, form):
    await put_material(isolated_material_store, "msg-2")
    submitted = el.label_input_from_form(
        el.LABEL_SHOULD_ASK, [], "", "msg-2", None, None, None,
        form.get("_esc_propose_precedent"), form.get("_esc_precedent_principle"), None,
    )
    assert el._precedent_fields_error(submitted) == el.ERR_PRECEDENT_PRINCIPLE
    with patch.object(chatroom_tools, "_adapter", return_value=fake_adapter(_human_task_msgs())):
        r = await _request(
            "POST", f"/dashboard/decisions/{PROJECT}/{THREAD}/label",
            data={"_esc_label": el.LABEL_SHOULD_ASK, "_esc_target": "msg-2", **form},
        )
    assert r.status_code == 400
    assert await _label(isolated_label_store) == []


@pytest.mark.asyncio
async def test_label_existing_precedent_id_must_exist(
    isolated_material_store, isolated_label_store, isolated_precedent_stores
):
    from magickit.core import discretion_precedents as dp

    precedents, _usages = isolated_precedent_stores
    content, _ = dp.validate_content(
        kind=dp.KIND_NO_ASK, narrows=dp.NARROWS_RULE_2, principle="原則。",
        applies_when=["a"], does_not_apply_when=["b"], projects=[PROJECT],
    )
    row = await precedents.append(
        precedent_id=None, expected_rev=None, status=dp.STATUS_CANDIDATE,
        content=content, fields={}, max_active=30,
    )
    await put_material(isolated_material_store, "msg-2")
    base = {"_esc_label": el.LABEL_SHOULD_ASK, "_esc_target": "msg-2"}
    url = f"/dashboard/decisions/{PROJECT}/{THREAD}/label"
    with patch.object(chatroom_tools, "_adapter", return_value=fake_adapter(_human_task_msgs())):
        bad = await _request("POST", url, data={**base, "_esc_existing_precedent_id": "PRC-9999"})
        assert bad.status_code == 400
        assert await _label(isolated_label_store) == []
        ok = await _request(
            "POST", url, data={**base, "_esc_existing_precedent_id": row["precedent_id"]}
        )
        assert ok.status_code == 303, ok.text
    [stored] = await _label(isolated_label_store)
    assert stored["existing_precedent_id"] == row["precedent_id"]


@pytest.mark.asyncio
async def test_label_form_shows_precedent_fields(isolated_material_store, isolated_label_store):
    await put_material(isolated_material_store, "msg-2")
    with patch.object(chatroom_tools, "_adapter", return_value=fake_adapter(_human_task_msgs())):
        r = await _request("GET", f"/dashboard/decisions/{PROJECT}/{THREAD}/label?msg=msg-2")
    assert r.status_code == 200, r.text
    assert 'name="_esc_propose_precedent"' in r.text
    assert 'name="_esc_existing_precedent_id"' in r.text


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "leftover",
    [
        {"_esc_propose_precedent": "1"},  # 印だけで原則が無い
        {"_esc_precedent_principle": "あ" * (el.PRECEDENT_PRINCIPLE_MAX + 1)},
        {"_esc_existing_precedent_id": "PRC-9999"},  # 表に無い ID
    ],
)
async def test_clear_and_noop_ignore_leftover_precedent_fields(
    isolated_material_store, isolated_label_store, leftover
):
    """取り消し・no-op は B-3 の欄を保存しない ∴ 残った不正な欄で止めない (PR #176 gate round 1)。"""
    await put_material(isolated_material_store, "msg-2")
    url = f"/dashboard/decisions/{PROJECT}/{THREAD}/label"
    with patch.object(chatroom_tools, "_adapter", return_value=fake_adapter(_human_task_msgs())):
        first = await _request(
            "POST", url, data={"_esc_label": el.LABEL_SHOULD_ASK, "_esc_target": "msg-2"}
        )
        assert first.status_code == 303, first.text
        # no-op (``none``) に不正な欄が残っていても成功し、何も書かない。
        noop = await _request(
            "POST", url, data={"_esc_label": el.LABEL_NONE, "_esc_target": "msg-2", **leftover}
        )
        assert noop.status_code == 303, noop.text
        assert len(await _label(isolated_label_store)) == 1
        # 取り消し (``cleared``) も通り、欄は捨てて書く。
        cleared = await _request(
            "POST", url, data={"_esc_label": el.LABEL_CLEARED, "_esc_target": "msg-2", **leftover}
        )
        assert cleared.status_code == 303, cleared.text
    rows = await _label(isolated_label_store)
    assert len(rows) == 2
    last = rows[-1]
    assert last["label"] == el.LABEL_CLEARED
    assert not last["propose_precedent"]
    assert last["precedent_principle"] is None
    assert last["existing_precedent_id"] is None
    # 保存するラベルでは同じ欄を引き続き拒否する。
    with patch.object(chatroom_tools, "_adapter", return_value=fake_adapter(_human_task_msgs())):
        bad = await _request(
            "POST", url, data={"_esc_label": el.LABEL_SHOULD_ASK, "_esc_target": "msg-2", **leftover}
        )
    assert bad.status_code == 400
    assert len(await _label(isolated_label_store)) == 2
