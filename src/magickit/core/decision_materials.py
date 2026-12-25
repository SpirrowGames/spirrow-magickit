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

import json
import sqlite3
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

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
    # 有効な判例の集合の hash ``pv1:<64 hex>`` (T-human-work-labels-and-
    # discretion-precedents B-6、設計 v1 msg-2312)。mindwire が送るまで NULL。
    # 形だけを HTTP 層で確かめ、magickit は値を解釈しない。
    ("precedents_hash", "TEXT"),
    # mindwire #684 の停止の分類 (``already_reviewed`` / ``guard_i_redirect``)
    # と R6 の PR 参照 (T-precedent-hints-on-decision-cards 設計 v2〜v5)。
    # 送られるまで NULL。PUT のたびに上書きし、前の値を持ち越さない。
    ("human_stop", "TEXT"),
    ("human_stop_pr_ref", "TEXT"),
)

#: ``decision_material_heads`` に後から足した列 (同じ guarded ADD COLUMN)。
_HEAD_LATE_COLUMNS = (
    ("precedents_hash", "TEXT"),
)


#: The tables this store owns, as ``CREATE TABLE IF NOT EXISTS`` statements.
#: One definition, two drivers: :meth:`DecisionMaterialStore.ensure_schema`
#: (sync, at startup) and :meth:`DecisionMaterialStore._create_tables` (async,
#: on the write path).
#:
#: - ``decision_materials``: one row per thread, UPSERTed by the PUT.
#: - ``tierc_rule_catalogs``: Tier-C の条文一覧 (T-decision-label-form-missing-
#:   article-6 rev.3)。rules_hash ごとに 1 行、書き換えない。旧版の一覧も残す:
#:   判断材料の hash に一致する一覧だけを表示に使う (msg-2061 (c))。
#: - ``decision_material_heads``: 材料の head ごとの停止情報と Jev の
#:   スナップショット (T-fallback-cards-get-label-form-and-route 設計 v3 §1)。
#:   ``decision_materials`` は UPSERT で過去の head を失うので、ここに残す。
_CREATE_STATEMENTS = (
    """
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
        precedents_hash TEXT,
        question       TEXT,
        options_json   TEXT,
        recommendation TEXT,
        recommendation_reason TEXT,
        unknowns_json  TEXT,
        stored_at      TEXT NOT NULL,
        UNIQUE(project, thread_id)
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS tierc_rule_catalogs (
        rules_hash    TEXT PRIMARY KEY,
        rules_json    TEXT NOT NULL,
        first_seen_at TEXT NOT NULL
    )
    """,
    """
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
        precedents_hash    TEXT,
        first_seen_at      TEXT NOT NULL,
        last_put_at        TEXT NOT NULL,
        revision           INTEGER NOT NULL DEFAULT 1,
        changed            INTEGER NOT NULL DEFAULT 0,
        PRIMARY KEY (project, thread_id, head_msg_id)
    )
    """,
)

#: ``(table, late columns)``: columns added after the table first shipped,
#: added by a guarded ``ALTER TABLE ... ADD COLUMN`` when missing.
_LATE_COLUMNS_BY_TABLE = (
    ("decision_materials", _LATE_COLUMNS),
    ("decision_material_heads", _HEAD_LATE_COLUMNS),
)


def _apply_schema_sync(conn: sqlite3.Connection) -> None:
    """Bring ``conn`` to the current schema (sync driver). Does not commit.

    Opens a write transaction with ``BEGIN IMMEDIATE`` first, so two startups
    against one old DB do not both see a column missing and both ALTER it.
    """
    if not conn.in_transaction:
        conn.execute("BEGIN IMMEDIATE")
    for statement in _CREATE_STATEMENTS:
        conn.execute(statement)
    for table, late in _LATE_COLUMNS_BY_TABLE:
        columns = {row[1] for row in conn.execute(f"PRAGMA table_info({table})")}
        for name, sql_type in late:
            if name not in columns:
                conn.execute(f"ALTER TABLE {table} ADD COLUMN {name} {sql_type}")


def read_only_uri(db_path: str) -> str:
    """``file:`` URI with ``mode=ro`` for ``db_path`` (escaped by ``as_uri``).

    SQLite refuses to create a missing file in ``mode=ro``, which closes the
    gap between the :func:`_require_db_file` check and the deferred open.
    """
    return Path(db_path).resolve().as_uri() + "?mode=ro"


def _require_db_file(db_path: str) -> None:
    """The SELECT-only read paths never create the DB file (T-decision-material-readonly-tool §4).

    Exception: :meth:`DecisionMaterialStore.list_materials` (the board) still
    opens a create-capable connection and runs ``_create_tables``.

    ``sqlite3.connect`` creates a missing file, so a read checks first and
    raises :class:`FileNotFoundError` instead. Startup
    (:meth:`DecisionMaterialStore.ensure_schema`) is what creates it.
    """
    if not Path(db_path).is_file():
        raise FileNotFoundError("decision material database file is missing")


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
    "precedents_hash",
)


def _head_values(
    *,
    stop_reason: str | None,
    parked_lane: str | None,
    protocol_violation: bool | None,
    jev: dict[str, Any] | None,
    rules_hash: str | None,
    precedents_hash: str | None = None,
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
        "precedents_hash": precedents_hash,
    }


class DecisionMaterialStore:
    """判断材料の SQLite storage (UPSERT).

    使用形は 1 request = 1 インスタンス (connection は open/close をここで
    行う。既存の ``StateManager`` のように長命 connection を保つ pattern
    と混ぜない — 判断ページの request 頻度は低く、connection pool を持たない
    aiosqlite の default の方が制御可能性が高い)。
    """

    def __init__(
        self,
        db_path: str,
        *,
        connection_factory: type[sqlite3.Connection] | None = None,
    ) -> None:
        """Initialize the store. No I/O: no ``mkdir``, no DDL.

        Args:
            db_path: Path to the SQLite database file. Shared with StateManager.
            connection_factory: ``sqlite3.Connection`` subclass every
                connection this store opens is built with (passed to
                ``sqlite3.connect(factory=...)``). Tests use it to install a
                ``set_authorizer`` hook; production leaves it ``None``.

        The schema is created by :meth:`ensure_schema`, called once at app
        startup (T-decision-material-readonly-tool §4, msg-11697 point 3).
        """
        self.db_path = db_path
        self._connect_kwargs: dict[str, Any] = (
            {"factory": connection_factory} if connection_factory is not None else {}
        )

    def ensure_schema(self) -> None:
        """Create the directory, the file and the current schema. Idempotent.

        Called once at startup (``main.py`` lifespan and the MCP server's
        ``main()``), which is the only place a read-only deployment touches
        the schema. The write path (:meth:`put_material`) still runs the same
        DDL inside its own transaction, as rev.5 D-8 allows.
        Pinned by ``tests/unit/test_decision_material_facts.py::
        test_ensure_schema_upgrades_old_db_and_is_idempotent``.
        """
        Path(self.db_path).parent.mkdir(parents=True, exist_ok=True)
        conn = sqlite3.connect(self.db_path, **self._connect_kwargs)
        try:
            _apply_schema_sync(conn)
            conn.commit()
        finally:
            conn.close()

    def _connect(self) -> aiosqlite.Connection:
        """Connection for the write path (and the read paths not yet moved)."""
        return aiosqlite.connect(self.db_path, **self._connect_kwargs)

    def _connect_read(self) -> aiosqlite.Connection:
        """Connection for a SELECT-only read path. Never creates the file."""
        _require_db_file(self.db_path)
        return aiosqlite.connect(
            read_only_uri(self.db_path), uri=True, **self._connect_kwargs
        )

    async def _create_tables(self, conn: aiosqlite.Connection) -> None:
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
        for statement in _CREATE_STATEMENTS:
            await conn.execute(statement)
        # Pre-existing databases (57 rows on production when this shipped)
        # were created without stop_reason. PRAGMA rather than catching the
        # duplicate-column error: a swallowed OperationalError here would
        # also swallow a genuinely broken table.
        for table, late in _LATE_COLUMNS_BY_TABLE:
            cursor = await conn.execute(f"PRAGMA table_info({table})")
            columns = {row[1] for row in await cursor.fetchall()}
            for name, sql_type in late:
                if name not in columns:
                    await conn.execute(
                        f"ALTER TABLE {table} ADD COLUMN {name} {sql_type}"
                    )
        await conn.commit()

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
        precedents_hash: str | None = None,
        human_stop: str | None = None,
        human_stop_pr_ref: str | None = None,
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

        async with self._connect() as conn:
            await self._create_tables(conn)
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
                    precedents_hash=precedents_hash,
                ),
                now=stored_at,
            )

            await conn.execute(
                """
                INSERT OR REPLACE INTO decision_materials (
                    project, thread_id, head_msg_id, signature, stop_reason,
                    parked_lane, operator_task, protocol_violation, jev_json,
                    rules_hash, spawn_blocked_json, precedents_hash, question,
                    options_json, recommendation, recommendation_reason,
                    unknowns_json, stored_at, rules_commit, rules_verified,
                    human_stop, human_stop_pr_ref
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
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
                    precedents_hash,
                    question,
                    options_json,
                    recommendation,
                    recommendation_reason,
                    unknowns_json,
                    stored_at,
                    rules_commit,
                    rules_verified,
                    human_stop,
                    human_stop_pr_ref,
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
        # SELECT only (the label page's ``_anchor_candidates`` reads this).
        async with self._connect_read() as conn:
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

        SELECT only: no DDL, no commit, no ``mkdir``, and a missing DB file
        raises :class:`FileNotFoundError` rather than being created. A
        missing table or column surfaces as SQLite's ``OperationalError``.
        Pinned by ``tests/unit/test_decision_material_facts.py::
        test_unmigrated_db_is_schema_unsupported_and_untouched``.
        """
        async with self._connect_read() as conn:
            conn.row_factory = aiosqlite.Row
            cursor = await conn.execute(
                """
                SELECT project, thread_id, head_msg_id, signature, stop_reason,
                       parked_lane, operator_task, protocol_violation, jev_json,
                       rules_hash, spawn_blocked_json, precedents_hash, question,
                       options_json, recommendation, recommendation_reason,
                       unknowns_json, stored_at, rules_commit, rules_verified,
                       human_stop, human_stop_pr_ref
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
            "precedents_hash": row["precedents_hash"],
            "human_stop": row["human_stop"],
            "human_stop_pr_ref": row["human_stop_pr_ref"],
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

        他の hash への切り替えはしない (msg-2061 Obj-1-2)。SELECT だけ
        (:meth:`get_material` と同じ読み方)。
        """
        async with self._connect_read() as conn:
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
            await self._create_tables(conn)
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
    "DecisionMaterialStore",
    "RuleCatalogConflict",
    "canonical_rules_json",
]
