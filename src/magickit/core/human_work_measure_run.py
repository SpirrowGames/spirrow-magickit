"""実測の起動 (msg-4025 手順 2)。:func:`human_work_measure.measure` を本物の経路でつなぐ。

画面にはつながない。報告は JSON で ``--out`` に書くだけで、chatroom には投稿しない。

- スレッドは Magickit の MCP の ``chatroom_get_thread`` で読む (``--mcp-url``。msg-4037)。
  引数は ``mode="full"``・``digest="off"``・``identity_name`` は空 (既読位置を進めない)。
  Conclair に直接つなぐ経路は持たない (Round 22 advisory 1)。応答の包み
  (structuredContent / TextContent の JSON) は :func:`unwrap_tool_result` で外す (pin:
  ``tests/unit/test_human_work_measure.py::test_unwrap_structured_and_text``)。
  形が合わなければ :class:`ContractError` で、LLM を呼ぶ前に全件が止まる。
- LLM は Lexora の ``light`` / ``heavy`` だけ (``--lexora-url``、``--tier``)。宛先は引数で渡す
  (msg-4025: mindwire がすでに使っている Lexora)。応答のモデル名は毎回
  ``--local-model`` と照らし、合わなければその巡回を止める (:mod:`human_work_sweep`)。
  有料のモデルへ流す経路はこの起動には無い。

使い方::

    python -m magickit.core.human_work_measure_run --cases tests/data/human_work/cases.json \\
        --mcp-url <magickit-mcp> --lexora-url <lexora> --tier light --out <report.json>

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
    ContractError,
    MeasureResult,
    against_targets,
    check_cases,
    load_cases,
    measure,
)


def unwrap_tool_result(res: Any) -> dict[str, Any]:
    """MCP の ``call_tool`` の結果から ``chatroom_get_thread`` の応答 (dict) を取り出す。

    ``is_error`` なら、または中身が JSON の object として読めなければ :class:`ContractError`。
    structuredContent を先に見る (FastMCP の ``{"result": ...}`` の包みも外す)。無ければ
    最初の TextContent を JSON として読む。
    """
    if getattr(res, "is_error", False) or getattr(res, "isError", False):
        raise ContractError("tool returned is_error")
    sc = getattr(res, "structured_content", None)
    if sc is None:
        sc = getattr(res, "structuredContent", None)
    if isinstance(sc, dict):
        if set(sc) == {"result"} and isinstance(sc["result"], dict):
            return sc["result"]
        return sc
    for block in getattr(res, "content", None) or []:
        text = getattr(block, "text", None)
        if text is None:
            continue
        try:
            data = json.loads(text)
        except ValueError as e:
            raise ContractError(f"text content is not JSON: {e}") from e
        if not isinstance(data, dict):
            raise ContractError(f"text content is {type(data).__name__}, not an object")
        return data
    raise ContractError("no structured or text content")


def build_report(res: MeasureResult, *, tier: str) -> dict[str, Any]:
    """指標ごとの分子・分母・目安と、ケースごとの記録を 1 つの JSON にする。"""
    return {
        "tier": tier,
        "halted": res.halted,
        "precheck_failed": res.precheck_failed,
        "model_check_limit": MODEL_CHECK_LIMIT,
        "tuning": {"targets": against_targets(res.tuning), "score": asdict(res.tuning)},
        "held": {"targets": against_targets(res.held), "score": asdict(res.held)},
        "cases": [asdict(r) for r in res.reports],
    }


async def _run(args: argparse.Namespace) -> int:
    from fastmcp import Client

    from magickit.adapters.lexora import LexoraAdapter
    from magickit.core.human_work_sweep import lexora_call

    cases = load_cases(args.cases)
    problems = check_cases(cases)
    if problems:
        print("\n".join(problems))
        return 2
    lex = LexoraAdapter(args.lexora_url, timeout=args.timeout)
    async with Client(args.mcp_url, auth=args.mcp_auth, timeout=args.timeout) as client:

        async def fetch(project: str, thread_id: str):
            try:
                res = await client.call_tool(
                    "chatroom_get_thread",
                    {"project": project, "thread_id": thread_id, "mode": "full",
                     "digest": "off", "identity_name": ""},
                    raise_on_error=False)
            except Exception as e:  # noqa: BLE001 - 取得の失敗は全件停止に回す
                raise ContractError(f"{type(e).__name__}: {e}") from e
            return unwrap_tool_result(res)

        res = await measure(cases, fetch=fetch, call=lexora_call(lex), tier=args.tier,
                            local_models=args.local_model)
    Path(args.out).write_text(
        json.dumps(build_report(res, tier=args.tier), ensure_ascii=False, indent=2),
        encoding="utf-8")
    return 0 if res.precheck_failed is None else 3


def main(argv: list[str] | None = None) -> int:
    p = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    p.add_argument("--cases", required=True)
    p.add_argument("--mcp-url", required=True)
    p.add_argument("--mcp-auth", default=None,
                   help="fastmcp Client の auth (例: oauth、または bearer token)。既定なし")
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
