"""Identity-claim MCP tools (T48 stage 1, design v2 §2 / §2').

Registered only when ``identity_claim_enabled`` is true; with it off this
module adds nothing to the MCP tool list. Pin:
``tests/unit/test_identity_claim.py::test_tools_absent_when_disabled``.

Not on the ADR-2026-12-06-26 read-only proxy allowlist, and not added to it
(design v1 §2, unchanged in v2).

Response contract (v2 §2'):

============================  ================  ============  ============================
case                          ``state``         ``outcome``   also
============================  ================  ============  ============================
first claim                   ``active``        ``claimed``   ``claim_id``
refused                       ``refused``       ``refused``   ``holder`` (thread_id,
                                                              executor, claimed_at,
                                                              liveness)
resend of a judged request    the stored state  ``replayed``  ``claim_id`` if any; stored
                                                              fields only, no holder
error                         --                --            ``error``, ``message``
============================  ================  ============  ============================

The Conductor spawns only on ``state == "active"``; ``outcome`` is not part
of that decision.

Order of ``identity_claim`` (v2 §2): local form checks and ADR-11
normalisation, then the stored row for ``request_id`` (no lock, no Prismind
call), then -- only for an unrecorded request -- Prismind, then the write
transaction, which checks ``request_id`` again. A judged request's resend is
therefore answered from the database whatever state Prismind is in. Pin:
``tests/unit/test_identity_claim.py::test_replay_does_not_call_prismind_when_it_is_down``.

No chatroom producer lives here: nothing in this module posts to a thread.
"""

from __future__ import annotations

import re
from typing import Any

from fastmcp import FastMCP

from magickit.config import Settings
from magickit.core.identity_normalize import normalize_identity_key
from magickit.identity_claim.store import (
    DEFAULT_LIST_LIMIT,
    REQUEST_ID_PATTERN,
    ClaimStoreError,
    IdentityClaimStore,
)
from magickit.utils.logging import get_logger

logger = get_logger(__name__)

_REQUEST_ID_RE = re.compile(REQUEST_ID_PATTERN)

#: The fields a replay or a lookup returns from the stored row.
_STORED_FIELDS = (
    "request_id", "project", "identity_key", "thread_id", "executor",
    "claimed_at",
)

_RELEASE_DISABLED_MESSAGE = (
    "identity_release is disabled on MCP in stage 1. A claim is released on "
    "the Magickit host with `python -m magickit.identity_claim.recover "
    "<claim_id> --by <name> --reason <text>`."
)


def _error(error: str, message: str, **extra: Any) -> dict[str, Any]:
    return {"ok": False, "error": error, "message": message, **extra}


def _make_store(settings: Settings) -> IdentityClaimStore:
    """The claim store on the shared SQLite file. Tests patch this."""
    return IdentityClaimStore(settings.db_path)


async def _verify_identity(identity: str) -> tuple[str, str]:
    """``("registered"|"not_registered"|"unverifiable", reason)``.

    Prismind ``get_identity`` through the chatroom gate's lookup (parse, do
    not coerce; as given, then by ADR-11 key). Anything that is not a
    verdict -- an outage, a malformed answer, an exception here -- is
    ``unverifiable``, and the caller refuses (fail-closed). Pin:
    tests/unit/test_identity_claim.py::test_unregistered_and_unverifiable_write_nothing
    """
    from magickit.mcp.tools import chatroom as chatroom_tools  # noqa: PLC0415

    try:
        lookup = await chatroom_tools._lookup_identity_normalized(identity)
    except Exception as exc:
        return "unverifiable", str(exc).strip() or type(exc).__name__
    if lookup.is_unavailable:
        return "unverifiable", lookup.reason_or_raise()
    if not lookup.found:
        return "not_registered", ""
    return "registered", ""


def _stored(row: dict[str, Any]) -> dict[str, Any]:
    out = {k: row[k] for k in _STORED_FIELDS}
    if row.get("claim_id"):
        out["claim_id"] = row["claim_id"]
    return out


async def identity_claim_flow(
    store: IdentityClaimStore,
    *,
    project: str,
    identity: str,
    thread_id: str,
    executor: str,
    request_id: str,
    instance_id: str = "",
    stale_seconds: int,
) -> dict[str, Any]:
    """The body of ``identity_claim``, callable without MCP."""
    # Step 1: local checks only.
    if not isinstance(request_id, str) or not _REQUEST_ID_RE.fullmatch(request_id):
        return _error("invalid_request_id",
                      f"request_id must match {REQUEST_ID_PATTERN}")
    for name, value in (("project", project), ("identity", identity),
                        ("thread_id", thread_id), ("executor", executor)):
        if not isinstance(value, str) or not value.strip():
            return _error("invalid_argument", f"{name} must be a non-empty string")
    identity_key = normalize_identity_key(identity)
    if not identity_key:
        return _error("invalid_argument", "identity has an empty ADR-11 key")
    args = {"project": project, "identity_key": identity_key,
            "thread_id": thread_id, "executor": executor}

    # Step 2: a judged request is answered from the database. No Prismind.
    existing = await store.get_by_request(request_id)
    if existing is not None:
        return _answer_existing(existing, args)

    # Step 3: only an unrecorded request reaches Prismind. Nothing is written
    # on either refusal, so the same request_id may be retried.
    verdict, reason = await _verify_identity(identity)
    if verdict == "not_registered":
        return _error("identity_not_registered",
                      f"{identity!r} is not a registered identity")
    if verdict != "registered":
        return _error("identity_unverifiable",
                      f"could not verify {identity!r}: {reason}")

    # Step 4: decide inside BEGIN IMMEDIATE; request_id is checked again there.
    decided = await store.claim(
        request_id=request_id,
        identity_raw=identity,
        instance_id=instance_id or None,
        **args,
    )
    kind, row = decided["kind"], decided["row"]
    if kind in ("mismatch", "replayed"):
        return _answer_existing(row, args)
    if kind == "refused":
        holder = decided["holder"]
        logger.info("identity claim refused", request_id=request_id,
                    project=project, identity_key=identity_key)
        return {
            "ok": True,
            "state": "refused",
            "outcome": "refused",
            "request_id": request_id,
            "holder": {
                "thread_id": holder["thread_id"],
                "executor": holder["executor"],
                "claimed_at": holder["claimed_at"],
                "liveness": store.liveness(holder, stale_seconds),
            },
        }
    logger.info("identity claimed", request_id=request_id, project=project,
                identity_key=identity_key, claim_id=row["claim_id"])
    return {"ok": True, "state": "active", "outcome": "claimed", **_stored(row)}


def _answer_existing(row: dict[str, Any], args: dict[str, Any]) -> dict[str, Any]:
    diff = [f for f in args if row[f] != args[f]]
    if diff:
        return _error(
            "request_id_mismatch",
            "request_id was already used with different arguments: "
            + ", ".join(diff),
            fields=diff,
        )
    return {"ok": True, "state": row["state"], "outcome": "replayed", **_stored(row)}


def register_tools(mcp: FastMCP, settings: Settings) -> None:
    if not settings.identity_claim_enabled:
        return

    # The identity check reads Prismind through the chatroom module's
    # adapter, which needs its settings bound.
    from magickit.mcp.tools import chatroom as chatroom_tools  # noqa: PLC0415

    chatroom_tools.configure(settings)
    stale_seconds = settings.identity_claim_stale_seconds

    @mcp.tool()
    async def identity_claim(
        project: str,
        identity: str,
        thread_id: str,
        executor: str,
        request_id: str,
        instance_id: str = "",
    ) -> dict[str, Any]:
        """Take the exclusive claim on `identity` in `project` (idempotent).

        USE THIS WHEN: the Conductor is about to spawn `identity` for
        `thread_id` on `executor`. Spawn only when the answer has
        `state == "active"`.

        Args:
            project: the project the claim is scoped to.
            identity: the persona name; compared by its ADR-11 key, and
                verified against Prismind's identity registry.
            thread_id: the thread the spawn is for.
            executor: the executor that will run it.
            request_id: one per spawn attempt, never reused for another
                attempt (`^[A-Za-z0-9_-]{1,64}$`). A resend with the same
                arguments returns the first answer (`outcome="replayed"`);
                with different arguments, `request_id_mismatch`.
            instance_id: optional, for display.

        Returns:
            Success: {"ok": true, "state", "outcome", "request_id", ...}.
            `outcome` is `claimed` (with `claim_id`), `refused` (with
            `holder`) or `replayed` (the stored state; `claim_id` if any).
            Error: {"ok": false, "error", "message"}, `error` in
            {"invalid_request_id", "invalid_argument", "request_id_mismatch",
            "identity_not_registered", "identity_unverifiable"}.
        """
        return await identity_claim_flow(
            _make_store(settings),
            project=project, identity=identity, thread_id=thread_id,
            executor=executor, request_id=request_id, instance_id=instance_id,
            stale_seconds=stale_seconds,
        )

    @mcp.tool()
    async def identity_claim_lookup(request_id: str) -> dict[str, Any]:
        """The stored answer for `request_id`, without taking anything.

        Returns:
            {"ok": true, "found": false} or
            {"ok": true, "found": true, "state", "request_id", "project",
             "identity_key", "thread_id", "executor", "claimed_at",
             "claim_id"?}
        """
        if not isinstance(request_id, str) or not _REQUEST_ID_RE.fullmatch(request_id):
            return _error("invalid_request_id",
                          f"request_id must match {REQUEST_ID_PATTERN}")
        row = await _make_store(settings).get_by_request(request_id)
        if row is None:
            return {"ok": True, "found": False}
        return {"ok": True, "found": True, "state": row["state"], **_stored(row)}

    @mcp.tool()
    async def identity_heartbeat(
        claim_id: str, cc_session_uuid: str = ""
    ) -> dict[str, Any]:
        """Report that the holder of `claim_id` is alive.

        Returns:
            {"ok": true, "state": "active", "last_heartbeat_at"} or
            {"ok": false, "error": "stale", "state"} when the claim is no
            longer active, or {"ok": false, "error": "not_found"}.
        """
        if not isinstance(claim_id, str) or not claim_id.strip():
            return _error("invalid_argument", "claim_id must be a non-empty string")
        result = await _make_store(settings).heartbeat(
            claim_id, cc_session_uuid or None
        )
        if result["result"] == "ok":
            return {"ok": True, "state": "active",
                    "last_heartbeat_at": result["row"]["last_heartbeat_at"]}
        if result["result"] == "stale":
            return _error("stale", "the claim is not active",
                          state=result["row"]["state"])
        return _error("not_found", "no such claim_id")

    @mcp.tool()
    async def identity_claim_list(
        project: str = "",
        include_inactive: bool = False,
        limit: int = DEFAULT_LIST_LIMIT,
        cursor: str = "",
    ) -> dict[str, Any]:
        """List claims, newest first; active only unless `include_inactive`.

        One page holds at most `limit` rows (default 200, clamped to 1..1000). When more
        rows match, the answer says `truncated: true` and gives
        `next_cursor`; pass it back as `cursor` for the next page. Pin:
        tests/unit/test_identity_claim.py::test_list_reports_truncation_and_pages
        The cursor is the last row's ordering key, so releasing a listed
        claim between pages does not skip a still-active one. Pin:
        tests/unit/test_identity_claim.py::test_list_cursor_survives_release_between_pages

        `liveness` (active rows only) is `alive` or `unknown`, judged at read
        time from the last heartbeat. `unknown` changes nothing: the claim
        stays active until a human releases it on the host.
        """
        try:
            page = await _make_store(settings).list_claims(
                project=project or None,
                include_inactive=include_inactive,
                stale_seconds=stale_seconds,
                limit=limit,
                after=cursor or None,
            )
        except ClaimStoreError as exc:
            return _error(exc.error, exc.message)
        return {"ok": True, **page}

    @mcp.tool()
    async def identity_release(claim_id: str = "", reason: str = "") -> dict[str, Any]:
        """Disabled in stage 1: always `release_disabled`.

        The arguments are not read, and the store is not opened, so the
        answer says nothing about whether `claim_id` exists. Release is on
        the host: `python -m magickit.identity_claim.recover`.
        """
        return _error("release_disabled", _RELEASE_DISABLED_MESSAGE)
