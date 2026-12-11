"""裁量の判例 B2 — B-6 (判断材料の PUT の ``precedents_hash``)。

thread: spirrow-magickit ``T-human-work-labels-and-discretion-precedents``。
正本: Bohr 設計 v1 (msg-2312) B-6、B2 の指示 (msg-2554)。go は Einstein msg-2555。
"""

from __future__ import annotations

import pytest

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
