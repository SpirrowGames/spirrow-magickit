r"""判断 (decision) ページ ― S5 増分 2 + S5'' 材料.

Discord alert の通知本文が指す `/dashboard/decisions/{project}/{thread_id}`
を、増分 1 のリダイレクト stub から**判断 UI 本体**に差し替える。URL は増分 1
で敷いた契約のまま (`msg-087 §1` / spec `spec/slices/S5-decision-page.md`)、
ハンドラの中身だけを差し替える。**S5'' で、判断 UI 分岐に材料 (question /
options / gain / loss / …) を運び、3 状態 (J-fresh / J-stale / J-absent) に
切り分けて描画する** (spec ``spec/slices/S5-decision-materials.md``)。

このモジュールに置くべき理由 (触る前に読む 2 行)
--------------------------------------------------

- **この URL は出荷済みの契約である。** 動かさない。増分 1 と増分 2 の違いは
  「同じ URL のハンドラが何を返すか」だけであって、URL そのものではない。S5''
  も同じ規律 — 3 状態はハンドラ内部の切り分けであって URL の分割ではない。
- **CI はページが外から見えるかを知らない。** 到達確認は :8443 に curl -L で
  外から叩き、最終 200 とタイトルを確かめる。CI 緑は必要条件、十分条件ではない
  (msg-084 §5。「実装済みに見えて何も出さない」型の事故は CI を素通りする)。
  S5'' の受入基準 A-14 (材料の逐語 pin) はこの規律の実体である。

D-26' の 4 分岐 (spec ``S5-decision-page.md`` §1)
--------------------------------------------------

Bohr の 3 分岐は「答えが得られたときの分類」であり、実装は必ず 4 通りになる:

- 存在し、駐機中 → 200 判断 UI (S5'' で J-fresh / J-stale / J-absent の 3 状態に分割)
- 存在するが駐機中でない → 200 「判断待ちではありません」+ chatroom 導線
- 存在しない (Conclair が明示的に「無い」と答えた) → **404**
- 取得できなかった (不達 / 例外 / それ以外の error envelope) → **503** + `/ui` 直リンク

**4 番目を 404 に丸めない。** 丸めると「Conclair が落ちている間、判断依頼の URL が
『そんなスレッドは無い』と言う」ことになる — 我々が知らないことを断定する形になり、
「存在しない」を「決着した」と言わない (msg-084 §2 D-26') と同種の誤りである。
`ChatroomAdapter` は error envelope を dict のまま返す ∴ 分岐は
`"error_type" in result` で行い、成功形の欠けた 200 を「該当なし」と読まない。

404 と 503 の判別 (Einstein msg-095 §3)
----------------------------------------

Conclair が「存在しない」と答えた場合も error envelope として届く ∴ `error_type`
の**中身**を見て切り分ける。NotFound 相当を含むもの (case-insensitive substring
match) を 404、それ以外の envelope・httpx 例外・タイムアウトは 503。envelope を
一律 503 にすると増分 2 で新設した 404 分岐が永遠に通らず、逆に一律 404 にすると
Conclair 障害を「存在しない」と偽装する。

駐機の判定 (spec ``S5-decision-page.md`` §1 / msg-096 §2)
---------------------------------------------------------

**mindwire (`parked_humans.py`) が SOT。** magickit は単一スレッド判定のために
mindwire を呼ばない (repo 跨ぎの依存を作らない・msg-084 §4)。

かわりに magickit が答える述語は「駐機か」ではなく**「まだ誰も答えていないか」** —
より弱く、より安定した形にする:

1. 最終 msg の**構造化 `next_participant` field が `human`** を指すなら駐機。
   PR #28 で入った field を第一根拠に置くことで mindwire と magickit が同じ構造化
   データを見る形になり、正規表現の二重実装を主経路から外せる。
2. field を持たない旧 msg に限り、本文の**単独行 `^\s*NEXT:\s*human\s*$`**
   (case insensitive) を fallback で読む。この判定は `chatroom_writes` の D-30
   判定と**同一実装を共有**する (2 箇所で別々に書かない・spec §1)。

S5'' — 判断材料の 3 状態 (spec ``S5-decision-materials.md`` §3)
----------------------------------------------------------------

駐機中 (mode=judgement) に到達した時、`decision_materials` テーブルを読み、
`thread.last_msg_id` と材料の `head_msg_id` を比較して 3 状態を決める:

- **J-fresh**: 材料あり ∧ 完全一致 → question / options / gain / loss / 推奨 /
  unknowns を描画。選択肢ボタンの `content` は composer の option から
  ``f"{id}: {label}"`` で導出 (spec §4.1)。
- **J-stale**: 材料あり ∧ 完全一致でない (または head_msg_id が読めない) →
  警告 + chatroom 導線 + 判断フォーム。**材料は 1 文字も描画しない** (I-14 /
  spec §4-1 / §4.2)。CSS で隠すのでは足りない — view-source / コピペ /
  スクリーンリーダに届く ∴ サーバ側で描画しない。
- **J-absent**: 材料なし → 「材料が用意されていません」+ chatroom 導線 +
  判断フォーム。**tail (末尾数通) を描画しない** (spec §4.3 / Einstein
  msg-112 §3)。

**fail-to-stale の既定** (spec §3.2): `thread.last_msg_id` が読めない
(欠落 / null / 空文字) ときは **J-stale に倒す**。J-fresh に落とさない。
「新しい」と主張してはならない (D-26' の 503 と同規律)。**P-9 が破れたとき
の症状を「J-fresh が永久に出ない」に固定する** — この既定の価値は P-9 が
真であることに依存しない (msg-118 §4 の Tier-C 指示)。

エスケープ (spec §4-2 / Tier-C msg-118 §3)
-------------------------------------------

`html.unescape()` を**入れない** (無条件)。保存本文にエンティティは無く
(Tier-C 実測)、混入があるなら描画経路 ∴ 直す場所は表示側ではない。
材料は raw text として template に渡し、Jinja autoescape に任せる。
``|safe`` は 1 か所も使わない (lint テストで拒否 — spec §5)。
"""

from __future__ import annotations

import asyncio
import functools
import hashlib
import json
import math
import re
import time
from datetime import datetime
from typing import Annotated, Any, Literal
from urllib.parse import quote

from fastapi import APIRouter, Body, Request, Response
from fastapi.responses import HTMLResponse, JSONResponse

from magickit.config import get_settings
from magickit.core.decision_materials import DecisionMaterialStore, RuleCatalogConflict
from magickit.core.discretion_precedents import PRECEDENTS_HASH_RE
from magickit.core.identity_normalize import normalize_identity_key
from magickit.core.parked_index import ParkedIndexStore
from magickit.core.tierc_rules_source import (
    VERIFIED_MISMATCH,
    TierCRulesSource,
    verify_rules_commit,
)
from magickit.mcp.tools import chatroom as chatroom_tools
from magickit.utils.logging import get_logger
from magickit.web import decision_next
from magickit.web.deps import templates
from magickit.web.json_body import SQLITE_INT_MAX, is_stale_after_seconds, read_json_object
from magickit.web.json_body import bad_request as _bad_request

logger = get_logger(__name__)

router = APIRouter(tags=["decisions"])

#: ``rules_commit`` の形 (msg-2476 §3): 40 桁の小文字 16 進数だけ。
_RULES_COMMIT_RE = re.compile(r"[0-9a-f]{40}")

#: S5'' の材料 store を作る factory. tests でここを patch すれば in-memory /
#: temp file の store を注入できる (module-level defaults を触らずに済む形)。
#: 通常運用では ``get_settings().db_path`` を読み、``StateManager`` と同じ
#: SQLite file を共有する。
#:
#: **process-lifetime cache** (``lru_cache(maxsize=1)``, T-material-store-
#: per-request-sync-io / msg-255 §4). 判断ページの endpoint は各 request で
#: この関数を呼ぶ ∴ 未 cache 時代は「1 request ごとに ``get_settings()`` が
#: ``config/magickit_config.yaml`` を stat / 場合により read+parse し、続いて
#: ``DecisionMaterialStore.__init__`` が同期 ``mkdir`` を event loop 上で走
#: らせる」形になっていた。gate (T-pr-review-spirrow-magickit-32 msg-130 =
#: PR #32 の非ブロッキング advisory、msg-255 で回収) 指摘。
#:
#: **``mkdir`` と schema の作成は起動時へ移した** (T-decision-material-
#: readonly-tool §4、msg-11697 point 3 の裁定)。以前は msg-255 §4 に従い
#: ``__init__`` で ``mkdir`` を残していたが、読み取りのたびに DDL / commit /
#: ``mkdir`` を走らせない形が裁定で決まったので、``main.py`` の lifespan と
#: ``mcp_server.main`` が :meth:`DecisionMaterialStore.ensure_schema` を 1 回
#: 呼ぶ。起動順への依存は残るが、読み取り時に表や DB ファイルが無ければ
#: 例外になり (作り直して黙って空を返さない)、原因は表に出る。
#:
#: **なぜ引数を追加しないか** (naysayer Einstein 指示、T-material-store-per-
#: request-sync-io の naysayer message): FastAPI の ``Depends`` 経由で呼ぶ
#: 場合、引数追加は query parameter injection として拾われ 422 を招く。また
#: 「settings を cache key にする」も呼び出し側が事前に ``get_settings()`` を
#: 走らせねばならず、per-request YAML read という元の問題を呼び出し元に転嫁
#: するだけ。∴ signature は **無引数のまま**。テスト側の isolation は既存の
#: ``tests/unit/conftest.py`` の ``monkeypatch.setattr`` が関数まるごと差し
#: 替える形 ∴ cache は素通しで済む。
@functools.lru_cache(maxsize=1)
def _get_material_store() -> DecisionMaterialStore:
    """Return the process-singleton ``DecisionMaterialStore`` bound to the
    configured db.

    Cached with ``functools.lru_cache(maxsize=1)`` so the underlying
    ``get_settings()`` YAML lookup is performed once per process rather than
    once per HTTP request. (The constructor does no I/O any more; the schema
    is made by ``ensure_schema()`` at startup.) The store itself opens a new aiosqlite connection per call
    (see ``DecisionMaterialStore``), so sharing one Python instance is safe.

    Tests patch this function whole (``monkeypatch.setattr(decisions_module,
    "_get_material_store", lambda: store)`` in ``tests/unit/conftest.py``)
    ∴ the cache on the original is inert while patched. ``conftest`` also
    clears the cache defensively **both before patching and after the test**,
    in each case against the reference it captured at import time
    (``_REAL_GET_MATERIAL_STORE``) rather than against this module's
    attribute -- at teardown the attribute is still the test's stub, so
    going through it would clear nothing.
    """
    settings = get_settings()
    return DecisionMaterialStore(db_path=settings.db_path)

#: 増分 1 から引き継ぐ Cache-Control。ハンドラ本体が実ページに変わっても、
#: 302 の永久キャッシュを防ぐ趣旨は生きる (増分 3 で URL 契約が変わる余地を残す)。
_NO_STORE = "no-store, must-revalidate"

#: 「NotFound 相当」を判定する substring 群。Conclair の error_type 命名は
#: バージョンで揺れる ∴ `not_found` / `notfound` / `thread_not_found` などを
#: すべて捕捉する。逆に他の envelope (e.g. `ChatroomIntegrityError`) は 503 に
#: 落ちる。case-insensitive 比較。
_NOT_FOUND_MARKERS = ("not_found", "notfound", "does_not_exist", "doesnotexist")

#: D-30 と共有する単独行の handoff-target 判定。行頭の空白は許す (spec §1 / msg-094 §4)。
#: これも含めて **judgement page 内で consumer 用語を扱う helpers はこの module に
#: 集約する** — chatroom_writes.py には持ち込まない (msg-072 §1 の enforcement code
#: 3 ファイル制約: adapter / MCP tool / web/chatroom_writes.py に consumer 用語の
#: 直接 literal を書かない。judgement page は決定 UI 特化の別ファイル ∴ ここに置く
#: のが妥当。次の人が「なぜここに集めているのか」を読む手掛かり)。
_NEXT_KEYWORD = "NEXT:"
_NEXT_LINE_RE = re.compile(rf"^\s*{re.escape(_NEXT_KEYWORD)}\s", re.IGNORECASE)

#: I-20 (T-done-disposition-auto-close msg-9235 §4) が見る 2 つの書き方。
#:
#: - 決着の終端形: 本文の最後の行 (空行を除く) が、字下げなしでちょうどこの 1 行。
#:   その後に単独行の handoff-target は無い (最後の行なので在り得ない)。mindwire の
#:   conductor がこれを「決着」と読む。字下げした行は制御行ではない ∴ 該当させない。
#: - 廃止した決着の書き方: 単独行 handoff-target の**最後の 1 行**の宛先がこの語。
#:   mindwire は境界 5 (cutoff) 以降これを malformed として拒否する。
_STOP_DONE_LINE = "STOP: done"
_RETIRED_NONE_TARGET = "none"
_NEXT_TARGET_RE = re.compile(
    rf"^\s*{re.escape(_NEXT_KEYWORD)}\s+(?P<target>\S+)", re.IGNORECASE
)

#: 「駐機扱い」と読む human identity 名。CLAUDE.md の HUMAN_IDENTITY_NAMES と
#: 揃える (現状 `("human",)`)。ここに列挙する ∴ chatroom_tools 側が広がれば
#: そちらの定数を直接使うか、両者を揃える。
_HUMAN_IDENTITIES = frozenset(chatroom_tools.HUMAN_IDENTITY_NAMES)


def _short_str_or_none(value: Any, limit: int = 200) -> str | None:
    """空でない ``limit`` 字以下の文字列ならそのまま、それ以外は ``None``。"""
    if isinstance(value, str) and value.strip() and len(value) <= limit:
        return value.strip()
    return None


def _is_error(result: dict[str, Any]) -> bool:
    """Conclair は failure を error envelope で返す (success flag ではない)。

    ChatroomAdapter の契約 (CLAUDE.md 冒頭): 4xx/5xx でも raise せず dict のまま
    返し、``"error_type" in result`` で分岐する。
    """
    return isinstance(result, dict) and "error_type" in result


def _is_not_found(envelope: dict[str, Any]) -> bool:
    """error envelope が「明示的な存在しない」に相当するか。

    Conclair の error_type の中身を見る。マッチしないものは「取得できなかった」
    (503) に落ちる — 我々が確認できなかったことを「存在しない」と偽装しない
    (msg-093 §2 の一般則を体現する箇所の 1 つ)。
    """
    error_type = str(envelope.get("error_type", "")).lower().replace("-", "_")
    return any(marker in error_type for marker in _NOT_FOUND_MARKERS)


def _has_standalone_next_line(body: str) -> bool:
    """本文に単独行の handoff-target 行が既にあるか。D-30 判定の共有実装。

    `chatroom_writes` の D-30 追記判定と同じ規則を共有する (spec §1 / msg-096 §2)。
    行頭の空白は許す。文中に該当キーワードが現れるだけの行は該当させない。

    **共有先**: `chatroom_writes.post_message` の opt-in 分岐がこれを import して
    使う (msg-072 §1 の enforcement-code vocabulary 制約を守るため、判定ロジック
    と literal はこの module に集める)。
    """
    for line in body.splitlines():
        if _NEXT_LINE_RE.match(line):
            return True
    return False


def _ends_with_stop_done(body: str) -> bool:
    """本文が決着の終端形 (最後の行が字下げなしの ``STOP: done``) で終わるか。

    行末の空白と、その後ろの空行は許す。行頭の空白は許さない: 字下げした行は
    制御行ではなく、mindwire は ``indented_terminal_form`` として拒否する。
    """
    for line in reversed(body.splitlines()):
        if not line.strip():
            continue
        return line.rstrip() == _STOP_DONE_LINE
    return False


def _last_next_target(body: str) -> str | None:
    """単独行 handoff-target の最後の 1 行が名指す語。その行が無ければ ``None``。

    「単独行 handoff-target」は :func:`_has_standalone_next_line` と同じ規則で数える
    ∴ この関数が ``None`` を返すのは、あちらが ``False`` を返すときに限る。

    consumer は last-wins で読む ∴ 見るのは最後の 1 行だけ。語の前後の Markdown
    装飾 (``*`` / ``_`` / `` ` ``) と末尾の句読点は落として比べる。
    """
    target: str | None = None
    for line in body.splitlines():
        if not _NEXT_LINE_RE.match(line):
            continue
        # 語の無い行 (キーワードと空白だけ) も「最後の 1 行」になる ∴ 空文字で上書きする。
        match = _NEXT_TARGET_RE.match(line)
        target = match.group("target").strip("*_`.,;:!。、") if match is not None else ""
    return target


def no_target_refusal(body: str) -> str | None:
    """I-20: 「宛先を送らない」を選んだ投稿を拒否する理由。通すなら ``None``。

    T-done-disposition-auto-close msg-9235 §4 の 1 と 2。判定順:

    1. 本文が決着の終端形 (``STOP: done`` が最後の行) で終わる → 通す。
       「このスレッドは決着した」は宛先の代わりになる書き方で、黙って止まる
       投稿ではない。これを通さないと、人が判断ページで決着を書く方法が無い。
    2. 単独行 handoff-target が 1 行も無い → 拒否 (従来の I-20)。
    3. 最後の単独行 handoff-target が廃止した ``none`` → 拒否。直し方は 2 つ。
    4. それ以外 (``NEXT: <名前>``) → 通す。

    1 を 3 より先に見る: 本文の途中に古い ``NEXT: none`` を引用していても、最後の
    行が ``STOP: done`` なら consumer は決着と読む。
    """
    if _ends_with_stop_done(body):
        return None
    target = _last_next_target(body)
    if target is None:
        return NO_TARGET_AND_NO_BODY_HANDOFF_MESSAGE
    if target.casefold() == _RETIRED_NONE_TARGET:
        return RETIRED_NONE_HANDOFF_MESSAGE
    return None


# --- 起動できない宛先の警告と確認 -----------------------------------------
#
# T-decision-page-warns-unspawnable-next-participant (Bohr msg-2076 v0.3 /
# Einstein msg-2073 obj 1)。判定は mindwire の Conductor (``_spawn_blocked()``)
# の 1 か所だけにあり、材料の ``spawn_blocked`` field (``{正規化キー:
# embodiment}``) で届く。ここは照合だけをする: 判定を書き直さない。
# 効く範囲はそのカードの警告と確認だけで、既定の宛先の選び方には入らない。

#: 確認 checkbox の wire name。値は確認した「実効宛先」の正規化キー
#: (msg-2074 Obj-1-1: 宛先を変えたら前の確認では通らない)。
ACK_UNSPAWNABLE_FIELD = "_ack_unspawnable"

#: 依頼 (msg-2055 求めること 1) の文言そのまま。
UNSPAWNABLE_WARNING = (
    "この担当は自動では起動されません。誰かがその本人として投稿するまで止まります。"
)

#: select の option に付ける印 (msg-2072 D2)。
UNSPAWNABLE_LABEL_SUFFIX = "（自動では起動されません）"

#: 材料に判定が無い (届く前の材料 / 材料なし) ときの 1 行 (msg-2076 Obj-1-3)。
SPAWNABILITY_UNKNOWN_NOTICE = "次の担当が自動で起動されるかを確認できませんでした。"


def _is_spawn_blocked_shape(value: Any) -> bool:
    """``spawn_blocked`` の形: 文字列キーと文字列値の object (空も可)。"""
    return isinstance(value, dict) and all(
        isinstance(k, str) and isinstance(v, str) for k, v in value.items()
    )


def spawn_blocked_of(material: dict[str, Any] | None) -> dict[str, str] | None:
    """材料が運ぶ判定を正規化キーの dict で返す。判定が無ければ ``None``。

    ``None`` は「確認できなかった」で、空 dict (「起動できない人はいない」)
    とは別物。キーは受け取る側でももう一度正規化する ——— 照合の規則を
    ADR-11 の 1 本に保つため (送り手の正規化に頼らない)。
    """
    raw = (material or {}).get("spawn_blocked")
    if not _is_spawn_blocked_shape(raw):
        return None
    return {normalize_identity_key(k): v for k, v in raw.items() if k}


def unspawnable_key(name: str, spawn_blocked: dict[str, str] | None) -> str | None:
    """``name`` が起動できない宛先なら、その正規化キー。そうでなければ ``None``。

    human は対象外: 止まるための正規の宛先 (msg-2072 D3)。
    """
    if not name or not spawn_blocked:
        return None
    key = normalize_identity_key(name)
    if key in {normalize_identity_key(h) for h in _HUMAN_IDENTITIES}:
        return None
    return key if key in spawn_blocked else None


def effective_target(next_participant: str, body: str) -> str:
    """Conductor に実際に効く宛先 (msg-2072 D3)。

    select の値があればそれ。「宛先を送らない」なら本文の最後の単独行
    handoff-target (I-20 と同じ抽出)。どちらも無ければ空。
    """
    if next_participant:
        return next_participant
    return _last_next_target(body) or ""


def _standalone_next_targets(body: str) -> list[str]:
    """本文の単独行 handoff-target が名指す語を、出てきた順にすべて返す。

    行の数え方と語の切り出しは :func:`_last_next_target` と同じ規則
    (あちらはこの最後の 1 つだけを見る)。
    """
    targets: list[str] = []
    for line in body.splitlines():
        if not _NEXT_LINE_RE.match(line):
            continue
        match = _NEXT_TARGET_RE.match(line)
        targets.append(
            match.group("target").strip("*_`.,;:!。、") if match is not None else ""
        )
    return targets


def unspawnable_mentions(
    *, spawn_blocked: dict[str, str] | None, next_participant: str, body: str
) -> list[str]:
    """本文の単独行 ``NEXT:`` のうち、実効宛先ではないのに起動できない名前のキー。

    Conductor はこれらの行を読まない ∴ 確認は求めず、警告だけを出す
    (msg-2072 D3)。重複は落とし、出てきた順を保つ。サーバが初回描画で
    この警告を描く ∴ JS を待たずに見える (PR #154 gate round 1 obj 1)。
    Pinned by ``tests/unit/test_decision_unspawnable_next.py::
    test_mid_body_line_warning_is_rendered_by_the_server``.
    """
    effective = unspawnable_key(effective_target(next_participant, body), spawn_blocked)
    keys: list[str] = []
    for name in _standalone_next_targets(body):
        key = unspawnable_key(name, spawn_blocked)
        if key is not None and key != effective and key not in keys:
            keys.append(key)
    return keys


def unspawnable_mention_text(keys: list[str]) -> str:
    """本文の途中の行への警告文。``decision.js`` の同じ文と揃える。"""
    if not keys:
        return ""
    return (
        f"本文の NEXT: 行の {', '.join(keys)} は自動では起動されません"
        "（今の宛先には効かない行です）。"
    )


def unspawnable_ack_refusal(
    *,
    spawn_blocked: dict[str, str] | None,
    next_participant: str,
    body: str,
    ack: str,
) -> tuple[str | None, str]:
    """起動できない実効宛先への送信を、確認が無ければ拒否する理由。

    Returns ``(refusal, ack_target)``。``refusal`` が ``None`` なら通す。
    ``ack_target`` は確認を求める宛先の正規化キー (拒否しないときは空)。

    - 判定が無い (``spawn_blocked is None``) → 通す (推測で止めない)。
    - 実効宛先が起動できない名前で、``ack`` がその正規化キーと一致しない →
      拒否。確認値を宛先に結び付けるので、Fermi を確認した後に別の起動
      できない名前へ変えると、前の確認では通らない (msg-2073 obj 1)。
    - 本文の途中の行だけが起動できない名前を指す場合は確認を求めない
      (Conductor はその行を読まない)。

    Pinned by ``tests/unit/test_decision_unspawnable_next.py``:
    ``test_ack_for_another_target_does_not_carry_over``,
    ``test_body_last_next_line_needs_ack_and_rebinds_on_edit``,
    ``test_mid_body_line_alone_needs_no_ack``,
    ``test_spawnable_target_and_human_need_no_ack``,
    ``test_no_verdict_needs_no_ack``.
    """
    key = unspawnable_key(effective_target(next_participant, body), spawn_blocked)
    if key is None:
        return None, ""
    if normalize_identity_key(ack) == key:
        return None, key
    return (
        f"{UNSPAWNABLE_WARNING} 送るときは「確認しました」に印を付けてください。",
        key,
    )


def _compose_decision_body(content: str, freeform: str) -> str:
    """判断ページ由来の POST で ``content`` と ``_freeform`` を 1 本にする。

    spec §3.3:
      - `content` が空 → `_freeform` のみ
      - `_freeform` が空 → `content` のみ (= 現行と同一の本文)
      - どちらも空 → `""` のまま下流に渡す (新たに拒否を作らない)
      - 両方 → ``f"{content}\\n\\n{freeform}"``

    I-6 (原文を保つ): trim しない。連結のみ。
    """
    if not content and not freeform:
        return ""
    if not content:
        return freeform
    if not freeform:
        return content
    return f"{content}\n\n{freeform}"


def _maybe_append_next(body: str, next_participant: str) -> str:
    """D-30: 単独行 handoff-target が無いときだけ末尾に空行 + 1 行追記する。

    - 人の文章そのものは 1 文字も変えない (I-6)。追記は末尾への連結のみ、trim もしない。
    - ``next_participant`` が空なら追記しない (追記する名前が無い)。
    - 単独行 handoff-target が既にあれば追記しない (last-wins parser を黙って上書きしない)。

    **判定と literal の集約先**: msg-072 §1 の enforcement-code 3 ファイル制約
    (adapter / MCP tool / chatroom_writes) に literal を持ち込まないため、この
    module に集約する (module docstring §「D-26' の 4 分岐」参照)。
    """
    if not next_participant:
        return body
    if _has_standalone_next_line(body):
        return body
    if not body:
        return f"{_NEXT_KEYWORD} {next_participant}"
    return f"{body}\n\n{_NEXT_KEYWORD} {next_participant}"


def compose_decision_post(content: str, freeform: str, next_participant: str) -> str:
    """判断ページ由来の POST が実際に投稿する本文 (``post_message`` の合成をこの 1 関数で行う)。

    「自由記述のみ」の選択肢 (``_FREEFORM_ONLY_VALUE``) を空へ戻し、
    :func:`_compose_decision_body` で連結し、:func:`_maybe_append_next` で宛先を足す。
    カード単体の送信 (``chatroom_writes.post_message``) とまとめて承認のプレビュー
    (``decision_bulk.sent_text``) が共に呼ぶ ∴ 順序と正規化は 1 箇所にしかない。
    Pinned by tests/unit/test_decision_bulk.py::test_bulk_precedent_card_end_to_end.
    """
    working = "" if content == _FREEFORM_ONLY_VALUE else content
    return _maybe_append_next(_compose_decision_body(working, freeform), next_participant)


def _is_parked_to_human(last_msg: dict[str, Any]) -> bool:
    """最終 msg が human 宛の駐機を表しているか。

    1. 構造化 ``next_participant`` field が human を指す → True (第一根拠)。
    2. field を持たない旧 msg に限り、本文の単独行 handoff-target = human を fallback。

    第一根拠を優先することで、mindwire (``parked_humans.py``) と magickit が
    同じ構造化データを見る形になる ∴ 乖離余地は fallback 経路にだけ残る。
    """
    np = last_msg.get("next_participant")
    if isinstance(np, str) and np:
        # field が明示されているなら fallback を見に行かない。
        # human 宛でなければここで駐機ではない (別の identity 宛の handoff)。
        return np.lower() in _HUMAN_IDENTITIES
    # field 無し (= 旧 msg) → 本文 fallback
    body = str(last_msg.get("content") or "")
    # 単独行の handoff-target が human を名指ししているかを見る。
    fallback_re = re.compile(
        rf"^\s*{re.escape(_NEXT_KEYWORD)}\s*human\s*$", re.IGNORECASE
    )
    for line in body.splitlines():
        if fallback_re.match(line):
            return True
    return False


def _parked_author(last_msg: dict[str, Any]) -> str:
    """駐機 msg の著者 (select の既定値 / D-30 追記名)。

    Bohr §4: 「select の既定値は駐機 msg の著者で、D-30 が追記する名前と同じ値を
    使う (2 箇所で別々に決めない)」。ユーザが select を変えれば D-30 の値も追従する。
    """
    return str(last_msg.get("author") or "")


def _candidate_authors(
    messages: list[dict[str, Any]], parked_author: str
) -> list[str]:
    """「次の担当」の候補。**設定リストがそのまま候補。**

    引数は後方互換のために残してあるが読まない。2026-09-14 まではここが
    「スレッドの発言者 + ``human``」を返していて、**候補がスレッドの状態から
    生えていた**。それが誤りだった理由は 2 つある。

    - 機械側の役が候補に入る。材料付きスレッド 20 本の実測で、発言者には
      ``pr-gate-relay`` が 129 回、``orchestrator`` / ``operator-lane`` も
      現れる。人の判断を ``orchestrator`` に手渡せる選択肢が出ていた。
    - **スレッドが名指している当人が選べない。** ``Fermi`` はどのスレッドでも
      発言していないので候補に一度も入らなかった。``NEXT: Heisenberg`` の
      スレッドで Heisenberg が選べない、も同じ形で起きていた。

    カードが人に回った時点で、その人は**誰にでも**回せる ∴ 候補は「誰が喋った
    か」ではなく「誰に回してよいか」で、それは magickit 側の設定
    (``decision_next_participant_choices``) が持つ。mindwire の roster の写し
    ではない ——— roster は「ループが誰を起動できるか」で、別の問い。

    未登録の名前はこの後 ``_participant_choices_registered`` (D-36 / D-38
    fail-closed) が落とす。ここは候補の**出どころ**であって認可ではない。
    """
    seen: dict[str, None] = {}
    for name in get_settings().decision_next_participant_choices:
        cleaned = str(name or "").strip()
        if cleaned and cleaned not in seen:
            seen[cleaned] = None
    return list(seen.keys())


#: I-20 sentinel value for the "宛先を送らない" select option (msg-146 §3).
#: Wire value is the empty string, which is what ``_check_next_participant``
#: already treats as caller opt-out (single-source: the same rule the MCP
#: tool uses). The visible label is separate — see the template's option
#: rendering. Do **NOT** invent a distinct non-empty sentinel: that would
#: mean two ways to spell "no target" and the POST-time gate would have to
#: learn about it.
NO_TARGET_VALUE = ""
NO_TARGET_LABEL = "宛先を送らない (本文の NEXT: 行に従う)"

#: I-20 error message shown when the human picked "宛先を送らない" but did
#: not put a standalone handoff-target line in the body (msg-146 §3 I-20).
#: **Kept here** because ``NEXT:`` is a consumer-routing literal and
#: ``chatroom_writes.py`` is on the msg-072 §1 no-vocabulary list. The
#: message names both remedies (spec I-20 逐語).
NO_TARGET_AND_NO_BODY_HANDOFF_MESSAGE = (
    "宛先が指定されていません。"
    "select で送り先を選ぶか、"
    f"自由記述に単独行で ``{_NEXT_KEYWORD} <名前>`` を書いてください。"
)

#: I-20 error message for a body whose last standalone handoff-target line
#: names the retired ``none`` (T-done-disposition-auto-close msg-9235 §4-1).
#: mindwire refuses that form from its boundary-5 cutoff on, so the page
#: refuses it at the source and names the two ways to write it instead.
RETIRED_NONE_HANDOFF_MESSAGE = (
    f"``{_NEXT_KEYWORD} {_RETIRED_NONE_TARGET}`` は廃止した書き方で、送信できません。"
    f"決着なら最後の行を ``{_STOP_DONE_LINE}`` にして、"
    f"その後に ``{_NEXT_KEYWORD}`` 行を書かないでください。"
    f"次に動く人がいるなら ``{_NEXT_KEYWORD} <名前>`` を書いてください。"
)

#: I-12 sentinel for the "自由記述だけで送る" radio (spec §3.1a).
#: Also imported by ``chatroom_writes`` for handler-side normalisation —
#: keep exactly one literal spelling of this string in the codebase so a
#: template edit and a handler edit cannot silently drift apart. The
#: handler side's constant (``_FREEFORM_ONLY_SENTINEL`` in
#: ``chatroom_writes``) re-imports this to preserve that invariant.
_FREEFORM_ONLY_VALUE = "(自由記述のみ)"


class _LookupVerdict:
    """Three-value verdict for D-38 (spec msg-146 §3).

    - ``REGISTERED``: Prismind answered ``found=True``.
    - ``UNREGISTERED``: Prismind answered ``found=False`` (a real "no").
    - ``UNKNOWN``: Prismind gave no usable verdict (outage / timeout /
      contract violation / render-budget exhausted). D-38 fail-closed:
      the caller drops these rather than treating them as UNREGISTERED
      (an outage would falsely evict all valid candidates) or as
      REGISTERED (that is the "we can't measure so let it in" trap this
      whole spec was written to stop).
    """

    REGISTERED = "registered"
    UNREGISTERED = "unregistered"
    UNKNOWN = "unknown"


#: Per-lookup timeout (seconds). Deliberately short: the adapter's own
#: default is 240--360s (CLAUDE.md), which would let a slow Prismind
#: freeze the whole judgement page. This bound is applied per candidate;
#: exceeding it lands the candidate on the UNKNOWN branch (D-38).
_LOOKUP_TIMEOUT_S = 1.0

#: Per-render total budget (seconds). Once exhausted, remaining
#: candidates are counted as UNKNOWN without a Prismind call at all.
#: Chosen so a fully-cold render on a 4-candidate thread stays under 5s
#: end-to-end even in the worst case (each lookup at ``_LOOKUP_TIMEOUT_S``).
_RENDER_BUDGET_S = 4.0


async def _resolve_identity(name: str):
    """Thin wrapper around ``chatroom_tools._lookup_identity``.

    Exists so unit tests can stub the render-critical-path Prismind
    lookup by patching **this module's** binding without polluting
    ``chatroom_tools._lookup_identity`` — the latter is what the
    role / next_participant / pr-gate tests deliberately drive through
    mocked ``_prismind_adapter``. Two consumers, one function, but the
    tests need to swap them independently.
    """
    return await chatroom_tools._lookup_identity(name)


async def _lookup_one_with_budget(
    name: str, deadline: float
) -> str:
    """Look up one identity and coerce the result into a 3-value verdict.

    Applies both the per-lookup timeout and the per-render deadline so
    Prismind slowness cannot compound across candidates. Missing verdict
    (``unavailable_reason``) is UNKNOWN so the caller drops it (D-38
    fail-closed).
    """
    remaining = deadline - time.monotonic()
    if remaining <= 0:
        return _LookupVerdict.UNKNOWN
    timeout = min(_LOOKUP_TIMEOUT_S, remaining)
    try:
        lookup = await asyncio.wait_for(
            _resolve_identity(name), timeout=timeout
        )
    except asyncio.TimeoutError:
        return _LookupVerdict.UNKNOWN
    except Exception as e:  # noqa: BLE001 - adapter can raise transport errors
        logger.warning(
            "identity lookup raised", name=name, error=str(e)
        )
        return _LookupVerdict.UNKNOWN
    if lookup.is_unavailable:
        return _LookupVerdict.UNKNOWN
    return _LookupVerdict.REGISTERED if lookup.found else _LookupVerdict.UNREGISTERED


async def _participant_choices_registered(
    messages: list[dict[str, Any]], parked_author: str
) -> tuple[list[str], set[str], bool, bool]:
    """Return the registered subset of the candidate list (I-19 / D-37 / D-38).

    Returns ``(choices, unknown_names, any_unknown)``:

    - ``choices`` is the ordered list of identity names to place in the
      select. It contains only names whose verdict is REGISTERED (D-36:
      no denylist). ``parked_author`` retains index 0 iff it is
      REGISTERED — see D-37 for what to do when it is not.
    - ``unknown_names`` is the set of candidates whose verdict was
      UNKNOWN (dropped from ``choices`` per D-38 fail-closed). The
      caller uses this to decide whether to show the "verification
      unavailable" notice (msg-146 §3 D-38 degradation copy).
    - ``any_unknown`` is a convenience flag; true iff Prismind was
      unreachable for at least one candidate.

    I-19: the verdict comes from ``chatroom_tools._lookup_identity``,
    the exact function the POST-time gate calls. A second implementation
    would drift from the contract check msg-044 §6.4 pinned; reusing it
    is what makes the "shown here ⟹ accepted at POST" property hold on
    the same day.

    D-38 (fail-closed on UNKNOWN): a permissive fallback here would let a
    Prismind outage silently disarm the very gate that filtered the
    select in the first place — and the classic symptom is "select is
    fine on the day the outage lasted 30s, catastrophic the day it
    lasted 3 hours" (the outage falsely elects every candidate). The
    corresponding UI copy is a 1-line notice; see the template.
    """
    candidates = _candidate_authors(messages, parked_author)
    deadline = time.monotonic() + _RENDER_BUDGET_S
    # Sequential rather than gathered: the render budget is a wall-clock
    # bound, not a per-call one. Under a Prismind outage every call goes
    # to its own timeout, so gathering them costs 4 × N seconds in the
    # worst case; sequential+deadline caps the total at the budget. The
    # normal (healthy Prismind) case is a few ms per lookup, well within
    # the budget for the small candidate counts this page sees.
    choices: list[str] = []
    unknown: set[str] = set()
    # D-37: track the parked author's own verdict. Distinct from
    # membership in ``choices`` because the caller needs to distinguish
    # "we lost the default because Prismind timed out" (UNKNOWN → D-38
    # line, "try again") from "we lost the default because this exact
    # name is not registered" (UNREGISTERED → D-37 line, "register or
    # pick another"). Two different remedies ∴ two different lines.
    parked_verdict: str | None = None
    for name in candidates:
        verdict = await _lookup_one_with_budget(name, deadline)
        if name == parked_author:
            parked_verdict = verdict
        if verdict == _LookupVerdict.REGISTERED:
            choices.append(name)
        elif verdict == _LookupVerdict.UNKNOWN:
            unknown.add(name)
        # UNREGISTERED is silently dropped — that is the point of the filter.
    # D-37 の 4 つ目の戻り値 (``parked_author_unregistered``) は 2026-09-14 に
    # 撤去した。あれは「既定を駐機著者に置き、置けないときだけ降格した」理由を
    # 画面に出すためのもので、既定が常に sentinel になった今は**説明する対象が
    # 存在しない**。降格が起きないのだから降格の理由も無い。
    # D-38 の ``unknown`` / ``any_unknown`` は別物なので残る (Prismind が
    # 読めなかった、は依然として起きるし、再試行で変わりうる)。
    del parked_verdict
    return choices, unknown, bool(unknown)


def _resolve_default_target(
    parked_author: str, choices: list[str]
) -> str:
    """既定はいつでも「宛先を送らない」。**選ぶのは人。**

    D-37 は駐機 msg の著者を既定に置き、著者が候補に無いときだけ sentinel へ
    降格していた。候補が設定リストになった今、著者を既定にする根拠は消えた
    ——— そして残すと**積極的に誤導する**: ``NEXT: Heisenberg`` と書いてある
    スレッドで、既定が著者の ``Bohr`` になる。読み手が何も触らずに送れば、
    スレッドが名指していない相手に回る。

    sentinel を既定にすると、何も選ばなければ ``content`` の本文にある
    ``NEXT:`` 行がそのまま効く ∴ 「触らなければスレッドの指示どおり」になる。

    引数は後方互換のために残す。D-37 の「``human`` を黙って既定にしない」は
    そのまま成立している ——— 既定は誰でもない。

    **2026-12-06 以降、判断 UI (judgement) はこれを使わない。** 選択肢の本文に
    ``NEXT:`` 行は無い ∴ 触らずに送ると I-20 で必ず拒否され、実質「毎回選べ」
    だった。判断 UI の既定は :mod:`magickit.web.decision_next` (選択肢ごとの
    推定 → 直前に作業していた人) が決める。ここに残るのは「判断待ちでは
    ありません」の書き足しフォームだけ。
    """
    return NO_TARGET_VALUE


def _head_msg_id_from_thread(thread_meta: dict[str, Any]) -> str | None:
    """Return the head msg id (``thread.last_msg_id``) or ``None``.

    spec ``S5-decision-materials.md`` §3.1: freshness SOT is the thread
    rollup, not ``messages[-1].msg_id``. The rollup is mode-independent
    (``chatroom.py`` L1678-1682 docstring); using ``messages[-1]`` makes
    the classification depend on whether the messages list happens to be
    windowed, and a future caller changing ``mode=`` would silently
    invalidate freshness.

    Missing / null / empty string all collapse to ``None`` -- the caller
    must treat that as "we don't know" and **fall to J-stale, not J-fresh**
    (fail-to-stale, spec §3.2). The value of the fallback is that P-9
    ("last_msg_id exists in live") breaking never expresses as J-fresh
    silently returning an old material.
    """
    value = thread_meta.get("last_msg_id")
    if not isinstance(value, str):
        return None
    stripped = value.strip()
    return stripped or None


def _classify_judgement_state(
    material: dict[str, Any] | None,
    head_msg_id: str | None,
) -> str:
    """Return one of ``"fresh"`` / ``"stale"`` / ``"absent"``.

    spec §3 ordering:

    1. No material stored → ``"absent"``.
    2. Material stored, but head unknown → ``"stale"`` (fail-to-stale).
    3. ``material.head_msg_id`` matches ``head_msg_id`` (byte-for-byte,
       no normalization) → ``"fresh"``.
    4. Otherwise → ``"stale"``.

    The comparison is a plain ``==`` on strings. Normalization is
    deliberately absent -- see spec §3.1 ("comparing after normalization
    would interpret the other side's internal representation, which
    msg-111 §3 forbids").
    """
    if material is None:
        return "absent"
    if head_msg_id is None:
        return "stale"
    material_head = material.get("head_msg_id")
    if not isinstance(material_head, str) or material_head != head_msg_id:
        return "stale"
    return "fresh"


#: 送信時に、表示したカードと今のカードが同じかを照らすための文言
#: (T-conductor-transition-table-post-fields 設計 v2 Obj-1-1)。
SHOWN_CARD_CHANGED_NOTICE = (
    "表示したカードが今も同じだと確かめられませんでした"
    "（判断材料かスレッドが更新されたか、読めませんでした）。"
    "送信していません。今の内容を確かめてから、もう一度送ってください。"
)


def material_version_digest(material: dict[str, Any] | None) -> str:
    """Return a digest that names one exact stored version of the material.

    Why not the material's ``signature``: it is supplied by the producer and
    Magickit cannot tell which fields it covers (Einstein, design v2 review,
    A1). ``decision_materials`` is an UPSERT on (project, thread_id), so the
    same ``head_msg_id`` can be overwritten with different options or
    targets. The digest is taken over every field the store returns
    (``signature`` and ``stored_at`` included), so any overwrite -- and any
    field added to the store later -- changes it. Pinned by
    ``tests/unit/test_decision_shown_card_check.py::test_digest_changes_when_any_field_changes``.
    """
    if material is None:
        return ""
    canonical = json.dumps(
        material, sort_keys=True, ensure_ascii=False, separators=(",", ":"),
        default=str,
    )
    return hashlib.sha256(canonical.encode("utf-8")).hexdigest()


def shown_card_refusal(
    *,
    material: dict[str, Any] | None,
    thread_head_msg_id: str | None,
    shown_head_msg_id: str | None,
    shown_material_digest: str | None,
) -> str | None:
    """Refuse a decision post whose card changed after it was shown.

    Only a form rendered in J-fresh carries ``_shown_material_digest``; a form
    without it (J-stale / J-absent cards, the bulk approval, the plain
    ``/ui`` compose form) is not checked here and keeps today's behaviour.
    When it is present, the post is refused unless all of these hold at
    submit time: the material exists, its digest equals the shown one, its
    ``head_msg_id`` equals the shown one, and the thread head still equals
    it (fail-to-stale: an unreadable thread head refuses). Pinned by
    ``tests/unit/test_decision_shown_card_check.py``.

    This is a best-effort check at the reads the caller makes, not a
    commit-time guarantee: a change after those reads and before the post
    is not caught (see ``chatroom_writes.post_message``).
    """
    if not shown_material_digest:
        return None
    if material is None:
        return SHOWN_CARD_CHANGED_NOTICE
    if material_version_digest(material) != shown_material_digest:
        return SHOWN_CARD_CHANGED_NOTICE
    if not shown_head_msg_id or material.get("head_msg_id") != shown_head_msg_id:
        return SHOWN_CARD_CHANGED_NOTICE
    if thread_head_msg_id is None or thread_head_msg_id != shown_head_msg_id:
        return SHOWN_CARD_CHANGED_NOTICE
    return None


# ---------------------------------------------------------------------------
# N-1〜N-8: 「判断待ちではありません」を 3 状態に割る (msg-136 / msg-137 / Einstein)
# ---------------------------------------------------------------------------
#
# 発端 msg-136: 「判断しろ」と言われて開いた先に何も無い、が続くと通知経路
# 全体が読まれなくなる ∴ 「判断待ちではありません」を 3 状態に割り、それぞれ
# 根拠のある文言を出す (spirrow-mindwire T-human-terminal-overuse msg-882 の
# 「常時点灯する列は読まれなくなる」原則の実体化)。
#
# 設計は Bohr msg-137、Einstein msg (Objection: closed thread) で closed 対応を
# 追加。判定は純関数 1 本に閉じる (テスト可能性・追加の外部 I/O 0)。

#: 判定できない reason enum. **UI 側で reason ごとに 1 行を出す** (msg-137 §5)。
_NW_STORE_UNAVAILABLE = "store_unavailable"
_NW_NO_MATERIAL = "no_material"
_NW_MATERIAL_HEAD_UNREADABLE = "material_head_unreadable"
_NW_NO_MESSAGES = "no_messages"
_NW_HEAD_NOT_IN_WINDOW = "head_not_in_window"
_NW_TAIL_INCOMPLETE = "tail_incomplete"
_NW_HEAD_IS_CURRENT = "head_is_current"


def _classify_not_waiting(
    material: dict[str, Any] | None,
    material_ok: bool,
    messages: list[dict[str, Any]],
    thread_head: str | None,
) -> tuple[str, dict[str, Any]]:
    """「判断待ちではありません」の 3 状態を返す (総関数)。

    Returns ``(state, evidence_or_reason)`` where ``state`` is one of:

    - ``"answered"``: material の ``head_msg_id`` より後ろに human の
      ``type == "decide"`` msg が窓内にある。``evidence`` は該当する
      **最初の** 1 通 (msg_id / author / timestamp を UI で描画)。
    - ``"advanced"``: head は動いたが window の末尾は権威と一致し、その
      間に human decide は無い → 「その後スレッドが進んでいます」。
    - ``"undetermined"``: 判定できない (材料が無い / 窓が届かない / 末尾
      不完全 / head が最終)。**現行の「判断待ちではありません」文言を
      出しつつ、reason ごとの 1 行を添える** (msg-137 §5)。

    判定順序自体が仕様 (msg-137 §1):

    1. ``material_ok`` が偽 → ``undetermined / store_unavailable``
    2. ``material`` が無い → ``undetermined / no_material``
    3. ``material.head_msg_id`` が非空 str でない → ``undetermined /
       material_head_unreadable`` (schema 上到達不能だが総関数化のため置く)
    4. ``messages`` が空 → ``undetermined / no_messages``
    5. head が ``messages`` の ``msg_id`` に存在しない → ``undetermined /
       head_not_in_window``
    6. head 以降に ``author ∈ HUMAN_IDENTITY_NAMES ∧ type == "decide"`` が
       あれば → ``answered`` (最初の 1 通)
    7. 6 の後は否定の主張 ∴ 窓の末尾完全性を要求する。
       ``messages[-1].msg_id != thread_head`` → ``undetermined /
       tail_incomplete``
    8. head の後ろに msg がある → ``advanced``
    9. head が最終 msg (後ろが空) → ``undetermined / head_is_current``

    **不変条件** (msg-137 §2 の中心規律):
        肯定の主張には証拠が要る (6)。否定の主張には完全性が要る (7)。
        どちらも満たせないものは全部 ``undetermined`` に落とす。
    """
    # (1) 材料ストアが読めなかった
    if not material_ok:
        return "undetermined", {"reason": _NW_STORE_UNAVAILABLE}
    # (2) 材料が無い
    if material is None:
        return "undetermined", {"reason": _NW_NO_MATERIAL}
    # (3) 材料の head_msg_id が読めない (schema 上到達不能だが暗黙 fall-through
    # を作らない)
    head = material.get("head_msg_id")
    if not isinstance(head, str) or not head:
        return "undetermined", {"reason": _NW_MATERIAL_HEAD_UNREADABLE}
    # (4) messages が空
    if not messages:
        return "undetermined", {"reason": _NW_NO_MESSAGES}
    # (5) 所属テスト: head が窓内に無い
    # msg_id はリストの契約 (Conclair は msg_id 昇順で返す) ∴ 「順序は契約から
    # 取り、値の意味は取らない」(msg-137 §3)。数値 parse をしない。
    head_index: int | None = None
    for i, msg in enumerate(messages):
        if str(msg.get("msg_id") or "") == head:
            head_index = i
            break
    if head_index is None:
        return "undetermined", {"reason": _NW_HEAD_NOT_IN_WINDOW}
    after = messages[head_index + 1 :]
    # (6) 肯定側: 証拠 msg があれば末尾完全性を要求せず answered
    for msg in after:
        if _is_human_decide(msg):
            return "answered", {
                "msg_id": str(msg.get("msg_id") or ""),
                "author": str(msg.get("author") or ""),
                "timestamp": _msg_timestamp(msg),
            }
    # (7) 否定側: 末尾完全性を要求する (msg-137 §1 の 7 の位置)
    tail = str(messages[-1].get("msg_id") or "")
    if not thread_head or not tail or tail != thread_head:
        return "undetermined", {"reason": _NW_TAIL_INCOMPLETE}
    # (8) 後ろに msg がある → advanced
    if after:
        return "advanced", {"thread_head": thread_head, "material_head": head}
    # (9) 後ろが空 → head が最終 = 通知が指していた msg が判断を求めていない
    return "undetermined", {"reason": _NW_HEAD_IS_CURRENT}


def _is_human_decide(msg: dict[str, Any]) -> bool:
    """``author ∈ HUMAN_IDENTITY_NAMES`` かつ ``type == "decide"`` か。

    msg-137 §4: **構造化 field のみ**。本文 fallback は作らない。「回答済み」
    に対応する本文規約は存在せず、fallback は「散文から意図を推定する」形
    になり、本スレッドが止めようとしている失敗そのもの (根拠のない断定)。

    - ``author`` は ``_is_parked_to_human`` と同じく ``lower()`` で扱う (2 箇所
      で別の規則を持たない)。
    - ``type`` は case 完全一致。Conclair は enum ∴ 大小が変わっていたら契約
      変更で、黙って吸収せず「回答済みでない」= 安全側に出す。
    - **field 名は ``type``** (msg-137 実測 (d): MCP 引数名は ``msg_type``、
      保存・返却 field は ``type``)。``msg_type`` だけの msg は検出しない。
    """
    author = str(msg.get("author") or "").strip().lower()
    if author not in _HUMAN_IDENTITIES:
        return False
    msg_type = str(msg.get("type") or "")
    return msg_type == "decide"


#: msg の投稿時刻を拾う候補 field。G-2 (T-not-waiting-conclair-contract-
#: assumptions Bohr §4): Conclair の serializer を実測した結果、message 側の
#: 時刻 field は ``timestamp`` の 1 本 (``schemas/message.py:24`` 必須)。
#: ``created_at`` は ``Thread`` metadata の field で message には存在しない
#: (``schemas/thread.py:56``) ∴ 旧 fallback 連鎖 ``("created_at", "timestamp")``
#: は別エンティティの key を先に引く形になっていた。中間の推測段は落とし、
#: 最終安全弁 (``None`` を返して UI 側で欄ごと省く: msg-137 §5 N-6) は残す。
_MSG_TIMESTAMP_FIELDS = ("timestamp",)


def _msg_timestamp(msg: dict[str, Any]) -> str | None:
    """Return the msg's timestamp string, or ``None`` if no known field carries it.

    See ``_MSG_TIMESTAMP_FIELDS``. Returning ``None`` is the intended
    fallback — the UI drops the timestamp column rather than writing
    「不明」(msg-137 §5 N-6).

    G-2 note: ``timestamp`` は **caller-supplied** な表示用 field
    (``api/messages.py:69`` / ``schemas/thread.py:40``) ∴ 「誰がいつ答えたか」
    の表示には十分だが、msg の順序判定の権威ではない
    (``services/thread_rollup.py:98-108``: caller-supplied 時刻順と thread
    rollup の順序は食い違ってよいと明記)。後の読者がここを順序の根拠に
    使わないよう明記する。``isinstance(v, str)`` ガードは契約違反時
    (Conclair が別型を返した場合) の安全弁として残す。
    """
    for f in _MSG_TIMESTAMP_FIELDS:
        v = msg.get(f)
        if isinstance(v, str) and v:
            return v
    return None


def _default_next_participant_for_not_waiting(
    messages: list[dict[str, Any]],
) -> str:
    """N-7: not_waiting のフォームの ``next_participant`` 既定値。

    msg-137 §5: 「いまスレッドが待っている相手」に返すのが正しい宛先で、
    駐機が無いこの分岐で ``_parked_author`` を流用すると意味がずれる ∴
    最終 msg の構造化 ``next_participant``、無ければ最終 msg の著者。
    どちらも空なら空文字 (template 側で participant_choices の先頭が
    selected される)。
    """
    if not messages:
        return ""
    last = messages[-1]
    np = last.get("next_participant")
    if isinstance(np, str) and np:
        return np
    return str(last.get("author") or "")


#: G-1 (T-not-waiting-conclair-contract-assumptions): thread status を
#: フォーム描画側で解釈する 3 値。旧 ``_thread_is_closed`` (bool) は
#: 「listed でも closed でもない未知 status を "active 相当" として描画する」
#: と静かに前提していた ∴ Conclair が enum を増やしたときに magickit が
#: 嘘の導線 (投稿しても無効になる form) を描く経路が残っていた。3 値化で
#: 「open」「closed」「unknown」を分け、unknown は描画しないが「クローズ」
#: とも断定しない (§1 の N-2: 否定の主張には完全性が要る)。
_ThreadWriteState = Literal["open", "closed", "unknown"]

#: Conclair の thread status enum を magickit が解釈できる 3 値に写す表。
#:
#: - ``open`` (フォームを描く): ``active`` / ``awaiting_reply`` / ``parked``。
#:   ``parked`` を open に残すのは、駐機は「条件が満たされたら再起動する」
#:   ためにあり、書き込みが正常運転だから (Conclair 自身の UI
#:   ``templates/thread_detail.html:59`` でも parked に form を出す)。
#: - ``closed`` (フォームを描かない + 「クローズされています」文言):
#:   ``resolved`` / ``superseded``。これは断定してよい — Conclair の enum
#:   で terminal と定義された値。
#: - ``unknown`` (フォームを描かない + 別文言): 上表に無い任意の str /
#:   欠落 / 非 str。magickit が知らない状態を「クローズされた」と嘘の
#:   断定に落とさないためのバケット。§1 N-2 の「否定の主張には完全性が
#:   要る」を、我々が持っていない完全性を装わずに満たす。
_THREAD_STATUS_OPEN = frozenset({"active", "awaiting_reply", "parked"})
_THREAD_STATUS_CLOSED = frozenset({"resolved", "superseded"})


def _thread_write_state(thread_meta: dict[str, Any]) -> _ThreadWriteState:
    """判断ページの投稿フォームを描く/描かないを決める 3 値判定。

    G-1 (T-not-waiting-conclair-contract-assumptions): 旧
    ``_thread_is_closed`` (bool) の denylist 前提を反転した allowlist 判定。

    - ``open``: Conclair enum のうち書き込みが正常運転な 3 値
      (``active`` / ``awaiting_reply`` / ``parked``)。フォームを描く。
    - ``closed``: Conclair enum のうち terminal な 2 値
      (``resolved`` / ``superseded``)。フォームを描かず、既存の
      「クローズされています」文言を出す。
    - ``unknown``: 上記いずれでもない — 未知の status 値、欠落、非 str。
      フォームを描かないが「クローズ」とは書かない (別文言) —
      「magickit は解釈できません」+ chatroom への導線。

    R4 (Einstein BLOCKING): 判定は not_waiting / judgement 両分岐で
    同じ規則を使う。not_waiting だけを塞いでも、judgement 分岐から
    resolved スレッドへ同じ ``type=decide`` を送れる経路が残る (Bohr
    §1 (b)(d) の一次照合)。
    """
    status = thread_meta.get("status")
    if not isinstance(status, str):
        return "unknown"
    if status in _THREAD_STATUS_OPEN:
        return "open"
    if status in _THREAD_STATUS_CLOSED:
        return "closed"
    return "unknown"


def _thread_page_url(project: str, thread_id: str) -> str:
    """スレッドを読むページ = Magickit のチャットルーム (``/dashboard/chatroom``)。

    2026-12-06 までは Conclair の ``/ui`` を指していた。``/ui`` は Magickit の
    サイドバーを持たない別の画面で、判断を送ったあとそこに着地すると戻る手段が
    ブラウザの「戻る」しか無かった (Takahito:「Conclair のスレッド表示も
    magickit のページとして表示してほしい」)。再設計 ④ でスレッドは
    Magickit の中で読めるようになっている ∴ 行き先をそちらにする。

    ``quote(safe="")`` で値を自前 encode するのは従来どおり。``#<msg_id>`` を
    後ろに足して使う呼び出し側がある (``static/js/chatroom.js`` がその発言まで
    送る)。
    """
    return (
        f"/dashboard/chatroom?project={quote(project, safe='')}"
        f"&thread={quote(thread_id, safe='')}"
    )


#: 判断ページから ``STOP: done`` で終わり close しない投稿が成功したとき、
#: 着地先 (受信箱 / スレッドのページ / ラベル画面) に出す 1 行。
#: T-decision-page-stop-done-close-hint (起票 msg-2078 の逐語、設計 msg-2156 /
#: msg-2158 4')。文面はこの定数にだけある: URL が運ぶのは下の固定の識別値で、
#: 文面そのものは運ばない ∴ query を細工しても別の文面は出せない
#: (tests/unit/test_stop_done_close_hint.py::test_a_crafted_hint_value_shows_nothing)。
STOP_DONE_OPEN_HINT = (
    "STOP: done を記録しました。このスレッドは自動では close されません。"
    "閉じるには、権限のある owner による close が必要です。"
)
#: 303 の行き先に付ける query の名前と値。``posted_`` で始める: 受信箱の
#: ``inbox.js`` は表示のあと ``posted_*`` を URL から外す ∴ 再読み込みで出し直さない。
POSTED_HINT_PARAM = "posted_hint"
STOP_DONE_OPEN_HINT_VALUE = "stop_done_open"


def wants_stop_done_hint(body: str, closes_thread_norm: str | None) -> bool:
    """送った本文が決着の終端形で終わり、close を伴わないか。

    判断ページ経路で投稿が成功した後にだけ呼ぶ (呼び出し側の責務)。本文の
    判定は ``_ends_with_stop_done`` と同じ規則 (mindwire が決着と読む形)。
    owner や権限は見ない: 文面は owner の種類で変わらない。
    """
    return closes_thread_norm is None and _ends_with_stop_done(body)


def stop_done_hint(request: Request) -> str | None:
    """query の ``posted_hint`` が固定の識別値と完全一致するときだけ文面を返す。

    それ以外の値・値なしは ``None``。表示する 3 画面 (受信箱・チャットルーム・
    ラベル画面) はすべてこれを呼ぶ (判定を 1 か所に置く)。
    """
    if request.query_params.get(POSTED_HINT_PARAM) == STOP_DONE_OPEN_HINT_VALUE:
        return STOP_DONE_OPEN_HINT
    return None


def _conclair_thread_url(project: str, thread_id: str) -> str:
    """Conclair 自身のスレッド画面 (``/ui``。Magickit の proxy 越し)。

    Magickit のチャットルームが「Conclair UI で開く」として出すだけ。それ以外の
    リンクは :func:`_thread_page_url` (Magickit の中) を使う。
    """
    return f"/ui/projects/{quote(project, safe='')}/threads/{quote(thread_id, safe='')}"


async def _load_material(
    project: str, thread_id: str
) -> tuple[dict[str, Any] | None, bool]:
    """材料 store の 1 read を try/except に包む共通ヘルパ (msg-137 §6)。

    Returns ``(material, ok)``:

    - ``ok=True, material=dict``: 材料あり
    - ``ok=True, material=None``: 材料なし (row 不在)
    - ``ok=False, material=None``: store が例外 (fail-to-<something>)

    判断 UI 側 (``material_state``) は既存挙動を保つため ``ok`` を読まない
    (store 例外 → J-absent のまま)。新分岐 (``_classify_not_waiting``) だけが
    ``ok`` を読んで ``store_unavailable`` を区別する。既存の J-* テストが
    behavior-preserving の回帰ガード。
    """
    try:
        store = _get_material_store()
        material = await store.get_material(project=project, thread_id=thread_id)
    except Exception as e:  # noqa: BLE001
        logger.warning(
            "decision page: material lookup raised",
            project=project, thread_id=thread_id, error=str(e),
        )
        return None, False
    return material, True


def _choice_options_from_material(material: dict[str, Any] | None) -> list[dict[str, str]]:
    """Derive the judgement page's choice buttons from composer material.

    spec §4.1: the hardcoded 2-choice fallback is **abolished** (msg-117 §5).
    Choice buttons only appear in J-fresh, and their ``content`` value is
    ``f"{id}: {label}"`` -- ``id`` is preserved so the received msg carries
    which option was selected, not just the text.

    Returns ``[]`` when material is absent, options are missing, or any
    option lacks an id/label. Empty return means "render no choice
    buttons"; the "自由記述だけで送る" I-12 sentinel button is separate
    and stays in the template for all 3 states.
    """
    if not material:
        return []
    options = material.get("options")
    if not isinstance(options, list):
        return []
    built: list[dict[str, str]] = []
    for opt in options:
        if not isinstance(opt, dict):
            continue
        opt_id = opt.get("id")
        label = opt.get("label")
        if not isinstance(opt_id, str) or not opt_id:
            continue
        if not isinstance(label, str) or not label:
            continue
        built.append({
            "id": opt_id,
            "label": label,
            "gain": str(opt.get("gain") or ""),
            "loss": str(opt.get("loss") or ""),
            # Value on the wire mirrors what the human sees. Chatroom
            # parser expects the choice content to be the exact label
            # the button showed (spec §4.1, matches msg-121 実タップ形).
            "value": f"{opt_id}: {label}",
        })
    return built


def _pick_checked_choice(
    content_value: str, choice_options: list[dict[str, str]]
) -> str:
    """D-31 exhaustive fallback (Einstein msg-147 §3).

    Returns the value that the template must place on the ``checked``
    radio. If ``content_value`` matches one of the available option
    values, keep it. Otherwise (empty content, sentinel, an option value
    that has since disappeared because material was updated between
    submit and re-render, an outright garbage value) fall back to the
    I-12 sentinel ``(自由記述のみ)`` so that at least one radio is
    always checked when the form is re-rendered.

    Why: if the template hangs the ``checked`` attribute off a naive
    ``{% if content_value == opt.value %}`` and the value does not
    appear in ``choice_options``, the render emits a radio group with
    nothing selected. The next submit then sends no ``content=`` at
    all, and FastAPI's required-field validator lands at 422 before
    any of our handler code runs — the exact "silent 422" hole msg-146
    §5(a) named. This function makes "no valid choice" collapse to the
    single, always-present sentinel radio.
    """
    for opt in choice_options:
        if opt.get("value") == content_value and content_value:
            return content_value
    return _FREEFORM_ONLY_VALUE


async def _render_decision_page(
    request: Request,
    *,
    project: str,
    thread_id: str,
    submitted: dict[str, Any] | None = None,
    post_error_message: str | None = None,
    adopt_proposal_id: str = "",
) -> Response:
    """R-9 (msg-186 §2): single source of truth for the decision page render.

    Both the GET handler (`decision_page`) and the D-31 POST error path
    (`_render_decision_error_page`) route through this function. There is
    exactly ONE place in the process where the page's ``mode`` is decided,
    and that decision is derived from a fresh read of world state — never
    carried over from a client-supplied field or a POST-time snapshot
    (R-5, msg-186 §0).

    ``submitted`` is present iff this is a D-31 POST error re-render. It
    carries the user's just-typed input for input preservation:

    - ``content_value``: selected choice-button value (or the I-12 sentinel).
    - ``freeform_value``: the textarea contents.
    - ``next_participant_value``: the select's value.
    - ``label_input``: the escalation-label fields (``LabelInput`` or
      ``None``), so a D-31 re-render keeps the label the human picked
      (T-decision-page-escalation-feedback-label, input preservation only).

    ``post_error_message`` is the reason the POST was rejected (populated
    together with ``submitted``). It surfaces as an "送信できませんでした"
    banner on whichever mode we land in.

    Behaviour matrix (msg-186 §1 contract):

    - **fetch succeeds, parked to human** → ``mode="judgement"`` with the
      J-fresh / J-stale / J-absent split. On POST re-render, banner + input
      preserved. Status 200 (GET) / 400 (POST error).
    - **fetch succeeds, not parked to human** → ``mode="not_waiting"``
      with the answered / advanced / undetermined split. On POST re-render,
      banner + input preserved on the "書き足す" form. Status 200 / 400.
      This is the R-3 branch: today's fixed-to-``judgement`` re-render
      showed a real form to someone whose turn it was not; deriving the
      mode from fresh state closes that hole.
    - **fetch fails (exception / envelope) on a POST re-render** →
      ``mode="unavailable"`` with input echoed read-only, no submit
      button, and no material (R-8 / R-10). Status 400. The page names
      neither ``judgement`` nor ``not_waiting`` — reading failed, so no
      mode may be claimed.
    - **fetch fails on a GET** → same as before D-26': 503 unavailable
      or 404 not_found.
    - **not-found envelope on a POST re-render** → also routes to the
      unavailable-with-echo branch: a POST-time "not found" is usually
      transient and losing the user's input to a fleeting 404 is exactly
      what R-10 exists to prevent.
    """
    is_post_rerender = submitted is not None
    submitted = submitted or {}
    submitted_content_value = submitted.get("content_value", "")
    submitted_freeform_value = submitted.get("freeform_value", "")
    submitted_next_participant_value = submitted.get("next_participant_value", "")
    submitted_label = submitted.get("label_input")
    submitted_ack_target = submitted.get("ack_target", "")
    thread_ui_url = _thread_page_url(project, thread_id)

    adapter = chatroom_tools._adapter()
    try:
        try:
            result = await adapter.get_thread(
                project=project, thread_id=thread_id, mode="full"
            )
        except Exception as e:  # noqa: BLE001 - R-8: fetch failed ∴ unavailable
            logger.warning(
                "decision page: get_thread raised",
                project=project, thread_id=thread_id, error=str(e),
            )
            return _render_unavailable_view(
                request,
                project=project,
                thread_id=thread_id,
                thread_ui_url=thread_ui_url,
                fetch_error_message=f"Conclair に接続できませんでした ({e})",
                post_error_message=post_error_message,
                is_post_rerender=is_post_rerender,
                submitted_content_value=submitted_content_value,
                submitted_freeform_value=submitted_freeform_value,
                submitted_next_participant_value=submitted_next_participant_value,
            )
    finally:
        await adapter.close()

    if _is_error(result):
        fetch_error_message = (
            f"Conclair からエラーが返りました: "
            f"{result.get('error_type', '?')}: {result.get('error', '')}"
        )
        if is_post_rerender:
            # R-10 §2: on a POST re-render, do NOT tell the user their thread
            # "doesn't exist" and drop their input. A NotFound envelope during
            # a POST re-render is often transient (Conclair blip between the
            # POST and the re-fetch); losing the just-typed input to that is
            # what this branch exists to prevent. Route to unavailable-with-echo.
            return _render_unavailable_view(
                request,
                project=project,
                thread_id=thread_id,
                thread_ui_url=thread_ui_url,
                fetch_error_message=fetch_error_message,
                post_error_message=post_error_message,
                is_post_rerender=True,
                submitted_content_value=submitted_content_value,
                submitted_freeform_value=submitted_freeform_value,
                submitted_next_participant_value=submitted_next_participant_value,
            )
        if _is_not_found(result):
            # GET-only: explicit "not found" answer → 404 (D-26').
            return templates.TemplateResponse(
                request,
                "decisions_thread.html",
                {
                    "mode": "not_found",
                    "project": project,
                    "thread_id": thread_id,
                    "thread_ui_url": thread_ui_url,
                    "error_message": f"スレッド {thread_id!r} は存在しません。",
                },
                status_code=404,
                headers={"Cache-Control": _NO_STORE},
            )
        return _render_unavailable_view(
            request,
            project=project,
            thread_id=thread_id,
            thread_ui_url=thread_ui_url,
            fetch_error_message=fetch_error_message,
            post_error_message=None,
            is_post_rerender=False,
            submitted_content_value="",
            submitted_freeform_value="",
            submitted_next_participant_value="",
        )

    messages = result.get("messages") or []
    thread_meta = result.get("thread") or {}

    if not messages or not await _is_waiting_on_the_human(
        project, thread_id, messages, thread_meta
    ):
        return await _render_not_waiting_view(
            request,
            project=project,
            thread_id=thread_id,
            thread_ui_url=thread_ui_url,
            messages=messages,
            thread_meta=thread_meta,
            post_error_message=post_error_message,
            is_post_rerender=is_post_rerender,
            submitted_freeform_value=submitted_freeform_value,
            submitted_next_participant_value=submitted_next_participant_value,
            submitted_ack_target=submitted_ack_target,
        )
    return await _render_judgement_view(
        request,
        project=project,
        thread_id=thread_id,
        thread_ui_url=thread_ui_url,
        messages=messages,
        thread_meta=thread_meta,
        post_error_message=post_error_message,
        is_post_rerender=is_post_rerender,
        submitted_content_value=submitted_content_value,
        submitted_freeform_value=submitted_freeform_value,
        submitted_next_participant_value=submitted_next_participant_value,
        submitted_label=submitted_label,
        submitted_ack_target=submitted_ack_target,
        adopt_proposal_id=adopt_proposal_id,
    )


async def _is_waiting_on_the_human(
    project: str,
    thread_id: str,
    messages: list[dict[str, Any]],
    thread_meta: dict[str, Any],
) -> bool:
    """このスレッドは今、人の番か。**やること board と同じ答えを返す。**

    2 つの根拠のどちらかで真。**OR であって置き換えではない。**

    1. ``_is_parked_to_human`` — 駐機 msg が人を名指している。従来の唯一の
       根拠で、**材料が無くても真になれる**のがここでは効く: mindwire の
       D-34 は「材料の PUT が失敗しても通知は出す」と決めている ∴ 明示的な
       ``NEXT: human`` で PUT だけ落ちた回を freshness で判定すると、通知を
       受けて開いた人が J-absent の判断画面すら見られなくなる。

    2. **材料が新鮮 ∧ スレッドが開いている ∧ 末尾が自分の決裁でない** ———
       :mod:`magickit.web.board` の判断カードと**同じ 3 条件**を、同じ関数で
       評価する。これが無いと guard (i) の Tier-C 差し戻し
       (``NEXT: <implementer>`` だが conductor は人で停止し、材料を push して
       くる) を取りこぼす。

    2 が要る理由は実測されている (2026-09-14): 板に出ているカードを開くと
    この関数の旧実装が「判断待ちではありません ... 宛先が違います」と答えて
    いた。``NEXT:`` 行は「次に動く *はず* の人」で、**誰の番かを決めているのは
    conductor の停止理由**のほう。board.py の module docstring に経緯がある。

    ∴ **板に出たカードは必ず judgement で開く**。2 つの画面が同じ問いに違う
    答えを出す状態は、どちらを信じればいいか読み手に決めさせることになる。
    """
    if _is_parked_to_human(messages[-1]):
        return True
    if _thread_write_state(thread_meta) == "closed":
        return False
    if _is_human_decide(messages[-1]):
        return False
    material, _ok = await _load_material(project, thread_id)
    head_msg_id = _head_msg_id_from_thread(thread_meta)
    return _classify_judgement_state(material, head_msg_id) == "fresh"


#: :func:`build_judgement_context` の ``material`` 既定値 =「まだ読んでいない」。
#: ``None`` は「読んだが材料が無い」の意味で使うので、印を別に持つ。
_MATERIAL_NOT_LOADED: Any = object()


def spawnability_context(
    material: dict[str, Any] | None,
    participant_choices: list[str],
    selected_target: str,
    ack_target: str = "",
    body: str = "",
) -> dict[str, Any]:
    """select の警告・確認を描くための context (judgement / not_waiting 共通)。

    ``material`` は鮮度を問わずそのカードの材料 (J-stale でも判定は使う:
    選択肢の文面と違って、判定は人に誤った問いを見せない)。判定の時刻は
    材料の ``stored_at`` で、新しい時刻管理は持たない (msg-2075 advisory)。
    ``ack_target`` は POST が拒否したときの確認対象。無ければ、描く時点の
    実効宛先 (select の値、「宛先を送らない」なら ``body`` の最後の単独行
    ``NEXT:``; :func:`effective_target`) が起動できないならそれを確認対象に
    する (PR #154 gate round 3 obj 1)。Pinned by
    ``tests/unit/test_decision_unspawnable_next.py::
    test_body_derived_target_gets_the_ack_on_server_render``.
    ``body`` はこの描画でフォームが運ぶ本文 (選ばれた選択肢 + 自由記述)。
    表示と確認はすべてサーバが描く: ブラウザは実効宛先を解釈しない (gate
    round 3 obj 2)。描いた後に人が入力を変えたら、送信時の検査
    (:func:`unspawnable_ack_refusal`) が 400 で描き直して合わせる。
    """
    spawn_blocked = spawn_blocked_of(material)
    select_value = "" if selected_target == NO_TARGET_VALUE else selected_target
    mention_keys = unspawnable_mentions(
        spawn_blocked=spawn_blocked, next_participant=select_value, body=body
    )
    unspawnable_names = {
        name: key
        for name in participant_choices
        if (key := unspawnable_key(name, spawn_blocked)) is not None
    }
    if not ack_target:
        ack_target = (
            unspawnable_key(effective_target(select_value, body), spawn_blocked) or ""
        )
    return {
        "spawn_known": spawn_blocked is not None,
        "spawn_blocked_keys": sorted(spawn_blocked or {}),
        "unspawnable_names": unspawnable_names,
        "ack_target": ack_target,
        "spawn_verdict_at": (material or {}).get("stored_at") or "",
        "ack_field": ACK_UNSPAWNABLE_FIELD,
        "unspawnable_warning": UNSPAWNABLE_WARNING,
        "unspawnable_label_suffix": UNSPAWNABLE_LABEL_SUFFIX,
        "spawnability_unknown_notice": SPAWNABILITY_UNKNOWN_NOTICE,
        "spawn_mention_text": unspawnable_mention_text(mention_keys),
    }


async def build_judgement_context(
    *,
    project: str,
    thread_id: str,
    thread_ui_url: str,
    messages: list[dict[str, Any]],
    thread_meta: dict[str, Any],
    material: Any = _MATERIAL_NOT_LOADED,
    post_error_message: str | None = None,
    is_post_rerender: bool = False,
    submitted_content_value: str = "",
    submitted_freeform_value: str = "",
    submitted_next_participant_value: str = "",
    submitted_label: Any = None,
    submitted_ack_target: str = "",
    adopt_proposal_id: str = "",
) -> dict[str, Any]:
    """``mode="judgement"`` の描画 context を組む。

    判断ページ (:func:`_render_judgement_view`) と、やることの右ペイン
    (:func:`magickit.web.board.build_item_detail`) が**同じ関数で**組む ∴ 2 つの
    画面が同じ判断に違う中身を出すことは構造的に起きない (Takahito 2026-12-06:
    「右側に出る判断詳細は独立した判断ページと同じ内容にして」)。

    All state is derived from the just-fetched ``messages`` / ``thread_meta``;
    no field is carried over from a POST snapshot beyond ``submitted_*``
    (which are input preservation only, never state claims — R-5).

    Preserves the S5'' J-fresh / J-stale / J-absent 3-state material split
    and the D-37 / D-38 registered-target filter regardless of whether
    this is a fresh GET or a POST re-render (I-19 consistency).

    ``material``: 呼び手がもう読んだ材料 (:func:`_load_material` の 1 つ目、
    無ければ ``None``)。渡されたら読み直さない ——— 右ペインは同じ材料から
    人手の作業の説明も出すので、2 回読むと間で差し替わったときに古い説明と
    新しい選択肢が並ぶ (PR #150 gate round 1 Obj-2)。省略すれば自分で読む。
    """
    last = messages[-1]
    parked_author = _parked_author(last)
    head_msg_id = _head_msg_id_from_thread(thread_meta)

    # Material lookup is best-effort (msg-137 §6). The judgement UI keeps the
    # pre-N-* behaviour: a store outage falls to J-absent (safer than
    # pretending we have material) rather than 500.
    if material is _MATERIAL_NOT_LOADED:
        material, _material_ok = await _load_material(project, thread_id)

    material_state = _classify_judgement_state(material, head_msg_id)
    # I-14 (spec §4-1): J-stale では材料テキストを template に渡さない。
    material_for_render = material if material_state == "fresh" else None
    choice_options = _choice_options_from_material(material_for_render)

    # I-19 / D-36 / D-37 / D-38: registered-target filter is the same rule
    # the POST-time gate applies. Runs on both GET and POST re-render so
    # the select's contents never drift between the two.
    (
        participant_choices,
        _unknown_names,
        verification_unavailable,
    ) = await _participant_choices_registered(messages, parked_author)

    # 「次の担当」の既定 (decision_next)。推定は新鮮な材料の選択肢にだけ付く
    # (古い材料の選択肢は画面に出ない)。select に出ない名前は既定にしない。
    next_hints: dict[str, str] = {}
    if material_for_render is not None and choice_options:
        next_hints = decision_next.usable_hints(
            await decision_next.get_hints(
                project, thread_id, material_for_render, messages, thread_meta
            ),
            participant_choices,
        )
    next_fallback = decision_next.fallback_target(messages, participant_choices)

    # G-1 / R4 (T-not-waiting-conclair-contract-assumptions, Einstein
    # BLOCKING): judgement 分岐でも同じ 3 値判定を通す。not_waiting だけを
    # 塞いでも、resolved スレッドを judgement 経路で開いて ``type=decide``
    # を送れる穴 (Bohr §1 (b)(d)) が残る ∴ 弱い方の経路が結論を決めて
    # しまう。
    thread_write_state = _thread_write_state(thread_meta)

    # 「聞くべきだったか」ラベル欄 (T-decision-page-escalation-feedback-label
    # msg-1407 §3.1 / msg-1451)。対象が決まらなければ ``None`` で、欄を出さない。
    # 遅延 import: escalation_labels はこの module の helper を使う。
    esc_fields = None
    if thread_write_state == "open":
        from magickit.web.escalation_labels import build_judgement_label_fields

        esc_fields = await build_judgement_label_fields(
            project=project,
            thread_id=thread_id,
            messages=messages,
            thread_meta=thread_meta,
            material=material,
            submitted=submitted_label if is_post_rerender else None,
        )
    # 既決のあとの停止 (T-fallback-cards-get-label-form-and-route 設計 v5 §C):
    # 停止の記録があるときだけ、既に決めた問いの選択肢を出さない。
    stalled_next_to = None
    if esc_fields and esc_fields.get("stall_state") == "stalled":
        choice_options = []
        stalled_next_to = esc_fields.get("stall_next_to")

    # 判例のヒント (T-precedent-hints-on-decision-cards 設計 v4 C)。新鮮な材料で、
    # 書けるスレッドのときだけ。提案・参考・定型文・送信権の状態を 1 つの関数
    # (web/decision_precedent_hints.card_hints) が組む ∴ 送信前の検証と同じ
    # 中身になる。失敗しても画面は止めない (ヒント無しで出す)。
    precedent_hints = None
    if material_state == "fresh" and thread_write_state == "open":
        from magickit.web import decision_precedent_hints as _dph_web

        try:
            precedent_hints = await _dph_web.card_hints(
                project, thread_id, material, messages, thread_meta, participant_choices
            )
            await _dph_web.record_shown(project, thread_id, precedent_hints)
        except Exception as e:  # noqa: BLE001 - ヒントは上乗せ
            logger.warning(
                "precedent hints unavailable", project=project, thread_id=thread_id,
                error=str(e),
            )
            precedent_hints = None

    recommendation = (material_for_render or {}).get("recommendation") or None
    # 送られた宛先が候補に無かったとき、その名前 (選び直しを促す 1 行に使う)。
    next_reselect = ""
    if is_post_rerender:
        content_value = submitted_content_value
        freeform_value = submitted_freeform_value
        # D-31 exhaustive fallback (Einstein msg-147 §3): pick the radio the
        # template will check. Falls to the I-12 sentinel when the previous
        # choice is not in the current option set.
        checked_choice_value = _pick_checked_choice(
            submitted_content_value, choice_options
        )
        # I-20 (msg-146 §3): keep the user's chosen target iff it survived
        # verification. Otherwise demote to the "宛先を送らない" sentinel and
        # say so (``next_reselect``): never substitute another actionable
        # recipient (an estimate / the last worker), or a retry would route the
        # decision to someone the user never picked (PR #151 gate round 1
        # Obj-2). Pinned by tests/unit/test_decisions_form_radio_and_target.py::
        # test_a_rejected_target_is_demoted_to_no_target_not_to_an_estimate.
        if (
            submitted_next_participant_value
            and submitted_next_participant_value in participant_choices
        ):
            selected_target = submitted_next_participant_value
        else:
            selected_target = NO_TARGET_VALUE
            if submitted_next_participant_value:
                next_reselect = submitted_next_participant_value
    else:
        content_value = ""
        freeform_value = ""
        checked_choice_value = _FREEFORM_ONLY_VALUE
        # まだ何も選んでいない: 推奨の選択肢の推定 → 直前に作業していた人。
        selected_target = decision_next.initial_target(
            next_hints,
            checked_option_id=None,
            recommendation=recommendation,
            fallback=next_fallback,
        )

    # 「提案を下書きに使う」(T-precedent-hints-on-decision-cards 設計 v4 C)。
    # GET ``?adopt=<proposal_id>`` で来たとき、今の提案と同じ id なら、
    # 自由記述のみ・下書き・宛先をフォームに入れ、hidden ``_adopted_proposal``
    # を有効にして描く。入れるのはこの分岐だけ (JS は使わない)。id が合わない・
    # 提案が無い・送信権がある → 入れずに無効の文を出す。
    # Pinned by tests/unit/test_precedent_hints_web.py::test_draft_adoption_prefills_form.
    # 宛先の綴りは大文字小文字を無視して照合済み (escalation_labels._role_handoff)
    # ∴ 登録された候補のうち、大文字小文字を無視して一意に一致するものを選ぶ
    # (PR #226 round 2 finding 1)。Pinned by tests/unit/
    # test_escalation_fallback_labels.py::test_stop_card_prefills_lowercase_handoff;
    # 一意でなければ入れない: tests/unit/test_escalation_fallback_labels.py::
    # test_stop_card_ambiguous_casefold_recipient_keeps_original_selection.
    if stalled_next_to and not is_post_rerender:
        stalled_matches = [
            name
            for name in participant_choices
            if name.casefold() == str(stalled_next_to).casefold()
        ]
        if len(stalled_matches) == 1:
            selected_target = stalled_matches[0]
    adopted_value = ""
    if adopt_proposal_id and not is_post_rerender:
        from magickit.web import decision_precedent_hints as _dph_web

        ph_proposal = precedent_hints.proposal if precedent_hints is not None else None
        if (
            precedent_hints is not None
            and precedent_hints.buttons
            and ph_proposal is not None
            and ph_proposal.proposal_id == adopt_proposal_id
        ):
            checked_choice_value = ph_proposal.option_id
            content_value = ph_proposal.option_id
            freeform_value = ph_proposal.body
            selected_target = ph_proposal.target
            adopted_value = ph_proposal.adopted_value
        else:
            post_error_message = _dph_web.ADOPT_STALE_NOTICE

    spawn_ctx = spawnability_context(
        material, participant_choices, selected_target, submitted_ack_target,
        body=_compose_decision_body(
            "" if checked_choice_value == _FREEFORM_ONLY_VALUE else checked_choice_value,
            freeform_value,
        ),
    )
    return {
        **spawn_ctx,
        "mode": "judgement",
        "project": project,
        "thread_id": thread_id,
        "thread_ui_url": thread_ui_url,
        "thread_title": thread_meta.get("title") or thread_id,
        "parked_author": parked_author,
        "participant_choices": participant_choices,
        "content_value": content_value,
        "checked_choice_value": checked_choice_value,
        "freeform_value": freeform_value,
        "next_participant_value": selected_target,
        # 選択肢ごとの推定と、推定が無いときの既定。static/js/decision.js が
        # 選んだ選択肢に合わせて select を切り替える (人が手で選んだ後は
        # 切り替えない)。JS が無ければ上の初期値のまま送られる。
        "next_hints": next_hints,
        "next_fallback": next_fallback,
        # 入力を保ったまま再描画したときは、select も人の入力として扱う。
        "next_touched": is_post_rerender or bool(adopted_value),
        "adopted_value": adopted_value,
        "next_reselect": next_reselect,
        "error_message": post_error_message,
        "material_state": material_state,
        "material": material_for_render,
        "material_head_msg_id": (material or {}).get("head_msg_id"),
        # 表示した版 (設計 v2 Obj-1-1)。J-fresh のときだけ form に載る。
        "material_digest": (
            material_version_digest(material) if material_state == "fresh" else ""
        ),
        "thread_head_msg_id": head_msg_id,
        "choice_options": choice_options,
        "verification_unavailable": verification_unavailable,
        "no_target_value": NO_TARGET_VALUE,
        "no_target_label": NO_TARGET_LABEL,
        "freeform_only_value": _FREEFORM_ONLY_VALUE,
        # G-1 / R4: template から thread_write_state を読んで
        # closed / unknown で form 全体を差し替える。not_waiting 分岐と
        # 同じ context を持たせる (2 箇所で別の規則を持たない)。
        "thread_write_state": thread_write_state,
        "thread_status": str(thread_meta.get("status") or ""),
        "esc": esc_fields,
        "precedent_hints": precedent_hints,
        # 送信が成功したあとの着地先。やることに戻る (スレッドへは飛ばない)。
        # やることの右ペインでは inbox.js が今のタブ・絞り込みに書き換える。
        "return_to": RETURN_TO_INBOX,
    }


#: 判断を送ったあとに戻る先 (``chatroom_writes._safe_return_to`` が許す path)。
RETURN_TO_INBOX = "/dashboard/decisions"


async def _render_judgement_view(
    request: Request,
    *,
    project: str,
    thread_id: str,
    thread_ui_url: str,
    messages: list[dict[str, Any]],
    thread_meta: dict[str, Any],
    post_error_message: str | None,
    is_post_rerender: bool,
    submitted_content_value: str,
    submitted_freeform_value: str,
    submitted_next_participant_value: str,
    submitted_label: Any = None,
    submitted_ack_target: str = "",
    adopt_proposal_id: str = "",
) -> Response:
    """Render the ``mode="judgement"`` branch for both GET and POST re-render.

    Called from ``_render_decision_page`` only. 中身は
    :func:`build_judgement_context` が組む (やることの右ペインと共有)。
    """
    context = await build_judgement_context(
        project=project,
        thread_id=thread_id,
        thread_ui_url=thread_ui_url,
        messages=messages,
        thread_meta=thread_meta,
        post_error_message=post_error_message,
        is_post_rerender=is_post_rerender,
        submitted_content_value=submitted_content_value,
        submitted_freeform_value=submitted_freeform_value,
        submitted_next_participant_value=submitted_next_participant_value,
        submitted_label=submitted_label,
        submitted_ack_target=submitted_ack_target,
        adopt_proposal_id=adopt_proposal_id,
    )
    return templates.TemplateResponse(
        request,
        "decisions_thread.html",
        context,
        status_code=400 if is_post_rerender else 200,
        headers={"Cache-Control": _NO_STORE},
    )


async def _render_not_waiting_view(
    request: Request,
    *,
    project: str,
    thread_id: str,
    thread_ui_url: str,
    messages: list[dict[str, Any]],
    thread_meta: dict[str, Any],
    post_error_message: str | None,
    is_post_rerender: bool,
    submitted_freeform_value: str,
    submitted_next_participant_value: str,
    submitted_ack_target: str = "",
) -> Response:
    """Render the ``mode="not_waiting"`` branch for both GET and POST re-render.

    Called from ``_render_decision_page`` only. R-3 (msg-186 §0):
    routing a POST re-render through this branch — rather than the
    fixed-to-``judgement`` re-render the old code always did — is the
    whole point of this refactor. When a POST was rejected and the world
    has since moved past "waiting for a human", we must NOT hand the
    caller a fresh judgement form: that is the "手番でない者に嘘の導線を
    描く" hole this thread was written to close.

    Input preservation still applies: the "書き足す" secondary form
    already reads ``freeform_value`` / ``next_participant_value`` from the
    template context, so passing the submitted values here surfaces them
    unchanged. ``content_value`` has no analogue on this form (it is a
    hidden sentinel), so it does not appear here.
    """
    material, material_ok = await _load_material(project, thread_id)
    thread_head = _head_msg_id_from_thread(thread_meta)
    nw_state, nw_evidence = _classify_not_waiting(
        material=material,
        material_ok=material_ok,
        messages=messages,
        thread_head=thread_head,
    )
    # G-1 (T-not-waiting-conclair-contract-assumptions): 3 値判定に反転。
    # 旧 ``_thread_is_closed`` は「resolved / superseded 以外は open」の
    # denylist 前提で、Conclair が enum を増やしたときに未知 status を
    # open と推測してしまう ∴ allowlist ベースの 3 値 (open / closed /
    # unknown) に切り替え、unknown は「クローズ」とも「投稿できる」とも
    # 断定しない。R4 (Einstein BLOCKING): judgement 分岐でも同じ判定を
    # 使うため関数を共有する。
    thread_write_state = _thread_write_state(thread_meta)
    default_next = _default_next_participant_for_not_waiting(messages)
    (
        nw_participant_choices,
        _nw_unknown_names,
        nw_verification_unavailable,
    ) = await _participant_choices_registered(messages, default_next)
    nw_default_target = _resolve_default_target(default_next, nw_participant_choices)

    if is_post_rerender:
        freeform_value = submitted_freeform_value
        if (
            submitted_next_participant_value
            and submitted_next_participant_value in nw_participant_choices
        ):
            selected_target = submitted_next_participant_value
        elif submitted_next_participant_value == NO_TARGET_VALUE:
            selected_target = NO_TARGET_VALUE
        else:
            selected_target = nw_default_target
        status_code = 400
    else:
        freeform_value = ""
        selected_target = nw_default_target
        status_code = 200

    return templates.TemplateResponse(
        request,
        "decisions_thread.html",
        {
            **spawnability_context(
                material, nw_participant_choices, selected_target,
                submitted_ack_target, body=freeform_value,
            ),
            "mode": "not_waiting",
            "project": project,
            "thread_id": thread_id,
            "thread_ui_url": thread_ui_url,
            "thread_title": thread_meta.get("title") or thread_id,
            "not_waiting_state": nw_state,
            "not_waiting_evidence": nw_evidence,
            "thread_write_state": thread_write_state,
            "thread_status": str(thread_meta.get("status") or ""),
            "next_participant_value": selected_target,
            "participant_choices": nw_participant_choices,
            "verification_unavailable": nw_verification_unavailable,
            "parked_author": default_next,
            "no_target_value": NO_TARGET_VALUE,
            "no_target_label": NO_TARGET_LABEL,
            "freeform_only_value": _FREEFORM_ONLY_VALUE,
            "freeform_value": freeform_value,
            # R-3 (msg-186): surface the POST rejection reason on this
            # branch too. The old fixed-mode re-render only showed the
            # banner on the judgement page ∴ a POST that was rejected
            # AND landed here (because the world moved past waiting-for-
            # human between submit and re-render) silently lost the error.
            "error_message": post_error_message,
            # 「この件のラベルを付ける／直す」へのリンク 1 本 (msg-1393 §3.4)。
            # D-26' の 4 分岐と URL 契約には触れない: 配下のパスを足すだけ。
            "label_page_url": (
                f"/dashboard/decisions/{quote(project, safe='')}"
                f"/{quote(thread_id, safe='')}/label"
            ),
        },
        status_code=status_code,
        headers={"Cache-Control": _NO_STORE},
    )


def _render_unavailable_view(
    request: Request,
    *,
    project: str,
    thread_id: str,
    thread_ui_url: str,
    fetch_error_message: str,
    post_error_message: str | None,
    is_post_rerender: bool,
    submitted_content_value: str,
    submitted_freeform_value: str,
    submitted_next_participant_value: str,
) -> Response:
    """R-8 / R-10 (msg-186 §1 / msg-188): the state-unknown / echo-only page.

    Reached whenever the current-state re-fetch fails (exception or
    error envelope). The contract (msg-186 §1 / R-8): **no mode may be
    named** — reading world state failed, so we do not claim
    ``judgement`` or ``not_waiting``. The current ``mode="unavailable"``
    template branch is that "no mode named" page.

    On a POST re-render (msg-188 R-10 + Einstein's ADVISORY): the page
    additionally echoes the submitted values read-only so the user can
    copy the text back out, but **shows no submit button and no material**.
    A form that could be submitted while state is unknown would be a
    導線 for a decision made without material — exactly the hole R-3
    closed on the derive path, mirrored here on the fetch-failure path.

    GET-time 503 (Conclair down) is the pre-R-9 behaviour: no echo, no
    banner, just the "cannot verify state" copy and the chatroom link.
    """
    return templates.TemplateResponse(
        request,
        "decisions_thread.html",
        {
            "mode": "unavailable",
            "project": project,
            "thread_id": thread_id,
            "thread_ui_url": thread_ui_url,
            # error_message is the pre-existing hook the template already
            # renders. Keeping its meaning ("why we are on this page") gives
            # us GET-time 503 behaviour unchanged.
            "error_message": fetch_error_message,
            # R-10 additions: only meaningful on POST re-render.
            "is_post_rerender": is_post_rerender,
            "post_error_message": post_error_message,
            "submitted_content_value": submitted_content_value,
            "submitted_freeform_value": submitted_freeform_value,
            "submitted_next_participant_value": submitted_next_participant_value,
        },
        # Status: 400 on POST re-render (D-31 contract preserved), 503 on
        # a plain GET where Conclair is unreachable (pre-R-9 behaviour).
        status_code=400 if is_post_rerender else 503,
        headers={"Cache-Control": _NO_STORE},
    )


async def _render_decision_error_page(
    request: Request,
    *,
    project: str,
    thread_id: str,
    content_value: str,
    freeform_value: str,
    next_participant_value: str,
    error_message: str,
    status_code: int = 400,
    label_input: Any = None,
    ack_target: str = "",
) -> Response:
    """D-31 POST-error re-render (back-compat shim over ``_render_decision_page``).

    R-9 (msg-186 §2): the mode-decision is moved into
    ``_render_decision_page`` so there is exactly ONE place in the process
    that decides the page's mode. This function stays as a stable entry
    point for ``chatroom_writes`` (which imports it by name), forwarding
    the caller's submitted values as the ``submitted`` dict and the
    rejection reason as ``post_error_message``.

    ``status_code`` is accepted for signature stability; the R-9 pipeline
    now chooses the status per branch (400 on any POST re-render, 503 on
    a GET-time unavailable, 404 on GET-time not_found). Callers that
    previously passed ``status_code=400`` see exactly the same status on
    the mainline judgement / not_waiting / unavailable branches.
    """
    del status_code  # see docstring: status is now chosen per branch
    return await _render_decision_page(
        request,
        project=project,
        thread_id=thread_id,
        submitted={
            "content_value": content_value,
            "freeform_value": freeform_value,
            "next_participant_value": next_participant_value,
            "label_input": label_input,
            "ack_target": ack_target,
        },
        post_error_message=error_message,
    )


@router.get("/dashboard/decisions/{project}/{thread_id}", response_class=HTMLResponse)
async def decision_page(
    request: Request, project: str, thread_id: str, adopt: str = ""
) -> Response:
    """D-26' の 4 分岐で判断ページを返す (spec §1)。

    R-9 (msg-186 §2): the implementation lives in
    ``_render_decision_page``, which is also what the D-31 POST error path
    goes through. Having one function decide the page's mode means the
    same-day guarantee "GET and POST re-render land on the SAME mode for
    the SAME thread state" is structural, not a coincidence — closing
    the R-3 hole (msg-186 §0) that the fixed-mode POST re-render used to
    open on 「対象は在るが手番でない」threads.

    Branch matrix (unchanged from before R-9):

    - 例外 / それ以外の error envelope → **503** + `/ui` 直リンク
    - error envelope の中身が NotFound 相当 → **404**
    - 成功 (thread + messages) → 駐機なら判断 UI (200) / 駐機でないなら
      「判断待ちではありません」(200)
    """
    return await _render_decision_page(
        request,
        project=project,
        thread_id=thread_id,
        submitted=None,
        post_error_message=None,
        adopt_proposal_id=adopt,
    )


# ``GET /dashboard/decisions`` は増分 3 で本物の一覧になり、
# :mod:`magickit.web.board` が持っている。ここに 302 の置き石は残さない
# ——— 同じ URL に 2 つのハンドラがあると、勝つのは router の登録順という
# 見えない事実になる。個別の判断ページ (`/{project}/{thread_id}`) は
# 2 セグメントで、板の `/_board` `/_lane` とは衝突しない。


# --- S5'' 材料 API (spec spec/slices/S5-decision-materials.md §1) ---------

#: composer_status のリテラル "ok" (spec §1.3)。等値比較 1 回のみ ∴
#: parse ではない (`_decision_form == "1"` と同型)。
_COMPOSER_STATUS_OK = "ok"

#: ``operator_task`` の上限 (字数、設計 v1 A-6)。
OPERATOR_TASK_MAX = 500


#: 条文一覧の受け取り上限 (msg-2062 Obj-1-4)。
RULES_MAX_COUNT = 50
RULES_TEXT_MAX = 4000
#: ``fullmatch`` で使う (``$`` は末尾の改行を許すので ``match`` では使わない)。
RULE_ID_RE = re.compile(r"rule_[1-9][0-9]*")


def _rules_payload_error(rules: Any) -> str | None:
    """``rules`` の形の検査。正しければ ``None``、違えば 400 の理由文。

    - 1〜``RULES_MAX_COUNT`` 件の配列
    - 各要素はオブジェクト。``id`` は ``^rule_[1-9][0-9]*$`` で重複しない
    - ``text`` は空白を除いて空でない文字列で ``RULES_TEXT_MAX`` 字以内
    - 未知のキーは無視する (保存しない)
    """
    if not isinstance(rules, list):
        return "rules must be a list when present"
    if not 1 <= len(rules) <= RULES_MAX_COUNT:
        return f"rules must have 1..{RULES_MAX_COUNT} entries"
    seen: set[str] = set()
    for i, rule in enumerate(rules):
        if not isinstance(rule, dict):
            return f"rules[{i}] must be an object"
        rule_id = rule.get("id")
        if not isinstance(rule_id, str) or not RULE_ID_RE.fullmatch(rule_id):
            return f"rules[{i}].id must match ^rule_[1-9][0-9]*$"
        if rule_id in seen:
            return f"rules[{i}].id {rule_id!r} is duplicated"
        seen.add(rule_id)
        text = rule.get("text")
        if not isinstance(text, str) or not text.strip():
            return f"rules[{i}].text must be a non-empty string"
        if len(text) > RULES_TEXT_MAX:
            return f"rules[{i}].text must be at most {RULES_TEXT_MAX} characters"
    return None


@router.put("/v1/decisions/{project}/{thread_id}/material")
async def put_decision_material(
    project: str,
    thread_id: str,
    body: Annotated[dict[str, Any], Body()],
) -> JSONResponse:
    """UPSERT the composer material for ``(project, thread_id)`` (spec §1.1).

    Wire shape (spec §1.1 table). ``head_msg_id`` is the only required
    field; ``composer_status``, if present, must equal ``"ok"`` (spec
    §1.3 -- we fail closed on the receive side even though mindwire is
    supposed to filter first). All other fields are optional.

    **Idempotency is structural**: SQLite ``INSERT OR REPLACE`` on
    ``UNIQUE(project, thread_id)``. Response includes ``replaced`` so
    callers can distinguish first-write from update.

    **No auth here** (spec §9 / P-10). Auth is a land-order-3 concern
    measured after the endpoint exists -- "測る前に塞がない"
    (msg-122 §4). When P-10 is measured, add the auth check *at this
    boundary*, not by inventing a hybrid API path.
    """
    if not isinstance(body, dict):
        return _bad_request(
            "InvalidMaterialPayload", "request body must be a JSON object"
        )

    head_msg_id = body.get("head_msg_id")
    if not isinstance(head_msg_id, str) or not head_msg_id:
        return _bad_request(
            "InvalidMaterialPayload",
            "head_msg_id is required and must be a non-empty string",
            head_msg_id=head_msg_id,
        )

    composer_status = body.get("composer_status")
    # spec §1.3: 存在 ∧ "ok" 以外 → 400 で拒否、部分保存しない。
    # 欠けている場合は検査しない (欠けている = "ok" と等価。過剰な要求を
    # 供給側に押し付けない)。
    if composer_status is not None and composer_status != _COMPOSER_STATUS_OK:
        return _bad_request(
            "ComposerStatusNotOk",
            f"composer_status must be {_COMPOSER_STATUS_OK!r} to persist",
            composer_status=composer_status,
        )

    # Optional fields with light shape validation. We do not validate
    # inner shapes (e.g. option dict keys) beyond "is it a list" -- the
    # renderer is defensive (`_choice_options_from_material` filters
    # malformed rows), and rejecting on shape here would create a
    # coupling where mindwire's next composer field addition requires a
    # magickit schema bump. Keep the receiver permissive; keep the
    # renderer strict (spec §4.1 filter).
    signature = body.get("signature")
    if signature is not None and not isinstance(signature, str):
        return _bad_request(
            "InvalidMaterialPayload",
            "signature must be a string when present",
        )
    # Why the conductor stopped, as mindwire's own StopReason token (e.g.
    # "human", "no_progress_to_human", "round_cap"). Stored verbatim and
    # never parsed: the vocabulary is mindwire's, and a receiver that
    # splits or normalises it starts deciding what counts as a reason.
    # This is a *field* precisely because `signature` may not be read --
    # spec §1.1 says so -- and the reason was previously only reachable by
    # splitting that string.
    stop_reason = body.get("stop_reason")
    if stop_reason is not None and not isinstance(stop_reason, str):
        return _bad_request(
            "InvalidMaterialPayload",
            "stop_reason must be a string when present",
        )
    # The parked lane, as mindwire's own ``parked_lane.classify_parked``
    # decided it for the same head as ``head_msg_id`` (spec §1.1). Stored
    # verbatim, like ``stop_reason``: the classification is mindwire's, and
    # magickit re-deriving it from the stop marker would be a second
    # implementation of ``handoff.resolve_handoff`` that drifts silently.
    parked_lane = body.get("parked_lane")
    if parked_lane is not None and not isinstance(parked_lane, str):
        return _bad_request(
            "InvalidMaterialPayload",
            "parked_lane must be a string when present",
        )
    operator_task = body.get("operator_task")
    if operator_task is not None and not isinstance(operator_task, str):
        return _bad_request(
            "InvalidMaterialPayload",
            "operator_task must be a string when present",
        )
    # HUMAN-TASK: 行のコロンより後ろ、そのままの文面 (T-human-work-labels-and-
    # discretion-precedents 設計 v1 A-6、msg-2312)。上限を超えたら拒否し、途中
    # で切らない: 切った文面を人手タスクの中身として見せると、送った側が
    # 書いたものと違うものが人に届く。中身は解釈しない。
    # Pinned by tests/unit/test_human_work_labels.py::test_operator_task_over_limit_is_refused.
    if operator_task is not None and len(operator_task) > OPERATOR_TASK_MAX:
        return _bad_request(
            "InvalidMaterialPayload",
            f"operator_task must be at most {OPERATOR_TASK_MAX} characters",
            length=len(operator_task),
        )
    # Strict JSON boolean. ``isinstance(x, bool)`` -- not ``bool(x)``, and not
    # a coercing schema type -- so ``"yes"`` / ``"true"`` / ``1`` are refused
    # rather than read as True (msg-1071 advisory 1). Coercion here would be
    # the one place a malformed sender could silently move a Tier-C card;
    # refusing is loud, and NULL already falls back to 判断 on the board.
    protocol_violation = body.get("protocol_violation")
    if protocol_violation is not None and not isinstance(protocol_violation, bool):
        return _bad_request(
            "InvalidMaterialPayload",
            "protocol_violation must be a JSON boolean when present",
        )
    question = body.get("question")
    if question is not None and not isinstance(question, str):
        return _bad_request(
            "InvalidMaterialPayload",
            "question must be a string when present",
        )
    options = body.get("options")
    if options is not None and not isinstance(options, list):
        return _bad_request(
            "InvalidMaterialPayload",
            "options must be a list when present",
        )
    recommendation = body.get("recommendation")
    if recommendation is not None and not isinstance(recommendation, str):
        return _bad_request(
            "InvalidMaterialPayload",
            "recommendation must be a string when present",
        )
    recommendation_reason = body.get("recommendation_reason")
    if recommendation_reason is not None and not isinstance(
        recommendation_reason, str
    ):
        return _bad_request(
            "InvalidMaterialPayload",
            "recommendation_reason must be a string when present",
        )
    unknowns = body.get("unknowns")
    if unknowns is not None and not isinstance(unknowns, list):
        return _bad_request(
            "InvalidMaterialPayload",
            "unknowns must be a list when present",
        )

    # Jev (2e-2b-1): an *unverified* should-ask-human estimate. Absent or
    # null = the material means exactly what it meant before jev existed, and
    # nothing here runs. Present = strict, like ``protocol_violation``: a p
    # that is not a finite non-bool number in [0, 1] would be shown on the
    # judgement page as a probability, so it is refused (400, nothing stored)
    # rather than displayed. ``bool`` is excluded explicitly because
    # ``isinstance(True, int)`` holds and True would otherwise render as p=1.
    # Keys other than the three are dropped, not stored.
    jev_raw = body.get("jev")
    jev: dict[str, Any] | None = None
    if jev_raw is not None:
        if not isinstance(jev_raw, dict):
            return _bad_request(
                "InvalidMaterialPayload", "jev must be an object when present"
            )
        p = jev_raw.get("should_ask_human")
        if (
            isinstance(p, bool)
            or not isinstance(p, (int, float))
            or not math.isfinite(p)
            or not 0 <= p <= 1
        ):
            return _bad_request(
                "InvalidMaterialPayload",
                "jev.should_ask_human must be a finite number in [0, 1]",
            )
        for key in ("rule", "model_version"):
            if not isinstance(jev_raw.get(key), str):
                return _bad_request(
                    "InvalidMaterialPayload",
                    f"jev.{key} is required and must be a string",
                )
        jev = {
            "should_ask_human": p,
            "rule": jev_raw["rule"],
            "model_version": jev_raw["model_version"],
        }

    # Tier-C ルールファイルの snapshot hash (T-decision-page-escalation-
    # feedback-label msg-1407 §2 / msg-1411 §2)。optional string のまま受け、
    # 届かなければ NULL。magickit 側で値を推測して埋めない。
    rules_hash = body.get("rules_hash")
    if rules_hash is not None and not isinstance(rules_hash, str):
        return _bad_request(
            "InvalidMaterialPayload",
            "rules_hash must be a string when present",
        )
    # Tier-C の条文一覧 (T-decision-label-form-missing-article-6 rev.3)。
    # ``rules_hash`` と同じ読み込み結果から mindwire が作る。来なければ今まで
    # どおり。来たら厳しく検証し、違反は 400 (判断材料も書かない)。
    rules_raw = body.get("rules")
    rules: list[dict[str, str]] | None = None
    if rules_raw is not None:
        rules_error = _rules_payload_error(rules_raw)
        if rules_error is not None:
            return _bad_request("InvalidMaterialPayload", rules_error)
        if not isinstance(rules_hash, str) or not rules_hash:
            return _bad_request(
                "InvalidMaterialPayload",
                "rules requires a non-empty rules_hash",
            )
        rules = [{"id": r["id"], "text": r["text"]} for r in rules_raw]

    # 六ヶ条の版のコミット (T-tierc-rules-served-by-magickit rev.2 §3)。任意。
    # 来たら ``rules`` と同じく厳しく: 40 桁の小文字 16 進数で、``rules_hash``
    # が要る。違反は 400 (判断材料も書かない)。Pinned by
    # tests/unit/test_tierc_rules_material.py::test_rules_commit_shape_is_enforced.
    rules_commit = body.get("rules_commit")
    if rules_commit is not None:
        if not isinstance(rules_commit, str) or not _RULES_COMMIT_RE.fullmatch(
            rules_commit
        ):
            return _bad_request(
                "InvalidMaterialPayload",
                "rules_commit must be a 40-character lowercase hex commit sha",
            )
        if not isinstance(rules_hash, str) or not rules_hash:
            return _bad_request(
                "InvalidMaterialPayload",
                "rules_commit requires a non-empty rules_hash",
            )

    # Conductor が起動できない identity の判定 (msg-2076 D1 v0.3)。
    # ``{正規化キー: embodiment}``。受け取る側では形だけを確かめ、中身は
    # 判定しない: 判定は mindwire の ``_spawn_blocked()`` の 1 か所だけにある。
    # 効く範囲はこの材料のカードの警告と確認だけで、既定の宛先の選び方には
    # 入らない (msg-2076 D2 の変更)。Pinned by tests/unit/test_decision_unspawnable_next.py::
    # test_malformed_spawn_blocked_is_refused_and_nothing_stored /
    # test_another_threads_verdict_does_not_reach_this_page /
    # test_default_target_is_not_changed_by_the_verdict.
    spawn_blocked = body.get("spawn_blocked")
    if spawn_blocked is not None and not _is_spawn_blocked_shape(spawn_blocked):
        return _bad_request(
            "InvalidMaterialPayload",
            "spawn_blocked must be an object of string to string when present",
        )

    # 有効な判例の集合の hash (T-human-work-labels-and-discretion-precedents
    # B-6、設計 v1 msg-2312)。任意。来たら形 ``^pv1:[0-9a-f]{64}$`` だけを
    # 確かめ、違えば 400 で判断材料も書かない。値は解釈しない。Pinned by
    # tests/unit/test_precedents_b2.py::test_put_precedents_hash_shape_is_checked.
    precedents_hash = body.get("precedents_hash")
    if precedents_hash is not None and (
        not isinstance(precedents_hash, str)
        or not PRECEDENTS_HASH_RE.fullmatch(precedents_hash)
    ):
        return _bad_request(
            "InvalidMaterialPayload",
            "precedents_hash must match ^pv1:[0-9a-f]{64}$ when present",
        )
    # mindwire #684 の ``human_stop`` / ``human_stop_pr_ref`` (T-precedent-
    # hints-on-decision-cards)。任意。短い文字列だけを受け、それ以外の型は
    # 送られなかったのと同じに扱う (400 にしない: 知らないキーを無視して
    # きた従来の挙動を崩さない)。値の解釈は判例のヒントの側
    # (core/decision_precedent_hints.template_for) が行う。
    human_stop = _short_str_or_none(body.get("human_stop"))
    human_stop_pr_ref = _short_str_or_none(body.get("human_stop_pr_ref"))
    # PUT のたびにこの PUT の値で照合し直す。``rules_commit`` が無ければ
    # NULL (前の PUT の結果を持ち越さない、msg-2476 Obj-1-3)。照合は保存を
    # 止めない (fail-open、mindwire D-34 に合わせる)。``verify_rules_commit``
    # は例外を投げない。Pinned by
    # tests/unit/test_tierc_rules_material.py::test_reput_recomputes_or_clears_verification.
    rules_verified: str | None = None
    if rules_commit is not None and isinstance(rules_hash, str):
        rules_verified = await verify_rules_commit(
            TierCRulesSource.from_settings(get_settings()), rules_commit, rules_hash
        )
        if rules_verified == VERIFIED_MISMATCH:
            logger.error(
                "decision material PUT: rules_hash does not match rules_commit",
                project=project, thread_id=thread_id,
                rules_commit=rules_commit, rules_hash=rules_hash,
            )

    store = _get_material_store()
    try:
        result = await store.put_material(
            project=project,
            thread_id=thread_id,
            head_msg_id=head_msg_id,
            signature=signature,
            stop_reason=stop_reason,
            parked_lane=parked_lane,
            operator_task=operator_task,
            protocol_violation=protocol_violation,
            jev=jev,
            rules_hash=rules_hash,
            rules=rules,
            spawn_blocked=spawn_blocked,
            precedents_hash=precedents_hash,
            human_stop=human_stop,
            human_stop_pr_ref=human_stop_pr_ref,
            rules_commit=rules_commit,
            rules_verified=rules_verified,
            question=question,
            options=options,
            recommendation=recommendation,
            recommendation_reason=recommendation_reason,
            unknowns=unknowns,
        )
    except RuleCatalogConflict as e:
        logger.error(
            "decision material PUT: rule catalog conflict",
            project=project, thread_id=thread_id, rules_hash=e.rules_hash,
        )
        return JSONResponse(
            status_code=409,
            content={
                "error_type": "RuleCatalogConflict",
                "error": str(e),
                "details": {
                    "project": project,
                    "thread_id": thread_id,
                    "rules_hash": e.rules_hash,
                },
            },
        )
    except Exception as e:  # noqa: BLE001 - report the store outage instead of 500
        logger.error(
            "decision material PUT: store raised",
            project=project, thread_id=thread_id, error=str(e),
        )
        return JSONResponse(
            status_code=503,
            content={
                "error_type": "MaterialStoreUnavailable",
                "error": str(e),
                "details": {"project": project, "thread_id": thread_id},
            },
        )

    # 選択肢ごとの「次の担当」の推定を裏で始める (応答は待たない)。人が画面を
    # 開くのは通常これより後 ∴ 開いた時点で出来ている (web/decision_next.py)。
    decision_next.schedule_for_material(
        project,
        thread_id,
        {"head_msg_id": head_msg_id, "question": question, "options": options},
    )
    # 判例の照合も裏で始める (設定が有効なときだけ、web/decision_precedent_hints.py)。
    from magickit.web import decision_precedent_hints

    decision_precedent_hints.schedule_for_material(
        project,
        thread_id,
        {
            "head_msg_id": head_msg_id, "question": question, "options": options,
            "stop_reason": stop_reason, "parked_lane": parked_lane,
            "protocol_violation": protocol_violation, "human_stop": human_stop,
            "human_stop_pr_ref": human_stop_pr_ref, "spawn_blocked": spawn_blocked,
        },
    )

    return JSONResponse(status_code=200, content=result)


@router.get("/v1/decisions/{project}/{thread_id}/material")
async def get_decision_material(project: str, thread_id: str) -> JSONResponse:
    """Read back the stored material (spec §1.2).

    **Purpose is external-facing verification** — the loop reads the
    judgement page's own SQLite (no HTTP round-trip needed). This
    endpoint exists so P-10 (auth) can be measured with "write then read"
    (msg-118 §5 Tier-C direction: not "200 came back" but "the content I
    PUT reads back").

    404 (`MaterialNotStored`) when the row is missing; 200 with the
    stored body otherwise.
    """
    store = _get_material_store()
    try:
        material = await store.get_material(project=project, thread_id=thread_id)
    except Exception as e:  # noqa: BLE001
        logger.error(
            "decision material GET: store raised",
            project=project, thread_id=thread_id, error=str(e),
        )
        return JSONResponse(
            status_code=503,
            content={
                "error_type": "MaterialStoreUnavailable",
                "error": str(e),
                "details": {"project": project, "thread_id": thread_id},
            },
        )

    if material is None:
        return JSONResponse(
            status_code=404,
            content={
                "error_type": "MaterialNotStored",
                "error": "no material stored for this (project, thread_id)",
                "details": {"project": project, "thread_id": thread_id},
            },
        )
    return JSONResponse(status_code=200, content=material)


# --- 人待ち一覧 (parked index) の受け口 -------------------------------------
#
# T-board-parked-index-intake-and-human-wait-sections (Bohr msg-1820 / v2
# msg-1822)。契約は spirrow-mindwire 側 T-human-parked-threads-do-not-reach-
# the-todo-board の Bohr msg-10170 r2、送り手は spirrow-mindwire PR #617
# (``deploy/lib/BoardParkedSync.ps1``、PUT 先は材料 PUT と同じ
# ``$DecisionDashboardBaseUrl``)。
#
# 材料 PUT と同じ扉 (無認証の tailnet、spec §9 / P-10) に載り、能力は材料
# PUT より小さい: 書くのは表示用の一覧だけで、自由記述を持たず、操作を
# 起こさない。確認専用の GET は置かない (Einstein msg-1821 obj 2)。

#: 受け付ける ``schema`` と ``scope``。契約の固定値。
_PARKED_SCHEMA = 1
_PARKED_SCOPE = "sweep-candidates"

#: project と thread_id に許す文字 (PR #129 gate round 2)。board はこの 2 つで
#: ``/ui/projects/{p}/threads/{t}`` と ``/dashboard/decisions/{p}/{t}`` を組む。
#: その行き先が表せない id は、受け取った時点で拒否する:
#:
#: - ``.`` / ``..`` はブラウザが dot segment として畳む (別のページに飛ぶ)。
#: - ``/`` は ``%2F`` にしても ASGI が path を decode してから route するので、
#:   区切りに化ける。
#: - ``#`` / ``?`` / ``%`` は ``/ui/{path:path}`` の proxy が decode 済みの path を
#:   ``f"/ui/{path}"`` のまま httpx に渡すので、上流では fragment / query /
#:   escape に化ける。
#:
#: Conclair の id (``T-...`` / ``spirrow-mindwire`` など) はこの範囲に収まる。
#: 外れる id を黙って捨てると集合が欠けたまま「最新」に見えるので、行単位では
#: 落とさず body ごと 400 にする (送り手の ⚠ 行と、board の stale 帯で見える)。
_PARKED_ID_RE = re.compile(r"[A-Za-z0-9._-]+")
_DOT_SEGMENTS = frozenset({".", ".."})


def _is_addressable_id(value: str) -> bool:
    return bool(_PARKED_ID_RE.fullmatch(value)) and value not in _DOT_SEGMENTS


@functools.lru_cache(maxsize=1)
def _get_parked_index_store() -> ParkedIndexStore:
    """Process-singleton ``ParkedIndexStore`` on the configured db.

    Same shape and reasons as :func:`_get_material_store` (no arguments, so
    FastAPI never reads one as a query parameter; tests patch it whole).
    """
    return ParkedIndexStore(db_path=get_settings().db_path)


def _parked_bad_request(error: str, **details: Any) -> JSONResponse:
    return _bad_request("InvalidParkedIndexPayload", error, **details)


def _is_iso_z(value: Any) -> bool:
    if not isinstance(value, str) or not value.endswith("Z"):
        return False
    try:
        datetime.fromisoformat(value[:-1] + "+00:00")
    except ValueError:
        return False
    return True


def _validate_parked_row(index: int, row: Any) -> tuple[dict[str, Any] | None, str]:
    """1 行を検証し、契約の 5 key だけを抜き出す。``(row, "")`` か ``(None, 理由)``。

    知らない key (``operator_task`` / 本文など) はここで落とす (D2'):
    store に列が無いので、届いても保存のしようがない形にしておく。
    """
    where = f"rows[{index}]"
    if not isinstance(row, dict):
        return None, f"{where} must be an object"
    for key in ("thread_id", "head_msg_id"):
        value = row.get(key)
        if not isinstance(value, str) or not value:
            return None, f"{where}.{key} is required and must be a non-empty string"
    if not _is_addressable_id(row["thread_id"]):
        return None, (
            f"{where}.thread_id must match [A-Za-z0-9._-]+ and not be '.' or '..'"
        )
    if not isinstance(row.get("lane"), str):
        return None, f"{where}.lane is required and must be a string"
    if "last_msg_at" not in row:
        return None, f"{where}.last_msg_at is required (string or null)"
    last_msg_at = row["last_msg_at"]
    if last_msg_at is not None and not isinstance(last_msg_at, str):
        return None, f"{where}.last_msg_at must be a string or null"
    # Strict JSON boolean, as on the material PUT: "true" / 1 are refused.
    if not isinstance(row.get("protocol_violation"), bool):
        return None, f"{where}.protocol_violation is required and must be a JSON boolean"
    return {
        "thread_id": row["thread_id"],
        "head_msg_id": row["head_msg_id"],
        "lane": row["lane"],
        "last_msg_at": last_msg_at,
        "protocol_violation": row["protocol_violation"],
    }, ""


@router.put("/v1/decisions/{project}/parked")
async def put_parked_index(
    project: str,
    request: Request,
) -> JSONResponse:
    """``project`` の人待ち一覧を丸ごと置き換える。

    検証に 1 つでも違反があれば 400 で、何も保存しない (前の集合が残る)。
    ``rows: []`` は正しい入力で、その project の集合を空にし、最終同期時刻を
    更新する。成功は 200 ``{project, received_at, row_count,
    previous_row_count}``。store が書けなければ 503
    ``ParkedIndexStoreUnavailable`` (rollback 済み、前の集合が残る)。

    ``thread_id`` と ``{project}`` が path の 2 セグメントなので、材料の
    ``/{project}/{thread_id}/material`` (3 セグメント) とは衝突しない。
    """
    if not _is_addressable_id(project):
        return _parked_bad_request(
            "project must match [A-Za-z0-9._-]+ and not be '.' or '..'",
            project=project,
        )
    body, refused = await read_json_object(request, error_type="InvalidParkedIndexPayload")
    if body is None:
        assert refused is not None
        return refused
    schema = body.get("schema")
    if isinstance(schema, bool) or schema != _PARKED_SCHEMA:
        return _parked_bad_request(f"schema must be {_PARKED_SCHEMA}", schema=schema)
    scope = body.get("scope")
    if scope != _PARKED_SCOPE:
        return _parked_bad_request(f"scope must be {_PARKED_SCOPE!r}", scope=scope)
    stale_after = body.get("stale_after_seconds")
    if not is_stale_after_seconds(stale_after):
        return _parked_bad_request(
            f"stale_after_seconds must be an integer in 1..{SQLITE_INT_MAX}",
            stale_after_seconds=stale_after,
            max=SQLITE_INT_MAX,
        )
    generated_at = body.get("generated_at")
    if not _is_iso_z(generated_at):
        return _parked_bad_request(
            "generated_at must be an ISO-8601 UTC string ending in 'Z'",
            generated_at=generated_at,
        )
    raw_rows = body.get("rows")
    if not isinstance(raw_rows, list):
        return _parked_bad_request("rows must be a list")

    rows: list[dict[str, Any]] = []
    seen: set[str] = set()
    for index, raw in enumerate(raw_rows):
        row, error = _validate_parked_row(index, raw)
        if row is None:
            return _parked_bad_request(error)
        if row["thread_id"] in seen:
            return _parked_bad_request(
                f"rows[{index}].thread_id is duplicated", thread_id=row["thread_id"]
            )
        seen.add(row["thread_id"])
        rows.append(row)

    try:
        # Acquisition is inside the guard: constructing the store creates the
        # db directory, and a failure there is the same outage as a failed
        # write (503), not an unhandled 500.
        store = _get_parked_index_store()
        result = await store.replace(
            project,
            {
                "schema": schema,
                "scope": scope,
                "generated_at": generated_at,
                "stale_after_seconds": stale_after,
                "rows": rows,
            },
        )
    except Exception as e:  # noqa: BLE001 - report the store outage instead of 500
        logger.error("parked index PUT: store raised", project=project, error=str(e))
        return JSONResponse(
            status_code=503,
            content={
                "error_type": "ParkedIndexStoreUnavailable",
                "error": str(e),
                "details": {"project": project},
            },
        )
    return JSONResponse(status_code=200, content=result)


__all__ = [
    "router",
    "_is_parked_to_human",
    "_has_standalone_next_line",
    "no_target_refusal",
    "_is_not_found",
    "_render_decision_error_page",
    "_render_decision_page",
    "_thread_page_url",
    "_conclair_thread_url",
    "_head_msg_id_from_thread",
    "_classify_judgement_state",
    "_choice_options_from_material",
    "_get_material_store",
    "_get_parked_index_store",
    "_COMPOSER_STATUS_OK",
    # I-19 / D-36 / D-37 / D-38 (msg-146 §3): registered-target filtering
    "_candidate_authors",
    "_participant_choices_registered",
    "_resolve_default_target",
    "_lookup_one_with_budget",
    "_LookupVerdict",
    "NO_TARGET_VALUE",
    "NO_TARGET_LABEL",
    # D-35 + D-31 exhaustive fallback (Einstein msg-147 §3)
    "_pick_checked_choice",
    "_FREEFORM_ONLY_VALUE",
    "compose_decision_post",
    # N-1〜N-8: 「判断待ちではありません」の 3 状態分類 (msg-137)
    "_classify_not_waiting",
    "_is_human_decide",
    "_msg_timestamp",
    "_load_material",
    "_default_next_participant_for_not_waiting",
    "_thread_write_state",
    "_NW_STORE_UNAVAILABLE",
    "_NW_NO_MATERIAL",
    "_NW_MATERIAL_HEAD_UNREADABLE",
    "_NW_NO_MESSAGES",
    "_NW_HEAD_NOT_IN_WINDOW",
    "_NW_TAIL_INCOMPLETE",
    "_NW_HEAD_IS_CURRENT",
]
