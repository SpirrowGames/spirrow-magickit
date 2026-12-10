"""根本対応の台帳 ``remediation_ledger`` の SQLite storage — A-4.

thread: spirrow-magickit ``T-human-work-labels-and-discretion-precedents``
(Bohr 設計 v1 A-4 msg-2312、v2 の A-4 改 msg-2314、Einstein の go msg-2317)。

- **追記専用。** 行を更新も削除もしない。変更は同じ ``fix_ref`` に ``rev`` を
  1 増やした行を足して表す。current は ``fix_ref`` ごとに ``rev`` が最大の行。
- ``rev`` は ``BEGIN IMMEDIATE`` の中で決め、``UNIQUE(fix_ref, rev)`` を最後の
  砦にする (同時の追記で同じ rev が 2 つできない)。
- 書く入口はダッシュボードと OAuth 版の MCP だけ。**ループ用の MCP からは
  書けない** (読む tool も出さない)。修正した本人が判定の基準日を書けない
  ようにするための境界で、実装者と記録者が別であることまでは保証しない
  (設計 v2 A-4 改)。

``escalation_labels`` / ``decision_materials`` と同じ SQLite file を共有する。
入力の検査 (値の集合・deploy の日付の決め方) は呼び出し側
(:mod:`magickit.web.label_stats`) が受け持ち、ここは保存だけをする。
"""

from __future__ import annotations

import json
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

import aiosqlite

from magickit.utils.logging import get_logger

logger = get_logger(__name__)

#: ``status`` の値。
STATUS_ACTIVE = "active"
STATUS_RETIRED = "retired"
STATUS_VALUES: frozenset[str] = frozenset({STATUS_ACTIVE, STATUS_RETIRED})

#: ``deployed_at_source`` の値。
DEPLOYED_AT_DEPLOY_RECORD = "deploy_record"
DEPLOYED_AT_MANUAL = "manual"

_COLUMNS = (
    "id",
    "fix_ref",
    "rev",
    "causes_json",
    "routes_json",
    "deployed_at",
    "deployed_at_source",
    "deploy_request_id",
    "status",
    "note",
    "actor_via",
    "actor_sub",
    "actor_email",
    "actor_client_id",
    "recorded_at",
)
_INSERT_COLUMNS = _COLUMNS[1:]
_SELECT = ", ".join(_COLUMNS)


def _now_iso() -> str:
    return datetime.now(timezone.utc).isoformat().replace("+00:00", "Z")


def _row_to_dict(row: aiosqlite.Row) -> dict[str, Any]:
    out = {name: row[name] for name in _COLUMNS}
    out["causes"] = json.loads(out.pop("causes_json") or "[]")
    out["routes"] = json.loads(out.pop("routes_json") or "[]")
    return out


class RemediationLedgerStore:
    """``remediation_ledger`` の追記専用 store。呼び出しごとに connection を開閉する。"""

    def __init__(self, db_path: str) -> None:
        self.db_path = db_path
        Path(self.db_path).parent.mkdir(parents=True, exist_ok=True)

    async def _create_tables(self, conn: aiosqlite.Connection) -> None:
        await conn.execute("""
            CREATE TABLE IF NOT EXISTS remediation_ledger (
                id                 INTEGER PRIMARY KEY AUTOINCREMENT,
                fix_ref            TEXT NOT NULL,
                rev                INTEGER NOT NULL,
                causes_json        TEXT NOT NULL,
                routes_json        TEXT NOT NULL,
                deployed_at        TEXT,
                deployed_at_source TEXT,
                deploy_request_id  TEXT,
                status             TEXT NOT NULL,
                note               TEXT,
                actor_via          TEXT,
                actor_sub          TEXT,
                actor_email        TEXT,
                actor_client_id    TEXT,
                recorded_at        TEXT NOT NULL,
                UNIQUE (fix_ref, rev)
            )
        """)
        await conn.commit()

    async def append(self, row: dict[str, Any]) -> dict[str, Any]:
        """``fix_ref`` の次の ``rev`` で 1 行を追記し、保存した行を返す。

        ``row`` は ``causes`` / ``routes`` (list) を持つ形で受ける。``rev`` と
        ``recorded_at`` はここで決める (呼び出し側の値は使わない)。
        """
        values = dict(row)
        values["causes_json"] = json.dumps(list(values.pop("causes", []) or []))
        values["routes_json"] = json.dumps(list(values.pop("routes", []) or []))
        values["recorded_at"] = _now_iso()
        async with aiosqlite.connect(self.db_path) as conn:
            conn.row_factory = aiosqlite.Row
            await self._create_tables(conn)
            await conn.execute("BEGIN IMMEDIATE")
            try:
                cursor = await conn.execute(
                    "SELECT COALESCE(MAX(rev), 0) FROM remediation_ledger WHERE fix_ref = ?",
                    (values["fix_ref"],),
                )
                values["rev"] = int((await cursor.fetchone())[0]) + 1
                params = tuple(values.get(name) for name in _INSERT_COLUMNS)
                cursor = await conn.execute(
                    f"INSERT INTO remediation_ledger ({', '.join(_INSERT_COLUMNS)}) "
                    f"VALUES ({', '.join('?' for _ in _INSERT_COLUMNS)})",
                    params,
                )
                new_id = cursor.lastrowid
                await conn.commit()
            except Exception:
                await conn.rollback()
                raise
            cursor = await conn.execute(
                f"SELECT {_SELECT} FROM remediation_ledger WHERE id = ?", (new_id,)
            )
            stored = await cursor.fetchone()
        logger.info(
            "remediation ledger row stored",
            fix_ref=values.get("fix_ref"),
            rev=values.get("rev"),
            status=values.get("status"),
        )
        return _row_to_dict(stored)

    async def list_rows(self, *, history: bool = False) -> list[dict[str, Any]]:
        """``history=False`` は ``fix_ref`` ごとの current 行 (``rev`` 最大) だけ。"""
        sql = f"SELECT {_SELECT} FROM remediation_ledger"
        if not history:
            sql += (
                " WHERE id IN (SELECT l.id FROM remediation_ledger l "
                "JOIN (SELECT fix_ref, MAX(rev) AS rev FROM remediation_ledger "
                "GROUP BY fix_ref) m ON l.fix_ref = m.fix_ref AND l.rev = m.rev)"
            )
        sql += " ORDER BY fix_ref ASC, rev ASC"
        async with aiosqlite.connect(self.db_path) as conn:
            conn.row_factory = aiosqlite.Row
            await self._create_tables(conn)
            cursor = await conn.execute(sql)
            rows = await cursor.fetchall()
        return [_row_to_dict(r) for r in rows]


__all__ = [
    "RemediationLedgerStore",
    "STATUS_ACTIVE",
    "STATUS_RETIRED",
    "STATUS_VALUES",
    "DEPLOYED_AT_DEPLOY_RECORD",
    "DEPLOYED_AT_MANUAL",
]
