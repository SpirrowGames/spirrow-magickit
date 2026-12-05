"""Projects ページの「アーカイブ」(一覧から隠す) の SQLite storage.

**隠すだけで、何も消さない。** Conclair のスレッドも Prismind の台帳も
そのまま残る。ここが持つのは「このプロジェクトを Projects ページの一覧に
出さない」という表示の設定 1 つだけで、行を消せば (= 元に戻す) 一覧に戻る。

既存の仕組みは使っていない: Prismind の ``status="archived"`` は台帳側の
状態で、書き込みになる (このページは表示だけ)。Conclair にはプロジェクトを
隠す設定が無い。``board_lanes`` は「僕がそれに手を付けているか」の 3 値で
意味が違う。∴ ``board_lanes`` と同じ形 (同じ SQLite file、独立 table、
1 request = 1 接続) で小さく持つ。
"""

from __future__ import annotations

from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import aiosqlite

from magickit.utils.logging import get_logger

logger = get_logger(__name__)


def _utcnow() -> str:
    return datetime.now(UTC).isoformat().replace("+00:00", "Z")


class ProjectArchiveStore:
    """隠したプロジェクトの集合。1 request = 1 インスタンス。"""

    def __init__(self, db_path: str) -> None:
        self.db_path = db_path
        Path(self.db_path).parent.mkdir(parents=True, exist_ok=True)

    async def _create_tables(self, conn: aiosqlite.Connection) -> None:
        await conn.execute("""
            CREATE TABLE IF NOT EXISTS project_archive (
                project     TEXT PRIMARY KEY,
                archived_at TEXT NOT NULL,
                archived_by TEXT
            )
        """)
        await conn.commit()

    async def read(self) -> dict[str, dict[str, Any]]:
        """``project`` → ``{archived_at, archived_by}``。行数は数十のオーダー。"""
        async with aiosqlite.connect(self.db_path) as conn:
            await self._create_tables(conn)
            conn.row_factory = aiosqlite.Row
            cursor = await conn.execute(
                "SELECT project, archived_at, archived_by FROM project_archive"
            )
            rows = await cursor.fetchall()
        return {row["project"]: dict(row) for row in rows}

    async def archive(self, project: str, *, actor: str | None = None) -> None:
        """一覧から隠す。既に隠れていれば時刻と人を上書きするだけ。"""
        async with aiosqlite.connect(self.db_path) as conn:
            await self._create_tables(conn)
            await conn.execute(
                "INSERT OR REPLACE INTO project_archive "
                "(project, archived_at, archived_by) VALUES (?, ?, ?)",
                (project, _utcnow(), actor),
            )
            await conn.commit()
        logger.info("Project hidden from the Projects page", project=project, actor=actor)

    async def restore(self, project: str) -> None:
        """一覧に戻す (隠す設定の行を消す。プロジェクトのデータには触れない)。"""
        async with aiosqlite.connect(self.db_path) as conn:
            await self._create_tables(conn)
            await conn.execute("DELETE FROM project_archive WHERE project = ?", (project,))
            await conn.commit()
        logger.info("Project restored to the Projects page", project=project)
