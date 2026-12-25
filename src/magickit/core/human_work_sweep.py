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
    fp = hw.input_fingerprint(window, open_items)
    if window.posts and not (last is not None and last["input_fp"] == fp):
        reply = await _ask(call, tier, hw.build_prompt(window, open_items), local_models, state)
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
    一致しなければその 1 件も保存せずに巡回を止める (:func:`human_work.plan_round` と同じ規則を、
    呼び出しの単位で当てる: 入力が変わらず呼ばないスレッドは 1 件に数えない)。"""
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
