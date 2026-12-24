"""Identity-claim state on Magickit's SQLite (T48 stage 1, design v2 §1-§3).

Two tables:

- ``identity_claims`` -- one row per ``request_id``, kept for good. There is
  no DELETE anywhere in this module and no retention limit: every row is a
  tombstone that fixes the answer a ``request_id`` first got. Four states:

  - ``active``            -- the request holds the claim. ``claim_id`` set.
  - ``released``          -- released over MCP by the holder's own
    principal (stage 2, :meth:`IdentityClaimStore.release_by_owner`).
  - ``released_by_human`` -- released through the host CLI (:mod:`.recover`).
  - ``refused``           -- another request held the claim when this one was
    judged. No ``claim_id``. Kept so that a late resend of a refused request
    cannot take the claim after the holder releases (design v2 §4).

  Exclusivity is two layers: the decision runs inside ``BEGIN IMMEDIATE``
  (check for an active row, then insert), and the partial unique index
  ``ux_identity_claims_active`` on ``(project, identity_key) WHERE
  state='active'`` is the last line. Pin:
  ``tests/unit/test_identity_claim.py::test_concurrent_claims_one_wins_across_store_instances``.

- ``identity_claim_audit`` -- append-only, one row per release, written in
  the same transaction as the release.

Time is :func:`magickit.executor_pool.store.format_ts` (one fixed-width UTC
format, compared as strings), taken after ``BEGIN IMMEDIATE`` has the lock.

Liveness is judged at read time only (:meth:`IdentityClaimStore.list_claims`)
and never changes a row. Pin:
``tests/unit/test_identity_claim.py::test_unknown_liveness_does_not_release``.

No chatroom producer lives here: nothing in this module posts to a thread.
"""

from __future__ import annotations

import json
import re
import sqlite3
import uuid
from collections.abc import AsyncIterator, Callable
from contextlib import asynccontextmanager
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import aiosqlite

from magickit.executor_pool.store import (
    BUSY_TIMEOUT_MS,
    REQUEST_ID_PATTERN,
    format_ts,
    parse_ts,
)

STATES = ("active", "released", "released_by_human", "refused")

#: Which door a release came through.
VIA_HOST = "host-cli"
VIA_MCP = "mcp"

#: The arguments a ``request_id`` is bound to. A resend that differs in any
#: of them is ``request_id_mismatch`` (design v2 §2 step 2). Stage 2 adds
#: ``principal``, which the server sets from the verified token: a resend
#: under another principal is a mismatch, so a ``request_id`` alone does not
#: hand one principal's ``claim_id`` to another. Pin:
#: tests/unit/test_identity_claim.py::test_17_other_principal_resend_is_mismatch
BOUND_FIELDS = ("project", "identity_key", "thread_id", "executor", "principal")


def owner_refusal(row: dict[str, Any], principal: str | None) -> str | None:
    """The owner rule (stage 2 v2 §2): ``row.principal IS principal``.

    NULL matches only NULL. Returns ``owner_unknown`` (the row has no
    principal) or ``not_owner`` when they differ, else None. Used by
    heartbeat and resend; lookup and release refuse a NULL row first.
    Pin: tests/unit/test_identity_claim.py::test_18_heartbeat_owner_checks
    """
    if row.get("principal") == principal:
        return None
    return "owner_unknown" if row.get("principal") is None else "not_owner"

DEFAULT_LIST_LIMIT = 200
MAX_LIST_LIMIT = 1000


def _utcnow() -> datetime:
    return datetime.now(UTC)


class ClaimStoreError(Exception):
    """A store call refused for a reason the caller should see by name."""

    def __init__(self, error: str, message: str = "") -> None:
        super().__init__(message or error)
        self.error = error
        self.message = message or error


CURSOR_SEP = "|"
_REQUEST_ID_FULL = re.compile(REQUEST_ID_PATTERN)


def _parse_cursor(cursor: str) -> tuple[str, str]:
    """Split a list cursor into ``(claimed_at, request_id)`` or refuse it."""
    ts, sep, rid = str(cursor).rpartition(CURSOR_SEP)
    try:
        ok = (bool(sep) and _REQUEST_ID_FULL.fullmatch(rid) is not None
              and format_ts(parse_ts(ts)) == ts)
    except (ValueError, TypeError):
        ok = False
    if not ok:
        raise ClaimStoreError("invalid_cursor",
                              "cursor must be a next_cursor from a previous page")
    return ts, rid


def bound_mismatch(row: dict[str, Any], args: dict[str, Any]) -> list[str]:
    """Names of the bound fields in which ``args`` differ from ``row``."""
    return [f for f in BOUND_FIELDS if row[f] != args[f]]


class IdentityClaimStore:
    def __init__(
        self, db_path: str, clock: Callable[[], datetime] = _utcnow
    ) -> None:
        self.db_path = db_path
        self._clock = clock
        self._tables_ready = False
        Path(self.db_path).parent.mkdir(parents=True, exist_ok=True)

    def now(self) -> str:
        return format_ts(self._clock())

    # --- connection / transaction -----------------------------------------

    @asynccontextmanager
    async def _connect(self) -> AsyncIterator[aiosqlite.Connection]:
        async with aiosqlite.connect(self.db_path, isolation_level=None) as conn:
            await conn.execute(f"PRAGMA busy_timeout = {BUSY_TIMEOUT_MS}")
            conn.row_factory = aiosqlite.Row
            if not self._tables_ready:
                await self._create_tables(conn)
                self._tables_ready = True
            yield conn

    @asynccontextmanager
    async def _tx(self) -> AsyncIterator[tuple[aiosqlite.Connection, str]]:
        """``BEGIN IMMEDIATE``, then ``:now`` -- in that order."""
        async with self._connect() as conn:
            await conn.execute("BEGIN IMMEDIATE")
            try:
                yield conn, self.now()
            except BaseException:
                await conn.execute("ROLLBACK")
                raise
            await conn.execute("COMMIT")

    async def _create_tables(self, conn: aiosqlite.Connection) -> None:
        await conn.execute("""
            CREATE TABLE IF NOT EXISTS identity_claims (
                request_id        TEXT PRIMARY KEY,
                claim_id          TEXT UNIQUE,
                project           TEXT NOT NULL,
                identity_key      TEXT NOT NULL,
                identity_raw      TEXT NOT NULL,
                thread_id         TEXT NOT NULL,
                executor          TEXT NOT NULL,
                state             TEXT NOT NULL CHECK (state IN
                    ('active','released','released_by_human','refused')),
                principal         TEXT,
                instance_id       TEXT,
                cc_session_uuid   TEXT,
                claimed_at        TEXT NOT NULL,
                last_heartbeat_at TEXT,
                blocked_by        TEXT,
                released_at       TEXT,
                released_by       TEXT,
                release_via       TEXT,
                release_reason    TEXT,
                CHECK ((state = 'refused') = (claim_id IS NULL)),
                CHECK (state <> 'refused' OR blocked_by IS NOT NULL),
                CHECK (state <> 'active' OR released_at IS NULL),
                CHECK (state NOT IN ('released','released_by_human')
                    OR (released_at IS NOT NULL AND released_by IS NOT NULL))
            )
        """)
        await conn.execute("""
            CREATE UNIQUE INDEX IF NOT EXISTS ux_identity_claims_active
                ON identity_claims (project, identity_key)
                WHERE state = 'active'
        """)
        await conn.execute("""
            CREATE INDEX IF NOT EXISTS ix_identity_claims_project_state
                ON identity_claims (project, state, claimed_at)
        """)
        await conn.execute("""
            CREATE TABLE IF NOT EXISTS identity_claim_audit (
                id         INTEGER PRIMARY KEY AUTOINCREMENT,
                at         TEXT NOT NULL,
                event      TEXT NOT NULL,
                request_id TEXT,
                claim_id   TEXT,
                fields     TEXT NOT NULL DEFAULT '{}'
            )
        """)

    # --- reads ------------------------------------------------------------

    async def get_by_request(self, request_id: str) -> dict[str, Any] | None:
        """The row for ``request_id``, read without a lock (v2 §2 step 2)."""
        async with self._connect() as conn:
            return await self._row(conn, "request_id", request_id)

    async def get_by_claim(self, claim_id: str) -> dict[str, Any] | None:
        async with self._connect() as conn:
            return await self._row(conn, "claim_id", claim_id)

    @staticmethod
    async def _row(
        conn: aiosqlite.Connection, column: str, value: str
    ) -> dict[str, Any] | None:
        assert column in ("request_id", "claim_id")
        cur = await conn.execute(
            f"SELECT * FROM identity_claims WHERE {column} = ?", (value,)
        )
        row = await cur.fetchone()
        await cur.close()
        return dict(row) if row is not None else None

    @staticmethod
    async def _active_for(
        conn: aiosqlite.Connection, project: str, identity_key: str
    ) -> dict[str, Any] | None:
        cur = await conn.execute(
            "SELECT * FROM identity_claims WHERE project = ? AND identity_key = ?"
            " AND state = 'active'",
            (project, identity_key),
        )
        row = await cur.fetchone()
        await cur.close()
        return dict(row) if row is not None else None

    def liveness(self, row: dict[str, Any], stale_seconds: int) -> str | None:
        """``alive`` / ``unknown`` for an active row, ``None`` otherwise.

        Read-time only. ``unknown`` is a report, not a transition.
        """
        if row["state"] != "active":
            return None
        last = row["last_heartbeat_at"] or row["claimed_at"]
        age = self._clock() - parse_ts(last)
        return "unknown" if age > timedelta(seconds=stale_seconds) else "alive"

    async def list_claims(
        self,
        *,
        project: str | None = None,
        include_inactive: bool = False,
        stale_seconds: int,
        limit: int = DEFAULT_LIST_LIMIT,
        after: str | None = None,
    ) -> dict[str, Any]:
        """One page of claims, newest first.

        Returns ``{"claims", "truncated", "next_cursor"}``. ``limit`` is
        clamped to 1..MAX_LIST_LIMIT. One extra row is read to tell whether
        more rows match: then ``truncated`` is true and ``next_cursor`` is
        set, else it is None, so a cap never hides rows silently. Pin:
        tests/unit/test_identity_claim.py::test_list_reports_truncation_and_pages

        The continuation is a keyset cursor on the ordering key
        ``(claimed_at DESC, request_id ASC)`` of the last row returned, not
        an offset: a row on an earlier page that stops matching (e.g. a
        claim released between pages) does not shift the later pages, so a
        still-matching row is not skipped. Pin:
        tests/unit/test_identity_claim.py::test_list_cursor_survives_release_between_pages

        A malformed ``after`` raises :class:`ClaimStoreError`
        ``invalid_cursor``. Pin:
        tests/unit/test_identity_claim.py::test_list_rejects_malformed_cursor
        """
        limit = max(1, min(int(limit), MAX_LIST_LIMIT))
        where, params = [], []
        if project is not None:
            where.append("project = ?")
            params.append(project)
        if not include_inactive:
            where.append("state = 'active'")
        if after:
            cur_ts, cur_rid = _parse_cursor(after)
            where.append("(claimed_at < ? OR (claimed_at = ? AND request_id > ?))")
            params.extend([cur_ts, cur_ts, cur_rid])
        sql = "SELECT * FROM identity_claims"
        if where:
            sql += " WHERE " + " AND ".join(where)
        sql += " ORDER BY claimed_at DESC, request_id LIMIT ?"
        params.append(limit + 1)
        async with self._connect() as conn:
            cur = await conn.execute(sql, params)
            rows = [dict(r) for r in await cur.fetchall()]
            await cur.close()
        truncated = len(rows) > limit
        rows = rows[:limit]
        for row in rows:
            row["liveness"] = self.liveness(row, stale_seconds)
        next_cursor = (
            f"{rows[-1]['claimed_at']}{CURSOR_SEP}{rows[-1]['request_id']}"
            if truncated else None
        )
        return {"claims": rows, "truncated": truncated, "next_cursor": next_cursor}

    # --- claim ------------------------------------------------------------

    async def claim(
        self,
        *,
        request_id: str,
        project: str,
        identity_key: str,
        identity_raw: str,
        thread_id: str,
        executor: str,
        instance_id: str | None = None,
        principal: str | None = None,
    ) -> dict[str, Any]:
        """Decide one claim inside ``BEGIN IMMEDIATE`` (v2 §2 step 4).

        Returns ``{"kind": ..., "row": ..., ...}`` where ``kind`` is one of
        ``mismatch`` (with ``fields``), ``replayed``, ``refused`` (with the
        holder's row as ``holder``) or ``claimed``. The caller has already
        verified the identity; this method does not call out.
        """
        args = {
            "project": project,
            "identity_key": identity_key,
            "thread_id": thread_id,
            "executor": executor,
            "principal": principal,
        }
        async with self._tx() as (conn, now):
            # Two passes at most. The second runs only if an INSERT hit a
            # constraint, i.e. the first pass's reads missed a row; it reads
            # again inside the same transaction and decides from that.
            # Pin: tests/unit/test_identity_claim.py::test_integrity_error_rereads_and_replays
            for attempt in (1, 2):
                existing = await self._row(conn, "request_id", request_id)
                if existing is not None:
                    diff = bound_mismatch(existing, args)
                    if diff:
                        return {"kind": "mismatch", "row": existing, "fields": diff}
                    return {"kind": "replayed", "row": existing}

                holder = await self._active_for(conn, project, identity_key)
                row = {
                    "request_id": request_id,
                    "identity_raw": identity_raw,
                    "instance_id": instance_id,
                    "claimed_at": now,
                    **args,
                }
                if holder is not None:
                    row.update(state="refused", claim_id=None,
                               blocked_by=holder["claim_id"])
                else:
                    row.update(state="active", claim_id=str(uuid.uuid4()),
                               blocked_by=None)
                try:
                    await self._insert(conn, row)
                except sqlite3.IntegrityError:
                    if attempt == 2:
                        raise
                    continue
                if holder is not None:
                    return {"kind": "refused", "row": row, "holder": holder}
                return {"kind": "claimed", "row": row}
        raise AssertionError("unreachable")  # pragma: no cover

    @staticmethod
    async def _insert(conn: aiosqlite.Connection, row: dict[str, Any]) -> None:
        await conn.execute(
            "INSERT INTO identity_claims (request_id, claim_id, project,"
            " identity_key, identity_raw, thread_id, executor, state,"
            " principal, instance_id, claimed_at, blocked_by) VALUES"
            " (:request_id, :claim_id, :project, :identity_key, :identity_raw,"
            " :thread_id, :executor, :state, :principal, :instance_id,"
            " :claimed_at, :blocked_by)",
            row,
        )

    # --- heartbeat --------------------------------------------------------

    async def heartbeat(
        self, claim_id: str, cc_session_uuid: str | None = None,
        *, principal: str | None = None,
    ) -> dict[str, Any]:
        """``{"result": "ok"|"stale"|"not_found"|"owner_unknown"|"not_owner", "row"}``.

        Only an ``active`` row whose principal ``IS`` the caller's is
        touched (:func:`owner_refusal`; NULL matches only NULL). Pins:
        tests/unit/test_identity_claim.py::test_heartbeat_on_released_claim_is_stale
        and ::test_18_heartbeat_owner_checks
        """
        async with self._tx() as (conn, now):
            cur = await conn.execute(
                "UPDATE identity_claims SET last_heartbeat_at = :now,"
                " cc_session_uuid = COALESCE(:uuid, cc_session_uuid)"
                " WHERE claim_id = :claim_id AND state = 'active'"
                " AND principal IS :principal RETURNING *",
                {"now": now, "uuid": cc_session_uuid or None, "claim_id": claim_id,
                 "principal": principal},
            )
            updated = await cur.fetchone()
            await cur.close()
            if updated is not None:
                return {"result": "ok", "row": dict(updated)}
            row = await self._row(conn, "claim_id", claim_id)
            if row is None:
                return {"result": "not_found", "row": None}
            refusal = owner_refusal(row, principal)
            if refusal is not None:
                return {"result": refusal, "row": row}
            return {"result": "stale", "row": row}

    # --- release by the owner over MCP (stage 2) --------------------------

    async def release_by_owner(
        self, claim_id: str, *, principal: str, reason: str
    ) -> dict[str, Any]:
        """Move an ``active`` claim held by ``principal`` to ``released``.

        ``{"result": "released"|"not_found"|"owner_unknown"|"not_owner"|"stale", "row"}``,
        judged in that order (stage 2 v1 §3). The release is one conditional
        UPDATE inside ``BEGIN IMMEDIATE``; when it matches nothing the row is
        read again and judged, so of a concurrent MCP and CLI release only
        one wins. The audit row is written in the same transaction. Pins:
        tests/unit/test_identity_claim.py::test_12_mcp_release_refusals and
        ::test_16_concurrent_mcp_and_cli_release_one_wins
        """
        if not principal:
            raise ClaimStoreError("unauthenticated", "no verified principal")
        if not reason.strip():
            raise ClaimStoreError("reason_required", "say why it is released")
        async with self._tx() as (conn, now):
            cur = await conn.execute(
                "UPDATE identity_claims SET state = 'released',"
                " released_at = :now, released_by = :by, release_via = :via,"
                " release_reason = :reason"
                " WHERE claim_id = :claim_id AND state = 'active'"
                " AND principal = :by RETURNING *",
                {"now": now, "by": principal, "via": VIA_MCP, "reason": reason,
                 "claim_id": claim_id},
            )
            updated = await cur.fetchone()
            await cur.close()
            if updated is None:
                row = await self._row(conn, "claim_id", claim_id)
                if row is None:
                    return {"result": "not_found", "row": None}
                if row["principal"] is None:
                    return {"result": "owner_unknown", "row": row}
                if row["principal"] != principal:
                    return {"result": "not_owner", "row": row}
                return {"result": "stale", "row": row}
            row = dict(updated)
            await self._audit(conn, now, "released", row, principal, VIA_MCP, reason)
            return {"result": "released", "row": row}

    @staticmethod
    async def _audit(
        conn: aiosqlite.Connection, now: str, event: str, row: dict[str, Any],
        actor: str, via: str, reason: str,
    ) -> None:
        await conn.execute(
            "INSERT INTO identity_claim_audit (at, event, request_id,"
            " claim_id, fields) VALUES (?, ?, ?, ?, ?)",
            (
                now,
                event,
                row["request_id"],
                row["claim_id"],
                json.dumps(
                    {"actor": actor, "via": via, "reason": reason,
                     "project": row["project"],
                     "identity_key": row["identity_key"],
                     "thread_id": row["thread_id"],
                     "executor": row["executor"]},
                    ensure_ascii=False,
                ),
            ),
        )

    # --- release by a human on the host ----------------------------------

    async def release_by_human(
        self, claim_id: str, *, released_by: str, reason: str, via: str = VIA_HOST
    ) -> dict[str, Any]:
        """Move an ``active`` claim to ``released_by_human`` and audit it.

        ``{"result": "released"|"stale"|"not_found", "row": ...}``. Not
        reachable from MCP: the MCP ``identity_release`` goes through
        :meth:`release_by_owner` only. Pin:
        tests/unit/test_identity_claim.py::test_11_owner_release_and_cli_release
        """
        if not released_by.strip():
            raise ClaimStoreError("released_by_required", "say who is releasing")
        if not reason.strip():
            raise ClaimStoreError("reason_required", "say why it is released")
        async with self._tx() as (conn, now):
            cur = await conn.execute(
                "UPDATE identity_claims SET state = 'released_by_human',"
                " released_at = :now, released_by = :by, release_via = :via,"
                " release_reason = :reason"
                " WHERE claim_id = :claim_id AND state = 'active' RETURNING *",
                {"now": now, "by": released_by, "via": via, "reason": reason,
                 "claim_id": claim_id},
            )
            updated = await cur.fetchone()
            await cur.close()
            if updated is None:
                row = await self._row(conn, "claim_id", claim_id)
                if row is None:
                    return {"result": "not_found", "row": None}
                return {"result": "stale", "row": row}
            row = dict(updated)
            await self._audit(conn, now, "released_by_human", row, released_by,
                              via, reason)
            return {"result": "released", "row": row}

    async def read_audit(self) -> list[dict[str, Any]]:
        async with self._connect() as conn:
            cur = await conn.execute(
                "SELECT * FROM identity_claim_audit ORDER BY id"
            )
            rows = [dict(r) for r in await cur.fetchall()]
            await cur.close()
        for row in rows:
            row["fields"] = json.loads(row["fields"])
        return rows


__all__ = [
    "BOUND_FIELDS",
    "REQUEST_ID_PATTERN",
    "STATES",
    "VIA_HOST",
    "VIA_MCP",
    "ClaimStoreError",
    "IdentityClaimStore",
    "bound_mismatch",
    "owner_refusal",
]
