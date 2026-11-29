"""人待ちスレッド一覧 (parked index) の SQLite storage.

thread: T-board-parked-index-intake-and-human-wait-sections (Bohr v1 msg-1820 /
v2 msg-1822, Einstein の go)。契約は spirrow-mindwire 側
T-human-parked-threads-do-not-reach-the-todo-board の Bohr msg-10170 r2。
送り手は spirrow-mindwire ``deploy/lib/BoardParkedSync.ps1`` (PR #617)。

**何を持つか**: project ごとに、mindwire の sweep が「人待ち」と判定した
スレッドの集合 (``rows``) と、その集合を最後に受け取った時刻
(``received_at``)。board の「人待ち」欄はこれだけを表示する。magickit は
``NEXT:`` 行を読み直さない (分類の持ち主は mindwire)。

**持たないもの (D2')**: 自由記述。``operator_task`` / 本文 / ASK の文面は
列が無いので保存のしようがない。HTTP 層が既知の key だけを抜き出して渡す。

**公開 API は 2 つだけ** (Einstein msg-1821 obj 1):

- :meth:`ParkedIndexStore.replace` — project の集合を 1 トランザクションで
  丸ごと置き換える。途中で例外が出れば rollback し、前の集合と前の
  ``received_at`` が残る。
- :meth:`ParkedIndexStore.read_snapshot` — 全 project の sync 行と rows を
  **1 文の SELECT** (sync LEFT JOIN rows) で読む。sync と rows を別々に読む
  API は置かない: 2 回の読み取りの間に置き換えが commit すると、新しい
  ``received_at`` に古い行が付く (あるいはその逆) からで、1 文なら SQLite は
  その文の間ずっと同じ snapshot を見せる。

同じ SQLite file (``settings.db_path``) を ``DecisionMaterialStore`` と共有する
(deploy / backup の対象を増やさない)。
"""

from __future__ import annotations

from collections.abc import Callable
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

import aiosqlite

from magickit.utils.logging import get_logger

logger = get_logger(__name__)


def _utc_now() -> datetime:
    return datetime.now(timezone.utc)


def _iso_z(value: datetime) -> str:
    return (
        value.astimezone(timezone.utc)
        .isoformat(timespec="microseconds")
        .replace("+00:00", "Z")
    )


class ParkedIndexStore:
    """project → 人待ちスレッド集合 の SQLite storage (置き換えのみ)。

    1 呼び出し = 1 connection (``DecisionMaterialStore`` と同じ作法)。
    ``clock`` は ``received_at`` を刻む時計で、テストが世代ごとに一意な
    時刻を与えるための差し込み口 (本番は UTC の現在時刻)。
    """

    def __init__(
        self, db_path: str, *, clock: Callable[[], datetime] | None = None
    ) -> None:
        self.db_path = db_path
        self._clock = clock or _utc_now
        Path(self.db_path).parent.mkdir(parents=True, exist_ok=True)

    def _connect(self) -> aiosqlite.Connection:
        # isolation_level=None: Python 側の暗黙 BEGIN を切り、トランザクション
        # 境界を下の BEGIN IMMEDIATE / COMMIT だけにする。
        return aiosqlite.connect(self.db_path, isolation_level=None)

    async def _create_tables(self, conn: aiosqlite.Connection) -> None:
        await conn.execute("""
            CREATE TABLE IF NOT EXISTS parked_index_sync (
                project             TEXT PRIMARY KEY,
                schema              INTEGER NOT NULL,
                scope               TEXT NOT NULL,
                generated_at        TEXT NOT NULL,
                stale_after_seconds INTEGER NOT NULL,
                received_at         TEXT NOT NULL,
                row_count           INTEGER NOT NULL
            )
        """)
        await conn.execute("""
            CREATE TABLE IF NOT EXISTS parked_index_rows (
                project            TEXT NOT NULL,
                thread_id          TEXT NOT NULL,
                head_msg_id        TEXT NOT NULL,
                lane               TEXT NOT NULL,
                last_msg_at        TEXT,
                protocol_violation INTEGER NOT NULL,
                PRIMARY KEY (project, thread_id)
            )
        """)

    async def replace(self, project: str, payload: dict[str, Any]) -> dict[str, Any]:
        """``project`` の集合を ``payload`` で丸ごと置き換える (1 トランザクション)。

        ``payload`` は HTTP 層で検証済みの形 (``schema`` / ``scope`` /
        ``generated_at`` / ``stale_after_seconds`` / ``rows``、各行は 5 key)。
        ``rows`` が空でも sync 行は書く: 空集合の正常受信は「人待ち 0 ·
        最終同期 …」であって、未同期ではない。

        ``row_count`` は rows と同じトランザクションで書く。読み手はこれを
        「返った行数 == row_count」の不変条件として使える。

        Returns ``{project, received_at, row_count, previous_row_count}``
        (``previous_row_count`` は初回受信なら ``None``)。
        """
        rows = list(payload["rows"])
        received_at = _iso_z(self._clock())
        async with self._connect() as conn:
            await self._create_tables(conn)
            await conn.execute("BEGIN IMMEDIATE")
            try:
                cursor = await conn.execute(
                    "SELECT row_count FROM parked_index_sync WHERE project = ?",
                    (project,),
                )
                prior = await cursor.fetchone()
                await conn.execute(
                    "DELETE FROM parked_index_rows WHERE project = ?", (project,)
                )
                await conn.executemany(
                    """
                    INSERT INTO parked_index_rows (
                        project, thread_id, head_msg_id, lane, last_msg_at,
                        protocol_violation
                    ) VALUES (?, ?, ?, ?, ?, ?)
                    """,
                    [
                        (
                            project,
                            row["thread_id"],
                            row["head_msg_id"],
                            row["lane"],
                            row["last_msg_at"],
                            int(bool(row["protocol_violation"])),
                        )
                        for row in rows
                    ],
                )
                await conn.execute(
                    """
                    INSERT OR REPLACE INTO parked_index_sync (
                        project, schema, scope, generated_at,
                        stale_after_seconds, received_at, row_count
                    ) VALUES (?, ?, ?, ?, ?, ?, ?)
                    """,
                    (
                        project,
                        int(payload["schema"]),
                        str(payload["scope"]),
                        str(payload["generated_at"]),
                        int(payload["stale_after_seconds"]),
                        received_at,
                        len(rows),
                    ),
                )
                await conn.execute("COMMIT")
            except BaseException:
                await conn.execute("ROLLBACK")
                raise

        logger.info(
            "parked index replaced",
            project=project,
            row_count=len(rows),
            previous_row_count=None if prior is None else prior[0],
        )
        return {
            "project": project,
            "received_at": received_at,
            "row_count": len(rows),
            "previous_row_count": None if prior is None else int(prior[0]),
        }

    async def read_snapshot(self) -> dict[str, dict[str, Any]]:
        """全 project の sync 行と rows を **1 文の SELECT** で読む。

        Returns ``{project: {project, schema, scope, generated_at,
        stale_after_seconds, received_at, row_count, rows: [...]}}``。
        一度も受信していない project はキーが無い (未同期)。空集合を受信
        した project は ``rows == []`` で載る (LEFT JOIN の NULL 行)。
        """
        async with self._connect() as conn:
            conn.row_factory = aiosqlite.Row
            await self._create_tables(conn)
            cursor = await conn.execute(
                """
                SELECT s.project, s.schema, s.scope, s.generated_at,
                       s.stale_after_seconds, s.received_at, s.row_count,
                       r.thread_id, r.head_msg_id, r.lane, r.last_msg_at,
                       r.protocol_violation
                FROM parked_index_sync s
                LEFT JOIN parked_index_rows r ON r.project = s.project
                ORDER BY s.project, r.last_msg_at, r.thread_id
                """
            )
            records = await cursor.fetchall()

        snapshot: dict[str, dict[str, Any]] = {}
        for rec in records:
            project = rec["project"]
            entry = snapshot.get(project)
            if entry is None:
                entry = snapshot[project] = {
                    "project": project,
                    "schema": rec["schema"],
                    "scope": rec["scope"],
                    "generated_at": rec["generated_at"],
                    "stale_after_seconds": rec["stale_after_seconds"],
                    "received_at": rec["received_at"],
                    "row_count": rec["row_count"],
                    "rows": [],
                }
            if rec["thread_id"] is None:
                continue  # 空集合を受信した project の LEFT JOIN 行
            entry["rows"].append(
                {
                    "thread_id": rec["thread_id"],
                    "head_msg_id": rec["head_msg_id"],
                    "lane": rec["lane"],
                    "last_msg_at": rec["last_msg_at"],
                    "protocol_violation": bool(rec["protocol_violation"]),
                }
            )
        return snapshot


__all__ = ["ParkedIndexStore"]
