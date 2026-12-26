"""人の作業の仕分けの巡回 (sweeper)。作業の判定と目的の判定を、それぞれ別の指紋と状態で回す。

spirrow-magickit/T-todo-board-by-remaining-human-work-llm-triage の PR1 (rev.4 msg-3938、
Einstein Round 6/7 の go)。画面にはつながない。LLM の呼び出しは :class:`LLMCall` として
外から渡す (測定スクリプトと試験が同じ巡回を使えるように)。

## 守ること

- 頼むティアは :data:`ALLOWED_TIERS` (``light`` / ``heavy``) だけ。ほかのティア名は送る前に
  :class:`TierRefused` ではじく (msg-3857 の 3)。
  pin: ``tests/unit/test_human_work_sweep.py::test_unknown_tier_refused_before_call``。
- 応答のモデル名を毎回 ``local_models`` と照らす (msg-3857 の 2)。一致しない、または名前が
  無い応答は保存せず、その巡回の残りを止めて ``state.halted`` を立てる。止まった次の巡回は
  1 件だけ送り、一致したときだけ保存して ``halted`` を解き、残りを進める (Obj-5-7)。
  pin: ``tests/unit/test_human_work_sweep.py::test_mismatch_halts_round_without_saving``,
  ``tests/unit/test_human_work_sweep.py::test_halted_round_sends_one_then_resumes``。
- 目的の判定は作業の判定と別の推論で、別の表に別の指紋で残す (Obj-5-5、Obj-5-6)。

## モデル名の照合が保証する範囲

spirrow-lexora 57727e2 (2026-12-25 に読んだ) では、応答の ``model`` は Lexora が backend に
**送った**名前で、応答した上流の自己申告ではない: ``api/routes.py:619`` で tier 名を解決した
名前に置き換えて送り、``api/routes.py:1032`` で backend の応答をそのまま返す。vllm は
``backends/vllm.py:590`` で上流の JSON をそのまま返し、anthropic は ``backends/anthropic.py:287``
で送った名前を ``model`` に書く (上流の名前はログにだけ残る、同 125-139 行)。
したがってこの照合で分かるのは「Lexora が ``Qwen3.8-27B`` を名乗る backend に送った」までで、
ティア名がローカル以外の backend に向いた設定変更は捕まえるが、同じ名前を持つ有料 backend
への切り替えは捕まえない。これは msg-3857 で受け入れたリスクの範囲として記録する。

停止の範囲 (Round 11 advisory 2 の文言): 応答のモデル名が許可リストにない場合、または
欠落している場合は、その応答を保存せず、以降の呼び出しをその巡回では行わない (それまでに
正常に処理した呼び出しは数に入らない)。許可されたモデル名と同じ名前を返す別経路は検出
できない。
停止は 1 巡回の中だけで効く: 一致しない応答の時点で、その巡回の残りを送らない。
``state`` はこのプロセスの中だけに持つ。巡回をまたいで共有されるのは、同じ
:class:`SweepState` を渡し続けたときだけ (再起動で消える)。
"""

from __future__ import annotations

from collections.abc import Awaitable, Callable, Sequence
from dataclasses import dataclass, field

from magickit.core import human_work as hw
from magickit.core import human_work_purpose as hp

ALLOWED_TIERS = frozenset({"light", "heavy"})


class TierRefused(ValueError):
    """``light`` / ``heavy`` 以外のティアを頼もうとした。"""


@dataclass(frozen=True)
class LLMReply:
    text: str
    #: 応答に書かれたモデル名。無ければ None (照合は通らない)。
    served_model: str | None


LLMCall = Callable[[str, str], Awaitable[LLMReply]]
"""``(tier, prompt) -> LLMReply``。"""


@dataclass(frozen=True)
class ThreadInput:
    project: str
    thread_id: str
    posts: tuple[hw.Post, ...]
    #: 目的の入力を作る関数。掲載中の作業を受け取る。None なら目的は回さない。
    purpose_input: Callable[[Sequence[hw.OpenItem]], hp.PurposeInput] | None = None
    #: スレッドの状態 (``active`` / ``resolved`` など)。空なら状態を入力に入れない。
    status: str = ""
    resolved_by_msg: str | None = None
    #: ``resolved_by_msg`` の投稿。``posts`` の範囲外でも参照用に入れる (rev.5)。
    resolved_post: hw.Post | None = None
    #: ``resolved_by_msg`` はあるのに投稿を取れなかった。作業の判定は読めない回として
    #: 記録し、次の巡回でやり直す (Round 10 advisory 1)。
    resolved_missing: bool = False


@dataclass
class SweepState:
    halted: bool = False
    halt_reason: str | None = None


@dataclass
class RoundReport:
    judged: list[str] = field(default_factory=list)
    skipped: list[str] = field(default_factory=list)
    unreadable: list[str] = field(default_factory=list)
    purpose: dict[str, str] = field(default_factory=dict)
    halted_on: str | None = None


def lexora_call(adapter, *, max_tokens: int = 4000) -> LLMCall:
    """:class:`magickit.adapters.lexora.LexoraAdapter` を :data:`LLMCall` にする。"""

    async def call(tier: str, prompt: str) -> LLMReply:
        if tier not in ALLOWED_TIERS:
            raise TierRefused(tier)
        text, served = await adapter.chat_with_served_model(
            [{"role": "user", "content": prompt}], model=tier, max_tokens=max_tokens
        )
        return LLMReply(text=text, served_model=served)

    return call


class _ModelMismatch(Exception):
    pass


async def _ask(
    call: LLMCall, tier: str, prompt: str, local_models: Sequence[str], state: SweepState
) -> LLMReply:
    if tier not in ALLOWED_TIERS:
        raise TierRefused(tier)
    reply = await call(tier, prompt)
    if not hw.served_model_allowed(reply.served_model, local_models):
        raise _ModelMismatch(repr(reply.served_model))
    # 止まっていたなら、この 1 件の一致で再開する (送るのは呼び出しが直列なので 1 件ずつ)。
    state.halted = False
    state.halt_reason = None
    return reply


async def _one_thread(
    t: ThreadInput,
    *,
    call: LLMCall,
    tier: str,
    local_models: Sequence[str],
    store: hw.HumanWorkStore,
    purposes: hp.PurposeStore,
    state: SweepState,
    max_posts: int,
    max_chars: int,
    report: RoundReport,
) -> None:
    key = f"{t.project}/{t.thread_id}"
    last = await store.last_ok(project=t.project, thread_id=t.thread_id)
    open_items = await store.open_items(project=t.project, thread_id=t.thread_id)
    window = hw.build_window(
        t.posts,
        cursor_seq=None if last is None else last["cursor_seq"],
        open_items=open_items,
        max_posts=max_posts,
        max_chars=max_chars,
    )
    thread_state = (t.status, t.resolved_by_msg) if t.status else None
    if t.resolved_post is not None and t.resolved_post.msg_id not in {
        p.msg_id for p in (*window.posts, *window.context)
    }:
        window = hw.Window(
            posts=window.posts,
            context=tuple(sorted((*window.context, t.resolved_post), key=lambda p: p.seq)),
            advance_to=window.advance_to,
            more_pending=window.more_pending,
        )
    fp = hw.input_fingerprint(window, open_items, thread_state)
    # 投稿が増えなくても、掲載中の作業があって状態が変わったら判定し直す (rev.5 advisory 3)。
    has_work = bool(window.posts) or (bool(open_items) and thread_state is not None)
    if t.resolved_missing:
        await store.record_unreadable(
            project=t.project, thread_id=t.thread_id, input_fp=fp,
            error=f"resolved_by_msg {t.resolved_by_msg} not fetched", tier=tier,
        )
        report.unreadable.append(key)
    elif has_work and not (last is not None and last["input_fp"] == fp):
        reply = await _ask(
            call, tier, hw.build_prompt(window, open_items, thread_state), local_models, state
        )
        try:
            verdict = hw.validate_answer(reply.text, window=window, open_items=open_items)
        except hw.Unreadable as e:
            await store.record_unreadable(
                project=t.project, thread_id=t.thread_id, input_fp=fp, error=str(e),
                tier=tier, served_model=reply.served_model,
            )
            report.unreadable.append(key)
        else:
            await store.apply_ok(
                project=t.project, thread_id=t.thread_id, window=window, verdict=verdict,
                input_fp=fp, tier=tier, served_model=reply.served_model,
                keep_cursor=None if last is None else (last["cursor_msg_id"], last["cursor_seq"]),
            )
            report.judged.append(key)
            open_items = await store.open_items(project=t.project, thread_id=t.thread_id)
    else:
        report.skipped.append(key)

    if t.purpose_input is None:
        return
    pin = t.purpose_input(open_items)
    pfp = hp.purpose_fingerprint(pin)
    if not hp.should_run(await purposes.last(project=t.project, thread_id=t.thread_id), pfp):
        return
    prompt = hp.build_purpose_prompt(pin)
    if prompt is None:
        result = hp.insufficient_result(pin)
        await purposes.record(project=t.project, thread_id=t.thread_id, input_fp=pfp, result=result)
        report.purpose[key] = "unknown-insufficient"
        return
    reply = await _ask(call, tier, prompt, local_models, state)
    try:
        result = hp.validate_purpose(reply.text, inp=pin)
    except hp.PurposeRetry as e:
        await purposes.record(
            project=t.project, thread_id=t.thread_id, input_fp=pfp, result=None, error=str(e),
        )
        report.purpose[key] = "retry"
    else:
        await purposes.record(project=t.project, thread_id=t.thread_id, input_fp=pfp, result=result)
        report.purpose[key] = result.state


async def run_round(
    threads: Sequence[ThreadInput],
    *,
    call: LLMCall,
    tier: str,
    local_models: Sequence[str],
    store: hw.HumanWorkStore,
    purposes: hp.PurposeStore,
    state: SweepState,
    max_posts: int = 40,
    max_chars: int = 60000,
) -> RoundReport:
    """1 巡回。呼び出しは直列。止まっていれば最初の 1 件の応答が一致したときだけ再開し、
    一致しなければその 1 件も保存せずに巡回を止める (呼び出しの単位で数える: 入力が変わらず
    呼ばないスレッドは 1 件に数えない。停止の規則はこの関数だけが持つ)。"""
    if tier not in ALLOWED_TIERS:
        raise TierRefused(tier)
    report = RoundReport()
    for t in threads:
        try:
            await _one_thread(
                t, call=call, tier=tier, local_models=local_models, store=store,
                purposes=purposes, state=state, max_posts=max_posts, max_chars=max_chars,
                report=report,
            )
        except _ModelMismatch as e:
            state.halted = True
            state.halt_reason = f"仕分け停止中：ローカル以外のモデルが応答 ({e})"
            report.halted_on = f"{t.project}/{t.thread_id}"
            return report
    return report
