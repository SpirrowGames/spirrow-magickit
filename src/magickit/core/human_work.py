"""スレッドに「人の作業」が残っているかを LLM で判定する、その判定の芯と置き場所。

spirrow-magickit/T-todo-board-by-remaining-human-work-llm-triage の PR1
(設計 rev.2 msg-3849、Einstein の rev.2 レビューの未解決 3 件を取り込み済み)。
画面にはまだ何もつながない。ここにあるのは次の 3 つだけ:

1. **読む範囲** (:func:`build_window`)。前回うまく判定できた位置 (cursor) より
   後の投稿を、古い順に上限まで取る。cursor は**実際に読ませた最後の投稿**まで
   しか進めない。投稿が上限より多く増えた回は、残りを次の回に回す
   (rev.2 レビュー Obj-1: 固定の直近窓だと、窓の外に落ちた依頼が以後一度も
   読まれない)。pin: ``tests/unit/test_human_work.py::test_window_never_skips_posts_beyond_the_limit``。
2. **答えの照合** (:func:`validate_answer`)。LLM の答えをそのまま信じない。
3. **置き場所** (:class:`HumanWorkStore`)。判定 1 回の結果と作業の更新を
   1 つのトランザクションで書く。読めなかった回は cursor も作業も動かさない
   (pin: ``tests/unit/test_human_work.py::test_store_ok_then_done_and_unreadable_keeps_state``)。

## 停止行は読ませない

停止リストの行は LLM の入力に**入れない** (rev.2 レビュー Obj-3 fix_cut)。停止から
来るカードは表示時に停止行から直接作り、ここの表には入らない。LLM に停止行を
見せると「直接セッションで再開する」という作業を本文の古い投稿を根拠に返せて
しまい、停止が解けても作業が表に残る。この関数群の引数に停止行の受け口が無い
こと自体がその境界。

## Lexora の経路

呼び出しはこのモジュールの外 (測定スクリプトと、後の sweeper) が行う。ティア名
``light`` / ``heavy`` で頼む。spirrow-lexora の生のモデル名 ``Qwen3.8-27B`` は
3 つの backend が名乗っているので、名前で頼むと Lexora は 404 で断る —
これは spirrow-lexora 57727e2 (2026-12-25 に読んだ) の ``config/lexora_config.yaml``
routing コメントの記述で、ここでは試験していない。応答の
``model`` は :func:`served_model_allowed` で補助的に照合する。
"""

from __future__ import annotations

import hashlib
import json
import re
from collections.abc import Iterable, Sequence
from dataclasses import dataclass, field
from datetime import UTC, datetime
from pathlib import Path

import aiosqlite

KINDS = ("merge", "deploy", "other")

#: merge の作業の ref。別リポジトリの同じ番号を区別するため owner/repo を必須にする。
PR_REF_RE = re.compile(r"^[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+#[1-9][0-9]*$")
#: deploy の作業の ref (request_id)。空白を含まない 1 語。
DEPLOY_REF_RE = re.compile(r"^[A-Za-z0-9_.:-]{4,}$")


class Unreadable(ValueError):
    """答えが照合を通らない。そのスレッドは「読めない」として前の状態を残す。"""


@dataclass(frozen=True)
class Post:
    """スレッドの投稿 1 件。``seq`` はスレッド内の順番 (0 始まり、昇順 = 時間順)。"""

    msg_id: str
    seq: int
    author: str
    body: str
    #: 投稿の時刻 (Conclair の ``timestamp``)。完了の日時の起点に使う。無ければ None。
    at: str | None = None


@dataclass(frozen=True)
class OpenItem:
    """表にある未完了の作業。"""

    item_id: int
    origin_msg_id: str
    origin_seq: int
    who: str
    where: str
    what: str
    kind: str
    ref: str | None = None


@dataclass(frozen=True)
class Window:
    """1 回の判定で LLM に読ませる範囲。"""

    posts: tuple[Post, ...]
    #: 未完了の作業の元の投稿のうち、``posts`` に入っていないもの。文脈として渡す。
    context: tuple[Post, ...]
    #: 判定が成功したら cursor をここまで進める。``posts`` が空なら None。
    advance_to: Post | None
    #: cursor より後でまだ読ませていない投稿が残っているか。
    more_pending: bool


@dataclass(frozen=True)
class NewItem:
    who: str
    where: str
    what: str
    evidence_msg_id: str
    kind: str
    ref: str | None
    #: 同じ回の範囲に依頼と完了の報告が両方あるときの完了の根拠。merge / deploy では
    #: 常に None (LLM の完了は使わず記録で判定する)。
    done_evidence_msg_id: str | None = None


@dataclass(frozen=True)
class DoneMark:
    item_id: int
    evidence_msg_id: str


@dataclass
class Verdict:
    new_items: list[NewItem] = field(default_factory=list)
    done: list[DoneMark] = field(default_factory=list)
    #: 機械的にはじいた重複 (既存の作業と同じ元の投稿・同じ文面)。
    dropped_duplicates: int = 0


def build_window(
    posts: Sequence[Post],
    *,
    cursor_seq: int | None,
    open_items: Iterable[OpenItem],
    max_posts: int,
    max_chars: int,
) -> Window:
    """cursor より後の投稿を古い順に、件数と文字数の上限まで取る。

    上限を超えた分は ``more_pending`` で知らせ、cursor は読ませた最後の投稿までしか
    進めない。1 件で ``max_chars`` を超える投稿でも、最初の 1 件は必ず入れる
    (入れないと cursor が永遠に進まない)。その本文は呼び出し側の prompt で切る。
    pin: ``tests/unit/test_human_work.py::test_window_never_skips_posts_beyond_the_limit``,
    ``tests/unit/test_human_work.py::test_window_char_cap_stops_early_but_always_takes_one``。
    """
    if max_posts < 1 or max_chars < 1:
        raise ValueError("max_posts and max_chars must be >= 1")
    ordered = sorted(posts, key=lambda p: p.seq)
    pending = [p for p in ordered if cursor_seq is None or p.seq > cursor_seq]
    taken: list[Post] = []
    used = 0
    for post in pending:
        if len(taken) >= max_posts:
            break
        if taken and used + len(post.body) > max_chars:
            break
        taken.append(post)
        used += len(post.body)
    taken_ids = {p.msg_id for p in taken}
    by_id = {p.msg_id: p for p in ordered}
    context_ids: list[str] = []
    for item in open_items:
        if item.origin_msg_id in by_id and item.origin_msg_id not in taken_ids:
            if item.origin_msg_id not in context_ids:
                context_ids.append(item.origin_msg_id)
    context = tuple(sorted((by_id[i] for i in context_ids), key=lambda p: p.seq))
    return Window(
        posts=tuple(taken),
        context=context,
        advance_to=taken[-1] if taken else None,
        more_pending=len(taken) < len(pending),
    )


def input_fingerprint(
    window: Window,
    open_items: Iterable[OpenItem],
    thread_state: tuple[str, str | None] | None = None,
) -> str:
    """LLM に渡す入力の指紋。前回成功時と同じなら呼ばずに飛ばせる。

    ``thread_state`` (スレッドの状態と ``resolved_by_msg``) を渡すと指紋に入る。投稿が
    増えずに状態だけが resolved に変わっても指紋が変わる (rev.5 advisory 3)。
    pin: ``tests/unit/test_human_work_input.py::test_state_only_change_rejudges``。
    """
    payload: dict = {
        "posts": [[p.msg_id, p.body] for p in window.posts],
        "context": [[p.msg_id, p.body] for p in window.context],
        "open": sorted(
            [i.item_id, i.origin_msg_id, i.what, i.kind, i.ref] for i in open_items
        ),
    }
    if thread_state is not None:
        payload["state"] = list(thread_state)
    raw = json.dumps(payload, ensure_ascii=False, sort_keys=True)
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()


def _norm(text: str) -> str:
    return "".join(text.split()).casefold()


def _check_ref(kind: str, ref: object) -> str | None:
    if kind == "merge":
        if not isinstance(ref, str) or not PR_REF_RE.match(ref):
            raise Unreadable(f"merge item needs ref owner/repo#n, got {ref!r}")
        return ref
    if kind == "deploy":
        if not isinstance(ref, str) or not DEPLOY_REF_RE.match(ref):
            raise Unreadable(f"deploy item needs a request_id ref, got {ref!r}")
        return ref
    if ref is None or ref == "":
        return None
    if not isinstance(ref, str):
        raise Unreadable(f"ref must be a string, got {ref!r}")
    return ref


def _text(obj: dict, key: str) -> str:
    value = obj.get(key)
    if not isinstance(value, str) or not value.strip():
        raise Unreadable(f"{key} must be a non-empty string")
    return value.strip()


def validate_answer(
    raw: str,
    *,
    window: Window,
    open_items: Sequence[OpenItem],
) -> Verdict:
    """LLM の答え (JSON 文字列) を照合する。一つでも外れれば :class:`Unreadable`。

    - 根拠の msg_id は入力 (``window.posts`` か ``window.context``) にあること。
    - 新しい作業の根拠は ``window.posts`` (今回初めて読ませた範囲) にあること。
      既存の作業と同じ元の投稿・同じ文面のものは重複としてはじく (Unreadable に
      しない)。
    - 完了の ``item_id`` は渡した未完了の作業であり、根拠はその作業の元の投稿より
      **後**の投稿であること (依頼そのものは完了の証拠にならない)。
    - merge / deploy の作業には ref が要る。それらへの LLM の完了は無視する
      (記録で判定する)。
    - 新しい作業に任意の ``done_evidence_msg_id`` (同じ回に依頼と完了がある場合)。
      照合は既存の作業の完了と同じで、依頼より後の投稿に限る。merge / deploy では
      無視して記録の判定に残す。

    pin: ``tests/unit/test_human_work.py`` の validate_answer 節
    (``test_done_with_request_itself_as_evidence_is_unreadable`` ほか)。
    """
    try:
        data = json.loads(raw)
    except (TypeError, json.JSONDecodeError) as exc:
        raise Unreadable(f"not JSON: {exc}") from exc
    if not isinstance(data, dict):
        raise Unreadable("answer must be a JSON object")
    items_raw = data.get("items", [])
    done_raw = data.get("done", [])
    if not isinstance(items_raw, list) or not isinstance(done_raw, list):
        raise Unreadable("items and done must be arrays")

    seq_of = {p.msg_id: p.seq for p in (*window.posts, *window.context)}
    fresh = {p.msg_id for p in window.posts}
    open_by_id = {i.item_id: i for i in open_items}
    existing = {(i.origin_msg_id, _norm(i.what)) for i in open_items}

    verdict = Verdict()
    seen_new: set[tuple[str, str]] = set()
    for entry in items_raw:
        if not isinstance(entry, dict):
            raise Unreadable("item must be an object")
        if "item_id" in entry:
            raise Unreadable("new items must not carry item_id")
        evidence = _text(entry, "evidence_msg_id")
        if evidence not in seq_of:
            raise Unreadable(f"item evidence {evidence} is not in the input")
        what = _text(entry, "what")
        key = (evidence, _norm(what))
        if key in existing or key in seen_new:
            verdict.dropped_duplicates += 1
            continue
        if evidence not in fresh:
            raise Unreadable(f"new item evidence {evidence} is outside the unread range")
        kind = entry.get("kind")
        if kind not in KINDS:
            raise Unreadable(f"kind must be one of {KINDS}, got {kind!r}")
        ref = _check_ref(kind, entry.get("ref"))
        done_ev = entry.get("done_evidence_msg_id")
        if done_ev is not None:
            if not isinstance(done_ev, str) or done_ev not in seq_of:
                raise Unreadable(f"done_evidence_msg_id {done_ev!r} is not in the input")
            if seq_of[done_ev] <= seq_of[evidence]:
                raise Unreadable(
                    f"done_evidence_msg_id {done_ev} is not after the request {evidence}"
                )
            if kind in ("merge", "deploy"):
                done_ev = None
        seen_new.add(key)
        verdict.new_items.append(
            NewItem(
                who=_text(entry, "who"),
                where=_text(entry, "where"),
                what=what,
                evidence_msg_id=evidence,
                kind=kind,
                ref=ref,
                done_evidence_msg_id=done_ev,
            )
        )

    seen_done: set[int] = set()
    for entry in done_raw:
        if not isinstance(entry, dict):
            raise Unreadable("done entry must be an object")
        item_id = entry.get("item_id")
        if not isinstance(item_id, int) or isinstance(item_id, bool):
            raise Unreadable(f"done item_id must be an integer, got {item_id!r}")
        if item_id not in open_by_id:
            raise Unreadable(f"done item_id {item_id} was not given as open")
        if item_id in seen_done:
            raise Unreadable(f"done item_id {item_id} given twice")
        seen_done.add(item_id)
        evidence = _text(entry, "evidence_msg_id")
        if evidence not in seq_of:
            raise Unreadable(f"done evidence {evidence} is not in the input")
        item = open_by_id[item_id]
        if seq_of[evidence] <= item.origin_seq:
            raise Unreadable(
                f"done evidence {evidence} is not after the request {item.origin_msg_id}"
            )
        if item.kind in ("merge", "deploy"):
            continue
        verdict.done.append(DoneMark(item_id=item_id, evidence_msg_id=evidence))
    return verdict


def served_model_allowed(served: object, allowed: Iterable[str]) -> bool:
    """応答の ``model`` が許したローカルのモデルか (補助の照合。事前の経路確認の代わりではない)。"""
    return isinstance(served, str) and served in set(allowed)


def _now() -> str:
    return datetime.now(UTC).isoformat().replace("+00:00", "Z")


class HumanWorkStore:
    """判定の記録 (``human_work_verdicts``) と作業 (``human_work_items``)。

    :mod:`decision_next_hints` と同じ規約: 公開メソッドの先頭で表を作り、
    magickit の同じ SQLite ファイルを使う。merge / deploy の完了状態はここに
    保存しない (表示時に PR / deploy の記録から引く)。作業の識別情報と ref は
    保存する。
    """

    def __init__(self, db_path: str) -> None:
        self.db_path = db_path
        Path(self.db_path).parent.mkdir(parents=True, exist_ok=True)

    async def _create_tables(self, conn: aiosqlite.Connection) -> None:
        await conn.execute("""
            CREATE TABLE IF NOT EXISTS human_work_verdicts (
                id             INTEGER PRIMARY KEY AUTOINCREMENT,
                project        TEXT NOT NULL,
                thread_id      TEXT NOT NULL,
                cursor_msg_id  TEXT,
                cursor_seq     INTEGER,
                input_fp       TEXT NOT NULL,
                status         TEXT NOT NULL CHECK (status IN ('ok', 'unreadable')),
                error          TEXT,
                tier           TEXT NOT NULL,
                served_model   TEXT,
                judged_at      TEXT NOT NULL
            )
        """)
        await conn.execute("""
            CREATE TABLE IF NOT EXISTS human_work_items (
                id                    INTEGER PRIMARY KEY AUTOINCREMENT,
                project               TEXT NOT NULL,
                thread_id             TEXT NOT NULL,
                verdict_id            INTEGER NOT NULL REFERENCES human_work_verdicts(id),
                origin_msg_id         TEXT NOT NULL,
                origin_seq            INTEGER NOT NULL,
                who                   TEXT NOT NULL,
                where_                TEXT NOT NULL,
                what                  TEXT NOT NULL,
                kind                  TEXT NOT NULL,
                ref                   TEXT,
                state                 TEXT NOT NULL CHECK (state IN ('open', 'done')),
                done_evidence_msg_id  TEXT,
                done_verdict_id       INTEGER,
                done_at               TEXT
            )
        """)
        await conn.commit()

    async def last_ok(self, *, project: str, thread_id: str) -> dict | None:
        """最後に成功した判定 (cursor と入力の指紋)。無ければ None。"""
        async with aiosqlite.connect(self.db_path) as conn:
            conn.row_factory = aiosqlite.Row
            await self._create_tables(conn)
            cursor = await conn.execute(
                "SELECT * FROM human_work_verdicts WHERE project = ? AND thread_id = ? "
                "AND status = 'ok' ORDER BY id DESC LIMIT 1",
                (project, thread_id),
            )
            row = await cursor.fetchone()
            return dict(row) if row else None

    async def open_items(self, *, project: str, thread_id: str) -> list[OpenItem]:
        async with aiosqlite.connect(self.db_path) as conn:
            conn.row_factory = aiosqlite.Row
            await self._create_tables(conn)
            cursor = await conn.execute(
                "SELECT * FROM human_work_items WHERE project = ? AND thread_id = ? "
                "AND state = 'open' ORDER BY id",
                (project, thread_id),
            )
            return [
                OpenItem(
                    item_id=r["id"],
                    origin_msg_id=r["origin_msg_id"],
                    origin_seq=r["origin_seq"],
                    who=r["who"],
                    where=r["where_"],
                    what=r["what"],
                    kind=r["kind"],
                    ref=r["ref"],
                )
                for r in await cursor.fetchall()
            ]

    async def threads_with_open_items(self) -> list[tuple[str, str]]:
        """未完了の作業を持つスレッド。resolve 済みでも判定の対象に残すため。"""
        async with aiosqlite.connect(self.db_path) as conn:
            await self._create_tables(conn)
            cursor = await conn.execute(
                "SELECT DISTINCT project, thread_id FROM human_work_items "
                "WHERE state = 'open' ORDER BY project, thread_id"
            )
            return [(r[0], r[1]) for r in await cursor.fetchall()]

    async def record_unreadable(
        self,
        *,
        project: str,
        thread_id: str,
        input_fp: str,
        error: str,
        tier: str,
        served_model: str | None = None,
    ) -> int:
        """読めなかった回。cursor も作業も動かさない (次の巡回でやり直す)。"""
        async with aiosqlite.connect(self.db_path) as conn:
            await self._create_tables(conn)
            cursor = await conn.execute(
                "INSERT INTO human_work_verdicts (project, thread_id, cursor_msg_id, "
                "cursor_seq, input_fp, status, error, tier, served_model, judged_at) "
                "VALUES (?, ?, NULL, NULL, ?, 'unreadable', ?, ?, ?, ?)",
                (project, thread_id, input_fp, error, tier, served_model, _now()),
            )
            await conn.commit()
            return int(cursor.lastrowid or 0)

    async def apply_ok(
        self,
        *,
        project: str,
        thread_id: str,
        window: Window,
        verdict: Verdict,
        input_fp: str,
        tier: str,
        served_model: str | None,
        keep_cursor: tuple[str | None, int | None] | None = None,
    ) -> int:
        """成功した回を 1 トランザクションで書く: 判定、新しい作業、完了。

        ``window.posts`` が空の回 (状態だけが変わった回) は ``keep_cursor`` の cursor を
        そのまま残す。完了の日時は根拠の投稿の時刻 (``Post.at``) で、無いときだけ判定の
        時刻。同じ根拠を読み直しても、済んだ作業は ``state = 'open'`` の条件で更新しない
        (rev.5 advisory 4。pin:
        ``tests/unit/test_human_work_input.py::test_done_at_is_evidence_time_and_stable``)。
        """
        seq_of = {p.msg_id: p.seq for p in (*window.posts, *window.context)}
        at_of = {p.msg_id: p.at for p in (*window.posts, *window.context)}
        now = _now()

        def done_time(msg_id: str) -> str:
            return at_of.get(msg_id) or now

        if window.advance_to is not None:
            cursor_id, cursor_seq = window.advance_to.msg_id, window.advance_to.seq
        elif keep_cursor is not None:
            cursor_id, cursor_seq = keep_cursor
        else:
            cursor_id, cursor_seq = None, None
        async with aiosqlite.connect(self.db_path) as conn:
            await self._create_tables(conn)
            try:
                await conn.execute("BEGIN")
                cursor = await conn.execute(
                    "INSERT INTO human_work_verdicts (project, thread_id, cursor_msg_id, "
                    "cursor_seq, input_fp, status, error, tier, served_model, judged_at) "
                    "VALUES (?, ?, ?, ?, ?, 'ok', NULL, ?, ?, ?)",
                    (
                        project,
                        thread_id,
                        cursor_id,
                        cursor_seq,
                        input_fp,
                        tier,
                        served_model,
                        now,
                    ),
                )
                verdict_id = int(cursor.lastrowid or 0)
                for item in verdict.new_items:
                    await conn.execute(
                        "INSERT INTO human_work_items (project, thread_id, verdict_id, "
                        "origin_msg_id, origin_seq, who, where_, what, kind, ref, state, "
                        "done_evidence_msg_id, done_verdict_id, done_at) "
                        "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                        (
                            project,
                            thread_id,
                            verdict_id,
                            item.evidence_msg_id,
                            seq_of[item.evidence_msg_id],
                            item.who,
                            item.where,
                            item.what,
                            item.kind,
                            item.ref,
                            "done" if item.done_evidence_msg_id else "open",
                            item.done_evidence_msg_id,
                            verdict_id if item.done_evidence_msg_id else None,
                            done_time(item.done_evidence_msg_id)
                            if item.done_evidence_msg_id
                            else None,
                        ),
                    )
                for mark in verdict.done:
                    await conn.execute(
                        "UPDATE human_work_items SET state = 'done', "
                        "done_evidence_msg_id = ?, done_verdict_id = ?, done_at = ? "
                        "WHERE id = ? AND project = ? AND thread_id = ? AND state = 'open'",
                        (
                            mark.evidence_msg_id,
                            verdict_id,
                            done_time(mark.evidence_msg_id),
                            mark.item_id,
                            project,
                            thread_id,
                        ),
                    )
                await conn.commit()
            except BaseException:
                await conn.rollback()
                raise
            return verdict_id


#: 投稿 1 件の本文を prompt に入れるときの上限 (文字)。``build_window`` が 1 件で
#: ``max_chars`` を超える投稿も必ず 1 件は入れるので、ここで切る。
POST_BODY_CAP = 6000

PROMPT_HEADER = """あなたはチャットのスレッドを読み、人 (Takahito) がしなければならない作業が残っているかを判定します。
人の作業とは、人が手で行う操作 (サーバーの設定変更、承認、merge、deploy の指示など) か、人が下す判断です。
AI の参加者 (Bohr / Heisenberg / Einstein など) が自分で進める作業は含めません。
ループの停止や、役割が投稿せずに終わったことだけを理由にする作業は出さないでください (停止は別の経路で扱います)。

出力は次の形の JSON だけにしてください。説明文は書かないでください。
{"items": [{"who": "...", "where": "...", "what": "1〜2 文", "evidence_msg_id": "依頼の投稿の msg_id",
            "kind": "merge|deploy|other", "ref": "owner/repo#n か deploy の request_id、other は null",
            "done_evidence_msg_id": "同じ範囲に完了の報告があればその msg_id、無ければ null"}],
 "done": [{"item_id": 未完了の作業の id, "evidence_msg_id": "完了の報告の msg_id"}]}

- items には「新しく読む投稿」の中で頼まれた、まだ一覧に無い作業だけを入れてください。
- done には、未完了の作業のうち、依頼より後の投稿で済んだと分かるものだけを入れてください。
  どの作業が済んだのか特定できない報告では、done に入れないでください。
- 根拠の msg_id は、下に示した投稿の msg_id だけを使ってください。
"""


def _render_post(post: Post) -> str:
    body = post.body
    if len(body) > POST_BODY_CAP:
        body = body[:POST_BODY_CAP] + "\n…(以下省略)"
    return f"--- {post.msg_id} · {post.author} ---\n{body}"


def build_prompt(
    window: Window,
    open_items: Sequence[OpenItem],
    thread_state: tuple[str, str | None] | None = None,
) -> str:
    """LLM に渡す prompt。停止行は入れない (モジュールの docstring 参照)。

    ``thread_state`` があれば状態の節を入れる。close したことだけでは済みにさせない
    (rev.5 msg-3986: 済みは作業ごとに投稿を根拠に判定する)。
    """
    parts = [PROMPT_HEADER]
    if thread_state is not None and thread_state[0]:
        status, resolved_by = thread_state
        line = f"## スレッドの状態\n状態: {status}"
        if resolved_by:
            line += f"（close の投稿: {resolved_by}。参照用の投稿に入っています）"
        line += (
            "\nスレッドが閉じていても、それだけを理由に作業を済みにしないでください。"
            "作業ごとに、済んだと分かる投稿がある場合だけ done に入れてください。"
        )
        parts.append(line)
    if open_items:
        parts.append("## 未完了の作業")
        for item in open_items:
            parts.append(
                f"- id={item.item_id} (依頼 {item.origin_msg_id}, kind={item.kind}): "
                f"{item.who} / {item.where} / {item.what}"
            )
    if window.context:
        parts.append("## 未完了の作業の元の投稿 (参照用。ここから新しい作業は出さない)")
        parts.extend(_render_post(p) for p in window.context)
    parts.append("## 新しく読む投稿")
    parts.extend(_render_post(p) for p in window.posts)
    return "\n\n".join(parts)
