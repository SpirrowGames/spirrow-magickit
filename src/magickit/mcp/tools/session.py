"""Session management tools for Magickit MCP server.

Provides tools for maintaining context across Claude sessions by combining
Prismind (session/knowledge management) with Cognilens (compression/summarization).
"""

from __future__ import annotations

from typing import Any

from fastmcp import FastMCP
from fastmcp.exceptions import ToolError

from magickit.adapters.cognilens import CognilensAdapter
from magickit.adapters.prismind import (
    THREAD_STATE_FOUND,
    THREAD_STATE_NONE,
    THREAD_STATE_UNREAD,
    PrismindAdapter,
    check_partition,
    downstream_failure,
    validate_thread_partition,
)
from magickit.config import Settings
from magickit.core.identity_normalize import normalize_identity_key
from magickit.utils.logging import get_logger
from magickit.utils.user import get_current_user

logger = get_logger(__name__)

# Module-level settings reference
_settings: Settings | None = None

# Detail level to token budget mapping
DETAIL_LEVEL_TOKENS = {
    "minimal": 500,
    "standard": 2000,
    "full": 4000,
}

# Caller-supplied session-state fields on ``checkpoint``.  Since D2a
# (msg-1063 §3) ``blockers`` / ``next_action`` are required and always
# forwarded; the other three remain optional and gated.
# Listed explicitly so the receipt can report each one as forwarded
# (``fields_written`` / ``fields_cleared``) or dropped (``fields_skipped``);
# the caller then no longer has to do a read-back to detect a silent drop.
# ``summary`` is not listed because it is always attempted; ``project`` /
# ``user`` / ``author`` are not listed because they route the write, not
# session state itself.  See chatroom T-checkpoint-silent-partial-write
# msg-262 §5 / msg-264 §5 for the specification.
_CHECKPOINT_SESSION_FIELDS: tuple[str, ...] = (
    "blockers",
    "current_phase",
    "current_task",
    "next_action",
    "embodiment",
)


def _reject_bad_thread(tool: str, author: str, thread: str, *, write: bool = True) -> None:
    """Refuse a malformed ``(author, thread)`` before any I/O (msg-1871 §B1).

    Same ``<tool> rejected: ... Nothing was written.`` marker as
    :func:`_validate_blockers`.  Pinned by
    ``tests/unit/test_session_thread_partition.py::TestB1ThreadValidation``.
    """
    reason = validate_thread_partition(author, thread)
    if reason is not None:
        tail = "Nothing was written." if write else "Nothing was read."
        raise ToolError(f"{tool} rejected: {reason}. {tail}")


def _judge_save(
    result: Any,
    *,
    persisted: bool | None,
    thread: str,
    user: str,
    author: str,
    user_explicit: bool,
) -> tuple[bool | None, dict[str, Any], str | None]:
    """Judge a save-type Prismind answer (msg-1871 §B4, msg-2449 B-Δ2/B-Δ3).

    Returns ``(persisted, extra, failure)``.  ``persisted`` is the input value
    narrowed to "persisted *to the requested partition*"; ``extra`` holds the
    fields to add to the tool response; ``failure`` is the reason to report,
    or ``None``.

    * A Prismind ``success: False`` answer is a refusal on every call, with or
      without ``thread``: ``persisted=False`` and ``error`` / ``error_kind`` /
      ``candidates`` / ``collisions`` are passed through unchanged.
    * Without ``thread`` nothing else changes.
    * With ``thread`` the ``partition`` echo is required and must match
      (:func:`check_partition`).  A missing echo gives ``persisted=None``
      ("no answer about the partition").  A mismatching echo gives
      ``persisted=False`` and ``actual_partition``: the write may have
      happened, in the partition shown, and that is not hidden.  This holds
      also when ``saved_to`` was absent (input ``persisted=None``); a
      matching echo then leaves ``persisted=None``.
      ``thread_state`` plays no part here.

    Pinned by ``tests/unit/test_session_thread_partition.py`` (M6, M7, M8,
    M9, M14, M15, M16, M17).
    """
    extra: dict[str, Any] = {}
    refusal = downstream_failure(result)
    if refusal is not None:
        extra.update(refusal)
        return False, extra, f"Prismind refused the write ({refusal.get('error', '')})"
    if not thread:
        return persisted, extra, None
    # The echo is judged even when ``saved_to`` was absent (``persisted is
    # None``): a mismatching echo is evidence that Prismind addressed another
    # partition, and it must surface as ``actual_partition`` whether or not
    # persistence was confirmed (PR #173 gate round 1).  A matching echo keeps
    # ``persisted`` as it was, ``None`` included.
    echo = result.get("partition") if isinstance(result, dict) else None
    error = check_partition(
        echo, user=user, author=author, thread=thread, user_explicit=user_explicit
    )
    if error is None:
        extra["partition"] = echo
        return persisted, extra, None
    if isinstance(echo, dict):
        extra["actual_partition"] = echo
        if persisted:
            error = f"{error}; the write went to actual_partition"
        return False, extra, error
    return None, extra, error


async def _begin_task_impl(
    project: str,
    task_description: str = "",
    max_tokens: int = 2000,
    user: str = "",
    author: str = "",
    embodiment: str = "",
    thread: str = "",
) -> dict[str, Any]:
    """Internal implementation for begin_task logic.

    This function contains the actual implementation that both begin_task
    and resume tools delegate to.

    Args:
        project: Project identifier
        task_description: Description of current task
        max_tokens: Maximum tokens for context
        user: User identifier for multi-user support
        author: Context author/role partition (empty for default context)
        thread: Thread partition under ``author`` (empty = author-level).
    """
    if _settings is None:
        raise RuntimeError("Settings not initialized")

    _reject_bad_thread("resume", author, thread, write=False)

    # msg-1871 §B3: whether the caller named the user is fixed *before* the
    # fill-in below, so an auto-filled user is never compared with the echo.
    user_explicit = bool(user)
    # Auto-detect user if not specified
    effective_user = user or get_current_user()

    prismind = PrismindAdapter(
        sse_url=_settings.prismind_url,
        timeout=_settings.prismind_timeout,
    )

    logger.info(
        "Starting task session",
        project=project,
        task_description=task_description[:50] if task_description else "",
        user=effective_user,
    )

    # Step 1: Start session in Prismind
    try:
        session_result = await prismind.start_session(
            project=project, user=effective_user, author=author,
            embodiment=embodiment if embodiment else None,
            thread=thread,
        )
        session_data = _parse_result(session_result)
    except Exception as e:
        logger.error("Failed to start session", project=project, error=str(e))
        raise RuntimeError(f"Failed to start session for project {project}: {e}")

    # msg-1871 §B4 / msg-2449 B-Δ2/B-Δ3: a refusal, an unread thread, an
    # unknown thread_state or a partition that does not match returns no
    # state at all.  Pinned by tests/unit/test_session_thread_partition.py
    # (M6, M7, M9, M13, M15).
    failure = _judge_resume(
        session_data,
        thread=thread,
        user=effective_user,
        author=author,
        user_explicit=user_explicit,
    )
    if failure is not None:
        failure.update({"project": project, "user": effective_user, "author": author})
        if thread:
            failure["thread"] = thread
        logger.warning("Session not restored", project=project, reason=failure["message"])
        return failure

    # Step 2: Search for relevant knowledge
    query = task_description or f"project {project} context decisions blockers"
    try:
        knowledge_results = await prismind.search_knowledge(
            query=query,
            project=project,
            limit=10,
            user=effective_user,
        )
        knowledge_list = _parse_list_result(knowledge_results)
    except Exception as e:
        logger.warning("Failed to search knowledge", error=str(e))
        knowledge_list = []

    # Step 3: Build context string
    context_parts = []

    # Add session state
    if isinstance(session_data, dict):
        if session_data.get("current_phase"):
            context_parts.append(f"Current Phase: {session_data.get('current_phase')}")
        if session_data.get("current_task"):
            context_parts.append(f"Current Task: {session_data.get('current_task')}")
        if session_data.get("last_completed"):
            context_parts.append(f"Last Completed: {session_data.get('last_completed')}")
        if session_data.get("blockers"):
            blockers = session_data.get("blockers", [])
            if blockers:
                context_parts.append(f"Blockers: {', '.join(blockers)}")
        if session_data.get("last_summary"):
            context_parts.append(f"Last Summary: {session_data.get('last_summary')}")
        if session_data.get("next_action"):
            context_parts.append(f"Next Action: {session_data.get('next_action')}")
        if session_data.get("notes"):
            context_parts.append(f"Notes: {session_data.get('notes')}")

    # Add knowledge entries
    if knowledge_list:
        context_parts.append("\n--- Relevant Knowledge ---")
        for entry in knowledge_list:
            if isinstance(entry, dict):
                content = entry.get("content", "")
                category = entry.get("category", "")
                if content:
                    prefix = f"[{category}] " if category else ""
                    context_parts.append(f"{prefix}{content}")

    combined_context = "\n\n".join(context_parts)
    estimated_tokens = len(combined_context) // 4

    # Step 4: Compress if needed
    if estimated_tokens > max_tokens and combined_context:
        cognilens = CognilensAdapter(
            sse_url=_settings.cognilens_url,
            timeout=_settings.cognilens_timeout,
        )

        logger.info(
            "Compressing context",
            original_tokens=estimated_tokens,
            target_tokens=max_tokens,
        )

        try:
            combined_context = await cognilens.optimize_context(
                context=combined_context,
                task_description=f"Restore context for: {task_description or project}",
                target_tokens=max_tokens,
            )
        except Exception as e:
            logger.warning("Context compression failed", error=str(e))
            # Truncate as fallback
            max_chars = max_tokens * 4
            combined_context = combined_context[:max_chars] + "..."

    # Build response
    response: dict[str, Any] = {
        "project": project,
        "user": effective_user,
        "author": session_data.get("author", author) if isinstance(session_data, dict) else author,
        "session_id": session_data.get("session_id", "") if isinstance(session_data, dict) else "",
        "current_phase": session_data.get("current_phase", "") if isinstance(session_data, dict) else "",
        "current_task": session_data.get("current_task", "") if isinstance(session_data, dict) else "",
        "last_completed": session_data.get("last_completed", "") if isinstance(session_data, dict) else "",
        "blockers": session_data.get("blockers", []) if isinstance(session_data, dict) else [],
        "last_summary": session_data.get("last_summary", "") if isinstance(session_data, dict) else "",
        "next_action": session_data.get("next_action", "") if isinstance(session_data, dict) else "",
        "context": combined_context,
        "recommended_docs": session_data.get("recommended_docs", []) if isinstance(session_data, dict) else [],
        "knowledge_count": len(knowledge_list),
        "notes": session_data.get("notes", "") if isinstance(session_data, dict) else "",
    }
    if thread:
        response["success"] = True
        response["thread"] = thread
        response["thread_state"] = session_data["thread_state"]
        response["state_read"] = True
        response["partition"] = session_data["partition"]
    else:
        # D-T4 (msg-1871 §B5): the author-level call is unchanged apart
        # from saying which scope it read.
        response["partition_scope"] = "author"

    logger.info(
        "Task session started",
        project=project,
        knowledge_count=len(knowledge_list),
    )

    return response


def _judge_resume(
    session_data: Any,
    *,
    thread: str,
    user: str,
    author: str,
    user_explicit: bool,
) -> dict[str, Any] | None:
    """Judge a start_session answer; ``None`` = go on, else the failure body.

    * A Prismind ``success: False`` answer fails every call, with the
      diagnostic fields unchanged (B-Δ2).  The missing ``thread_state`` is not
      the reason given for it (B-Δ3).
    * Without ``thread`` nothing else is judged.
    * ``thread_state == "unread"``: the store was not read; ``reason`` is
      passed as the message.
    * ``thread_state`` missing or unknown: failure, whether or not an echo
      is present.
    * ``found`` / ``none``: the ``partition`` echo must match
      (:func:`check_partition`); on mismatch only ``actual_partition`` and
      ``message`` are returned.
    """
    refusal = downstream_failure(session_data)
    if refusal is not None:
        body: dict[str, Any] = {
            "success": False,
            "state_read": False,
            "message": f"Session not restored: Prismind refused ({refusal.get('error', '')})",
        }
        body.update(refusal)
        return body
    if not thread:
        return None
    data = session_data if isinstance(session_data, dict) else {}
    state = data.get("thread_state")
    if state == THREAD_STATE_UNREAD:
        body = {
            "success": False,
            "state_read": False,
            "thread_state": state,
            "message": str(data.get("reason", "")),
        }
        if "resolved" in data:
            body["resolved"] = data["resolved"]
        return body
    if state not in (THREAD_STATE_FOUND, THREAD_STATE_NONE):
        return {
            "success": False,
            "state_read": False,
            "message": (
                "Session not restored: Prismind answered a thread call without a "
                f"known thread_state ({state!r})"
            ),
        }
    echo = data.get("partition")
    error = check_partition(
        echo, user=user, author=author, thread=thread, user_explicit=user_explicit
    )
    if error is None:
        return None
    body = {
        "success": False,
        "state_read": False,
        "thread_state": state,
        "message": f"Session not restored: {error}",
    }
    if isinstance(echo, dict):
        body["actual_partition"] = echo
    return body


def _validate_blockers(blockers: list[str], *, tool: str) -> None:
    """Reject a ``blockers`` list that carries an empty / whitespace element.

    Shared by ``checkpoint`` (D2a-2) and ``handoff`` (D3d-2, chatroom
    T-checkpoint-silent-partial-write msg-1188 §2 / msg-1190 §3), so the
    two tools cannot drift apart on what a broken ``blockers`` is.  ``[]``
    is "no blockers" and passes.

    The message starts ``<tool> rejected:`` and ends ``Nothing was
    written.``: that pair is the marker the CLAUDE.md ``-REACT``
    clarification (msg-1190 §2 (b)) tells agents they may fix-and-resend
    on.  The rejection therefore MUST happen before any I/O; tests pin both
    the marker and the "nothing was called" half.
    """
    bad = [
        i for i, b in enumerate(blockers) if not isinstance(b, str) or not b.strip()
    ]
    if bad:
        raise ToolError(
            f"{tool} rejected: blockers contains empty or whitespace-only "
            f"element(s) at index {bad}. Send [] for no blockers. "
            "Nothing was written."
        )


def _validate_checkpoint_required_fields(
    next_action: str | None, blockers: list[str]
) -> None:
    """Reject the broken-value forms of checkpoint's two required fields.

    D2a-2 (chatroom T-checkpoint-silent-partial-write msg-1063 §3 /
    msg-1065 §1).  Raising :class:`ToolError` makes the MCP response an
    ``isError`` result, so the caller cannot mistake a rejected call for a
    saved one (msg-059 requirement 1: return success only when every field
    was written, otherwise fail loudly).

    * ``next_action``: ``None`` is the clear request and passes.  A string
      that is empty or whitespace only is rejected -- that is one way a
      field that fell off a malformed call reaches the server (probe
      arm-empty, msg-1055), and accepting it kept the old value silently.
    * ``blockers``: ``[]`` is "no blockers" and passes.  An element that is
      not a string, or is empty / whitespace only, is rejected: ``[""]``
      used to overwrite the stored blockers with garbage while returning
      success (msg-1055 extra variant, msg-1063 §1).

    Every message carries the ``checkpoint rejected: ... Nothing was
    written.`` marker (msg-1190 §2 (b)); see :func:`_validate_blockers`.
    """
    if next_action is not None and not next_action.strip():
        raise ToolError(
            "checkpoint rejected: next_action is empty or whitespace only. "
            "Send the next action, or null to clear it. Nothing was written."
        )
    _validate_blockers(blockers, tool="checkpoint")


def register_tools(mcp: FastMCP, settings: Settings) -> None:
    """Register session management tools with the MCP server.

    Args:
        mcp: FastMCP server instance.
        settings: Application settings.
    """
    global _settings
    _settings = settings

    @mcp.tool()
    async def begin_task(
        project: str,
        task_description: str = "",
        max_tokens: int = 2000,
        user: str = "",
        author: str = "",
        embodiment: str = "",
        thread: str = "",
    ) -> dict[str, Any]:
        """Start a task session and restore relevant context from previous sessions.

        USE THIS WHEN: Beginning work on a project to restore prior context,
        decisions, and knowledge. This tool:
        - Starts a new session in Prismind for the project
        - Retrieves relevant knowledge and prior session state
        - Compresses context to fit within token budget

        DO NOT USE WHEN:
        - Continuing within the same session → state is already loaded
        - Just searching for knowledge → use research_and_summarize

        Args:
            project: Project identifier (e.g., "trapxtrap").
            task_description: Optional description of the current task for context retrieval.
            max_tokens: Maximum tokens for the restored context.
            user: User identifier for multi-user support (empty for default user).
            author: Context author/role partition to restore. Use this when
                multiple roles (e.g. "claude.ai", "claude-code") keep separate
                contexts for the same project. Empty restores the default
                context. Call list_context_authors first to see which authors
                already have saved context and avoid naming-variation duplicates.
            thread: Thread partition under ``author``.  Empty (the default)
                keeps today's author-level behaviour.  Non-empty requires
                ``author``, must not be whitespace only or contain ``:``, and
                is refused unless Prismind declares ``thread`` on its session
                tools.

        Returns:
            Dict containing:
            - project: Project identifier
            - author: Context author/role this context belongs to
            - session_id: New session ID
            - current_phase: Current project phase
            - current_task: Current active task
            - last_completed: Last completed task
            - blockers: List of known blockers
            - last_summary: Summary from the last session
            - next_action: Recommended next action from handoff
            - context: Compressed relevant context
            - recommended_docs: Related documents to review
            - knowledge_count: Number of relevant knowledge entries found
            - notes: Session notes from prior work
            - user: User identifier
            - partition_scope: ``"author"`` on a call without ``thread``.
            - With ``thread``: ``success``, ``thread``, ``thread_state``
              (``found`` / ``none``), ``state_read`` and ``partition`` (the
              partition Prismind read).  A failed thread call returns
              ``success: False`` with ``message`` and no state.
        """
        return await _begin_task_impl(
            project, task_description, max_tokens, user, author, embodiment,
            thread,
        )

    @mcp.tool()
    async def checkpoint(
        summary: str,
        next_action: str | None,
        blockers: list[str],
        project: str = "",
        decisions: list[str] | None = None,
        current_phase: str = "",
        current_task: str = "",
        auto_extract: bool = True,
        user: str = "",
        author: str = "",
        embodiment: str = "",
        thread: str = "",
    ) -> dict[str, Any]:
        """Save intermediate progress during a session.

        USE THIS WHEN: You want to save progress mid-session, record important
        decisions, or note blockers. This tool:
        - Saves session state to Prismind
        - Optionally extracts and saves key decisions as knowledge
        - Uses Cognilens to extract essence if summary is long

        DO NOT USE WHEN:
        - Ending a session → use handoff instead
        - Just searching/reading → no state to save

        Args:
            summary: Summary of work done since last checkpoint.
            project: Project identifier for saving decisions.
            next_action: REQUIRED, no default.  What to do next (saved for
                session continuity).  Send ``null`` to clear it; the clear is
                reported in ``fields_cleared``.  ``""`` or whitespace only is
                rejected as an error.  Omitting the argument is rejected as
                an error too: a missing field cannot be told apart from a
                field that fell off a malformed tool call, so the server does
                not guess (chatroom T-checkpoint-silent-partial-write
                msg-1063 §3 D2a-1 / msg-1065 §1).
            blockers: REQUIRED, no default.  List of current blockers.  ``[]``
                means "no blockers" and is written (reported in
                ``fields_cleared``).  An element that is ``""`` or whitespace
                only is rejected as an error.
            decisions: List of decisions made (will be saved as knowledge).
            current_phase: Update the current phase (e.g., "Phase 2").
                Optional: absent or ``""`` keeps the stored value (reported in
                ``fields_skipped``).  That is the contract, not a gap
                (msg-1063 §3 D2a-3).
            current_task: Update the current task (e.g., "T01: Implement feature").
                Optional, with the same "absent keeps the stored value"
                contract as ``current_phase``.
            auto_extract: If True, use Cognilens to extract essence from long summaries.
            user: User identifier for multi-user support (empty for default user).
            author: Context author/role partition to save under. Use the same
                author you intend to resume() with. Empty saves to the default
                context. Call list_context_authors to reuse an existing author
                name instead of introducing a naming-variation duplicate.
            embodiment: ADR-2026-05-29-12 self-declared runtime form
                (web_ai_chat / terminal_coding_agent / duet_app / unknown).
                Forwarded to Prismind SessionState as meta; Prismind
                (``EMBODIMENT_VALUES``) validates the value, Magickit does
                not. Empty skips the declaration.
            thread: Thread partition under ``author``.  Empty (the default)
                keeps today's author-level behaviour.  Non-empty requires
                ``author``, must not be whitespace only or contain ``:``, and
                is refused unless Prismind declares ``thread`` on its session
                tools.

        Returns:
            Dict containing:
            - success: Whether the checkpoint was saved.  ``True`` only when
              the downstream session store confirmed persistence (see
              ``persisted``).  Knowledge/decision failures do not flip this
              flag on their own; they surface via ``message``.
            - saved_to: List of storage locations that actually persisted.
              ``"session"`` appears only when ``persisted`` is ``True``;
              ``"knowledge"`` appears when at least one decision was saved.
            - knowledge_added: Number of knowledge entries created.
            - message: Status message; distinguishes an empty-answer from
              a no-answer response, and -- on every branch, the failure
              branches included -- reports any decisions this call did not
              save (msg-323 §2, R5).
            - fields_written: The session fields this call forwarded to
              Prismind with a value (chatroom
              T-checkpoint-silent-partial-write msg-262 §2 / msg-264 §5).
            - fields_cleared: The session fields this call forwarded as an
              explicit clear: ``next_action`` sent as ``null``, ``blockers``
              sent as ``[]`` (msg-1065 §1).  A clear is never silent.
            - fields_skipped: The session fields that were *not* forwarded,
              so the store kept their old value.  Only the optional fields
              (``current_phase`` / ``current_task`` / ``embodiment``) can
              land here: ``next_action`` and ``blockers`` are required and
              are always either written or cleared.  For the optional
              fields, "passed ``""``" and "not passed" collapse at the call
              boundary (msg-323 §3); both mean "keep", which is their
              documented contract (msg-1063 §3 D2a-3).
            - persisted: ``True`` if the downstream response reported a
              non-empty ``saved_to``, ``False`` if it reported an empty
              ``saved_to``, ``None`` if the response did not include the
              key (or was not shaped as expected).  ``None`` means "no
              answer from the store", not "the store answered no".  With
              ``thread`` it means persisted *to the requested partition*.
            - partition: With ``thread``, the partition Prismind wrote to
              (its ``user`` is the one Prismind resolved).
            - actual_partition: With ``thread``, the partition Prismind
              reported when it differs from the one requested.
            - error / error_kind / candidates / collisions: Prismind's own
              refusal fields, unchanged, when it answered ``success: false``.
        """
        if _settings is None:
            raise RuntimeError("Settings not initialized")

        # D2a-2 (chatroom T-checkpoint-silent-partial-write msg-1063 §3 /
        # msg-1065 §1): reject broken values loudly, before anything is
        # written.  The framework already rejects an *absent* next_action /
        # blockers (D2a-1: both are required with no default); this catches
        # the other server-side forms of a malformed call.
        _validate_checkpoint_required_fields(next_action, blockers)
        _reject_bad_thread("checkpoint", author, thread)

        # msg-1871 §B3: fixed before the fill-in below.
        user_explicit = bool(user)
        # Auto-detect user if not specified
        effective_user = user or get_current_user()

        prismind = PrismindAdapter(
            sse_url=_settings.prismind_url,
            timeout=_settings.prismind_timeout,
        )

        saved_to = []
        knowledge_added = 0
        # R5(b) (msg-323 §2): decision-write failures are accumulated in
        # their own list, kept apart from the session-write failure (which
        # travels in ``save_error`` below).  One shared list would feed the
        # session failure into the decision postfix, where it would print a
        # second time and could push the decision failures out of the
        # truncation window.
        decision_errors: list[str] = []

        logger.info(
            "Creating checkpoint",
            summary_length=len(summary),
            decisions_count=len(decisions) if decisions else 0,
            user=effective_user,
            embodiment=embodiment or None,
        )

        # Step 1: Extract essence if summary is long
        processed_summary = summary
        if auto_extract and len(summary) > 500:
            cognilens = CognilensAdapter(
                sse_url=_settings.cognilens_url,
                timeout=_settings.cognilens_timeout,
            )

            try:
                essence_result = await cognilens.extract_essence(
                    document=summary,
                    focus_areas=["key accomplishments", "decisions", "blockers"],
                )
                if isinstance(essence_result, dict):
                    # Use extracted essence for the summary
                    key_points = essence_result.get("key_concepts", [])
                    if key_points:
                        processed_summary = "; ".join(key_points)
                logger.info("Extracted essence from summary")
            except Exception as e:
                logger.warning("Essence extraction failed", error=str(e))
                # Continue with original summary

        # Step 2: Save session state
        #
        # D1 receipt (chatroom T-checkpoint-silent-partial-write msg-262 §5 /
        # msg-264 §5): every session field is reported as written, cleared
        # or skipped, and ``persisted`` is never claimed without the
        # downstream store saying so.
        #
        # D2a (msg-1063 §3 / msg-1065 §1): next_action and blockers are no
        # longer behind the truthiness gate.  They are required, validated
        # above, and always forwarded: a value is a write, ``null`` / ``[]``
        # is an explicit clear.  This does not turn the old silent no-op
        # into a silent destructive overwrite (msg-262 §1.1): a clear only
        # happens on an explicit null / [] from the caller, an absent field
        # is a framework error, and the clear is reported in
        # ``fields_cleared``.  The three optional fields keep the gate:
        # "absent keeps the stored value" is their contract (D2a-3).
        persisted: bool | None = None
        save_error: str | None = None
        save_args: dict[str, Any] = {
            "summary": processed_summary,
            "blockers": blockers,
        }
        # msg-1105 §2: a caller ``null`` reaches the adapter as the explicit
        # keyword-only clear flag, never as a ``None`` value, so an omitted
        # argument and a clear cannot be confused below this line.  The
        # adapter sends the clear to Prismind as ``""`` (msg-1103 §3).
        if next_action is None:
            save_args["next_action"] = ""
            save_args["clear_next_action"] = True
        else:
            save_args["next_action"] = next_action
        if current_phase:
            save_args["current_phase"] = current_phase
        if current_task:
            save_args["current_task"] = current_task
        if project:
            save_args["project"] = project
        save_args["user"] = effective_user
        if author:
            save_args["author"] = author
        if embodiment:
            save_args["embodiment"] = embodiment
        if thread:
            save_args["thread"] = thread

        fields_cleared = [
            f
            for f in _CHECKPOINT_SESSION_FIELDS
            if (f == "next_action" and save_args.get("clear_next_action"))
            or (f == "blockers" and save_args.get("blockers") == [])
        ]
        fields_written = [
            f
            for f in _CHECKPOINT_SESSION_FIELDS
            if f in save_args and f not in fields_cleared
        ]
        fields_skipped = [f for f in _CHECKPOINT_SESSION_FIELDS if f not in save_args]

        try:
            save_result = await prismind.save_session(**save_args)
        except Exception as e:
            logger.error("Failed to save session", error=str(e))
            # The session failure travels in ``save_error`` alone; the
            # message branch below is its single point of report, so
            # accumulating it a second time would only duplicate it.
            save_error = str(e)
            save_result = None

        # R1/R2 (msg-264 §5): transcribe the downstream ``saved_to`` rather
        # than synthesising one from "no exception was raised".  R2 gives us
        # three states; keep all three so the message can tell the caller
        # whether the store answered "empty" or did not answer at all.
        if save_error is not None:
            persisted = None
        elif isinstance(save_result, dict):
            downstream_saved_to = save_result.get("saved_to")
            if isinstance(downstream_saved_to, list):
                # R6 (msg-323 §4 / msg-264 §2.3 L1 / msg-268): do NOT tighten
                # this to ``"session" in downstream_saved_to``.  The element
                # names inside ``saved_to`` are the downstream store's own
                # internal vocabulary, not our contract; narrowing by name
                # makes this check go quietly false the day that store
                # renames a target.  Non-empty means "something was
                # persisted", and that is the whole of what we may read
                # from it.
                persisted = len(downstream_saved_to) > 0
            else:
                persisted = None
        else:
            persisted = None

        judge_failure: str | None = None
        judge_extra: dict[str, Any] = {}
        if save_error is None:
            persisted, judge_extra, judge_failure = _judge_save(
                save_result,
                persisted=persisted,
                thread=thread,
                user=effective_user,
                author=author,
                user_explicit=user_explicit,
            )

        if persisted is True:
            saved_to.append("session")
            logger.info("Session state saved")
        elif persisted is False:
            # Downstream answered, and it said "nothing was persisted".
            logger.warning("Session save returned an empty saved_to")
        elif save_error is None:
            # Downstream did not answer the persistence question at all.
            logger.warning("Session save response did not include saved_to")

        # Step 3: Save decisions as knowledge
        if decisions:
            if not project:
                # R5b (msg-323 §2): with no project the decisions are dropped
                # right here and never reach ``add_knowledge``.  Until this
                # line the drop was visible only in the server log -- the
                # caller saw success=True, knowledge_added=0 and "Checkpoint
                # saved successfully", which is this thread's defect wearing
                # a different hat.  Count them as unsaved so the message
                # below is obliged to say so.
                logger.warning("No project specified, decisions will not be saved")
                decision_errors.append(
                    f"{len(decisions)} decision(s) not saved: no project specified"
                )
            else:
                decision_tags = ["checkpoint", "decision"]
                if author:
                    decision_tags.append(f"author:{author}")
                for decision in decisions:
                    try:
                        await prismind.add_knowledge(
                            content=decision,
                            category="decision",
                            project=project,
                            tags=decision_tags,
                            user=effective_user,
                        )
                        knowledge_added += 1
                    except Exception as e:
                        logger.warning("Failed to save decision", decision=decision[:50], error=str(e))
                        decision_errors.append(
                            f"Decision save failed: {decision[:30]}..."
                        )

                if knowledge_added > 0:
                    saved_to.append("knowledge")
                    logger.info("Decisions saved as knowledge", count=knowledge_added)

        # R3 (msg-264 §5): ``success`` is fail-closed on persistence.  The
        # necessary condition for ``success=True`` is that the downstream
        # session store confirmed the write (``persisted is True``); an
        # empty answer or no answer is treated as "not saved".  Knowledge
        # failures continue to surface only via ``message`` — this
        # obligation is about session state, not about decision writes.
        success = persisted is True

        # R4 (msg-264 §5): the persisted-negative and persisted-null cases
        # must be spelled apart in the message.  A downstream store that
        # answered "I saved nothing" is different from a downstream store
        # that never told us either way, and conflating them re-opens the
        # very "answered without saying anything" defect this change closes.
        if save_error is not None:
            message = f"Checkpoint not saved: session write failed ({save_error})"
        elif judge_failure is not None:
            message = f"Checkpoint not saved: {judge_failure}"
        elif persisted is True:
            message = "Checkpoint saved successfully"
        elif persisted is False:
            message = (
                "Checkpoint not saved: downstream session store answered "
                "with an empty saved_to (nothing was persisted)."
            )
        else:
            message = (
                "Checkpoint not saved: downstream session store did not "
                "confirm persistence (saved_to missing from response)."
            )

        # R5 (msg-323 §2): the fate of the decisions the caller handed us is
        # reported here, once, for every branch above.  The rule the message
        # has to satisfy is not "join the error list" but: if any decision
        # the caller passed was not saved, say so.  Doing the append in a
        # single place is the substance of the fix -- a copy of it inside
        # each branch is how the hole the PR gate found was opened, and it
        # would re-open the next time a branch is added.  ``success`` is not
        # touched here: INV-D1-SUCCESS (msg-267 §1) keeps it a statement
        # about session state alone.
        if decision_errors:
            message = (
                f"{message} [{len(decision_errors)} decision warning(s): "
                f"{'; '.join(decision_errors[:2])}]"
            )

        return {
            "success": success,
            "saved_to": saved_to,
            "knowledge_added": knowledge_added,
            "message": message,
            "fields_written": fields_written,
            "fields_cleared": fields_cleared,
            "fields_skipped": fields_skipped,
            "persisted": persisted,
            **judge_extra,
        }

    @mcp.tool()
    async def handoff(
        next_action: str,
        blockers: list[str],
        project: str = "",
        summary: str = "",
        notes: str = "",
        save_insights: bool = True,
        user: str = "",
        author: str = "",
        thread: str = "",
    ) -> dict[str, Any]:
        """End a session and prepare handoff for the next session.

        USE THIS WHEN: Ending a work session and want to preserve context
        for the next Claude session. This tool:
        - Summarizes notes if they're long
        - Ends the session in Prismind with handoff information
        - Optionally extracts and saves session insights as knowledge

        DO NOT USE WHEN:
        - Just taking a break within the same session → use checkpoint
        - Abandoning work without wanting to save → no tool needed

        Args:
            next_action: The recommended next step for the following session.
            project: Project identifier for saving insights and session state.
            summary: Summary of work done in this session.
            notes: Additional notes or context to pass to the next session.
            blockers: REQUIRED, no default.  List of blockers that need
                resolution.  ``[]`` means "no blockers" and clears the stored
                ones.  An element that is ``""`` or whitespace only is
                rejected as an error before anything is written.  Omitting
                the argument is an error too, so stale blockers are never
                kept by accident.
            save_insights: If True, extract and save session insights as knowledge.
            user: User identifier for multi-user support (empty for default user).
            author: Context author/role partition to hand off. The next session
                restores it via resume(author=...). Empty uses the default
                context.
            thread: Thread partition under ``author``.  Empty (the default)
                keeps today's author-level behaviour.  Non-empty requires
                ``author``, must not be whitespace only or contain ``:``, and
                is refused unless Prismind declares ``thread`` on its session
                tools.

        Returns:
            Dict containing:
            - success: ``True`` only when the downstream session store
              confirmed persistence (``persisted is True``).  Insight
              failures do not flip it.
            - session_duration: Duration of the session (if available)
            - summary: Final session summary
            - saved_to: Storage locations that actually persisted.
              ``"session"`` appears only when ``persisted`` is ``True``.
            - insights_saved: Number of insight entries created
            - message: Status message; spells apart "store answered empty"
              from "store did not answer".
            - persisted: ``True`` if the downstream response reported a
              non-empty ``saved_to``, ``False`` if it reported an empty one,
              ``None`` if it did not report one (or ``end_session`` raised).
              With ``thread`` it means persisted to the requested partition.
            - partition / actual_partition / error / error_kind /
              candidates / collisions: as on ``checkpoint``.
        """
        if _settings is None:
            raise RuntimeError("Settings not initialized")

        # D3d-2 (chatroom T-checkpoint-silent-partial-write msg-1188 §2 /
        # msg-1190 §3): ``blockers`` is required because an optional one
        # silently kept the old value when left out -- the msg-059 symptom.
        # Reject a broken list loudly, before any I/O.  An absent blockers
        # is already a schema error (the parameter has no default).
        # D3d-1 (msg-1188 §2): ``success`` follows ``persisted`` only; the
        # tracker notes live here, not in the docstring, because FastMCP
        # ships the docstring to the calling agent (PR #104 gate advisory).
        _validate_blockers(blockers, tool="handoff")
        _reject_bad_thread("handoff", author, thread)

        # msg-1871 §B3: fixed before the fill-in below.
        user_explicit = bool(user)
        # Auto-detect user if not specified
        effective_user = user or get_current_user()

        prismind = PrismindAdapter(
            sse_url=_settings.prismind_url,
            timeout=_settings.prismind_timeout,
        )

        saved_to = []
        insights_saved = 0
        processed_notes = notes

        logger.info(
            "Performing handoff",
            next_action=next_action[:50],
            notes_length=len(notes),
            user=effective_user,
        )

        # Step 1: Summarize notes if long
        if len(notes) > 500:
            cognilens = CognilensAdapter(
                sse_url=_settings.cognilens_url,
                timeout=_settings.cognilens_timeout,
            )

            try:
                processed_notes = await cognilens.summarize(
                    text=notes,
                    style="concise",
                    max_tokens=200,
                )
                logger.info("Notes summarized", original_length=len(notes))
            except Exception as e:
                logger.warning("Notes summarization failed", error=str(e))
                # Truncate as fallback
                processed_notes = notes[:500] + "..."

        # Step 2: End session in Prismind
        try:
            end_args: dict[str, Any] = {
                "next_action": next_action,
                "notes": processed_notes,
            }
            if summary:
                end_args["summary"] = summary
            # D3d-2: always forwarded, ``[]`` included -- ``[]`` is the
            # explicit "no blockers" clear and must reach the store.
            end_args["blockers"] = blockers
            if project:
                end_args["project"] = project
            end_args["user"] = effective_user
            if author:
                end_args["author"] = author
            if thread:
                end_args["thread"] = thread

            session_result = await prismind.end_session(**end_args)
            session_data = _parse_result(session_result)
        except Exception as e:
            logger.error("Failed to end session", error=str(e))
            return {
                "success": False,
                "session_duration": "",
                "summary": "",
                "saved_to": saved_to,
                "insights_saved": 0,
                "message": f"Failed to end session: {e}",
                "persisted": None,
            }

        # D3d-1 (msg-1188 §2): the checkpoint D1 receipt (msg-264 §5 R1-R3)
        # on handoff.  Transcribe the downstream ``saved_to`` instead of
        # synthesising "session" from "no exception was raised": Prismind's
        # end_session answers success even when its Memory save failed, and
        # then reports ``saved_to=[]`` (msg-1188 §1).  As in checkpoint
        # (R6), only non-emptiness is read, never the element names.
        downstream_saved_to = session_data.get("saved_to")
        persisted: bool | None
        if isinstance(downstream_saved_to, list):
            persisted = len(downstream_saved_to) > 0
        else:
            persisted = None

        persisted, judge_extra, judge_failure = _judge_save(
            session_data,
            persisted=persisted,
            thread=thread,
            user=effective_user,
            author=author,
            user_explicit=user_explicit,
        )

        if persisted is True:
            saved_to.append("session")
            logger.info("Session ended", project=project)
        elif persisted is False:
            logger.warning("end_session returned an empty saved_to", project=project)
        else:
            logger.warning(
                "end_session response did not include saved_to", project=project
            )

        # Step 3: Extract and save insights if requested
        if save_insights and notes:
            if not project:
                logger.warning("No project specified, insights will not be saved")
            else:
                cognilens = CognilensAdapter(
                    sse_url=_settings.cognilens_url,
                    timeout=_settings.cognilens_timeout,
                )

                try:
                    essence_result = await cognilens.extract_essence(
                        document=notes,
                        focus_areas=["learnings", "patterns", "recommendations"],
                    )

                    if isinstance(essence_result, dict):
                        # Save key concepts as session insights
                        key_concepts = essence_result.get("key_concepts", [])
                        insight_tags = ["handoff", "insight"]
                        if author:
                            insight_tags.append(f"author:{author}")
                        for concept in key_concepts[:5]:  # Limit to 5 insights
                            try:
                                await prismind.add_knowledge(
                                    content=concept,
                                    category="session_insight",
                                    project=project,
                                    tags=insight_tags,
                                    user=effective_user,
                                )
                                insights_saved += 1
                            except Exception as e:
                                logger.warning("Failed to save insight", error=str(e))

                    if insights_saved > 0:
                        saved_to.append("knowledge")
                        logger.info("Session insights saved", count=insights_saved)

                except Exception as e:
                    logger.warning("Insight extraction failed", error=str(e))

        # Build response
        session_duration = ""
        summary = ""
        if isinstance(session_data, dict):
            session_duration = session_data.get("duration", "")
            summary = session_data.get("summary", f"Next: {next_action}")

        # D3d-1 / R3: fail-closed on session persistence.  Insights write to
        # a separate store, so they neither set nor depend on ``success``.
        if judge_failure is not None:
            message = f"Handoff not saved: {judge_failure}"
        elif persisted is True:
            message = "Handoff completed successfully"
        elif persisted is False:
            message = (
                "Handoff not saved: downstream session store answered "
                "with an empty saved_to (nothing was persisted)."
            )
        else:
            message = (
                "Handoff not saved: downstream session store did not "
                "confirm persistence (saved_to missing from response)."
            )

        return {
            "success": persisted is True,
            "session_duration": session_duration,
            "summary": summary or f"Session ended. Next action: {next_action}",
            "saved_to": saved_to,
            "insights_saved": insights_saved,
            "message": message,
            "persisted": persisted,
            **judge_extra,
        }

    @mcp.tool()
    async def resume(
        project: str,
        detail_level: str = "standard",
        task_description: str = "",
        user: str = "",
        author: str = "",
        embodiment: str = "",
        thread: str = "",
    ) -> dict[str, Any]:
        """Resume work on a project with preset detail levels.

        This is a convenience wrapper around begin_task with preset token budgets:
        - minimal: 500 tokens (quick overview)
        - standard: 2000 tokens (balanced context)
        - full: 4000 tokens (comprehensive context)

        USE THIS WHEN: Quickly resuming work without specifying exact token limits.

        Args:
            project: Project identifier (e.g., "trapxtrap").
            detail_level: Amount of context to restore ("minimal", "standard", "full").
            task_description: Optional description of the task to focus context retrieval.
            user: User identifier for multi-user support (empty for default user).
            author: Context author/role partition to resume. Use the same author
                the context was checkpoint()/handoff()'d under. Empty resumes
                the default context. Call list_context_authors to see which
                authors have saved context for this project.
            embodiment: ADR-2026-05-29-12 self-declared runtime form
                (web_ai_chat / terminal_coding_agent / duet_app / unknown).
                Forwarded to Prismind SessionState; Prismind
                (``EMBODIMENT_VALUES``) validates the value, Magickit does
                not. Empty skips the declaration.
            thread: Thread partition under ``author``.  Empty (the default)
                keeps today's author-level behaviour.  Non-empty requires
                ``author``, must not be whitespace only or contain ``:``, and
                is refused unless Prismind declares ``thread`` on its session
                tools.

        Returns:
            Same structure as begin_task.
        """
        max_tokens = DETAIL_LEVEL_TOKENS.get(detail_level, DETAIL_LEVEL_TOKENS["standard"])

        logger.info(
            "Resuming project",
            project=project,
            detail_level=detail_level,
            max_tokens=max_tokens,
            user=user or "default",
            author=author or "default",
            embodiment=embodiment or None,
        )

        # Delegate to internal implementation
        return await _begin_task_impl(
            project=project,
            task_description=task_description,
            max_tokens=max_tokens,
            user=user,
            author=author,
            embodiment=embodiment,
            thread=thread,
        )

    @mcp.tool()
    async def update_progress(
        project: str = "",
        current_phase: str = "",
        current_task: str = "",
        completed_task: str = "",
        blockers: list[str] | None = None,
        user: str = "",
        author: str = "",
        thread: str = "",
    ) -> dict[str, Any]:
        """Update progress in the current session.

        USE THIS WHEN: You want to update the current phase/task without saving
        a full checkpoint. Use this for lightweight progress tracking.

        DO NOT USE WHEN:
        - You want to save a summary or notes → use checkpoint
        - You're ending the session → use handoff

        Args:
            project: Project identifier (uses current if empty).
            current_phase: New current phase (e.g., "Phase 2").
            current_task: New current task (e.g., "T01: Implement feature").
            completed_task: Task that was just completed.
            blockers: Updated list of blockers.
            user: User identifier for multi-user support (empty for default user).
            author: Context author/role partition to update (empty for the
                default context).
            thread: Thread partition under ``author``.  Empty (the default)
                keeps today's author-level behaviour.  Non-empty requires
                ``author``, must not be whitespace only or contain ``:``, and
                is refused unless Prismind declares ``thread`` on its session
                tools.

        Returns:
            Dict containing:
            - success: Whether the update was saved.  ``False`` whenever
              Prismind answered ``success: false`` (``Unknown tool``
              included), or, with ``thread``, when the partition echo is
              missing or does not match.
            - saved_to: List of storage locations used
            - message: Status message
            - partition / actual_partition / error / error_kind /
              candidates / collisions: as on ``checkpoint``.
        """
        if _settings is None:
            raise RuntimeError("Settings not initialized")

        _reject_bad_thread("update_progress", author, thread)

        # msg-1871 §B3: fixed before the fill-in below.
        user_explicit = bool(user)
        # Auto-detect user if not specified
        effective_user = user or get_current_user()

        prismind = PrismindAdapter(
            sse_url=_settings.prismind_url,
            timeout=_settings.prismind_timeout,
        )

        logger.info(
            "Updating progress",
            project=project,
            current_phase=current_phase,
            current_task=current_task,
            completed_task=completed_task,
            user=effective_user,
        )

        try:
            result = await prismind.update_progress(
                current_phase=current_phase,
                current_task=current_task,
                completed_task=completed_task,
                blockers=blockers,
                project=project,
                user=effective_user,
                author=author,
                thread=thread,
            )

            saved_to = result.get("saved_to", [])
            message = result.get("message", "Progress updated successfully")

            # msg-2449 B-Δ2: this used to answer ``success: True`` for any
            # reply that did not raise -- ``Unknown tool`` included.  A
            # Prismind refusal, and with ``thread`` a missing or mismatching
            # echo, now fails.  Pinned by
            # tests/unit/test_session_thread_partition.py::TestM15FailurePassThrough.
            persisted, extra, failure = _judge_save(
                result,
                persisted=True,
                thread=thread,
                user=effective_user,
                author=author,
                user_explicit=user_explicit,
            )
            if failure is not None:
                return {
                    "success": False,
                    "saved_to": [],
                    "message": f"Progress not updated: {failure}",
                    **extra,
                }

            return {
                "success": persisted is True,
                "saved_to": saved_to,
                "message": message,
                **extra,
            }
        except Exception as e:
            logger.error("Failed to update progress", error=str(e))
            return {
                "success": False,
                "saved_to": [],
                "message": f"Failed to update progress: {e}",
            }

    @mcp.tool()
    async def list_context_authors(
        project: str,
        user: str = "",
    ) -> dict[str, Any]:
        """List the context authors/roles that have saved context for a project.

        USE THIS WHEN: Before checkpoint/handoff/resume with an `author`, to:
        - Reuse an existing author name instead of creating a near-duplicate
          from a naming variation (e.g. "claude-code" vs "claude_code").
        - Check whether your own role's context has already been saved.

        Each project+user can hold multiple independent contexts, one per
        author. An empty author ("") is the default/legacy context.

        Args:
            project: Project identifier to inspect.
            user: Optional user filter (empty = all users on the project).

        Returns:
            Dict containing:
            - success: Whether the lookup succeeded
            - project: Project identifier
            - authors: List of {author, user, current_phase, current_task,
              updated_at}, most-recently-updated first
            - total_count: Number of distinct authors
            - message: Status message
        """
        if _settings is None:
            raise RuntimeError("Settings not initialized")

        prismind = PrismindAdapter(
            sse_url=_settings.prismind_url,
            timeout=_settings.prismind_timeout,
        )

        logger.info("Listing context authors", project=project, user=user or "all")

        try:
            result = await prismind.list_context_authors(project=project, user=user)
        except Exception as e:
            logger.error("Failed to list context authors", error=str(e))
            return {
                "success": False,
                "project": project,
                "authors": [],
                "total_count": 0,
                "message": f"Failed to list context authors: {e}",
            }

        authors = result.get("authors", []) if isinstance(result, dict) else []
        # Pass authors through verbatim so the upstream-attached 'identity' field
        # (allowed_roles / default_role / display_name from the cross-project
        # identity record) reaches the caller without re-encoding.
        return {
            "success": result.get("success", True) if isinstance(result, dict) else True,
            "project": project,
            "authors": authors,
            "total_count": result.get("total_count", len(authors)) if isinstance(result, dict) else len(authors),
            "message": result.get("message", "") if isinstance(result, dict) else "",
        }

    @mcp.tool()
    async def upsert_identity(
        identity_name: str,
        independence_class: str,
        allowed_roles: list[str] | None = None,
        keep_allowed_roles: bool = False,
        persona_description: str = "",
        user: str = "",
    ) -> dict[str, Any]:
        """Create or update a cross-project identity record (actor declaration).

        USE THIS WHEN: declaring or updating an AI role's stable identity
        (the same name used as the `author` argument on checkpoint / handoff /
        resume), so allowed_roles / independence_class / persona_description
        persist across projects without being redeclared on every save.

        Identity records live in a separate key space from session state
        (`prismind:identity:{user}:{identity_name}`), and the schema realizes
        ADR-2026-05-27-09 D-3's persona-continuity gate at the API level:

        - `independence_class` is "main-chain" / "independent" / "human" --
          required on every upsert ("書き忘れ不能" guarantee, msg-001 §C-4).
        - `allowed_roles` is the role enforcement list -- required unless
          `keep_allowed_roles=True`.
        - `persona_description` is optional human-readable note --
          preserve-on-empty.
        - `embodiment` is not a parameter of this tool (removed by
          T-adr12-step3-embodiment-column-drop, step G2'). Per
          ADR-2026-05-29-12 the runtime form is self-declared on the five
          APIs (checkpoint / resume / chatroom_*), not stored on the
          identity record. A call that still passes `embodiment` is
          refused by argument validation before anything reaches Prismind
          (tests/unit/test_mcp_session_identity.py::
          TestUpsertIdentityEmbodimentRemoved::test_embodiment_argument_is_refused).

        Field semantics:
        - `independence_class`: required on every call. Invalid enum
          values are rejected upstream.
        - `allowed_roles=None` (omitted): you must also set
          `keep_allowed_roles=True`, or the call fails. Pass `[]` to
          explicitly declare "no allowed roles" -- this is a legal but
          unusual state, distinct from "preserve existing". Once role
          checks are live (P2), every role-bearing post from such an
          actor will be rejected.
        - `keep_allowed_roles=True`: only valid on update (existing record).
          Conflicts with passing `allowed_roles`.
        - `persona_description=""` (empty): preserve existing value. Pass a
          non-empty string to update.

        Args:
            identity_name: Stable identity slug (e.g. "Heisenberg"). Same
                value used as `author` on checkpoint/handoff/resume.
            independence_class: "main-chain" / "independent" / "human".
                Required.
            allowed_roles: Roles this identity is allowed to assume (e.g.
                ["proposer", "reviewer"]). Required unless
                keep_allowed_roles=True. Magickit is the enforcement point;
                Prismind only persists.
            keep_allowed_roles: Preserve existing allowed_roles list. Only
                valid on update.
            persona_description: Optional human-readable persona note.
                Empty preserves existing.
            user: Owning user (empty defers to upstream's configured user).

        Returns:
            Dict containing:
            - success: Whether the upsert succeeded
            - identity: The persisted identity record (or null on failure)
            - created: True if a new record was written, False on update
            - message: Status message
        """
        if _settings is None:
            raise RuntimeError("Settings not initialized")

        if not identity_name:
            return {
                "success": False,
                "identity": None,
                "created": False,
                "message": "identity_name is required",
            }

        # ADR-2026-11-28-25 D-4 stage 1: role ``human`` is granted to the
        # identity ``human`` (ADR-11 key) and to no other. Refused here, before
        # Prismind, and whatever ``keep_allowed_roles`` says: the combination
        # keep=True + allowed_roles=[...] is meant to be refused upstream, but
        # this guard does not depend on Prismind ignoring the list
        # (Einstein msg-1800, Bohr msg-1801 C-3). ``keep_allowed_roles=True``
        # with ``allowed_roles`` omitted grants nothing new, so it passes; that
        # is what keeps an identity which still holds ``human`` updatable
        # until it is removed. The identity ``human``'s own ``["human"]`` is
        # untouched.
        if "human" in (allowed_roles or []) and normalize_identity_key(
            identity_name
        ) != "human":
            return {
                "success": False,
                "identity": None,
                "created": False,
                "message": (
                    f"role 'human' may only be granted to the identity 'human', "
                    f"not to {identity_name!r} (ADR-2026-11-28-25)"
                ),
            }

        prismind = PrismindAdapter(
            sse_url=_settings.prismind_url,
            timeout=_settings.prismind_timeout,
        )

        logger.info(
            "Upserting identity",
            identity_name=identity_name,
            independence_class=independence_class,
            allowed_roles=allowed_roles,
            keep_allowed_roles=keep_allowed_roles,
        )

        try:
            result = await prismind.upsert_identity(
                identity_name=identity_name,
                independence_class=independence_class,
                allowed_roles=allowed_roles,
                keep_allowed_roles=keep_allowed_roles,
                persona_description=persona_description if persona_description else None,
                user=user,
            )
        except Exception as e:
            logger.error("Failed to upsert identity", error=str(e))
            return {
                "success": False,
                "identity": None,
                "created": False,
                "message": f"Failed to upsert identity: {e}",
            }

        if not isinstance(result, dict):
            return {
                "success": False,
                "identity": None,
                "created": False,
                "message": "Unexpected response from Prismind",
            }

        # Upstream MCP-level rejection (e.g. FastMCP schema enum violation):
        # `mcp_base.call_tool` now returns the structured envelope
        # `{"error_type": "...", "error": <text>, "details": {...}}`. Surface
        # both the human-readable text (as `message`) and the structured
        # `error_type` / `details` so callers can branch on the error class
        # without parsing the text. Envelope shape from msg-010 D-9.
        if "error_type" in result:
            return {
                "success": False,
                "identity": None,
                "created": False,
                "message": result.get("error", "Upstream MCP error"),
                "error_type": result["error_type"],
                "details": result.get("details", {}),
            }

        return {
            "success": result.get("success", False),
            "identity": result.get("identity"),
            "created": result.get("created", False),
            "message": result.get("message", ""),
        }

    @mcp.tool()
    async def get_identity(
        identity_name: str,
        user: str = "",
    ) -> dict[str, Any]:
        """Read one cross-project identity record. Read-only diagnostic.

        Returns the record exactly as Prismind sent it, and does NOT apply the
        gate's folding: a response the gate would reduce to "unusable" is
        reported here as `contract_violation` with the raw payload, so the
        tool can explain gate behaviour instead of reproducing its blind spot.

        Args:
            identity_name: Stable identity slug (e.g. "Heisenberg").
            user: Owning user. Empty resolves the same way the gate and
                `upsert_identity` do (upstream's configured user).

        Returns:
            `{status, identity_name, user_partition, ...}` where status is
            `found` / `not_found` / `lookup_failed` / `contract_violation`.
        """
        if _settings is None:
            raise RuntimeError("Settings not initialized")

        # Every envelope carries the partition, because "not_found" is
        # uninterpretable without knowing which partition was asked: an
        # unregistered identity and a partition mismatch are the same answer
        # otherwise. `resolved` is never invented -- when the caller defers to
        # upstream's configured user, Magickit does not know that value, and
        # the only honest place it can come from is the record itself.
        def _envelope(
            status: str, record: dict[str, Any] | None = None
        ) -> dict[str, Any]:
            resolved: Any = user if user else None
            source = "argument" if user else "upstream_default"
            if not user and isinstance(record, dict) and "user" in record:
                resolved = record["user"]
                source = "record"
            return {
                "status": status,
                "identity_name": identity_name,
                "user_partition": {
                    "requested": user,
                    "resolved": resolved,
                    "source": source,
                },
            }

        if not identity_name:
            return {
                **_envelope("lookup_failed"),
                "error": "identity_name is required",
            }

        prismind = PrismindAdapter(
            sse_url=_settings.prismind_url,
            timeout=_settings.prismind_timeout,
        )

        logger.info("Reading identity", identity_name=identity_name, user=user or "")

        try:
            result = await prismind.get_identity(identity_name=identity_name, user=user)
        except Exception as e:
            logger.warning(
                "Identity read failed", identity_name=identity_name, error=str(e)
            )
            return {
                **_envelope("lookup_failed"),
                "error": f"{type(e).__name__}: {e}",
            }

        if not isinstance(result, dict):
            return {
                **_envelope("lookup_failed"),
                "error": "unexpected response from Prismind",
                "raw": result,
            }
        if "error_type" in result:
            return {
                **_envelope("lookup_failed"),
                "error": f"{result['error_type']}: {result.get('error', '')}",
                "raw": result,
            }
        if result.get("success") is not True:
            return {
                **_envelope("lookup_failed"),
                "error": result.get("message") or "lookup did not report success",
                "raw": result,
            }

        violations: list[str] = []

        # isinstance, not truthiness: JSON null / 0 / "" are all falsy and
        # would each be read as a confirmed "not registered". That default is
        # the reachable fail-open of msg-044 6.4, and a tool built to diagnose
        # it must not repeat it.
        found = result.get("found")
        if not isinstance(found, bool):
            violations.append(
                "found: expected bool, got "
                + ("<missing>" if "found" not in result else repr(found))
            )
            return {
                **_envelope("contract_violation"),
                "violations": violations,
                "raw": result,
            }

        if not found:
            return _envelope("not_found")

        identity = result.get("identity")
        if not isinstance(identity, dict):
            # No manufactured allowed_roles=[]: a record that never arrived
            # must not be reported as one that granted nothing.
            violations.append(
                "identity: expected dict on found=true, got "
                + ("<missing>" if "identity" not in result else repr(identity))
            )
            return {
                **_envelope("contract_violation"),
                "violations": violations,
                "raw": result,
            }

        # Reported, never coerced. tuple("naysayer") becomes ('n','a',...)
        # and tuple(True) raises; both are how the value the gates compare
        # against stops meaning what the record said. [] is a legal record
        # value ("no allowed roles"), not a violation.
        if "allowed_roles" in identity:
            allowed_roles = identity["allowed_roles"]
            if not isinstance(allowed_roles, list):
                violations.append(
                    f"identity.allowed_roles: expected list, got {allowed_roles!r}"
                )
            elif not all(isinstance(item, str) for item in allowed_roles):
                violations.append(
                    "identity.allowed_roles: expected list[str], got "
                    f"{allowed_roles!r}"
                )

        if violations:
            return {
                **_envelope("contract_violation", identity),
                "violations": violations,
                "raw": result,
            }

        # `identity` is passed through unchanged, and `present_keys` states
        # which keys were actually on it. The ADR-2026-05-29-12 (iii)
        # migration turns on telling an absent `embodiment` key apart from a
        # null one -- omitted means Prismind dropped the field, null means it
        # kept it and cleared it -- so the distinction is reported explicitly
        # and cannot be lost to a serializer that elides nulls.
        return {
            **_envelope("found", identity),
            "identity": identity,
            "present_keys": sorted(identity),
        }


def _parse_result(result: Any) -> dict[str, Any]:
    """Parse tool result to dict."""
    import json

    if result is None:
        return {}
    if isinstance(result, dict):
        return result
    if isinstance(result, str):
        try:
            data = json.loads(result)
            if isinstance(data, dict):
                return data
            return {"result": data}
        except json.JSONDecodeError:
            return {"result": result}
    return {"result": result}


def _parse_list_result(result: Any) -> list[dict[str, Any]]:
    """Parse tool result to list."""
    import json

    if result is None:
        return []
    if isinstance(result, list):
        return result
    if isinstance(result, str):
        try:
            data = json.loads(result)
            if isinstance(data, list):
                return data
            if isinstance(data, dict):
                # Try common list keys
                for key in ["results", "items", "documents", "knowledge", "entries"]:
                    if key in data and isinstance(data[key], list):
                        return data[key]
                return [data]
            return [{"result": data}]
        except json.JSONDecodeError:
            return [{"result": result}]
    return [{"result": result}]
