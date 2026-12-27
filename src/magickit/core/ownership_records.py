"""PR ownership の判定記録 (ownership records) の SQLite storage — 段階 C1.

thread: spirrow-magickit/T-pr-page-ownership-command-not-wired。設計は
Bohr の (c') msg-3439 → (c'') msg-3441 → (c''') msg-3443 → (c'''') msg-3479
→ (c⁵) msg-3481 → (c⁶) msg-3483、Einstein の go は msg-3484。

**何を持つか**: mindwire の conductor が、発言 1 件ごとに mindwire 自身の
handoff resolver と roster で下した ownership の判定 (PR #704 の
``tail_evidence`` と同じ規則)。magickit は判定しない。受け取って保存し、
C2 の reader が ``last_msg_id`` と一致する記録を引くだけにする
(msg-3437 (c): resolver と roster の正本は mindwire に一つだけ)。

- キーは ``(project, thread_id, msg_id)``。発言 ID が違う記録どうしは
  互いに触れない。到着順が逆でも、reader は ``last_msg_id`` と一致する記録
  しか見ない (msg-3439)。
- ``state`` は ``evidence`` / ``none`` / ``unread`` の三つ (msg-3439)。
  ``evidence`` は PR を指す証拠が 1 件以上、``none`` は正常に判定して証拠が
  無かった、``unread`` は同じ入力で判定し直しても判定できないもの
  (一時的に判定できなかったものは送り手が送らない、msg-3441)。
- 同じキーへの書き込みは、``read_at`` (その記録の入力を実際に読んだ時刻)
  が保存済みより **新しいときだけ** 受け付ける (msg-3441 / msg-3443)。
  同じ時刻・古い時刻は拒否し、元の記録が残る。
- 判断材料 (``decision_materials``) とは別の表で、判断材料の PUT はこの表を
  一切触らない (msg-3439)。
- 自動削除はしない (msg-3443 Obj-7-4)。

**全件判定 (スナップショット)**: mindwire が全 project・全 open スレッドを
読み切って判定できたときだけ送る一括の記録 (msg-3443)。

- 世代は ``scan_started_at``。保存済みの値 **以下** なら一括要求の全体を
  拒否する (成功時刻は逆戻りせず、中の記録も反映しない)。
- 中に ``read_at < scan_started_at`` の記録が 1 件でもあれば全体を拒否する
  (msg-3479)。C1 が確かめられるのは **申告された** 時刻の関係だけで、
  送り手が古い判定に新しい時刻を付け直したことは検出できない。判定を毎回
  やり直すことは B の契約とテストで担保する (msg-3481 Obj-9-3)。
- 受理したら、各記録を同じ ``read_at`` 規則で反映し (後から保存された個別の
  記録のほうが新しければそちらが残る)、最後に成功した ``scan_started_at``
  を更新する。この二つは一つのトランザクションで行い、途中で失敗すれば
  どちらも反映しない。

同じ SQLite file (``settings.db_path``) を ``DecisionMaterialStore`` /
``ParkedIndexStore`` と共有する (deploy / backup の対象を増やさない)。
"""

from __future__ import annotations

import json
import re
from collections.abc import Callable, Iterable
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Literal

import aiosqlite

from magickit.utils.logging import get_logger

logger = get_logger(__name__)

STATE_EVIDENCE = "evidence"
STATE_NONE = "none"
STATE_UNREAD = "unread"
STATES = frozenset({STATE_EVIDENCE, STATE_NONE, STATE_UNREAD})

#: ``put_record`` / ``apply_snapshot`` の結果。
Outcome = Literal["stored", "replaced", "kept"]


def _utc_now() -> datetime:
    return datetime.now(timezone.utc)


def _iso_z(value: datetime) -> str:
    return (
        value.astimezone(timezone.utc)
        .isoformat(timespec="microseconds")
        .replace("+00:00", "Z")
    )


#: 受け付ける時刻の表現: ``YYYY-MM-DDTHH:MM:SS[.f{1,6}]Z``。区切りは ``T``
#: だけ (``datetime.fromisoformat`` は任意の 1 文字を区切りとして受けるので、
#: 先にここで形を決める)。小数秒は **6 桁まで**: datetime はマイクロ秒より
#: 下を切り捨てるので、7 桁以上を受けると別の時刻が同じ値になり、``read_at``
#: の「より新しいときだけ」と ``read_at < scan_started_at`` の判定を誤る
#: (PR #216 gate round 1 Obj-2 / Obj-3)。送り手の ``_iso_z`` は 6 桁で出す。
#: 拒否は ``tests/unit/test_ownership_records.py::
#: test_parse_iso_z_refuses_other_shapes`` が固定する。
_ISO_Z_RE = re.compile(r"[0-9]{4}-[0-9]{2}-[0-9]{2}T[0-9]{2}:[0-9]{2}:[0-9]{2}(?:\.[0-9]{1,6})?Z")


def parse_iso_z(value: Any) -> datetime | None:
    """``_ISO_Z_RE`` の形の UTC 時刻を aware datetime に。違えば ``None``。

    時刻の比較は文字列ではなくここで得た datetime で行う (桁数の違う小数秒を
    文字列比較すると順序を誤るため)。
    """
    if not isinstance(value, str) or not _ISO_Z_RE.fullmatch(value):
        return None
    try:
        parsed = datetime.fromisoformat(value[:-1] + "+00:00")
    except ValueError:
        return None
    return parsed.astimezone(timezone.utc)


class SnapshotRejected(Exception):
    """一括 PUT の全体を拒否した。``reason`` は ``stale_generation`` か
    ``record_read_before_scan``。何も反映していない。"""

    def __init__(self, reason: str, **details: Any) -> None:
        super().__init__(reason)
        self.reason = reason
        self.details = details


class OwnershipRecordStore:
    """``(project, thread_id, msg_id)`` → 判定記録 の SQLite storage。

    1 呼び出し = 1 connection (``ParkedIndexStore`` と同じ作法)。``clock`` は
    ``stored_at`` / ``received_at`` を刻む時計で、テストの差し込み口。

    入力は HTTP 層 (:mod:`magickit.web.ownership_records`) で検証済みの形:
    ``read_at`` は ``...Z`` の文字列、``state`` は三値のどれか、``evidence``
    は ``state == "evidence"`` のときだけ 1 件以上。
    """

    def __init__(
        self, db_path: str, *, clock: Callable[[], datetime] | None = None
    ) -> None:
        self.db_path = db_path
        self._clock = clock or _utc_now
        Path(self.db_path).parent.mkdir(parents=True, exist_ok=True)

    def _connect(self) -> aiosqlite.Connection:
        # isolation_level=None: トランザクション境界を BEGIN IMMEDIATE /
        # COMMIT だけにする (ParkedIndexStore と同じ)。
        return aiosqlite.connect(self.db_path, isolation_level=None)

    async def _create_tables(self, conn: aiosqlite.Connection) -> None:
        await conn.execute("""
            CREATE TABLE IF NOT EXISTS ownership_records (
                project       TEXT NOT NULL,
                thread_id     TEXT NOT NULL,
                msg_id        TEXT NOT NULL,
                state         TEXT NOT NULL,
                evidence_json TEXT NOT NULL,
                read_at       TEXT NOT NULL,
                stored_at     TEXT NOT NULL,
                PRIMARY KEY (project, thread_id, msg_id)
            )
        """)
        # 最後に成功した全件判定。行は高々 1 つ (id = 1)。
        await conn.execute("""
            CREATE TABLE IF NOT EXISTS ownership_scan_sync (
                id              INTEGER PRIMARY KEY CHECK (id = 1),
                scan_started_at TEXT NOT NULL,
                received_at     TEXT NOT NULL,
                record_count    INTEGER NOT NULL
            )
        """)

    async def _upsert_newer(
        self,
        conn: aiosqlite.Connection,
        project: str,
        record: dict[str, Any],
        stored_at: str,
    ) -> Outcome:
        """``read_at`` が保存済みより新しいときだけ書く。呼び手がトランザクションを持つ。"""
        cursor = await conn.execute(
            "SELECT read_at FROM ownership_records "
            "WHERE project = ? AND thread_id = ? AND msg_id = ?",
            (project, record["thread_id"], record["msg_id"]),
        )
        prior = await cursor.fetchone()
        if prior is not None:
            prior_at = parse_iso_z(prior[0])
            new_at = parse_iso_z(record["read_at"])
            assert new_at is not None  # HTTP 層で検証済み
            if prior_at is not None and new_at <= prior_at:
                return "kept"
        await conn.execute(
            """
            INSERT OR REPLACE INTO ownership_records (
                project, thread_id, msg_id, state, evidence_json, read_at, stored_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?)
            """,
            (
                project,
                record["thread_id"],
                record["msg_id"],
                record["state"],
                json.dumps(record.get("evidence") or [], sort_keys=True),
                record["read_at"],
                stored_at,
            ),
        )
        return "stored" if prior is None else "replaced"

    async def put_record(self, project: str, record: dict[str, Any]) -> Outcome:
        """routing 時の個別 PUT 1 件。``kept`` = 保存済みのほうが新しいか同じ時刻。"""
        stored_at = _iso_z(self._clock())
        async with self._connect() as conn:
            await self._create_tables(conn)
            await conn.execute("BEGIN IMMEDIATE")
            try:
                outcome = await self._upsert_newer(conn, project, record, stored_at)
                await conn.execute("COMMIT")
            except BaseException:
                await conn.execute("ROLLBACK")
                raise
        return outcome

    async def apply_snapshot(
        self, scan_started_at: str, records: list[dict[str, Any]]
    ) -> dict[str, Any]:
        """完全な全件判定を 1 トランザクションで反映する。

        ``records`` の各要素は ``project`` を含む (全 project 分を 1 回で送る)。
        拒否すれば :class:`SnapshotRejected` を投げ、何も反映しない。
        Returns ``{scan_started_at, received_at, record_count, stored,
        replaced, kept, previous_scan_started_at}``。
        """
        scan_at = parse_iso_z(scan_started_at)
        assert scan_at is not None  # HTTP 層で検証済み
        for i, record in enumerate(records):
            read_at = parse_iso_z(record["read_at"])
            assert read_at is not None
            if read_at < scan_at:
                raise SnapshotRejected(
                    "record_read_before_scan",
                    index=i,
                    read_at=record["read_at"],
                    scan_started_at=scan_started_at,
                )
        received_at = _iso_z(self._clock())
        counts = {"stored": 0, "replaced": 0, "kept": 0}
        async with self._connect() as conn:
            await self._create_tables(conn)
            await conn.execute("BEGIN IMMEDIATE")
            try:
                cursor = await conn.execute(
                    "SELECT scan_started_at FROM ownership_scan_sync WHERE id = 1"
                )
                prior = await cursor.fetchone()
                previous = None if prior is None else prior[0]
                prior_at = None if previous is None else parse_iso_z(previous)
                if prior_at is not None and scan_at <= prior_at:
                    raise SnapshotRejected(
                        "stale_generation",
                        scan_started_at=scan_started_at,
                        stored_scan_started_at=previous,
                    )
                for record in records:
                    outcome = await self._upsert_newer(
                        conn, record["project"], record, received_at
                    )
                    counts[outcome] += 1
                await conn.execute(
                    """
                    INSERT OR REPLACE INTO ownership_scan_sync (
                        id, scan_started_at, received_at, record_count
                    ) VALUES (1, ?, ?, ?)
                    """,
                    (scan_started_at, received_at, len(records)),
                )
                await conn.execute("COMMIT")
            except BaseException:
                await conn.execute("ROLLBACK")
                raise
        logger.info(
            "ownership snapshot applied",
            scan_started_at=scan_started_at,
            record_count=len(records),
            **counts,
        )
        return {
            "scan_started_at": scan_started_at,
            "received_at": received_at,
            "record_count": len(records),
            "previous_scan_started_at": previous,
            **counts,
        }

    @staticmethod
    async def _read_last_scan(conn: aiosqlite.Connection) -> dict[str, Any] | None:
        cursor = await conn.execute(
            "SELECT scan_started_at, received_at, record_count "
            "FROM ownership_scan_sync WHERE id = 1"
        )
        row = await cursor.fetchone()
        if row is None:
            return None
        return {"scan_started_at": row[0], "received_at": row[1], "record_count": row[2]}

    @staticmethod
    async def _read_records(
        conn: aiosqlite.Connection, wanted: list[tuple[str, str, str]]
    ) -> dict[tuple[str, str, str], dict[str, Any]]:
        """呼び手が持つトランザクションの中で記録を引く。"""
        found: dict[tuple[str, str, str], dict[str, Any]] = {}
        for project, thread_id, msg_id in wanted:
            cursor = await conn.execute(
                "SELECT state, evidence_json, read_at, stored_at "
                "FROM ownership_records "
                "WHERE project = ? AND thread_id = ? AND msg_id = ?",
                (project, thread_id, msg_id),
            )
            row = await cursor.fetchone()
            if row is None:
                continue
            found[(project, thread_id, msg_id)] = {
                "project": project,
                "thread_id": thread_id,
                "msg_id": msg_id,
                "state": row[0],
                "evidence": json.loads(row[1]),
                "read_at": row[2],
                "stored_at": row[3],
            }
        return found

    async def last_scan(self) -> dict[str, Any] | None:
        """最後に成功した全件判定 ``{scan_started_at, received_at, record_count}``。未受信なら ``None``。"""
        async with self._connect() as conn:
            await self._create_tables(conn)
            return await self._read_last_scan(conn)

    async def get_records(
        self, keys: Iterable[tuple[str, str, str]]
    ) -> dict[tuple[str, str, str], dict[str, Any]]:
        """``(project, thread_id, msg_id)`` ごとの記録。無いキーは結果に含まれない。

        全キーを 1 connection・1 トランザクションの中で読む (読む途中で
        書き込みが commit しても、返す集合は一つの時点のもの)。
        """
        wanted = list(dict.fromkeys(keys))
        async with self._connect() as conn:
            await self._create_tables(conn)
            await conn.execute("BEGIN")
            try:
                return await self._read_records(conn, wanted)
            finally:
                await conn.execute("COMMIT")

    async def diagnose(
        self, open_threads: Iterable[tuple[str, str, str]]
    ) -> dict[str, Any]:
        """C2 を再開する条件を確かめる診断 (msg-3439 C1 / msg-3443)。

        ``open_threads`` は ``(project, thread_id, last_msg_id)``。記録が無い
        スレッドと ``unread`` のスレッドを別々に数え、ID も返す。最後に
        成功した全件判定と、表の記録の総数 (増え方を測るため、msg-3443
        Obj-7-4) も返す。画面にはまだ繋がない。

        記録・総数・最後の全件判定は 1 connection・1 読み取りトランザクション
        で読む。別々に読むと、途中で commit した新しい世代の ``last_scan`` と
        古い世代の記録を組み合わせた、存在しなかった状態を報告し得る
        (PR #216 gate round 1 Obj-4)。1 connection であることは
        ``tests/unit/test_ownership_records.py::
        test_diagnose_reads_everything_through_one_connection`` が、記録を
        読んだ後に別 connection が新しい世代を commit しても報告が元の世代の
        ままであることは ``tests/unit/test_ownership_records.py::
        test_diagnose_keeps_one_generation_when_a_snapshot_commits_mid_report``
        が固定する (PR #216 gate round 2 Obj-1)。
        """
        keys = list(dict.fromkeys(open_threads))
        async with self._connect() as conn:
            await self._create_tables(conn)
            await conn.execute("BEGIN")
            try:
                records = await self._read_records(conn, keys)
                cursor = await conn.execute("SELECT COUNT(*) FROM ownership_records")
                (total,) = await cursor.fetchone()  # type: ignore[misc]
                last_scan = await self._read_last_scan(conn)
            finally:
                await conn.execute("COMMIT")
        missing = [f"{p}/{t}" for p, t, m in keys if (p, t, m) not in records]
        unread = [
            f"{p}/{t}"
            for p, t, m in keys
            if records.get((p, t, m), {}).get("state") == STATE_UNREAD
        ]
        return {
            "open_threads": len(keys),
            "missing_count": len(missing),
            "missing": missing,
            "unread_count": len(unread),
            "unread": unread,
            "last_scan": last_scan,
            "stored_record_count": int(total),
        }

__all__ = [
    "STATES",
    "STATE_EVIDENCE",
    "STATE_NONE",
    "STATE_UNREAD",
    "OwnershipRecordStore",
    "SnapshotRejected",
    "parse_iso_z",
]
