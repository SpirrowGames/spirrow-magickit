"""chatroom のスレッド (Conclair の ``get_thread`` の応答) から :class:`ThreadInput` を作る。

spirrow-magickit/T-todo-board-by-remaining-human-work-llm-triage rev.5 (msg-3986、Einstein
Round 10 の go)。画面にはつながない。

- 投稿の ``seq`` はスレッド内の並び順 (0 始まり)、時刻は ``timestamp`` (``Post.at``)。
- スレッドの状態と ``resolved_by_msg`` を入れる。``resolved_by_msg`` の投稿は、最近の投稿の
  範囲から外れていても ``resolved_post`` として入れる。値があるのに投稿が見つからないときは
  ``resolved_missing`` を立てる (作業の判定は読めない回になり、次の巡回でやり直す)。
  pin: ``tests/unit/test_human_work_input.py::test_resolved_by_msg_missing_is_retried``。
- close を記録として作業の完了にはしない。済みは LLM が投稿を根拠に判定する (Obj-9-1 cut)。
"""

from __future__ import annotations

from collections.abc import Callable, Mapping, Sequence
from typing import Any

from magickit.core import human_work as hw
from magickit.core import human_work_purpose as hp
from magickit.core.human_work_sweep import ThreadInput


def posts_from_messages(messages: Sequence[Mapping[str, Any]]) -> tuple[hw.Post, ...]:
    out = []
    for i, m in enumerate(messages):
        msg_id = str(m.get("msg_id") or "")
        if not msg_id:
            continue
        out.append(
            hw.Post(
                msg_id=msg_id,
                seq=i,
                author=str(m.get("author") or ""),
                body=str(m.get("content") or ""),
                at=(str(m["timestamp"]) if m.get("timestamp") else None),
            )
        )
    return tuple(out)


def ruling_candidates(messages: Sequence[Mapping[str, Any]]) -> tuple[hw.Post, ...]:
    """裁定の候補 (:func:`human_work_purpose.is_ruling_candidate`)。"""
    posts = {p.msg_id: p for p in posts_from_messages(messages)}
    return tuple(
        posts[str(m.get("msg_id"))]
        for m in messages
        if str(m.get("msg_id") or "") in posts
        and hp.is_ruling_candidate(m.get("author"), m.get("role"))
    )


def build_thread_input(
    project: str,
    thread_id: str,
    result: Mapping[str, Any],
    *,
    purpose_input: Callable[[Sequence[hw.OpenItem]], hp.PurposeInput] | None = None,
) -> ThreadInput:
    """``get_thread(mode="full")`` の応答から 1 スレッドの入力を作る。"""
    messages = list(result.get("messages") or [])
    meta = result.get("thread") or {}
    posts = posts_from_messages(messages)
    status = str(meta.get("status") or "")
    resolved_by = meta.get("resolved_by_msg") or None
    resolved_by = str(resolved_by) if resolved_by else None
    resolved_post = None
    missing = False
    if resolved_by:
        found = [p for p in posts if p.msg_id == resolved_by]
        if found:
            resolved_post = found[0]
        else:
            missing = True
    return ThreadInput(
        project=project,
        thread_id=thread_id,
        posts=posts,
        purpose_input=purpose_input,
        status=status,
        resolved_by_msg=resolved_by,
        resolved_post=resolved_post,
        resolved_missing=missing,
    )
