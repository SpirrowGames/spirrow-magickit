"""判例のヒントを決定カードに載せる — 照合の規則 (純粋な関数) と照合結果の置き場所.

thread: spirrow-magickit ``T-precedent-hints-on-decision-cards``
(Fermi 起票 msg-2654、Bohr 設計 v2 msg-2682 / v3 msg-2684 / v4 msg-2686 /
v5 msg-2688、Einstein の go)。

判例の正本は 12-08 の判例 DB (:mod:`magickit.core.discretion_precedents`)。
ここは Lexora の応答を**信用せずに照合し**、カードに出す提案を決める規則だけを
持つ。Lexora を呼ぶのも画面に出すのも :mod:`magickit.web.decision_precedent_hints`。

## 照合するかどうか (設計 v4 B)

:func:`classify_card` が次の順で決める。

1. 材料に ``human_stop`` がある → 照合しない。定型文の表を見る。
2. head が規則 1 (``next_human``) を満たさない → 照合しない。定型文の表を見る。
3. ``next_human`` で ``r == operator_work`` → 照合する。根拠は ``no_human_task`` だけ。
4. ``next_human`` で ``r`` が ``human_gate`` / ``unrecorded`` → 照合する。根拠は ``no_ask`` だけ。
5. ``next_human`` でそれ以外の ``r`` → 照合しない。判例は参考としても出さない。

## 提案

- ラジオは常に「自由記述のみ」(実質的な選択肢は判例から選ばない、設計 v3 Obj-2-2)。
- 下書きは決まった文面 (:func:`draft_body`)。LLM には書かせない。
- ``ask`` が 1 件でも当たるか、``ask`` の応答が欠ける・重複する・形が不正・
  ``applies=true`` なのに引用の検証で落ちる → 提案しない (参考の表示だけ)。
"""

from __future__ import annotations

import hashlib
import json
import re
import unicodedata
from dataclasses import dataclass, field
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import aiosqlite

from magickit.core.discretion_precedents import (
    KIND_ASK,
    KIND_NO_ASK,
    KIND_NO_HUMAN_TASK,
)
from magickit.utils.logging import get_logger

logger = get_logger(__name__)

# ---------------------------------------------------------------------------
# カードの分類 (設計 v4 B)
# ---------------------------------------------------------------------------

#: 照合しない。定型文の表を見る (順 1・2)。
GATE_TEMPLATE = "template"
#: 照合する。根拠は ``no_human_task`` だけ (順 3)。
GATE_MATCH_OPERATOR_WORK = "match_operator_work"
#: 照合する。根拠は ``no_ask`` だけ (順 4)。
GATE_MATCH_DECISION = "match_decision"
#: 照合もしない、定型文も出さない (順 5)。
GATE_NONE = "none"

#: 順 4 の「通常の判断依頼の値」(設計 v4 B)。
DECISION_ROUTES: frozenset[str] = frozenset({"human_gate", "unrecorded"})
ROUTE_OPERATOR_WORK = "operator_work"
ROUTE_ABSENT_NEXT = "absent_next"

#: mindwire #684 の ``human_stop`` の値 (T-human-stop-classification-for-
#: decision-material の取り決め)。
HUMAN_STOP_ALREADY_REVIEWED = "already_reviewed"
HUMAN_STOP_GUARD_I = "guard_i_redirect"

#: 根拠にできる kind (カードの種類ごと)。
BASIS_KIND_BY_GATE: dict[str, str] = {
    GATE_MATCH_OPERATOR_WORK: KIND_NO_HUMAN_TASK,
    GATE_MATCH_DECISION: KIND_NO_ASK,
}

TEMPLATE_R6 = "r6_already_reviewed"
TEMPLATE_ABSENT_NEXT = "absent_next"

_PR_REF_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]*/[A-Za-z0-9][A-Za-z0-9._-]*#[1-9][0-9]*$")

#: ``absent_next`` の定型文 (Fermi msg-2654 の表)。
ABSENT_NEXT_BODY = "承認済みの手順どおり継続。待機中の投稿にも NEXT を付ける"


def classify_card(*, human_stop: Any, next_human: bool, route: str) -> str:
    """照合するかどうか (設計 v4 B の順 1〜5)。

    ``route`` は :func:`magickit.web.escalation_labels._route_from_head` の値
    (規則 2〜7)。``next_human`` は head が規則 1 を満たすか。

    Pinned by ``tests/unit/test_decision_precedent_hints.py::test_classify_card_order``.
    """
    if human_stop is not None:
        return GATE_TEMPLATE
    if not next_human:
        return GATE_TEMPLATE
    if route == ROUTE_OPERATOR_WORK:
        return GATE_MATCH_OPERATOR_WORK
    if route in DECISION_ROUTES:
        return GATE_MATCH_DECISION
    return GATE_NONE


@dataclass(frozen=True)
class Template:
    """仕組みの停止に出す定型文。宛先 ``""`` は「宛先を送らない」。"""

    route: str
    body: str
    target: str


def template_for(
    *,
    human_stop: Any,
    human_stop_pr_ref: Any,
    next_human: bool,
    route: str,
    head_author: str,
    participant_choices: list[str],
    system_authors: frozenset[str],
) -> Template | None:
    """定型文 (設計 v3 C / v4)。必要な値が欠けるか矛盾すれば ``None``。

    - R6: ``human_stop=already_reviewed`` と形式が正しい ``human_stop_pr_ref``
      → ``NEXT: pr-review <pr_ref>``、宛先は空。
    - ``absent_next``: ``human_stop`` が無く、規則 1 を満たさず、規則 5 で
      ``absent_next`` に決まり、head の作者が参加者の選択肢にあってシステムの
      作者でない → 決まった文面、宛先は head の作者。
    - guard (i) と、それ以外は出さない。

    Pinned by ``tests/unit/test_decision_precedent_hints.py::test_template_table``.
    """
    if human_stop is not None:
        if human_stop != HUMAN_STOP_ALREADY_REVIEWED:
            return None
        if route == ROUTE_ABSENT_NEXT:
            return None  # 矛盾 (設計 v2 B の例)
        if not isinstance(human_stop_pr_ref, str) or not _PR_REF_RE.match(human_stop_pr_ref):
            return None
        return Template(route=TEMPLATE_R6, body=f"NEXT: pr-review {human_stop_pr_ref}", target="")
    if next_human or route != ROUTE_ABSENT_NEXT:
        return None
    author = (head_author or "").strip()
    if not author or author.casefold() in system_authors:
        return None
    if author not in participant_choices:
        return None
    return Template(route=TEMPLATE_ABSENT_NEXT, body=ABSENT_NEXT_BODY, target=author)


# ---------------------------------------------------------------------------
# Lexora の応答の照合 (設計 v2 B の検証 1〜3、v3 の完全性)
# ---------------------------------------------------------------------------


def norm_text(text: str) -> str:
    """NFC にして空白の並びを 1 つの空白にまとめ、前後を除く (引用の照合用)。"""
    return " ".join(unicodedata.normalize("NFC", text).split())


def quote_sources(precedent: dict[str, Any]) -> list[str]:
    """引用の照合先 = ``principle`` と ``applies_when`` の各要素 (設計 v2 B 検証 3)。

    ``does_not_apply_when`` は入れない ∴ 除外条件にしか一致しない引用は落ちる。
    """
    out = [str(precedent.get("principle") or "")]
    out.extend(str(v) for v in precedent.get("applies_when") or [])
    return [norm_text(s) for s in out if s]


def quote_ok(quote: Any, precedent: dict[str, Any]) -> bool:
    if not isinstance(quote, str):
        return False
    q = norm_text(quote)
    if not q:
        return False
    return any(q in src for src in quote_sources(precedent))


def _key(pid: Any, version: Any) -> str:
    return f"{pid}@{version}"


@dataclass(frozen=True)
class Match:
    """検証を通った 1 件 (当たった判例)。"""

    precedent_id: str
    version: int
    kind: str
    quote: str
    source_msg: str | None = None

    def ref(self) -> str:
        return _key(self.precedent_id, self.version)

    def to_json(self) -> dict[str, Any]:
        return {
            "precedent_id": self.precedent_id,
            "version": self.version,
            "kind": self.kind,
            "quote": self.quote,
            "source_msg": self.source_msg,
        }

    @classmethod
    def from_json(cls, d: dict[str, Any]) -> Match:
        return cls(
            precedent_id=str(d["precedent_id"]),
            version=int(d["version"]),
            kind=str(d["kind"]),
            quote=str(d["quote"]),
            source_msg=d.get("source_msg"),
        )


@dataclass(frozen=True)
class Verified:
    """照合の結果。``ask_broken`` は ``ask`` の判定ができなかったこと。"""

    matches: tuple[Match, ...] = ()
    ask_broken: bool = False
    error: str | None = None

    def to_json(self) -> dict[str, Any]:
        return {
            "matches": [m.to_json() for m in self.matches],
            "ask_broken": self.ask_broken,
            "error": self.error,
        }

    @classmethod
    def from_json(cls, d: dict[str, Any]) -> Verified:
        return cls(
            matches=tuple(Match.from_json(m) for m in d.get("matches") or []),
            ask_broken=bool(d.get("ask_broken")),
            error=d.get("error"),
        )


def _source_msg(p: dict[str, Any]) -> str | None:
    pr, th, mid = p.get("source_project"), p.get("source_thread_id"), p.get("source_msg_id")
    if pr and th and mid:
        return f"{pr}/{th}#{mid}"
    return None


MALFORMED_RESPONSE = "malformed_response"

_REQUIRED_FIELDS = ("precedent_id", "version", "applies", "excluded_by", "quote")


def _element_key(el: dict[str, Any]) -> str | None:
    """要素の ``precedent_id@version``。型が厳密に合わなければ ``None``。

    ``precedent_id`` は str、``version`` は int (bool は不可) に限る。
    ``"1"`` のような文字列の版は、入力の判例と照合しない (その判例は
    「要素が無い」扱いになり、``ask`` なら ``ask_broken``)。
    Pinned by ``tests/unit/test_decision_precedent_hints.py::test_verify_ask_with_string_version_or_missing_field_is_broken``.
    """
    pid, ver = el.get("precedent_id"), el.get("version")
    if not isinstance(pid, str) or isinstance(ver, bool) or not isinstance(ver, int):
        return None
    return _key(pid, ver)


def _well_formed(el: Any, precedent: dict[str, Any]) -> bool:
    if not isinstance(el, dict):
        return False
    # 欄はちょうど 5 つ (応答の型の additionalProperties=false と同じ)。
    # Pinned by tests/unit/test_decision_precedent_hints.py::test_verify_ask_with_extra_field_is_broken.
    if set(el) != set(_REQUIRED_FIELDS):
        return False
    if not isinstance(el["applies"], bool):
        return False
    ex = el["excluded_by"]
    if ex is not None:
        if isinstance(ex, bool) or not isinstance(ex, int):
            return False
        if not 0 <= ex < len(precedent.get("does_not_apply_when") or []):
            return False
        # 当たる (applies=true) のに除外条件も挙げるのは矛盾。形の崩れとして扱う。
        if el["applies"] is True:
            return False
    return isinstance(el["quote"], str)


def verify_response(payload: Any, precedents: list[dict[str, Any]]) -> Verified:
    """Lexora の応答 (``{"results": [...]}``) を判例の集合と突き合わせる。

    - 外側は欄がちょうど ``results`` (配列) の object であること。それ以外
      (余分な欄を含む) は ``MALFORMED_RESPONSE`` (PR #179 gate round 3 Obj-3-2)。
    - 入力に無い ``precedent_id@version`` の要素は捨てる。id は str、版は
      int で厳密に照合する。
    - 入力した判例ごとに要素がちょうど 1 つで、形が正しいことを求める。
      欄がちょうど ``precedent_id``/``version``/``applies``/``excluded_by``/
      ``quote`` でない要素 (欠ける・余分がある) や、``applies=true`` と非 null の
      ``excluded_by`` が並ぶ要素は形の崩れ。
      ``ask`` でこれが崩れるか、``applies=true`` なのに引用の検証で落ちれば
      ``ask_broken``。``ask`` 以外は、その要素だけを捨てる。
    - 採用するのは ``applies is True``、``excluded_by is None``、引用が
      照合先 (:func:`quote_sources`) に部分一致する要素だけ。

    Pinned by ``tests/unit/test_decision_precedent_hints.py::test_verify_ask_broken_suppresses``.
    """
    by_key = {_key(p["precedent_id"], p["version"]): p for p in precedents}
    results = (
        payload.get("results")
        if isinstance(payload, dict) and set(payload) == {"results"}
        else None
    )
    if not isinstance(results, list):
        # 外側の形が崩れている (JSON が無い・欄がちょうど results でない・
        # results が配列でない) のは照合の失敗。
        # 「どれも当たらない」と区別し、置かずに次に開いたとき聞き直す。
        # Pinned by tests/unit/test_decision_precedent_hints.py::test_verify_garbage_payload.
        return Verified(error=MALFORMED_RESPONSE)
    seen: dict[str, list[Any]] = {}
    for el in results:
        if not isinstance(el, dict):
            continue
        k = _element_key(el)
        if k is not None and k in by_key:
            seen.setdefault(k, []).append(el)
    matches: list[Match] = []
    ask_broken = False
    for k, p in by_key.items():
        els = seen.get(k) or []
        is_ask = p.get("kind") == KIND_ASK
        if len(els) != 1 or not _well_formed(els[0], p):
            if is_ask:
                ask_broken = True
            continue
        el = els[0]
        if el["applies"] is not True or el.get("excluded_by") is not None:
            continue
        if not quote_ok(el["quote"], p):
            if is_ask:
                ask_broken = True
            continue
        matches.append(
            Match(
                precedent_id=str(p["precedent_id"]),
                version=int(p["version"]),
                kind=str(p["kind"]),
                quote=norm_text(el["quote"]),
                source_msg=_source_msg(p),
            )
        )
    matches.sort(key=lambda m: m.precedent_id)
    return Verified(matches=tuple(matches), ask_broken=ask_broken)


# ---------------------------------------------------------------------------
# 提案 (設計 v3 B「提案を出すかどうか」/ C)
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class Decision:
    """カードに出すもの。``basis`` が空なら提案しない (参考だけ)。"""

    basis: tuple[Match, ...] = ()
    reference: tuple[Match, ...] = ()
    basis_kind: str | None = None

    @property
    def proposes(self) -> bool:
        return bool(self.basis)


def decide(verified: Verified, gate: str) -> Decision:
    """照合の結果とカードの分類から、根拠と参考を分ける。

    - 照合しないカード → 何も出さない (順 5 は参考も出さない)。
    - ``ask`` が当たる / ``ask_broken`` → 全部参考。
    - それ以外 → カードの種類に合う kind が根拠、残りは参考。

    Pinned by ``tests/unit/test_decision_precedent_hints.py::test_decide_kind_must_match_card``.
    """
    basis_kind = BASIS_KIND_BY_GATE.get(gate)
    if basis_kind is None:
        return Decision()
    ms = tuple(sorted(verified.matches, key=lambda m: m.precedent_id))
    if verified.ask_broken or any(m.kind == KIND_ASK for m in ms):
        return Decision(reference=ms)
    basis = tuple(m for m in ms if m.kind == basis_kind)
    reference = tuple(m for m in ms if m.kind != basis_kind)
    return Decision(basis=basis, reference=reference, basis_kind=basis_kind if basis else None)


def draft_body(basis_kind: str, basis: tuple[Match, ...]) -> str:
    """決まった文面の下書き (設計 v3 C の表)。"""
    refs = ", ".join(m.ref() for m in basis)
    if basis_kind == KIND_NO_HUMAN_TASK:
        return f"判例 {refs} により、この作業は人手で行う必要はない。担当が実施して進める。"
    return f"判例 {refs} により、この件は担当の判断で決めて進めてよい。"


def norm_body(text: str) -> str:
    """送信本文の比較用の正規化 (``as_suggested`` / ``changed``)。"""
    lines = unicodedata.normalize("NFC", text or "").replace("\r\n", "\n").split("\n")
    return "\n".join(line.rstrip() for line in lines).strip()


def canonical(obj: Any) -> str:
    return json.dumps(obj, ensure_ascii=False, sort_keys=True, separators=(",", ":"))


def plan_hash(plan: dict[str, Any]) -> str:
    """送信計画の hash (設計 v2 D)。"""
    return hashlib.sha256(canonical(plan).encode("utf-8")).hexdigest()


def make_plan(
    *,
    project: str,
    thread_id: str,
    head_msg_id: str,
    material_fp: str,
    precedents_hash: str,
    option_id: str,
    target: str,
    body: str,
) -> dict[str, Any]:
    return {
        "project": project,
        "thread_id": thread_id,
        "head_msg_id": head_msg_id,
        "material_fp": material_fp,
        "precedents_hash": precedents_hash,
        "option_id": option_id,
        "target": target,
        "body": norm_body(body),
    }


def proposal_id(plan: dict[str, Any], basis_refs: list[str]) -> str:
    """ヒントのキー・根拠の集合・送信計画から作る識別子 (設計 v3 C)。

    ヒントのキーは ``plan`` に含まれる。根拠は ID@version を昇順で入れる。
    """
    payload = {"plan": plan, "basis": sorted(basis_refs)}
    return "pp1:" + hashlib.sha256(canonical(payload).encode("utf-8")).hexdigest()[:40]


# ---------------------------------------------------------------------------
# 照合結果の置き場所 (設計 v2 B のキャッシュ)
# ---------------------------------------------------------------------------


@dataclass
class StoredHints:
    verified: Verified
    tier: str
    generated_at: str
    extra: dict[str, Any] = field(default_factory=dict)


class DecisionPrecedentHintStore:
    """``(project, thread_id, head_msg_id, material_fp, precedents_hash)`` ごとに 1 行。

    読むときは今のキーと完全に一致する行しか使わない ∴ 古いタスクが後から
    自分のキーで書いても画面には出ない (設計 v2 B のキャッシュ)。同じ SQLite
    ファイルを使い、公開メソッドの先頭で ``_create_tables`` を呼ぶ
    (:mod:`magickit.core.decision_next_hints` と同じ規約)。
    """

    def __init__(self, db_path: str) -> None:
        self.db_path = db_path
        Path(db_path).parent.mkdir(parents=True, exist_ok=True)

    async def _create_tables(self, conn: aiosqlite.Connection) -> None:
        await conn.execute(
            """
            CREATE TABLE IF NOT EXISTS decision_precedent_hints (
                project          TEXT NOT NULL,
                thread_id        TEXT NOT NULL,
                head_msg_id      TEXT NOT NULL,
                material_fp      TEXT NOT NULL,
                precedents_hash  TEXT NOT NULL,
                result_json      TEXT NOT NULL,
                tier             TEXT NOT NULL,
                generated_at     TEXT NOT NULL,
                PRIMARY KEY (project, thread_id, head_msg_id, material_fp, precedents_hash)
            )
            """
        )
        await conn.commit()

    async def put(
        self,
        *,
        project: str,
        thread_id: str,
        head_msg_id: str,
        material_fp: str,
        precedents_hash: str,
        verified: Verified,
        tier: str,
    ) -> None:
        async with aiosqlite.connect(self.db_path) as conn:
            await self._create_tables(conn)
            await conn.execute(
                "INSERT OR REPLACE INTO decision_precedent_hints "
                "(project, thread_id, head_msg_id, material_fp, precedents_hash, "
                " result_json, tier, generated_at) VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
                (
                    project,
                    thread_id,
                    head_msg_id,
                    material_fp,
                    precedents_hash,
                    canonical(verified.to_json()),
                    tier,
                    datetime.now(UTC).isoformat(),
                ),
            )
            await conn.commit()

    async def get(
        self,
        *,
        project: str,
        thread_id: str,
        head_msg_id: str,
        material_fp: str,
        precedents_hash: str,
    ) -> StoredHints | None:
        async with aiosqlite.connect(self.db_path) as conn:
            conn.row_factory = aiosqlite.Row
            await self._create_tables(conn)
            cursor = await conn.execute(
                "SELECT result_json, tier, generated_at FROM decision_precedent_hints "
                "WHERE project = ? AND thread_id = ? AND head_msg_id = ? "
                "AND material_fp = ? AND precedents_hash = ?",
                (project, thread_id, head_msg_id, material_fp, precedents_hash),
            )
            row = await cursor.fetchone()
        if row is None:
            return None
        return StoredHints(
            verified=Verified.from_json(json.loads(row["result_json"])),
            tier=row["tier"],
            generated_at=row["generated_at"],
        )



# ---------------------------------------------------------------------------
# 送信権 (設計 v4「送信権の状態」、v5 で外部投稿の後の失敗を unknown に統一)
# ---------------------------------------------------------------------------

CLAIM_PENDING = "pending"
CLAIM_UNKNOWN = "unknown"
CLAIM_SENT = "sent"
#: 提案のボタンも一括の対象も出さない状態 (自動では戻さない)。
CLAIM_BLOCKING: frozenset[str] = frozenset({CLAIM_PENDING, CLAIM_UNKNOWN})

OUTCOME_AS_SUGGESTED = "as_suggested"
OUTCOME_CHANGED = "changed"


class DecisionProposalClaimStore:
    """``decision_proposal_send_claims`` — 同じ head につき提案の送信は 1 回だけ。

    - :meth:`claim` は ``state=pending`` の行を INSERT して**コミットしてから**
      返す。``UNIQUE(project, thread_id, head_msg_id)`` が衝突すれば ``False``
      (``already_claimed``)。同時の 2 つの取得で通るのは片方だけ
      (``tests/unit/test_decision_precedent_hints.py::test_claim_concurrent_only_one_wins``)。
    - :meth:`release` は ``pending`` の行だけを消す。呼ぶのは
      ``adapter.post_message`` を呼ぶ**前**に確実に拒否されたときだけ。
    - :meth:`mark_unknown` は ``adapter.post_message`` を呼んだ後に成功しなかった
      とき。:meth:`mark_sent` は成功の記録を 1 回の UPDATE で書く。
    - ``pending`` / ``unknown`` を自動で戻す処理は持たない。
    """

    def __init__(self, db_path: str) -> None:
        self.db_path = db_path
        Path(db_path).parent.mkdir(parents=True, exist_ok=True)

    async def _create_tables(self, conn: aiosqlite.Connection) -> None:
        await conn.execute(
            """
            CREATE TABLE IF NOT EXISTS decision_proposal_send_claims (
                project      TEXT NOT NULL,
                thread_id    TEXT NOT NULL,
                head_msg_id  TEXT NOT NULL,
                proposal_id  TEXT NOT NULL,
                subject      TEXT NOT NULL,
                plan_hash    TEXT NOT NULL,
                state        TEXT NOT NULL,
                msg_id       TEXT,
                outcome      TEXT,
                claimed_at   TEXT NOT NULL,
                settled_at   TEXT,
                UNIQUE (project, thread_id, head_msg_id)
            )
            """
        )
        await conn.commit()

    async def claim(
        self,
        *,
        project: str,
        thread_id: str,
        head_msg_id: str,
        proposal_id: str,
        subject: str,
        plan_hash: str,
    ) -> bool:
        async with aiosqlite.connect(self.db_path) as conn:
            await self._create_tables(conn)
            try:
                await conn.execute(
                    "INSERT INTO decision_proposal_send_claims "
                    "(project, thread_id, head_msg_id, proposal_id, subject, plan_hash, "
                    " state, claimed_at) VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
                    (
                        project, thread_id, head_msg_id, proposal_id, subject, plan_hash,
                        CLAIM_PENDING, datetime.now(UTC).isoformat(),
                    ),
                )
                await conn.commit()
            except aiosqlite.IntegrityError:
                return False
        return True

    async def _update(self, sql: str, params: tuple[Any, ...]) -> int:
        async with aiosqlite.connect(self.db_path) as conn:
            await self._create_tables(conn)
            cursor = await conn.execute(sql, params)
            await conn.commit()
            return cursor.rowcount

    async def release(self, *, project: str, thread_id: str, head_msg_id: str) -> None:
        await self._update(
            "DELETE FROM decision_proposal_send_claims WHERE project = ? AND thread_id = ? "
            "AND head_msg_id = ? AND state = ?",
            (project, thread_id, head_msg_id, CLAIM_PENDING),
        )

    async def set_subject(
        self, *, project: str, thread_id: str, head_msg_id: str, subject: str
    ) -> None:
        """集計の区分 (``template:<route>`` / ``precedent:<kind>``) を書く。"""
        await self._update(
            "UPDATE decision_proposal_send_claims SET subject = ? WHERE project = ? "
            "AND thread_id = ? AND head_msg_id = ? AND state = ?",
            (subject, project, thread_id, head_msg_id, CLAIM_PENDING),
        )

    async def mark_unknown(self, *, project: str, thread_id: str, head_msg_id: str) -> None:
        await self._update(
            "UPDATE decision_proposal_send_claims SET state = ?, settled_at = ? "
            "WHERE project = ? AND thread_id = ? AND head_msg_id = ? AND state = ?",
            (CLAIM_UNKNOWN, datetime.now(UTC).isoformat(), project, thread_id, head_msg_id,
             CLAIM_PENDING),
        )

    async def mark_sent(
        self, *, project: str, thread_id: str, head_msg_id: str, msg_id: str, outcome: str
    ) -> None:
        """成功の記録 = 1 回の UPDATE (設計 v4 Obj-3-4)。"""
        await self._update(
            "UPDATE decision_proposal_send_claims SET state = ?, msg_id = ?, outcome = ?, "
            "settled_at = ? WHERE project = ? AND thread_id = ? AND head_msg_id = ? "
            "AND state = ?",
            (CLAIM_SENT, msg_id, outcome, datetime.now(UTC).isoformat(), project, thread_id,
             head_msg_id, CLAIM_PENDING),
        )

    async def get(
        self, *, project: str, thread_id: str, head_msg_id: str
    ) -> dict[str, Any] | None:
        async with aiosqlite.connect(self.db_path) as conn:
            conn.row_factory = aiosqlite.Row
            await self._create_tables(conn)
            cursor = await conn.execute(
                "SELECT * FROM decision_proposal_send_claims WHERE project = ? "
                "AND thread_id = ? AND head_msg_id = ?",
                (project, thread_id, head_msg_id),
            )
            row = await cursor.fetchone()
        return dict(row) if row is not None else None

    async def list_rows(self) -> list[dict[str, Any]]:
        async with aiosqlite.connect(self.db_path) as conn:
            conn.row_factory = aiosqlite.Row
            await self._create_tables(conn)
            cursor = await conn.execute("SELECT * FROM decision_proposal_send_claims")
            rows = await cursor.fetchall()
        return [dict(r) for r in rows]


# ---------------------------------------------------------------------------
# 表示の記録 shown (設計 v3「記録と集計」、Obj-2-10 の非 NULL の subject)
# ---------------------------------------------------------------------------


class DecisionPrecedentShownStore:
    """``decision_precedent_hint_shown`` — 初めて描いたときに 1 回だけ書く。

    ``subject`` は NULL にならない種別付きの識別子:
    ``proposal:<proposal_id>|<group>`` (group は定型文の経路か判例の kind) /
    ``precedent:<id>@<v>:basis`` / ``precedent:<id>@<v>:reference``。
    """

    def __init__(self, db_path: str) -> None:
        self.db_path = db_path
        Path(db_path).parent.mkdir(parents=True, exist_ok=True)

    async def _create_tables(self, conn: aiosqlite.Connection) -> None:
        await conn.execute(
            """
            CREATE TABLE IF NOT EXISTS decision_precedent_hint_shown (
                project          TEXT NOT NULL,
                thread_id        TEXT NOT NULL,
                head_msg_id      TEXT NOT NULL,
                material_fp      TEXT NOT NULL,
                precedents_hash  TEXT NOT NULL,
                subject          TEXT NOT NULL,
                shown_at         TEXT NOT NULL,
                UNIQUE (project, thread_id, head_msg_id, material_fp, precedents_hash, subject)
            )
            """
        )
        await conn.commit()

    async def record(
        self,
        *,
        project: str,
        thread_id: str,
        head_msg_id: str,
        material_fp: str,
        precedents_hash: str,
        subjects: list[str],
    ) -> None:
        if not subjects:
            return
        now = datetime.now(UTC).isoformat()
        async with aiosqlite.connect(self.db_path) as conn:
            await self._create_tables(conn)
            await conn.executemany(
                "INSERT OR IGNORE INTO decision_precedent_hint_shown "
                "(project, thread_id, head_msg_id, material_fp, precedents_hash, subject, "
                " shown_at) VALUES (?, ?, ?, ?, ?, ?, ?)",
                [
                    (project, thread_id, head_msg_id, material_fp, precedents_hash, s, now)
                    for s in subjects
                ],
            )
            await conn.commit()

    async def list_rows(self) -> list[dict[str, Any]]:
        async with aiosqlite.connect(self.db_path) as conn:
            conn.row_factory = aiosqlite.Row
            await self._create_tables(conn)
            cursor = await conn.execute("SELECT * FROM decision_precedent_hint_shown")
            rows = await cursor.fetchall()
        return [dict(r) for r in rows]


def shown_stats(
    shown: list[dict[str, Any]], claims: list[dict[str, Any]]
) -> dict[str, Any]:
    """統計 (設計 v3 / v4 の「集計」)。

    - 提案ごと (定型文の経路ごと・判例の kind ごとにまとめる): 出した件数・
      使って送った件数・提案どおり送った件数・送ったか分からない件数。
    - 判例ごと: 表示した件数だけ (根拠と参考を分ける)。
    """
    proposals_shown: dict[str, int] = {}
    precedents: dict[str, dict[str, int]] = {}
    for r in shown:
        subj = str(r["subject"])
        if subj.startswith("precedent:"):
            ref, _, role = subj[len("precedent:"):].rpartition(":")
            row = precedents.setdefault(ref, {"basis": 0, "reference": 0})
            if role in row:
                row[role] += 1
    for r in shown:
        subj = str(r["subject"])
        if subj.startswith("proposal:"):
            _pid, _, group = subj[len("proposal:"):].partition("|")
            proposals_shown[group or "unknown"] = proposals_shown.get(group or "unknown", 0) + 1
    groups: dict[str, dict[str, int]] = {
        g: {"shown": n, "sent": 0, "as_suggested": 0, "unsettled": 0}
        for g, n in proposals_shown.items()
    }
    for c in claims:
        g = str(c.get("subject") or "unknown")
        row = groups.setdefault(g, {"shown": 0, "sent": 0, "as_suggested": 0, "unsettled": 0})
        if c["state"] == CLAIM_SENT:
            row["sent"] += 1
            if c.get("outcome") == OUTCOME_AS_SUGGESTED:
                row["as_suggested"] += 1
        elif c["state"] in CLAIM_BLOCKING:
            row["unsettled"] += 1
    return {"proposals": groups, "precedents": precedents}


__all__ = [
    "CLAIM_BLOCKING",
    "CLAIM_PENDING",
    "CLAIM_SENT",
    "CLAIM_UNKNOWN",
    "DecisionPrecedentShownStore",
    "DecisionProposalClaimStore",
    "OUTCOME_AS_SUGGESTED",
    "OUTCOME_CHANGED",
    "shown_stats",
    "ABSENT_NEXT_BODY",
    "BASIS_KIND_BY_GATE",
    "DECISION_ROUTES",
    "Decision",
    "DecisionPrecedentHintStore",
    "GATE_MATCH_DECISION",
    "GATE_MATCH_OPERATOR_WORK",
    "GATE_NONE",
    "GATE_TEMPLATE",
    "HUMAN_STOP_ALREADY_REVIEWED",
    "HUMAN_STOP_GUARD_I",
    "KIND_NO_ASK",
    "Match",
    "StoredHints",
    "TEMPLATE_ABSENT_NEXT",
    "TEMPLATE_R6",
    "Template",
    "Verified",
    "classify_card",
    "decide",
    "draft_body",
    "make_plan",
    "norm_body",
    "norm_text",
    "plan_hash",
    "proposal_id",
    "quote_ok",
    "quote_sources",
    "template_for",
    "verify_response",
]
