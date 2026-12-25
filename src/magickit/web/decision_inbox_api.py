"""やること (判断カード・人手タスク) の読み取り専用 API — Duet 向け PR-1。

thread: spirrow-magickit ``T-duet-secretary-decision-api`` (Bohr 設計 v2〜v8
msg-2915 / 2917 / 3069 / 3073 / 3081 / 3083 / 3085、Takahito 裁定 A msg-3047、
Einstein の go)。MCP の 2 本 (``decision_inbox_list`` / ``decision_card_get``、
:mod:`magickit.mcp.tools.decision_inbox`) の中身はここにある。

**何も書かない。** ダッシュボードの ``board.collect`` は GET なのに
``touch_seen`` / lane / ``board_seen`` を書き、``decisions.build_judgement_context``
は ``record_shown`` を書いて Lexora の推定を始める。ストアの getter は
``_create_tables`` (DDL) を通る。∴ ここはそのどれも呼ばない:

- SQLite は ``mode=ro`` の URI で開き、SELECT だけを打つ (:func:`_ro_run`)。
  ``tests/unit/test_decision_inbox_api.py::test_no_sql_but_select_on_any_path``
  が両方の道具について、``sqlite3.connect`` そのものに掛けた SQL トレース
  (このモジュール以外が開く接続も含む) に SELECT 以外が無いことを確かめる。
- Conclair は ``list_project_summaries`` / ``list_threads`` / ``get_thread`` だけを読む
  (``list_project_summaries`` が読めなければ受信箱は ``partial``。``mark_read`` は呼ばない:
  ``::test_tools_never_mark_read``)。
- ダッシュボードの判定は、副作用の無い部品 (``board._collect_decisions`` /
  ``board._cards_from_parked`` / ``decisions._classify_judgement_state`` …) を
  そのまま共有する。

**返す項目は裁定 A の範囲だけ** (既存の OAuth 読み取りで読めるものと、スレッド
本文の要約にあたる判断材料)。lane・tab・``changed``・``fingerprint``・材料の保存
時刻・簡潔版は返さない (v4 / v5 / v8)。

**redaction** (v6 DECIDED-6b): 識別子は 1 つずつ裸の文字列として
:func:`magickit.redact.readonly_redact.redact_result` に通し、値が変わるか
``RedactionError`` ならそのカードを外す (``partial`` と件数だけの notice)。
表示用の文字列はカードごとに dict で通し、置き換えた値を返す。そのカードで
``RedactionError`` なら表示用の項目を返さない。
"""

from __future__ import annotations

import asyncio
import errno
import json
import os
import re
import sqlite3
from collections.abc import Callable
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Any
from urllib.parse import quote

from magickit.adapters.chatroom import ChatroomAdapter
from magickit.config import Settings
from magickit.core import decision_next_hints
from magickit.redact.readonly_redact import RedactionError, redact_result
from magickit.utils.logging import get_logger
from magickit.web import board, decision_next, decisions, ops

logger = get_logger(__name__)

# --- 読み取り専用の SQLite ---------------------------------------------------

#: 材料ストアの状態。``absent`` は「DB ファイルがまだ無い」ことを確かめられた
#: ときだけ (ストアは最初の書き込みで ``_create_tables`` が作る ∴ 無いのは
#: 正常な初期状態)。``unreadable`` は権限・破損・親ディレクトリに入れない等。
STORE_OK = "ok"
STORE_ABSENT = "absent"
STORE_UNREADABLE = "unreadable"

class StoreUnreadable(Exception):
    """材料ストアを読めない。``kind`` は理由の種類だけ (パスも値も持たない)。"""

    def __init__(self, kind: str) -> None:
        super().__init__(kind)
        self.kind = kind


def _probe(db_path: str) -> str:
    """``stat`` で DB ファイルの有無を見分ける (msg-3076 の advisory)。

    ``mode=ro`` の接続はファイルが無くても ``OperationalError`` を出すので、
    例外の種類では「無い」と「開けない」を分けられない。ここは ``stat`` の
    ``errno`` で分け、さらに親ディレクトリの一覧を読めたときだけ ``absent``
    にする (親に入れないと ``stat`` も ENOENT/EACCES のどちらにもなり得る)。
    """
    try:
        os.stat(db_path)
    except FileNotFoundError:
        try:
            os.listdir(Path(db_path).parent)
        except OSError:
            raise StoreUnreadable("parent_unreadable") from None
        return STORE_ABSENT
    except PermissionError:
        raise StoreUnreadable("permission") from None
    except OSError as e:
        if e.errno == errno.ENOENT:
            raise StoreUnreadable("parent_unreadable") from None
        raise StoreUnreadable("os_error") from None
    return STORE_OK


def _ro_run(db_path: str, work: Callable[[sqlite3.Connection], Any]) -> Any:
    """``work(conn)`` を ``mode=ro`` の接続で走らせる。DB ファイルが無ければ ``None``。"""
    if _probe(db_path) == STORE_ABSENT:
        return None
    uri = "file:" + quote(str(Path(db_path).resolve()).replace("\\", "/")) + "?mode=ro"
    try:
        conn = sqlite3.connect(uri, uri=True)
    except sqlite3.Error:
        raise StoreUnreadable("open_failed") from None
    try:
        conn.row_factory = sqlite3.Row
        return work(conn)
    except sqlite3.DatabaseError:
        raise StoreUnreadable("database_error") from None
    finally:
        conn.close()


async def _ro_select(
    db_path: str, table: str, columns: tuple[str, ...], where: str = "", params: tuple[Any, ...] = ()
) -> list[dict[str, Any]] | None:
    """``table`` の ``columns`` を SELECT。無い列は ``None``、表が無ければ ``[]``。

    DB ファイルが無ければ ``None``。読めなければ :class:`StoreUnreadable`。
    打つ SQL は 3 本とも SELECT (``sqlite_master`` で表の有無、``LIMIT 0`` で列、本体)。
    PRAGMA は使わない (``pragma_table_info`` も内部で PRAGMA を走らせる)。
    """

    def work(conn: sqlite3.Connection) -> list[dict[str, Any]]:
        found = conn.execute(
            "SELECT name FROM sqlite_master WHERE type = 'table' AND name = ?", (table,)
        ).fetchone()
        if found is None:
            return []  # 表がまだ無い = 行が無い
        cursor = conn.execute(f"SELECT * FROM {table} LIMIT 0")  # 表名はリテラルだけ
        present = {d[0] for d in cursor.description or ()}
        picked = [c for c in columns if c in present]
        sql = f"SELECT {', '.join(picked)} FROM {table}"  # 列名・表名はリテラルだけ
        if where:
            sql += f" WHERE {where}"
        rows = conn.execute(sql, params).fetchall()
        return [{c: (row[c] if c in present else None) for c in columns} for row in rows]

    return await asyncio.to_thread(_ro_run, db_path, work)


_MATERIAL_LIST_COLUMNS = (
    "project", "thread_id", "head_msg_id", "signature", "stop_reason", "parked_lane",
    "operator_task", "protocol_violation", "question", "recommendation", "stored_at",
)  # fmt: skip
_MATERIAL_ONE_COLUMNS = _MATERIAL_LIST_COLUMNS + (
    "jev_json", "spawn_blocked_json", "options_json", "unknowns_json",
)  # fmt: skip


def _json_or_none(text: Any) -> Any:
    """壊れた保存値は ``None`` (BLOB の不正な UTF-8 は ``UnicodeDecodeError``、深すぎる
    入れ子は ``RecursionError``: ``tests/unit/test_decision_inbox_api.py::
    test_malformed_stored_json_degrades_to_none``)。"""
    if not text:
        return None
    try:
        return json.loads(text)
    except (ValueError, TypeError, RecursionError):
        return None


_GENERATION = "_generation"


def _material_from_row(row: dict[str, Any]) -> dict[str, Any]:
    out = dict(row)
    # 材料の世代: 一覧でも詳細でも同じ列 (:data:`_MATERIAL_ONE_COLUMNS`) を読み、
    # 復号する前の値をそのまま並べる ∴ 詳細にしか出ない列 (``options_json`` など)
    # だけが変わっても世代は変わる (PR #197 gate round 6 Obj-6-3:
    # ``tests/unit/test_decision_inbox_api.py::
    # test_card_get_refuses_when_only_detail_columns_changed``)。
    out[_GENERATION] = tuple(row.get(c) for c in _MATERIAL_ONE_COLUMNS)
    pv = out.get("protocol_violation")
    out["protocol_violation"] = None if pv is None else bool(pv)
    for raw, name in (
        ("jev_json", "jev"),
        ("spawn_blocked_json", "spawn_blocked"),
        ("options_json", "options"),
        ("unknowns_json", "unknowns"),
    ):
        if raw in out:
            out[name] = _json_or_none(out.pop(raw))
    return out


async def read_materials(db_path: str) -> list[dict[str, Any]]:
    """``DecisionMaterialStore.list_materials`` の読み取り専用版 (詳細の列も読む:
    材料の世代を詳細と同じ列で比べるため)。"""
    return (await _read_materials_with_state(db_path))[0]


async def _read_materials_with_state(db_path: str) -> tuple[list[dict[str, Any]], str]:
    """材料の一覧と、その読み取りで分かったストアの状態 (``STORE_OK`` / ``STORE_ABSENT``)。

    状態は読み取りそのものの結果 (:func:`_ro_run` の ``stat``) から取る。別に
    もう一度 ``stat`` しない (PR #197 gate round 2 advisory 9: 2 回目は event loop の
    上で走り、読み取りと違う瞬間のファイルを見る)。読めなければ
    :class:`StoreUnreadable`。
    """
    rows = await _ro_select(db_path, "decision_materials", _MATERIAL_ONE_COLUMNS)
    if rows is None:
        return [], STORE_ABSENT
    return [_material_from_row(r) for r in rows], STORE_OK


async def read_material(db_path: str, project: str, thread_id: str) -> dict[str, Any] | None:
    """``DecisionMaterialStore.get_material`` の読み取り専用版。無ければ ``None``。"""
    rows = await _ro_select(
        db_path, "decision_materials", _MATERIAL_ONE_COLUMNS,
        "project = ? AND thread_id = ?", (project, thread_id),
    )  # fmt: skip
    return _material_from_row(rows[0]) if rows else None


_PARKED_SYNC_COLUMNS = (
    "project", "generated_at", "stale_after_seconds", "received_at", "row_count",
)  # fmt: skip
_PARKED_ROW_COLUMNS = ("thread_id", "head_msg_id", "lane", "last_msg_at", "protocol_violation")


def _parked_join(conn: sqlite3.Connection) -> list[dict[str, Any]] | None:
    """sync と rows を **1 本の SELECT** で読む (PR #197 gate Obj-1-6)。

    SQLite の 1 文は 1 つの読み取りスナップショットで走る ∴ 置き換えの途中の
    世代 A の sync と世代 B の rows が混ざらない。表の有無と列は先に
    ``sqlite_master`` / ``LIMIT 0`` で見る (どれも SELECT)。
    """
    tables = {
        r[0]
        for r in conn.execute(
            "SELECT name FROM sqlite_master WHERE type = 'table'"
            " AND name IN ('parked_index_sync', 'parked_index_rows')"
        ).fetchall()
    }
    if "parked_index_sync" not in tables:
        return []  # sync が無ければ行は捨てる (read_snapshot と同じ)

    def present(table: str) -> set[str]:
        cursor = conn.execute(f"SELECT * FROM {table} LIMIT 0")  # 表名はリテラルだけ
        return {d[0] for d in cursor.description or ()}

    sync_cols = present("parked_index_sync")
    if "project" not in sync_cols:
        raise sqlite3.DatabaseError("parked_index_sync has no project column")
    picked = [
        (f"s.{c}" if c in sync_cols else "NULL") + f" AS s_{c}" for c in _PARKED_SYNC_COLUMNS
    ]
    join = ""
    rows_readable = False
    if "parked_index_rows" in tables:
        row_cols = present("parked_index_rows")
        # 行を組み立てるのに要る列 (結合の project と、行の識別子 thread_id)。
        # 無ければ行を読めない ∴ 結合しない。そのとき sync が行があると言って
        # いれば、下の照合で「読めない」になる (PR #197 gate round 2 Obj-2-5)。
        if {"project", "thread_id"} <= row_cols:
            rows_readable = True
            join = " LEFT JOIN parked_index_rows r ON r.project = s.project"
            picked += [
                (f"r.{c}" if c in row_cols else "NULL") + f" AS r_{c}"
                for c in _PARKED_ROW_COLUMNS
            ]
    rows = conn.execute(f"SELECT {', '.join(picked)} FROM parked_index_sync s{join}").fetchall()
    out = [dict(r) for r in rows]
    if not rows_readable and any(r.get("s_row_count") for r in out):
        raise sqlite3.DatabaseError("parked_index_rows cannot be read")
    return out


async def read_parked_snapshot(db_path: str) -> dict[str, dict[str, Any]]:
    """``ParkedIndexStore.read_snapshot`` の読み取り専用版 (同じ形)。"""
    joined = await asyncio.to_thread(_ro_run, db_path, _parked_join)
    snapshot: dict[str, dict[str, Any]] = {}
    rows: list[dict[str, Any]] = []
    for j in joined or []:
        project = str(j["s_project"])
        if project not in snapshot:
            snapshot[project] = {
                **{c: j[f"s_{c}"] for c in _PARKED_SYNC_COLUMNS},
                "rows": [],
            }
        if j.get("r_thread_id") is not None:
            rows.append({"project": project, **{c: j[f"r_{c}"] for c in _PARKED_ROW_COLUMNS}})
    for r in sorted(rows, key=lambda r: (str(r["last_msg_at"] or ""), str(r["thread_id"]))):
        project = r.pop("project")
        snapshot[project]["rows"].append({**r, "protocol_violation": bool(r["protocol_violation"])})
    # ``row_count`` は rows と同じトランザクションで書かれる (``ParkedIndexStore``
    # の不変条件「返った行数 == row_count」)。合わなければ、宣言された世代を
    # 組み立て直せていない ∴ 空の一覧として扱わず「読めない」にする
    # (Obj-2-5: ``tests/unit/test_decision_inbox_api.py::
    # test_parked_snapshot_that_cannot_be_rebuilt_is_unreadable``)。
    for entry in snapshot.values():
        declared = entry.get("row_count")
        if not isinstance(declared, int) or declared != len(entry["rows"]):
            raise StoreUnreadable("row_count_mismatch")
    return snapshot


async def read_next_hints(
    db_path: str, project: str, thread_id: str, *, head_msg_id: str, material_fp: str
) -> dict[str, str] | None:
    """保存済みの「次の担当」の推定。この head・この材料の行だけ (Obj-6-1)。

    判定は ``DecisionNextHintStore.get`` と同じ関数
    (:func:`magickit.core.decision_next_hints.row_matches`)。無ければ推定を始めず
    ``None``。
    """
    rows = await _ro_select(
        db_path, "decision_next_hints", ("head_msg_id", "material_fp", "hints_json"),
        "project = ? AND thread_id = ?", (project, thread_id),
    )  # fmt: skip
    if not rows:
        return None
    row = rows[0]
    if not decision_next_hints.row_matches(
        row["head_msg_id"], row["material_fp"], head_msg_id=head_msg_id, material_fp=material_fp
    ):
        return None
    return decision_next_hints.parse_hints_json(row["hints_json"])


# --- 受信箱 -----------------------------------------------------------------

SINCE_THREAD_LAST_MSG_AT = "thread_last_msg_at"

#: 受信箱の種類のうち、ここで返すもの。merge 待ちは返さない。
INBOX_TYPES = (board.INBOX_DECISION, board.INBOX_HUMAN_TASK)

NOTICE_CONCLAIR = "conclair_unreadable"
NOTICE_MATERIALS = "material_store_unreadable"
NOTICE_PARKED = "parked_index_unreadable"
NOTICE_HINTS = "next_hint_store_unreadable"
NOTICE_CONCLAIR_PARKED = NOTICE_CONCLAIR + ":parked_project"

#: 人手タスクの行を読むために並べて走らせる ``get_thread`` の数 (Obj-1-15)。
_HUMAN_TASK_READS = 4


def _notice_ids_excluded(n: int) -> str:
    return f"識別子を返せないカードが {n} 件あります"


def _notice_display_dropped(n: int) -> str:
    return f"表示用の項目を返せないカードが {n} 件あります"


def _notice_human_task_unverified(n: int) -> str:
    return f"人手タスクの行を確かめられないカードが {n} 件あります"


def _human_task_line(messages: list[dict[str, Any]]) -> str | None:
    """駐機 msg の最後の ``HUMAN-TASK:`` 行 (無ければ ``None``)。"""
    if not messages:
        return None
    body = str(messages[-1].get("body") or messages[-1].get("content") or "")
    found = None
    for line in body.splitlines():
        if line.startswith("HUMAN-TASK:"):
            found = line[len("HUMAN-TASK:") :].strip()
    return found


@dataclass
class _Inbox:
    cards: list[board.Card]
    materials: dict[tuple[str, str], dict[str, Any]]
    material_store: str  # STORE_OK / STORE_ABSENT / STORE_UNREADABLE
    threads: dict[tuple[str, str], dict[str, Any]]
    notices: list[str]
    partial: bool


async def _collect(settings: Settings, adapter: ChatroomAdapter) -> _Inbox:
    """判断カード (材料あり・parked 行) だけを、何も書かずに集める。

    ダッシュボードの ``collect`` のうち、スレッドが生成元の判断カードの部分
    (``_collect_decisions`` → ``_collect_parked_cards``) と同じ関数を同じ順で呼ぶ。
    deploy・summon・verimend・ループ merge 停滞はスレッドが生成元でない
    (v5 Obj-4-1) ∴ 集めない。
    """
    live = board._Live()
    notices: list[str] = []
    partial = False

    try:
        materials, material_store = await _read_materials_with_state(settings.db_path)
    except StoreUnreadable as e:
        logger.warning("decision inbox api: material store unreadable", kind=e.kind)
        materials, material_store, partial = [], STORE_UNREADABLE, True
        notices.append(f"{NOTICE_MATERIALS}:{e.kind}")

    try:
        summaries = await adapter.list_project_summaries()
    except Exception as e:  # noqa: BLE001
        summaries = {"error_type": "Unreachable", "error": str(e)}
    conclair_ok = not ops._is_error(summaries) and "items" in summaries
    if not conclair_ok:
        partial = True
        notices.append(NOTICE_CONCLAIR)
    else:
        before = len(live.notices)
        await board._collect_decisions(adapter, materials, live)
        if len(live.notices) > before:
            # ``_collect_decisions`` が notice を足すのは、project のスレッド一覧を
            # 読めなかったときだけ。文言 (ダッシュボード向けの日本語) には頼らず、
            # 足されたかどうかで見る (Obj-1-13)。文言は project 名を含むので返さない。
            partial = True
            notices.append(NOTICE_CONCLAIR + ":project")

    try:
        snapshot = await read_parked_snapshot(settings.db_path)
    except StoreUnreadable as e:
        partial = True
        notices.append(f"{NOTICE_PARKED}:{e.kind}")
        snapshot = {}
    if conclair_ok:
        unread = sorted(
            p for p, entry in snapshot.items()
            if (entry or {}).get("rows") and p not in live.decided_projects
        )  # fmt: skip
        await board._list_parked_threads(adapter, unread, live)
        # ``_list_parked_threads`` は読めなかった project を notice にしない。
        # その合図は「``decided_projects`` に入らなかった」ことだけ (読めた project
        # だけを入れる)。その project の行は鮮度の照合なしで残る ∴ 一覧は不完全
        # (Obj-2-3: ``tests/unit/test_decision_inbox_api.py::
        # test_parked_only_project_lookup_failure_is_partial``)。
        if any(p not in live.decided_projects for p in unread):
            partial = True
            notices.append(NOTICE_CONCLAIR_PARKED)
    before = len(live.notices)
    board._cards_from_parked(snapshot, live, now=datetime.now(UTC))
    if len(live.notices) > before:
        # parked index の鮮度切れ。文言は project 名を含むので種類だけ返す。
        partial = True
        notices.append(NOTICE_PARKED + ":stale")

    cards = [c for c in live.cards if c.kind == "decision" and c.inbox_type in INBOX_TYPES]
    return _Inbox(
        cards=cards,
        materials={(str(m["project"]), str(m["thread_id"])): m for m in materials},
        material_store=material_store,
        threads=live.threads,
        notices=notices,
        partial=partial,
    )


def card_ref(project: str, thread_id: str) -> str:
    """カードへの相対パス。ダッシュボードの判断ページの URL の形 (ADR-22 の既存の形)。"""
    return f"/dashboard/decisions/{quote(project, safe='')}/{quote(thread_id, safe='')}"


def _identifiers(card: board.Card) -> dict[str, str] | None:
    """識別子を既存の形式検査に通す。合わなければ ``None``。

    形式は ``decisions._is_addressable_id`` (parked index の PUT が使う検査) を共有
    する (Obj-3-4)。``key`` と ``card_ref`` は project・thread_id からの組み立てと
    一致することを確かめる。
    """
    project, thread_id, head = card.project or "", card.thread_id or "", card.head_msg_id or ""
    if not all(decisions._is_addressable_id(v) for v in (project, thread_id, head)):
        return None
    if card.key != f"decision:{project}:{thread_id}":
        return None
    return {
        "key": card.key,
        "project": project,
        "thread_id": thread_id,
        "head_msg_id": head,
        "card_ref": card_ref(project, thread_id),
    }


def _redaction_keeps(ids: dict[str, str]) -> bool:
    """識別子を 1 つずつ裸の文字列で redaction に通し、どれも変わらないか。"""
    for value in ids.values():
        try:
            if redact_result(value) != value:
                return False
        except RedactionError:
            return False
    return True


def _safe_cards(inbox: _Inbox) -> tuple[list[tuple[board.Card, dict[str, str]]], int]:
    """識別子を返せるカードと、外した件数。"""
    kept: list[tuple[board.Card, dict[str, str]]] = []
    dropped = 0
    for card in inbox.cards:
        ids = _identifiers(card)
        if ids is None or not _redaction_keeps(ids):
            dropped += 1
            continue
        kept.append((card, ids))
    return kept, dropped


def _material_state_for(inbox: _Inbox, card: board.Card) -> str | None:
    if inbox.material_store == STORE_UNREADABLE:
        return None
    material = inbox.materials.get((str(card.project), str(card.thread_id)))
    return decisions._classify_judgement_state(material, card.head_msg_id)


_TIMESTAMP_RE = re.compile(
    r"\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}(?:\.\d{1,9})?(?:Z|[+-]\d{2}:\d{2})?", re.ASCII
)


def _since_for(
    inbox: _Inbox, card: board.Card, material_state: str | None
) -> tuple[str | None, str | None]:
    """材料が無いと確かめられたカードだけ、スレッドの最後の投稿の時刻 (Conclair の値)。

    ``material_state`` は呼び手が確かめた状態 (一覧は集めたときの、詳細は集めた
    ときと詳細の読み取りが一致した状態)。``"absent"`` 以外 (材料がある・読めず
    ``None``) では返さない (PR #197 gate round 2 Obj-2-1 / 2-2:
    ``tests/unit/test_decision_inbox_api.py::test_no_since_when_material_is_unknown``)。
    """
    if card.has_material or material_state != "absent":
        return None, None
    thread = inbox.threads.get((str(card.project), str(card.thread_id)))
    if not thread or str(thread.get("last_msg_id") or "") != (card.head_msg_id or ""):
        return None, None
    value = thread.get("last_activity_at")
    if not isinstance(value, str) or not _TIMESTAMP_RE.fullmatch(value):
        # 時刻の形でなければ返さない (表示用の redaction を通らない値なので、
        # 形で絞る。PR #197 gate round 6 Obj-6-1:
        # ``tests/unit/test_decision_inbox_api.py::test_since_withheld_unless_timestamp``)。
        return None, None
    try:
        datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError:
        return None, None
    return value, SINCE_THREAD_LAST_MSG_AT


def _thread_envelope(got: Any) -> tuple[dict[str, Any], str, str, list[dict[str, Any]]] | None:
    """``get_thread`` の結果を検める。``(thread, head, 末尾の msg_id, messages)`` か、形が違えば ``None``。

    error・``thread`` が dict でない・``messages`` が空でない list でない・どれかの
    msg が dict でない・スレッドの head と末尾の ``msg_id`` が食い違う、のどれも ``None`` (Obj-2-4: 一覧と詳細で同じ検査を使う)。
    スレッドの head (``thread.last_msg_id``) か末尾の ``msg_id`` が空・無い・文字列で
    ない、つまりどちらかの head が確かめられないときも ``None``: ``head_moved`` は
    確かめられた 2 つの識別子が違うときだけに取っておく (PR #197 gate round 3
    Obj-3-1。どちらも
    ``tests/unit/test_decision_inbox_api.py::test_malformed_thread_envelope_is_unreadable``)。
    """
    if not isinstance(got, dict) or ops._is_error(got):
        return None
    thread = got.get("thread")
    messages = got.get("messages")
    if not isinstance(thread, dict):
        return None
    if not isinstance(messages, list) or not messages:
        return None
    if not all(isinstance(m, dict) for m in messages):
        # 末尾だけでなく全件 (PR #197 gate round 6 Obj-6-4:
        # ``tests/unit/test_decision_inbox_api.py::
        # test_malformed_thread_envelope_is_unreadable[nonterminal-not-mapping]``)。
        return None
    head = decisions._head_msg_id_from_thread(thread)
    last_id = messages[-1].get("msg_id")
    if not isinstance(head, str) or not head or not isinstance(last_id, str) or not last_id:
        return None
    if head != last_id:
        # スレッドの head と末尾の msg が食い違う結果は、動いた証拠にならない
        # (欠けた・食い違った envelope)。``head_moved`` ではなく読めない扱い
        # (PR #197 gate round 6 Obj-6-2: ``tests/unit/test_decision_inbox_api.py::
        # test_malformed_thread_envelope_is_unreadable[terminal-behind-thread-head]`` /
        # ``[thread-head-ahead-of-terminal]``)。
        return None
    return thread, head, last_id, messages


def _human_task_of(got: Any, head_msg_id: str) -> tuple[bool, str | None]:
    """``get_thread`` の結果から、集めたときの head の HUMAN-TASK 行を取る。

    ``(確かめられたか, 行)``。読めない (error・例外・messages が無い) か、スレッドの
    head (``last_msg_id``) か末尾の msg が集めたときの head と違えば ``(False, None)``
    (Obj-1-1 / 1-2 / 1-3: 新しい msg の指示を古いカードに付けない)。
    """
    envelope = _thread_envelope(got)
    if envelope is None:
        return False, None
    _thread, head, last_id, messages = envelope
    if head != head_msg_id or last_id != head_msg_id:
        return False, None
    return True, _human_task_line(messages)


async def _read_human_tasks(
    adapter: ChatroomAdapter, wanted: list[dict[str, str]]
) -> list[tuple[bool, str | None]]:
    """人手タスクのカードごとに ``get_thread`` を並べて読む (同時に最大
    :data:`_HUMAN_TASK_READS` 本)。例外もカード 1 枚の「確かめられない」にする。"""
    gate = asyncio.Semaphore(_HUMAN_TASK_READS)

    async def one(ids: dict[str, str]) -> tuple[bool, str | None]:
        async with gate:
            try:
                got = await adapter.get_thread(project=ids["project"], thread_id=ids["thread_id"])
                # 結果の検めも同じ例外の境界の中 (Obj-2-4)。
                return _human_task_of(got, ids["head_msg_id"])
            except Exception as e:  # noqa: BLE001
                logger.warning("decision inbox api: get_thread failed", error_type=type(e).__name__)
                return False, None

    return list(await asyncio.gather(*(one(ids) for ids in wanted)))


def _material_token(material: dict[str, Any] | None) -> tuple[Any, ...] | None:
    """材料の世代を見分ける値 (:data:`_MATERIAL_ONE_COLUMNS` の保存値そのもの)。"""
    if material is None:
        return None
    return material.get(_GENERATION)


def _redact_display(display: dict[str, Any]) -> dict[str, Any] | None:
    try:
        out = redact_result(display)
    except RedactionError:
        return None
    return out if isinstance(out, dict) else None


async def inbox_list(
    settings: Settings, adapter: ChatroomAdapter, *, type_: str = "", project: str = ""
) -> dict[str, Any]:
    """``decision_inbox_list`` の中身。"""
    if type_ and type_ not in INBOX_TYPES:
        return {"ok": False, "error_type": "bad_type", "message": f"type must be one of {INBOX_TYPES}"}
    inbox = await _collect(settings, adapter)
    kept, dropped = _safe_cards(inbox)
    notices = list(inbox.notices)
    partial = inbox.partial
    if dropped:
        partial = True
        notices.append(_notice_ids_excluded(dropped))

    selected = [
        (card, ids)
        for card, ids in kept
        if (not project or ids["project"] == project) and (not type_ or card.inbox_type == type_)
    ]
    task_cards = [ids for card, ids in selected if card.inbox_type == board.INBOX_HUMAN_TASK]
    task_lines = dict(
        zip(
            (ids["key"] for ids in task_cards),
            await _read_human_tasks(adapter, task_cards),
            strict=True,
        )
    )
    unverified = sum(1 for ok, _line in task_lines.values() if not ok)
    if unverified:
        partial = True
        notices.append(_notice_human_task_unverified(unverified))

    items: list[dict[str, Any]] = []
    display_dropped = 0
    for card, ids in selected:
        human_task = task_lines.get(ids["key"], (True, None))[1]
        material_state = _material_state_for(inbox, card)
        since, since_meaning = _since_for(inbox, card, material_state)
        display = _redact_display(
            {
                "title": card.title,
                # 材料カードは鮮度を通ったものだけ (I-14)。parked 行は note が空。
                "note": card.note_full,
                "human_task": human_task,
            }
        )
        item: dict[str, Any] = {
            **ids,
            "inbox_type": card.inbox_type,
            "ask": card.ask,
            "material_state": material_state,
            "since": since,
            "since_meaning": since_meaning,
        }
        if display is None:
            display_dropped += 1
            item.update({"title": None, "note": None, "human_task": None})
        else:
            item.update(display)
        items.append(item)
    if display_dropped:
        partial = True
        notices.append(_notice_display_dropped(display_dropped))
    return {"ok": True, "items": items, "partial": partial, "notices": notices}


async def card_get(
    settings: Settings, adapter: ChatroomAdapter, *, project: str, thread_id: str
) -> dict[str, Any]:
    """``decision_card_get`` の中身。受信箱に載っていなければ中身を返さない。"""
    inbox = await _collect(settings, adapter)
    kept, _dropped = _safe_cards(inbox)
    found = next(
        ((c, ids) for c, ids in kept if ids["project"] == project and ids["thread_id"] == thread_id),
        None,
    )
    if found is None:
        if inbox.partial:
            # 集め方が不完全 (材料ストア・parked index・Conclair のどれかが読めない)。
            # 載っていないとは言い切れない ∴ 「無い」とは答えない (Obj-1-5)。
            # 拒否であることは同じで、中身は何も返さない。
            return {
                "ok": False,
                "error_type": "membership_unavailable",
                "message": "the inbox could not be read completely, so membership is unknown",
            }
        return {
            "ok": False,
            "error_type": "not_in_inbox",
            "message": "this thread is not a card in the current inbox",
        }
    card, ids = found
    notices = list(inbox.notices)
    partial = inbox.partial

    try:
        got = await adapter.get_thread(project=project, thread_id=thread_id)
    except Exception as e:  # noqa: BLE001
        logger.warning("decision inbox api: get_thread failed", error_type=type(e).__name__)
        got = None
    envelope = _thread_envelope(got)
    if envelope is None:
        return {
            "ok": False,
            "error_type": "thread_unreadable",
            "message": "the thread could not be read",
        }
    thread_meta, head, _last_id, messages = envelope
    if head != ids["head_msg_id"]:
        # 受信箱を集めた後にスレッドが動いた。集めた head の識別子に新しい head の
        # 材料を載せない (Obj-1-1)。もう一度一覧を読んでもらう。
        return {
            "ok": False,
            "error_type": "head_moved",
            "message": "the thread moved after the inbox was read; list the inbox again",
        }

    material: dict[str, Any] | None = None
    material_state: str | None = None
    if inbox.material_store == STORE_UNREADABLE:
        # 集めたときに材料を読めていない ∴ カードの分類 (ask・材料の有無) は材料を
        # 見ずに決まった。ここで読んだ材料を載せると、別の時点の分類と材料が混ざる
        # (Obj-2-1)。状態は不明のまま返す (notice は集めたときのもの)。
        pass
    else:
        try:
            material = await read_material(settings.db_path, project, thread_id)
        except StoreUnreadable as e:
            partial = True
            notices.append(f"{NOTICE_MATERIALS}:{e.kind}")
        else:
            collected = inbox.materials.get((project, thread_id))
            if _material_token(collected) != _material_token(material):
                # head は同じでも、集めた後に材料が保存された・保存し直された・
                # 消えた。集めたときの分類と、今の材料を組み合わせない (Obj-2-1:
                # ``tests/unit/test_decision_inbox_api.py::
                # test_card_get_refuses_when_material_changed_after_collection``)。
                return {
                    "ok": False,
                    "error_type": "material_changed",
                    "message": "the judgement material changed after the inbox was read;"
                    " list the inbox again",
                }
            material_state = decisions._classify_judgement_state(material, head)

    thread_write_state = decisions._thread_write_state(thread_meta)
    since, since_meaning = _since_for(inbox, card, material_state)
    out: dict[str, Any] = {
        "ok": True,
        **ids,
        "inbox_type": card.inbox_type,
        "ask": card.ask,
        "material_state": material_state,
        "since": since,
        "since_meaning": since_meaning,
        "thread_write_state": thread_write_state,
        # 必要条件だけ: スレッドが開いている。ラベルの対象を決められるかは見ない。
        "label_form_possible": thread_write_state == "open",
        # v8: この版では簡潔版を返さない (head だけの保存キーでは今の材料との対応を
        # 確かめられない)。
        "decision_summary": None,
    }

    display: dict[str, Any] = {
        "title": thread_meta.get("title") or thread_id,
        "human_task": _human_task_line(messages)
        if card.inbox_type == board.INBOX_HUMAN_TASK
        else None,
    }
    if material_state == "fresh" and material is not None:
        choices = decisions._choice_options_from_material(material)
        participant_choices, _unknown, verification_unavailable = (
            await decisions._participant_choices_registered(
                messages, decisions._parked_author(messages[-1])
            )
        )
        spawn_blocked = decisions.spawn_blocked_of(material)
        hints: dict[str, str] = {}
        stored: dict[str, str] | None = None
        try:
            stored = await read_next_hints(
                settings.db_path, project, thread_id,
                head_msg_id=str(material.get("head_msg_id") or ""),
                material_fp=decision_next.material_fingerprint(material),
            )  # fmt: skip
        except StoreUnreadable as e:
            # 推定は付け足しの項目。読めなくても既定の担当 (fallback) で返す (Obj-1-4)。
            partial = True
            notices.append(f"{NOTICE_HINTS}:{e.kind}")
        if stored is not None and choices:
            hints = decision_next.usable_hints(stored, participant_choices)
        fallback = decision_next.fallback_target(messages, participant_choices)
        display.update(
            {
                "choices_display": [
                    {k: c[k] for k in ("id", "label", "gain", "loss")} for c in choices
                ],
                "next_participant_default": decision_next.initial_target(
                    hints,
                    checked_option_id=None,
                    recommendation=material.get("recommendation") or None,
                    fallback=fallback,
                ),
                "next_participant_choices": [
                    {
                        "name": name,
                        "spawnable": decisions.unspawnable_key(name, spawn_blocked) is None,
                    }
                    for name in participant_choices
                ],
                "spawnability_known": spawn_blocked is not None,
                "participant_verification_unavailable": bool(verification_unavailable),
                "next_by_choice": hints,
                "unknowns": material.get("unknowns") or [],
                "jev": material.get("jev"),
            }
        )
    redacted = _redact_display(display)
    if redacted is None:
        partial = True
        notices.append(_notice_display_dropped(1))
    else:
        out.update(redacted)
    out["partial"] = partial
    out["notices"] = notices
    return out


__all__ = [
    "SINCE_THREAD_LAST_MSG_AT",
    "STORE_ABSENT",
    "STORE_OK",
    "STORE_UNREADABLE",
    "StoreUnreadable",
    "card_get",
    "card_ref",
    "inbox_list",
    "read_material",
    "read_materials",
    "read_next_hints",
    "read_parked_snapshot",
]
