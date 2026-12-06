"""判断の「次の担当」の既定値 ——— 選択肢ごとに Lexora light で推定する。

## なぜ要るか

Takahito (2026-12-06):「NEXT を必ず手動で選択しなければいけない状態になって
いるのが不便。実装についての判断なら次は Heisenberg とか、基本的に NEXT は
僕の裁定時点で決まっている。デフォルト値を入れておいてほしい。変更したい
ときは手動で変更する」。

それまでの既定は「宛先を送らない」で、選択肢の本文には ``NEXT:`` 行が無い
∴ 触らずに送ると I-20 で必ず拒否された ——— 実質「毎回選べ」だった。

## なぜ選択肢ごとか (実測)

過去の裁定 92 件で、人が実際に選んだ宛先と比べた (2026-12-06):

- スレッドの形から決める (駐機 msg の著者 / owner / 直前に作業していた人 /
  駐機 msg の ``NEXT:`` 行) と 20〜45%。「常に Bohr」でも 52%。
- 宛先は**どの選択肢を選んだか**でほぼ決まっていた。同じスレッドでも
  「設計を直す」なら Bohr、「実装する」なら Heisenberg。
- 選択肢と直近の発言を Lexora light に渡し、選択肢ごとに推定させると
  53 件中 37 件 (70%)、2026-10-15 以降の 15 件では 11 件 (73%) が一致。
  外れの多くは「人が手で merge する」選択肢で、過去の宛先自体が
  Bohr と Heisenberg に割れている。

∴ 推定は**初期値**にしか使わない。select は人が送る前に見て変えられる。

## いつ作るか

- **材料が届いたとき** (``PUT /v1/decisions/{p}/{t}/material`` の直後に裏で)。
  人が画面を開くのは通常それより後なので、開いた時点では出来ている。
- 開いた時点で無ければ ``decision_next_hint_wait_seconds`` まで待ち、
  間に合わなければ推定は裏で続けて今回は fallback で描く。
- 同じ材料に対する推定は同時に 1 本だけ (``_INFLIGHT``)。

結果は :class:`DecisionNextHintStore` に ``head_msg_id`` と材料の指紋
(:func:`material_fingerprint`) 付きで置く ∴ 材料が更新されれば自然に作り直す。
head が同じまま選択肢だけ差し替えられても、指紋が変わるので古い推定は使わない
(進行中の推定も指紋ごとに別)。差し替えより前の材料の推定が後から終わっても、
新しい材料の結果を上書きしない (:data:`_LATEST`)。
**このモジュールは web プロセス (main.py) でしか
動かない** ——— 材料の PUT もページもそこにある。

## 推定が無いとき

「このスレッドで直前に作業していた人」= ``decision_next_fallback_authors``
(既定 Bohr / Heisenberg) のうち最後に発言した人。それも居なければ
「宛先を送らない」(従来どおり)。
"""

from __future__ import annotations

import asyncio
import hashlib
import json
import re
from typing import Any

from magickit.adapters.lexora import LexoraAdapter
from magickit.config import Settings, get_settings
from magickit.core.decision_next_hints import DecisionNextHintStore, NextHints
from magickit.mcp.tools import chatroom as chatroom_tools
from magickit.utils.logging import get_logger

logger = get_logger(__name__)

#: 要求する tier。``decision_summary.REQUESTED_TIER`` と同じく**要求であって
#: 観測ではない**。light はローカル vLLM ∴ 課金ゼロ、1 件 3 秒前後 (実測)。
REQUESTED_TIER = "light"

#: プロンプトに入れる直近の発言の数と、1 発言あたりの上限文字数。
#: 評価 (70%) はこの値で測った。
TAIL_MESSAGES = 4
TAIL_CHARS = 1500

#: 応答の上限。返すのは ``{"next": {"A": "Bohr", ...}}`` だけ。
_MAX_TOKENS = 300

_HUMAN_NAMES = frozenset(n.casefold() for n in chatroom_tools.HUMAN_IDENTITY_NAMES)

#: 進行中の推定。key = (project, thread_id, head_msg_id, 材料の指紋)。参照を
#: 持っておかないと ``create_task`` の task が GC されうる (asyncio のドキュメントの注意)。
_INFLIGHT: dict[tuple[str, str, str, str], asyncio.Task[NextHints]] = {}

#: スレッドごとに最後に PUT された材料 (head_msg_id, 指紋)。材料の PUT
#: (:func:`schedule_for_material`) だけが書く。差し替え前の材料の推定が後から
#: 終わっても、これと違えば保存しない (新しい材料の結果を上書きしない)。
#: プロセス内の記録 ∴ 再起動後の最初の PUT までは制限しない。
_LATEST: dict[tuple[str, str], tuple[str, str]] = {}

#: スレッドごとの保存の鍵。:data:`_LATEST` との比較と保存 (await を挟む) を
#: ひとまとめにする。比較を通った古い推定が保存の途中で譲っている間に、新しい
#: 材料の推定が先に保存し、それを古い方が後から上書きする、を防ぐ
#: (tests/unit/test_decision_next.py::test_an_older_estimate_in_the_middle_of_storing_does_not_evict_the_newer)。
_STORE_LOCKS: dict[tuple[str, str], asyncio.Lock] = {}

#: :func:`schedule_for_material` の task の参照置き場 (同じく GC 対策)。
_BACKGROUND: set[asyncio.Task[None]] = set()


def hint_candidates(settings: Settings) -> list[str]:
    """推定の候補。役割の説明があり、select の出どころにも載っている名前だけ。

    ``human`` は入れない (``NEXT: human`` は止める宛先で、既定にすると触らずに
    送ったときにループが止まる)。Prismind 登録の確認は描画時に select の候補と
    突き合わせて行う (:func:`usable_hints`)。
    """
    allowed = {str(n) for n in settings.decision_next_participant_choices}
    return [
        name
        for name in settings.decision_next_roles
        if name in allowed and name.casefold() not in _HUMAN_NAMES
    ]


def system_prompt(settings: Settings, candidates: list[str]) -> str:
    """モデルへの指示。役割の説明は設定から (Prismind の記述は使えない)。"""
    roles = "\n".join(
        f"- {name}: {settings.decision_next_roles[name]}" for name in candidates
    )
    return (
        "You decide who acts next after a person answers a decision request. "
        "You do not judge the options.\n\n"
        "The people who can act next:\n"
        f"{roles}\n\n"
        "For EACH option, name the one person who should act next if the person "
        "chooses that option: the one who carries out the option, or, when the "
        "person carries it out by hand, the one who follows up after it.\n"
        'Answer with JSON only: {"next": {"<option id>": "<name>", ...}}. '
        "Use only the names listed above. Give every option id exactly once."
    )


def option_ids(material: dict[str, Any]) -> list[str]:
    """材料の選択肢の id (判断ページが描く選択肢と同じ条件で拾う)。"""
    ids: list[str] = []
    for opt in material.get("options") or []:
        if not isinstance(opt, dict):
            continue
        oid, label = opt.get("id"), opt.get("label")
        if isinstance(oid, str) and oid and isinstance(label, str) and label:
            if oid not in ids:
                ids.append(oid)
    return ids


def material_fingerprint(material: dict[str, Any]) -> str:
    """推定に効く材料の中身 (問いと、画面に出る選択肢) の指紋。

    :func:`build_user_prompt` が材料から読むのと同じものだけを入れる ∴ 推奨や
    保存時刻が違っても同じ指紋になり、選択肢の中身が変われば別の指紋になる。
    """
    ids = option_ids(material)
    options = [
        [opt.get("id"), opt.get("label"), opt.get("gain") or "", opt.get("loss") or ""]
        for opt in material.get("options") or []
        if isinstance(opt, dict) and opt.get("id") in ids
    ]
    payload = json.dumps(
        {"question": material.get("question") or "", "options": options},
        ensure_ascii=False,
        sort_keys=True,
    )
    return hashlib.sha256(payload.encode("utf-8")).hexdigest()[:32]


def build_user_prompt(
    material: dict[str, Any],
    messages: list[dict[str, Any]],
    thread_meta: dict[str, Any],
) -> str:
    """スレッドの題・直近の発言・問い・選択肢を 1 本の入力にする。

    直近の発言は材料の head まで (head より後ろは材料が知らない議論)。
    """
    head = str(material.get("head_msg_id") or "")
    upto = messages
    for i, msg in enumerate(messages):
        if msg.get("msg_id") == head:
            upto = messages[: i + 1]
            break
    tail = upto[-TAIL_MESSAGES:]
    tail_text = "\n\n".join(
        f"[{m.get('msg_id')} by {m.get('author')} ({m.get('type')})]\n"
        f"{str(m.get('content') or '')[:TAIL_CHARS]}"
        for m in tail
    )
    options = "\n".join(
        f"{opt.get('id')}: {opt.get('label')}\n"
        f"  gain: {opt.get('gain') or ''}\n"
        f"  loss: {opt.get('loss') or ''}"
        for opt in material.get("options") or []
        if isinstance(opt, dict) and opt.get("id") in option_ids(material)
    )
    title = thread_meta.get("title") or thread_meta.get("thread_id") or ""
    return (
        f"Thread: {title}\n\n"
        f"Latest messages (oldest first):\n{tail_text}\n\n"
        f"Question put to the person:\n{material.get('question') or ''}\n\n"
        f"Options:\n{options}"
    )


def response_format(ids: list[str], candidates: list[str]) -> dict[str, Any]:
    """出力の形を**デコードの段階で**縛る (``decision_summary`` と同じ理由)。

    id ごとに候補名の enum を課す ∴ 知らない名前・欠けた id はそもそも出ない。
    それでも :func:`parse_hints` で照合し直す (backend が schema を無視する日に
    黙って変な名前を既定にしない)。
    """
    return {
        "type": "json_schema",
        "json_schema": {
            "name": "decision_next",
            "schema": {
                "type": "object",
                "required": ["next"],
                "additionalProperties": False,
                "properties": {
                    "next": {
                        "type": "object",
                        "required": ids,
                        "additionalProperties": False,
                        "properties": {
                            i: {"type": "string", "enum": candidates} for i in ids
                        },
                    }
                },
            },
        },
    }


def parse_hints(text: str, ids: list[str], candidates: list[str]) -> dict[str, str]:
    """応答から ``{option_id: name}`` を取る。**信用せずに照合する。**

    知らない id・候補に無い名前は捨てる (その選択肢は fallback になる)。
    JSON が読めなければ ``ValueError``。
    """
    match = re.search(r"\{.*\}", text or "", re.S)
    if match is None:
        raise ValueError("no JSON object in the response")
    payload = json.loads(match.group(0))
    raw = payload.get("next") if isinstance(payload, dict) else None
    if not isinstance(raw, dict):
        raise ValueError("response has no 'next' object")
    allowed = set(candidates)
    return {
        oid: name
        for oid, name in raw.items()
        if oid in ids and isinstance(name, str) and name in allowed
    }


async def infer_hints(
    material: dict[str, Any],
    messages: list[dict[str, Any]],
    thread_meta: dict[str, Any],
    *,
    settings: Settings,
) -> dict[str, str]:
    """Lexora に 1 回聞いて ``{option_id: name}`` を返す。失敗は例外で返す。"""
    ids = option_ids(material)
    candidates = hint_candidates(settings)
    if not ids or not candidates:
        return {}
    lexora = LexoraAdapter(
        base_url=settings.lexora_url,
        # 既定の 240s は重い文書処理向け。人が待つことがあるので継承しない。
        timeout=settings.decision_next_hint_timeout_seconds,
    )
    try:
        text = await asyncio.wait_for(
            lexora.chat(
                messages=[
                    {"role": "system", "content": system_prompt(settings, candidates)},
                    {
                        "role": "user",
                        "content": build_user_prompt(material, messages, thread_meta),
                    },
                ],
                max_tokens=_MAX_TOKENS,
                temperature=0,
                model=REQUESTED_TIER,
                response_format=response_format(ids, candidates),
            ),
            timeout=settings.decision_next_hint_timeout_seconds,
        )
    finally:
        await lexora.close()
    return parse_hints(text, ids, candidates)


def _store(settings: Settings) -> DecisionNextHintStore:
    return DecisionNextHintStore(db_path=settings.db_path)


async def _stored(
    project: str, thread_id: str, material: dict[str, Any], settings: Settings
) -> NextHints | None:
    """この材料 (head と指紋) の保存済みの推定。失敗の記録も返す。読めなければ ``None``。"""
    try:
        return await _store(settings).get(
            project=project,
            thread_id=thread_id,
            head_msg_id=str(material.get("head_msg_id") or ""),
            material_fp=material_fingerprint(material),
        )
    except Exception as e:  # noqa: BLE001 - 読めなければ作り直しに倒す
        logger.warning(
            "decision next hints unreadable",
            project=project, thread_id=thread_id, error=str(e),
        )
        return None


async def _compute_and_store(
    project: str,
    thread_id: str,
    material: dict[str, Any],
    messages: list[dict[str, Any]],
    thread_meta: dict[str, Any],
    settings: Settings,
) -> NextHints:
    """推定して保存する。失敗も保存する (同じ材料で呼び直さないため)。"""
    head = str(material.get("head_msg_id") or "")
    fp = material_fingerprint(material)
    error: str | None = None
    try:
        hints = await infer_hints(material, messages, thread_meta, settings=settings)
    except Exception as e:  # noqa: BLE001 - 推定の失敗で判断を止めない
        hints = {}
        error = f"{type(e).__name__}: {e}"[:500]
        logger.warning(
            "decision next hints failed",
            project=project, thread_id=thread_id, head_msg_id=head, error=error,
        )
    lock = _STORE_LOCKS.setdefault((project, thread_id), asyncio.Lock())
    async with lock:
        latest = _LATEST.get((project, thread_id))
        if latest is not None and latest != (head, fp):
            # 推定中に材料が差し替えられた。この結果は今回の呼び手には返すが、
            # 新しい材料の行を上書きしない。
            logger.info(
                "decision next hints superseded, not stored",
                project=project, thread_id=thread_id, head_msg_id=head,
            )
            return NextHints(
                head_msg_id=head, material_fp=fp, hints=hints, error=error,
                tier=REQUESTED_TIER, generated_at="",
            )
        try:
            await _store(settings).put(
                project=project,
                thread_id=thread_id,
                head_msg_id=head,
                material_fp=fp,
                hints=hints,
                error=error,
                tier=REQUESTED_TIER,
            )
        except Exception as e:  # noqa: BLE001 - 保存できなくても今回の推定は使える
            logger.warning(
                "decision next hints not stored",
                project=project, thread_id=thread_id, error=str(e),
            )
    logger.info(
        "decision next hints",
        project=project, thread_id=thread_id, head_msg_id=head,
        hints=hints, error=error,
    )
    return NextHints(
        head_msg_id=head, material_fp=fp, hints=hints, error=error,
        tier=REQUESTED_TIER, generated_at="",
    )


def _start(
    project: str,
    thread_id: str,
    material: dict[str, Any],
    messages: list[dict[str, Any]],
    thread_meta: dict[str, Any],
    settings: Settings,
) -> asyncio.Task[NextHints]:
    """同じ材料の推定は 1 本だけ走らせる。"""
    key = (
        project,
        thread_id,
        str(material.get("head_msg_id") or ""),
        material_fingerprint(material),
    )
    task = _INFLIGHT.get(key)
    if task is not None and not task.done():
        return task
    task = asyncio.create_task(
        _compute_and_store(project, thread_id, material, messages, thread_meta, settings)
    )
    _INFLIGHT[key] = task
    task.add_done_callback(lambda _t, k=key: _INFLIGHT.pop(k, None))
    return task


async def get_hints(
    project: str,
    thread_id: str,
    material: dict[str, Any] | None,
    messages: list[dict[str, Any]],
    thread_meta: dict[str, Any],
    *,
    settings: Settings | None = None,
    wait_seconds: float | None = None,
) -> dict[str, str]:
    """描画用。保存済みならそれ、無ければ推定を始めて少しだけ待つ。

    ``material`` は**新鮮な材料だけ**を渡すこと (古い材料の選択肢は画面に
    出ないので、その推定も要らない)。何も得られなければ ``{}``。
    """
    settings = settings or get_settings()
    if not settings.decision_next_hint_enabled or not material:
        return {}
    head = str(material.get("head_msg_id") or "")
    if not head or not option_ids(material) or not hint_candidates(settings):
        return {}
    stored = await _stored(project, thread_id, material, settings)
    if stored is not None:
        return stored.hints
    task = _start(project, thread_id, material, messages, thread_meta, settings)
    wait = settings.decision_next_hint_wait_seconds if wait_seconds is None else wait_seconds
    try:
        # shield: 待ちを打ち切っても推定は裏で続け、次に開いたときに使う。
        result = await asyncio.wait_for(asyncio.shield(task), timeout=wait)
    except TimeoutError:
        return {}
    except Exception:  # noqa: BLE001 - _compute_and_store は投げないが念のため
        return {}
    return result.hints


def schedule_for_material(
    project: str, thread_id: str, material: dict[str, Any]
) -> None:
    """材料が届いた直後に、裏で推定を始める (応答は待たない)。"""
    settings = get_settings()
    if not settings.decision_next_hint_enabled:
        return
    if not option_ids(material) or not hint_candidates(settings):
        return
    # PUT の順に記録する (この関数は PUT の handler から同期で呼ばれる)。
    _LATEST[(project, thread_id)] = (
        str(material.get("head_msg_id") or ""),
        material_fingerprint(material),
    )

    async def _run() -> None:
        adapter = chatroom_tools._adapter()
        try:
            result = await adapter.get_thread(
                project=project, thread_id=thread_id, mode="full"
            )
        except Exception as e:  # noqa: BLE001
            logger.warning(
                "decision next hints: thread unreadable",
                project=project, thread_id=thread_id, error=str(e),
            )
            return
        finally:
            await adapter.close()
        if not isinstance(result, dict) or "error_type" in result:
            return
        messages = result.get("messages") or []
        thread_meta = result.get("thread") or {}
        # 材料が指す時点より後ろにスレッドが進んでいれば、その材料は画面に
        # 出ない (J-stale) ∴ 推定も要らない。
        if thread_meta.get("last_msg_id") != material.get("head_msg_id"):
            return
        # 同じ材料の PUT が繰り返されても推定し直さない (成功も失敗も保存済みなら
        # それを使う。get_hints と同じ規則)。進行中の重複は _start が弾く。
        if await _stored(project, thread_id, material, settings) is not None:
            return
        await _start(project, thread_id, material, messages, thread_meta, settings)

    try:
        task = asyncio.get_running_loop().create_task(_run())
    except RuntimeError:  # ループの外 (同期テスト等) では何もしない
        return
    _BACKGROUND.add(task)
    task.add_done_callback(_BACKGROUND.discard)


def usable_hints(hints: dict[str, str], participant_choices: list[str]) -> dict[str, str]:
    """select に実際に出る名前 (Prismind 登録済み) だけ残す。"""
    allowed = set(participant_choices)
    return {oid: name for oid, name in hints.items() if name in allowed}


def fallback_target(
    messages: list[dict[str, Any]],
    participant_choices: list[str],
    *,
    settings: Settings | None = None,
) -> str:
    """推定が無いときの既定 = 直前に作業していた人。居なければ空 (宛先を送らない)。"""
    settings = settings or get_settings()
    allowed = [
        n for n in settings.decision_next_fallback_authors if n in participant_choices
    ]
    for msg in reversed(messages):
        author = str(msg.get("author") or "")
        if author in allowed:
            return author
    return ""


def initial_target(
    hints: dict[str, str],
    *,
    checked_option_id: str | None,
    recommendation: str | None,
    fallback: str,
) -> str:
    """select の初期値。

    1. 選択肢が選ばれている → その選択肢の推定 (``static/js/decision.js`` が
       選択肢を選ぶたびに同じ順で切り替える)
    2. まだ何も選んでいない → 推奨の選択肢の推定 (選ぶ見込みが一番高い)
    3. どちらも無い → fallback

    エラーで描き直すとき (400) は使わない。送った宛先が候補に残っていればそれ、
    無ければ「宛先を送らない」に落とす (``decisions.build_judgement_context``)。
    """
    if checked_option_id and checked_option_id in hints:
        return hints[checked_option_id]
    if checked_option_id is None and recommendation and recommendation in hints:
        return hints[recommendation]
    return fallback


def drain_for_tests() -> list[asyncio.Task[Any]]:
    """テスト用: 進行中の task を返す (待ち合わせに使う)。"""
    return [*list(_INFLIGHT.values()), *list(_BACKGROUND)]


__all__ = [
    "REQUESTED_TIER",
    "build_user_prompt",
    "drain_for_tests",
    "fallback_target",
    "get_hints",
    "hint_candidates",
    "infer_hints",
    "initial_target",
    "option_ids",
    "parse_hints",
    "response_format",
    "schedule_for_material",
    "system_prompt",
    "usable_hints",
]
