"""判断ページの「聞くべきだったか」ラベルの SQLite storage.

thread: spirrow-magickit ``T-decision-page-escalation-feedback-label``
(正本 msg-1407 §1、改訂 msg-1445 / msg-1448 / msg-1451)。

**このモジュールに置くべき理由 (触る前に読む 2 行)**

- **SOT はここ。Conclair には何も書かない** (msg-1393 §1 / msg-1407 §1)。
  ラベルを Conclair の msg にすると ``last_msg_id`` が動き、駐機判定・
  freshness・board がすべて変わる。評価データを書いた副作用でループが動く
  形は採らない。対象 msg は ``target_msg_id`` で参照するだけ。
- **追記専用。行を更新も削除もしない。** 現在のラベルは
  ``(project, thread_id, target_msg_id)`` ごとの ``id`` が最大の行。
  取り消しは ``label='cleared'`` の行を足すことで表す。付け直した事実その
  ものがラベルの信頼度の情報になる (msg-1393 §1)。

``decision_materials`` と同じ SQLite file を共有する (別 DB を作らない —
deploy / backup の対象を増やさない)。並行制御コードは持たない: 書き込みは
単文 INSERT で、行同士が衝突しない。

スナップショットの引き継ぎ元は列で持たない (msg-1405): 同じ
``(project, thread_id, target_msg_id)`` のうち、``id`` が最小の
``material_fresh`` 行がそれである。
"""

from __future__ import annotations

import json
import sqlite3
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

import aiosqlite

from magickit.utils.logging import get_logger

logger = get_logger(__name__)

#: 列の並び。SELECT と INSERT の両方がこれを読む (2 か所で別々に書かない)。
_COLUMNS = (
    "id",
    "project",
    "thread_id",
    "target_msg_id",
    "escalated_by",
    "label",
    "reason_tags_json",
    "note",
    "rules_hash",
    "jev_p",
    "jev_rule",
    "jev_model_version",
    "snapshot_source",
    "tags_mismatch",
    "target_moved",
    "labeled_at",
    # T-fallback-cards-get-label-form-and-route 設計 v3 (msg-2248)。
    "anchor_msg_id",
    "route_at_save",
    "route_detail",
    "heads_revision",
    # T-human-work-labels-and-discretion-precedents 設計 v1〜v3 (msg-2312 /
    # msg-2314 / msg-2316、go msg-2317)。A-2/A-3 の cause と、A-7 の主体と根拠。
    "cause",
    "actor_via",
    "actor_sub",
    "actor_email",
    "actor_client_id",
    "basis_project",
    "basis_thread_id",
    "basis_msg_id",
    "basis_quote",
    "basis_declared",
    # A-4 (設計 v1 msg-2312): この件を受け持つ根本対応 ``<project>/<thread_id>``。
    "fix_ref",
    # 六ヶ条の版のコミット (T-tierc-rules-served-by-magickit rev.2 §3)。
    "rules_commit",
    # B-6 (設計 v1 msg-2312): 判断材料の PUT で届いた有効な判例の集合の hash
    # のスナップショット。rules_hash と同じ引き継ぎ方。
    "precedents_hash",
    # B-3 の画面側 (設計 v1 msg-2312): 「この件の原則を判例の候補にする」の印、
    # その原則 (200 字まで)、すでに判例があったのに聞かれた場合の判例 ID。
    "propose_precedent",
    "precedent_principle",
    "existing_precedent_id",
)
#: 後から足した列 (guarded ADD COLUMN、``decision_materials`` と同じ作法)。
#: 名前は literal なので f-string の ALTER は安全。既存の行は NULL で読まれる:
#: ``anchor_msg_id`` NULL = 「anchor は target 自身」、``route_at_save`` NULL =
#: ``next_human`` (それまでの述語では ``NEXT: human`` の msg にしか書けなかった)。
_LATE_COLUMNS = (
    ("anchor_msg_id", "TEXT"),
    ("route_at_save", "TEXT"),
    ("route_detail", "TEXT"),
    ("heads_revision", "INTEGER"),
    # cause NULL = 記録なし (この列より前の行、任意だった ``next_human`` の行、
    # ``cleared`` の行)。集計はこれを「原因不明」として読む (設計 v3)。
    ("cause", "TEXT"),
    # 書いた主体 (設計 v2 A-7 改)。NULL = この列より前の行 (遡って埋めない)。
    ("actor_via", "TEXT"),
    ("actor_sub", "TEXT"),
    ("actor_email", "TEXT"),
    ("actor_client_id", "TEXT"),
    # 裁定 5 の根拠 (設計 v2 B-3 改)。OAuth 版の MCP から書いた行だけが持つ。
    ("basis_project", "TEXT"),
    ("basis_thread_id", "TEXT"),
    ("basis_msg_id", "TEXT"),
    ("basis_quote", "TEXT"),
    ("basis_declared", "INTEGER"),
    # A-4 の根本対応への参照 (任意)。NULL = 記録なし。
    ("fix_ref", "TEXT"),
    # 判定時の材料の ``rules_commit`` (msg-2476 §3)。NULL = 記録なし。
    ("rules_commit", "TEXT"),
    # B-6 の判例の集合の hash。NULL = 材料に無かった (送信側が送る前の行を含む)。
    ("precedents_hash", "TEXT"),
    # B-3。NULL = この列より前の行 (印なし・ID なしと同じに読む)。
    ("propose_precedent", "INTEGER"),
    ("precedent_principle", "TEXT"),
    ("existing_precedent_id", "TEXT"),
)
#: ラベルのイベントの key。``anchor_msg_id`` が NULL の行 (この列より前の行) は
#: anchor = target として読む (設計 v3 Obj-2-1: 明示的な ``NEXT: human`` の
#: msg はそれ自身が anchor)。
_EVENT_ANCHOR_SQL = "COALESCE(anchor_msg_id, target_msg_id)"
_INSERT_COLUMNS = _COLUMNS[1:]  # id は AUTOINCREMENT
_SELECT = ", ".join(_COLUMNS)


def _now_iso() -> str:
    return datetime.now(timezone.utc).isoformat().replace("+00:00", "Z")


def _row_to_dict(row: aiosqlite.Row) -> dict[str, Any]:
    """DB 行 → API の形。``reason_tags_json`` は list に戻し、フラグは bool。"""
    out = {name: row[name] for name in _COLUMNS}
    raw = out.pop("reason_tags_json")
    out["reason_tags"] = json.loads(raw) if raw else []
    out["tags_mismatch"] = bool(out["tags_mismatch"])
    out["target_moved"] = bool(out["target_moved"])
    if out.get("basis_declared") is not None:
        out["basis_declared"] = bool(out["basis_declared"])
    out["propose_precedent"] = bool(out.get("propose_precedent"))
    detail = out.get("route_detail")
    out["route_detail"] = json.loads(detail) if detail else None
    return out


_CREATE_TABLE = """
CREATE TABLE IF NOT EXISTS escalation_labels (
    id                 INTEGER PRIMARY KEY AUTOINCREMENT,
    project            TEXT NOT NULL,
    thread_id          TEXT NOT NULL,
    target_msg_id      TEXT NOT NULL,
    escalated_by       TEXT,
    label              TEXT NOT NULL,
    reason_tags_json   TEXT,
    note               TEXT,
    rules_hash         TEXT,
    jev_p              REAL,
    jev_rule           TEXT,
    jev_model_version  TEXT,
    snapshot_source    TEXT NOT NULL,
    tags_mismatch      INTEGER NOT NULL DEFAULT 0,
    target_moved       INTEGER NOT NULL DEFAULT 0,
    labeled_at         TEXT NOT NULL
)
"""
_CREATE_INDEX = (
    "CREATE INDEX IF NOT EXISTS idx_escalation_labels_target "
    "ON escalation_labels (project, thread_id, target_msg_id, id)"
)


class EscalationLabelStore:
    """``escalation_labels`` の追記専用 store。

    ``DecisionMaterialStore`` と同じく呼び出しごとに connection を開閉する。
    """

    def __init__(
        self,
        db_path: str,
        *,
        connection_factory: type[sqlite3.Connection] | None = None,
    ) -> None:
        """No I/O here: the schema is made by :meth:`ensure_schema` at startup.

        ``connection_factory`` is passed to ``sqlite3.connect(factory=...)``
        for every connection this store opens (tests install a
        ``set_authorizer`` hook through it).
        """
        self.db_path = db_path
        self._connect_kwargs: dict[str, Any] = (
            {"factory": connection_factory} if connection_factory is not None else {}
        )

    def ensure_schema(self) -> None:
        """Directory, file and current schema. Idempotent; called at startup.

        T-decision-material-readonly-tool §5: the label page's reads
        (:meth:`history` / :meth:`latest_target`) no longer run DDL, a commit
        or ``mkdir``; this is where that moved. :meth:`append` (a write) and
        :meth:`list_labels` (the export, not the page) still run the same DDL.
        """
        Path(self.db_path).parent.mkdir(parents=True, exist_ok=True)
        conn = sqlite3.connect(self.db_path, **self._connect_kwargs)
        try:
            # Serialise inspection + ALTER against a concurrent startup.
            conn.execute("BEGIN IMMEDIATE")
            conn.execute(_CREATE_TABLE)
            columns = {r[1] for r in conn.execute("PRAGMA table_info(escalation_labels)")}
            for name, sql_type in _LATE_COLUMNS:
                if name not in columns:
                    conn.execute(f"ALTER TABLE escalation_labels ADD COLUMN {name} {sql_type}")
            conn.execute(_CREATE_INDEX)
            conn.commit()
        finally:
            conn.close()

    def _connect(self) -> aiosqlite.Connection:
        return aiosqlite.connect(self.db_path, **self._connect_kwargs)

    def _connect_read(self) -> aiosqlite.Connection:
        """SELECT-only read connection. A missing file is an error, never created."""
        if not Path(self.db_path).is_file():
            raise FileNotFoundError("escalation label database file is missing")
        return aiosqlite.connect(
            Path(self.db_path).resolve().as_uri() + "?mode=ro", uri=True, **self._connect_kwargs
        )

    async def _create_tables(self, conn: aiosqlite.Connection) -> None:
        await conn.execute(_CREATE_TABLE)
        cursor = await conn.execute("PRAGMA table_info(escalation_labels)")
        columns = {row[1] for row in await cursor.fetchall()}
        for name, sql_type in _LATE_COLUMNS:
            if name not in columns:
                await conn.execute(
                    f"ALTER TABLE escalation_labels ADD COLUMN {name} {sql_type}"
                )
        await conn.execute(_CREATE_INDEX)
        await conn.commit()

    async def append(self, row: dict[str, Any]) -> dict[str, Any]:
        """1 行を追記し、保存した行 (``id`` / ``labeled_at`` 付き) を返す。

        ``row`` は ``reason_tags`` (list) を持つ API の形で受ける。
        ``labeled_at`` はサーバ時刻で決める (呼び出し側の値は使わない)。
        """
        values = dict(row)
        tags = values.pop("reason_tags", None) or []
        values["reason_tags_json"] = json.dumps(list(tags), ensure_ascii=False)
        values["tags_mismatch"] = int(bool(values.get("tags_mismatch")))
        values["target_moved"] = int(bool(values.get("target_moved")))
        if values.get("basis_declared") is not None:
            values["basis_declared"] = int(bool(values["basis_declared"]))
        values["propose_precedent"] = int(bool(values.get("propose_precedent")))
        values["labeled_at"] = _now_iso()
        detail = values.get("route_detail")
        values["route_detail"] = (
            json.dumps(detail, ensure_ascii=False, sort_keys=True)
            if isinstance(detail, dict)
            else detail
        )
        params = tuple(values.get(name) for name in _INSERT_COLUMNS)
        placeholders = ", ".join("?" for _ in _INSERT_COLUMNS)
        async with self._connect() as conn:
            conn.row_factory = aiosqlite.Row
            await self._create_tables(conn)
            cursor = await conn.execute(
                f"INSERT INTO escalation_labels ({', '.join(_INSERT_COLUMNS)}) "
                f"VALUES ({placeholders})",
                params,
            )
            new_id = cursor.lastrowid
            await conn.commit()
            cursor = await conn.execute(
                f"SELECT {_SELECT} FROM escalation_labels WHERE id = ?", (new_id,)
            )
            stored = await cursor.fetchone()
        logger.info(
            "escalation label stored",
            project=values.get("project"),
            thread_id=values.get("thread_id"),
            target_msg_id=values.get("target_msg_id"),
            label=values.get("label"),
        )
        return _row_to_dict(stored)

    async def history(
        self,
        *,
        project: str,
        thread_id: str,
        target_msg_id: str,
        anchor_msg_id: str | None = None,
    ) -> list[dict[str, Any]]:
        """そのイベント ``(target, anchor)`` の全行を ``id`` 昇順。最後が current。

        ``anchor_msg_id`` を省くと anchor = target (明示的な ``NEXT: human``
        のイベント。この列より前の行もここに入る)。同じ target でも anchor が
        違えば別のイベント (設計 v2 Obj-1-1)。
        """
        anchor = anchor_msg_id or target_msg_id
        # SELECT only (the label page's GET path).
        async with self._connect_read() as conn:
            conn.row_factory = aiosqlite.Row
            cursor = await conn.execute(
                f"SELECT {_SELECT} FROM escalation_labels "
                "WHERE project = ? AND thread_id = ? AND target_msg_id = ? "
                f"AND {_EVENT_ANCHOR_SQL} = ? ORDER BY id ASC",
                (project, thread_id, target_msg_id, anchor),
            )
            rows = await cursor.fetchall()
        return [_row_to_dict(r) for r in rows]

    async def latest_target(
        self, *, project: str, thread_id: str
    ) -> tuple[str, str] | None:
        """そのスレッドで最後にラベル行が書かれた ``(target, anchor)``。無ければ ``None``。"""
        # SELECT only (the label page's GET path).
        async with self._connect_read() as conn:
            cursor = await conn.execute(
                f"SELECT target_msg_id, {_EVENT_ANCHOR_SQL} FROM escalation_labels "
                "WHERE project = ? AND thread_id = ? ORDER BY id DESC LIMIT 1",
                (project, thread_id),
            )
            row = await cursor.fetchone()
        return (row[0], row[1]) if row else None

    async def list_labels(
        self,
        *,
        project: str | None = None,
        since: str | None = None,
        history: bool = False,
    ) -> list[dict[str, Any]]:
        """export 用。``history=False`` はイベント ``(target, anchor)`` ごとの current 行だけ。

        ``since`` は ``labeled_at >= since`` の文字列比較 (ISO8601 UTC 同士
        なので辞書順 = 時刻順)。current モードでは current 行の時刻で絞る
        (古い行で絞ってから current を選ぶと、付け直し済みの古い値が出る)。
        current の ``cleared`` 行も返す: 読む側が「取り消された」と
        「付いたことが無い」を区別できるように。
        """
        where: list[str] = []
        params: list[Any] = []
        if project:
            where.append("project = ?")
            params.append(project)
        if not history:
            # project の絞り込みはサブクエリの内側にも入れる。SQLite は相関の
            # 無いサブクエリに外側の条件を押し込まない (PR #114 gate advisory)。
            inner = "SELECT MAX(id) FROM escalation_labels"
            if project:
                inner += " WHERE project = ?"
                params.append(project)
            where.append(
                f"id IN ({inner} GROUP BY project, thread_id, target_msg_id, "
                f"{_EVENT_ANCHOR_SQL})"
            )
        if since:
            where.append("labeled_at >= ?")
            params.append(since)
        sql = f"SELECT {_SELECT} FROM escalation_labels"
        if where:
            sql += " WHERE " + " AND ".join(where)
        sql += " ORDER BY id ASC"
        async with self._connect() as conn:
            conn.row_factory = aiosqlite.Row
            await self._create_tables(conn)
            cursor = await conn.execute(sql, tuple(params))
            rows = await cursor.fetchall()
        return [_row_to_dict(r) for r in rows]


__all__ = ["EscalationLabelStore"]
