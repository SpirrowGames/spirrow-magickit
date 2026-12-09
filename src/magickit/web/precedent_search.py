"""類似の判例を探し、引用を検証する (判例による一次対応 単位 2 §B / 単位 6a §F)。

判断カードの背景タスク (:mod:`magickit.web.decision_precedents`) と MCP ツール
``precedent_search`` (:mod:`magickit.mcp.tools.precedents`) が**同じ**
:func:`search_precedents` を呼ぶ。2 か所に照合の規則を持たない。

1. Prismind (``category="precedent"``) で問いに近い判例を探す。同じ project を
   優先する。Prismind は索引で、**正本は SQLite** ∴ 状態・範囲は SQLite の行で
   判定し直す (索引の ``status:`` タグは書いた時点の値)。
2. ``retired`` を除き、範囲 (``scope``) を守る: ``project`` は同じ project だけ、
   ``thread`` は同じスレッドだけ (スレッドを渡さない呼び手には返さない)、
   ``global`` はどの project にも。
3. Lexora に問い (と選択肢) と判例を渡し、判例ごとに当てはまるか・提案する選択肢・
   下書き・引用を JSON で返させる。
4. 引用は、その判例の**裁定の文面** (選んだ選択肢・人の自由記述・原則の一文の
   どれか 1 つ) に部分一致したものだけ採る。照合はラベル MCP の ``basis_quote``
   と同じ正規化 (:func:`magickit.web.escalation_labels._normalize_quote`)。

結果は 3 値で返す (:data:`OUTCOME_HITS` / :data:`OUTCOME_NO_HITS` /
:data:`OUTCOME_UNAVAILABLE`)。**読めなかった・時間切れは「当たりなし」と言わない**:
呼び手 (カード / MCP) はそれぞれのやり方で「照合できなかった」を扱う。
"""

from __future__ import annotations

import asyncio
import json
import re
from dataclasses import dataclass, field
from typing import Any

from magickit.adapters.lexora import LexoraAdapter
from magickit.adapters.prismind import PrismindAdapter
from magickit.config import Settings, get_settings
from magickit.core.precedents import (
    SCOPE_GLOBAL,
    SCOPE_PROJECT,
    SCOPE_THREAD,
    STATUS_RETIRED,
)
from magickit.utils.logging import get_logger
from magickit.utils.user import get_current_user
from magickit.web import escalation_labels as labels_module
from magickit.web import precedents as precedents_module

logger = get_logger(__name__)

OUTCOME_HITS = "hits"
OUTCOME_NO_HITS = "no_hits"
OUTCOME_UNAVAILABLE = "unavailable"

#: どこで読めなかったか (``unavailable`` のときだけ)。
STAGE_PRISMIND = "prismind"
STAGE_STORE = "store"
STAGE_LEXORA = "lexora"

#: 1 回に Lexora へ渡す判例の上限 (``limit`` の上限)。プロンプトの長さの天井。
LIMIT_MAX = 10
#: Prismind には多めに聞く: 退役・範囲外・スレッド限定を落としたあとに
#: ``limit`` 件残るように。
_PRISMIND_OVERFETCH = 3
#: プロンプトに入れる 1 欄の上限文字数 (照合は全文で行う)。
_FIELD_CHARS = 1500
_QUESTION_CHARS = 4000
#: 応答の上限。medium は推論 (reasoning) の分も消費する。打ち切られると content が
#: null になり読めない (Lexora の qwen3 reasoning parser)。
_MAX_TOKENS = 4096

_ID_TAG_RE = re.compile(r"^precedent:(\d+)$")
_ID_SOURCE_RE = re.compile(r"^magickit:precedent:(\d+)$")


@dataclass(frozen=True)
class PrecedentMatch:
    """当てはまり、引用が裁定の文面に一致した判例 1 件。"""

    precedent: dict[str, Any]
    option_id: str | None
    draft_freeform: str
    quote: str

    def summary(self) -> dict[str, Any]:
        """呼び手に見せる形 (MCP の 1 件、カードの表示、ヒントの保存)。"""
        row = self.precedent
        return {
            "id": row["id"],
            "label": precedents_module.precedent_label(row["id"]),
            "status": row["status"],
            "scope": row["scope"],
            "principle": row.get("principle"),
            "quote": self.quote,
            "project": row["project"],
            "thread_id": row["thread_id"],
            "decide_msg_id": row.get("decide_msg_id"),
        }


@dataclass(frozen=True)
class PrecedentSearchResult:
    """:func:`search_precedents` の答え。"""

    outcome: str
    matches: tuple[PrecedentMatch, ...] = ()
    #: Lexora に渡した判例の数。
    candidates: int = 0
    #: 当てはまると言われたが、引用が一致しなかった (捨てた) 数。
    rejected: int = 0
    stage: str | None = None
    timed_out: bool = False
    error: str | None = None
    #: Lexora に渡した判例の id (記録・テスト用)。
    candidate_ids: tuple[int, ...] = field(default_factory=tuple)


def precedent_id_of(entry: dict[str, Any]) -> int | None:
    """Prismind の 1 件 → 判例の id。タグ ``precedent:<id>``、無ければ source。"""
    tags = entry.get("tags")
    if isinstance(tags, list):
        for tag in tags:
            m = _ID_TAG_RE.match(str(tag))
            if m:
                return int(m.group(1))
    m = _ID_SOURCE_RE.match(str(entry.get("source") or ""))
    return int(m.group(1)) if m else None


def in_scope(row: dict[str, Any], project: str, thread_id: str | None) -> bool:
    """この問い (project / スレッド) に、この判例を返してよいか。退役は返さない。"""
    if row.get("status") == STATUS_RETIRED:
        return False
    scope = row.get("scope")
    if scope == SCOPE_GLOBAL:
        return True
    if scope == SCOPE_PROJECT:
        return row.get("project") == project
    if scope == SCOPE_THREAD:
        return (
            thread_id is not None
            and row.get("project") == project
            and row.get("thread_id") == thread_id
        )
    return False


def _chosen_label(row: dict[str, Any]) -> str | None:
    chosen = row.get("chosen_option")
    if not chosen:
        return None
    for opt in row.get("options") or []:
        if isinstance(opt, dict) and opt.get("id") == chosen and opt.get("label"):
            return f"{chosen}: {opt['label']}"
    return str(chosen)


def ruling_fields(row: dict[str, Any]) -> list[str]:
    """判例の**裁定の文面**。引用はこのどれか 1 つに部分一致しなければならない。

    問い (当時の材料) は入れない: 問いを引用しても、人がどう裁定したかの根拠に
    ならない。
    """
    fields = [_chosen_label(row), row.get("freeform"), row.get("principle")]
    return [str(f) for f in fields if f and str(f).strip()]


def quote_verified(quote: str, row: dict[str, Any]) -> bool:
    """``quote`` が裁定の文面のどれかに部分一致するか (ラベルの basis_quote と同じ正規化)。"""
    quote_n = labels_module._normalize_quote(quote or "")
    if not quote_n or len(quote_n) > labels_module.BASIS_QUOTE_MAX:
        return False
    return any(quote_n in labels_module._normalize_quote(f) for f in ruling_fields(row))


def option_ids(options: list[dict[str, Any]] | None) -> list[str]:
    ids: list[str] = []
    for opt in options or []:
        if isinstance(opt, dict):
            oid, label = opt.get("id"), opt.get("label")
            if isinstance(oid, str) and oid and isinstance(label, str) and label:
                if oid not in ids:
                    ids.append(oid)
    return ids


SYSTEM_PROMPT = (
    "You check whether a person's past rulings (precedents) already answer a new "
    "question put to that person. A precedent applies only when its ruling settles "
    "the new question too: the same kind of situation, where following the ruling "
    "gives the answer. Similar wording alone is not enough. When unsure, it does "
    "not apply.\n\n"
    "Return one entry for EVERY precedent given:\n"
    "- precedent_id: its id\n"
    "- applies: true only when the ruling settles the new question\n"
    "- option_id: when it applies and the new question lists options, the id of the "
    'option the ruling points to; otherwise ""\n'
    "- draft_freeform: when it applies, a one- or two-sentence reply in Japanese, in "
    "the person's voice, that follows the ruling. Do not write a NEXT: line. "
    'Otherwise ""\n'
    "- quote: when it applies, a passage copied character for character from that "
    "precedent's RULING section (the chosen option, the person's words, or the "
    'principle) that shows why it applies; otherwise ""\n'
    "Answer with JSON only."
)


def build_user_prompt(
    question: str,
    options: list[dict[str, Any]] | None,
    candidates: list[dict[str, Any]],
) -> str:
    """問い・選択肢・判例を 1 本の入力にする。判例の RULING が引用の出どころ。"""
    parts = [f"New question:\n{question[:_QUESTION_CHARS]}"]
    ids = option_ids(options)
    if ids:
        lines = [
            f"{opt['id']}: {opt['label']}"
            for opt in options or []
            if isinstance(opt, dict) and opt.get("id") in ids
        ]
        parts.append("Options:\n" + "\n".join(lines))
    blocks = []
    for row in candidates:
        lines = [
            f"### precedent_id {row['id']} (status: {row['status']}, scope: {row['scope']})"
        ]
        if row.get("question"):
            lines.append(f"Question at the time:\n{str(row['question'])[:_FIELD_CHARS]}")
        old_ids = option_ids(row.get("options"))
        if old_ids:
            lines.append(
                "Options at the time:\n"
                + "\n".join(
                    f"{opt['id']}: {opt['label']}"
                    for opt in row.get("options") or []
                    if isinstance(opt, dict) and opt.get("id") in old_ids
                )
            )
        lines.append("RULING:")
        chosen = _chosen_label(row)
        if chosen:
            lines.append(f"Chosen option: {chosen[:_FIELD_CHARS]}")
        if row.get("freeform"):
            lines.append(f"Person's words: {str(row['freeform'])[:_FIELD_CHARS]}")
        if row.get("principle"):
            lines.append(f"Principle: {row['principle']}")
        blocks.append("\n".join(lines))
    parts.append("Precedents:\n\n" + "\n\n".join(blocks))
    return "\n\n".join(parts)


def response_format(precedent_ids: list[int], ids: list[str]) -> dict[str, Any]:
    """出力の形をデコードの段階で縛る。id は enum ∴ 知らない判例・選択肢は出ない。

    それでも :func:`parse_matches` で照合し直す (backend が schema を無視する日に
    黙って通さない)。
    """
    return {
        "type": "json_schema",
        "json_schema": {
            "name": "precedent_match",
            "schema": {
                "type": "object",
                "required": ["matches"],
                "additionalProperties": False,
                "properties": {
                    "matches": {
                        "type": "array",
                        "items": {
                            "type": "object",
                            "required": [
                                "precedent_id",
                                "applies",
                                "option_id",
                                "draft_freeform",
                                "quote",
                            ],
                            "additionalProperties": False,
                            "properties": {
                                "precedent_id": {"type": "integer", "enum": precedent_ids},
                                "applies": {"type": "boolean"},
                                "option_id": {"type": "string", "enum": [*ids, ""]},
                                "draft_freeform": {"type": "string"},
                                "quote": {"type": "string"},
                            },
                        },
                    }
                },
            },
        },
    }


def parse_matches(
    text: str | None,
    candidates: list[dict[str, Any]],
    ids: list[str],
) -> tuple[list[PrecedentMatch], int]:
    """応答 → ``(当てはまり引用が一致したもの, 引用で捨てた数)``。**信用せずに照合する。**

    知らない判例 id・``applies`` が真でないもの・引用が一致しないものは捨てる。
    知らない選択肢は ``None`` に落とす (判例は残す)。同じ判例は最初の 1 件だけ。
    並びは渡した判例の順 (= 検索の順)。JSON が読めなければ ``ValueError``。
    """
    match = re.search(r"\{.*\}", text or "", re.S)
    if match is None:
        raise ValueError("no JSON object in the response")
    payload = json.loads(match.group(0))
    raw = payload.get("matches") if isinstance(payload, dict) else None
    if not isinstance(raw, list):
        raise ValueError("response has no 'matches' list")
    by_id = {row["id"]: row for row in candidates}
    found: dict[int, PrecedentMatch] = {}
    rejected = 0
    for item in raw:
        if not isinstance(item, dict) or item.get("applies") is not True:
            continue
        pid = item.get("precedent_id")
        if isinstance(pid, bool) or not isinstance(pid, int) or pid not in by_id:
            continue
        if pid in found:
            continue
        row = by_id[pid]
        quote = item.get("quote")
        if not isinstance(quote, str) or not quote_verified(quote, row):
            rejected += 1
            logger.info(
                "precedent match dropped: quote not in the ruling",
                precedent_id=pid, quote=str(quote)[:200],
            )
            continue
        option = item.get("option_id")
        draft = item.get("draft_freeform")
        found[pid] = PrecedentMatch(
            precedent=row,
            option_id=option if isinstance(option, str) and option in ids else None,
            draft_freeform=draft.strip() if isinstance(draft, str) else "",
            quote=quote.strip(),
        )
    ordered = [found[row["id"]] for row in candidates if row["id"] in found]
    return ordered, rejected


async def _prismind_ids(
    project: str, question: str, fetch: int, settings: Settings
) -> list[tuple[int, str]]:
    """Prismind の検索 → ``[(判例 id, 索引の project), ...]`` (検索の順、重複なし)。"""
    # MCPBaseAdapter has no close(): its __getattr__ would turn ``close`` into a tool
    # call (CLAUDE.md の adapter の 2 系統). The SSE session is per call.
    adapter = PrismindAdapter(
        sse_url=settings.prismind_url,
        timeout=settings.precedent_search_timeout_seconds,
    )
    entries = await asyncio.wait_for(
        adapter.search_knowledge_checked(
            query=question[:_QUESTION_CHARS],
            category=precedents_module.INDEX_CATEGORY,
            project=project,
            limit=fetch,
            user=get_current_user(),
        ),
        timeout=settings.precedent_search_timeout_seconds,
    )
    seen: set[int] = set()
    out: list[tuple[int, str]] = []
    for entry in entries:
        pid = precedent_id_of(entry)
        if pid is None or pid in seen:
            continue
        seen.add(pid)
        out.append((pid, str(entry.get("project") or "")))
    return out


async def _load_candidates(
    hits: list[tuple[int, str]],
    project: str,
    thread_id: str | None,
    limit: int,
) -> list[dict[str, Any]]:
    """SQLite の行に引き直し、退役・範囲外を落とし、同じ project を先に並べる。

    裁定の文面が 1 つも無い行 (引用のしようがない) も落とす。
    """
    store = precedents_module._get_precedent_store()
    rows: list[tuple[int, dict[str, Any]]] = []
    for rank, (pid, _indexed_project) in enumerate(hits):
        row = await store.get(pid)
        if row is None or not in_scope(row, project, thread_id) or not ruling_fields(row):
            continue
        rows.append((rank, row))
    rows.sort(key=lambda item: (item[1].get("project") != project, item[0]))
    return [row for _, row in rows[:limit]]


async def _ask_lexora(
    question: str,
    options: list[dict[str, Any]] | None,
    candidates: list[dict[str, Any]],
    settings: Settings,
) -> str | None:
    lexora = LexoraAdapter(
        base_url=settings.lexora_url,
        timeout=settings.precedent_match_timeout_seconds,
    )
    try:
        return await asyncio.wait_for(
            lexora.chat(
                messages=[
                    {"role": "system", "content": SYSTEM_PROMPT},
                    {
                        "role": "user",
                        "content": build_user_prompt(question, options, candidates),
                    },
                ],
                max_tokens=_MAX_TOKENS,
                temperature=0,
                model=settings.precedent_match_tier,
                response_format=response_format(
                    [row["id"] for row in candidates], option_ids(options)
                ),
            ),
            timeout=settings.precedent_match_timeout_seconds,
        )
    finally:
        await lexora.close()


def _unavailable(stage: str, e: BaseException, **extra: Any) -> PrecedentSearchResult:
    timed_out = isinstance(e, TimeoutError)
    error = "timed out" if timed_out else f"{type(e).__name__}: {e}"[:500]
    logger.warning("precedent search unavailable", stage=stage, error=error, **extra)
    return PrecedentSearchResult(
        outcome=OUTCOME_UNAVAILABLE, stage=stage, timed_out=timed_out, error=error
    )


async def search_precedents(
    *,
    project: str,
    question: str,
    options: list[dict[str, Any]] | None = None,
    thread_id: str | None = None,
    limit: int | None = None,
    settings: Settings | None = None,
) -> PrecedentSearchResult:
    """類似の判例を探し、引用を検証して返す。**例外を投げない** (引数の誤りを除く)。

    Args:
        project: 問いの project。範囲の判定と、Prismind の検索の絞り込みに使う。
        question: 問いの文面。
        options: 問いの選択肢 (カード)。``None`` なら選択肢の提案はしない (MCP)。
        thread_id: 問いのスレッド。``None`` ならスレッド限定の判例を返さない。
        limit: Lexora に渡す判例の数 (= 返す最大数)。``None`` なら
            ``precedent_match_candidates``。``1..LIMIT_MAX``。
        settings: 省略で ``get_settings()``。

    Returns:
        :class:`PrecedentSearchResult`。``outcome`` は hits / no_hits / unavailable。

    Raises:
        ValueError: ``project`` / ``question`` が空、``limit`` が範囲外。
    """
    settings = settings or get_settings()
    if not project or not project.strip():
        raise ValueError("project is required")
    if not question or not question.strip():
        raise ValueError("question is required")
    n = settings.precedent_match_candidates if limit is None else limit
    if isinstance(n, bool) or not isinstance(n, int) or not 1 <= n <= LIMIT_MAX:
        raise ValueError(f"limit must be an integer in 1..{LIMIT_MAX}")
    question = question.strip()

    try:
        hits = await _prismind_ids(project, question, n * _PRISMIND_OVERFETCH, settings)
    except Exception as e:  # noqa: BLE001 - 読めなかったを 0 件と言わない
        return _unavailable(STAGE_PRISMIND, e, project=project)
    try:
        candidates = await _load_candidates(hits, project, thread_id, n)
    except Exception as e:  # noqa: BLE001
        return _unavailable(STAGE_STORE, e, project=project)
    if not candidates:
        return PrecedentSearchResult(outcome=OUTCOME_NO_HITS)
    candidate_ids = tuple(row["id"] for row in candidates)
    try:
        text = await _ask_lexora(question, options, candidates, settings)
        matches, rejected = parse_matches(text, candidates, option_ids(options))
    except Exception as e:  # noqa: BLE001
        result = _unavailable(STAGE_LEXORA, e, project=project, candidates=candidate_ids)
        return PrecedentSearchResult(
            outcome=result.outcome,
            stage=result.stage,
            timed_out=result.timed_out,
            error=result.error,
            candidates=len(candidates),
            candidate_ids=candidate_ids,
        )
    logger.info(
        "precedent search",
        project=project,
        thread_id=thread_id,
        candidates=candidate_ids,
        matched=[m.precedent["id"] for m in matches],
        rejected=rejected,
        tier=settings.precedent_match_tier,
    )
    return PrecedentSearchResult(
        outcome=OUTCOME_HITS if matches else OUTCOME_NO_HITS,
        matches=tuple(matches),
        candidates=len(candidates),
        rejected=rejected,
        candidate_ids=candidate_ids,
    )


__all__ = [
    "LIMIT_MAX",
    "OUTCOME_HITS",
    "OUTCOME_NO_HITS",
    "OUTCOME_UNAVAILABLE",
    "STAGE_LEXORA",
    "STAGE_PRISMIND",
    "STAGE_STORE",
    "SYSTEM_PROMPT",
    "PrecedentMatch",
    "PrecedentSearchResult",
    "build_user_prompt",
    "in_scope",
    "parse_matches",
    "precedent_id_of",
    "quote_verified",
    "response_format",
    "ruling_fields",
    "search_precedents",
]
