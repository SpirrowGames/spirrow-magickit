"""PR ownership の判定記録を受け取る HTTP 層 — 段階 C1.

thread: spirrow-magickit/T-pr-page-ownership-command-not-wired (設計 (c⁶)
msg-3483、go msg-3484)。保存の規則は :mod:`magickit.core.ownership_records`。

経路は四つ:

- ``PUT /v1/ownership/{project}/{thread_id}/{msg_id}`` — routing 時の個別
  PUT 1 件。``read_at`` が保存済みより新しくなければ 200 ``outcome=kept``
  (誤りではない: 新しい判定がすでに入っている)。
- ``PUT /v1/ownership/snapshot`` — 完全な全件判定。世代が古ければ 409
  ``stale_generation``、``read_at < scan_started_at`` の記録を含めば 409
  ``record_read_before_scan``。どちらも何も反映しない。
- ``GET /v1/ownership/diagnostics`` — Conclair の全 open スレッドについて、
  ``last_msg_id`` と一致する記録が無いスレッドと ``unread`` のスレッドを
  数えて ID を返す。C2 を再開する条件を確かめるためのもので、画面には
  繋がない。
- ``GET /v1/ownership/projects`` — C1 が数えるのと同じ project の ID の
  一覧 (:func:`read_project_ids`)。記録の store には触れない
  (thread spirrow-magickit/T-ownership-projects-route msg-4044)。

認可は判断材料の PUT (``/v1/decisions/{project}/{thread_id}/material``) と
同じ扱い (この層では検査しない) で、principal・向き・閲覧範囲は変えない
(msg-3439)。

検証で 1 つでも違反があれば 400 で、何も保存しない。知らない key は保存
しない (列が無い)。
"""

from __future__ import annotations

import functools
import re
from datetime import UTC, datetime
from typing import Any

from fastapi import APIRouter, Request
from fastapi.responses import JSONResponse

from magickit.config import get_settings
from magickit.core.develop_pr_classify import ROUTE_CONFIRMED, ROUTE_HANDED, ROUTE_REVIEWING
from magickit.core.ownership_records import (
    STATE_EVIDENCE,
    STATES,
    OwnershipRecordStore,
    SnapshotRejected,
    parse_iso_z,
)
from magickit.utils.logging import get_logger
from magickit.web.json_body import bad_request, read_json_object

logger = get_logger(__name__)

router = APIRouter(tags=["ownership"])

_ERROR = "InvalidOwnershipRecordPayload"
SNAPSHOT_SCHEMA = 1
#: 一括 PUT 1 回の **記録の件数** の上限。open スレッドは 2026-12-20 に
#: 約 240 件 (msg-3436) で、桁が一つ上がっても収まる。これは JSON を読んだ
#: 後の件数の上限で、本文のバイト数の上限ではない: この経路の
#: ``read_json_object`` (:mod:`magickit.web.json_body`) は本文の長さを
#: 制限しない。ID・PR slug の長さは ``_ID_RE`` / ``_PR_SLUG_RE`` の形で
#: 確かめるだけで、長さの上限は設けていない。
SNAPSHOT_MAX_RECORDS = 5000
#: 1 記録の証拠の上限 (1 発言が指す PR の数)。
EVIDENCE_MAX = 50

_ID_RE = re.compile(r"[A-Za-z0-9._-]+")
_DOT_SEGMENTS = frozenset({".", ".."})
#: ``owner/repo#n``。正規化 (大文字小文字) は reader (C2) が一つの関数で行う
#: (msg-3432)。ここでは形だけを確かめ、届いた文字列のまま保存する。
_PR_SLUG_RE = re.compile(r"[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+#[1-9][0-9]*")
_SHA_RE = re.compile(r"[0-9a-fA-F]{7,40}")
_ROUTES = frozenset({ROUTE_CONFIRMED, ROUTE_REVIEWING, ROUTE_HANDED})

#: Conclair の open 状態 (msg-3436 の測定と同じ三つ)。
OPEN_STATUSES = ("active", "awaiting_reply", "parked")
#: ``GET /v1/projects/{p}/threads`` の ``limit`` の上限 (Conclair 55cc79e
#: ``Query(ge=1, le=1000)``、msg-3436)。応答がこの件数に達したら読み切れた
#: とはみなさない (D1''' msg-3434)。
LIST_LIMIT = 1000


@functools.lru_cache(maxsize=1)
def _get_ownership_store() -> OwnershipRecordStore:
    """Process-singleton store on the configured db (``_get_material_store`` と同じ形)。"""
    return OwnershipRecordStore(db_path=get_settings().db_path)


def _is_id(value: Any) -> bool:
    return isinstance(value, str) and bool(_ID_RE.fullmatch(value)) and value not in _DOT_SEGMENTS


def _validate_evidence(where: str, state: str, evidence: Any) -> tuple[list[dict[str, Any]] | None, str]:
    if not isinstance(evidence, list):
        return None, f"{where}.evidence is required and must be a list"
    if state == STATE_EVIDENCE and not evidence:
        return None, f"{where}.evidence must have at least one entry when state is 'evidence'"
    if state != STATE_EVIDENCE and evidence:
        return None, f"{where}.evidence must be empty when state is {state!r}"
    if len(evidence) > EVIDENCE_MAX:
        return None, f"{where}.evidence must have at most {EVIDENCE_MAX} entries"
    out: list[dict[str, Any]] = []
    for i, item in enumerate(evidence):
        at = f"{where}.evidence[{i}]"
        if not isinstance(item, dict):
            return None, f"{at} must be an object"
        pr = item.get("pr")
        if not isinstance(pr, str) or not _PR_SLUG_RE.fullmatch(pr):
            return None, f"{at}.pr must be 'owner/repo#n'"
        route = item.get("route")
        if not isinstance(route, str) or route not in _ROUTES:
            return None, f"{at}.route must be one of {sorted(_ROUTES)}"
        if "evidence_head" not in item:
            return None, f"{at}.evidence_head is required (7-40 hex or null)"
        head = item["evidence_head"]
        if head is not None and (not isinstance(head, str) or not _SHA_RE.fullmatch(head)):
            return None, f"{at}.evidence_head must be 7-40 hex or null"
        out.append({"pr": pr, "route": route, "evidence_head": head})
    return out, ""


def _validate_record(where: str, body: dict[str, Any]) -> tuple[dict[str, Any] | None, str]:
    """``state`` / ``read_at`` / ``evidence`` を確かめ、契約の key だけを返す。"""
    state = body.get("state")
    if not isinstance(state, str) or state not in STATES:
        return None, f"{where}.state must be one of {sorted(STATES)}"
    read_at = body.get("read_at")
    if parse_iso_z(read_at) is None:
        return None, f"{where}.read_at must be a UTC timestamp YYYY-MM-DDTHH:MM:SS[.ffffff]Z (at most 6 fractional digits)"
    evidence, why = _validate_evidence(where, state, body.get("evidence"))
    if evidence is None:
        return None, why
    return {"state": state, "read_at": read_at, "evidence": evidence}, ""


@router.put("/v1/ownership/snapshot")
async def put_ownership_snapshot(request: Request) -> JSONResponse:
    """完全な全件判定を反映する (1 トランザクション)。

    Body: ``{schema: 1, scan_started_at, records: [{project, thread_id,
    msg_id, state, read_at, evidence}]}``。``records: []`` も正しい入力
    (open スレッドが 0 件の完全な走査)。
    """
    body, refused = await read_json_object(request, error_type=_ERROR)
    if body is None:
        assert refused is not None
        return refused
    schema = body.get("schema")
    if isinstance(schema, bool) or schema != SNAPSHOT_SCHEMA:
        return bad_request(_ERROR, f"schema must be {SNAPSHOT_SCHEMA}", schema=schema)
    scan_started_at = body.get("scan_started_at")
    if parse_iso_z(scan_started_at) is None:
        return bad_request(
            _ERROR, "scan_started_at must be a UTC timestamp YYYY-MM-DDTHH:MM:SS[.ffffff]Z (at most 6 fractional digits)"
        )
    rows = body.get("records")
    if not isinstance(rows, list):
        return bad_request(_ERROR, "records is required and must be a list")
    if len(rows) > SNAPSHOT_MAX_RECORDS:
        return bad_request(_ERROR, f"records must have at most {SNAPSHOT_MAX_RECORDS} entries")
    records: list[dict[str, Any]] = []
    seen: set[tuple[str, str, str]] = set()
    for i, row in enumerate(rows):
        where = f"records[{i}]"
        if not isinstance(row, dict):
            return bad_request(_ERROR, f"{where} must be an object")
        for key in ("project", "thread_id", "msg_id"):
            if not _is_id(row.get(key)):
                return bad_request(
                    _ERROR, f"{where}.{key} must match [A-Za-z0-9._-]+ and not be '.' or '..'"
                )
        key3 = (row["project"], row["thread_id"], row["msg_id"])
        if key3 in seen:
            return bad_request(_ERROR, f"{where} duplicates an earlier record", key=list(key3))
        seen.add(key3)
        record, why = _validate_record(where, row)
        if record is None:
            return bad_request(_ERROR, why)
        records.append(
            {"project": row["project"], "thread_id": row["thread_id"], "msg_id": row["msg_id"], **record}
        )
    try:
        result = await _get_ownership_store().apply_snapshot(scan_started_at, records)
    except SnapshotRejected as exc:
        return JSONResponse(
            status_code=409,
            content={
                "error_type": "OwnershipSnapshotRejected",
                "error": exc.reason,
                "details": exc.details,
            },
        )
    return JSONResponse(status_code=200, content=result)


@router.put("/v1/ownership/{project}/{thread_id}/{msg_id}")
async def put_ownership_record(
    project: str, thread_id: str, msg_id: str, request: Request
) -> JSONResponse:
    """routing 時の個別 PUT。Body: ``{state, read_at, evidence}``。

    200 ``{outcome: stored | replaced | kept}``。``kept`` は保存済みの記録の
    ``read_at`` が同じか新しいので書かなかった、という意味。
    """
    for name, value in (("project", project), ("thread_id", thread_id), ("msg_id", msg_id)):
        if not _is_id(value):
            return bad_request(
                _ERROR, f"{name} must match [A-Za-z0-9._-]+ and not be '.' or '..'"
            )
    body, refused = await read_json_object(request, error_type=_ERROR)
    if body is None:
        assert refused is not None
        return refused
    record, why = _validate_record("body", body)
    if record is None:
        return bad_request(_ERROR, why)
    outcome = await _get_ownership_store().put_record(
        project, {"thread_id": thread_id, "msg_id": msg_id, **record}
    )
    return JSONResponse(
        status_code=200,
        content={"project": project, "thread_id": thread_id, "msg_id": msg_id, "outcome": outcome},
    )


class ScopeIncomplete(Exception):
    """open スレッドの集合を読み切れなかった (D2')。``reason`` に段階を書く。"""


async def read_project_ids(adapter: Any) -> list[str]:
    """Conclair の全 project の ID を ``items`` の順に返す (重複もそのまま)。

    C1 の :func:`enumerate_open_threads` と ``GET /v1/ownership/projects`` の
    両方がこの関数で project を数える (thread spirrow-magickit/
    T-ownership-projects-route msg-4044)。応答が dict でない・``error_type``
    を持つ・``items`` が list でない・``project`` が空でない str でない要素を
    1 つでも含む、のどれでも :class:`ScopeIncomplete` を投げ、部分的な結果は
    返さない (``tests/unit/test_ownership_records.py::
    test_projects_route_refuses_a_listing_with_one_bad_element``)。
    """
    summaries = await adapter.list_project_summaries()
    if not isinstance(summaries, dict) or "error_type" in summaries:
        raise ScopeIncomplete("project listing failed")
    items = summaries.get("items")
    if not isinstance(items, list):
        raise ScopeIncomplete("project listing has no items")
    out: list[str] = []
    for entry in items:
        project = entry.get("project") if isinstance(entry, dict) else None
        if not isinstance(project, str) or not project:
            raise ScopeIncomplete("project listing has an entry without a project")
        out.append(project)
    return out


async def enumerate_open_threads(adapter: Any) -> list[tuple[str, str, str]]:
    """Conclair の全 open スレッドの ``(project, thread_id, last_msg_id)``。

    D1''' (msg-3434) のとおりに読む: 全 project を 1 回で列挙し、project
    ごとに 1 回の ``list_threads`` で読み、応答の件数が ``LIST_LIMIT`` 未満の
    ときだけ読み切れたとみなす。どこか一つでも欠けたら
    :class:`ScopeIncomplete` を投げ、部分的な結果は返さない。
    """
    out: list[tuple[str, str, str]] = []
    for project in await read_project_ids(adapter):
        result = await adapter.list_threads(
            project=project, status_filter=list(OPEN_STATUSES), limit=LIST_LIMIT
        )
        if not isinstance(result, dict) or "error_type" in result:
            raise ScopeIncomplete(f"thread listing failed for {project}")
        threads = result.get("items")
        if not isinstance(threads, list):
            raise ScopeIncomplete(f"thread listing for {project} has no items")
        if len(threads) >= LIST_LIMIT:
            raise ScopeIncomplete(f"thread listing for {project} reached the limit {LIST_LIMIT}")
        for thread in threads:
            thread_id = thread.get("thread_id") if isinstance(thread, dict) else None
            last = thread.get("last_msg_id") if isinstance(thread, dict) else None
            if not isinstance(thread_id, str) or not thread_id or not isinstance(last, str) or not last:
                raise ScopeIncomplete(f"thread listing for {project} has a row without thread_id/last_msg_id")
            out.append((project, thread_id, last))
    return out


@router.get("/v1/ownership/diagnostics")
async def get_ownership_diagnostics() -> JSONResponse:
    """記録が無い open スレッドと ``unread`` の open スレッドを数えて返す。

    読み切れなければ 503 ``OwnershipScopeIncomplete`` (数えた結果は返さない:
    一部の project だけで数えた「欠け 0 件」は C2 の再開条件を誤らせる)。
    """
    from magickit.adapters.chatroom import ChatroomAdapter  # noqa: PLC0415

    settings = get_settings()
    adapter = ChatroomAdapter(base_url=settings.conclair_url, timeout=settings.conclair_timeout)
    try:
        try:
            open_threads = await enumerate_open_threads(adapter)
        except ScopeIncomplete as exc:
            return JSONResponse(
                status_code=503,
                content={"error_type": "OwnershipScopeIncomplete", "error": str(exc), "details": {}},
            )
        except Exception as exc:  # noqa: BLE001 - 通信失敗も「読み切れない」
            logger.warning("ownership diagnostics: listing raised", err=str(exc))
            return JSONResponse(
                status_code=503,
                content={"error_type": "OwnershipScopeIncomplete", "error": str(exc), "details": {}},
            )
    finally:
        await adapter.close()
    report = await _get_ownership_store().diagnose(open_threads)
    return JSONResponse(status_code=200, content=report)


@router.get("/v1/ownership/projects")
async def get_ownership_projects() -> JSONResponse:
    """C1 が数えるのと同じ project の集合を返す。

    記録の store には触れない (``tests/unit/test_ownership_records.py::
    test_projects_route_does_not_touch_the_store``)。C1 と同じ関数で数える
    ことは ``tests/unit/test_ownership_records.py::
    test_projects_route_and_c1_share_one_project_reader`` で固定する。

    thread spirrow-magickit/T-ownership-projects-route (設計 msg-4044)。
    200 は ``{"projects": [...], "read_at": ...}`` で、
    ``projects`` は :func:`read_project_ids` の結果そのまま (``[]`` は
    「project が無い」で、失敗ではない)。``read_at`` は Magickit が upstream
    の読み取りを始める直前の UTC 時刻で、それ以上の鮮度は約束しない。

    読み切れなければ 503 ``OwnershipScopeIncomplete`` で ``projects`` を
    返さない (``tests/unit/test_ownership_records.py::
    test_projects_route_refuses_an_unreadable_listing``)。外向けの
    ``error`` は固定の文言で、例外の文字列は返さない。
    """
    from magickit.adapters.chatroom import ChatroomAdapter  # noqa: PLC0415

    settings = get_settings()
    adapter = ChatroomAdapter(base_url=settings.conclair_url, timeout=settings.conclair_timeout)
    read_at = datetime.now(UTC).strftime("%Y-%m-%dT%H:%M:%S.%fZ")
    try:
        projects = await read_project_ids(adapter)
    except ScopeIncomplete as exc:
        logger.warning("ownership projects: listing incomplete", reason=str(exc))
        return _projects_unavailable()
    except Exception as exc:  # noqa: BLE001 - 通信失敗も「読み切れない」
        logger.warning("ownership projects: listing raised", err=str(exc))
        return _projects_unavailable()
    finally:
        # close の失敗で、確定した応答 (200 / 503) を上書きしない
        # (``tests/unit/test_ownership_records.py::
        # test_projects_route_keeps_its_answer_when_close_fails``)。
        try:
            await adapter.close()
        except Exception as exc:  # noqa: BLE001
            logger.warning("ownership projects: adapter close raised", err=str(exc))
    return JSONResponse(status_code=200, content={"projects": projects, "read_at": read_at})


def _projects_unavailable() -> JSONResponse:
    return JSONResponse(
        status_code=503,
        content={
            "error_type": "OwnershipScopeIncomplete",
            "error": "the project listing could not be read whole",
            "details": {},
        },
    )


__all__ = [
    "LIST_LIMIT",
    "OPEN_STATUSES",
    "ScopeIncomplete",
    "enumerate_open_threads",
    "read_project_ids",
    "router",
]
