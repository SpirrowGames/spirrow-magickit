"""Executor-pool state on Magickit's SQLite (ADR-2026-10-09-23 unit 3).

Three tables, and only these three:

- ``executor_reports`` -- the executor's *dynamic* report. One row per
  executor, overwritten whole on every tick (``INSERT OR REPLACE``): a
  project present last tick and absent now is gone. Staleness is judged
  at read time against a ``max_age_seconds`` the caller supplies; nothing
  sweeps. Static facts (capabilities, slots, wol, clone paths) live in the
  Conductor's ledger and are refused at the API, never stored here.
- ``turn_requests`` -- a turn request and the occupancy of its thread.
  Six states, four of them terminal (``done``, ``rejected``,
  ``withdrawn``, ``lost``; no transition leaves them). Occupancy is the
  partial unique index on ``(project, thread_id)`` over ``queued`` /
  ``claimed``. There is no FK on ``executor``: the ledger is not in a
  database, and refusing a name the ledger does not know is the
  Conductor's job (ADR §7(f)).

  Unit 4 adds idempotency for the Conductor's retries: a caller-chosen
  id on create (a repeat returns the row as it stands now), the
  withdrawal :meth:`ExecutorPoolStore.withdraw_idempotent` (which leaves
  a ``withdrawn`` tombstone, ``origin='withdraw'``, for an id not created
  yet), and :meth:`ExecutorPoolStore.ack` (``acked_at`` set, ``result``
  dropped, state stays ``done``, the row kept). These three answer with
  the row or a named 409, not ``{"transitioned": false}``. Every row read
  carries ``status``: the state, with ``queued`` as ``pending`` and
  ``done`` as ``completed`` / ``acked``. Every test named as a pin in this
  module's unit-4 comments lives in
  ``tests/unit/test_turn_request_idempotency.py``.
- ``executor_reservations`` -- one row per executor, no history. Whether
  a reservation is in force is decided at read time by
  ``released_at IS NULL AND expires_at > :now``.

Every transition is one ``UPDATE ... WHERE id=:id AND state=<from> ...
RETURNING``. Zero rows means "not transitioned" and the row is untouched;
the store returns ``None`` and the API answers 409 ``{"transitioned":
false}``. Any move into a terminal state writes ``finished_at``.

INVARIANT: no ``queued`` row is addressed to an executor that holds a
reservation in force. It holds because the only way a reservation comes
into force is :meth:`ExecutorPoolStore.create_reservation`, which moves
that executor's ``queued`` rows to ``rejected(executor_reserved)`` in the
same ``BEGIN IMMEDIATE`` transaction, and :meth:`create_turn_request`
refuses (in its own ``BEGIN IMMEDIATE``) while a reservation is in force.
Extension only applies to a reservation already in force; release and
expiry only take one out of force. That is why claim carries no
reservation check: a claim on such a row finds it already ``rejected``
and matches zero rows.

Time: ``:now`` is produced by :func:`format_ts` -- UTC, microseconds,
always ``YYYY-MM-DDTHH:MM:SS.ffffffZ`` (27 characters). SQLite compares
these as strings, so a second format would silently break the expiry
check. ``:now`` is taken *after* ``BEGIN IMMEDIATE`` has the write lock,
so a writer that waited on the lock never judges with a stale clock.

No chatroom producer lives here: nothing in this module posts to a
thread.

INV-0: nothing here runs unless ``executor_pool_enabled`` is true. Tables
are created on first use of a store instance, and with the setting off no
instance is ever constructed (see :mod:`magickit.executor_pool.api`).

Claim token (T-executor-pool-claim-token, ruling D). A successful claim
draws a random token, stores only its sha256 hex in ``claim_token_hash``
(in the same ``UPDATE`` that moves the row to ``claimed``) and hands the
plaintext back once, to the claimer. Heartbeat and complete must present
it: inside one ``BEGIN IMMEDIATE`` the row is read, its state, executor,
instance and a non-NULL hash are checked, the presented token's hash is
compared with :func:`hmac.compare_digest`, and only then is the row
written, under ``WHERE ... claim_token_hash = <the hash just read>``. Every
way of failing is the same ``None`` (HTTP 409); there is no bypass for a
row without a hash. Leaving ``claimed`` (complete or lost) clears the hash,
so no terminal row keeps token material. A complete accepted this way sets
``completion_auth='token'``; a ``done`` written before tokens existed keeps
it NULL. All it proves is that the caller presented the token issued for
that claim -- not who the executor is. ``claim_token_hash`` never leaves
this module: :func:`_request_dict`, the only exit of a turn-request row,
drops it. Pins: ``tests/unit/test_executor_pool_claim_token.py``.
"""

from __future__ import annotations

import base64
import hashlib
import hmac
import json
import re
import secrets
import sqlite3
import uuid
from collections.abc import AsyncIterator, Callable
from contextlib import asynccontextmanager
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import aiosqlite

#: All six states. The last four are terminal.
STATES = ("queued", "claimed", "done", "rejected", "withdrawn", "lost")
TERMINAL_STATES = ("done", "rejected", "withdrawn", "lost")

#: Form of a caller-supplied turn-request id.
REQUEST_ID_PATTERN = r"^[A-Za-z0-9_-]{1,64}$"
_REQUEST_ID_RE = re.compile(REQUEST_ID_PATTERN)

#: ``status``: the caller-facing name of a row's state. Only ``queued`` and
#: ``done`` are renamed, and ``done`` splits on ``acked_at``.
_STATUS = {"queued": "pending", "claimed": "claimed", "rejected": "rejected",
           "withdrawn": "withdrawn", "lost": "lost"}

#: The three answers of :meth:`ExecutorPoolStore.withdraw_idempotent`.
WITHDRAW_OUTCOMES = ("withdrawn", "claimed", "completed")

#: Reason written by reservation creation; nothing else writes it.
EXECUTOR_RESERVED = "executor_reserved"

#: Provisional upper bound on a reservation's TTL (24 hours, D13).
MAX_TTL_MINUTES = 24 * 60

#: How long a writer waits on SQLite's write lock before failing.
BUSY_TIMEOUT_MS = 5000

_TS_FORMAT = "%Y-%m-%dT%H:%M:%S.%fZ"


def format_ts(moment: datetime) -> str:
    """The one timestamp format this module writes and compares."""
    if moment.tzinfo is None:
        raise ValueError("timestamps must be timezone-aware")
    return moment.astimezone(UTC).strftime(_TS_FORMAT)


def parse_ts(text: str) -> datetime:
    return datetime.strptime(text, _TS_FORMAT).replace(tzinfo=UTC)


def _utcnow() -> datetime:
    return datetime.now(UTC)


def new_claim_token() -> str:
    """A fresh claim token: 256 random bits, URL-safe text."""
    return secrets.token_urlsafe(32)


def hash_claim_token(token: str) -> str:
    """What is stored for a token: its sha256, hex (64 characters). The
    token is 256 random bits, so a fast hash is enough."""
    return hashlib.sha256(token.encode("utf-8")).hexdigest()


#: Compared against when a row has no usable hash, so a refused call still
#: runs one comparison. Not the hash of any token anyone holds.
_NO_HASH = "0" * 64


class PoolConflictError(Exception):
    """A create/extend/release refused because of current state (HTTP 409)."""

    def __init__(self, error: str) -> None:
        super().__init__(error)
        self.error = error


_ACTIVE_RESERVATION = (
    "SELECT 1 FROM executor_reservations "
    "WHERE executor = :executor AND released_at IS NULL AND expires_at > :now"
)


#: Page size of ``list_turn_requests`` when none is asked for, and its cap.
DEFAULT_LIST_LIMIT = 200
MAX_LIST_LIMIT = 1000

#: One index per list shape, keyed by (filters on executor, filters on state).
_LIST_INDEX = {
    (True, True): "ix_turn_requests_state_executor_order",
    (False, True): "ix_turn_requests_state_order",
    (True, False): "ix_turn_requests_executor_order",
    (False, False): "ix_turn_requests_order",
}
_LIST_INDEX_COLUMNS = {
    "ix_turn_requests_state_executor_order": "state, executor, created_at, id",
    "ix_turn_requests_state_order": "state, created_at, id",
    "ix_turn_requests_executor_order": "executor, created_at, id",
    "ix_turn_requests_order": "created_at, id",
}


def encode_cursor(created_at: str, request_id: str) -> str:
    """Opaque page cursor: the last row's ``(created_at, id)`` as base64url
    JSON. ``created_at`` is written once at insert and never changes, and
    ``id`` breaks ties between rows of the same instant, so the key is a
    total, stable order."""
    raw = json.dumps([created_at, request_id], separators=(",", ":"))
    return base64.urlsafe_b64encode(raw.encode()).decode().rstrip("=")


def decode_cursor(cursor: str) -> tuple[str, str]:
    """Inverse of :func:`encode_cursor`; ``ValueError`` on anything else."""
    try:
        padded = cursor + "=" * (-len(cursor) % 4)
        value = json.loads(base64.urlsafe_b64decode(padded.encode("ascii")))
    except (ValueError, UnicodeError) as exc:
        raise ValueError("malformed cursor") from exc
    if (
        not isinstance(value, list)
        or len(value) != 2
        or not all(isinstance(v, str) for v in value)
        or not value[1]
    ):
        raise ValueError("malformed cursor")
    created_at, request_id = value
    parse_ts(created_at)  # ValueError unless it is the one format
    if format_ts(parse_ts(created_at)) != created_at:
        raise ValueError("malformed cursor")
    return created_at, request_id


class ExecutorPoolStore:
    def __init__(
        self,
        db_path: str,
        clock: Callable[[], datetime] = _utcnow,
        token_factory: Callable[[], str] = new_claim_token,
    ) -> None:
        self.db_path = db_path
        self._clock = clock
        self._token_factory = token_factory
        self._tables_ready = False
        Path(self.db_path).parent.mkdir(parents=True, exist_ok=True)

    def now(self) -> str:
        return format_ts(self._clock())

    # --- connection / transaction -----------------------------------------

    @asynccontextmanager
    async def _connect(self) -> AsyncIterator[aiosqlite.Connection]:
        # isolation_level=None: no implicit BEGIN; every write below opens
        # its own BEGIN IMMEDIATE.
        async with aiosqlite.connect(self.db_path, isolation_level=None) as conn:
            await conn.execute(f"PRAGMA busy_timeout = {BUSY_TIMEOUT_MS}")
            conn.row_factory = aiosqlite.Row
            if not self._tables_ready:
                await self._create_tables(conn)
                self._tables_ready = True
            yield conn

    @asynccontextmanager
    async def _tx(self) -> AsyncIterator[tuple[aiosqlite.Connection, str]]:
        """``BEGIN IMMEDIATE``, then ``:now`` -- in that order (module doc)."""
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
            CREATE TABLE IF NOT EXISTS executor_reports (
                executor     TEXT PRIMARY KEY,
                reported_at  TEXT NOT NULL,
                awake        INTEGER NOT NULL CHECK (awake IN (0, 1)),
                version      TEXT,
                free_slots   INTEGER NOT NULL CHECK (free_slots >= 0),
                clones       TEXT NOT NULL,
                sync_failure TEXT
            )
        """)
        await conn.execute("""
            CREATE TABLE IF NOT EXISTS turn_requests (
                id            TEXT PRIMARY KEY,
                project       TEXT NOT NULL,
                thread_id     TEXT NOT NULL,
                executor      TEXT NOT NULL,
                tag           TEXT NOT NULL,
                payload       TEXT NOT NULL DEFAULT '{}',
                state         TEXT NOT NULL CHECK (state IN
                    ('queued','claimed','done','rejected','withdrawn','lost')),
                reject_reason TEXT,
                result        TEXT,
                created_at    TEXT NOT NULL,
                claimed_at    TEXT,
                heartbeat_at  TEXT,
                instance_id   TEXT,
                identity      TEXT,
                finished_at   TEXT,
                acked_at      TEXT CHECK (acked_at IS NULL OR state = 'done'),
                origin        TEXT NOT NULL DEFAULT 'create'
                    CHECK (origin IN ('create', 'withdraw')),
                claim_token_hash TEXT CHECK (claim_token_hash IS NULL
                    OR (state = 'claimed' AND length(claim_token_hash) = 64)),
                completion_auth  TEXT CHECK (completion_auth IS NULL
                    OR (completion_auth = 'token' AND state = 'done')),
                CHECK (state <> 'claimed' OR (claimed_at IS NOT NULL
                    AND heartbeat_at IS NOT NULL AND instance_id IS NOT NULL
                    AND identity IS NOT NULL)),
                CHECK (state NOT IN ('done','rejected','withdrawn','lost')
                    OR finished_at IS NOT NULL),
                CHECK (state <> 'queued' OR (claimed_at IS NULL
                    AND heartbeat_at IS NULL AND instance_id IS NULL
                    AND identity IS NULL))
            )
        """)
        # A database created before ``acked_at`` / ``origin`` /
        # ``claim_token_hash`` / ``completion_auth`` existed keeps its old
        # table (``CREATE TABLE IF NOT EXISTS`` does not touch it), so the
        # columns are added here. Their CHECKs are column constraints, the
        # only kind ``ADD COLUMN`` can carry; existing rows get ``acked_at``,
        # ``claim_token_hash`` and ``completion_auth`` NULL and ``origin``
        # 'create', and satisfy all four. An old ``claimed`` row therefore has
        # no hash, and an old ``done`` row no ``completion_auth``. Pin:
        # test_old_database_is_migrated_and_new_checks_hold.
        cur = await conn.execute("PRAGMA table_info(turn_requests)")
        have = {r["name"] for r in await cur.fetchall()}
        await cur.close()
        for name, ddl in _ADDED_COLUMNS:
            if name not in have:
                await conn.execute(f"ALTER TABLE turn_requests ADD COLUMN {ddl}")
        await conn.execute("""
            CREATE UNIQUE INDEX IF NOT EXISTS ux_turn_requests_occupancy
                ON turn_requests (project, thread_id)
                WHERE state IN ('queued', 'claimed')
        """)
        # Terminal rows are kept for good (no sweep: they are the record), so
        # no read may scan or sort them all. Every list shape -- filter on
        # state and executor, state only, executor only, none -- has its own
        # index whose equality columns come first and whose tail is the sort
        # key ``(created_at, id)``: ORDER BY + LIMIT then walk the index and
        # never build a temp B-tree. The queries name their index with
        # ``INDEXED BY`` (see ``_LIST_INDEX``), so the planner cannot drift to
        # a sort for want of statistics, and a missing index is an error, not
        # a silent slowdown. Full indexes, not partial: ``state`` is bound as
        # a parameter, which SQLite cannot prove satisfies a partial WHERE.
        for name, columns in _LIST_INDEX_COLUMNS.items():
            await conn.execute(
                f"CREATE INDEX IF NOT EXISTS {name} ON turn_requests ({columns})"
            )
        await conn.execute("""
            CREATE TABLE IF NOT EXISTS executor_reservations (
                executor       TEXT PRIMARY KEY,
                reservation_id TEXT NOT NULL,
                reserved_by    TEXT NOT NULL,
                reason         TEXT NOT NULL,
                created_at     TEXT NOT NULL,
                expires_at     TEXT NOT NULL,
                released_at    TEXT
            )
        """)

    # --- dynamic report ---------------------------------------------------

    async def put_report(
        self,
        executor: str,
        *,
        awake: bool,
        version: str | None,
        free_slots: int,
        clones: dict[str, dict[str, bool]],
        sync_failure: str | None,
    ) -> dict[str, Any]:
        """Overwrite the executor's whole report. ``reported_at`` is ours."""
        async with self._tx() as (conn, now):
            cur = await conn.execute(
                "INSERT OR REPLACE INTO executor_reports (executor, reported_at,"
                " awake, version, free_slots, clones, sync_failure) VALUES"
                " (?, ?, ?, ?, ?, ?, ?) RETURNING *",
                (
                    executor,
                    now,
                    1 if awake else 0,
                    version,
                    free_slots,
                    json.dumps(clones, sort_keys=True),
                    sync_failure,
                ),
            )
            row = await cur.fetchone()
            await cur.close()
        return _report_dict(row)

    async def list_reports(self, max_age_seconds: int) -> list[dict[str, Any]]:
        """Reports newer than ``max_age_seconds``; older ones count as gone."""
        cutoff = format_ts(self._clock() - timedelta(seconds=max_age_seconds))
        async with self._connect() as conn:
            cur = await conn.execute(
                "SELECT * FROM executor_reports WHERE reported_at > ?"
                " ORDER BY executor",
                (cutoff,),
            )
            rows = await cur.fetchall()
        return [_report_dict(r) for r in rows]

    # --- turn requests ----------------------------------------------------

    async def create_turn_request(
        self,
        *,
        project: str,
        thread_id: str,
        executor: str,
        tag: str,
        payload: dict[str, Any],
        request_id: str | None = None,
    ) -> dict[str, Any]:
        """Queue a request. Refuses while the executor is reserved, or while
        the thread already has a ``queued``/``claimed`` request.

        ``request_id`` (caller-chosen, :data:`REQUEST_ID_PATTERN`) makes the
        call idempotent: if a row with that id exists, it is returned as it
        stands now, whatever its state, with ``created: false`` -- judged
        before the reservation and occupancy checks, so a retry is never
        refused by the row it created itself. The existing row must name the
        same ``(project, thread_id, executor)``, and, unless it is a
        withdrawal tombstone (``origin='withdraw'``, which never runs and
        has no tag or payload to compare), the same ``tag`` and ``payload``;
        otherwise ``request_id_mismatch`` and nothing is written. Without
        ``request_id`` the id is generated, as before. The answer carries
        ``created: true`` when this call wrote the row.

        Pinned by (tests in ``tests/unit/test_turn_request_idempotency.py``)
        ``test_replay_is_judged_before_occupancy_and_reservation``,
        ``test_same_id_other_content_is_mismatch_and_row_untouched``,
        ``test_create_after_tombstone_returns_it_and_does_not_occupy`` and
        ``test_concurrent_creates_of_one_id_make_one_row``."""
        if request_id is not None:
            _check_request_id(request_id)
        stored_payload = json.dumps(payload, sort_keys=True)
        target = {"project": project, "thread_id": thread_id, "executor": executor}
        async with self._tx() as (conn, now):
            if request_id is not None:
                existing = await self._find(conn, request_id)
                if existing is not None:
                    return _replayed(existing, target, tag, stored_payload)
            cur = await conn.execute(
                _ACTIVE_RESERVATION, {"executor": executor, "now": now}
            )
            reserved = await cur.fetchone()
            await cur.close()
            if reserved is not None:
                raise PoolConflictError(EXECUTOR_RESERVED)
            new_id = uuid.uuid4().hex if request_id is None else request_id
            try:
                cur = await conn.execute(
                    "INSERT INTO turn_requests (id, project, thread_id, executor,"
                    " tag, payload, state, created_at) VALUES"
                    " (?, ?, ?, ?, ?, ?, 'queued', ?) RETURNING *",
                    (new_id, project, thread_id, executor, tag, stored_payload, now),
                )
                row = await cur.fetchone()
                await cur.close()
            except sqlite3.IntegrityError as exc:
                # Which index was hit is read from the table, not the message:
                # a row under this id means the primary key (judged as a
                # replay); otherwise a UNIQUE hit can only be occupancy.
                # Pin (tests/unit/test_turn_request_idempotency.py):
                # test_primary_key_collision_on_create_is_judged_as_replay.
                existing = await self._find(conn, new_id)
                if existing is not None and request_id is not None:
                    return _replayed(existing, target, tag, stored_payload)
                if existing is None and "UNIQUE" in str(exc):
                    raise PoolConflictError("thread_occupied") from exc
                raise
        return {**_request_dict(row), "created": True}

    async def _find(
        self, conn: aiosqlite.Connection, request_id: str
    ) -> aiosqlite.Row | None:
        cur = await conn.execute(
            "SELECT * FROM turn_requests WHERE id = ?", (request_id,)
        )
        row = await cur.fetchone()
        await cur.close()
        return row

    async def get_turn_request(self, request_id: str) -> dict[str, Any] | None:
        """One row by id, or ``None``."""
        async with self._connect() as conn:
            row = await self._find(conn, request_id)
        return None if row is None else _request_dict(row)

    async def list_turn_requests(
        self,
        *,
        executor: str | None = None,
        state: str | None = None,
        limit: int = DEFAULT_LIST_LIMIT,
        cursor: str | None = None,
    ) -> dict[str, Any]:
        """One page, oldest first: ``{"turn_requests": [...], "next_cursor":
        str | None}``. Both filters optional (the Conductor sweeps
        ``state=claimed`` across the whole pool); the limit always applies.
        Paging is by cursor only -- no offset, which would cost O(N) on a
        table that only grows. ``ValueError`` on a bad limit or cursor."""
        if (
            not isinstance(limit, int)
            or isinstance(limit, bool)
            or not 1 <= limit <= MAX_LIST_LIMIT
        ):
            raise ValueError(f"limit must be 1..{MAX_LIST_LIMIT}")
        clauses: list[str] = []
        params: list[Any] = []
        if executor is not None:
            clauses.append("executor = ?")
            params.append(executor)
        if state is not None:
            clauses.append("state = ?")
            params.append(state)
        if cursor is not None:
            clauses.append("(created_at, id) > (?, ?)")
            params.extend(decode_cursor(cursor))
        index = _LIST_INDEX[(executor is not None, state is not None)]
        where = f" WHERE {' AND '.join(clauses)}" if clauses else ""
        async with self._connect() as conn:
            cur = await conn.execute(
                f"SELECT * FROM turn_requests INDEXED BY {index}{where}"
                " ORDER BY created_at, id LIMIT ?",
                [*params, limit + 1],
            )
            rows = await cur.fetchall()
        page = [_request_dict(r) for r in rows[:limit]]
        next_cursor = (
            encode_cursor(page[-1]["created_at"], page[-1]["id"])
            if len(rows) > limit
            else None
        )
        return {"turn_requests": page, "next_cursor": next_cursor}

    async def _transition(
        self, sql: str, params: dict[str, Any]
    ) -> dict[str, Any] | None:
        async with self._tx() as (conn, now):
            cur = await conn.execute(sql + " RETURNING *", {**params, "now": now})
            row = await cur.fetchone()
            await cur.close()
        return None if row is None else _request_dict(row)

    async def claim(
        self, request_id: str, *, executor: str, instance_id: str, identity: str
    ) -> tuple[dict[str, Any], str] | None:
        """``queued -> claimed``. No reservation check (module INVARIANT).

        Answers ``(row, token)``: the plaintext claim token is returned here
        and nowhere else; the row holds only its hash, which the row dict
        does not carry. ``None`` (no token issued) when the row did not
        move. There is no transition back to ``queued``, so a row is
        claimed at most once and never holds two tokens; a second claim of
        a ``claimed`` row matches zero rows and leaves the first token
        valid. Pin: test_second_claim_issues_nothing_and_first_token_stays."""
        token = self._token_factory()
        row = await self._transition(
            "UPDATE turn_requests SET state = 'claimed', claimed_at = :now,"
            " heartbeat_at = :now, instance_id = :inst, identity = :identity,"
            " claim_token_hash = :hash"
            " WHERE id = :id AND state = 'queued' AND executor = :me",
            {"id": request_id, "me": executor, "inst": instance_id,
             "identity": identity, "hash": hash_claim_token(token)},
        )
        return None if row is None else (row, token)

    async def reject(
        self, request_id: str, *, executor: str, reason: str
    ) -> dict[str, Any] | None:
        """``queued -> rejected`` by the executor, before it took the turn."""
        return await self._transition(
            "UPDATE turn_requests SET state = 'rejected', reject_reason = :reason,"
            " finished_at = :now"
            " WHERE id = :id AND state = 'queued' AND executor = :me",
            {"id": request_id, "me": executor, "reason": reason},
        )

    async def _authorised_transition(
        self,
        request_id: str,
        *,
        executor: str,
        instance_id: str,
        claim_token: str,
        set_sql: str,
        params: dict[str, Any],
    ) -> dict[str, Any] | None:
        """Check the claim token, then write -- one ``BEGIN IMMEDIATE``.

        ``None`` on every failure alike: no such row, not ``claimed``, other
        executor or instance, no stored hash (a row claimed before tokens
        existed), or a token whose hash differs. The comparison is
        :func:`hmac.compare_digest`, run even when the row already failed,
        against :data:`_NO_HASH`. The ``UPDATE`` repeats the state and the
        hash just read, so it writes the row that was checked or nothing; a
        ``mark_lost`` needs the write lock this transaction holds, so it
        runs wholly before (the row is then ``lost`` with no hash, and this
        call is refused) or wholly after. Pins (in
        ``tests/unit/test_executor_pool_claim_token.py``):
        test_missing_or_wrong_token_is_refused_and_row_untouched,
        test_token_of_another_claim_is_refused,
        test_row_claimed_before_tokens_is_refused_and_goes_lost,
        test_outcome_follows_compare_digest."""
        async with self._tx() as (conn, now):
            row = await self._find(conn, request_id)
            eligible = (
                row is not None
                and row["state"] == "claimed"
                and row["executor"] == executor
                and row["instance_id"] == instance_id
                and row["claim_token_hash"] is not None
            )
            stored = row["claim_token_hash"] if eligible else _NO_HASH
            matches = hmac.compare_digest(hash_claim_token(claim_token), stored)
            if not (eligible and matches):
                return None
            cur = await conn.execute(
                f"UPDATE turn_requests SET {set_sql} WHERE id = :id"
                " AND state = 'claimed' AND claim_token_hash = :stored"
                " RETURNING *",
                {**params, "id": request_id, "stored": stored, "now": now},
            )
            written = await cur.fetchone()
            await cur.close()
        return None if written is None else _request_dict(written)

    async def heartbeat(
        self, request_id: str, *, executor: str, instance_id: str, claim_token: str
    ) -> dict[str, Any] | None:
        return await self._authorised_transition(
            request_id,
            executor=executor,
            instance_id=instance_id,
            claim_token=claim_token,
            set_sql="heartbeat_at = :now",
            params={},
        )

    async def complete(
        self,
        request_id: str,
        *,
        executor: str,
        instance_id: str,
        claim_token: str,
        result: dict[str, Any] | None,
    ) -> dict[str, Any] | None:
        """``claimed -> done``, with ``completion_auth='token'`` and the hash
        cleared."""
        return await self._authorised_transition(
            request_id,
            executor=executor,
            instance_id=instance_id,
            claim_token=claim_token,
            set_sql="state = 'done', result = :result, finished_at = :now,"
            " completion_auth = 'token', claim_token_hash = NULL",
            params={
                "result": None if result is None else json.dumps(result, sort_keys=True),
            },
        )

    async def withdraw(self, request_id: str) -> dict[str, Any] | None:
        """``queued -> withdrawn``, by the Conductor."""
        return await self._transition(
            "UPDATE turn_requests SET state = 'withdrawn', finished_at = :now"
            " WHERE id = :id AND state = 'queued'",
            {"id": request_id},
        )

    async def withdraw_idempotent(
        self, request_id: str, *, project: str, thread_id: str, executor: str
    ) -> dict[str, Any]:
        """Withdraw ``request_id``, leaving a tombstone if it does not exist
        yet. Answers ``{"outcome", "turn_request"}``; ``outcome`` is the
        state the request is in when this call runs:

        - ``withdrawn`` -- it will never run: taken out of ``queued`` now,
          already ``withdrawn`` or ``rejected``, or absent (a tombstone row is
          written: ``state='withdrawn'``, ``origin='withdraw'``, empty tag
          and payload; a create that arrives later returns it).
        - ``claimed`` -- an executor has it and may be running it.
        - ``completed`` -- ``done`` or ``lost`` (D5: a lost request is
          parked, not re-routed); the row says which.

        A repeat never writes and never causes a run; its outcome follows
        the state at the time of the call, so ``claimed`` may later become
        ``completed``. An existing row naming another ``(project,
        thread_id, executor)`` is ``request_id_mismatch`` and is left
        untouched. :meth:`withdraw` is unchanged and separate.

        Pinned by (tests in ``tests/unit/test_turn_request_idempotency.py``)
        ``test_withdrawal_outcome_per_state_and_repeats_write_nothing``,
        ``test_withdrawal_for_another_target_is_mismatch_and_row_untouched``
        and ``test_withdrawal_outcome_follows_claimed_to_completed``."""
        _check_request_id(request_id)
        target = {"project": project, "thread_id": thread_id, "executor": executor}
        async with self._tx() as (conn, now):
            row = await self._find(conn, request_id)
            if row is None:
                try:
                    cur = await conn.execute(
                        "INSERT INTO turn_requests (id, project, thread_id,"
                        " executor, tag, payload, state, created_at,"
                        " finished_at, origin) VALUES (?, ?, ?, ?, '', '{}',"
                        " 'withdrawn', ?, ?, 'withdraw') RETURNING *",
                        (request_id, project, thread_id, executor, now, now),
                    )
                    row = await cur.fetchone()
                    await cur.close()
                    return {"outcome": "withdrawn", "turn_request": _request_dict(row)}
                except sqlite3.IntegrityError:
                    # Defensive: BEGIN IMMEDIATE serialises writers, so the
                    # row read above cannot appear in between; if it did,
                    # judge it like any existing row. Pins:
                    # test_race_withdrawal_then_create (serialised) and
                    # test_primary_key_collision_on_tombstone_insert.
                    row = await self._find(conn, request_id)
                    if row is None:
                        raise
            _check_target(row, target)
            if row["state"] == "queued":
                cur = await conn.execute(
                    "UPDATE turn_requests SET state = 'withdrawn',"
                    " finished_at = :now WHERE id = :id AND state = 'queued'"
                    " RETURNING *",
                    {"id": request_id, "now": now},
                )
                row = await cur.fetchone()
                await cur.close()
        return {"outcome": _withdraw_outcome(row["state"]),
                "turn_request": _request_dict(row)}

    async def ack(self, request_id: str) -> dict[str, Any] | None:
        """Acknowledge a ``done`` request's result: ``acked_at = now``,
        ``result = NULL``. The row stays (terminal rows are the record).
        Acking an acked row returns it unchanged. ``None`` if there is no
        such row; ``not_completed`` if it is not ``done``. Pinned by
        ``test_ack_drops_the_result_keeps_the_row_and_repeats`` and
        ``test_ack_of_a_request_not_done_is_409``."""
        async with self._tx() as (conn, now):
            row = await self._find(conn, request_id)
            if row is None:
                return None
            if row["state"] != "done":
                raise PoolConflictError("not_completed")
            if row["acked_at"] is None:
                cur = await conn.execute(
                    "UPDATE turn_requests SET acked_at = :now, result = NULL"
                    " WHERE id = :id AND state = 'done' AND acked_at IS NULL"
                    " RETURNING *",
                    {"id": request_id, "now": now},
                )
                row = await cur.fetchone()
                await cur.close()
        return _request_dict(row)

    async def mark_lost(self, request_id: str) -> dict[str, Any] | None:
        """``claimed -> lost``, by the Conductor only (ADR D5). No lease
        takeover exists; a lost request is parked, not re-queued."""
        return await self._transition(
            "UPDATE turn_requests SET state = 'lost', finished_at = :now,"
            " claim_token_hash = NULL WHERE id = :id AND state = 'claimed'",
            {"id": request_id},
        )

    # --- reservations -----------------------------------------------------

    async def create_reservation(
        self, *, executor: str, reserved_by: str, reason: str, ttl_minutes: int
    ) -> dict[str, Any]:
        """Reserve ``executor``; reject its ``queued`` requests in the same
        transaction and return their ids. Refuses if one is in force.

        ``ValueError`` (nothing written) on a bad TTL or an empty
        ``reserved_by`` / ``reason``. The empty check lives here, not only in
        the HTTP model, so every caller (HTTP and MCP) gets the same rule:
        only the empty string is refused; whitespace is kept as given, as
        the HTTP model's ``min_length=1`` always has."""
        _check_ttl(ttl_minutes)
        _check_non_empty(reserved_by=reserved_by, reason=reason)
        async with self._tx() as (conn, now):
            cur = await conn.execute(
                _ACTIVE_RESERVATION, {"executor": executor, "now": now}
            )
            active = await cur.fetchone()
            await cur.close()
            if active is not None:
                raise PoolConflictError("already_reserved")
            expires = format_ts(parse_ts(now) + timedelta(minutes=ttl_minutes))
            cur = await conn.execute(
                "INSERT OR REPLACE INTO executor_reservations (executor,"
                " reservation_id, reserved_by, reason, created_at, expires_at,"
                " released_at) VALUES (?, ?, ?, ?, ?, ?, NULL) RETURNING *",
                (executor, uuid.uuid4().hex, reserved_by, reason, now, expires),
            )
            row = await cur.fetchone()
            await cur.close()
            cur = await conn.execute(
                "UPDATE turn_requests INDEXED BY"
                f" {_LIST_INDEX[(True, True)]} SET state = 'rejected',"
                " reject_reason = :reason, finished_at = :now"
                " WHERE executor = :executor AND state = 'queued' RETURNING id",
                {"reason": EXECUTOR_RESERVED, "now": now, "executor": executor},
            )
            rejected = sorted(r["id"] for r in await cur.fetchall())
            await cur.close()
        return {**dict(row), "rejected_request_ids": rejected}

    async def extend_reservation(
        self, executor: str, *, ttl_minutes: int
    ) -> dict[str, Any]:
        """Re-count from now (``expires_at = now + ttl``), never add to the
        current expiry -- adding would let the 24h bound grow without end.
        Only a reservation in force can be extended."""
        _check_ttl(ttl_minutes)
        async with self._tx() as (conn, now):
            expires = format_ts(parse_ts(now) + timedelta(minutes=ttl_minutes))
            cur = await conn.execute(
                "UPDATE executor_reservations SET expires_at = :expires"
                " WHERE executor = :executor AND released_at IS NULL"
                " AND expires_at > :now RETURNING *",
                {"expires": expires, "executor": executor, "now": now},
            )
            row = await cur.fetchone()
            await cur.close()
        if row is None:
            raise PoolConflictError("reservation_not_active")
        return dict(row)

    async def release_reservation(self, executor: str) -> dict[str, Any]:
        async with self._tx() as (conn, now):
            cur = await conn.execute(
                "UPDATE executor_reservations SET released_at = :now"
                " WHERE executor = :executor AND released_at IS NULL"
                " AND expires_at > :now RETURNING *",
                {"executor": executor, "now": now},
            )
            row = await cur.fetchone()
            await cur.close()
        if row is None:
            raise PoolConflictError("reservation_not_active")
        return dict(row)


_ADDED_COLUMNS = (
    ("acked_at",
     "acked_at TEXT CHECK (acked_at IS NULL OR state = 'done')"),
    ("origin",
     "origin TEXT NOT NULL DEFAULT 'create'"
     " CHECK (origin IN ('create', 'withdraw'))"),
    ("claim_token_hash",
     "claim_token_hash TEXT CHECK (claim_token_hash IS NULL"
     " OR (state = 'claimed' AND length(claim_token_hash) = 64))"),
    ("completion_auth",
     "completion_auth TEXT CHECK (completion_auth IS NULL"
     " OR (completion_auth = 'token' AND state = 'done'))"),
)


def _check_request_id(request_id: str) -> None:
    if not isinstance(request_id, str) or not _REQUEST_ID_RE.fullmatch(request_id):
        raise ValueError(f"request_id must match {REQUEST_ID_PATTERN}")


def _check_target(row: aiosqlite.Row, target: dict[str, str]) -> None:
    if any(row[k] != v for k, v in target.items()):
        raise PoolConflictError("request_id_mismatch")


def _replayed(
    row: aiosqlite.Row, target: dict[str, str], tag: str, payload: str
) -> dict[str, Any]:
    _check_target(row, target)
    if row["origin"] == "create" and (row["tag"] != tag or row["payload"] != payload):
        raise PoolConflictError("request_id_mismatch")
    return {**_request_dict(row), "created": False}


def _withdraw_outcome(state: str) -> str:
    if state in ("queued", "withdrawn", "rejected"):
        return "withdrawn"
    if state == "claimed":
        return "claimed"
    return "completed"


def _check_ttl(ttl_minutes: int) -> None:
    if (
        not isinstance(ttl_minutes, int)
        or isinstance(ttl_minutes, bool)
        or not 1 <= ttl_minutes <= MAX_TTL_MINUTES
    ):
        raise ValueError(f"ttl_minutes must be 1..{MAX_TTL_MINUTES}")


def _check_non_empty(**fields: str) -> None:
    for name, value in fields.items():
        if not isinstance(value, str) or value == "":
            raise ValueError(f"{name} must be a non-empty string")


def _report_dict(row: aiosqlite.Row) -> dict[str, Any]:
    d = dict(row)
    d["awake"] = bool(d["awake"])
    d["clones"] = json.loads(d["clones"])
    return d


def _request_dict(row: aiosqlite.Row) -> dict[str, Any]:
    """The one way a turn-request row leaves this module. It drops
    ``claim_token_hash``. Pin:
    test_no_response_carries_the_token_or_its_hash."""
    d = dict(row)
    d.pop("claim_token_hash", None)
    d["payload"] = json.loads(d["payload"])
    d["result"] = None if d["result"] is None else json.loads(d["result"])
    if d["state"] == "done":
        d["status"] = "completed" if d["acked_at"] is None else "acked"
    else:
        d["status"] = _STATUS[d["state"]]
    return d
