"""裁量の判例の表 ``discretion_precedents`` — B1 (B-1 / B-2 / B-5).

thread: spirrow-magickit ``T-human-work-labels-and-discretion-precedents``
(Bohr 設計 v1 B-1/B-2/B-5 msg-2312、v2 の B-1/B-2 改・B-3 改・B-5 改 msg-2314、
B1 の指示 msg-2425、Einstein の go msg-2426)。

- **追記専用。** 行を更新も削除もしない。変更 (本文・projects・状態) は同じ
  ``precedent_id`` に ``rev`` を 1 増やした行を足して表す。current は
  ``precedent_id`` ごとに ``rev`` が最大の行。
- ``version`` は本文の 5 項目 (``kind`` / ``narrows`` / ``principle`` /
  ``applies_when`` / ``does_not_apply_when``) が変わったときだけ増やす。
  ``content_hash`` もこの 5 項目から作る。``projects`` と状態の変更では
  ``rev`` だけが増える (設計 v2 B-1/B-2 改)。
- 遷移は :data:`TRANSITIONS` のものだけ。新しい判例は ``candidate`` で始まる。
- 状態を移す操作はすべて ``expected_rev`` を受け、``BEGIN IMMEDIATE`` の中で
  current の rev との一致・遷移・上限を確かめてから追記する。上限
  (``max_active``) を掛けるのは active の件数が増える遷移 (→ active で、
  current が active でないもの) だけ。``UNIQUE(precedent_id, rev)`` が最後の砦。
  同時の承認で片方だけが通ることは
  ``tests/unit/test_discretion_precedents.py::test_concurrent_approvals_at_limit_minus_one``
  が固定する。

本文の検査 (:func:`validate_content`) と hash (:func:`precedents_hash`) もここに
置く。書く入口 (OAuth 版の MCP の ``precedent_propose``、B2 の承認画面) は
主体と根拠を確かめてからここを呼ぶ。
"""

from __future__ import annotations

import hashlib
import json
import re
import unicodedata
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

import aiosqlite

from magickit.utils.logging import get_logger

logger = get_logger(__name__)

# ---------------------------------------------------------------------------
# 値の集合
# ---------------------------------------------------------------------------

KIND_NO_ASK = "no_ask"
KIND_ASK = "ask"
KIND_NO_HUMAN_TASK = "no_human_task"
KIND_VALUES: frozenset[str] = frozenset({KIND_NO_ASK, KIND_ASK, KIND_NO_HUMAN_TASK})

NARROWS_RULE_2 = "rule_2"
NARROWS_RULE_4 = "rule_4"
NARROWS_NONE = "none"

#: kind ごとに許す ``narrows`` (設計 v1 B-2 の表)。rule_1 / rule_3 / rule_6 を
#: 狭める値はどの kind にも無いので、構造上書けない
#: (``tests/unit/test_discretion_precedents.py::test_validate_content_refusals``)。
NARROWS_BY_KIND: dict[str, frozenset[str]] = {
    KIND_NO_ASK: frozenset({NARROWS_RULE_2, NARROWS_NONE}),
    KIND_NO_HUMAN_TASK: frozenset({NARROWS_RULE_4}),
    KIND_ASK: frozenset({NARROWS_NONE}),
}

STATUS_CANDIDATE = "candidate"
STATUS_ACTIVE = "active"
STATUS_WITHDRAWN = "withdrawn"
STATUS_REJECTED = "rejected"
STATUS_PROMOTED = "promoted"
STATUS_VALUES: frozenset[str] = frozenset(
    {STATUS_CANDIDATE, STATUS_ACTIVE, STATUS_WITHDRAWN, STATUS_REJECTED, STATUS_PROMOTED}
)

#: 許す遷移 (設計 v1 B-1)。withdrawn / rejected / promoted は終わりの状態。
TRANSITIONS: dict[str, frozenset[str]] = {
    STATUS_CANDIDATE: frozenset({STATUS_ACTIVE, STATUS_REJECTED, STATUS_CANDIDATE}),
    STATUS_ACTIVE: frozenset({STATUS_WITHDRAWN, STATUS_PROMOTED, STATUS_ACTIVE}),
    STATUS_WITHDRAWN: frozenset(),
    STATUS_REJECTED: frozenset(),
    STATUS_PROMOTED: frozenset(),
}

#: 有効な判例の上限の既定 (設定 ``precedents.max_active``)。
DEFAULT_MAX_ACTIVE = 30

#: ``precedents_hash`` の形 (設計 v1 B-6)。
PRECEDENTS_HASH_RE = re.compile(r"^pv1:[0-9a-f]{64}$")

#: 読む tool が返す固定の文 (設計 v1 B-5)。
INVARIANT = "第 1・3・6 条に当たる件は、判例があっても人に聞く。"

#: 原則の長さの上限 (字数、正規化の後)。設計に値は無く、入力を有限にするため
#: の実装の値。条件の各項目も同じ上限。
PRINCIPLE_MAX = 1000
CONDITION_MAX = 1000
#: 条件のリストの項目数の上限 (同上)。
CONDITIONS_MAX_ITEMS = 20

#: 読む tool に出す項目 (設計 v2 B-5 改)。出どころと主体は構造上外す。
PUBLIC_FIELDS = (
    "precedent_id",
    "version",
    "kind",
    "narrows",
    "principle",
    "applies_when",
    "does_not_apply_when",
)

#: ``version`` と ``content_hash`` を決める本文の 5 項目。
CONTENT_FIELDS = ("kind", "narrows", "principle", "applies_when", "does_not_apply_when")

# 検査の error code。
ERR_KIND = "kind_invalid"
ERR_NARROWS = "narrows_invalid"
ERR_PRINCIPLE = "principle_invalid"
ERR_APPLIES_WHEN = "applies_when_invalid"
ERR_DOES_NOT_APPLY_WHEN = "does_not_apply_when_invalid"
ERR_PROJECTS = "projects_invalid"
# 追記の error code。
ERR_NOT_FOUND = "precedent_not_found"
ERR_REV_CONFLICT = "rev_conflict"
ERR_TRANSITION = "transition_not_allowed"
ERR_LIMIT = "active_limit_reached"
ERR_STATUS = "status_invalid"

_PROJECT_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]*$")


# ---------------------------------------------------------------------------
# 正規化・検査・hash
# ---------------------------------------------------------------------------


def norm(text: str) -> str:
    """NFC にして前後の空白を除く (設計 v1 B-5 の hash の正規化と同じ)。"""
    return unicodedata.normalize("NFC", text).strip()


def _norm_list(values: Any) -> list[str] | None:
    if not isinstance(values, list):
        return None
    out: list[str] = []
    for v in values:
        if not isinstance(v, str):
            return None
        out.append(norm(v))
    return out


@dataclass(frozen=True)
class Content:
    """判例の本文と範囲。検査を通った値だけを持つ。"""

    kind: str
    narrows: str
    principle: str
    applies_when: list[str]
    does_not_apply_when: list[str]
    projects: list[str]

    def content_hash(self) -> str:
        return content_hash(self.as_dict())

    def as_dict(self) -> dict[str, Any]:
        return {
            "kind": self.kind,
            "narrows": self.narrows,
            "principle": self.principle,
            "applies_when": list(self.applies_when),
            "does_not_apply_when": list(self.does_not_apply_when),
            "projects": list(self.projects),
        }


def validate_content(
    *,
    kind: Any,
    narrows: Any,
    principle: Any,
    applies_when: Any,
    does_not_apply_when: Any,
    projects: Any,
) -> tuple[Content | None, str | None]:
    """保存の前の検査 (設計 v1 B-2)。``(Content, None)`` か ``(None, error)``。

    - ``kind`` は 3 つの値のどれか。``narrows`` は kind ごとの表の値だけ。
    - ``principle`` は空でない。
    - ``applies_when`` / ``does_not_apply_when`` は、空でない項目が 1 つ以上
      あり、空の項目を含まない。
    - ``projects`` は具体的な名前が 1 つ以上。``*`` は受けない。既定値は無い。

    Pinned by ``tests/unit/test_discretion_precedents.py::test_validate_content_refusals``.
    """
    if not isinstance(kind, str) or kind not in KIND_VALUES:
        return None, ERR_KIND
    if not isinstance(narrows, str) or narrows not in NARROWS_BY_KIND[kind]:
        return None, ERR_NARROWS
    if not isinstance(principle, str):
        return None, ERR_PRINCIPLE
    principle_n = norm(principle)
    if not principle_n or len(principle_n) > PRINCIPLE_MAX:
        return None, ERR_PRINCIPLE
    lists: dict[str, list[str]] = {}
    for name, value, err in (
        ("applies_when", applies_when, ERR_APPLIES_WHEN),
        ("does_not_apply_when", does_not_apply_when, ERR_DOES_NOT_APPLY_WHEN),
    ):
        items = _norm_list(value)
        if (
            not items
            or len(items) > CONDITIONS_MAX_ITEMS
            or any(not i or len(i) > CONDITION_MAX for i in items)
        ):
            return None, err
        lists[name] = items
    proj = _norm_list(projects)
    if not proj or any(not p or not _PROJECT_RE.fullmatch(p) for p in proj):
        return None, ERR_PROJECTS
    return (
        Content(
            kind=kind,
            narrows=narrows,
            principle=principle_n,
            applies_when=lists["applies_when"],
            does_not_apply_when=lists["does_not_apply_when"],
            projects=list(dict.fromkeys(proj)),
        ),
        None,
    )


def _canonical(obj: Any) -> str:
    return json.dumps(obj, ensure_ascii=False, sort_keys=True, separators=(",", ":"))


def content_hash(row: dict[str, Any]) -> str:
    """本文の 5 項目の sha256 (hex)。projects と状態は入れない (設計 v2 B-1/B-2 改)。"""
    body = {name: row[name] for name in CONTENT_FIELDS}
    return hashlib.sha256(_canonical(body).encode("utf-8")).hexdigest()


def public_view(row: dict[str, Any]) -> dict[str, Any]:
    """読む tool に出す形 (設計 v2 B-5 改)。出どころ・根拠・主体は含めない。"""
    return {name: row[name] for name in PUBLIC_FIELDS}


def _hash_entry(row: dict[str, Any]) -> dict[str, Any]:
    out: dict[str, Any] = {}
    for name in PUBLIC_FIELDS:
        value = row[name]
        if isinstance(value, str):
            value = norm(value)
        elif isinstance(value, list):
            value = [norm(v) for v in value]  # 順序は保存した順のまま (内容のうち)
        out[name] = value
    return out


def precedents_hash(project: str, rows: list[dict[str, Any]]) -> str:
    """有効な判例の集合の hash (設計 v1 B-5、v2 B-5 改)。

    ``rows`` はその project の active な判例の current 行。各行から
    :data:`PUBLIC_FIELDS` の 7 項目を取り (projects は入れない)、文字列を NFC +
    前後の空白除去で正規化し、``precedent_id`` 昇順に並べる。
    ``{"project": P, "precedents": [...]}`` を ``sort_keys`` / 区切り最小の JSON
    にして UTF-8 の sha256 を取り ``pv1:<hex>`` とする。0 件でも決まる。

    Pinned by ``tests/unit/test_discretion_precedents.py::test_precedents_hash_shape_and_stability``.
    """
    entries = sorted((_hash_entry(r) for r in rows), key=lambda e: e["precedent_id"])
    payload = {"project": norm(project), "precedents": entries}
    return "pv1:" + hashlib.sha256(_canonical(payload).encode("utf-8")).hexdigest()


# ---------------------------------------------------------------------------
# store
# ---------------------------------------------------------------------------

_COLUMNS = (
    "id",
    "precedent_id",
    "rev",
    "version",
    "kind",
    "status",
    "narrows",
    "principle",
    "applies_when_json",
    "does_not_apply_when_json",
    "projects_json",
    "content_hash",
    "source_label_id",
    "source_project",
    "source_thread_id",
    "source_msg_id",
    "basis_project",
    "basis_thread_id",
    "basis_msg_id",
    "basis_quote",
    "basis_declared",
    "drafted_by",
    "drafted_via",
    "edited_by",
    "approved_by",
    "approved_via",
    "approved_at",
    "actor_via",
    "actor_sub",
    "actor_email",
    "actor_client_id",
    "recorded_at",
)
_INSERT_COLUMNS = _COLUMNS[1:]
_SELECT = ", ".join(_COLUMNS)

#: 版をまたいで前の行から引き継ぐ列 (書いた本人の情報は引き継がない)。
#: 根拠 (basis_*) も引き継ぐ。承認・撤回の行が根拠を渡さなくても、今の行から
#: 確かめ済みの根拠が消えない
#: (``tests/unit/test_discretion_precedents.py::test_basis_survives_approval_and_withdrawal``)。
#: 新しい根拠を渡した版 (候補の修正) では、渡した値が上書きする。
_CARRY = (
    "source_label_id",
    "source_project",
    "source_thread_id",
    "source_msg_id",
    "basis_project",
    "basis_thread_id",
    "basis_msg_id",
    "basis_quote",
    "basis_declared",
    "drafted_by",
    "drafted_via",
    "approved_by",
    "approved_via",
    "approved_at",
)

_CURRENT_SQL = (
    "SELECT p.id FROM discretion_precedents p "
    "JOIN (SELECT precedent_id, MAX(rev) AS rev FROM discretion_precedents "
    "GROUP BY precedent_id) m ON p.precedent_id = m.precedent_id AND p.rev = m.rev"
)


def _now_iso() -> str:
    return datetime.now(timezone.utc).isoformat().replace("+00:00", "Z")


def _row_to_dict(row: aiosqlite.Row) -> dict[str, Any]:
    out = {name: row[name] for name in _COLUMNS}
    out["applies_when"] = json.loads(out.pop("applies_when_json") or "[]")
    out["does_not_apply_when"] = json.loads(out.pop("does_not_apply_when_json") or "[]")
    out["projects"] = json.loads(out.pop("projects_json") or "[]")
    out["basis_declared"] = bool(out["basis_declared"]) if out["basis_declared"] is not None else None
    return out


class PrecedentError(Exception):
    """追記の拒否。``code`` は ERR_* のどれか。``current`` は 409 で出し直す最新の行。"""

    def __init__(self, code: str, current: dict[str, Any] | None = None) -> None:
        super().__init__(code)
        self.code = code
        self.current = current


class DiscretionPrecedentStore:
    """``discretion_precedents`` の追記専用 store。呼び出しごとに connection を開閉する。

    ``escalation_labels`` / ``remediation_ledger`` と同じ SQLite file を共有する。
    """

    def __init__(self, db_path: str) -> None:
        self.db_path = db_path
        Path(self.db_path).parent.mkdir(parents=True, exist_ok=True)

    async def _create_tables(self, conn: aiosqlite.Connection) -> None:
        await conn.execute("""
            CREATE TABLE IF NOT EXISTS discretion_precedents (
                id                       INTEGER PRIMARY KEY AUTOINCREMENT,
                precedent_id             TEXT NOT NULL,
                rev                      INTEGER NOT NULL,
                version                  INTEGER NOT NULL,
                kind                     TEXT NOT NULL,
                status                   TEXT NOT NULL,
                narrows                  TEXT NOT NULL,
                principle                TEXT NOT NULL,
                applies_when_json        TEXT NOT NULL,
                does_not_apply_when_json TEXT NOT NULL,
                projects_json            TEXT NOT NULL,
                content_hash             TEXT NOT NULL,
                source_label_id          INTEGER,
                source_project           TEXT,
                source_thread_id         TEXT,
                source_msg_id            TEXT,
                basis_project            TEXT,
                basis_thread_id          TEXT,
                basis_msg_id             TEXT,
                basis_quote              TEXT,
                basis_declared           INTEGER,
                drafted_by               TEXT,
                drafted_via              TEXT,
                edited_by                TEXT,
                approved_by              TEXT,
                approved_via             TEXT,
                approved_at              TEXT,
                actor_via                TEXT,
                actor_sub                TEXT,
                actor_email              TEXT,
                actor_client_id          TEXT,
                recorded_at              TEXT NOT NULL,
                UNIQUE (precedent_id, rev)
            )
        """)
        await conn.commit()

    async def _current(
        self, conn: aiosqlite.Connection, precedent_id: str
    ) -> dict[str, Any] | None:
        cursor = await conn.execute(
            f"SELECT {_SELECT} FROM discretion_precedents WHERE precedent_id = ? "
            "ORDER BY rev DESC LIMIT 1",
            (precedent_id,),
        )
        row = await cursor.fetchone()
        return _row_to_dict(row) if row is not None else None

    async def _count_active(self, conn: aiosqlite.Connection) -> int:
        cursor = await conn.execute(
            f"SELECT COUNT(*) FROM discretion_precedents WHERE id IN ({_CURRENT_SQL}) "
            "AND status = ?",
            (STATUS_ACTIVE,),
        )
        return int((await cursor.fetchone())[0])

    async def _next_id(self, conn: aiosqlite.Connection) -> str:
        cursor = await conn.execute("SELECT COUNT(DISTINCT precedent_id) FROM discretion_precedents")
        n = int((await cursor.fetchone())[0]) + 1
        while True:
            candidate = f"PRC-{n:04d}"
            cursor = await conn.execute(
                "SELECT 1 FROM discretion_precedents WHERE precedent_id = ? LIMIT 1", (candidate,)
            )
            if await cursor.fetchone() is None:
                return candidate
            n += 1

    async def append(
        self,
        *,
        precedent_id: str | None,
        expected_rev: int | None,
        status: str,
        content: Content | None,
        fields: dict[str, Any],
        max_active: int,
        allowed_from: frozenset[str] | None = None,
    ) -> dict[str, Any]:
        """1 行を追記し、保存した行を返す。拒否は :class:`PrecedentError`。

        - ``precedent_id`` が ``None`` なら新しい判例。``status`` は candidate
          だけ、``content`` は必須。
        - そうでなければ ``BEGIN IMMEDIATE`` の中で、current の rev と
          ``expected_rev`` を比べ (違えば ``rev_conflict``)、``allowed_from``
          (呼び出し側の制限、例: propose は candidate だけ) と
          :data:`TRANSITIONS` を確かめ、active の件数が増える遷移だけ
          ``max_active`` と比べてから追記する。
        - ``content`` が ``None`` なら本文と projects は current のまま。
        - ``version`` は ``content_hash`` が変わったときだけ 1 増やす。
        - ``rev`` / ``recorded_at`` はここで決める。

        Pinned by ``tests/unit/test_discretion_precedents.py::test_transitions``,
        ``::test_stale_expected_rev_conflicts`` and
        ``::test_limit_applies_only_to_increasing_transitions``.
        """
        if status not in STATUS_VALUES:
            raise PrecedentError(ERR_STATUS)
        async with aiosqlite.connect(self.db_path) as conn:
            conn.row_factory = aiosqlite.Row
            await self._create_tables(conn)
            await conn.execute("BEGIN IMMEDIATE")
            try:
                if precedent_id is None:
                    if status != STATUS_CANDIDATE or content is None:
                        raise PrecedentError(ERR_TRANSITION)
                    current = None
                    pid = await self._next_id(conn)
                    rev, version = 1, 1
                else:
                    current = await self._current(conn, precedent_id)
                    if current is None:
                        raise PrecedentError(ERR_NOT_FOUND)
                    if expected_rev is None or int(expected_rev) != current["rev"]:
                        raise PrecedentError(ERR_REV_CONFLICT, current)
                    if allowed_from is not None and current["status"] not in allowed_from:
                        raise PrecedentError(ERR_TRANSITION, current)
                    if status not in TRANSITIONS[current["status"]]:
                        raise PrecedentError(ERR_TRANSITION, current)
                    if (
                        status == STATUS_ACTIVE
                        and current["status"] != STATUS_ACTIVE
                        and await self._count_active(conn) >= max_active
                    ):
                        raise PrecedentError(ERR_LIMIT, current)
                    pid = precedent_id
                    rev = current["rev"] + 1
                    version = current["version"]
                body = content.as_dict() if content is not None else {
                    name: current[name] for name in (*CONTENT_FIELDS, "projects")  # type: ignore[index]
                }
                chash = content_hash(body)
                if current is not None and chash != current["content_hash"]:
                    version += 1
                values: dict[str, Any] = {name: None for name in _INSERT_COLUMNS}
                if current is not None:
                    for name in _CARRY:
                        values[name] = current[name]
                values.update(fields)
                values.update(
                    {
                        "precedent_id": pid,
                        "rev": rev,
                        "version": version,
                        "status": status,
                        "kind": body["kind"],
                        "narrows": body["narrows"],
                        "principle": body["principle"],
                        "applies_when_json": _canonical(list(body["applies_when"])),
                        "does_not_apply_when_json": _canonical(list(body["does_not_apply_when"])),
                        "projects_json": _canonical(list(body["projects"])),
                        "content_hash": chash,
                        "recorded_at": _now_iso(),
                    }
                )
                if values.get("basis_declared") is not None:
                    values["basis_declared"] = 1 if values["basis_declared"] else 0
                cursor = await conn.execute(
                    f"INSERT INTO discretion_precedents ({', '.join(_INSERT_COLUMNS)}) "
                    f"VALUES ({', '.join('?' for _ in _INSERT_COLUMNS)})",
                    tuple(values[name] for name in _INSERT_COLUMNS),
                )
                new_id = cursor.lastrowid
                await conn.commit()
            except BaseException:
                await conn.rollback()
                raise
            cursor = await conn.execute(
                f"SELECT {_SELECT} FROM discretion_precedents WHERE id = ?", (new_id,)
            )
            stored = _row_to_dict(await cursor.fetchone())
        logger.info(
            "discretion precedent row stored",
            precedent_id=stored["precedent_id"],
            rev=stored["rev"],
            version=stored["version"],
            status=stored["status"],
        )
        return stored

    async def current(self, precedent_id: str) -> dict[str, Any] | None:
        async with aiosqlite.connect(self.db_path) as conn:
            conn.row_factory = aiosqlite.Row
            await self._create_tables(conn)
            return await self._current(conn, precedent_id)

    async def list_rows(self, *, history: bool = False) -> list[dict[str, Any]]:
        """``history=False`` は ``precedent_id`` ごとの current 行だけ。"""
        sql = f"SELECT {_SELECT} FROM discretion_precedents"
        if not history:
            sql += f" WHERE id IN ({_CURRENT_SQL})"
        sql += " ORDER BY precedent_id ASC, rev ASC"
        async with aiosqlite.connect(self.db_path) as conn:
            conn.row_factory = aiosqlite.Row
            await self._create_tables(conn)
            cursor = await conn.execute(sql)
            rows = await cursor.fetchall()
        return [_row_to_dict(r) for r in rows]

    async def count_current(self, status: str) -> int:
        """current 行が ``status`` の判例の数。行を読み出さず ``COUNT(*)`` 1 本で数える。

        旧い rev の行は数えない (current だけ):
        ``tests/unit/test_nav_precedents.py::test_the_precedents_badge_counts_current_candidates_only``。
        """
        async with aiosqlite.connect(self.db_path) as conn:
            await self._create_tables(conn)
            cursor = await conn.execute(
                f"SELECT COUNT(*) FROM discretion_precedents WHERE id IN ({_CURRENT_SQL}) "
                "AND status = ?",
                (status,),
            )
            return int((await cursor.fetchone())[0])

    async def active_for_project(self, project: str) -> list[dict[str, Any]]:
        """current が active で、``projects`` に ``project`` を含む行 (precedent_id 昇順)。"""
        project = norm(project)
        return [
            r
            for r in await self.list_rows()
            if r["status"] == STATUS_ACTIVE and project in r["projects"]
        ]


__all__ = [
    "CONTENT_FIELDS",
    "Content",
    "DEFAULT_MAX_ACTIVE",
    "DiscretionPrecedentStore",
    "INVARIANT",
    "KIND_VALUES",
    "NARROWS_BY_KIND",
    "PRECEDENTS_HASH_RE",
    "PUBLIC_FIELDS",
    "PrecedentError",
    "STATUS_VALUES",
    "TRANSITIONS",
    "content_hash",
    "precedents_hash",
    "public_view",
    "validate_content",
]
