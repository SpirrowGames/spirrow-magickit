"""実測の起動 (msg-4025 手順 2)。:func:`human_work_measure.measure` を本物の経路でつなぐ。

画面にはつながない。報告は JSON で ``--out`` に書くだけで、chatroom には投稿しない。

- スレッドは Conclair の ``get_thread(mode="full")`` で読む (``--conclair-url``)。
- LLM は Lexora の ``light`` / ``heavy`` だけ (``--lexora-url``、``--tier``)。宛先は引数で渡す
  (msg-4025: mindwire がすでに使っている Lexora)。応答のモデル名は毎回
  ``--local-model`` と照らし、合わなければその巡回を止める (:mod:`human_work_sweep`)。
  有料のモデルへ流す経路はこの起動には無い。

使い方::

    python -m magickit.core.human_work_measure_run --cases tests/data/human_work/cases.json \\
        --conclair-url <conclair> --lexora-url <lexora> --tier light --out <report.json>

報告の組み立て: :func:`build_report` (pin:
``tests/unit/test_human_work_measure.py::test_build_report_carries_targets_and_cases``)。
"""

from __future__ import annotations

import argparse
import asyncio
import json
from dataclasses import asdict
from pathlib import Path
from typing import Any

from magickit.core.human_work_measure import (
    MODEL_CHECK_LIMIT,
    MeasureResult,
    against_targets,
    check_cases,
    load_cases,
    measure,
)


def build_report(res: MeasureResult, *, tier: str) -> dict[str, Any]:
    """指標ごとの分子・分母・目安と、ケースごとの記録を 1 つの JSON にする。"""
    return {
        "tier": tier,
        "halted": res.halted,
        "model_check_limit": MODEL_CHECK_LIMIT,
        "tuning": {"targets": against_targets(res.tuning), "score": asdict(res.tuning)},
        "held": {"targets": against_targets(res.held), "score": asdict(res.held)},
        "cases": [asdict(r) for r in res.reports],
    }


async def _run(args: argparse.Namespace) -> int:
    from magickit.adapters.chatroom import ChatroomAdapter
    from magickit.adapters.lexora import LexoraAdapter
    from magickit.core.human_work_sweep import lexora_call

    cases = load_cases(args.cases)
    problems = check_cases(cases)
    if problems:
        print("\n".join(problems))
        return 2
    chat = ChatroomAdapter(args.conclair_url, timeout=args.timeout)
    lex = LexoraAdapter(args.lexora_url, timeout=args.timeout)

    async def fetch(project: str, thread_id: str):
        return await chat.get_thread(project=project, thread_id=thread_id, mode="full")

    res = await measure(cases, fetch=fetch, call=lexora_call(lex), tier=args.tier,
                        local_models=args.local_model)
    Path(args.out).write_text(
        json.dumps(build_report(res, tier=args.tier), ensure_ascii=False, indent=2),
        encoding="utf-8")
    return 0


def main(argv: list[str] | None = None) -> int:
    p = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    p.add_argument("--cases", required=True)
    p.add_argument("--conclair-url", required=True)
    p.add_argument("--lexora-url", required=True)
    p.add_argument("--tier", choices=["light", "heavy"], default="light")
    p.add_argument("--local-model", action="append", default=None)
    p.add_argument("--timeout", type=float, default=600.0)
    p.add_argument("--out", required=True)
    args = p.parse_args(argv)
    if not args.local_model:
        from magickit.config import get_settings

        args.local_model = list(get_settings().human_work_local_models)
    return asyncio.run(_run(args))


if __name__ == "__main__":
    raise SystemExit(main())
