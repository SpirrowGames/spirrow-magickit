"""Jev 判定の無いカード (fallback) のラベル欄と経路 — T-fallback-cards-get-label-form-and-route.

正本: Bohr の設計 v3 (msg-2248)。v1 (msg-2236) の §0 と規則 1〜7、v2 (msg-2246)
の §1〜§5 を引き継ぐ。Einstein の go は msg-2249 (objections なし)。

実例の形 (2026-12-07):
- spirrow-mindwire/T-registry-values-in-pushed-history: msg-10957 (Heisenberg、
  最終行 ``NEXT: pr-review …``) → msg-10958 (``pr-gate-relay``、stand-down、
  ``NEXT: human``)。材料の head は relay。
- NEXT 行が無い 3 役の msg で止まった形 (ABSENT→human)。
"""

from __future__ import annotations

import re
from typing import Any

import pytest

from magickit.web import escalation_labels as el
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

STAND_DOWN = "Conductor stand-down — 決着・待ちの書き方を受け付けませんでした\n\nNEXT: human"


def relay_shape() -> list[dict[str, Any]]:
    return [
        m("msg-1", "Einstein", "x\n\nNEXT: Heisenberg"),
        m("msg-2", "Heisenberg", "pushed\n\nNEXT: pr-review SpirrowGames/x#665"),
        m("msg-3", "pr-gate-relay", STAND_DOWN),
    ]


async def events(store_factory, target: str, anchor: str | None = None):
    return await store_factory().history(
        project=PROJECT, thread_id=THREAD, target_msg_id=target, anchor_msg_id=anchor
    )


async def export_rows() -> list[dict[str, Any]]:
    r = await _request("GET", f"/v1/escalation-labels?project={PROJECT}")
    assert r.status_code == 200, r.text
    return r.json()["rows"]


# ===========================================================================
# _target_for_anchor の境界 (Obj-1-2)
# ===========================================================================


def test_relay_anchor_targets_the_three_role_msg():
    msgs = relay_shape()
    assert el._target_for_anchor(msgs, "msg-3", AUTHORS) is msgs[1]


def test_anchor_that_is_itself_a_three_role_msg():
    """NEXT 行が無い 3 役の msg が head (ABSENT→human)。"""
    msgs = [m("msg-1", "Bohr", "途中で終わった本文")]
    assert el._target_for_anchor(msgs, "msg-1", AUTHORS) is msgs[0]


def test_human_reply_between_is_a_boundary():
    msgs = [
        esc("msg-1"),
        m("msg-2", "human", "A: yes"),
        m("msg-3", "pr-gate-relay", STAND_DOWN),
    ]
    assert el._target_for_anchor(msgs, "msg-3", AUTHORS) is None
    # 既存 resolver も fresh な head からは過去の NEXT: human を拾わない
    material = {"head_msg_id": "msg-3"}
    assert el._resolve_escalation_target(msgs, {"last_msg_id": "msg-3"}, material, AUTHORS) is None
    assert el._resolve_label_event(msgs, {"last_msg_id": "msg-3"}, material, AUTHORS) is None


def test_unknown_author_between_is_a_boundary():
    msgs = [
        m("msg-1", "Bohr", "x\n\nNEXT: Einstein"),
        m("msg-2", "some-new-bot", "hello"),
        m("msg-3", "conductor-relay", STAND_DOWN),
    ]
    assert el._target_for_anchor(msgs, "msg-3", AUTHORS) is None


def test_system_authors_are_the_closed_set():
    assert el.SYSTEM_AUTHORS == frozenset({"pr-gate-relay", "conductor-relay", "ci-window-state"})


# ===========================================================================
# メインフォーム (要件 1)
# ===========================================================================


@pytest.mark.asyncio
async def test_relay_shape_card_gets_label_fields(isolated_material_store):
    await put_material(isolated_material_store, "msg-3", stop_reason="human")
    r = await page_get(fake_adapter(relay_shape()))
    assert r.status_code == 200
    html = r.text
    assert 'name="_esc_target" value="msg-2"' in html
    assert 'name="_esc_anchor" value="msg-3"' in html
    assert el.FALLBACK_NOTICE in html
    # 一覧が無いので legacy の欄と注記
    assert el.LEGACY_RULES_NOTICE in html


@pytest.mark.asyncio
async def test_absent_next_card_gets_label_fields(isolated_material_store):
    msgs = [m("msg-1", "Einstein", "x\n\nNEXT: Bohr"), m("msg-2", "Bohr", "NEXT 行の無い本文")]
    await put_material(isolated_material_store, "msg-2", stop_reason="no_handoff_to_human")
    r = await page_get(fake_adapter(msgs))
    assert 'name="_esc_target" value="msg-2"' in r.text
    assert 'name="_esc_anchor" value="msg-2"' in r.text


@pytest.mark.asyncio
async def test_stale_material_shows_no_fallback_fields(isolated_material_store):
    msgs = relay_shape() + [m("msg-4", "human", "A: ok")]
    await put_material(isolated_material_store, "msg-3", stop_reason="human")
    r = await page_get(fake_adapter(msgs))
    assert "_esc_label" not in r.text


@pytest.mark.asyncio
async def test_explicit_next_human_behind_relay_keeps_target_as_anchor(isolated_material_store):
    msgs = [esc("msg-10"), m("msg-11", "conductor-relay", "stop\n\nNEXT: human")]
    await put_material(isolated_material_store, "msg-11")
    r = await page_get(fake_adapter(msgs))
    assert 'name="_esc_target" value="msg-10"' in r.text
    assert 'name="_esc_anchor" value="msg-10"' in r.text
    assert el.FALLBACK_NOTICE not in r.text


# ===========================================================================
# 検証 (Obj-1-1 / Obj-2-1 / Obj-2-3)
# ===========================================================================


@pytest.mark.asyncio
async def test_fallback_label_saved_with_anchor_and_route(isolated_material_store, isolated_label_store):
    await put_material(
        isolated_material_store, "msg-3", stop_reason="human",
        jev={"should_ask_human": 0.4, "rule": "rule_1", "model_version": "v"},
    )
    r = await label_post(fake_adapter(relay_shape()), {
        "_esc_label": el.LABEL_SHOULD_NOT_ASK, "_esc_target": "msg-2", "_esc_anchor": "msg-3",
        # fallback の経路では cause が必須 (T-human-work-labels-and-discretion-precedents A-2)
        "_esc_cause": el.CAUSE_MECHANISM_FALSE_POSITIVE,
    })
    assert r.status_code == 303, r.text
    [row] = await events(isolated_label_store, "msg-2", "msg-3")
    assert row["anchor_msg_id"] == "msg-3"
    assert row["escalated_by"] == "Heisenberg"
    assert row["route_at_save"] == el.ROUTE_HUMAN_GATE
    assert row["route_detail"] == {
        "stop_reason": "human", "anchor_author": "pr-gate-relay", "stalled_after_decide": False,
    }
    assert row["heads_revision"] == 1
    assert row["snapshot_source"] == el.SNAPSHOT_FRESH
    assert row["jev_p"] == 0.4


@pytest.mark.asyncio
async def test_two_anchors_on_same_target_are_separate_events(isolated_material_store, isolated_label_store):
    msgs = relay_shape() + [m("msg-4", "conductor-relay", "again\n\nNEXT: human")]
    await put_material(isolated_material_store, "msg-3", stop_reason="human")
    await put_material(isolated_material_store, "msg-4", stop_reason="no_progress_to_human")
    adapter = fake_adapter(msgs)
    for anchor, label in (("msg-3", el.LABEL_SHOULD_ASK), ("msg-4", el.LABEL_SHOULD_NOT_ASK)):
        r = await label_post(adapter, {
            "_esc_label": label, "_esc_target": "msg-2", "_esc_anchor": anchor,
            "_esc_cause": el.CAUSE_HUMAN_ONLY if label == el.LABEL_SHOULD_ASK else el.CAUSE_DISCRETION,
        })
        assert r.status_code == 303, r.text
    [h1] = await events(isolated_label_store, "msg-2", "msg-3")
    [h2] = await events(isolated_label_store, "msg-2", "msg-4")
    assert (h1["label"], h1["route_at_save"]) == (el.LABEL_SHOULD_ASK, el.ROUTE_HUMAN_GATE)
    assert (h2["label"], h2["route_at_save"]) == (el.LABEL_SHOULD_NOT_ASK, "no_progress")
    rows = await export_rows()
    assert sorted(r["route"] for r in rows) == ["human_gate", "no_progress"]


@pytest.mark.asyncio
async def test_invalid_pairs_are_rejected(isolated_material_store, isolated_label_store):
    msgs = [
        m("msg-1", "Bohr", "x\n\nNEXT: Einstein"),
        m("msg-2", "human", "割り込み"),
        m("msg-3", "pr-gate-relay", STAND_DOWN),
    ]
    await put_material(isolated_material_store, "msg-3", stop_reason="human")
    # 間に人の返信 → _target_for_anchor(msg-3) は None
    r = await label_post(fake_adapter(msgs), {
        "_esc_label": el.LABEL_SHOULD_ASK, "_esc_target": "msg-1", "_esc_anchor": "msg-3",
    })
    assert r.status_code == 400
    assert await events(isolated_label_store, "msg-1", "msg-3") == []


@pytest.mark.asyncio
async def test_anchor_not_in_candidates_is_rejected(isolated_label_store):
    """heads にも今の材料にも無い anchor は使えない (材料が無いスレッド)。"""
    r = await label_post(fake_adapter(relay_shape()), {
        "_esc_label": el.LABEL_SHOULD_ASK, "_esc_target": "msg-2", "_esc_anchor": "msg-3",
    })
    assert r.status_code == 400
    assert await events(isolated_label_store, "msg-2", "msg-3") == []


def test_verify_fallback_unverifiable_when_anchor_outside_window():
    msgs = [m("msg-2", "Heisenberg", "x\n\nNEXT: pr-review a#1")]
    verdict, _, _ = el._verify_label_event(
        msgs, {"msg_count": 10}, "msg-2", "msg-3", AUTHORS, {"msg-3"}
    )
    assert verdict == el.VERIFY_UNVERIFIABLE
    verdict, _, _ = el._verify_label_event(msgs, {"msg_count": 1}, "msg-2", "msg-3", AUTHORS, {"msg-3"})
    assert verdict == el.VERIFY_REJECTED


@pytest.mark.asyncio
async def test_unput_explicit_next_human_tail_still_saves(isolated_material_store, isolated_label_store):
    """Obj-2-1: 材料 H1、末尾 H2 が NEXT: human でまだ PUT されていない。"""
    msgs = relay_shape() + [m("msg-4", "human", "A"), esc("msg-5")]
    await put_material(isolated_material_store, "msg-3", stop_reason="human")
    r = await label_post(fake_adapter(msgs), {
        "_esc_label": el.LABEL_BORDERLINE, "_esc_target": "msg-5", "_esc_anchor": "msg-5",
    })
    assert r.status_code == 303, r.text
    [row] = await events(isolated_label_store, "msg-5")
    assert row["route_at_save"] == el.ROUTE_NEXT_HUMAN
    assert row["snapshot_source"] == el.SNAPSHOT_MISMATCH


# ===========================================================================
# 経路 (規則 1〜7、Obj-2-2)
# ===========================================================================


def test_route_rules_table():
    cases = [
        (None, el.ROUTE_UNRECORDED),
        ({}, el.ROUTE_UNRECORDED),
        ({"protocol_violation": True, "parked_lane": "merge_wait", "stop_reason": "human"},
         el.ROUTE_PROTOCOL_VIOLATION),
        ({"parked_lane": "merge_wait", "stop_reason": "human"}, "merge_wait"),
        ({"parked_lane": "operator_work"}, "operator_work"),
        ({"parked_lane": "misroute"}, "misroute"),
        ({"parked_lane": "decision", "stop_reason": "human"}, el.ROUTE_HUMAN_GATE),
        ({"stop_reason": "no_handoff_to_human"}, "absent_next"),
        ({"stop_reason": "no_progress_to_human"}, "no_progress"),
        ({"stop_reason": "self_handoff_to_human"}, "self_handoff"),
        ({"stop_reason": "round_cap"}, "round_cap"),
        ({"stop_reason": "empty_thread"}, "empty_thread"),
        ({"stop_reason": "blocked_on_bad_wake"}, el.ROUTE_OTHER),
        ({"stop_reason": "  "}, el.ROUTE_UNRECORDED),
    ]
    for head_row, want in cases:
        assert el._route_from_head(head_row) == want, head_row
        assert want in el.ROUTE_VALUES
    # 規則 1 は heads より先
    assert el._route_for_event(esc("msg-1"), AUTHORS, {"stop_reason": "round_cap"}) == "next_human"


@pytest.mark.asyncio
async def test_legacy_rows_read_as_next_human(isolated_label_store):
    await isolated_label_store().append({
        "project": PROJECT, "thread_id": THREAD, "target_msg_id": "msg-9",
        "escalated_by": "Bohr", "label": el.LABEL_SHOULD_ASK, "reason_tags": [],
        "snapshot_source": el.SNAPSHOT_ABSENT,
    })
    [row] = await export_rows()
    assert row["route"] == el.ROUTE_NEXT_HUMAN
    assert row["route_at_save"] == el.ROUTE_NEXT_HUMAN
    assert row["anchor_msg_id"] == "msg-9"
    # 新しいイベント key でも同じ履歴として読める
    assert len(await events(isolated_label_store, "msg-9", "msg-9")) == 1


@pytest.mark.asyncio
async def test_route_follows_later_put_of_same_head(isolated_material_store, isolated_label_store):
    msgs = [m("msg-1", "Einstein", "x\n\nNEXT: Bohr"), m("msg-2", "Bohr", "NEXT 行の無い本文")]
    await put_material(isolated_material_store, "msg-2")
    r = await label_post(fake_adapter(msgs), {
        "_esc_label": el.LABEL_SHOULD_NOT_ASK, "_esc_target": "msg-2", "_esc_anchor": "msg-2",
        "_esc_cause": el.CAUSE_DISCRETION,
    })
    assert r.status_code == 303, r.text
    await put_material(isolated_material_store, "msg-2", stop_reason="no_handoff_to_human")
    [row] = await export_rows()
    assert row["route_at_save"] == el.ROUTE_UNRECORDED
    assert row["route"] == "absent_next"
    assert row["route_revised"] is True
    assert (row["heads_revision"], row["heads_row_revision"]) == (1, 2)
    s = (await _request("GET", f"/v1/escalation-labels/summary?project={PROJECT}")).json()
    assert s["by_route"] == {"absent_next": 1}
    assert s["route_revised"] == 1


# ===========================================================================
# Jev のスナップショット (Obj-1-4) と集計の 3 区分
# ===========================================================================


@pytest.mark.asyncio
async def test_past_anchor_jev_restored_from_heads(isolated_material_store, isolated_label_store):
    msgs = relay_shape() + [m("msg-4", "conductor-relay", "again\n\nNEXT: human")]
    await put_material(
        isolated_material_store, "msg-3", stop_reason="human",
        jev={"should_ask_human": 0.9, "rule": "rule_2", "model_version": "mv"},
    )
    await put_material(isolated_material_store, "msg-4", stop_reason="human")
    r = await label_post(fake_adapter(msgs), {
        "_esc_label": el.LABEL_SHOULD_ASK, "_esc_target": "msg-2", "_esc_anchor": "msg-3",
    })
    assert r.status_code == 303, r.text
    [row] = await events(isolated_label_store, "msg-2", "msg-3")
    assert row["snapshot_source"] == el.SNAPSHOT_HEAD
    assert (row["jev_p"], row["jev_rule"], row["jev_model_version"]) == (0.9, "rule_2", "mv")


@pytest.mark.asyncio
async def test_summary_snapshot_three_way_split(isolated_label_store):
    base = {
        "project": PROJECT, "thread_id": THREAD, "escalated_by": "Bohr",
        "label": el.LABEL_SHOULD_ASK, "reason_tags": [],
    }
    store = isolated_label_store()
    await store.append({**base, "target_msg_id": "a", "snapshot_source": el.SNAPSHOT_FRESH, "jev_p": 0.5})
    await store.append({**base, "target_msg_id": "b", "snapshot_source": el.SNAPSHOT_HEAD})
    await store.append({**base, "target_msg_id": "c", "snapshot_source": el.SNAPSHOT_MISMATCH})
    s = (await _request("GET", f"/v1/escalation-labels/summary?project={PROJECT}")).json()
    assert (s["jev_comparable"], s["jev_absent"], s["snapshot_unavailable"]) == (1, 1, 1)
    assert s["by_route"] == {"next_human": 3}
    assert s["by_route_label"] == {"next_human": {el.LABEL_SHOULD_ASK: 3}}
    assert s["by_route_anchor_author"] == {"next_human": {"null": 3}}


# ===========================================================================
# ラベル画面 (付け直し)
# ===========================================================================


@pytest.mark.asyncio
async def test_label_page_offers_choice_when_several_anchors(isolated_material_store):
    msgs = relay_shape() + [m("msg-4", "conductor-relay", "again\n\nNEXT: human")]
    await put_material(isolated_material_store, "msg-3", stop_reason="human")
    await put_material(isolated_material_store, "msg-4", stop_reason="human")
    r = await label_get(fake_adapter(msgs), "?msg=msg-2")
    assert r.status_code == 200
    assert "_esc_label" not in r.text
    assert re.search(r"anchor=msg-3", r.text) and re.search(r"anchor=msg-4", r.text)
    r = await label_get(fake_adapter(msgs), "?msg=msg-2&anchor=msg-3")
    assert 'name="_esc_anchor" value="msg-3"' in r.text


# ===========================================================================
# PR #159 gate round 1: イベントの移動と、ラベル画面の正規化
# ===========================================================================


@pytest.mark.asyncio
async def test_target_moved_when_only_the_anchor_advanced(isolated_material_store, isolated_label_store):
    """Obj-1: 見ていた (msg-2, msg-3) の後に (msg-2, msg-4) の停止が来た。"""
    msgs = relay_shape() + [m("msg-4", "conductor-relay", "again\n\nNEXT: human")]
    await put_material(isolated_material_store, "msg-3", stop_reason="human")
    await put_material(isolated_material_store, "msg-4", stop_reason="human")
    r = await decision_post(fake_adapter(msgs), {
        "_esc_label": el.LABEL_SHOULD_ASK, "_esc_target": "msg-2", "_esc_anchor": "msg-3",
    })
    assert r.status_code == 303, r.text
    [row] = await events(isolated_label_store, "msg-2", "msg-3")
    assert row["target_moved"] is True
    assert await events(isolated_label_store, "msg-2", "msg-4") == []


@pytest.mark.asyncio
async def test_target_not_moved_when_event_is_the_current_one(isolated_material_store, isolated_label_store):
    msgs = relay_shape() + [m("msg-4", "conductor-relay", "again\n\nNEXT: human")]
    await put_material(isolated_material_store, "msg-4", stop_reason="human")
    r = await decision_post(fake_adapter(msgs), {
        "_esc_label": el.LABEL_SHOULD_ASK, "_esc_target": "msg-2", "_esc_anchor": "msg-4",
    })
    assert r.status_code == 303, r.text
    [row] = await events(isolated_label_store, "msg-2", "msg-4")
    assert row["target_moved"] is False


@pytest.mark.asyncio
async def test_explicit_event_anchor_is_normalized_before_movement_check(isolated_material_store, isolated_label_store):
    """明示的な NEXT: human では送られた anchor を見ない (anchor = target) ∴ 移動ではない。"""
    msgs = [esc("msg-10"), m("msg-11", "conductor-relay", "stop\n\nNEXT: human")]
    await put_material(isolated_material_store, "msg-11")
    r = await decision_post(fake_adapter(msgs), {
        "_esc_label": el.LABEL_SHOULD_ASK, "_esc_target": "msg-10", "_esc_anchor": "msg-11",
    })
    assert r.status_code == 303, r.text
    [row] = await events(isolated_label_store, "msg-10")
    assert row["target_moved"] is False


@pytest.mark.asyncio
async def test_label_page_normalizes_explicit_anchor_before_history(isolated_material_store, isolated_label_store):
    """Obj-2: ?msg=msg-10&anchor=msg-11 でも、書くイベント (msg-10, msg-10) の履歴と選択を出す。"""
    msgs = [esc("msg-10"), m("msg-11", "conductor-relay", "stop\n\nNEXT: human")]
    await put_material(isolated_material_store, "msg-11")
    adapter = fake_adapter(msgs)
    r = await label_post(adapter, {
        "_esc_label": el.LABEL_BORDERLINE, "_esc_target": "msg-10", "_esc_anchor": "msg-10",
    })
    assert r.status_code == 303, r.text
    r = await label_get(adapter, "?msg=msg-10&anchor=msg-11")
    assert r.status_code == 200
    html = r.text
    assert 'name="_esc_anchor" value="msg-10"' in html
    assert re.search(
        rf'value="{el.LABEL_BORDERLINE}"\s*checked', html
    ), "current selection must come from the normalized event"
    assert "label-history" in html


# ===========================================================================
# 設計 v5 §C: stalled_after_decide (Obj-4-1〜4-4、Obj-5-1、Obj-5-3)
# ===========================================================================

HUMAN_DECIDE = {"type": "decide", "authenticated_principal": "tailnet:takahito@example"}
STOP_NOTICE = "Conductor stop — no_progress_to_human\n\nNEXT: human"


def decided_then(*after: dict[str, Any]) -> list[dict[str, Any]]:
    return [
        m("msg-1", "Bohr", "案です\n\nNEXT: human"),
        m("msg-2", "Takahito", "A で", **HUMAN_DECIDE),
        *after,
    ]


def stall(msgs, target_id, stop_reason="no_progress_to_human", relay="google:relay@x"):
    target = next(x for x in msgs if x["msg_id"] == target_id)
    return el._stalled_after_decide(
        msgs, target, {"stop_reason": stop_reason}, AUTHORS, relay_principal=relay
    )


def test_human_decide_predicate():
    relay = "google:relay@x"
    ok = m("msg-1", "Takahito", "x", **HUMAN_DECIDE)
    assert el._is_human_decide(ok, AUTHORS, relay)
    google = m("msg-1", "Takahito", "x", type="decide", authenticated_principal="google:t@x")
    assert el._is_human_decide(google, AUTHORS, relay)
    cases = [
        m("msg-1", "Takahito", "x", type="decide", authenticated_principal=relay),
        m("msg-1", "Takahito", "x", type="decide", authenticated_principal=""),
        m("msg-1", "Takahito", "x", type="decide", authenticated_principal="key:abc"),
        m("msg-1", "Takahito", "x", **HUMAN_DECIDE, relay_origin={"persona": "Bohr"}),
        m("msg-1", "Bohr", "x", **HUMAN_DECIDE),
        m("msg-1", "conductor-relay", "x", **HUMAN_DECIDE),
        m("msg-1", "Takahito", "x", type="post",
          authenticated_principal="tailnet:takahito@example"),
    ]
    for msg in cases:
        assert not el._is_human_decide(msg, AUTHORS, relay), msg


def test_stalled_after_decide_table():
    go = m("msg-3", "Einstein", "TIER-C-CHECK: none\nNEXT: Heisenberg")
    msgs = decided_then(go, m("msg-4", "conductor-relay", STOP_NOTICE))
    r = stall(msgs, "msg-3")
    assert (r.decided, r.stalled, r.decide_msg_id, r.next_to) == (True, True, "msg-2", "Heisenberg")
    # 停止の根拠が無い (D0 型 / 正常な受け渡し) → 既決だけ、停止ではない
    for reason in ("human", "", None, "go_gate_to_human"):
        r = stall(msgs, "msg-3", stop_reason=reason)
        assert (r.decided, r.stalled) == (True, False), reason
    # ASK: / TIER-C: がある
    # (round 2 finding 3: 宣言と宛先は正しく、語の表にも当たらない印だけの行)
    for line in ("ASK: A or B", "TIER-C: cost"):
        bad = m("msg-3", "Einstein", f"{line}\nTIER-C-CHECK: none\nNEXT: Heisenberg")
        assert not stall(decided_then(bad), "msg-3").decided, line
    # decide が無い / relay の decide
    assert not stall([go], "msg-3").decided
    relay_decide = [m("msg-2", "Takahito", "A", type="decide",
                      authenticated_principal="google:relay@x"), go]
    assert not stall(relay_decide, "msg-3").decided
    # target が NEXT: human
    assert not stall(decided_then(esc("msg-3")), "msg-3").decided


def test_untagged_choice_addressed_to_human_keeps_normal_card():
    # Obj-4-2: 人への選択の節が role 宛ての投稿にある
    body = (
        "Takahito さんに決めていただきたい点が残っています。A と B のどちらを採用しますか。\n\n"
        "Heisenberg はそれまで両案の差分を確認してください。\n\nNEXT: Heisenberg"
    )
    msgs = decided_then(m("msg-3", "Einstein", body))
    assert not stall(msgs, "msg-3").decided
    # 同じ節が NEXT: human で終わる投稿にある
    msgs = decided_then(m("msg-3", "Einstein", body.replace("NEXT: Heisenberg", "NEXT: human")))
    assert not stall(msgs, "msg-3").decided


def test_untagged_choice_addressed_to_role_keeps_normal_card():
    # Obj-4-2: role 宛ての選択の節も、誰への問いかを本文から確定できないので通常
    body = (
        "Heisenberg、実装は A と B のどちらの方式で進めますか。"
        "\n\nTIER-C-CHECK: none\nNEXT: Heisenberg"
    )
    msgs = decided_then(m("msg-3", "Einstein", body), m("msg-4", "conductor-relay", STOP_NOTICE))
    r = stall(msgs, "msg-3")
    assert (r.decided, r.stalled) == (False, False)


def test_stop_notice_between_decide_and_target_keeps_normal_card():
    # Obj-5-1: 途中の round_cap 通知 (NEXT: human) は作者より先に除外する
    msgs = decided_then(
        m("msg-3", "conductor-relay", "Conductor stop — round_cap\n\nNEXT: human"),
        m("msg-4", "Bohr", "TIER-C-CHECK: none\nNEXT: Heisenberg"),
        m("msg-5", "conductor-relay", STOP_NOTICE),
    )
    assert not stall(msgs, "msg-4").decided
    # 途中のシステム投稿が NEXT: human でなければ通る
    msgs[2] = m("msg-3", "pr-gate-relay", "VERDICT: APPROVE\n\nNEXT: Bohr")
    assert stall(msgs, "msg-4").stalled


def test_route_rules_include_go_gate_and_stall():
    assert el._route_from_head({"stop_reason": "go_gate_to_human"}) == "go_gate_to_human"
    assert {"go_gate_to_human", "stalled_after_decide"} <= el.ROUTE_VALUES
    assert el._route_with_stall("no_progress", True, {"stop_reason": "no_progress_to_human"}) == (
        "stalled_after_decide"
    )
    assert el._route_with_stall("go_gate_to_human", True, {"stop_reason": "go_gate_to_human"}) == (
        "go_gate_to_human"
    )
    assert el._route_with_stall("no_progress", False, {"stop_reason": "no_progress_to_human"}) == (
        "no_progress"
    )
    assert el._route_with_stall("next_human", True, {"stop_reason": "round_cap"}) == "next_human"


def stalled_thread() -> list[dict[str, Any]]:
    return decided_then(
        m("msg-3", "Einstein", "TIER-C-CHECK: none\nNEXT: Heisenberg"),
        m("msg-4", "conductor-relay", STOP_NOTICE),
    )


@pytest.mark.asyncio
async def test_stalled_route_saved_and_summarised(
    isolated_material_store, isolated_label_store, monkeypatch
):
    monkeypatch.setattr(el, "_relay_principal", lambda: "google:relay@x")
    await put_material(isolated_material_store, "msg-4", stop_reason="no_progress_to_human")
    r = await label_post(fake_adapter(stalled_thread()), {
        "_esc_label": el.LABEL_SHOULD_NOT_ASK, "_esc_target": "msg-3", "_esc_anchor": "msg-4",
        "_esc_cause": el.CAUSE_DISCRETION,
    })
    assert r.status_code == 303, r.text
    [row] = await export_rows()
    assert row["route_at_save"] == "stalled_after_decide"
    assert row["route_detail"]["stalled_after_decide"] is True
    assert row["route"] == "stalled_after_decide"
    s = (await _request("GET", f"/v1/escalation-labels/summary?project={PROJECT}")).json()
    assert s["by_route"] == {"stalled_after_decide": 1}


@pytest.mark.asyncio
async def test_stalled_route_yields_to_later_go_gate_put(
    isolated_material_store, isolated_label_store, monkeypatch
):
    # Obj-4-1: 保存後に同じ head が go_gate_to_human で再 PUT される → 集計は直る
    monkeypatch.setattr(el, "_relay_principal", lambda: "google:relay@x")
    await put_material(isolated_material_store, "msg-4", stop_reason="no_progress_to_human")
    r = await label_post(fake_adapter(stalled_thread()), {
        "_esc_label": el.LABEL_SHOULD_NOT_ASK, "_esc_target": "msg-3", "_esc_anchor": "msg-4",
        "_esc_cause": el.CAUSE_DISCRETION,
    })
    assert r.status_code == 303, r.text
    await put_material(isolated_material_store, "msg-4", stop_reason="go_gate_to_human")
    [row] = await export_rows()
    assert row["route_at_save"] == "stalled_after_decide"
    assert row["route"] == "go_gate_to_human"
    assert row["route_revised"] is True
    s = (await _request("GET", f"/v1/escalation-labels/summary?project={PROJECT}")).json()
    assert s["by_route"] == {"go_gate_to_human": 1}


async def put_with_options(store_factory, head: str, **kw: Any) -> None:
    await store_factory().put_material(
        project=PROJECT, thread_id=THREAD, head_msg_id=head, signature=None,
        question="q?",
        options=[{"id": "A", "label": "L-A", "gain": "g", "loss": "l"},
                 {"id": "B", "label": "L-B", "gain": "g", "loss": "l"}],
        recommendation=None, recommendation_reason=None, unknowns=None, **kw,
    )


@pytest.mark.asyncio
async def test_stalled_card_hides_choices_and_prefills_next(
    isolated_material_store, isolated_label_store, monkeypatch
):
    from magickit.web import decisions as decisions_web

    async def registered(_messages, _parked):
        return ["Bohr", "Heisenberg"], set(), False

    monkeypatch.setattr(el, "_relay_principal", lambda: "google:relay@x")
    monkeypatch.setattr(decisions_web, "_participant_choices_registered", registered)
    await put_with_options(isolated_material_store, "msg-4", stop_reason="no_progress_to_human")
    r = await page_get(fake_adapter(stalled_thread()))
    assert r.status_code == 200, r.text
    html = r.text
    assert "data-stalled-after-decide" in html
    assert 'class="table table-stack decision-choice-table"' not in html
    assert "直近の決定" in html and "msg-2" in html
    assert 'name="_esc_label"' in html  # ラベル欄は残る
    assert "data-go-gate" not in html
    assert re.search(r'<option value="Heisenberg"[^>]*\bselected\b', html)


@pytest.mark.asyncio
async def test_decided_without_stop_record_only_notes_latest_decide(
    isolated_material_store, isolated_label_store, monkeypatch
):
    monkeypatch.setattr(el, "_relay_principal", lambda: "google:relay@x")
    await put_with_options(isolated_material_store, "msg-4", stop_reason="human")
    html = (await page_get(fake_adapter(stalled_thread()))).text
    assert "data-latest-decide" in html
    assert "data-stalled-after-decide" not in html
    assert 'class="table table-stack decision-choice-table"' in html


@pytest.mark.asyncio
async def test_go_gate_card_keeps_choices_and_shows_marker(
    isolated_material_store, isolated_label_store, monkeypatch
):
    # Obj-4-1: 承認待ちは推定の停止より先。radio は残り、印が出る
    monkeypatch.setattr(el, "_relay_principal", lambda: "google:relay@x")
    await put_with_options(isolated_material_store, "msg-4", stop_reason="go_gate_to_human")
    html = (await page_get(fake_adapter(stalled_thread()))).text
    assert "data-go-gate" in html
    assert "data-stalled-after-decide" not in html
    assert 'class="table table-stack decision-choice-table"' in html


# ===========================================================================
# PR #226 round 1 findings 1〜4
# ===========================================================================

GO_BODY = "TIER-C-CHECK: none\nNEXT: {to}"


def test_unknown_or_malformed_recipient_is_not_a_handoff():
    # finding 1: 宛先は 3 役と照合する
    assert el._role_handoff("x\nNEXT: Heisenberg", AUTHORS) == "Heisenberg"
    assert el._role_handoff("x\nNEXT: heisenberg", AUTHORS) == "heisenberg"
    for to in ("nobody", "unknown", "Heisenberg,", "human"):
        assert el._role_handoff(f"x\nNEXT: {to}", AUTHORS) is None, to
        msgs = decided_then(
            m("msg-3", "Einstein", GO_BODY.format(to=to)),
            m("msg-4", "conductor-relay", STOP_NOTICE),
        )
        r = stall(msgs, "msg-3", stop_reason="round_cap")
        assert (r.decided, r.stalled) == (False, False), to


def test_imperative_human_request_without_question_mark_keeps_normal_card():
    # finding 2: 疑問符の無い依頼。TIER-C-CHECK: none があっても通常カード
    for body in (
        "Takahitoさん、A案かB案かご指定ください。\nHeisenbergは両案の差分を確認してください。"
        "\n\nNEXT: Heisenberg",
        "Takahitoさん、A案かB案かご指定ください。\nHeisenbergは両案の差分を確認してください。"
        "\n\nTIER-C-CHECK: none\nNEXT: Heisenberg",
        "A 案でお願いします\n\nTIER-C-CHECK: none\nNEXT: Heisenberg",
        "Please pick A or B.\n\nTIER-C-CHECK: none\nNEXT: Heisenberg",
    ):
        msgs = decided_then(m("msg-3", "Einstein", body), m("msg-4", "conductor-relay", STOP_NOTICE))
        assert not stall(msgs, "msg-3").decided, body


def test_role_post_without_no_question_declaration_keeps_normal_card():
    # finding 2 fix_cut: 自由記述の role 投稿は TIER-C-CHECK: none の宣言が要る
    msgs = decided_then(
        m("msg-3", "Einstein", "異議なし、実装へ\n\nNEXT: Heisenberg"),
        m("msg-4", "conductor-relay", STOP_NOTICE),
    )
    assert not stall(msgs, "msg-3").decided
    msgs[2] = m(
        "msg-3", "Einstein", "\n" + GO_BODY.format(to="Heisenberg") + "\n\n<!-- source: x -->"
    )
    assert stall(msgs, "msg-3").stalled


def test_relay_lookup_failure_declines_stall(monkeypatch):
    # finding 3: 設定を読めないときは relay の decide を除外できない ∴ 判定しない
    import magickit.config as config

    def boom():
        raise RuntimeError("settings unavailable")

    monkeypatch.setattr(config, "get_settings", boom)
    assert el._relay_principal() is None
    go = m("msg-3", "Einstein", GO_BODY.format(to="Heisenberg"))
    relay_decide = [
        m("msg-2", "Takahito", "A", type="decide", authenticated_principal="google:relay@x"),
        go,
        m("msg-4", "conductor-relay", STOP_NOTICE),
    ]
    target = relay_decide[1]
    r = el._stalled_after_decide(relay_decide, target, {"stop_reason": "round_cap"}, AUTHORS)
    assert (r.decided, r.stalled) == (False, False)
    # 人の decide でも、読めなければ判定しない (fail-closed)
    msgs = decided_then(go, m("msg-4", "conductor-relay", STOP_NOTICE))
    r = el._stalled_after_decide(msgs, msgs[2], {"stop_reason": "round_cap"}, AUTHORS)
    assert (r.decided, r.stalled) == (False, False)
    # 読めた空の設定は判定する
    r = el._stalled_after_decide(
        msgs, msgs[2], {"stop_reason": "round_cap"}, AUTHORS, relay_principal=""
    )
    assert (r.decided, r.stalled) == (True, True)


def test_stop_evidence_predicate():
    # finding 4: 表示と route の再計算が同じ判定を使う
    for reason in ("no_progress_to_human", "round_cap"):
        assert el._has_stop_evidence({"stop_reason": reason})
        assert el._route_with_stall("x", True, {"stop_reason": reason}) == el.ROUTE_STALLED_AFTER_DECIDE
    for row in (None, {}, {"stop_reason": None}, {"stop_reason": ["round_cap"]},
                {"stop_reason": "go_gate_to_human"}, {"stop_reason": "human"}, "round_cap"):
        assert not el._has_stop_evidence(row), row
        assert el._route_with_stall("x", True, row) == "x", row


# ===========================================================================
# PR #226 round 2 findings 1〜3
# ===========================================================================


def test_role_post_with_any_prose_keeps_normal_card():
    # finding 2 fix_cut: 宣言があっても、自由記述の行が 1 行でもあれば通常カード
    for body in (
        "Takahito, pick A or B.\n\nTIER-C-CHECK: none\nNEXT: Heisenberg",
        "Takahito、A か B を。\n\nTIER-C-CHECK: none\nNEXT: Heisenberg",
        "異議なし、実装へ\n\nTIER-C-CHECK: none\nNEXT: Heisenberg",
        "TIER-C-CHECK: none\nTakahito, pick A or B.\nNEXT: Heisenberg",
    ):
        msgs = decided_then(m("msg-3", "Einstein", body), m("msg-4", "conductor-relay", STOP_NOTICE))
        r = stall(msgs, "msg-3", stop_reason="round_cap")
        assert (r.decided, r.stalled) == (False, False), body


def test_structured_question_marker_with_declaration_keeps_normal_card():
    # finding 3: 印の行だけで判定が偽になる (宣言・宛先は正しい)
    ok = decided_then(m("msg-3", "Einstein", GO_BODY.format(to="Heisenberg")),
                      m("msg-4", "conductor-relay", STOP_NOTICE))
    assert stall(ok, "msg-3").stalled
    for line in ("ASK: A or B", "TIER-C: cost"):
        msgs = decided_then(
            m("msg-3", "Einstein", f"{line}\nTIER-C-CHECK: none\nNEXT: Heisenberg"),
            m("msg-4", "conductor-relay", STOP_NOTICE),
        )
        assert not stall(msgs, "msg-3").decided, line


@pytest.mark.asyncio
async def test_stop_card_prefills_lowercase_handoff(
    isolated_material_store, isolated_label_store, monkeypatch
):
    # finding 1: NEXT: heisenberg は登録された綴り Heisenberg に解決して入れる
    from magickit.web import decisions as decisions_web

    async def registered(_messages, _parked):
        return ["Bohr", "Heisenberg"], set(), False

    monkeypatch.setattr(el, "_relay_principal", lambda: "google:relay@x")
    monkeypatch.setattr(decisions_web, "_participant_choices_registered", registered)
    await put_with_options(isolated_material_store, "msg-4", stop_reason="no_progress_to_human")
    thread = decided_then(
        m("msg-3", "Einstein", GO_BODY.format(to="heisenberg")),
        m("msg-4", "conductor-relay", STOP_NOTICE),
    )
    html = (await page_get(fake_adapter(thread))).text
    assert "data-stalled-after-decide" in html
    assert 'class="table table-stack decision-choice-table"' not in html
    assert re.search(r'<option value="Heisenberg"[^>]*\bselected\b', html)


async def test_stop_card_ambiguous_casefold_recipient_keeps_original_selection(
    isolated_material_store, isolated_label_store, monkeypatch
):
    # round 3 finding 1: 大文字小文字を無視すると 2 人に当たる宛先は入れない。
    # 一意でないときは、停止でない普通のカードと同じ宛先の選択のままにする。
    from magickit.web import decisions as decisions_web

    async def registered(_messages, _parked):
        return ["Bohr", "Heisenberg", "HEISENBERG"], set(), False

    monkeypatch.setattr(el, "_relay_principal", lambda: "google:relay@x")
    monkeypatch.setattr(decisions_web, "_participant_choices_registered", registered)
    thread = decided_then(
        m("msg-3", "Einstein", GO_BODY.format(to="heisenberg")),
        m("msg-4", "conductor-relay", STOP_NOTICE),
    )

    def selected(html):
        return re.findall(r'<option value="([^"]*)"[^>]*\bselected\b', html)

    # 基準: 停止の根拠が無い (stop_reason が human) ので、停止カードではない
    await put_with_options(isolated_material_store, "msg-4", stop_reason="human")
    baseline = (await page_get(fake_adapter(thread))).text
    assert "data-stalled-after-decide" not in baseline

    await put_with_options(isolated_material_store, "msg-4", stop_reason="no_progress_to_human")
    html = (await page_get(fake_adapter(thread))).text
    assert "data-stalled-after-decide" in html
    assert selected(html) == selected(baseline)
    assert not re.search(r'<option value="Heisenberg"[^>]*\bselected\b', html)
    assert not re.search(r'<option value="HEISENBERG"[^>]*\bselected\b', html)
