"""判例 (precedent) の SQLite storage — 判例による一次対応 単位 1 (A).

設計: 「判例による一次対応 設計」(2026-12-09、
https://claude.ai/artifact/7mNVd7TqMcGDyWzneVRwwk ) §3 A。

**このモジュールに置くべき理由 (触る前に読む 3 行)**

- 裁定は Conclair の ``decide`` メッセージにしか残らず、判断材料は
  ``decision_materials`` の UPSERT で上書きされる ∴ 「そのとき何を問われ、
  何を選んだか」を後から復元できない。判断ページから裁定を送るたびに、
  送った時点の問い・選択肢・答え・経路をここへ 1 行写す。
- **追記専用。行を更新も削除もしない** (:mod:`escalation_labels` と同じ作り)。
  ``status`` / ``superseded_by`` の変更 (retire / supersede) の操作は今は無い。
  作るときも行を書き換えず、別の行で表す。
- **正本はここ**。Prismind の ``add_knowledge(category="precedent")`` は検索用の
  索引にすぎない (書き込みは :mod:`magickit.web.precedents`、fail-open)。

``status = standing`` (「次から同じ趣旨は前例どおりでよい」) にできるのは人が
裁定フォームで印を付けたときだけ。第 1・3・6 条 (金銭的コスト / 取り消せない
操作・外部公開 / 信頼境界の拡大) のタグが付いた判例は ``standing`` にできない
——— :meth:`PrecedentStore.append` がコードで拒否する (呼び出し側の検査に
頼らない、二重の検査)。

``decision_materials`` と同じ SQLite file を共有する (別 DB を作らない —
deploy / backup の対象を増やさない)。並行制御コードは持たない: 書き込みは
単文 INSERT で、行同士が衝突しない。
"""

from __future__ import annotations

import json
from collections.abc import Iterable
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import aiosqlite

from magickit.utils.logging import get_logger

logger = get_logger(__name__)

#: ``status`` の 3 値。
STATUS_RAW = "raw"
STATUS_STANDING = "standing"
STATUS_RETIRED = "retired"
STATUSES: frozenset[str] = frozenset({STATUS_RAW, STATUS_STANDING, STATUS_RETIRED})

#: ``scope`` の 3 値。既定は ``project`` (Takahito 2026-12-09 の仮置き:
#: ``global`` は人が明示したときだけ)。
SCOPE_THREAD = "thread"
SCOPE_PROJECT = "project"
SCOPE_GLOBAL = "global"
SCOPES: frozenset[str] = frozenset({SCOPE_THREAD, SCOPE_PROJECT, SCOPE_GLOBAL})
DEFAULT_SCOPE = SCOPE_PROJECT

#: ``standing`` にできない条のタグ (設計 §3 A)。第 1 条 = 金銭的コストの増加、
#: 第 3 条 = 取り消せない操作・外部への公開、第 6 条 = 信頼境界を広げる変更。
#: どれも「前例どおりで進めてよい」を常設にすると、人が見ないまま同じ種類の
#: 判断が通る形になる。
NON_STANDING_RULE_TAGS: frozenset[str] = frozenset({"rule_1", "rule_3", "rule_6"})

#: 原則の一文の上限 (字数)。ラベルの 1 行メモ (``NOTE_MAX``) と同じ。
PRINCIPLE_MAX = 200


class PrecedentRefusedError(ValueError):
    """``standing`` にできない行を ``standing`` で書こうとした。何も書いていない。"""


def standing_blockers(tags: Iterable[str] | None) -> list[str]:
    """``standing`` を妨げるタグ (:data:`NON_STANDING_RULE_TAGS` に当たるもの)、昇順。"""
    return sorted({t for t in (tags or []) if t in NON_STANDING_RULE_TAGS})


#: 列の並び。SELECT と INSERT の両方がこれを読む (2 か所で別々に書かない)。
_COLUMNS = (
    "id",
    # 出所
    "project",
    "thread_id",
    "decide_msg_id",
    "head_msg_id",
    "created_at",
    # 問い (送信時点の判断材料の複写。材料が新鮮でなければ NULL)
    "question",
    "options_json",
    "recommendation",
    "unknowns_json",
    # 答え
    "chosen_option",
    "freeform",
    "next_participant",
    "followed_recommendation",
    # 経路
    "route",
    "stop_reason",
    "parked_lane",
    "jev_p",
    "jev_rule",
    "rules_hash",
    # ラベル (ラベル行と同じ値)
    "label",
    "tags_json",
    "cause",
    # 運用
    "status",
    "scope",
    "principle",
    "superseded_by",
    # 書いた主体 (ラベルの ``actor_*`` と同じ。記録であって扉ではない)
    "actor_via",
    "actor_email",
    # 送ったときカードに出ていた前例のヒントと、それに従ったか (単位 2 §C)。
    # ヒントが無ければ NULL。一致率はこの列で数える。
    "hint_kind",
    "hint_precedent_id",
    "hint_followed",
    "hint_json",
)
#: 後から足す列 (guarded ADD COLUMN、``escalation_labels`` と同じ作法)。
#: 単位 1 の表が先に本番に出ても、単位 2 の起動で列が足される。
_LATE_COLUMNS: tuple[tuple[str, str], ...] = (
    ("hint_kind", "TEXT"),
    ("hint_precedent_id", "INTEGER"),
    ("hint_followed", "INTEGER"),
    ("hint_json", "TEXT"),
)
_INSERT_COLUMNS = _COLUMNS[1:]  # id は AUTOINCREMENT
_SELECT = ", ".join(_COLUMNS)


def _now_iso() -> str:
    return datetime.now(UTC).isoformat().replace("+00:00", "Z")


def _row_to_dict(row: aiosqlite.Row) -> dict[str, Any]:
    """DB 行 → API の形。JSON 列は list / dict に戻し、フラグは bool。"""
    out = {name: row[name] for name in _COLUMNS}
    for raw_key, key in (
        ("options_json", "options"),
        ("unknowns_json", "unknowns"),
        ("tags_json", "tags"),
        ("hint_json", "hint"),
    ):
        raw = out.pop(raw_key)
        out[key] = json.loads(raw) if raw else None
    if out["tags"] is None:
        out["tags"] = []
    for flag in ("followed_recommendation", "hint_followed"):
        if out.get(flag) is not None:
            out[flag] = bool(out[flag])
    return out


class PrecedentStore:
    """``precedents`` の追記専用 store。

    ``EscalationLabelStore`` と同じく呼び出しごとに connection を開閉する。
    """

    def __init__(self, db_path: str) -> None:
        self.db_path = db_path
        Path(self.db_path).parent.mkdir(parents=True, exist_ok=True)

    async def _create_tables(self, conn: aiosqlite.Connection) -> None:
        await conn.execute("""
            CREATE TABLE IF NOT EXISTS precedents (
                id                      INTEGER PRIMARY KEY AUTOINCREMENT,
                project                 TEXT NOT NULL,
                thread_id               TEXT NOT NULL,
                decide_msg_id           TEXT,
                head_msg_id             TEXT,
                created_at              TEXT NOT NULL,
                question                TEXT,
                options_json            TEXT,
                recommendation          TEXT,
                unknowns_json           TEXT,
                chosen_option           TEXT,
                freeform                TEXT,
                next_participant        TEXT,
                followed_recommendation INTEGER,
                route                   TEXT,
                stop_reason             TEXT,
                parked_lane             TEXT,
                jev_p                   REAL,
                jev_rule                TEXT,
                rules_hash              TEXT,
                label                   TEXT,
                tags_json               TEXT,
                cause                   TEXT,
                status                  TEXT NOT NULL,
                scope                   TEXT NOT NULL,
                principle               TEXT,
                superseded_by           INTEGER,
                actor_via               TEXT,
                actor_email             TEXT
            )
        """)
        cursor = await conn.execute("PRAGMA table_info(precedents)")
        columns = {row[1] for row in await cursor.fetchall()}
        for name, sql_type in _LATE_COLUMNS:
            if name not in columns:
                await conn.execute(f"ALTER TABLE precedents ADD COLUMN {name} {sql_type}")
        await conn.execute(
            "CREATE INDEX IF NOT EXISTS idx_precedents_project "
            "ON precedents (project, id)"
        )
        await conn.commit()

    async def append(self, row: dict[str, Any]) -> dict[str, Any]:
        """1 行を追記し、保存した行 (``id`` / ``created_at`` 付き) を返す。

        ``row`` は API の形で受ける (``options`` / ``unknowns`` / ``tags`` は
        list)。``created_at`` はサーバ時刻で決める (呼び出し側の値は使わない)。

        Raises:
            PrecedentRefusedError: ``status`` / ``scope`` が知らない値、または
                ``standing`` なのに原則の一文が無い・長すぎる・第 1・3・6 条の
                タグが付いている。何も書かない。
        """
        values = dict(row)
        status = values.get("status") or STATUS_RAW
        scope = values.get("scope") or DEFAULT_SCOPE
        if status not in STATUSES:
            raise PrecedentRefusedError(f"unknown status {status!r}")
        if scope not in SCOPES:
            raise PrecedentRefusedError(f"unknown scope {scope!r}")
        tags = list(values.pop("tags", None) or [])
        principle = (values.get("principle") or "").strip() or None
        if principle is not None and len(principle) > PRINCIPLE_MAX:
            raise PrecedentRefusedError(f"principle is longer than {PRINCIPLE_MAX} characters")
        if status == STATUS_STANDING:
            if principle is None:
                raise PrecedentRefusedError("a standing precedent needs a principle")
            blockers = standing_blockers(tags)
            if blockers:
                raise PrecedentRefusedError(
                    f"a precedent tagged {', '.join(blockers)} cannot be standing"
                )
        values["status"] = status
        values["scope"] = scope
        values["principle"] = principle
        values["tags_json"] = json.dumps(tags, ensure_ascii=False)
        for key, raw_key in (
            ("options", "options_json"),
            ("unknowns", "unknowns_json"),
            ("hint", "hint_json"),
        ):
            value = values.pop(key, None)
            values[raw_key] = (
                json.dumps(value, ensure_ascii=False) if value is not None else None
            )
        for flag in ("followed_recommendation", "hint_followed"):
            followed = values.get(flag)
            values[flag] = None if followed is None else int(bool(followed))
        values["created_at"] = _now_iso()
        params = tuple(values.get(name) for name in _INSERT_COLUMNS)
        placeholders = ", ".join("?" for _ in _INSERT_COLUMNS)
        async with aiosqlite.connect(self.db_path) as conn:
            conn.row_factory = aiosqlite.Row
            await self._create_tables(conn)
            cursor = await conn.execute(
                f"INSERT INTO precedents ({', '.join(_INSERT_COLUMNS)}) "
                f"VALUES ({placeholders})",
                params,
            )
            new_id = cursor.lastrowid
            await conn.commit()
            cursor = await conn.execute(
                f"SELECT {_SELECT} FROM precedents WHERE id = ?", (new_id,)
            )
            stored = await cursor.fetchone()
        logger.info(
            "precedent stored",
            precedent_id=new_id,
            project=values.get("project"),
            thread_id=values.get("thread_id"),
            decide_msg_id=values.get("decide_msg_id"),
            status=status,
        )
        return _row_to_dict(stored)

    async def get(self, precedent_id: int) -> dict[str, Any] | None:
        """1 行。無ければ ``None``。"""
        async with aiosqlite.connect(self.db_path) as conn:
            conn.row_factory = aiosqlite.Row
            await self._create_tables(conn)
            cursor = await conn.execute(
                f"SELECT {_SELECT} FROM precedents WHERE id = ?", (precedent_id,)
            )
            row = await cursor.fetchone()
        return _row_to_dict(row) if row else None

    async def list_precedents(
        self,
        *,
        project: str | None = None,
        statuses: Iterable[str] | None = None,
        since: str | None = None,
        limit: int | None = None,
        newest_first: bool = False,
    ) -> list[dict[str, Any]]:
        """export / 照合の候補用。

        ``since`` は ``created_at >= since`` の文字列比較 (ISO8601 UTC 同士
        なので辞書順 = 時刻順)。
        """
        where: list[str] = []
        params: list[Any] = []
        if project:
            where.append("project = ?")
            params.append(project)
        wanted = [s for s in (statuses or []) if s]
        if wanted:
            where.append(f"status IN ({', '.join('?' for _ in wanted)})")
            params.extend(wanted)
        if since:
            where.append("created_at >= ?")
            params.append(since)
        sql = f"SELECT {_SELECT} FROM precedents"
        if where:
            sql += " WHERE " + " AND ".join(where)
        sql += " ORDER BY id DESC" if newest_first else " ORDER BY id ASC"
        if limit is not None:
            sql += " LIMIT ?"
            params.append(int(limit))
        async with aiosqlite.connect(self.db_path) as conn:
            conn.row_factory = aiosqlite.Row
            await self._create_tables(conn)
            cursor = await conn.execute(sql, tuple(params))
            rows = await cursor.fetchall()
        return [_row_to_dict(r) for r in rows]


__all__ = [
    "DEFAULT_SCOPE",
    "NON_STANDING_RULE_TAGS",
    "PRINCIPLE_MAX",
    "SCOPES",
    "SCOPE_GLOBAL",
    "SCOPE_PROJECT",
    "SCOPE_THREAD",
    "STATUSES",
    "STATUS_RAW",
    "STATUS_RETIRED",
    "STATUS_STANDING",
    "PrecedentRefusedError",
    "PrecedentStore",
    "standing_blockers",
]
