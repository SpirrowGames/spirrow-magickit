"""判断材料の選択肢ごとの「次の担当」の推定を持つ。

推定そのものは :mod:`magickit.web.decision_next` が Lexora で作る。ここは
置き場所だけ。

## 保存するもの

``(project, thread_id)`` に 1 行。``head_msg_id`` を一緒に持つので、材料が
更新されれば**キーが合わなくなって自然に無効になる** (:mod:`decision_summaries`
と同じ形)。値は ``{option_id: identity 名}``。

推定に失敗した回も行を書く (``hints = {}`` と ``error``)。書かないと、画面を
開くたびに同じ材料で Lexora を呼び直す ——— 失敗する材料はたいてい何度呼んでも
失敗する。材料が更新されれば head が変わるので、そこで自然に作り直される。

このアプリに alembic は無い ∴ :mod:`decision_summaries` と同じ規約: 自分の
``_create_tables`` を公開メソッドの先頭で呼び、**同じ SQLite ファイル**を使う。
"""

from __future__ import annotations

import json
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path

import aiosqlite

from magickit.utils.logging import get_logger

logger = get_logger(__name__)


@dataclass(frozen=True)
class NextHints:
    """1 つの材料についての推定。

    Attributes:
        head_msg_id: 推定の元になった材料の head。
        hints: ``{option_id: identity 名}``。推定に失敗した回は空。
        error: 失敗の理由。成功した回は ``None``。
        tier: Lexora に要求した tier (観測ではなく要求値)。
        generated_at: 作った時刻 (UTC, ISO-8601)。
    """

    head_msg_id: str
    hints: dict[str, str]
    error: str | None
    tier: str
    generated_at: str


class DecisionNextHintStore:
    """``(project, thread_id)`` ごとに推定を 1 つ持つ。"""

    def __init__(self, db_path: str) -> None:
        self.db_path = db_path
        Path(self.db_path).parent.mkdir(parents=True, exist_ok=True)

    async def _create_tables(self, conn: aiosqlite.Connection) -> None:
        await conn.execute("""
            CREATE TABLE IF NOT EXISTS decision_next_hints (
                project      TEXT NOT NULL,
                thread_id    TEXT NOT NULL,
                head_msg_id  TEXT NOT NULL,
                hints_json   TEXT NOT NULL,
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
        hints: dict[str, str],
        error: str | None,
        tier: str,
    ) -> None:
        """UPSERT。``head_msg_id`` は**キャッシュの鍵であって飾りではない**。"""
        now = datetime.now(UTC).isoformat().replace("+00:00", "Z")
        async with aiosqlite.connect(self.db_path) as conn:
            await self._create_tables(conn)
            await conn.execute(
                """
                INSERT OR REPLACE INTO decision_next_hints (
                    project, thread_id, head_msg_id, hints_json,
                    error, tier, generated_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    project,
                    thread_id,
                    head_msg_id,
                    json.dumps(hints, ensure_ascii=False),
                    error,
                    tier,
                    now,
                ),
            )
            await conn.commit()

    async def get(
        self, *, project: str, thread_id: str, head_msg_id: str
    ) -> NextHints | None:
        """``head_msg_id`` が一致する行だけ返す。

        一致しない = 材料が更新された = この推定は**別の選択肢の推定**。
        同じ ``A`` が別の案を指しているかもしれないので返さない。
        """
        async with aiosqlite.connect(self.db_path) as conn:
            conn.row_factory = aiosqlite.Row
            await self._create_tables(conn)
            cursor = await conn.execute(
                """
                SELECT head_msg_id, hints_json, error, tier, generated_at
                FROM decision_next_hints
                WHERE project = ? AND thread_id = ?
                """,
                (project, thread_id),
            )
            row = await cursor.fetchone()

        if row is None or row["head_msg_id"] != head_msg_id:
            return None
        try:
            raw = json.loads(row["hints_json"])
        except json.JSONDecodeError:
            logger.warning(
                "decision next hints are not JSON",
                project=project,
                thread_id=thread_id,
            )
            return None
        hints = (
            {str(k): str(v) for k, v in raw.items() if isinstance(v, str)}
            if isinstance(raw, dict)
            else {}
        )
        return NextHints(
            head_msg_id=row["head_msg_id"],
            hints=hints,
            error=row["error"],
            tier=row["tier"],
            generated_at=row["generated_at"],
        )


__all__ = ["DecisionNextHintStore", "NextHints"]
