"""判断材料の head ごとの記録 ``decision_material_heads``.

T-fallback-cards-get-label-form-and-route 設計 v3 (Bohr msg-2248、v2 msg-2246
§1 を引き継ぐ)。Einstein の go は objections なし。

- head ごとに 1 行。同じ head への再 PUT は値を最新で上書きし、値が変わったら
  ``revision`` +1 / ``changed=1`` (Obj-1-3)。
- Jev のスナップショット (``jev_p`` / ``jev_rule`` / ``jev_model_version``) と
  ``rules_hash`` を head ごとに持つ (Obj-1-4)。材料が次の head に置き換わって
  も残る。
- ``RuleCatalogConflict`` の rollback で heads 行も残らない。
"""

from __future__ import annotations

import pytest

from magickit.core.decision_materials import RuleCatalogConflict

PROJECT = "proj"
THREAD = "T-heads"


async def _put(store, head: str, **kw):
    base = dict(
        project=PROJECT,
        thread_id=THREAD,
        head_msg_id=head,
        signature=None,
        question="q",
        options=None,
        recommendation=None,
        recommendation_reason=None,
        unknowns=None,
    )
    base.update(kw)
    return await store.put_material(**base)


@pytest.mark.asyncio
async def test_first_put_records_head(isolated_material_store):
    store = isolated_material_store()
    await _put(
        store,
        "msg-5",
        stop_reason="human",
        parked_lane="merge_wait",
        protocol_violation=False,
        jev={"should_ask_human": 0.25, "rule": "rule_3", "model_version": "v1"},
        rules_hash="h1",
    )
    row = await store.get_head(project=PROJECT, thread_id=THREAD, head_msg_id="msg-5")
    assert row is not None
    assert row["stop_reason"] == "human"
    assert row["parked_lane"] == "merge_wait"
    assert row["protocol_violation"] is False
    assert row["jev_p"] == 0.25
    assert row["jev_rule"] == "rule_3"
    assert row["jev_model_version"] == "v1"
    assert row["rules_hash"] == "h1"
    assert row["revision"] == 1
    assert row["changed"] is False


@pytest.mark.asyncio
async def test_same_head_reput_does_not_add_rows(isolated_material_store):
    store = isolated_material_store()
    await _put(store, "msg-5", stop_reason="human")
    await _put(store, "msg-5", stop_reason="human")
    rows = await store.list_heads(project=PROJECT, thread_id=THREAD)
    assert len(rows) == 1
    assert rows[0]["revision"] == 1
    assert rows[0]["changed"] is False


@pytest.mark.asyncio
async def test_same_head_reput_fills_missing_stop_info(isolated_material_store):
    """Obj-1-3: 初回 PUT で欠けた停止情報が、同じ head の後の PUT で埋まる。"""
    store = isolated_material_store()
    await _put(store, "msg-5")
    await _put(store, "msg-5", stop_reason="no_handoff_to_human")
    row = await store.get_head(project=PROJECT, thread_id=THREAD, head_msg_id="msg-5")
    assert row["stop_reason"] == "no_handoff_to_human"
    assert row["revision"] == 2
    assert row["changed"] is True


@pytest.mark.asyncio
async def test_heads_survive_material_replacement(isolated_material_store):
    """Obj-1-4: H1 の Jev 値は、材料が H2 に置き換わっても heads に残る。"""
    store = isolated_material_store()
    await _put(store, "msg-5", jev={"should_ask_human": 0.8, "rule": "r", "model_version": "m"})
    await _put(store, "msg-9", stop_reason="human")
    material = await store.get_material(project=PROJECT, thread_id=THREAD)
    assert material["head_msg_id"] == "msg-9"
    h1 = await store.get_head(project=PROJECT, thread_id=THREAD, head_msg_id="msg-5")
    assert h1["jev_p"] == 0.8
    heads = await store.list_heads(project=PROJECT, thread_id=THREAD)
    assert [h["head_msg_id"] for h in heads] == ["msg-5", "msg-9"]


@pytest.mark.asyncio
async def test_conflict_rollback_leaves_no_head_row(isolated_material_store):
    store = isolated_material_store()
    rules_a = [{"id": "rule_1", "text": "A"}]
    rules_b = [{"id": "rule_1", "text": "B"}]
    await _put(store, "msg-2", rules_hash="h", rules=rules_a)
    with pytest.raises(RuleCatalogConflict):
        await _put(store, "msg-3", rules_hash="h", rules=rules_b, stop_reason="human")
    assert await store.get_head(project=PROJECT, thread_id=THREAD, head_msg_id="msg-3") is None
    # 既存 head の行も書き換わらない
    h = await store.get_head(project=PROJECT, thread_id=THREAD, head_msg_id="msg-2")
    assert h["revision"] == 1 and h["stop_reason"] is None
