"""裁量の判例 — 書く・移す・読む の本体 (B1)。

thread: spirrow-magickit ``T-human-work-labels-and-discretion-precedents``
(Bohr 設計 v1 B-1/B-2/B-3/B-5 msg-2312、v2 の B-1/B-2 改・B-3 改・B-5 改
msg-2314、B1 の指示 msg-2425、Einstein の go msg-2426)。

- :func:`propose` は OAuth 版の MCP の ``precedent_propose`` の本体。順序は
  主体 → 根拠 → 本文の検査 → 追記で、どこで落ちても何も書かない。書けるのは
  ``status=candidate`` だけで、直せるのは current が candidate の判例だけ。
- :func:`transition` は状態を移す操作 (承認・修正して承認・却下・撤回・
  promoted)。B1 ではどの MCP にも出さず、B2 の承認画面 (人の扉) から呼ぶ
  (裁定 2)。上限と ``expected_rev`` の検査は store の ``BEGIN IMMEDIATE`` の中。
- :func:`active` はループ用の MCP の ``precedents_active`` の本体。

ここには画面は無い (承認の画面は B2)。
"""

from __future__ import annotations

import functools
from typing import Any

from magickit.config import get_settings
from magickit.core import discretion_precedents as dp
from magickit.utils.logging import get_logger
from magickit.web import escalation_labels as labels

logger = get_logger(__name__)

ERR_SOURCE = "source_missing"
ERR_STORE = "store"
ERR_PROJECT = "project_invalid"

ERROR_MESSAGES: dict[str, str] = {
    dp.ERR_KIND: "kind は no_ask / ask / no_human_task のどれかです。",
    dp.ERR_NARROWS: (
        "narrows は、no_ask なら rule_2 か none、no_human_task なら rule_4、"
        "ask なら none です。"
    ),
    dp.ERR_PRINCIPLE: f"原則を 1〜{dp.PRINCIPLE_MAX} 字で書いてください。",
    dp.ERR_APPLIES_WHEN: "当たる条件 (applies_when) を空でない項目で 1 つ以上書いてください。",
    dp.ERR_DOES_NOT_APPLY_WHEN: (
        "当たらない条件 (does_not_apply_when) を空でない項目で 1 つ以上書いてください。"
    ),
    dp.ERR_PROJECTS: "projects に具体的な project 名を 1 つ以上書いてください (* は使えません)。",
    dp.ERR_NOT_FOUND: "その判例 ID はありません。",
    dp.ERR_REV_CONFLICT: "判例が先に変わっています。最新の版を読み直してから操作してください。",
    dp.ERR_TRANSITION: "その状態からは、その操作はできません。",
    dp.ERR_LIMIT: "有効な判例が上限に達しているため、承認できません。",
    dp.ERR_STATUS: "状態の値が正しくありません。",
    ERR_SOURCE: "出どころ (ラベルの ID か、msg の project・thread・msg ID) が要ります。",
    ERR_STORE: "判例の表に保存できませんでした (store の例外)。",
    ERR_PROJECT: "project を書いてください。",
    labels.ERR_ACTOR_UNVERIFIED: "OAuth の主体 (sub) を確認できないため、書き込みを拒否しました。",
    labels.ERR_BASIS_MISSING: "根拠の msg と引用を確認できないため、書き込みを拒否しました。",
    labels.ERR_BASIS_REJECTED: "根拠の msg と引用を確認できないため、書き込みを拒否しました。",
    labels.ERR_BASIS_UNVERIFIABLE: "根拠の msg と引用を確認できないため、書き込みを拒否しました。",
    labels.ERR_BASIS_QUOTE_MISMATCH: "根拠の msg と引用を確認できないため、書き込みを拒否しました。",
}


@functools.lru_cache(maxsize=1)
def _get_store() -> dp.DiscretionPrecedentStore:
    return dp.DiscretionPrecedentStore(db_path=get_settings().db_path)


def _max_active() -> int:
    return int(getattr(get_settings(), "precedents_max_active", dp.DEFAULT_MAX_ACTIVE))


def _refused(error: str, current: dict[str, Any] | None = None) -> dict[str, Any]:
    out: dict[str, Any] = {
        "ok": False,
        "error_type": error,
        "message": ERROR_MESSAGES.get(error, labels.ERROR_UNKNOWN_MESSAGE),
    }
    if current is not None:
        # 409 相当: 最新の本文を出し直す (設計 v2 B-1/B-2 改)。
        out["current"] = current
    return out


def _actor_name(actor: dict[str, Any]) -> str | None:
    return actor.get("actor_email") or actor.get("actor_sub")


def _source(
    source_label_id: int | None,
    source_project: str,
    source_thread_id: str,
    source_msg_id: str,
) -> dict[str, Any] | None:
    """出どころ (設計 v1 B-3): ラベルの ID か msg (project・thread・msg ID) のどちらか。

    値は投稿者の申告として残す。根拠 (basis) と違い Conclair では確かめない。
    """
    label_id = (
        source_label_id
        if isinstance(source_label_id, int)
        and not isinstance(source_label_id, bool)
        and source_label_id > 0
        else None
    )
    msg = (source_project.strip(), source_thread_id.strip(), source_msg_id.strip())
    has_msg = all(msg)
    if label_id is None and not has_msg:
        return None
    return {
        "source_label_id": label_id,
        "source_project": msg[0] if has_msg else None,
        "source_thread_id": msg[1] if has_msg else None,
        "source_msg_id": msg[2] if has_msg else None,
    }


async def propose(
    *,
    actor: dict[str, Any] | None,
    kind: Any,
    narrows: Any,
    principle: Any,
    applies_when: Any,
    does_not_apply_when: Any,
    projects: Any,
    basis_project: str = "",
    basis_thread_id: str = "",
    basis_msg_id: str = "",
    basis_quote: str = "",
    source_label_id: int | None = None,
    source_project: str = "",
    source_thread_id: str = "",
    source_msg_id: str = "",
    precedent_id: str = "",
    expected_rev: int | None = None,
) -> dict[str, Any]:
    """``precedent_propose`` の本体 (設計 v1 B-3、v2 B-3 改)。

    - 主体が無ければ ``actor_unverified``
      (``tests/unit/test_discretion_precedents.py::test_propose_tool_refuses_without_verified_subject``)。
    - 根拠は ``escalation_label_write`` と同じ :func:`labels.verify_basis` で確かめ、
      確かめられなければ拒否する
      (``tests/unit/test_discretion_precedents.py::test_propose_basis_refusals``)。
    - ``precedent_id`` が空なら新しい候補、あれば current が candidate の
      判例だけを ``expected_rev`` 付きで直す
      (``tests/unit/test_discretion_precedents.py::test_propose_cannot_touch_non_candidates``)。
    """
    if actor is None:
        return _refused(labels.ERR_ACTOR_UNVERIFIED)
    basis_error = await labels.verify_basis(
        basis_project, basis_thread_id, basis_msg_id, basis_quote
    )
    if basis_error is not None:
        return _refused(basis_error)
    content, error = dp.validate_content(
        kind=kind,
        narrows=narrows,
        principle=principle,
        applies_when=applies_when,
        does_not_apply_when=does_not_apply_when,
        projects=projects,
    )
    if error is not None or content is None:
        return _refused(error or dp.ERR_KIND)
    source = _source(source_label_id, source_project, source_thread_id, source_msg_id)
    if source is None:
        return _refused(ERR_SOURCE)
    fields: dict[str, Any] = {
        **actor,
        **source,
        "basis_project": basis_project.strip(),
        "basis_thread_id": basis_thread_id.strip(),
        "basis_msg_id": basis_msg_id.strip(),
        "basis_quote": labels._normalize_quote(basis_quote),
        "basis_declared": True,
        "edited_by": _actor_name(actor),
    }
    pid = (precedent_id or "").strip() or None
    if pid is None:
        fields["drafted_by"] = _actor_name(actor)
        fields["drafted_via"] = actor.get("actor_via")
    try:
        stored = await _get_store().append(
            precedent_id=pid,
            expected_rev=expected_rev,
            status=dp.STATUS_CANDIDATE,
            content=content,
            fields=fields,
            max_active=_max_active(),
            allowed_from=frozenset({dp.STATUS_CANDIDATE}),
        )
    except dp.PrecedentError as e:
        return _refused(e.code, e.current)
    except Exception as e:  # noqa: BLE001
        logger.warning("discretion precedents: propose raised", error=str(e))
        return _refused(ERR_STORE)
    return {"ok": True, "row": stored}


async def transition(
    *,
    precedent_id: str,
    expected_rev: int,
    to_status: str,
    approver: str,
    approved_via: str,
    content: dp.Content | None = None,
) -> dict[str, Any]:
    """状態を移す (承認・修正して承認・却下・撤回・promoted)。

    人の扉 (B2 の承認画面) だけが呼ぶ。どの MCP にも出さない (裁定 2、
    ``tests/unit/test_discretion_precedents.py::test_no_approval_tool_on_any_instance``)。
    → active (承認・修正して承認) では ``approved_by`` / ``approved_via`` /
    ``approved_at`` を書く。上限と rev の検査は store が行う。
    """
    fields: dict[str, Any] = {"edited_by": approver, "actor_via": approved_via}
    if to_status == dp.STATUS_ACTIVE:
        fields.update(
            {
                "approved_by": approver,
                "approved_via": approved_via,
                "approved_at": dp._now_iso(),
            }
        )
    try:
        stored = await _get_store().append(
            precedent_id=precedent_id,
            expected_rev=expected_rev,
            status=to_status,
            content=content,
            fields=fields,
            max_active=_max_active(),
        )
    except dp.PrecedentError as e:
        return _refused(e.code, e.current)
    except Exception as e:  # noqa: BLE001
        logger.warning("discretion precedents: transition raised", error=str(e))
        return _refused(ERR_STORE)
    return {"ok": True, "row": stored}


async def active(project: str) -> dict[str, Any]:
    """``precedents_active`` の本体 (設計 v1 B-5、v2 B-5 改)。

    返す判例の項目は :data:`dp.PUBLIC_FIELDS` だけ
    (``tests/unit/test_discretion_precedents.py::test_active_tool_returns_public_fields_only``)。
    store を読めなければ ``ok=false`` で返し、空集合の hash を出さない
    (空の集合と読めないことを区別するため)。
    """
    project = dp.norm(project or "")
    if not project:
        return _refused(ERR_PROJECT)
    try:
        rows = await _get_store().active_for_project(project)
    except Exception as e:  # noqa: BLE001
        logger.warning("discretion precedents: read raised", error=str(e))
        return _refused(ERR_STORE)
    return {
        "ok": True,
        "project": project,
        "precedents": [dp.public_view(r) for r in rows],
        "precedents_hash": dp.precedents_hash(project, rows),
        "invariant": dp.INVARIANT,
    }
