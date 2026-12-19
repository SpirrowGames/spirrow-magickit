"""HTTP surface of the executor pool (ADR-2026-10-09-23 unit 3).

Machine-facing, under ``/v1/executor-pool``. Executors call report /
claim / reject / heartbeat / complete; the Conductor calls create /
withdraw / lost and the reservation endpoints.

Claim token (T-executor-pool-claim-token, ruling D). A successful claim
answers 200 ``{"transitioned": true, "turn_request": ..., "claim_token":
...}``. The token appears at the top level of that one answer only, never
inside a row, and the store keeps only its hash (see
:mod:`magickit.executor_pool.store`). Heartbeat and complete require it as
``claim_token``. A call without it is 422. A wrong token, a token from another
claim, or a row claimed before tokens existed all answer the same 409
``{"transitioned": false}`` as any other refused transition, so the
answer does not show which check failed. ``completion_auth='token'`` on a
``done`` row means only that the caller presented the token issued for that
claim. It does not establish who the executor is.

A claim must carry ``"claim_token_capable": true``, the JSON ``true``
and nothing else. An executor built before tokens sends no such key, so its
claim is 422 and the row stays ``queued``: once this server is deployed,
no executor that cannot hold a token can make a ``claimed`` row. The
declaration is self-asserted, so it is not authentication. It also cannot
protect anything while the old server still runs: during an upgrade,
reservations stop new claims (see the PR's migration steps), and this
declaration is not a substitute for them.

Still unauthenticated, and recorded as a known limit: claim itself,
report, reject, and the Conductor's calls (create, withdraw, withdrawal,
lost, ack, reservations). Anyone inside the private network who claims a
``queued`` row first gets that turn and its token. What the token closes
is writing a false ``done`` over a run that is still going. Authenticating
the claimer would need per-executor secrets (option C, out of scope).
This surface must stay inside the private network.

422 answers on this router are redacted (:class:`_RedactedValidationRoute`):
each error is ``{"type", "field"}`` only. ``type`` is pydantic's error type
name. ``field`` is the last ``loc`` element when that element is a name the
route declares, and null otherwise. Nothing from the request body, such as
a token, an unknown key or an offending value, is echoed. Pins:
test_422_never_echoes_the_token and test_422_names_declared_fields_only.

INV-0: :func:`magickit.main.create_app` includes this router only when
``executor_pool_enabled`` is true. Off, every path here is 404 and
:func:`_get_store` is never called, so no table is ever created.

Executor names are checked for form only (letters, digits, ``_``, ``-``
-- the bare TOML key ``[executors.<name>]`` takes). Whether the name is
in the ledger, and refusing a wildcard ``*`` as a matter of policy, is
the Conductor's validation (ADR §7(f)); ``*`` failing the form check
here is incidental.

Every state transition answers 200 ``{"transitioned": true,
"turn_request": ...}`` or 409 ``{"transitioned": false}`` -- the same
shape for every transition, and nothing about the row is disclosed on
409 (the id may belong to another executor).

The idempotent calls the Conductor retries (unit 4 dependency) answer
differently, because a retry must be able to learn what its first attempt
did: create with an ``id`` answers 201 when it wrote the row and 200 with
the existing row otherwise; ``PUT .../withdrawal`` answers 200 ``{"outcome",
"turn_request"}`` on every call; ``GET .../{id}`` and ``POST .../ack`` read
or settle one row. Create and withdrawal refuse an id whose stored target
differs with 409 ``{"error": "request_id_mismatch"}`` and disclose nothing
more.
"""

from __future__ import annotations

import functools
from collections.abc import Callable, Coroutine, Iterable, Sequence
from typing import Annotated, Any, Literal

from fastapi import APIRouter, Path, Query, Request, Response
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse
from fastapi.routing import APIRoute
from pydantic import AfterValidator, BaseModel, ConfigDict, Field

from magickit.config import get_settings
from magickit.executor_pool.store import (
    DEFAULT_LIST_LIMIT,
    MAX_LIST_LIMIT,
    MAX_TTL_MINUTES,
    REQUEST_ID_PATTERN,
    ExecutorPoolStore,
    PoolConflictError,
)

#: ``loc`` sources FastAPI puts first; never request data.
_LOC_SOURCES = frozenset({"body", "path", "query", "header", "cookie"})


def _model_field_names(annotation: Any, seen: set[int]) -> set[str]:
    """Every field name of every pydantic model reachable from
    ``annotation`` (through nested models, ``list``/``dict``/``Optional``)."""
    names: set[str] = set()
    if isinstance(annotation, type) and issubclass(annotation, BaseModel):
        if id(annotation) in seen:
            return names
        seen.add(id(annotation))
        for name, info in annotation.model_fields.items():
            names.add(info.alias or name)
            names |= _model_field_names(info.annotation, seen)
        return names
    for arg in getattr(annotation, "__args__", ()) or ():
        names |= _model_field_names(arg, seen)
    return names


def _declared_names(route: APIRoute) -> frozenset[str]:
    """Names a route declares: its path / query / header / cookie / body
    parameters and, recursively, the fields of its body models. Taken from
    the route's own definitions; no list is kept by hand."""
    names = set(_LOC_SOURCES)
    dep = route.dependant
    params = (
        list(dep.path_params) + list(dep.query_params) + list(dep.header_params)
        + list(dep.cookie_params) + list(dep.body_params)
    )
    seen: set[int] = set()
    for param in params:
        names.add(param.alias)
        names.add(param.name)
        names |= _model_field_names(param.field_info.annotation, seen)
    return frozenset(names)


def redact_validation_errors(
    errors: Iterable[dict[str, Any]], declared: frozenset[str]
) -> list[dict[str, Any]]:
    """Pure: the redacted form of FastAPI validation errors. Keeps ``type``
    and, as ``field``, the last ``loc`` element only when it is a declared
    name. Keeps nothing else: ``msg``, ``input``, ``ctx`` and ``url`` are
    dropped. Unknown keys and list indexes become null.

    An ``extra_forbidden`` error's last ``loc`` element is always the
    request's own unknown key, never a declared field, so its ``field`` is
    null whatever the key's spelling, even when it happens to equal a
    ``loc`` source or a parameter name (``query``, ``executor``). Pin:
    tests/unit/test_executor_pool_claim_token.py::test_unknown_key_named_like_a_declared_name_is_not_echoed."""
    out: list[dict[str, Any]] = []
    for err in errors:
        loc: Sequence[Any] = err.get("loc") or ()
        last = loc[-1] if loc else None
        field = (
            last
            if err.get("type") != "extra_forbidden"
            and isinstance(last, str)
            and last in declared
            else None
        )
        out.append({"type": str(err.get("type", "")), "field": field})
    return out


class _RedactedValidationRoute(APIRoute):
    """Answers this router's 422s in the redacted form. Only this router
    uses it; the app's own validation handling is unchanged."""

    def get_route_handler(self) -> Callable[[Request], Coroutine[Any, Any, Response]]:
        handler = super().get_route_handler()
        declared = _declared_names(self)

        async def redacted(request: Request) -> Response:
            try:
                return await handler(request)
            except RequestValidationError as exc:
                return JSONResponse(
                    status_code=422,
                    content={"detail": redact_validation_errors(exc.errors(), declared)},
                )

        return redacted


router = APIRouter(
    prefix="/v1/executor-pool",
    tags=["executor-pool"],
    route_class=_RedactedValidationRoute,
)

_NAME_PATTERN = r"^[A-Za-z0-9_-]+$"
ExecutorName = Annotated[str, Field(pattern=_NAME_PATTERN)]
ExecutorPath = Annotated[str, Path(pattern=_NAME_PATTERN)]
NonEmpty = Annotated[str, Field(min_length=1)]
RequestIdPath = Annotated[str, Path(pattern=REQUEST_ID_PATTERN)]
Ttl = Annotated[int, Field(ge=1, le=MAX_TTL_MINUTES, strict=True)]
State = Literal["queued", "claimed", "done", "rejected", "withdrawn", "lost"]


@functools.lru_cache(maxsize=1)
def _get_store() -> ExecutorPoolStore:
    """Process-singleton store on the shared SQLite file. Tests patch this."""
    return ExecutorPoolStore(get_settings().db_path)


class _Strict(BaseModel):
    # Unknown keys are 422. For the report this is what keeps the ledger's
    # static facts (capabilities, slots, wol, clone paths) out of Magickit.
    model_config = ConfigDict(extra="forbid")


class CloneStatus(_Strict):
    clone_dirty: bool = Field(strict=True)


class ExecutorReport(_Strict):
    awake: bool = Field(strict=True)
    version: str | None = None
    free_slots: int = Field(ge=0, strict=True)
    clones: dict[NonEmpty, CloneStatus]
    sync_failure: str | None = None


class TurnRequestCreate(_Strict):
    id: Annotated[str, Field(pattern=REQUEST_ID_PATTERN)] | None = None
    project: NonEmpty
    thread_id: NonEmpty
    executor: ExecutorName
    tag: NonEmpty
    payload: dict[str, Any] = Field(default_factory=dict)


class WithdrawalBody(_Strict):
    project: NonEmpty
    thread_id: NonEmpty
    executor: ExecutorName


def _must_be_true(value: bool) -> bool:
    if value is not True:
        raise ValueError("claim_token_capable must be true")
    return value


#: JSON ``true`` only: strict refuses ``1``, ``1.0`` and ``"true"``, and the
#: validator refuses ``false``. Pin:
#: test_claim_without_capability_is_422_and_row_stays_queued.
TrueOnly = Annotated[bool, Field(strict=True), AfterValidator(_must_be_true)]


class ClaimBody(_Strict):
    executor: ExecutorName
    instance_id: NonEmpty
    identity: NonEmpty
    claim_token_capable: TrueOnly


class RejectBody(_Strict):
    executor: ExecutorName
    reason: NonEmpty


class InstanceBody(_Strict):
    executor: ExecutorName
    instance_id: NonEmpty
    claim_token: NonEmpty


class CompleteBody(InstanceBody):
    result: dict[str, Any] | None = None


class ReservationCreate(_Strict):
    executor: ExecutorName
    reserved_by: NonEmpty
    reason: NonEmpty
    ttl_minutes: Ttl


class ReservationExtend(_Strict):
    ttl_minutes: Ttl


def _transitioned(row: dict[str, Any] | None) -> Any:
    if row is None:
        return JSONResponse(status_code=409, content={"transitioned": False})
    return {"transitioned": True, "turn_request": row}


def _conflict(exc: PoolConflictError) -> JSONResponse:
    return JSONResponse(status_code=409, content={"error": exc.error})


# --- dynamic report --------------------------------------------------------


@router.put("/executors/{name}/report")
async def put_report(name: ExecutorPath, report: ExecutorReport) -> dict[str, Any]:
    clones = {p: c.model_dump() for p, c in report.clones.items()}
    return await _get_store().put_report(
        name,
        awake=report.awake,
        version=report.version,
        free_slots=report.free_slots,
        clones=clones,
        sync_failure=report.sync_failure,
    )


@router.get("/executors/reports")
async def list_reports(
    max_age_seconds: Annotated[int, Query(ge=1)],
) -> dict[str, Any]:
    """Required ``max_age_seconds``: the liveness interval is the
    Conductor's setting, passed on every read, never held here."""
    return {"reports": await _get_store().list_reports(max_age_seconds)}


# --- turn requests ---------------------------------------------------------


@router.post("/turn-requests", status_code=201)
async def create_turn_request(body: TurnRequestCreate) -> Any:
    fields = body.model_dump()
    request_id = fields.pop("id")
    try:
        row = await _get_store().create_turn_request(**fields, request_id=request_id)
    except PoolConflictError as exc:
        return _conflict(exc)
    if not row["created"]:
        return JSONResponse(status_code=200, content=row)
    return row


@router.get("/turn-requests/{request_id}")
async def get_turn_request(request_id: str) -> Any:
    row = await _get_store().get_turn_request(request_id)
    if row is None:
        return JSONResponse(status_code=404, content={"error": "not_found"})
    return row


@router.get("/turn-requests")
async def list_turn_requests(
    executor: Annotated[str | None, Query(pattern=_NAME_PATTERN)] = None,
    state: State | None = None,
    limit: Annotated[int, Query(ge=1, le=MAX_LIST_LIMIT)] = DEFAULT_LIST_LIMIT,
    cursor: Annotated[str | None, Query(min_length=1)] = None,
) -> Any:
    """One page, oldest first: ``{"turn_requests": [...], "next_cursor":
    str | null}``. ``limit`` always applies, filters or not. Paging is by the
    opaque ``cursor`` only; there is no ``offset``. A cursor that does not
    decode is 422."""
    try:
        return await _get_store().list_turn_requests(
            executor=executor, state=state, limit=limit, cursor=cursor
        )
    except ValueError as exc:
        return JSONResponse(status_code=422, content={"error": str(exc)})


@router.post("/turn-requests/{request_id}/claim")
async def claim(request_id: str, body: ClaimBody) -> Any:
    claimed = await _get_store().claim(
        request_id,
        executor=body.executor,
        instance_id=body.instance_id,
        identity=body.identity,
    )
    if claimed is None:
        return _transitioned(None)
    row, token = claimed
    return {"transitioned": True, "turn_request": row, "claim_token": token}


@router.post("/turn-requests/{request_id}/reject")
async def reject(request_id: str, body: RejectBody) -> Any:
    return _transitioned(
        await _get_store().reject(request_id, executor=body.executor, reason=body.reason)
    )


@router.post("/turn-requests/{request_id}/heartbeat")
async def heartbeat(request_id: str, body: InstanceBody) -> Any:
    return _transitioned(
        await _get_store().heartbeat(
            request_id,
            executor=body.executor,
            instance_id=body.instance_id,
            claim_token=body.claim_token,
        )
    )


@router.post("/turn-requests/{request_id}/complete")
async def complete(request_id: str, body: CompleteBody) -> Any:
    return _transitioned(
        await _get_store().complete(
            request_id,
            executor=body.executor,
            instance_id=body.instance_id,
            claim_token=body.claim_token,
            result=body.result,
        )
    )


@router.post("/turn-requests/{request_id}/withdraw")
async def withdraw(request_id: str) -> Any:
    return _transitioned(await _get_store().withdraw(request_id))


@router.put("/turn-requests/{request_id}/withdrawal")
async def withdrawal(request_id: RequestIdPath, body: WithdrawalBody) -> Any:
    try:
        return await _get_store().withdraw_idempotent(request_id, **body.model_dump())
    except PoolConflictError as exc:
        return _conflict(exc)


@router.post("/turn-requests/{request_id}/ack")
async def ack(request_id: str) -> Any:
    try:
        row = await _get_store().ack(request_id)
    except PoolConflictError as exc:
        return _conflict(exc)
    if row is None:
        return JSONResponse(status_code=404, content={"error": "not_found"})
    return row


@router.post("/turn-requests/{request_id}/lost")
async def lost(request_id: str) -> Any:
    return _transitioned(await _get_store().mark_lost(request_id))


# --- reservations ----------------------------------------------------------


@router.post("/reservations", status_code=201)
async def create_reservation(body: ReservationCreate) -> Any:
    try:
        return await _get_store().create_reservation(**body.model_dump())
    except PoolConflictError as exc:
        return _conflict(exc)


@router.post("/reservations/{name}/extend")
async def extend_reservation(name: ExecutorPath, body: ReservationExtend) -> Any:
    try:
        return await _get_store().extend_reservation(name, ttl_minutes=body.ttl_minutes)
    except PoolConflictError as exc:
        return _conflict(exc)


@router.post("/reservations/{name}/release")
async def release_reservation(name: ExecutorPath) -> Any:
    try:
        return await _get_store().release_reservation(name)
    except PoolConflictError as exc:
        return _conflict(exc)
