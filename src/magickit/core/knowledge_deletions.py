"""knowledge_delete の退避テーブル。

chatroom spirrow-magickit ``T-knowledge-category-voxel-mesh-inspection``
(msg-2417、Takahito 承認済み 2026-12-10)。knowledge の本体 (rag-server の
ChromaDB) からは物理削除し、消す前の行をここに 1 行残す。RDB でいう
「物理削除 + 退避テーブル」。

## 本体と同じトランザクションに入れられない

本体は rag-server、退避先はこの SQLite で、1 つのトランザクションに
まとめられない。∴ 順序で守る (:mod:`magickit.mcp.tools.knowledge`):

1. ID で読む → 確かめる
2. ここに ``pending`` で書いて commit する。**書けなければ消さない**
3. 本体を消す
4. 結果をここに書く (``deleted`` / ``not_deleted`` / ``unknown``)

4 が書けなくても、2 の行に本文はすべて残っている ∴ 戻せる。``pending`` の
まま残った行は「消したかどうかを記録できなかった」行で、本体を読めば分かる。

## 戻し方

この行の ``content`` / ``category`` / ``project`` / ``tags_json`` /
``source`` を ``knowledge_add`` に渡す。knowledge の ID は新しくなる。

このアプリに alembic は無い ∴ :mod:`decision_next_hints` と同じ規約: 自分の
``_create_tables`` を公開メソッドの先頭で呼び、**同じ SQLite ファイル**を使う。
"""

from __future__ import annotations

import json
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import aiosqlite

#: 削除の前に書く状態。本体を消したかどうかはまだ分からない。
STATUS_PENDING = "pending"
#: Prismind が消したと答えた。
STATUS_DELETED = "deleted"
#: Prismind が消さなかったと答えた (照合の不一致・store の失敗など)。本体は残っている。
STATUS_NOT_DELETED = "not_deleted"
#: 削除の呼び出しが答えを返さなかった (通信の失敗など)。消えたかどうか分からない。
STATUS_UNKNOWN = "unknown"

STATUSES = frozenset({STATUS_PENDING, STATUS_DELETED, STATUS_NOT_DELETED, STATUS_UNKNOWN})


def _now() -> str:
    return datetime.now(UTC).isoformat().replace("+00:00", "Z")


@dataclass(frozen=True)
class DeletedEntry:
    """退避する 1 件 (消す直前に Prismind から読んだもの)。"""

    knowledge_id: str
    content: str
    category: str
    project: str
    tags: list[str]
    source: str
    created_at: str
    doc_type: str


class KnowledgeDeletionStore:
    """``knowledge_deletions`` table。追記して、結果の欄だけ後から埋める。"""

    def __init__(self, db_path: str) -> None:
        self.db_path = db_path
        Path(self.db_path).parent.mkdir(parents=True, exist_ok=True)

    async def _create_tables(self, conn: aiosqlite.Connection) -> None:
        await conn.execute("""
            CREATE TABLE IF NOT EXISTS knowledge_deletions (
                id               INTEGER PRIMARY KEY AUTOINCREMENT,
                knowledge_id     TEXT NOT NULL,
                category         TEXT NOT NULL,
                project          TEXT NOT NULL,
                content          TEXT NOT NULL,
                tags_json        TEXT NOT NULL,
                source           TEXT NOT NULL,
                entry_created_at TEXT NOT NULL,
                entry_type       TEXT NOT NULL,
                reason           TEXT NOT NULL,
                actor_via        TEXT NOT NULL,
                actor_sub        TEXT NOT NULL,
                actor_email      TEXT,
                actor_client_id  TEXT,
                requested_at     TEXT NOT NULL,
                status           TEXT NOT NULL,
                status_detail    TEXT,
                finished_at      TEXT
            )
        """)
        await conn.execute(
            "CREATE INDEX IF NOT EXISTS knowledge_deletions_kid "
            "ON knowledge_deletions (knowledge_id)"
        )
        await conn.commit()

    async def record_pending(
        self, *, entry: DeletedEntry, reason: str, actor: dict[str, Any]
    ) -> int:
        """消す前の行を ``pending`` で書いて commit する。行の id を返す。

        例外はそのまま上げる: 書けなかったら呼び手は消さない。
        """
        async with aiosqlite.connect(self.db_path) as conn:
            await self._create_tables(conn)
            cursor = await conn.execute(
                """
                INSERT INTO knowledge_deletions (
                    knowledge_id, category, project, content, tags_json, source,
                    entry_created_at, entry_type, reason, actor_via, actor_sub,
                    actor_email, actor_client_id, requested_at, status
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    entry.knowledge_id,
                    entry.category,
                    entry.project,
                    entry.content,
                    json.dumps(entry.tags, ensure_ascii=False),
                    entry.source,
                    entry.created_at,
                    entry.doc_type,
                    reason,
                    actor["actor_via"],
                    actor["actor_sub"],
                    actor.get("actor_email"),
                    actor.get("actor_client_id"),
                    _now(),
                    STATUS_PENDING,
                ),
            )
            await conn.commit()
            row_id = cursor.lastrowid
        if row_id is None:  # pragma: no cover - sqlite always sets it on INSERT
            raise RuntimeError("knowledge_deletions insert returned no row id")
        return int(row_id)

    async def finish(self, row_id: int, *, status: str, detail: str | None) -> None:
        """結果を書く。``pending`` の行だけを更新する (2 度目は何もしない)。"""
        if status not in STATUSES or status == STATUS_PENDING:
            raise ValueError(f"not a final status: {status!r}")
        async with aiosqlite.connect(self.db_path) as conn:
            await self._create_tables(conn)
            await conn.execute(
                """
                UPDATE knowledge_deletions
                SET status = ?, status_detail = ?, finished_at = ?
                WHERE id = ? AND status = ?
                """,
                (status, detail, _now(), row_id, STATUS_PENDING),
            )
            await conn.commit()

    async def get(self, row_id: int) -> dict[str, Any] | None:
        """1 行を dict で返す (テストと手作業の戻し用)。"""
        async with aiosqlite.connect(self.db_path) as conn:
            conn.row_factory = aiosqlite.Row
            await self._create_tables(conn)
            cursor = await conn.execute("SELECT * FROM knowledge_deletions WHERE id = ?", (row_id,))
            row = await cursor.fetchone()
        if row is None:
            return None
        out = dict(row)
        out["tags"] = json.loads(out.pop("tags_json"))
        return out
