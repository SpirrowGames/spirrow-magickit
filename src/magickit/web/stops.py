"""停止一覧 (stall ledger) の受け口: ``PUT /v1/stops/{host}``.

thread: spirrow-mindwire/T-unified-stop-watchdog。送り手は mindwire の stall
ledger (sg-tomtebo-01 の scheduled task、15 分ごと)。毎 tick に「今開いている
停止」の集合を host 単位で丸ごと置く。board の「停止（stall ledger）」欄が
これを表示し、報告が ``stale_after_seconds`` を超えて途絶えたら赤帯を出す
(:mod:`magickit.web.board`)。

人待ち一覧 (``PUT /v1/decisions/{project}/parked``) と同じ形・同じ扉 (無認証の
tailnet) に載る: 書くのは表示用の一覧だけで、操作を起こさない。検証の作法も
同じで、1 つでも違反があれば 400 で何も保存しない (前の集合が残る)。確認用の
GET は置かない。

body は handler が自分で読む (:func:`magickit.web.json_body.read_json_object`):
body が無い / ``null`` / 壊れた JSON / JSON でない Content-Type も 400 で、
FastAPI の 422 にはしない (T-main-stops-and-stop-ledger-watch-defects)。
``stale_after_seconds`` の上限は SQLite の INTEGER の最大値で、超えたら 400
(以前は store の bind で ``OverflowError`` になり 503 だった)。

Contract (schema 1)::

    {
      "schema": 1,
      "generated_at": "2026-11-30T07:00:00Z",   # ISO-8601 UTC ending in Z
      "stale_after_seconds": 2700,               # int, 1..2**63-1 (SQLite INTEGER)
      "stops": [{"unit": "thread:p/T-x",         # non-empty string
                 "since": "...Z",                # last motion
                 "next": "Bohr" | null,
                 "reason": "text",               # string, may be empty
                 "next_action": "text"}],        # optional string (次の一手)
      "blind": [{"source": "chatroom:p", "outcome": "http_error", "since": "...Z",
                 "next_action": "text"}]         # optional string (次の一手)
    }

``next_action`` (T-unified-stop-watchdog 追記, 2026-12-01) は「誰が何をすれば解消するか」の
1 行。任意: 無い送り手 (古い mindwire) の行もそのまま受け付ける。あれば文字列でなければ 400。

``unit`` の kind (``thread:`` / ``pr:`` / ``quarantine:`` / ``conductor:``) は
**検証しない**: 送り手が kind を 1 つ増やした日に tick ごと 400 になると、
watchdog が丸ごと見えなくなる (赤帯で気付けはするが、止まっている理由が
「新しい kind」では割に合わない)。知らない kind は board が素の文字列で出す。
"""

from __future__ import annotations

import functools
from typing import Any

from fastapi import APIRouter, Request
from fastapi.responses import JSONResponse

from magickit.config import get_settings
from magickit.core.stop_ledger import StopLedgerStore
from magickit.utils.logging import get_logger
from magickit.web.decisions import _is_addressable_id, _is_iso_z
from magickit.web.json_body import (
    SQLITE_INT_MAX,
    bad_request,
    is_stale_after_seconds,
    read_json_object,
)

logger = get_logger(__name__)

router = APIRouter(tags=["stops"])

#: 受け付ける ``schema``。契約の固定値。
STOPS_SCHEMA = 1


@functools.lru_cache(maxsize=1)
def _get_stop_ledger_store() -> StopLedgerStore:
    """Process-singleton ``StopLedgerStore`` on the configured db.

    Same shape as ``decisions._get_parked_index_store`` (no arguments, so
    FastAPI never reads one as a query parameter; tests patch it whole).
    """
    return StopLedgerStore(db_path=get_settings().db_path)


def _stops_bad_request(error: str, **details: Any) -> JSONResponse:
    return bad_request("InvalidStopsPayload", error, **details)


def _validate_stop(index: int, row: Any) -> tuple[dict[str, Any] | None, str]:
    """1 行を検証し、契約の key だけを抜き出す。``(row, "")`` か ``(None, 理由)``。"""
    where = f"stops[{index}]"
    if not isinstance(row, dict):
        return None, f"{where} must be an object"
    unit = row.get("unit")
    if not isinstance(unit, str) or not unit:
        return None, f"{where}.unit is required and must be a non-empty string"
    if not _is_iso_z(row.get("since")):
        return None, f"{where}.since must be an ISO-8601 UTC string ending in 'Z'"
    if "next" not in row:
        return None, f"{where}.next is required (string or null)"
    next_ = row["next"]
    if next_ is not None and not isinstance(next_, str):
        return None, f"{where}.next must be a string or null"
    if not isinstance(row.get("reason"), str):
        return None, f"{where}.reason is required and must be a string"
    out: dict[str, Any] = {
        "unit": unit,
        "since": row["since"],
        "next": next_,
        "reason": row["reason"],
    }
    problem = _take_next_action(where, row, out)
    return (None, problem) if problem else (out, "")


def _take_next_action(where: str, row: dict[str, Any], out: dict[str, Any]) -> str:
    """任意の ``next_action`` を ``out`` に写す。違反なら理由を返す。"""
    if row.get("next_action") is None:
        return ""
    if not isinstance(row["next_action"], str):
        return f"{where}.next_action must be a string when present"
    out["next_action"] = row["next_action"]
    return ""


def _validate_blind(index: int, row: Any) -> tuple[dict[str, Any] | None, str]:
    """blind の 1 行を検証し、契約の key だけを抜き出す。"""
    where = f"blind[{index}]"
    if not isinstance(row, dict):
        return None, f"{where} must be an object"
    source = row.get("source")
    if not isinstance(source, str) or not source:
        return None, f"{where}.source is required and must be a non-empty string"
    if not isinstance(row.get("outcome"), str):
        return None, f"{where}.outcome is required and must be a string"
    if not _is_iso_z(row.get("since")):
        return None, f"{where}.since must be an ISO-8601 UTC string ending in 'Z'"
    out: dict[str, Any] = {
        "source": source,
        "outcome": row["outcome"],
        "since": row["since"],
    }
    problem = _take_next_action(where, row, out)
    return (None, problem) if problem else (out, "")


@router.put("/v1/stops/{host}")
async def put_stops(
    host: str,
    request: Request,
) -> JSONResponse:
    """``host`` の停止一覧を丸ごと置き換える。

    検証に 1 つでも違反があれば 400 ``InvalidStopsPayload`` で、何も保存しない。
    ``stops: []`` は正しい入力で、その host の集合を空にし、受信時刻を更新する
    (これが「報告は届いている」の印)。成功は 200 ``{host, received_at,
    stop_count, previous_stop_count}``。store が書けなければ 503
    ``StopsStoreUnavailable`` (rollback 済み、前の集合が残る)。
    """
    if not _is_addressable_id(host):
        return _stops_bad_request(
            "host must match [A-Za-z0-9._-]+ and not be '.' or '..'", host=host
        )
    body, refused = await read_json_object(request, error_type="InvalidStopsPayload")
    if body is None:
        assert refused is not None
        return refused
    schema = body.get("schema")
    if isinstance(schema, bool) or schema != STOPS_SCHEMA:
        return _stops_bad_request(f"schema must be {STOPS_SCHEMA}", schema=schema)
    generated_at = body.get("generated_at")
    if not _is_iso_z(generated_at):
        return _stops_bad_request(
            "generated_at must be an ISO-8601 UTC string ending in 'Z'",
            generated_at=generated_at,
        )
    stale_after = body.get("stale_after_seconds")
    if not is_stale_after_seconds(stale_after):
        return _stops_bad_request(
            f"stale_after_seconds must be an integer in 1..{SQLITE_INT_MAX}",
            stale_after_seconds=stale_after,
            max=SQLITE_INT_MAX,
        )
    raw_stops = body.get("stops")
    if not isinstance(raw_stops, list):
        return _stops_bad_request("stops must be a list")
    raw_blind = body.get("blind")
    if not isinstance(raw_blind, list):
        return _stops_bad_request("blind must be a list")

    stops: list[dict[str, Any]] = []
    for index, raw in enumerate(raw_stops):
        row, error = _validate_stop(index, raw)
        if row is None:
            return _stops_bad_request(error)
        stops.append(row)
    blind: list[dict[str, Any]] = []
    for index, raw in enumerate(raw_blind):
        entry, error = _validate_blind(index, raw)
        if entry is None:
            return _stops_bad_request(error)
        blind.append(entry)

    try:
        # Acquisition is inside the guard: constructing the store creates the
        # db directory, and a failure there is the same outage as a failed
        # write (503), not an unhandled 500.
        store = _get_stop_ledger_store()
        result = await store.replace(
            host,
            {
                "schema": schema,
                "generated_at": generated_at,
                "stale_after_seconds": stale_after,
                "stops": stops,
                "blind": blind,
            },
        )
    except Exception as e:  # noqa: BLE001 - report the store outage instead of 500
        logger.error("stops PUT: store raised", host=host, error=str(e))
        return JSONResponse(
            status_code=503,
            content={
                "error_type": "StopsStoreUnavailable",
                "error": str(e),
                "details": {"host": host},
            },
        )
    return JSONResponse(status_code=200, content=result)


__all__ = ["router", "put_stops", "STOPS_SCHEMA", "_get_stop_ledger_store"]
