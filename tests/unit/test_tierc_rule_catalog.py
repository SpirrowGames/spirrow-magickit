"""判断ページのラベル欄を六ヶ条に揃える — T-decision-label-form-missing-article-6.

正本は Bohr の rev.3 (msg-2064) に rev.3.1 (msg-2066) の文言修正を重ねたもの。
Einstein の go は msg-2067 (objections なし)。

- 受け取り: 判断材料の PUT の optional ``rules=[{id, text}]`` (Obj-1-4 の検証、
  Obj-1-3 の 409)。
- 表示: 判断材料の ``rules_hash`` と一致する一覧があれば catalog の欄、それ
  以外は凍結した ``LEGACY_RULE_TAGS`` の欄 (Obj-2-1 cut)。
- ``should_ask`` で整合とみなすのは表示した欄の id と、今のラベルにすでに
  ある条のタグだけ (Obj-1-5)。
"""

from __future__ import annotations

import re
from typing import Any
from unittest.mock import patch

import httpx
import pytest

from magickit.config import Settings
from magickit.core.decision_materials import RuleCatalogConflict
from magickit.main import create_app
from magickit.mcp.tools import chatroom as chatroom_tools
from magickit.web import escalation_labels as el
from tests.unit.test_escalation_labels import (
    AUTHORS,
    PROJECT,
    THREAD,
    esc,
    fake_adapter,
    history,
    label_get,
    label_post,
    m,
    page_get,
    put_material,
)

SIX = [
    {"id": "rule_1", "text": "予算・コストの変更。新しい外部サービスの契約など。"},
    {"id": "rule_2", "text": "人とエージェントの判断が割れたときの裁定。"},
    {"id": "rule_3", "text": "目標・受け入れ基準の追加・削除・変更。"},
    {"id": "rule_4", "text": "取り消せない操作。データ削除や公開。"},
    {"id": "rule_5", "text": "履歴の書き換え。"},
    {"id": "rule_6", "text": "セキュリティ上の信頼境界を広げる・緩める変更の承認。権限の範囲が増えるもの。"},
]
FIVE_H1 = [
    {"id": f"rule_{n}", "text": f"旧版 H1 の第 {n} 条の本文。二文目。"} for n in range(1, 6)
]


@pytest.fixture(autouse=True)
def _configured():
    chatroom_tools.configure(Settings())
    yield
    chatroom_tools._settings = None


@pytest.fixture(autouse=True)
def _authors(monkeypatch):
    monkeypatch.setattr(el, "_label_authors", lambda: AUTHORS)


async def _put(path: str, body: Any) -> httpx.Response:
    app = create_app()
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://testserver"
    ) as client:
        return await client.put(path, json=body)


def _url(thread: str = THREAD) -> str:
    return f"/v1/decisions/{PROJECT}/{thread}/material"


def _body(**kw: Any) -> dict[str, Any]:
    return {"head_msg_id": "msg-2", "question": "q?", **kw}


def _rule_checkboxes(html: str) -> list[str]:
    return re.findall(r'name="_esc_tags" value="(rule_\d+)"', html)


# ===========================================================================
# 受け取り (PUT)
# ===========================================================================


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "rules",
    [
        [{"id": "rule_1"}],
        [{"id": "rule_1", "text": None}],
        [{"id": "rule_1", "text": ""}],
        [{"id": "rule_1", "text": "   \n"}],
        [{"id": "rule_1", "text": 7}],
        ["rule_1"],
        [{"id": "rule_0", "text": "x"}],
        [{"id": "Rule_1", "text": "x"}],
        [{"id": "rule_1\n", "text": "x"}],
        [{"id": 1, "text": "x"}],
        [{"id": "rule_1", "text": "x"}, {"id": "rule_1", "text": "y"}],
        [],
        [{"id": f"rule_{n}", "text": "x"} for n in range(1, 52)],
        [{"id": "rule_1", "text": "x" * 4001}],
        {"id": "rule_1", "text": "x"},
    ],
)
async def test_put_rejects_malformed_rules(rules, isolated_material_store):
    r = await _put(_url(), _body(rules_hash="h", rules=rules))
    assert r.status_code == 400, r.text
    assert r.json()["error_type"] == "InvalidMaterialPayload"
    assert await isolated_material_store().get_material(project=PROJECT, thread_id=THREAD) is None
    assert await isolated_material_store().get_rule_catalog("h") is None


@pytest.mark.asyncio
async def test_put_rules_without_rules_hash_is_400(isolated_material_store):
    for body in (_body(rules=SIX), _body(rules_hash="", rules=SIX)):
        r = await _put(_url(), body)
        assert r.status_code == 400, r.text
    assert await isolated_material_store().get_material(project=PROJECT, thread_id=THREAD) is None


@pytest.mark.asyncio
async def test_put_accepts_limits_and_drops_unknown_rule_keys(isolated_material_store):
    rules = [{"id": f"rule_{n}", "text": "x" * 4000, "extra": 1} for n in range(1, 51)]
    r = await _put(_url(), _body(rules_hash="h50", rules=rules))
    assert r.status_code == 200, r.text
    stored = await isolated_material_store().get_rule_catalog("h50")
    assert stored is not None and len(stored) == 50
    assert all(set(rule) == {"id", "text"} for rule in stored)


@pytest.mark.asyncio
async def test_put_without_rules_still_works(isolated_material_store):
    r = await _put(_url(), _body(rules_hash="h"))
    assert r.status_code == 200, r.text
    material = await isolated_material_store().get_material(project=PROJECT, thread_id=THREAD)
    assert material["rules_hash"] == "h"
    assert await isolated_material_store().get_rule_catalog("h") is None


@pytest.mark.asyncio
async def test_put_tolerates_unknown_top_level_key(isolated_material_store):
    """未知のトップレベルキーで判断材料の PUT が 400 にならない (msg-2066)。

    今後の未知キー許容を守るテスト。本番に入っている旧版の互換性の証拠では
    ない (それは PR 本文のコミット照合で別に示す)。
    """
    r = await _put(_url(), _body(rules_future=[{"id": "rule_7"}]))
    assert r.status_code == 200, r.text
    material = await isolated_material_store().get_material(project=PROJECT, thread_id=THREAD)
    assert material is not None and material["head_msg_id"] == "msg-2"


@pytest.mark.asyncio
async def test_same_hash_same_rules_is_noop(isolated_material_store):
    r1 = await _put(_url(), _body(rules_hash="h6", rules=SIX))
    assert r1.status_code == 200
    # 未知キー・dict のキー順が違っても内容は同じ
    again = [{"text": r["text"], "id": r["id"], "note": "x"} for r in SIX]
    r2 = await _put(_url("T-other"), _body(rules_hash="h6", rules=again))
    assert r2.status_code == 200, r2.text
    assert await isolated_material_store().get_rule_catalog("h6") == SIX


@pytest.mark.asyncio
async def test_conflicting_catalog_rolls_back_material(isolated_material_store):
    """同じ hash に違う一覧 → 409、判断材料も書かない (msg-2062 Obj-1-3)。"""
    assert (await _put(_url(), _body(rules_hash="h6", rules=SIX))).status_code == 200
    changed = [dict(r) for r in SIX]
    changed[1]["text"] = "意味の変わった第 2 条。"
    r = await _put(_url("T-other"), {"head_msg_id": "msg-9", "rules_hash": "h6", "rules": changed})
    assert r.status_code == 409, r.text
    assert r.json()["error_type"] == "RuleCatalogConflict"
    assert r.json()["details"]["rules_hash"] == "h6"
    store = isolated_material_store()
    assert await store.get_material(project=PROJECT, thread_id="T-other") is None
    assert await store.get_rule_catalog("h6") == SIX
    # 既にある判断材料を上書きしようとした場合も、前の行が残る
    r = await _put(_url(), {"head_msg_id": "msg-99", "rules_hash": "h6", "rules": changed})
    assert r.status_code == 409
    material = await store.get_material(project=PROJECT, thread_id=THREAD)
    assert material["head_msg_id"] == "msg-2"


@pytest.mark.asyncio
async def test_store_raises_conflict_directly(isolated_material_store):
    store = isolated_material_store()
    await put_material(isolated_material_store, "msg-2", rules_hash="h", rules=SIX)
    with pytest.raises(RuleCatalogConflict):
        await put_material(isolated_material_store, "msg-3", rules_hash="h", rules=FIVE_H1)
    material = await store.get_material(project=PROJECT, thread_id=THREAD)
    assert material["head_msg_id"] == "msg-2"


# ===========================================================================
# 表示 (catalog / legacy)
# ===========================================================================


def test_not_in_rules_wording():
    assert dict(el.TAGS_SHOULD_NOT_ASK)["not_in_rules"] == "どの条にも当たらない"


@pytest.mark.asyncio
async def test_six_article_catalog_renders_rule_6(isolated_material_store):
    await put_material(isolated_material_store, "msg-2", rules_hash="H2", rules=SIX)
    r = await page_get(fake_adapter([m("msg-1", "Bohr", "x\n\nNEXT: Einstein"), esc("msg-2")]))
    assert r.status_code == 200
    assert _rule_checkboxes(r.text) == [f"rule_{n}" for n in range(1, 7)]
    assert "第 6 条 — セキュリティ上の信頼境界を広げる・緩める変更の承認。" in r.text
    # 全文は title 属性
    assert f'title="{SIX[5]["text"]}"' in r.text
    assert el.LEGACY_RULES_NOTICE not in r.text
    assert "どの条にも当たらない" in r.text


def test_rule_summary_cuts_first_sentence_at_40():
    assert el._rule_summary("一文目。二文目。") == "一文目。"
    assert el._rule_summary("改行まで\n次の行") == "改行まで"
    assert el._rule_summary("あ" * 41) == "あ" * 40 + "…"
    assert el._rule_summary("あ" * 40) == "あ" * 40


@pytest.mark.asyncio
async def test_material_hash_selects_its_own_catalog_even_when_not_fresh(isolated_material_store):
    """H1 と H2 の一覧があるとき、H1 の材料には H1 の説明 (fresh でなくても)。"""
    await put_material(isolated_material_store, "msg-x", rules_hash="H2", rules=SIX)
    await put_material(isolated_material_store, "msg-1", rules_hash="H1", rules=FIVE_H1)
    # 材料の head は msg-1、スレッドの末尾は msg-2 → fresh ではない
    msgs = [m("msg-1", "Bohr", "x\n\nNEXT: Einstein"), esc("msg-2")]
    r = await page_get(fake_adapter(msgs))
    assert r.status_code == 200
    assert "旧版 H1 の第 1 条の本文。" in r.text
    assert "セキュリティ上の信頼境界" not in r.text
    assert _rule_checkboxes(r.text) == [f"rule_{n}" for n in range(1, 6)]


@pytest.mark.asyncio
async def test_unmatched_hash_is_legacy_and_never_shows_other_version(isolated_material_store):
    """H2 の一覧を受け取った後でも、一覧の無い H1 の材料は legacy。"""
    await put_material(isolated_material_store, "msg-x", rules_hash="H2", rules=SIX)
    await put_material(isolated_material_store, "msg-2", rules_hash="H1")
    r = await page_get(fake_adapter([esc("msg-2")]))
    assert r.status_code == 200
    assert _rule_checkboxes(r.text) == [f"rule_{n}" for n in range(1, 6)]
    assert "セキュリティ上の信頼境界" not in r.text
    assert el.LEGACY_RULES_NOTICE in r.text


@pytest.mark.asyncio
async def test_material_without_hash_is_legacy(isolated_material_store):
    await put_material(isolated_material_store, "msg-x", rules_hash="H2", rules=SIX)
    await put_material(isolated_material_store, "msg-2")
    r = await page_get(fake_adapter([esc("msg-2")]))
    assert _rule_checkboxes(r.text) == [f"rule_{n}" for n in range(1, 6)]
    assert "セキュリティ上の信頼境界" not in r.text
    assert el.LEGACY_RULES_NOTICE in r.text


@pytest.mark.asyncio
async def test_no_material_is_legacy(isolated_material_store):
    # 一覧は別スレッドの材料で届いている。このスレッドには材料が無い
    await isolated_material_store().put_material(
        project=PROJECT, thread_id="T-other", head_msg_id="msg-x", signature=None,
        question=None, rules_hash="H2", rules=SIX, options=None, recommendation=None,
        recommendation_reason=None, unknowns=None,
    )
    assert await el._rule_catalog_for(None) == (el.RULES_LEGACY, None)
    r = await page_get(fake_adapter([esc("msg-2")]))
    assert _rule_checkboxes(r.text) == [f"rule_{n}" for n in range(1, 6)]
    assert el.LEGACY_RULES_NOTICE in r.text


@pytest.mark.asyncio
async def test_catalog_read_failure_falls_back_to_legacy():
    class Boom:
        async def get_rule_catalog(self, rules_hash):
            raise RuntimeError("db down")

    with patch.object(el.decisions_module, "_get_material_store", return_value=Boom()):
        assert await el._rule_catalog_for({"rules_hash": "H"}) == (el.RULES_LEGACY, None)


@pytest.mark.asyncio
async def test_old_tag_absent_from_catalog_stays_checked(isolated_label_store, isolated_material_store):
    """今のラベルにある、表示中の欄に無い条のタグはチェック済みのまま描く。"""
    await put_material(isolated_material_store, "msg-2", rules_hash="H1", rules=FIVE_H1)
    await isolated_label_store().append({
        "project": PROJECT, "thread_id": THREAD, "target_msg_id": "msg-2",
        "escalated_by": "Einstein", "label": el.LABEL_SHOULD_ASK,
        "reason_tags": ["rule_2", "rule_7"], "note": "", "snapshot_source": el.SNAPSHOT_ABSENT,
    })
    r = await page_get(fake_adapter([esc("msg-2")]))
    assert re.search(r'value="rule_7"\s+checked', r.text)
    assert re.search(r'value="rule_2"\s+checked', r.text)
    assert "第 7 条（この版の条文には無い）" in r.text
    # legacy (一覧が無い) では添え書きが変わる
    await put_material(isolated_material_store, "msg-2", rules_hash="H9")
    r = await page_get(fake_adapter([esc("msg-2")]))
    assert re.search(r'value="rule_7"\s+checked', r.text)
    assert "第 7 条（条文未受信）" in r.text


@pytest.mark.asyncio
async def test_label_page_uses_catalog(isolated_material_store):
    await put_material(isolated_material_store, "msg-2", rules_hash="H2", rules=SIX)
    r = await label_get(fake_adapter([esc("msg-2")]), "?msg=msg-2")
    assert r.status_code == 200
    assert _rule_checkboxes(r.text) == [f"rule_{n}" for n in range(1, 7)]


# ===========================================================================
# 整合 (_tags_mismatch) — 書き込み時
# ===========================================================================


async def _label(label: str, tags: list[str]) -> httpx.Response:
    form = {"_esc_label": label, "_esc_tags": tags, "_esc_target": "msg-2"}
    return await label_post(fake_adapter([esc("msg-2")]), form)


@pytest.mark.asyncio
async def test_rule_6_mismatch_under_legacy_ok_under_catalog(isolated_label_store, isolated_material_store):
    await put_material(isolated_material_store, "msg-2", rules_hash="H1")
    assert (await _label(el.LABEL_SHOULD_ASK, ["rule_6"])).status_code == 303
    assert (await history(isolated_label_store, "msg-2"))[-1]["tags_mismatch"] is True
    await put_material(isolated_material_store, "msg-2", rules_hash="H2", rules=SIX)
    assert (await _label(el.LABEL_SHOULD_ASK, ["rule_1", "rule_6"])).status_code == 303
    assert (await history(isolated_label_store, "msg-2"))[-1]["tags_mismatch"] is False


@pytest.mark.asyncio
async def test_rule_999_is_mismatch(isolated_label_store, isolated_material_store):
    await put_material(isolated_material_store, "msg-2", rules_hash="H2", rules=SIX)
    assert (await _label(el.LABEL_SHOULD_ASK, ["rule_999"])).status_code == 303
    assert (await history(isolated_label_store, "msg-2"))[-1]["tags_mismatch"] is True


@pytest.mark.asyncio
async def test_existing_old_tag_is_not_mismatch(isolated_label_store, isolated_material_store):
    """今のラベルにすでにある旧タグは、表示中の欄に無くても整合 (Obj-1-5 (ii))。"""
    await put_material(isolated_material_store, "msg-2", rules_hash="H1", rules=FIVE_H1)
    await isolated_label_store().append({
        "project": PROJECT, "thread_id": THREAD, "target_msg_id": "msg-2",
        "escalated_by": "Einstein", "label": el.LABEL_SHOULD_ASK,
        "reason_tags": ["rule_7"], "note": "", "snapshot_source": el.SNAPSHOT_ABSENT,
    })
    r = await _label(el.LABEL_SHOULD_ASK, ["rule_7", "rule_1"])
    assert r.status_code == 303
    assert (await history(isolated_label_store, "msg-2"))[-1]["tags_mismatch"] is False


def test_allowed_rule_ids_exact_sets():
    legacy = el._allowed_rule_ids(el.RULES_LEGACY, None, None)
    assert legacy == frozenset(f"rule_{n}" for n in range(1, 6))
    catalog = el._allowed_rule_ids(el.RULES_CATALOG, SIX, {"reason_tags": ["rule_9", "other"]})
    assert catalog == frozenset({*(f"rule_{n}" for n in range(1, 7)), "rule_9"})


def test_legacy_rule_tags_frozen():
    assert el.LEGACY_RULE_TAGS == tuple((f"rule_{n}", f"第 {n} 条") for n in range(1, 6))
    assert not hasattr(el, "TAGS_SHOULD_ASK")
