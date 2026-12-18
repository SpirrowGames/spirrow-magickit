"""判例の使用の記録 ``precedent_usages`` — B-7 (B2)。

thread: spirrow-magickit ``T-human-work-labels-and-discretion-precedents``
(Bohr 設計 v1 B-7 msg-2312、v2 の B-7 改 msg-2314、B2 の指示 msg-2554、
Einstein の go msg-2555)。

- mindwire から届く ``PRECEDENT:`` の記録を 1 引用 1 行で残す。追記専用。
- **冪等キー** は ``(project, thread_id, msg_id, precedent_id, version)``
  (v2 B-7 改)。同じ msg が同じ判例の ``@v1`` と ``@v2`` を引用すれば 2 行
  になる (``tests/unit/test_precedent_usages.py::test_two_versions_are_two_rows``)。
- 同じキーで同じ payload (``author`` と ``precedents_hash``) → 書かずに
  ``replayed``。違う payload → 先の行を残し、``precedent_usage_conflicts``
  に衝突を 1 行残して ``conflict`` を返す (HTTP 層が 409 にする。
  ``tests/unit/test_precedent_usages.py::test_conflicting_resend_is_409_and_recorded``)。
- **受信の時点で固定する 3 つの事実** (v2 B-7 改): ``version_exists`` /
  ``status_at_receipt`` / ``is_current_version``。後で判例の状態が変わっても
  見直さない。未知の ID や撤回済みの判例の引用も捨てずに残す (v1 B-7)。

``discretion_precedents`` と同じ SQLite file を共有する。キーの検査、事実の
算出、追記は 1 つの ``BEGIN IMMEDIATE`` の中で行う。
"""

from __future__ import annotations

from datetime import datetime, timezone
from pathlib import Path
from typing import Any

import aiosqlite

from magickit.utils.logging import get_logger

logger = get_logger(__name__)

OUTCOME_STORED = "stored"
OUTCOME_REPLAYED = "replayed"
OUTCOME_CONFLICT = "conflict"

#: 同じキーで比べる payload の項目 (v2 B-7 改)。
PAYLOAD_FIELDS = ("author", "precedents_hash")

_COLUMNS = (
    "id",
    "project",
    "thread_id",
    "msg_id",
    "precedent_id",
    "version",
    "author",
    "precedents_hash",
    "version_exists",
    "status_at_receipt",
    "is_current_version",
    "received_at",
)
_INSERT_COLUMNS = _COLUMNS[1:]
_SELECT = ", ".join(_COLUMNS)


def _now_iso() -> str:
    return datetime.now(timezone.utc).isoformat().replace("+00:00", "Z")


def _row_to_dict(row: aiosqlite.Row) -> dict[str, Any]:
    out = {name: row[name] for name in _COLUMNS}
    out["version_exists"] = bool(out["version_exists"])
    out["is_current_version"] = bool(out["is_current_version"])
    return out


def is_valid_citation(row: dict[str, Any]) -> bool:
    """「有効な引用」(v2 B-7 改): 版があり、受信時に active で、現行の版。"""
    return bool(
        row.get("version_exists")
        and row.get("status_at_receipt") == "active"
        and row.get("is_current_version")
    )


class PrecedentUsageStore:
    """``precedent_usages`` の追記専用 store。呼び出しごとに connection を開閉する。"""

    def __init__(self, db_path: str) -> None:
        self.db_path = db_path
        Path(self.db_path).parent.mkdir(parents=True, exist_ok=True)

    async def _create_tables(self, conn: aiosqlite.Connection) -> None:
        await conn.execute("""
            CREATE TABLE IF NOT EXISTS precedent_usages (
                id                 INTEGER PRIMARY KEY AUTOINCREMENT,
                project            TEXT NOT NULL,
                thread_id          TEXT NOT NULL,
                msg_id             TEXT NOT NULL,
                precedent_id       TEXT NOT NULL,
                version            INTEGER NOT NULL,
                author             TEXT NOT NULL,
                precedents_hash    TEXT,
                version_exists     INTEGER NOT NULL,
                status_at_receipt  TEXT,
                is_current_version INTEGER NOT NULL,
                received_at        TEXT NOT NULL,
                UNIQUE (project, thread_id, msg_id, precedent_id, version)
            )
        """)
        await conn.execute("""
            CREATE TABLE IF NOT EXISTS precedent_usage_conflicts (
                id              INTEGER PRIMARY KEY AUTOINCREMENT,
                usage_id        INTEGER NOT NULL,
                author          TEXT,
                precedents_hash TEXT,
                received_at     TEXT NOT NULL
            )
        """)
        await conn.commit()

    async def _facts(
        self, conn: aiosqlite.Connection, precedent_id: str, version: int
    ) -> dict[str, Any]:
        """受信の時点の 3 つの事実。判例の表が無ければ「未知」として読む。"""
        cursor = await conn.execute(
            "SELECT name FROM sqlite_master WHERE type = 'table' "
            "AND name = 'discretion_precedents'"
        )
        if await cursor.fetchone() is None:
            return {"version_exists": 0, "status_at_receipt": None, "is_current_version": 0}
        cursor = await conn.execute(
            "SELECT 1 FROM discretion_precedents WHERE precedent_id = ? AND version = ? LIMIT 1",
            (precedent_id, version),
        )
        exists = await cursor.fetchone() is not None
        cursor = await conn.execute(
            "SELECT status, version FROM discretion_precedents WHERE precedent_id = ? "
            "ORDER BY rev DESC LIMIT 1",
            (precedent_id,),
        )
        current = await cursor.fetchone()
        return {
            "version_exists": int(exists),
            "status_at_receipt": current[0] if current is not None else None,
            "is_current_version": int(current is not None and int(current[1]) == version),
        }

    async def record(self, usage: dict[str, Any]) -> tuple[str, dict[str, Any]]:
        """1 引用を記録する。``(outcome, 行)``。``outcome`` は OUTCOME_* のどれか。

        ``usage`` は HTTP 層で検査済みの ``{project, thread_id, msg_id, author,
        precedent_id, version, precedents_hash}``。conflict のとき返す行は先に
        届いた行。
        """
        key = (
            usage["project"],
            usage["thread_id"],
            usage["msg_id"],
            usage["precedent_id"],
            int(usage["version"]),
        )
        async with aiosqlite.connect(self.db_path) as conn:
            conn.row_factory = aiosqlite.Row
            await self._create_tables(conn)
            await conn.execute("BEGIN IMMEDIATE")
            try:
                cursor = await conn.execute(
                    f"SELECT {_SELECT} FROM precedent_usages WHERE project = ? AND "
                    "thread_id = ? AND msg_id = ? AND precedent_id = ? AND version = ?",
                    key,
                )
                prior = await cursor.fetchone()
                if prior is not None:
                    existing = _row_to_dict(prior)
                    same = all(
                        (existing[f] or None) == (usage.get(f) or None) for f in PAYLOAD_FIELDS
                    )
                    if same:
                        await conn.rollback()
                        return OUTCOME_REPLAYED, existing
                    await conn.execute(
                        "INSERT INTO precedent_usage_conflicts "
                        "(usage_id, author, precedents_hash, received_at) VALUES (?, ?, ?, ?)",
                        (existing["id"], usage.get("author"), usage.get("precedents_hash"),
                         _now_iso()),
                    )
                    await conn.commit()
                    logger.warning(
                        "precedent usage: conflicting resend",
                        project=key[0], thread_id=key[1], msg_id=key[2],
                        precedent_id=key[3], version=key[4],
                    )
                    return OUTCOME_CONFLICT, existing
                facts = await self._facts(conn, key[3], key[4])
                values = {
                    "project": key[0],
                    "thread_id": key[1],
                    "msg_id": key[2],
                    "precedent_id": key[3],
                    "version": key[4],
                    "author": usage["author"],
                    "precedents_hash": usage.get("precedents_hash"),
                    **facts,
                    "received_at": _now_iso(),
                }
                cursor = await conn.execute(
                    f"INSERT INTO precedent_usages ({', '.join(_INSERT_COLUMNS)}) "
                    f"VALUES ({', '.join('?' for _ in _INSERT_COLUMNS)})",
                    tuple(values[name] for name in _INSERT_COLUMNS),
                )
                new_id = cursor.lastrowid
                await conn.commit()
            except BaseException:
                await conn.rollback()
                raise
            cursor = await conn.execute(
                f"SELECT {_SELECT} FROM precedent_usages WHERE id = ?", (new_id,)
            )
            return OUTCOME_STORED, _row_to_dict(await cursor.fetchone())

    async def list_usages(self) -> list[dict[str, Any]]:
        async with aiosqlite.connect(self.db_path) as conn:
            conn.row_factory = aiosqlite.Row
            await self._create_tables(conn)
            cursor = await conn.execute(f"SELECT {_SELECT} FROM precedent_usages ORDER BY id")
            return [_row_to_dict(r) for r in await cursor.fetchall()]

    async def count_conflicts(self) -> int:
        async with aiosqlite.connect(self.db_path) as conn:
            await self._create_tables(conn)
            cursor = await conn.execute("SELECT COUNT(*) FROM precedent_usage_conflicts")
            return int((await cursor.fetchone())[0])


__all__ = [
    "OUTCOME_CONFLICT",
    "OUTCOME_REPLAYED",
    "OUTCOME_STORED",
    "PrecedentUsageStore",
    "is_valid_citation",
]
