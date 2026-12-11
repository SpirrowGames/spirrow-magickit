"""判例の使用の記録の受け口と集計 — B-7 (B2)。

thread: spirrow-magickit ``T-human-work-labels-and-discretion-precedents``
(Bohr 設計 v1 B-7 msg-2312、v2 の B-7 改 msg-2314、B2 の指示 msg-2554、
Einstein の go msg-2555)。

受け口 ``POST /v1/precedents/usages``:

- 本文は ``{project, thread_id, msg_id, author, precedent_id, version,
  precedents_hash}`` (v1 B-7)。``precedents_hash`` だけ任意 (null 可) で、
  来たら ``^pv1:[0-9a-f]{64}$``。ほかは必須。形が違えば 400 で何も書かない
  (``tests/unit/test_precedent_usages.py::test_malformed_body_is_400_and_writes_nothing``)。
- 新しいキー → 200 ``{stored: true, replayed: false, usage}``。同じキーで同じ
  payload → 200 ``{stored: false, replayed: true, usage}``。同じキーで違う
  payload → 409 ``PrecedentUsageConflict`` (先の行を残し、衝突を記録する。
  v2 B-7 改)。
- 判断材料の PUT には載せない: no_ask は人に届かない判断で、PUT の道を
  通らないため (v1 B-7)。

集計 (:func:`build_precedent_stats`) は ラベルの集計の画面
(``/dashboard/decisions/label-stats``) に出す。
"""

from __future__ import annotations

import functools
from datetime import date, datetime, timedelta
from typing import Any

from fastapi import APIRouter, Request
from fastapi.responses import JSONResponse

from magickit.config import get_settings
from magickit.core import discretion_precedents as dp
from magickit.core import precedent_usages as pu
from magickit.utils.logging import get_logger
from magickit.web.json_body import SQLITE_INT_MAX, read_json_object
from magickit.web.json_body import bad_request as _bad_request

logger = get_logger(__name__)

router = APIRouter()

ERROR_TYPE = "InvalidPrecedentUsage"

#: 文字列の項目の長さの上限 (字数)。入力を有限にするための実装の値。
FIELD_MAX = 200

#: 直近の確認用の一覧の件数の上限 (v1 B-7「最大 10 件」)。
RECENT_MAX = 10

_REQUIRED_STRINGS = ("project", "thread_id", "msg_id", "author", "precedent_id")


@functools.lru_cache(maxsize=1)
def _get_store() -> pu.PrecedentUsageStore:
    return pu.PrecedentUsageStore(db_path=get_settings().db_path)


def validate_usage(body: dict[str, Any]) -> tuple[dict[str, Any] | None, str | None]:
    """本文の検査。``(usage, None)`` か ``(None, error)``。

    Pinned by ``tests/unit/test_precedent_usages.py::test_malformed_body_is_400_and_writes_nothing``.
    """
    out: dict[str, Any] = {}
    for name in _REQUIRED_STRINGS:
        value = body.get(name)
        if not isinstance(value, str) or not value.strip() or len(value.strip()) > FIELD_MAX:
            return None, f"{name} must be a non-empty string of at most {FIELD_MAX} characters"
        out[name] = value.strip()
    version = body.get("version")
    if (
        not isinstance(version, int)
        or isinstance(version, bool)
        or version < 1
        or version > SQLITE_INT_MAX
    ):
        return None, "version must be a positive integer"
    out["version"] = version
    phash = body.get("precedents_hash")
    if phash is not None and (
        not isinstance(phash, str) or not dp.PRECEDENTS_HASH_RE.fullmatch(phash)
    ):
        return None, "precedents_hash must match ^pv1:[0-9a-f]{64}$ when present"
    out["precedents_hash"] = phash
    return out, None


@router.post("/v1/precedents/usages")
async def post_precedent_usage(request: Request) -> JSONResponse:
    """``PRECEDENT:`` の記録を 1 件受ける (B-7)。"""
    body, error_response = await read_json_object(request, error_type=ERROR_TYPE)
    if error_response is not None:
        return error_response
    usage, error = validate_usage(body or {})
    if error is not None or usage is None:
        return _bad_request(ERROR_TYPE, error or "invalid body")
    try:
        outcome, row = await _get_store().record(usage)
    except Exception as e:  # noqa: BLE001 - report the store outage instead of 500
        logger.error("precedent usage POST: store raised", error=str(e))
        return JSONResponse(
            status_code=503,
            content={"error_type": "PrecedentUsageStoreUnavailable", "error": str(e),
                     "details": {}},
        )
    if outcome == pu.OUTCOME_CONFLICT:
        return JSONResponse(
            status_code=409,
            content={
                "error_type": "PrecedentUsageConflict",
                "error": "the same citation key was already recorded with a different payload",
                "details": {"usage": row},
            },
        )
    return JSONResponse(
        status_code=200,
        content={
            "stored": outcome == pu.OUTCOME_STORED,
            "replayed": outcome == pu.OUTCOME_REPLAYED,
            "usage": row,
        },
    )


# ---------------------------------------------------------------------------
# 集計 (B-7)
# ---------------------------------------------------------------------------


def _facts_key(row: dict[str, Any]) -> str:
    """有効でない引用の 3 つの事実の組 (v2 B-7 改) を 1 つの表示キーにする。"""
    return (
        f"版{'あり' if row.get('version_exists') else 'なし'}"
        f"・受信時 {row.get('status_at_receipt') or '未知の ID'}"
        f"・{'現行の版' if row.get('is_current_version') else '現行でない版'}"
    )


def build_precedent_stats(
    *,
    usages: list[dict[str, Any]],
    precedents: list[dict[str, Any]],
    cards: list[Any],
    now: datetime,
    parse_ts: Any,
) -> dict[str, Any]:
    """B-7 の集計。保存値だけから作る。

    - ``per_precedent``: 判例ごとの使用回数 (有効な引用 / それ以外を 3 つの
      事実の組ごと)。表に無い ID の引用も行に出す。
    - ``weekly``: カードの週 (``first_seen_at``、JST 月曜始まり) ごとの、
      cause=discretion の件数と「判例があったのに聞かれた」件数 (代表の
      ラベルに ``existing_precedent_id`` がある件)。
    - ``recent``: 直近 7 日に受けた引用 (新しい順、最大 10 件)。受信の時点の
      状態に並べて、今の状態を別の列に出す (v2 B-7 改)。

    Pinned by ``tests/unit/test_precedent_usages.py::test_build_precedent_stats``.
    """
    current_status = {p["precedent_id"]: p["status"] for p in precedents}
    per: dict[str, dict[str, Any]] = {}
    for u in usages:
        entry = per.setdefault(
            u["precedent_id"],
            {
                "precedent_id": u["precedent_id"],
                "status_now": current_status.get(u["precedent_id"]),
                "valid": 0,
                "other": {},
                "total": 0,
            },
        )
        entry["total"] += 1
        if pu.is_valid_citation(u):
            entry["valid"] += 1
        else:
            key = _facts_key(u)
            entry["other"][key] = entry["other"].get(key, 0) + 1
    weekly: dict[date, dict[str, int]] = {}
    for card in cards:
        row = card.label_row or {}
        w = weekly.setdefault(card.week, {"discretion": 0, "asked_despite_precedent": 0})
        if row.get("cause") == "discretion":
            w["discretion"] += 1
        if row.get("existing_precedent_id"):
            w["asked_despite_precedent"] += 1
    since = now - timedelta(days=7)
    recent = []
    for u in sorted(usages, key=lambda r: r["id"], reverse=True):
        ts = parse_ts(u.get("received_at"))
        if ts is None or ts < since:
            continue
        recent.append({**u, "status_now": current_status.get(u["precedent_id"]),
                       "valid": pu.is_valid_citation(u)})
        if len(recent) >= RECENT_MAX:
            break
    return {
        "per_precedent": sorted(per.values(), key=lambda e: e["precedent_id"]),
        "weekly": [{"week": k, **v} for k, v in sorted(weekly.items(), reverse=True)],
        "recent": recent,
    }


__all__ = ["router", "build_precedent_stats", "validate_usage"]
