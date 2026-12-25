"""カードの「目的」の欄を作る推論の入力と照合 (作業の判定とは別の推論)。

spirrow-magickit/T-todo-board-by-remaining-human-work-llm-triage の設計 rev.4
(msg-3938) と、その Round 6 レビュー (Einstein) の未解決 2 件を取り込む。

- 作業の判定 (:mod:`magickit.core.human_work`) とは**別の推論**にする (Obj-5-5 cut)。
  このモジュールの照合は ``goal`` と ``position`` しか読まないので、目的の答えに
  ``items`` / ``done`` を書いても作業の表には届かない
  (pin: ``tests/unit/test_human_work_purpose.py::test_purpose_answer_cannot_touch_work_items``)。
- 位置づけの対象 (:class:`Target`) は、掲載中の作業ごとに ``target_id``・保存済みの
  作業文・元の投稿の msg_id を持つ。同じ元の投稿から出た複数の作業は作業文で
  区別する (Round 6 Obj-1 fix_min)。この対応は :func:`purpose_fingerprint` にも入る
  (pin: ``tests/unit/test_human_work_purpose.py::test_fingerprint_changes_when_target_text_changes``)。
- 答えの ``position`` は、渡した対象の id と**集合が一致し、各 id が一度だけ**
  現れなければならない。欠落・重複・対象外の id は :class:`PurposeRetry`
  (Round 6 Obj-2 fix_min。pin: ``tests/unit/test_human_work_purpose.py`` の
  ``test_position_*`` 4 件)。個別の目的不明は ``"unknown": true`` で明示させる。
- 入力が上限に入らないときは推論せず「目的不明（入力不足）」にする
  (Obj-5-2 cut。pin: ``tests/unit/test_human_work_purpose.py::test_input_over_cap_is_unknown_without_prompt``)。
"""

from __future__ import annotations

import hashlib
import json
from collections.abc import Sequence
from dataclasses import asdict, dataclass, field
from datetime import UTC, datetime
from pathlib import Path

import aiosqlite

from magickit.core.human_work import Post

#: 目的の推論に渡す本文の合計の上限 (文字)。作業の判定の 1 投稿 6000 字の上限は使わない。
PURPOSE_INPUT_CAP = 60000


class PurposeRetry(ValueError):
    """目的の答えが照合を通らない (回答の破損)。同じ入力でも次の巡回でやり直す。"""


@dataclass(frozen=True)
class Target:
    """位置づけを書く対象 1 件 (掲載中の作業、または必ず載せるカード)。

    ``target_id`` は作業なら ``item:<item_id>``、必ず載せるカードなら ``msg:<末尾の msg_id>``。
    """

    target_id: str
    what: str
    origin_msg_id: str


@dataclass(frozen=True)
class PurposeInput:
    first_post: Post
    #: 裁定の候補 (作者で選んだもの。どれが裁定かは LLM が選ぶ)。全文で渡す。
    candidates: tuple[Post, ...]
    targets: tuple[Target, ...]
    #: 各対象の元の投稿 (first_post / candidates に無いもの)。
    origins: tuple[Post, ...]
    #: 親と確かめられたスレッドの最初の投稿。確かめられなければ None。
    parent_first: Post | None = None


@dataclass(frozen=True)
class Position:
    target_id: str
    text: str | None
    evidence_msg_ids: tuple[str, ...]
    unknown: bool


@dataclass
class PurposeResult:
    #: ``ok`` / ``unknown`` (正当な目的不明、入力不足を含む)。``retry`` は例外で表す。
    state: str
    goal: str | None
    goal_evidence: tuple[str, ...]
    drift: bool
    unknown: bool
    positions: list[Position] = field(default_factory=list)
    #: 入力不足で推論しなかった。
    input_insufficient: bool = False


#: 裁定の候補にする作者 (identity)。
RULING_CANDIDATE_AUTHORS = frozenset({"Fermi", "human"})


def is_ruling_candidate(author: object, role: object) -> bool:
    """この投稿を裁定の候補にするか (rev.4 Obj-5-1: 作者で選ぶのは候補まで)。

    作者が ``Fermi`` か ``human``、または role が ``human`` の投稿。実データでは人の投稿は
    ``author="human"`` で、``role`` は空 (None) だった (spirrow-prismind
    T-prismind-forward-caller-user の msg-338 など。2026-12-25 に chatroom の読み取り tool で
    読んだ) ので、role だけでは拾えない。
    pin: ``tests/unit/test_human_work_purpose.py::test_ruling_candidate_by_author_or_role``。
    """
    return author in RULING_CANDIDATE_AUTHORS or role == "human"


def _posts_of(inp: PurposeInput) -> list[Post]:
    seen: dict[str, Post] = {}
    for p in (inp.first_post, *inp.candidates, *inp.origins):
        seen.setdefault(p.msg_id, p)
    if inp.parent_first is not None:
        seen.setdefault(inp.parent_first.msg_id, inp.parent_first)
    return list(seen.values())


def input_size(inp: PurposeInput) -> int:
    return sum(len(p.body) for p in _posts_of(inp)) + sum(len(t.what) for t in inp.targets)


def purpose_fingerprint(inp: PurposeInput) -> str:
    """目的の入力の指紋。作業の判定の指紋とは別に持つ。対象の id・作業文・元の投稿の対応を含む。"""
    payload = {
        "posts": [[p.msg_id, p.body] for p in _posts_of(inp)],
        "targets": sorted([t.target_id, t.what, t.origin_msg_id] for t in inp.targets),
    }
    raw = json.dumps(payload, ensure_ascii=False, sort_keys=True)
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()


def indistinguishable_targets(targets: Sequence[Target]) -> set[str]:
    """同じ元の投稿・同じ作業文 (空白と大小を無視) で区別できない対象の id (Round 6 Obj-1 fix_cut)。"""
    groups: dict[tuple[str, str], list[str]] = {}
    for t in targets:
        key = (t.origin_msg_id, "".join(t.what.split()).casefold())
        groups.setdefault(key, []).append(t.target_id)
    return {tid for ids in groups.values() if len(ids) > 1 for tid in ids}


def insufficient_result(inp: PurposeInput) -> PurposeResult:
    return PurposeResult(
        state="unknown",
        goal=None,
        goal_evidence=(),
        drift=False,
        unknown=True,
        positions=[
            Position(target_id=t.target_id, text=None, evidence_msg_ids=(), unknown=True)
            for t in inp.targets
        ],
        input_insufficient=True,
    )


PURPOSE_HEADER = """あなたはチャットのスレッドを読み、カードの一番上に出す「目的」を書きます。
- goal: 終わると何ができるようになるか、何が困らなくなるか。2〜3 文、日本語、内部の用語を使わない。
  スレッドの最初の投稿と、裁定の投稿から書く。直前の投稿からは書かない。
- position: 対象ごとに、その作業や判断が goal の中のどこに当たるか。1〜2 文。
- 裁定の候補のうち、実際に裁定 (人や Fermi が方針を決めた投稿) であるものだけを根拠に使う。
  整理や連絡だけの投稿は裁定ではない。
- 最初の目的と、いまやっていることがずれていれば drift を true にする。
- 読み取れないときは推測で埋めず、unknown を true にする (goal でも position でも)。
- position は、下の「対象」のすべての id をちょうど一度ずつ返す。
JSON だけを返す:
{"goal": {"text": str|null, "evidence_msg_ids": [str], "unknown": bool, "drift": bool},
 "position": [{"target_id": str, "text": str|null, "evidence_msg_ids": [str], "unknown": bool}]}
"""


def _render(post: Post, label: str) -> str:
    return f"--- {label} {post.msg_id} (author: {post.author}) ---\n{post.body}"


def build_purpose_prompt(inp: PurposeInput) -> str | None:
    """目的の推論の入力。上限を超えるときは None (呼ばずに :func:`insufficient_result`)。"""
    if input_size(inp) > PURPOSE_INPUT_CAP:
        return None
    parts = [PURPOSE_HEADER, _render(inp.first_post, "最初の投稿")]
    if inp.parent_first is not None:
        parts.append(_render(inp.parent_first, "親スレッドの最初の投稿"))
    for p in inp.candidates:
        parts.append(_render(p, "裁定の候補"))
    for p in inp.origins:
        parts.append(_render(p, "作業の元の投稿"))
    parts.append("=== 対象 ===")
    for t in inp.targets:
        parts.append(f"- target_id={t.target_id} 元の投稿={t.origin_msg_id} 作業: {t.what}")
    return "\n\n".join(parts)


def _ids(obj: dict, key: str) -> tuple[str, ...]:
    raw = obj.get(key, [])
    if not isinstance(raw, list) or not all(isinstance(x, str) for x in raw):
        raise PurposeRetry(f"{key} must be an array of strings")
    return tuple(raw)


def validate_purpose(raw: str, *, inp: PurposeInput) -> PurposeResult:
    """目的の答えを照合する。外れれば :class:`PurposeRetry`。

    - goal の根拠は、最初の投稿か裁定の候補のどれか (親の最初の投稿は文脈だけ)。
    - position は対象の id と集合が一致し、各 id が一度だけ。
    - 各 position の根拠は、その対象の元の投稿か裁定の候補のどれか。
    - unknown でない goal / position には文と根拠が要る。
    - 区別できない対象 (:func:`indistinguishable_targets`) の位置づけは目的不明にする。
    """
    try:
        data = json.loads(raw)
    except (TypeError, json.JSONDecodeError) as exc:
        raise PurposeRetry(f"not JSON: {exc}") from exc
    if not isinstance(data, dict):
        raise PurposeRetry("answer must be a JSON object")
    goal = data.get("goal")
    pos_raw = data.get("position")
    if not isinstance(goal, dict) or not isinstance(pos_raw, list):
        raise PurposeRetry("goal must be an object and position an array")

    candidate_ids = {p.msg_id for p in inp.candidates}
    goal_allowed = candidate_ids | {inp.first_post.msg_id}
    goal_unknown = goal.get("unknown") is True
    drift = goal.get("drift") is True
    goal_ev = _ids(goal, "evidence_msg_ids")
    goal_text = goal.get("text")
    if not goal_unknown:
        if not isinstance(goal_text, str) or not goal_text.strip() or not goal_ev:
            raise PurposeRetry("goal needs text and evidence unless unknown")
    if any(e not in goal_allowed for e in goal_ev):
        raise PurposeRetry("goal evidence must be the first post or a ruling candidate")

    by_id = {t.target_id: t for t in inp.targets}
    seen: set[str] = set()
    blurred = indistinguishable_targets(inp.targets)
    positions: list[Position] = []
    for entry in pos_raw:
        if not isinstance(entry, dict):
            raise PurposeRetry("position entries must be objects")
        tid = entry.get("target_id")
        if not isinstance(tid, str) or tid not in by_id:
            raise PurposeRetry(f"position for unknown target {tid!r}")
        if tid in seen:
            raise PurposeRetry(f"position for {tid} appears twice")
        seen.add(tid)
        unknown = entry.get("unknown") is True
        ev = _ids(entry, "evidence_msg_ids")
        text = entry.get("text")
        allowed = candidate_ids | {by_id[tid].origin_msg_id}
        if not unknown:
            if not isinstance(text, str) or not text.strip() or not ev:
                raise PurposeRetry(f"position {tid} needs text and evidence unless unknown")
        if any(e not in allowed for e in ev):
            raise PurposeRetry(f"position {tid} evidence must be its origin or a ruling candidate")
        if tid in blurred or unknown:
            positions.append(Position(target_id=tid, text=None, evidence_msg_ids=(), unknown=True))
        else:
            positions.append(Position(target_id=tid, text=text, evidence_msg_ids=ev, unknown=False))
    if seen != set(by_id):
        raise PurposeRetry(f"position missing for {sorted(set(by_id) - seen)}")

    any_unknown = goal_unknown or any(p.unknown for p in positions)
    return PurposeResult(
        state="unknown" if any_unknown else "ok",
        goal=None if goal_unknown else goal_text,
        goal_evidence=() if goal_unknown else goal_ev,
        drift=drift,
        unknown=goal_unknown,
        positions=positions,
    )


def should_run(last: dict | None, fingerprint: str) -> bool:
    """この巡回で目的の推論をするか (Obj-5-6)。

    前回と入力が違えば必ず。同じでも前回が ``retry`` ならやり直す。``ok`` と
    ``unknown`` (正当な目的不明) は同じ入力なら飛ばす。
    pin: ``tests/unit/test_human_work_purpose.py::test_store_retry_reruns_on_same_input``。
    """
    if last is None or last["input_fp"] != fingerprint:
        return True
    return last["state"] == "retry"


class PurposeStore:
    """目的の判定の記録 (``human_work_purposes``)。作業の判定の表とは別に持つ。"""

    def __init__(self, db_path: str) -> None:
        self.db_path = db_path
        Path(self.db_path).parent.mkdir(parents=True, exist_ok=True)

    async def _create(self, conn: aiosqlite.Connection) -> None:
        await conn.execute("""
            CREATE TABLE IF NOT EXISTS human_work_purposes (
                id          INTEGER PRIMARY KEY AUTOINCREMENT,
                project     TEXT NOT NULL,
                thread_id   TEXT NOT NULL,
                input_fp    TEXT NOT NULL,
                state       TEXT NOT NULL CHECK (state IN ('ok', 'unknown', 'retry')),
                result_json TEXT,
                error       TEXT,
                judged_at   TEXT NOT NULL
            )
        """)
        await conn.commit()

    async def last(self, *, project: str, thread_id: str) -> dict | None:
        async with aiosqlite.connect(self.db_path) as conn:
            conn.row_factory = aiosqlite.Row
            await self._create(conn)
            cur = await conn.execute(
                "SELECT * FROM human_work_purposes WHERE project=? AND thread_id=? "
                "ORDER BY id DESC LIMIT 1",
                (project, thread_id),
            )
            row = await cur.fetchone()
            return dict(row) if row else None

    async def record(
        self,
        *,
        project: str,
        thread_id: str,
        input_fp: str,
        result: PurposeResult | None,
        error: str | None = None,
    ) -> None:
        """``result`` が None なら ``retry`` (回答の破損) として ``error`` を残す。"""
        state = "retry" if result is None else result.state
        payload = None if result is None else json.dumps(asdict(result), ensure_ascii=False)
        async with aiosqlite.connect(self.db_path) as conn:
            await self._create(conn)
            await conn.execute(
                "INSERT INTO human_work_purposes "
                "(project, thread_id, input_fp, state, result_json, error, judged_at) "
                "VALUES (?, ?, ?, ?, ?, ?, ?)",
                (project, thread_id, input_fp, state, payload, error,
                 datetime.now(UTC).isoformat()),
            )
            await conn.commit()
