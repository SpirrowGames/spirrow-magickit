"""停止一覧 (stall ledger) の SQLite storage.

thread: spirrow-mindwire/T-unified-stop-watchdog。送り手は mindwire の
stall ledger (sg-tomtebo-01 の scheduled task、15 分ごと)。ループの停止を
1 箇所で監視する watchdog で、毎 tick に「今開いている停止」の集合を
``PUT /v1/stops/{host}`` で丸ごと置く。

**何を持つか**: host ごとに、最後に受け取った停止の集合 (``stops``)、読めて
いない監視入力 (``blind``)、その集合を受け取った時刻 (``received_at``、
magickit の時計)。board の「停止（stall ledger）」欄はこれだけを表示する。

**``received_at`` がこの store の要**: board は別の機械で動いている ∴
sg-tomtebo-01 ごと止まった (あるいは ledger が死んだ) ことは、報告が
**来なくなった**ことでしか分からない。``received_at`` が
``stale_after_seconds`` より古ければ board は赤帯を出す。

**形**: host ごとに 1 行。stops / blind は JSON 列で持つ。置き換えは 1 行の
``INSERT OR REPLACE`` ∴ 原子的で、読みは 1 文の SELECT ∴ 世代が混ざらない
(``ParkedIndexStore`` が sync + rows を 1 文の JOIN で読むのと同じ理由を、
行を分けないことで満たす)。

同じ SQLite file (``settings.db_path``) を ``DecisionMaterialStore`` /
``ParkedIndexStore`` と共有する (deploy / backup の対象を増やさない)。
"""

from __future__ import annotations

import json
from collections.abc import Callable
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import aiosqlite

from magickit.utils.logging import get_logger

logger = get_logger(__name__)


def _utc_now() -> datetime:
    return datetime.now(UTC)


def _iso_z(value: datetime) -> str:
    return value.astimezone(UTC).isoformat(timespec="microseconds").replace("+00:00", "Z")


class StopLedgerStore:
    """host → 停止集合 の SQLite storage (置き換えのみ)。

    1 呼び出し = 1 connection (``ParkedIndexStore`` と同じ作法)。``clock`` は
    ``received_at`` を刻む時計で、テストの差し込み口 (本番は UTC の現在時刻)。
    """

    def __init__(self, db_path: str, *, clock: Callable[[], datetime] | None = None) -> None:
        self.db_path = db_path
        self._clock = clock or _utc_now
        Path(self.db_path).parent.mkdir(parents=True, exist_ok=True)

    def _connect(self) -> aiosqlite.Connection:
        return aiosqlite.connect(self.db_path, isolation_level=None)

    async def _create_tables(self, conn: aiosqlite.Connection) -> None:
        await conn.execute("""
            CREATE TABLE IF NOT EXISTS stop_ledger_hosts (
                host                TEXT PRIMARY KEY,
                schema              INTEGER NOT NULL,
                generated_at        TEXT NOT NULL,
                stale_after_seconds INTEGER NOT NULL,
                received_at         TEXT NOT NULL,
                stop_count          INTEGER NOT NULL,
                stops_json          TEXT NOT NULL,
                blind_json          TEXT NOT NULL
            )
        """)

    async def replace(self, host: str, payload: dict[str, Any]) -> dict[str, Any]:
        """``host`` の集合を ``payload`` で丸ごと置き換える (1 トランザクション)。

        ``payload`` は HTTP 層で検証済みの形 (``schema`` / ``generated_at`` /
        ``stale_after_seconds`` / ``stops`` / ``blind``)。``stops`` が空でも
        行は書く: 空集合の正常受信は「停止 0」であって、未受信ではない。

        Returns ``{host, received_at, stop_count, previous_stop_count}``
        (``previous_stop_count`` は初回受信なら ``None``)。
        """
        stops = list(payload["stops"])
        blind = list(payload["blind"])
        received_at = _iso_z(self._clock())
        async with self._connect() as conn:
            await self._create_tables(conn)
            await conn.execute("BEGIN IMMEDIATE")
            try:
                cursor = await conn.execute(
                    "SELECT stop_count FROM stop_ledger_hosts WHERE host = ?",
                    (host,),
                )
                prior = await cursor.fetchone()
                await conn.execute(
                    """
                    INSERT OR REPLACE INTO stop_ledger_hosts (
                        host, schema, generated_at, stale_after_seconds,
                        received_at, stop_count, stops_json, blind_json
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    (
                        host,
                        int(payload["schema"]),
                        str(payload["generated_at"]),
                        int(payload["stale_after_seconds"]),
                        received_at,
                        len(stops),
                        json.dumps(stops, ensure_ascii=False),
                        json.dumps(blind, ensure_ascii=False),
                    ),
                )
                await conn.execute("COMMIT")
            except BaseException:
                await conn.execute("ROLLBACK")
                raise

        previous = None if prior is None else int(prior[0])
        logger.info(
            "stop ledger replaced",
            host=host,
            stop_count=len(stops),
            previous_stop_count=previous,
        )
        return {
            "host": host,
            "received_at": received_at,
            "stop_count": len(stops),
            "previous_stop_count": previous,
        }

    async def read_snapshot(self) -> dict[str, dict[str, Any]]:
        """全 host の最新の集合を 1 文の SELECT で読む。

        Returns ``{host: {host, schema, generated_at, stale_after_seconds,
        received_at, stop_count, stops: [...], blind: [...]}}``。一度も受信して
        いない host はキーが無い。
        """
        async with self._connect() as conn:
            conn.row_factory = aiosqlite.Row
            await self._create_tables(conn)
            cursor = await conn.execute(
                """
                SELECT host, schema, generated_at, stale_after_seconds,
                       received_at, stop_count, stops_json, blind_json
                FROM stop_ledger_hosts
                ORDER BY host
                """
            )
            records = await cursor.fetchall()

        return {
            rec["host"]: {
                "host": rec["host"],
                "schema": rec["schema"],
                "generated_at": rec["generated_at"],
                "stale_after_seconds": rec["stale_after_seconds"],
                "received_at": rec["received_at"],
                "stop_count": rec["stop_count"],
                "stops": json.loads(rec["stops_json"]),
                "blind": json.loads(rec["blind_json"]),
            }
            for rec in records
        }


__all__ = ["StopLedgerStore"]
