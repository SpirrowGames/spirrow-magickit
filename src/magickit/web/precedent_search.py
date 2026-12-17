"""判例の検索 — 6a (``precedent_search`` の本体).

thread: spirrow-magickit ``T-precedent-hints-on-decision-cards``
(起票 msg-2654 §6a、Bohr msg-2882 / msg-2884 と、それに続く Einstein の go)。

決定カードの照合 (PR-1, :mod:`magickit.web.decision_precedent_hints`) と
**同じ処理**を、問いの文面 1 つに対して行う:

1. 候補は :meth:`DiscretionPrecedentStore.active_for_project` (その project を
   範囲に含む ``active`` の判例だけ。カードと同じ選び方)。
2. :func:`decision_precedent_hints.infer` で Lexora (``light``) に当たるかを
   判定させる。問いの文面はプロンプトに入り、選択肢は空で渡す。
3. 応答の検証は PR-1 の ``parse_reply`` / ``verify_response`` のまま
   (``applies=true`` で、引用が ``principle`` か ``applies_when`` に部分一致
   する判例だけが残る)。

返すのは検証を通った当たりだけ。``ok=true`` で ``matches`` が空なのは
「検証済みの当たりが 0 件」であって、「当たる判例が無い」とは言い切れない
(引用の検証に落ちた要素は捨てるため)。特に ``ask_broken`` が真なら、``ask``
の判例のどれかが未決のままなので、否定の結論は出せない (カードでは提案を
止める状態)。「判定できなかった」(``ok=false``) はさらに別に分ける。
Pinned by tests/unit/test_precedent_search.py::test_search_ask_broken_is_reported.

**読み取りだけ。** ヒントの表 (``decision_precedent_hints``)、使用の記録
(``POST /v1/precedents/usages``)、送信権、チャットルームのどれにも書かない
(``infer`` は書かない。書くのはカード用の ``_compute_and_store`` だけ)。
Pinned by tests/unit/test_precedent_search.py::test_search_writes_nothing.

返す項目は ``precedents_active`` と同じ :data:`dp.PUBLIC_FIELDS` に、
``status`` (常に ``active``)、検証済みの ``quote``、``source_msg``
(元の裁定の ``project/thread#msg``) を足したものだけ。出どころの主体や
根拠の引用 (``basis_*``) は出さない。
Pinned by tests/unit/test_precedent_search.py::test_search_returns_only_verified_matches.
"""

from __future__ import annotations

from typing import Any

from magickit.config import Settings, get_settings
from magickit.core import decision_precedent_hints as dph
from magickit.core import discretion_precedents as dp
from magickit.utils.logging import get_logger
from magickit.web import decision_precedent_hints as ph

logger = get_logger(__name__)

#: 問いの文面の上限 (文字数)。プロンプトを無制限に大きくしない。
MAX_QUESTION_CHARS = 4000

ERR_PROJECT = "project_invalid"
ERR_QUESTION = "question_invalid"
ERR_DISABLED = "disabled"
ERR_STORE = "store"
ERR_INFERENCE = "inference_failed"

ERROR_MESSAGES: dict[str, str] = {
    ERR_PROJECT: "project を指定してください。",
    ERR_QUESTION: f"question は 1〜{MAX_QUESTION_CHARS} 文字の文面です。",
    ERR_DISABLED: (
        "判例の照合 (decision_precedent_hint_enabled) が無効です。"
        "当たるかどうかは判定していません。"
    ),
    ERR_STORE: "判例の表を読めませんでした。当たる判例が無いという意味ではありません。",
    ERR_INFERENCE: (
        "Lexora の判定に失敗しました (応答の形の崩れ・タイムアウトなど)。"
        "当たる判例が無いという意味ではありません。"
    ),
}


def _refused(error: str, **extra: Any) -> dict[str, Any]:
    out: dict[str, Any] = {"ok": False, "error_type": error, "message": ERROR_MESSAGES[error]}
    out.update(extra)
    return out


def _hit(row: dict[str, Any], match: dph.Match) -> dict[str, Any]:
    out = dp.public_view(row)
    out["status"] = row.get("status") or dp.STATUS_ACTIVE
    out["quote"] = match.quote
    out["source_msg"] = match.source_msg
    return out


async def search(
    project: str,
    question: str,
    *,
    settings: Settings | None = None,
    store: dp.DiscretionPrecedentStore | None = None,
) -> dict[str, Any]:
    """問いに当たる有効な判例を返す (6a)。

    Returns:
        ``{"ok": true, "project", "question_chars", "considered", "matches": [...],
        "ask_broken": bool, "precedents_hash"}``。``ask_broken`` が真なら
        ``ask`` の判例のどれかを判定できていない (カードでは提案を止める状態)。
        その場合 ``matches`` が空でも「当たる判例が無い」とは言えない。
        失敗は ``{"ok": false, "error_type", "message"}``。
    """
    settings = settings or get_settings()
    project = dp.norm(project or "") if isinstance(project, str) else ""
    if not project:
        return _refused(ERR_PROJECT)
    if not isinstance(question, str):
        return _refused(ERR_QUESTION)
    question = dp.norm(question)
    if not question or len(question) > MAX_QUESTION_CHARS:
        return _refused(ERR_QUESTION)
    if not settings.decision_precedent_hint_enabled:
        return _refused(ERR_DISABLED)
    try:
        rows = await (store or dp.DiscretionPrecedentStore(db_path=settings.db_path)) \
            .active_for_project(project)
    except Exception as e:  # noqa: BLE001 - 読めないことを「0 件」と言わない
        logger.warning("precedent search: store unreadable", error=str(e))
        return _refused(ERR_STORE)
    base = {
        "ok": True,
        "project": project,
        "question_chars": len(question),
        "considered": len(rows),
        "precedents_hash": dp.precedents_hash(project, rows),
    }
    if not rows:
        return {**base, "matches": [], "ask_broken": False}
    verified = await ph.infer({"question": question, "options": []}, rows, settings=settings)
    if verified.error is not None:
        # Pinned by tests/unit/test_precedent_search.py::test_search_inference_failure_is_an_error.
        return _refused(ERR_INFERENCE, detail=verified.error)
    by_key = {(str(r["precedent_id"]), int(r["version"])): r for r in rows}
    matches = [
        _hit(by_key[(mt.precedent_id, mt.version)], mt)
        for mt in verified.matches
        if (mt.precedent_id, mt.version) in by_key
    ]
    return {**base, "matches": matches, "ask_broken": verified.ask_broken}


__all__ = ["MAX_QUESTION_CHARS", "search"]
