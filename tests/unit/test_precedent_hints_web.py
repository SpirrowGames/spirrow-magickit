"""判例のヒント — 画面と送信の側 (T-precedent-hints-on-decision-cards 設計 v2〜v5)。"""

from __future__ import annotations

import pytest

from tests.unit.test_escalation_labels import PROJECT, THREAD, _request

PATH = f"/v1/decisions/{PROJECT}/{THREAD}/material"


@pytest.mark.asyncio
async def test_put_stores_human_stop_and_does_not_carry_it_over(isolated_material_store):
    r = await _request("PUT", PATH, json={
        "head_msg_id": "msg-2", "human_stop": "already_reviewed",
        "human_stop_pr_ref": "SpirrowGames/spirrow-magickit#12",
    })
    assert r.status_code == 200, r.text
    mat = await isolated_material_store().get_material(project=PROJECT, thread_id=THREAD)
    assert mat["human_stop"] == "already_reviewed"
    assert mat["human_stop_pr_ref"] == "SpirrowGames/spirrow-magickit#12"
    # 次の PUT に無ければ NULL (前の値を持ち越さない)
    r = await _request("PUT", PATH, json={"head_msg_id": "msg-3"})
    assert r.status_code == 200
    mat = await isolated_material_store().get_material(project=PROJECT, thread_id=THREAD)
    assert mat["human_stop"] is None and mat["human_stop_pr_ref"] is None


@pytest.mark.asyncio
@pytest.mark.parametrize("bad", [123, "", "x" * 201, ["a"], {"a": 1}])
async def test_put_ignores_malformed_human_stop(isolated_material_store, bad):
    r = await _request("PUT", PATH, json={"head_msg_id": "msg-2", "human_stop": bad})
    assert r.status_code == 200, r.text
    mat = await isolated_material_store().get_material(project=PROJECT, thread_id=THREAD)
    assert mat["human_stop"] is None
