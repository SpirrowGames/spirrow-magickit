"""当たる条の欄の導出 (store を引かない純粋関数)。

spirrow-magickit ``T-decision-material-readonly-tool`` §3 (設計 rev.6 の
D-3''' 「Sharing the derivation」、spirrow-mindwire msg-11695)。

``web.escalation_labels._rule_catalog_for`` は、

1. store から条文一覧を引く (lookup)、
2. 引いた一覧 (または無し) から欄を決める (この関数)、

の 2 段に分かれている。ラベル欄と ``decision_material_facts`` ツールは、
どちらも 2 をここで呼ぶ。同じ一覧からは同じ欄が出ることを、
``tests/unit/test_decision_material_facts.py::test_parity_with_page_checkboxes``
が描画した HTML の checkbox ``value`` と突き合わせて固定している。
"""

from __future__ import annotations

from typing import Any, NamedTuple

#: 欄の種類。
RULES_CATALOG = "catalog"
RULES_LEGACY = "legacy"

#: R2: ``should_ask`` のときの理由タグ (当たる条) — **互換表示専用**。
#:
#: 一覧が届く前の判断材料のためだけの互換表示。増やさない・変えない
#: (T-decision-label-form-missing-article-6 rev.3 §A-4)。条文への追従は
#: catalog の欄 (mindwire が判断材料と一緒に送る条文一覧) だけが受け持つ。
#: これは、判断材料に対応する条文一覧を取得できないとき (材料が無い / hash
#: が無い / その hash の一覧が届いていない) に、それまで選べた
#: ``rule_1``〜``rule_5`` を選べなくしないためだけに残す。
LEGACY_RULE_TAGS: tuple[tuple[str, str], ...] = (
    ("rule_1", "第 1 条"),
    ("rule_2", "第 2 条"),
    ("rule_3", "第 3 条"),
    ("rule_4", "第 4 条"),
    ("rule_5", "第 5 条"),
)


class RuleChoices(NamedTuple):
    """導出した欄。``ids`` は欄に並ぶ条の id (表示順)。"""

    kind: str
    rules: list[dict[str, Any]] | None
    ids: tuple[str, ...]


def derive_rule_choices(catalog: list[dict[str, Any]] | None) -> RuleChoices:
    """条文一覧 (または ``None``) → 当たる条の欄。

    - 空でない一覧: ``catalog`` の欄。id は一覧の順。
    - ``None`` / 空: ``legacy`` の欄 (``rule_1``〜``rule_5``)。現在の版を
      推測して当てはめない。
    """
    if not catalog:
        return RuleChoices(RULES_LEGACY, None, tuple(v for v, _ in LEGACY_RULE_TAGS))
    return RuleChoices(RULES_CATALOG, catalog, tuple(str(r["id"]) for r in catalog))


__all__ = [
    "LEGACY_RULE_TAGS",
    "RULES_CATALOG",
    "RULES_LEGACY",
    "RuleChoices",
    "derive_rule_choices",
]
