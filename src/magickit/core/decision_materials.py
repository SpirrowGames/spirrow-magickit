"""判断ページの材料 (question / options / gain / loss / …) の SQLite storage.

spec: ``spec/slices/S5-decision-materials.md``.

**このモジュールに置くべき理由 (触る前に読む 2 行)**

- **`state_manager.py` に足さない**。判断材料は独立の subsystem で、既存の
  task / workspace / project 系の schema には属さない ∴ 別 module に分離
  して、`state_manager` の table 群を汚さない。同じ SQLite file を共有
  する (別 DB を作らない — deploy / backup の対象を増やさない)。
- **書き込みは `INSERT OR REPLACE` の単文**で、並行制御コードを持たない
  (Heisenberg F-A: `state_manager.py` L109/L551 と同方式)。**新規の
  concurrency 実装を書かない** — その必要性が実測で示されるまで先回りしない。

**契約** (spec §1):

- `put_material` は mindwire → magickit の push で呼ばれる。同一
  ``(project, thread_id)`` への並行 PUT は SQLite の
  ``UNIQUE(project, thread_id)`` に対して最終値で決着する。
- ``composer_status`` の検査は **HTTP 層で先に行い**、`"ok"` でない場合は
  400 で弾く (spec §1.3)。ここに到達する時点で `composer_status == "ok"`
  である ∴ ここでは保存しない (格納しない field を作らない、YAGNI)。
"""

from __future__ import annotations

import asyncio
import json
import sqlite3
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, NamedTuple

import aiosqlite

from magickit.utils.logging import get_logger

logger = get_logger(__name__)


#: Columns added after the table first shipped, in the order they were
#: added. Names are literals here (never caller input), which is what makes
#: the f-string ``ALTER TABLE`` below safe.
_LATE_COLUMNS = (
    ("stop_reason", "TEXT"),
    ("parked_lane", "TEXT"),
    ("operator_task", "TEXT"),
    ("protocol_violation", "INTEGER"),
    ("jev_json", "TEXT"),
    # Tier-C ルールファイルの snapshot hash (T-decision-page-escalation-
    # feedback-label msg-1407 §2 単位 A)。mindwire (単位 B) が送るまで NULL。
    # 受け取って保存するだけで、magickit は値を解釈しない。
    ("rules_hash", "TEXT"),
    # Conductor が起動できない identity の判定 (``{正規化キー: embodiment}``)。
    # mindwire の ``_spawn_blocked()`` の結果をそのまま受けて保存するだけで、
    # magickit は判定しない (T-decision-page-warns-unspawnable-next-participant
    # msg-2076 D1 v0.3)。届かなければ NULL = 「確認できなかった」。
    ("spawn_blocked_json", "TEXT"),
    # 六ヶ条の版のコミット (T-tierc-rules-served-by-magickit rev.2 §3)。
    # mindwire が rev-parse した 40 桁をそのまま受ける。NULL = 送られなかった。
    ("rules_commit", "TEXT"),
    # ``rules_commit`` の blob の sha256 と ``rules_hash`` の照合結果
    # (``match`` / ``mismatch`` / ``unverifiable``)。NULL = 照合していない
    # (``rules_commit`` が無い PUT)。PUT のたびに上書きし、前の値を持ち越さない
    # (msg-2476 Obj-1-3)。
    ("rules_verified", "TEXT"),
)


class RuleCatalogConflict(Exception):
    """同じ ``rules_hash`` に、保存済みと違う条文一覧が届いた。

    T-decision-label-form-missing-article-6 (msg-2062 Obj-1-3)。送信側の
    hash と一覧の対応付けが壊れているので、判断材料の書き込みごと取り消す
    (同じトランザクションで rollback する)。HTTP 層が 409 にする。
    """

    def __init__(self, rules_hash: str) -> None:
        super().__init__(f"rules_hash {rules_hash!r} already maps to a different rule list")
        self.rules_hash = rules_hash


def canonical_rules_json(rules: list[dict[str, str]]) -> str:
    """条文一覧の正規化した JSON (比較と保存の両方に使う 1 か所)。

    要素は ``{"id", "text"}`` の 2 キーだけ、送られてきた順のまま。
    """
    return json.dumps(
        [{"id": r["id"], "text": r["text"]} for r in rules],
        ensure_ascii=False,
        separators=(",", ":"),
        sort_keys=True,
    )


#: 欄の種類 (:func:`derive_rule_choices` の ``kind``)。
RULES_CATALOG = "catalog"
RULES_LEGACY = "legacy"

#: 条文一覧が無いときの互換の欄 (``rule_1``〜``rule_5``)。増やさない・変えない
#: (T-decision-label-form-missing-article-6 rev.3 §A-4)。判断ページ
#: (:mod:`magickit.web.escalation_labels`) と読み取りツール
#: (:mod:`magickit.core.decision_material_read`) が同じ値を使うよう、ここに置く。
LEGACY_RULE_TAGS: tuple[tuple[str, str], ...] = (
    ("rule_1", "第 1 条"),
    ("rule_2", "第 2 条"),
    ("rule_3", "第 3 条"),
    ("rule_4", "第 4 条"),
    ("rule_5", "第 5 条"),
)


class RuleChoices(NamedTuple):
    """:func:`derive_rule_choices` の結果。"""

    kind: str
    rules: list[dict[str, str]] | None
    ids: tuple[str, ...]


def derive_rule_choices(rules: list[dict[str, str]] | None) -> RuleChoices:
    """条文一覧 (または ``None``) → 当たる条の欄。I/O をしない純粋関数。

    T-decision-material-readonly-tool §3: ``_rule_catalog_for`` の store の
    引き当てと切り離した導出の半分。判断ページ (``_rule_catalog_for``) と
    読み取りツールの両方がこれを呼ぶ。

    - 一覧がある (空でない) → ``catalog``、id は一覧の順。
    - ``None`` / 空 → ``legacy``、id は :data:`LEGACY_RULE_TAGS`。

    Pinned by ``tests/unit/test_decision_material_read.py::test_derive_rule_choices``.
    """
    if not rules:
        return RuleChoices(RULES_LEGACY, None, tuple(v for v, _ in LEGACY_RULE_TAGS))
    return RuleChoices(RULES_CATALOG, rules, tuple(str(r["id"]) for r in rules))


def _bool_or_none(value: Any) -> bool | None:
    """SQLite INTEGER 0/1/NULL → ``False`` / ``True`` / ``None``."""
    return None if value is None else bool(value)


#: ``decision_material_heads`` で head ごとに追う値。この並びで比較・書き込みする。
HEAD_TRACKED_COLUMNS = (
    "stop_reason",
    "parked_lane",
    "protocol_violation",
    "jev_p",
    "jev_rule",
    "jev_model_version",
    "rules_hash",
)


def _head_values(
    *,
    stop_reason: str | None,
    parked_lane: str | None,
    protocol_violation: bool | None,
    jev: dict[str, Any] | None,
    rules_hash: str | None,
) -> dict[str, Any]:
    """PUT の値 → heads 行の値。Jev は ``should_ask_human`` / ``rule`` /
    ``model_version`` を型が合うときだけ取る (ラベルのスナップショットと同じ読み方)。
    """
    jev_p = jev_rule = jev_model_version = None
    if isinstance(jev, dict):
        p = jev.get("should_ask_human")
        if isinstance(p, (int, float)) and not isinstance(p, bool):
            jev_p = float(p)
        if isinstance(jev.get("rule"), str):
            jev_rule = jev["rule"]
        if isinstance(jev.get("model_version"), str):
            jev_model_version = jev["model_version"]
    return {
        "stop_reason": stop_reason,
        "parked_lane": parked_lane,
        "protocol_violation": None if protocol_violation is None else int(protocol_violation),
        "jev_p": jev_p,
        "jev_rule": jev_rule,
        "jev_model_version": jev_model_version,
        "rules_hash": rules_hash,
    }


def sqlite_read_uri(db_path: str) -> str:
    """``file:`` URI that opens an existing DB and never creates one (``mode=rw``).

    Shared by the stores' read connections (T-decision-material-readonly-tool
    §4: "a read path never creates a missing DB file").
    """
    return Path(db_path).resolve().as_uri() + "?mode=rw"


#: Tables and columns the read paths select (``get_material`` /
#: ``get_rule_catalog``). :meth:`DecisionMaterialStore.schema_missing` checks
#: them; a missing one is ``schema_unsupported`` for the read tool.
_READ_SCHEMA: dict[str, frozenset[str]] = {
    "decision_materials": frozenset({
        "project", "thread_id", "head_msg_id", "signature", "stop_reason",
        "parked_lane", "operator_task", "protocol_violation", "jev_json",
        "rules_hash", "spawn_blocked_json", "question", "options_json",
        "recommendation", "recommendation_reason", "unknowns_json",
        "stored_at", "rules_commit", "rules_verified",
    }),
    "tierc_rule_catalogs": frozenset({"rules_hash", "rules_json", "first_seen_at"}),
}


class DecisionMaterialStore:
    """判断材料の SQLite storage (UPSERT).

    使用形は 1 request = 1 インスタンス (connection は open/close をここで
    行う。既存の ``StateManager`` のように長命 connection を保つ pattern
    と混ぜない — 判断ページの request 頻度は低く、connection pool を持たない
    aiosqlite の default の方が制御可能性が高い)。
    """

    def __init__(self, db_path: str) -> None:
        """Initialize the store. Touches nothing on disk.

        T-decision-material-readonly-tool §4: the ``mkdir`` that used to run
        here moved into :meth:`ensure_schema`, which startup calls once
        (``main.py`` lifespan / ``mcp_server.create_mcp_server``).

        Args:
            db_path: Path to the SQLite database file. Shared with StateManager.
        """
        self.db_path = db_path
        self._schema_ready = False

    @asynccontextmanager
    async def _connect(self, *, create: bool = False) -> AsyncIterator[aiosqlite.Connection]:
        """Every connection this store opens goes through here.

        ``create=False`` (every read) opens the file with ``mode=rw``: a
        missing DB file is an error, never created
        (``tests/unit/test_decision_material_read.py::test_missing_db_file_is_read_failed_and_not_created``).
        ``create=True`` is for the write path only. Tests wrap this method to
        install a ``set_authorizer`` hook on every connection.
        """
        if create:
            conn_cm = aiosqlite.connect(self.db_path)
        else:
            conn_cm = aiosqlite.connect(sqlite_read_uri(self.db_path), uri=True)
        async with conn_cm as conn:
            yield conn

    def ensure_schema(self) -> None:
        """Create the directory, the DB file and the current schema.

        The only place this store runs DDL. Called once at startup
        (T-decision-material-readonly-tool §4); the write path
        (:meth:`put_material`) also makes sure it has run once per instance.
        Idempotent: a second run changes nothing
        (``tests/unit/test_decision_material_read.py::test_ensure_schema_brings_old_db_current_and_is_idempotent``).
        Synchronous (stdlib ``sqlite3``) so the MCP process, which has no
        async startup hook, can call it while building the server.
        """
        Path(self.db_path).parent.mkdir(parents=True, exist_ok=True)
        conn = sqlite3.connect(self.db_path)
        try:
            self._create_tables(conn)
        finally:
            conn.close()
        self._schema_ready = True

    async def _ensure_schema_for_write(self) -> None:
        if not self._schema_ready:
            await asyncio.to_thread(self.ensure_schema)

    async def schema_missing(self) -> bool:
        """Whether a table or column the read paths select is missing.

        A ``SELECT <every column> ... LIMIT 0`` per table: SQLite resolves the
        names and reads no row. No PRAGMA, never repairs. Any error other
        than a missing table / column propagates to the caller.
        """
        async with self._connect() as conn:
            for table, columns in _READ_SCHEMA.items():
                try:
                    await conn.execute(
                        f"SELECT {', '.join(sorted(columns))} FROM {table} LIMIT 0"
                    )
                except sqlite3.OperationalError as e:
                    if str(e).startswith(("no such table", "no such column")):
                        return True
                    raise
        return False

    def _create_tables(self, conn: sqlite3.Connection) -> None:
        """Create the decision_materials table if missing.

        Idempotent -- ``CREATE TABLE IF NOT EXISTS`` + a ``UNIQUE`` constraint
        that is either satisfied at creation or already present.

        **The one column added after the fact is ``stop_reason``**, and it
        is added here rather than by a migration tool because this app has
        no alembic (that is conclair). An earlier revision of this docstring
        said a future schema change "lives with alembic like the rest of the
        app"; there is no alembic in this app, so that sentence promised a
        ladder that does not exist. The honest shape for a nullable column
        on a table whose writer is a single UPSERT is the guarded
        ``ADD COLUMN`` below: it runs once, costs nothing after that, and
        every row written before it reads back as ``None`` -- which is
        exactly what "we did not record a reason for this one" means.

        The same guarded ``ADD COLUMN`` later carried the three parked-lane
        columns (``parked_lane`` / ``operator_task`` / ``protocol_violation``,
        spec §1.1 / §2.1). They follow the ``stop_reason`` precedent exactly
        and for the same reason: rows written before them read back as
        ``None``, and the board treats ``None`` as "判断" -- which is what
        every card showed before the classification was sent at all.
        """
        conn.execute("""
            CREATE TABLE IF NOT EXISTS decision_materials (
                project        TEXT NOT NULL,
                thread_id      TEXT NOT NULL,
                head_msg_id    TEXT NOT NULL,
                signature      TEXT,
                stop_reason    TEXT,
                parked_lane    TEXT,
                operator_task  TEXT,
                protocol_violation INTEGER,
                jev_json       TEXT,
                rules_hash     TEXT,
                spawn_blocked_json TEXT,
                question       TEXT,
                options_json   TEXT,
                recommendation TEXT,
                recommendation_reason TEXT,
                unknowns_json  TEXT,
                stored_at      TEXT NOT NULL,
                UNIQUE(project, thread_id)
            )
        """)
        # Pre-existing databases (57 rows on production when this shipped)
        # were created without stop_reason. PRAGMA rather than catching the
        # duplicate-column error: a swallowed OperationalError here would
        # also swallow a genuinely broken table.
        cursor = conn.execute("PRAGMA table_info(decision_materials)")
        columns = {row[1] for row in cursor.fetchall()}
        for name, sql_type in _LATE_COLUMNS:
            if name not in columns:
                conn.execute(
                    f"ALTER TABLE decision_materials ADD COLUMN {name} {sql_type}"
                )
        # Tier-C の条文一覧 (T-decision-label-form-missing-article-6 rev.3)。
        # rules_hash ごとに 1 行、書き換えない。旧版の一覧も残す: 判断材料の
        # hash に一致する一覧だけを表示に使うので、最新 1 件では過去の材料
        # の条文を再現できない (msg-2061 (c))。
        conn.execute("""
            CREATE TABLE IF NOT EXISTS tierc_rule_catalogs (
                rules_hash    TEXT PRIMARY KEY,
                rules_json    TEXT NOT NULL,
                first_seen_at TEXT NOT NULL
            )
        """)
        # 材料の head ごとの停止情報と Jev のスナップショット
        # (T-fallback-cards-get-label-form-and-route 設計 v3 §1)。
        # ``decision_materials`` は UPSERT で過去の head を失うので、過去の
        # fallback カードに後からラベルを付けるときの根拠と、経路の集計の
        # 根拠をここに残す。行は head ごとに 1 つ。同じ head への再 PUT は
        # 値を最新で上書きし、値が変わったら ``revision`` を +1 して
        # ``changed=1`` にする (Obj-1-3: 初回の欠けた値で確定させない)。
        conn.execute("""
            CREATE TABLE IF NOT EXISTS decision_material_heads (
                project            TEXT NOT NULL,
                thread_id          TEXT NOT NULL,
                head_msg_id        TEXT NOT NULL,
                stop_reason        TEXT,
                parked_lane        TEXT,
                protocol_violation INTEGER,
                jev_p              REAL,
                jev_rule           TEXT,
                jev_model_version  TEXT,
                rules_hash         TEXT,
                first_seen_at      TEXT NOT NULL,
                last_put_at        TEXT NOT NULL,
                revision           INTEGER NOT NULL DEFAULT 1,
                changed            INTEGER NOT NULL DEFAULT 0,
                PRIMARY KEY (project, thread_id, head_msg_id)
            )
        """)
        # No index on (project, thread_id) beyond UNIQUE -- SQLite creates an
        # implicit index for UNIQUE, and that is the only lookup pattern.
        conn.commit()

    async def put_material(
        self,
        *,
        project: str,
        thread_id: str,
        head_msg_id: str,
        signature: str | None,
        question: str | None,
        stop_reason: str | None = None,
        parked_lane: str | None = None,
        operator_task: str | None = None,
        protocol_violation: bool | None = None,
        jev: dict[str, Any] | None = None,
        rules_hash: str | None = None,
        rules: list[dict[str, str]] | None = None,
        spawn_blocked: dict[str, str] | None = None,
        rules_commit: str | None = None,
        rules_verified: str | None = None,
        options: list[dict[str, Any]] | None,
        recommendation: str | None,
        recommendation_reason: str | None,
        unknowns: list[str] | None,
    ) -> dict[str, Any]:
        """UPSERT one material row for ``(project, thread_id)``.

        spec §1.1 / §2.2. Returns ``{"stored": True, "replaced": bool}``,
        where ``replaced`` reflects whether a prior row existed for the
        same ``(project, thread_id)`` key.

        **Idempotency is structural**: ``INSERT OR REPLACE`` on a
        ``UNIQUE`` constraint. No lock, no read-check-write. This is the
        same shape ``state_manager.save_task`` uses (L109) -- one place to
        remember the concurrency story, not two.

        ``rules`` (条文一覧、HTTP 層で検証済み) が来たら、``rules_hash`` を
        キーに ``tierc_rule_catalogs`` へ書く。同じ hash の行がもうあれば
        内容を比べ、違えば :class:`RuleCatalogConflict` を投げて判断材料も
        書かない (同じトランザクション)。``INSERT OR IGNORE`` を先に打って
        から読み直すので、同じ hash の並行 PUT でも主キー違反にならない。
        Pinned by ``tests/unit/test_tierc_rule_catalog.py::
        test_conflicting_catalog_rolls_back_material``.
        """
        if rules is not None and not rules_hash:
            raise ValueError("rules requires rules_hash")
        stored_at = datetime.now(timezone.utc).isoformat().replace("+00:00", "Z")
        options_json = json.dumps(options) if options is not None else None
        unknowns_json = json.dumps(unknowns) if unknowns is not None else None
        # ``jev`` arrives already normalised by the HTTP layer to exactly
        # {should_ask_human, rule, model_version}. ``None`` = "this head has
        # no Jev" -- and because the write is INSERT OR REPLACE, a PUT
        # without jev clears a previous head's p rather than leaving it to be
        # shown against a head it was not computed for.
        jev_json = json.dumps(jev) if jev is not None else None
        # Same INSERT OR REPLACE story as jev: a PUT without spawn_blocked
        # clears the previous head's verdict instead of carrying it over
        # (pinned by tests/unit/test_decision_unspawnable_next.py::test_a_later_put_without_spawn_blocked_clears_it).
        spawn_blocked_json = (
            json.dumps(spawn_blocked) if spawn_blocked is not None else None
        )

        await self._ensure_schema_for_write()
        async with self._connect(create=True) as conn:
            # Was there a prior row? Used to report `replaced` truthfully.
            cursor = await conn.execute(
                "SELECT 1 FROM decision_materials WHERE project = ? AND thread_id = ?",
                (project, thread_id),
            )
            prior = await cursor.fetchone()
            replaced = prior is not None

            if rules is not None:
                rules_json = canonical_rules_json(rules)
                await conn.execute(
                    "INSERT OR IGNORE INTO tierc_rule_catalogs "
                    "(rules_hash, rules_json, first_seen_at) VALUES (?, ?, ?)",
                    (rules_hash, rules_json, stored_at),
                )
                cursor = await conn.execute(
                    "SELECT rules_json FROM tierc_rule_catalogs WHERE rules_hash = ?",
                    (rules_hash,),
                )
                existing = await cursor.fetchone()
                if existing is None or existing[0] != rules_json:
                    await conn.rollback()
                    raise RuleCatalogConflict(str(rules_hash))

            await self._record_head(
                conn,
                project=project,
                thread_id=thread_id,
                head_msg_id=head_msg_id,
                values=_head_values(
                    stop_reason=stop_reason,
                    parked_lane=parked_lane,
                    protocol_violation=protocol_violation,
                    jev=jev,
                    rules_hash=rules_hash,
                ),
                now=stored_at,
            )

            await conn.execute(
                """
                INSERT OR REPLACE INTO decision_materials (
                    project, thread_id, head_msg_id, signature, stop_reason,
                    parked_lane, operator_task, protocol_violation, jev_json,
                    rules_hash, spawn_blocked_json, question, options_json,
                    recommendation, recommendation_reason, unknowns_json,
                    stored_at, rules_commit, rules_verified
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    project,
                    thread_id,
                    head_msg_id,
                    signature,
                    stop_reason,
                    parked_lane,
                    operator_task,
                    None if protocol_violation is None else int(protocol_violation),
                    jev_json,
                    rules_hash,
                    spawn_blocked_json,
                    question,
                    options_json,
                    recommendation,
                    recommendation_reason,
                    unknowns_json,
                    stored_at,
                    rules_commit,
                    rules_verified,
                ),
            )
            await conn.commit()

        logger.info(
            "decision material stored",
            project=project,
            thread_id=thread_id,
            head_msg_id=head_msg_id,
            replaced=replaced,
        )
        return {"stored": True, "replaced": replaced}

    async def _record_head(
        self,
        conn: aiosqlite.Connection,
        *,
        project: str,
        thread_id: str,
        head_msg_id: str,
        values: dict[str, Any],
        now: str,
    ) -> None:
        """``decision_material_heads`` の 1 行を書く (呼び出し側のトランザクション内)。

        - 行が無い: ``revision=1`` / ``changed=0`` で入れる。
        - 行がある: :data:`HEAD_TRACKED_COLUMNS` を最新の PUT の値で上書きし、
          どれかが変わっていれば ``revision`` を +1、``changed=1``。変わって
          いなければ ``last_put_at`` だけを進める。

        commit しない: ``put_material`` の rollback (``RuleCatalogConflict``)
        と運命を共にする。Pinned by ``tests/unit/test_decision_material_heads.py::
        test_conflict_rollback_leaves_no_head_row`` and ``::
        test_same_head_reput_fills_missing_stop_info``.
        """
        cols = ", ".join(HEAD_TRACKED_COLUMNS)
        cursor = await conn.execute(
            f"SELECT {cols}, revision FROM decision_material_heads "
            "WHERE project = ? AND thread_id = ? AND head_msg_id = ?",
            (project, thread_id, head_msg_id),
        )
        prior = await cursor.fetchone()
        new = tuple(values[c] for c in HEAD_TRACKED_COLUMNS)
        if prior is None:
            await conn.execute(
                f"INSERT INTO decision_material_heads "
                f"(project, thread_id, head_msg_id, {cols}, first_seen_at, "
                f"last_put_at, revision, changed) VALUES "
                f"(?, ?, ?, {', '.join('?' for _ in HEAD_TRACKED_COLUMNS)}, ?, ?, 1, 0)",
                (project, thread_id, head_msg_id, *new, now, now),
            )
            return
        if tuple(prior[: len(HEAD_TRACKED_COLUMNS)]) == new:
            await conn.execute(
                "UPDATE decision_material_heads SET last_put_at = ? "
                "WHERE project = ? AND thread_id = ? AND head_msg_id = ?",
                (now, project, thread_id, head_msg_id),
            )
            return
        sets = ", ".join(f"{c} = ?" for c in HEAD_TRACKED_COLUMNS)
        await conn.execute(
            f"UPDATE decision_material_heads SET {sets}, last_put_at = ?, "
            "revision = revision + 1, changed = 1 "
            "WHERE project = ? AND thread_id = ? AND head_msg_id = ?",
            (*new, now, project, thread_id, head_msg_id),
        )

    async def get_head(
        self, *, project: str, thread_id: str, head_msg_id: str
    ) -> dict[str, Any] | None:
        """``decision_material_heads`` の 1 行。無ければ ``None``。"""
        rows = await self._select_heads(
            "project = ? AND thread_id = ? AND head_msg_id = ?",
            (project, thread_id, head_msg_id),
        )
        return rows[0] if rows else None

    async def list_heads(self, *, project: str, thread_id: str) -> list[dict[str, Any]]:
        """そのスレッドの heads 行すべて (``first_seen_at`` 昇順)。"""
        return await self._select_heads(
            "project = ? AND thread_id = ?", (project, thread_id)
        )

    async def list_all_heads(self, *, project: str | None = None) -> list[dict[str, Any]]:
        """集計用: heads 行すべて (project で絞れる)。"""
        if project:
            return await self._select_heads("project = ?", (project,))
        return await self._select_heads("1 = 1", ())

    async def _select_heads(self, where: str, params: tuple[Any, ...]) -> list[dict[str, Any]]:
        async with self._connect() as conn:
            conn.row_factory = aiosqlite.Row
            cursor = await conn.execute(
                "SELECT project, thread_id, head_msg_id, "
                f"{', '.join(HEAD_TRACKED_COLUMNS)}, first_seen_at, last_put_at, "
                f"revision, changed FROM decision_material_heads WHERE {where} "
                "ORDER BY first_seen_at ASC, head_msg_id ASC",
                params,
            )
            rows = await cursor.fetchall()
        out = []
        for row in rows:
            d = dict(row)
            d["protocol_violation"] = _bool_or_none(d["protocol_violation"])
            d["changed"] = bool(d["changed"])
            out.append(d)
        return out

    async def get_material(
        self, *, project: str, thread_id: str
    ) -> dict[str, Any] | None:
        """Read one material row, or ``None`` when absent.

        The return shape mirrors what ``put_material`` accepted, plus
        ``stored_at``. Absence is signalled with ``None`` -- the HTTP layer
        turns that into a 404 (spec §1.2), and the judgement page renderer
        turns it into **J-absent** (spec §3).
        """
        async with self._connect() as conn:
            conn.row_factory = aiosqlite.Row
            cursor = await conn.execute(
                """
                SELECT project, thread_id, head_msg_id, signature, stop_reason,
                       parked_lane, operator_task, protocol_violation, jev_json,
                       rules_hash, spawn_blocked_json, question, options_json,
                       recommendation, recommendation_reason, unknowns_json,
                       stored_at, rules_commit, rules_verified
                FROM decision_materials
                WHERE project = ? AND thread_id = ?
                """,
                (project, thread_id),
            )
            row = await cursor.fetchone()

        if row is None:
            return None

        return {
            "project": row["project"],
            "thread_id": row["thread_id"],
            "head_msg_id": row["head_msg_id"],
            "signature": row["signature"],
            "stop_reason": row["stop_reason"],
            "parked_lane": row["parked_lane"],
            "operator_task": row["operator_task"],
            "protocol_violation": _bool_or_none(row["protocol_violation"]),
            # NULL (rows written before jev existed, or PUTs without it)
            # must not reach json.loads -- it would raise TypeError.
            "jev": json.loads(row["jev_json"]) if row["jev_json"] else None,
            "rules_hash": row["rules_hash"],
            "rules_commit": row["rules_commit"],
            "rules_verified": row["rules_verified"],
            "spawn_blocked": (
                json.loads(row["spawn_blocked_json"])
                if row["spawn_blocked_json"]
                else None
            ),
            "question": row["question"],
            "options": (
                json.loads(row["options_json"]) if row["options_json"] else None
            ),
            "recommendation": row["recommendation"],
            "recommendation_reason": row["recommendation_reason"],
            "unknowns": (
                json.loads(row["unknowns_json"]) if row["unknowns_json"] else None
            ),
            "stored_at": row["stored_at"],
        }

    async def get_rule_catalog(self, rules_hash: str) -> list[dict[str, str]] | None:
        """``rules_hash`` に一致する条文一覧 (送られてきた順)。無ければ ``None``。

        他の hash への切り替えはしない (msg-2061 Obj-1-2)。
        """
        async with self._connect() as conn:
            cursor = await conn.execute(
                "SELECT rules_json FROM tierc_rule_catalogs WHERE rules_hash = ?",
                (rules_hash,),
            )
            row = await cursor.fetchone()
        if row is None:
            return None
        return list(json.loads(row[0]))

    async def list_materials(self) -> list[dict[str, Any]]:
        """Every material row, newest first. Cross-project.

        ``get_material`` answers "what is the material for this one
        thread", which is what the judgement page asks. The board asks the
        opposite question -- "which threads have material at all" -- and
        answering it by walking projects and calling ``get_material`` per
        thread would be a round trip per thread to learn that most of them
        have nothing.

        **Rows here are not "waiting for a human".** The store never
        deletes: a row survives the decision it was written for. Freshness
        is ``head_msg_id`` vs the thread's ``last_msg_id`` and only the
        caller, holding live thread state, can decide it (spec
        ``S5-decision-materials.md`` §3.1). ``options`` / ``unknowns`` are
        deliberately not decoded here -- the board shows the question, and
        parsing JSON for every row to throw it away is work for nothing.
        """
        async with self._connect() as conn:
            conn.row_factory = aiosqlite.Row
            cursor = await conn.execute(
                """
                SELECT project, thread_id, head_msg_id, signature, stop_reason,
                       parked_lane, operator_task, protocol_violation, question,
                       recommendation, stored_at
                FROM decision_materials
                ORDER BY stored_at DESC
                """
            )
            rows = await cursor.fetchall()
        materials = [dict(row) for row in rows]
        for material in materials:
            material["protocol_violation"] = _bool_or_none(
                material["protocol_violation"]
            )
        return materials


__all__ = [
    "HEAD_TRACKED_COLUMNS",
    "LEGACY_RULE_TAGS",
    "RULES_CATALOG",
    "RULES_LEGACY",
    "DecisionMaterialStore",
    "RuleCatalogConflict",
    "RuleChoices",
    "canonical_rules_json",
    "derive_rule_choices",
    "sqlite_read_uri",
]
