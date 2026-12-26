"""判断材料の選択肢ごとの「次の担当」の推定を持つ。

推定そのものは :mod:`magickit.web.decision_next` が Lexora で作る。ここは
置き場所だけ。

## 保存するもの

``(project, thread_id)`` に 1 行。``head_msg_id`` と ``material_fp`` (材料の
問い・選択肢の指紋、:func:`magickit.web.decision_next.material_fingerprint`)
を一緒に持つので、材料が更新されれば**キーが合わなくなって自然に無効になる**。
head が同じまま選択肢だけ差し替えられた場合も、指紋が変わるので古い推定は
返らない。値は ``{option_id: identity 名}``。

推定に失敗した回も行を書く (``hints = {}`` と ``error``)。書かないと、画面を
開くたびに同じ材料で Lexora を呼び直す ——— 失敗する材料はたいてい何度呼んでも
失敗する。材料が更新されれば head が変わるので、そこで自然に作り直される。

このアプリに alembic は無い ∴ :mod:`decision_summaries` と同じ規約: 自分の
``_create_tables`` を公開メソッドの先頭で呼び、**同じ SQLite ファイル**を使う。
"""

from __future__ import annotations

import json
from dataclasses import dataclass
from typing import Any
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
        material_fp: 推定の元になった材料 (問い・選択肢) の指紋。
        hints: ``{option_id: identity 名}``。推定に失敗した回は空。
        error: 失敗の理由。成功した回は ``None``。
        tier: Lexora に要求した tier (観測ではなく要求値)。
        generated_at: 作った時刻 (UTC, ISO-8601)。
    """

    head_msg_id: str
    material_fp: str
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
                material_fp  TEXT NOT NULL DEFAULT '',
                hints_json   TEXT NOT NULL,
                error        TEXT,
                tier         TEXT NOT NULL,
                generated_at TEXT NOT NULL,
                UNIQUE(project, thread_id)
            )
        """)
        # material_fp より前に作られた表 (preview の DB) には列が無い。
        # 足した列の既定は '' ∴ どの指紋とも一致せず、古い行は作り直される。
        cursor = await conn.execute("PRAGMA table_info(decision_next_hints)")
        columns = {row[1] for row in await cursor.fetchall()}
        if "material_fp" not in columns:
            await conn.execute(
                "ALTER TABLE decision_next_hints "
                "ADD COLUMN material_fp TEXT NOT NULL DEFAULT ''"
            )
        await conn.commit()

    async def put(
        self,
        *,
        project: str,
        thread_id: str,
        head_msg_id: str,
        material_fp: str,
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
                    project, thread_id, head_msg_id, material_fp, hints_json,
                    error, tier, generated_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    project,
                    thread_id,
                    head_msg_id,
                    material_fp,
                    json.dumps(hints, ensure_ascii=False),
                    error,
                    tier,
                    now,
                ),
            )
            await conn.commit()

    async def get(
        self, *, project: str, thread_id: str, head_msg_id: str, material_fp: str
    ) -> NextHints | None:
        """``head_msg_id`` と ``material_fp`` が両方一致する行だけ返す。

        一致しない = 材料が更新された = この推定は**別の選択肢の推定**。
        同じ ``A`` が別の案を指しているかもしれないので返さない。
        """
        async with aiosqlite.connect(self.db_path) as conn:
            conn.row_factory = aiosqlite.Row
            await self._create_tables(conn)
            cursor = await conn.execute(
                """
                SELECT head_msg_id, material_fp, hints_json, error, tier, generated_at
                FROM decision_next_hints
                WHERE project = ? AND thread_id = ?
                """,
                (project, thread_id),
            )
            row = await cursor.fetchone()

        if row is None or not row_matches(
            row["head_msg_id"], row["material_fp"], head_msg_id=head_msg_id, material_fp=material_fp
        ):
            return None
        hints = parse_hints_json(row["hints_json"])
        if hints is None:
            logger.warning(
                "decision next hints are not JSON",
                project=project,
                thread_id=thread_id,
            )
            return None
        return NextHints(
            head_msg_id=row["head_msg_id"],
            material_fp=row["material_fp"],
            hints=hints,
            error=row["error"],
            tier=row["tier"],
            generated_at=row["generated_at"],
        )


def row_matches(
    row_head_msg_id: Any, row_material_fp: Any, *, head_msg_id: str, material_fp: str
) -> bool:
    """保存行がこの head・この材料の推定か。``get`` と読み取り専用の reader
    (:mod:`magickit.web.decision_inbox_api`) が同じ判定を使う (msg-3083 Obj-6-1)。
    """
    return row_head_msg_id == head_msg_id and row_material_fp == material_fp


def parse_hints_json(text: Any) -> dict[str, str] | None:
    """``hints_json`` → ``{option_id: name}``。JSON でなければ ``None``。

    壊れた保存値 (BLOB の不正な UTF-8 = ``UnicodeDecodeError``、深すぎる入れ子 =
    ``RecursionError``) も ``None``
    (``tests/unit/test_decision_inbox_api.py::test_malformed_stored_json_degrades_to_none``)。
    """
    try:
        raw = json.loads(text)
    except (ValueError, TypeError, RecursionError):
        return None
    return (
        {str(k): str(v) for k, v in raw.items() if isinstance(v, str)}
        if isinstance(raw, dict)
        else {}
    )


__all__ = ["DecisionNextHintStore", "NextHints", "parse_hints_json", "row_matches"]
