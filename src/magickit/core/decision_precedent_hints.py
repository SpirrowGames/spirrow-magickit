"""判断カードに付ける前例のヒント (判例による一次対応 単位 2 §B) を持つ。

ヒントそのものは :mod:`magickit.web.decision_precedents` が作る (前例の照合、または
経路ごとの定型文)。ここは置き場所だけ。:mod:`decision_next_hints` と同じ作り:

- ``(project, thread_id)`` に 1 行。``head_msg_id`` と ``material_fp`` (材料の
  問い・選択肢・停止の種類の指紋) が両方一致するときだけ返す ∴ 材料が更新されれば
  **キーが合わなくなって自然に無効になる**。
- **失敗した回も行を書く** (``kind = "none"`` と ``error``)。書かないと、画面を
  開くたびに同じ材料で Lexora を呼び直す。
- alembic は無い ∴ 公開メソッドの先頭で ``_create_tables`` を呼び、**同じ SQLite
  ファイル**を使う。

値 (``hint``) は JSON の object で、中身の形は web 側が決める (この module は
解釈しない)。
"""

from __future__ import annotations

import json
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import aiosqlite

from magickit.utils.logging import get_logger

logger = get_logger(__name__)


@dataclass(frozen=True)
class StoredPrecedentHint:
    """保存した 1 件。

    Attributes:
        head_msg_id: 元になった材料の head。
        material_fp: 元になった材料の指紋。
        kind: ``precedent`` / ``template`` / ``none``。
        hint: web 側の形のまま (``kind = none`` なら空の object でもよい)。
        outcome: 照合の結果 (``hits`` / ``no_hits`` / ``unavailable``) か、定型文の名前。
        error: 失敗の理由。無ければ ``None``。
        tier: Lexora に要求した tier (要求値。定型文なら空)。
        generated_at: 作った時刻 (UTC, ISO-8601)。
    """

    head_msg_id: str
    material_fp: str
    kind: str
    hint: dict[str, Any]
    outcome: str
    error: str | None
    tier: str
    generated_at: str


class DecisionPrecedentHintStore:
    """``(project, thread_id)`` ごとにヒントを 1 つ持つ。"""

    def __init__(self, db_path: str) -> None:
        self.db_path = db_path
        Path(self.db_path).parent.mkdir(parents=True, exist_ok=True)

    async def _create_tables(self, conn: aiosqlite.Connection) -> None:
        await conn.execute("""
            CREATE TABLE IF NOT EXISTS decision_precedent_hints (
                project      TEXT NOT NULL,
                thread_id    TEXT NOT NULL,
                head_msg_id  TEXT NOT NULL,
                material_fp  TEXT NOT NULL,
                kind         TEXT NOT NULL,
                hint_json    TEXT NOT NULL,
                outcome      TEXT NOT NULL,
                error        TEXT,
                tier         TEXT NOT NULL,
                generated_at TEXT NOT NULL,
                UNIQUE(project, thread_id)
            )
        """)
        await conn.commit()

    async def put(
        self,
        *,
        project: str,
        thread_id: str,
        head_msg_id: str,
        material_fp: str,
        kind: str,
        hint: dict[str, Any],
        outcome: str,
        error: str | None,
        tier: str,
    ) -> None:
        """UPSERT。``head_msg_id`` / ``material_fp`` は**キャッシュの鍵であって飾りではない**。"""
        now = datetime.now(UTC).isoformat().replace("+00:00", "Z")
        async with aiosqlite.connect(self.db_path) as conn:
            await self._create_tables(conn)
            await conn.execute(
                """
                INSERT OR REPLACE INTO decision_precedent_hints (
                    project, thread_id, head_msg_id, material_fp, kind, hint_json,
                    outcome, error, tier, generated_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    project,
                    thread_id,
                    head_msg_id,
                    material_fp,
                    kind,
                    json.dumps(hint, ensure_ascii=False),
                    outcome,
                    error,
                    tier,
                    now,
                ),
            )
            await conn.commit()

    async def get(
        self, *, project: str, thread_id: str, head_msg_id: str, material_fp: str
    ) -> StoredPrecedentHint | None:
        """``head_msg_id`` と ``material_fp`` が両方一致する行だけ返す。"""
        async with aiosqlite.connect(self.db_path) as conn:
            conn.row_factory = aiosqlite.Row
            await self._create_tables(conn)
            cursor = await conn.execute(
                """
                SELECT head_msg_id, material_fp, kind, hint_json, outcome, error,
                       tier, generated_at
                FROM decision_precedent_hints
                WHERE project = ? AND thread_id = ?
                """,
                (project, thread_id),
            )
            row = await cursor.fetchone()
        if (
            row is None
            or row["head_msg_id"] != head_msg_id
            or row["material_fp"] != material_fp
        ):
            return None
        try:
            hint = json.loads(row["hint_json"])
        except json.JSONDecodeError:
            logger.warning(
                "decision precedent hint is not JSON",
                project=project,
                thread_id=thread_id,
            )
            return None
        return StoredPrecedentHint(
            head_msg_id=row["head_msg_id"],
            material_fp=row["material_fp"],
            kind=row["kind"],
            hint=hint if isinstance(hint, dict) else {},
            outcome=row["outcome"],
            error=row["error"],
            tier=row["tier"],
            generated_at=row["generated_at"],
        )


__all__ = ["DecisionPrecedentHintStore", "StoredPrecedentHint"]
