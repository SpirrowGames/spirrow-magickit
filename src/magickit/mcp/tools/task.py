"""Task management tools for Magickit MCP server.

Provides orchestrated task management with smart features:
- Automatic task ID generation
- UTID (Unique Task ID) for global task identification
- Duplicate detection via knowledge search
- Dependency validation
- Context retrieval on task start
- Knowledge recording on task completion
- File attachment and refresh capabilities
"""

from __future__ import annotations

import asyncio
import hashlib
import json
import re
import weakref
from collections import Counter, defaultdict
from pathlib import Path
from typing import Any

from fastmcp import FastMCP

from magickit.adapters.cognilens import CognilensAdapter, CognilensError
from magickit.adapters.prismind import PrismindAdapter
from magickit.config import Settings
from magickit.mcp.tools.document import smart_create_document_impl
from magickit.mcp.tools.project import get_project_uid
from magickit.utils.logging import get_logger
from magickit.utils.user import get_current_user

logger = get_logger(__name__)

# === File Attachment Constants ===

# Maximum file size for attachment (100KB)
MAX_ATTACHMENT_FILE_SIZE = 100 * 1024

# Patterns for sensitive files that should not be attached
SENSITIVE_FILE_PATTERNS = [
    ".env",
    ".env.*",
    "credentials*.json",
    "secret*",
    "*.key",
    "*.pem",
    "*.p12",
    "*.pfx",
    ".git/",
    "__pycache__/",
    "node_modules/",
    ".venv/",
    "venv/",
    "*.pyc",
    "*.so",
    "*.dll",
    "*.exe",
]


def _is_sensitive_file(file_path: str) -> bool:
    """Check if a file matches sensitive patterns.

    Args:
        file_path: Path to check.

    Returns:
        True if the file should be excluded.
    """
    path = Path(file_path)
    name = path.name
    path_str = str(path)

    for pattern in SENSITIVE_FILE_PATTERNS:
        if pattern.endswith("/"):
            # Directory pattern
            if pattern.rstrip("/") in path_str.split("/"):
                return True
        elif "*" in pattern:
            # Glob pattern - convert to regex
            regex_pattern = pattern.replace(".", r"\.").replace("*", ".*")
            if re.match(regex_pattern, name):
                return True
        else:
            # Exact match
            if name == pattern:
                return True
    return False


def _calculate_file_hash(content: bytes) -> str:
    """Calculate SHA256 hash of file content.

    Args:
        content: File content as bytes.

    Returns:
        Hex digest of SHA256 hash.
    """
    return hashlib.sha256(content).hexdigest()


# === UTID (Unique Task ID) Functions ===


def normalize_phase(phase: str) -> str:
    """Normalize phase name to a slug format.

    Args:
        phase: Phase name (e.g., "Phase 2", "pre-production").

    Returns:
        Normalized slug (e.g., "phase2", "pre_production").
    """
    # Convert to lowercase
    slug = phase.lower()
    # Replace spaces and hyphens with nothing or underscore
    slug = slug.replace(" ", "").replace("-", "_")
    # Remove any non-alphanumeric characters except underscore
    slug = re.sub(r"[^a-z0-9_]", "", slug)
    return slug


def generate_utid(project_uid: str, phase: str, task_id: str) -> str:
    """Generate a Unique Task ID (UTID).

    UTID format: {project_uid}:{phase_slug}:{local_task_id}
    Example: 1AbC2dEf3GhI:phase2:T01

    Args:
        project_uid: Project's unique ID (root_folder_id from Google Drive).
        phase: Phase name (will be normalized).
        task_id: Local task ID (e.g., "T01").

    Returns:
        UTID string.
    """
    phase_slug = normalize_phase(phase)
    return f"{project_uid}:{phase_slug}:{task_id}"


def parse_utid(utid: str) -> tuple[str, str, str] | None:
    """Parse a UTID into its components.

    Args:
        utid: UTID string.

    Returns:
        Tuple of (project_uid, phase_slug, local_task_id) or None if invalid.
    """
    parts = utid.split(":")
    if len(parts) != 3:
        return None
    return (parts[0], parts[1], parts[2])


def is_utid(task_id: str) -> bool:
    """Check if a string is a UTID or a local task ID.

    Args:
        task_id: Task ID string to check.

    Returns:
        True if it's a UTID, False if it's a local task ID.
    """
    return ":" in task_id and len(task_id.split(":")) == 3


def _parse_json_result(result: Any) -> dict[str, Any]:
    """Parse tool result to dict.

    Args:
        result: Raw result from MCP call (may be string, dict, or other)

    Returns:
        Parsed dict
    """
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

# Module-level settings reference
_settings: Settings | None = None

# One lock serializes every task write that goes through this process:
# add / start / complete / block / delete / update (and the shortcuts and
# the new append / release operations, which all go through update). It
# replaced the per-project add_task locks: a lock keyed by the ``project``
# string let ``project=""`` and an explicit id for the same project race
# each other (thread T-magickit-conditional-task-update-atomic-append-
# blocked-by-release, Obj-2-1). Pinned by
# tests/unit/test_task_write_lock.py::test_every_task_write_waits_for_the_lock.
#
# What it does NOT cover: writers outside this process (another magickit
# instance, Prismind called directly). Read at spirrow-prismind main
# f55fe0b on 2026-11-30 (P-0): Prismind's update_task reads the row and
# rewrites all of A:J with no revision and no expected-value check, so
# anything re-read here afterwards is only what was visible at that moment.
#
# The lock is kept per running event loop. Production runs one loop, so
# this is one lock for the process; the per-loop key only stops a lock
# bound to an earlier test's loop from raising in the next one.
_task_write_locks: "weakref.WeakKeyDictionary[asyncio.AbstractEventLoop, asyncio.Lock]" = (
    weakref.WeakKeyDictionary()
)


def _get_task_write_lock() -> asyncio.Lock:
    """Return the lock that serializes every task write in this process."""
    loop = asyncio.get_running_loop()
    lock = _task_write_locks.get(loop)
    if lock is None:
        lock = asyncio.Lock()
        _task_write_locks[loop] = lock
    return lock


def _notes_sha256(notes: str | None) -> str:
    """SHA-256 (hex) of ``notes`` encoded as UTF-8; a missing value is ""."""
    return hashlib.sha256((notes or "").encode("utf-8")).hexdigest()


def _find_unique_task(
    all_tasks: list[dict[str, Any]],
    task_id: str,
    phase: str,
) -> tuple[dict[str, Any] | None, str | None]:
    """Locate ``task_id`` (filtered by ``phase`` when given).

    Returns ``(task, None)`` on a unique match, else ``(None, error)``.
    """
    matching = [
        t for t in all_tasks
        if t.get("task_id") == task_id and (not phase or t.get("phase") == phase)
    ]
    if not matching:
        return None, f"Task {task_id} not found" + (f" in phase {phase}" if phase else "")
    if len(matching) > 1:
        phases = [t.get("phase") for t in matching]
        return None, (
            f"Task {task_id} is ambiguous (exists in phases: {phases}). "
            "Specify phase parameter."
        )
    return matching[0], None


def _extract_tasks_from_progress(progress: dict[str, Any]) -> list[dict[str, Any]]:
    """Extract flat task list from progress response.

    Args:
        progress: Progress response from Prismind

    Returns:
        Flat list of tasks with phase info
    """
    tasks = []
    phases = progress.get("phases", [])

    for phase_data in phases:
        phase_name = phase_data.get("phase", "")
        for task in phase_data.get("tasks", []):
            task_with_phase = {**task, "phase": phase_name}
            tasks.append(task_with_phase)

    return tasks


def _generate_next_task_id(tasks: list[dict[str, Any]]) -> str:
    """Generate next task ID based on existing tasks.

    Args:
        tasks: List of existing tasks

    Returns:
        Next task ID (e.g., "T05")
    """
    max_num = 0
    for task in tasks:
        task_id = task.get("task_id", "")
        if task_id.startswith("T") and task_id[1:].isdigit():
            num = int(task_id[1:])
            if num > max_num:
                max_num = num

    return f"T{max_num + 1:02d}"


def _smart_sort_tasks(tasks: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Sort tasks by priority and blocked status.

    Sort order:
    1. Not blocked before blocked
    2. High priority before medium before low
    3. Dependencies resolved before unresolved

    Args:
        tasks: List of tasks

    Returns:
        Sorted task list
    """
    priority_order = {"high": 0, "medium": 1, "low": 2, "": 1}

    def sort_key(task: dict[str, Any]) -> tuple:
        is_blocked = task.get("status") == "blocked"
        priority = priority_order.get(task.get("priority", "medium"), 1)
        # Tasks with no blockers come first
        has_blockers = bool(task.get("blocked_by", []))
        return (is_blocked, has_blockers, priority, task.get("task_id", ""))

    return sorted(tasks, key=sort_key)


def _find_recommended_task(tasks: list[dict[str, Any]]) -> dict[str, Any] | None:
    """Find the recommended next task to work on.

    Criteria:
    - Status is not_started
    - All blocked_by tasks are completed
    - Highest priority

    Args:
        tasks: List of all tasks

    Returns:
        Recommended task or None
    """
    # Build completed task set
    completed_ids = {
        t.get("task_id")
        for t in tasks
        if t.get("status") == "completed"
    }

    candidates = []
    for task in tasks:
        if task.get("status") != "not_started":
            continue

        # Check if all dependencies are completed
        blocked_by = task.get("blocked_by", [])
        if blocked_by:
            if not all(dep in completed_ids for dep in blocked_by):
                continue

        candidates.append(task)

    if not candidates:
        return None

    # Sort by priority and return first
    priority_order = {"high": 0, "medium": 1, "low": 2, "": 1}
    candidates.sort(key=lambda t: priority_order.get(t.get("priority", "medium"), 1))

    return candidates[0]


def _find_tasks_blocked_by(
    tasks: list[dict[str, Any]],
    task_id: str,
) -> list[dict[str, Any]]:
    """Find tasks that are blocked by the given task.

    Args:
        tasks: List of all tasks
        task_id: Task ID to check

    Returns:
        List of tasks blocked by this task
    """
    blocked_tasks = []
    for task in tasks:
        blocked_by = task.get("blocked_by", [])
        if task_id in blocked_by:
            blocked_tasks.append(task)
    return blocked_tasks


def _calculate_stats(tasks: list[dict[str, Any]]) -> dict[str, int]:
    """Calculate task statistics.

    Args:
        tasks: List of tasks

    Returns:
        Dict with counts by status
    """
    stats = {
        "total": len(tasks),
        "completed": 0,
        "in_progress": 0,
        "blocked": 0,
        "not_started": 0,
    }

    for task in tasks:
        status = task.get("status", "not_started")
        if status in stats:
            stats[status] += 1
        else:
            stats["not_started"] += 1

    return stats


# Cap for the fallback excerpt when Cognilens cannot summarize an attachment.
# Roughly the length a `max_tokens=300` summary comes out at, so the stored
# document does not change size class depending on whether the summarizer
# happened to be up.
_ATTACHMENT_FALLBACK_CHARS = 1200


async def _attachment_summary(cognilens: CognilensAdapter, content: str) -> str:
    """Summarize an attachment, degrading to a *labelled* excerpt on failure.

    Storing the head of the file, marked as the head of the file, beats both
    alternatives. Dropping the attachment (what the callers' outer
    ``except Exception`` did) loses a file the user explicitly asked to
    attach. Storing something unlabelled would be worse still: the reader
    cannot tell an excerpt from a summary without going back to the source.

    Args:
        cognilens: Adapter to summarize with.
        content: Full file content.

    Returns:
        Either the summary, or an excerpt prefixed with a marker naming the
        failure.
    """
    try:
        return await cognilens.summarize(text=content, style="concise", max_tokens=300)
    except CognilensError as e:
        logger.warning(
            "Attachment summary unavailable; storing a labelled excerpt",
            error=str(e),
            error_type=e.error_type,
        )
        excerpt = content[:_ATTACHMENT_FALLBACK_CHARS]
        elided = "\n…(以下略)" if len(content) > _ATTACHMENT_FALLBACK_CHARS else ""
        return f"(要約失敗 — 冒頭のみ: {e})\n\n{excerpt}{elided}"


async def _process_file_attachments(
    settings: Settings,
    prismind: PrismindAdapter,
    utid: str,
    attach_files: list[str],
    project: str,
    user: str,
) -> tuple[list[dict[str, Any]], list[str]]:
    """Process file attachments: validate, summarize, create documents.

    Args:
        settings: Application settings.
        prismind: Prismind adapter instance.
        utid: UTID for the task (used as phase_task for documents).
        attach_files: List of file paths to attach.
        project: Project identifier.
        user: User identifier.

    Returns:
        Tuple of (attached_files list, warnings list).
    """
    attached: list[dict[str, Any]] = []
    warnings: list[str] = []

    cognilens = CognilensAdapter(
        sse_url=settings.cognilens_url,
        timeout=settings.cognilens_timeout,
    )

    for file_path in attach_files:
        path = Path(file_path)

        # Validation: file exists
        if not path.exists():
            warnings.append(f"File not found: {file_path}")
            continue

        # Validation: not sensitive
        if _is_sensitive_file(file_path):
            warnings.append(f"Skipped sensitive file: {file_path}")
            continue

        # Validation: file size
        file_size = path.stat().st_size
        if file_size > MAX_ATTACHMENT_FILE_SIZE:
            warnings.append(
                f"File too large ({file_size} bytes > {MAX_ATTACHMENT_FILE_SIZE}): {file_path}"
            )
            continue

        try:
            # Read file content
            content = path.read_text(encoding="utf-8", errors="replace")
            content_bytes = path.read_bytes()

            # Calculate hash
            file_hash = _calculate_file_hash(content_bytes)

            # Generate summary using Cognilens
            logger.info(
                "Generating summary for attached file",
                file_path=file_path,
                file_size=file_size,
            )
            summary = await _attachment_summary(cognilens, content)

            # Create document using smart_create_document
            doc_result = await smart_create_document_impl(
                settings=settings,
                name=f"Attachment: {path.name}",
                doc_type="task_attachment",
                content=f"# File: {path.name}\n\n## Summary\n{summary}\n\n## Original Content\n```\n{content[:5000]}\n```",
                phase_task=utid,  # Use UTID as phase_task for linking
                project=project,
                keywords=[path.suffix.lstrip("."), "attachment", utid.split(":")[-1]],
                user=user,
            )

            if doc_result.get("success"):
                # Store attachment metadata as knowledge
                attachment_info = {
                    "file_path": str(path.absolute()),
                    "file_name": path.name,
                    "file_hash": file_hash,
                    "file_size": file_size,
                    "doc_id": doc_result.get("doc_id", ""),
                    "utid": utid,
                }

                await prismind.add_knowledge(
                    content=json.dumps(attachment_info),
                    category="task_attachment",
                    project=project,
                    tags=[f"utid:{utid}", f"hash:{file_hash[:16]}", path.name],
                    source=f"attachment:{utid}:{path.name}",
                    user=user,
                )

                attached.append(attachment_info)
                logger.info(
                    "File attached successfully",
                    file_path=file_path,
                    doc_id=doc_result.get("doc_id"),
                )
            else:
                warnings.append(
                    f"Failed to create document for {file_path}: {doc_result.get('message')}"
                )

        except Exception as e:
            logger.warning("Failed to process attachment", file_path=file_path, error=str(e))
            warnings.append(f"Failed to attach {file_path}: {e}")

    return attached, warnings


async def add_task_impl(
    settings: Settings,
    name: str,
    description: str = "",
    phase: str = "",
    priority: str = "medium",
    category: str = "",
    blocked_by: list[str] | None = None,
    attach_files: list[str] | None = None,
    attach_docs: list[str] | None = None,
    project: str = "",
    user: str = "",
) -> dict[str, Any]:
    """Add a new task with orchestration.

    Orchestration:
    1. Auto-generate task_id
    2. Generate UTID (Unique Task ID)
    3. Check for duplicate tasks via knowledge search
    4. Validate blocked_by task IDs exist
    5. Add task via Prismind
    6. Process file attachments (summarize and link)
    7. Link existing documents
    8. Register task info as knowledge

    Args:
        settings: Application settings
        name: Task name
        description: Task description
        phase: Phase name (empty for current phase)
        priority: Priority (high/medium/low)
        category: Category (bug/feature/refactor/design/test)
        blocked_by: List of task IDs this depends on
        attach_files: List of file paths to attach (will be summarized and stored)
        attach_docs: List of existing document IDs to link
        project: Project ID
        user: User identifier for multi-user support

    Returns:
        Dict with task info, UTID, attachments, and warnings
    """
    # Auto-detect user if not specified
    effective_user = user or get_current_user()

    prismind = PrismindAdapter(
        sse_url=settings.prismind_url,
        timeout=settings.prismind_timeout,
    )

    warnings: list[str] = []
    progress: dict[str, Any] = {}

    # Steps 1 + 5 (read-then-write) must be serialized, otherwise parallel
    # add_task calls all see the same max(task_id) snapshot and emit the same
    # id. Hold the task write lock from get_progress through Prismind.add_task,
    # then release it before the slower follow-up steps (file attach, knowledge
    # save) which don't affect uniqueness.
    async with _get_task_write_lock():
        # Step 1: Get current progress for task_id generation and phase detection
        try:
            progress = await prismind.get_progress(project=project, user=effective_user)
            all_tasks = _extract_tasks_from_progress(progress)
        except Exception as e:
            logger.error("Failed to get progress; aborting add_task", error=str(e))
            return {
                "success": False,
                "error": f"Failed to read project progress before assigning task_id: {e}",
            }

        # Auto-generate task_id
        task_id = _generate_next_task_id(all_tasks)

        # Determine phase
        if not phase:
            phase = progress.get("current_phase", "Phase 1") if progress else "Phase 1"

        # Step 2: Generate UTID
        project_uid = progress.get("project_uid") or progress.get("root_folder_id", "")
        utid = ""
        if project_uid:
            utid = generate_utid(project_uid, phase, task_id)
            logger.info(
                "Generated UTID",
                task_id=task_id,
                utid=utid,
            )
        else:
            logger.warning(
                "No project_uid available, UTID not generated",
                project=project,
            )

        # Step 3: Check for duplicate tasks via knowledge search.
        # Held inside the lock for simplicity; this is a single Prismind
        # call (typically <1s) so it doesn't materially extend serialization.
        try:
            search_query = f"{name} {description}"[:200]
            similar = await prismind.search_knowledge(
                query=search_query,
                category="task",
                project=project,
                limit=3,
                user=effective_user,
            )
            if similar:
                for item in similar:
                    score = item.get("score", item.get("similarity", 0))
                    if score > 0.8:
                        warnings.append(
                            f"Similar task found: {item.get('content', '')[:100]}... "
                            f"(similarity: {score:.2f})"
                        )
        except Exception as e:
            logger.warning("Duplicate check failed", error=str(e))

        # Step 4: Validate blocked_by
        if blocked_by:
            existing_ids = {t.get("task_id") for t in all_tasks}
            invalid_deps = [dep for dep in blocked_by if dep not in existing_ids]
            if invalid_deps:
                return {
                    "success": False,
                    "error": f"Invalid blocked_by task IDs: {invalid_deps}",
                    "existing_task_ids": list(existing_ids),
                }

        # Step 5: Add task via Prismind
        try:
            result = await prismind.add_task(
                phase=phase,
                task_id=task_id,
                name=name,
                description=description,
                project=project,
                priority=priority,
                category=category,
                blocked_by=blocked_by,
                user=effective_user,
            )
        except Exception as e:
            logger.error("Failed to add task", error=str(e))
            return {
                "success": False,
                "error": f"Failed to add task: {e}",
            }

    # Bail early if Prismind itself reports failure.
    if not result.get("success", True):
        logger.warning(
            "Prismind add_task reported failure",
            task_id=task_id,
            project=project,
            message=result.get("message"),
        )
        return {
            "success": False,
            "task_id": task_id,
            "phase": phase,
            "name": name,
            "error": result.get("message") or "Prismind add_task reported failure",
            "prismind_response": result,
        }

    # Use the canonical project id Prismind resolved to (e.g. display
    # name "Spirrow-VoxelWorld" → "spirrow-voxelworld") for downstream
    # calls so they target the same project as the write.
    resolved_project = result.get("project") or project

    # Layer 2: post-write verify. The per-project lock above prevents
    # races within this magickit-mcp process, but cannot guard against
    # a parallel writer in another process / via the REST API. Re-read
    # the sheet and count occurrences of the freshly-assigned task_id;
    # if >1, surface a clear warning so the caller knows cleanup is
    # needed. We deliberately do NOT auto-delete duplicate rows here
    # because the wrong row could be removed.
    try:
        verify_progress = await prismind.get_progress(
            project=resolved_project,
            user=effective_user,
        )
        verify_tasks = _extract_tasks_from_progress(verify_progress)
        same_id_count = sum(1 for t in verify_tasks if t.get("task_id") == task_id)
        if same_id_count > 1:
            dup_warning = (
                f"task_id {task_id!r} now appears {same_id_count} times in "
                f"project {resolved_project!r}; a concurrent writer likely "
                f"raced this add_task. Inspect via detect_task_duplicates "
                f"and rename the redundant rows."
            )
            logger.error(
                "Post-write duplicate detected",
                task_id=task_id,
                project=resolved_project,
                count=same_id_count,
            )
            warnings.append(dup_warning)
    except Exception as e:
        logger.warning("Post-write verify failed", error=str(e))

    # Step 6: Process file attachments
    attached_files: list[dict[str, Any]] = []
    if attach_files and utid:
        attached_files, attach_warnings = await _process_file_attachments(
            settings=settings,
            prismind=prismind,
            utid=utid,
            attach_files=attach_files,
            project=resolved_project,
            user=effective_user,
        )
        warnings.extend(attach_warnings)
    elif attach_files and not utid:
        warnings.append(
            "File attachments require project_uid. Set up project with init_project first."
        )

    # Step 7: Link existing documents
    linked_docs: list[str] = []
    if attach_docs and not utid:
        # Without a UTID there is nothing to hang the link on. Say so:
        # returning linked_docs: [] on an otherwise successful add_task is
        # indistinguishable from "the documents were linked to nothing".
        warnings.append(
            "Document links require project_uid, which get_progress did not "
            "return for this project; attach_docs was skipped. Set up the "
            "project with init_project first."
        )
    elif attach_docs:
        for doc_id in attach_docs:
            try:
                # Record the link as knowledge
                await prismind.add_knowledge(
                    content=json.dumps({
                        "type": "doc_link",
                        "doc_id": doc_id,
                        "utid": utid,
                    }),
                    category="task_doc_link",
                    project=resolved_project,
                    tags=[f"utid:{utid}", f"doc:{doc_id}"],
                    source=f"doc_link:{utid}:{doc_id}",
                    user=effective_user,
                )
                linked_docs.append(doc_id)
            except Exception as e:
                logger.warning("Failed to link document", doc_id=doc_id, error=str(e))
                warnings.append(f"Failed to link document {doc_id}: {e}")

    # Step 8: Register as knowledge for searchability.
    # Only runs after verification — keeps RAG free of orphans pointing
    # to tasks that never persisted.
    try:
        knowledge_content = f"Task {task_id}: {name}\n{description}"
        tags = [phase, task_id]
        if utid:
            tags.append(f"utid:{utid}")
        if category:
            tags.append(category)
        if priority != "medium":
            tags.append(f"priority:{priority}")

        await prismind.add_knowledge(
            content=knowledge_content,
            category="task",
            project=resolved_project,
            tags=tags,
            source=f"task:{task_id}",
            user=effective_user,
        )
    except Exception as e:
        logger.warning("Failed to register task as knowledge", error=str(e))
        warnings.append("Task added but knowledge registration failed")

    return {
        "success": True,
        "task_id": task_id,
        "utid": utid,
        "phase": phase,
        "name": name,
        "project": resolved_project,
        "priority": priority,
        "category": category,
        "blocked_by": blocked_by or [],
        "attached_files": attached_files,
        "linked_docs": linked_docs,
        "warnings": warnings,
        "message": result.get("message", f"Task {task_id} added successfully"),
    }


async def list_tasks_impl(
    settings: Settings,
    phase: str = "",
    status: str = "",
    priority: str = "",
    project: str = "",
    include_blocked: bool = True,
    user: str = "",
) -> dict[str, Any]:
    """List tasks with smart sorting and recommendations.

    Args:
        settings: Application settings
        phase: Filter by phase
        status: Filter by status
        priority: Filter by priority
        project: Project ID
        include_blocked: Include blocked tasks
        user: User identifier for multi-user support

    Returns:
        Dict with sorted tasks, recommended task, and stats
    """
    # Auto-detect user if not specified
    effective_user = user or get_current_user()

    prismind = PrismindAdapter(
        sse_url=settings.prismind_url,
        timeout=settings.prismind_timeout,
    )

    try:
        progress = await prismind.get_progress(project=project, phase=phase, user=effective_user)
    except Exception as e:
        logger.error("Failed to get progress", error=str(e))
        return {
            "success": False,
            "error": f"Failed to get tasks: {e}",
        }

    all_tasks = _extract_tasks_from_progress(progress)

    # Apply filters
    filtered_tasks = all_tasks
    if status:
        filtered_tasks = [t for t in filtered_tasks if t.get("status") == status]
    if priority:
        filtered_tasks = [t for t in filtered_tasks if t.get("priority") == priority]
    if not include_blocked:
        filtered_tasks = [t for t in filtered_tasks if t.get("status") != "blocked"]

    # Smart sort
    sorted_tasks = _smart_sort_tasks(filtered_tasks)

    # Find recommended task
    recommended = _find_recommended_task(all_tasks)

    # Mark recommended in sorted list
    if recommended:
        for task in sorted_tasks:
            if task.get("task_id") == recommended.get("task_id"):
                task["recommended"] = True
                break

    # Calculate stats
    stats = _calculate_stats(all_tasks)

    return {
        "success": True,
        "tasks": sorted_tasks,
        "recommended": recommended,
        "stats": stats,
        "current_phase": progress.get("current_phase", ""),
        "project": progress.get("project", project),
    }


async def _get_linked_documents(
    prismind: PrismindAdapter,
    utid: str,
    project: str,
    user: str,
) -> list[dict[str, Any]]:
    """Read back the documents attach_docs linked to a task.

    add_task writes one knowledge entry per link (category
    ``task_doc_link``, content ``{"type", "doc_id", "utid"}``). Nothing
    read those entries back, so a link was write-only: attach_docs
    reported success and no tool could then tell you what a task was
    linked to.

    The search is semantic, so it can return entries belonging to other
    tasks; the UTID recorded in each entry is what actually decides
    membership, not the score.

    Args:
        prismind: Prismind adapter instance.
        utid: UTID of the task whose links to read.
        project: Project identifier.
        user: User identifier.

    Returns:
        List of {"doc_id", "knowledge_id"}, in the order first seen,
        with duplicate doc_ids collapsed. Empty on any failure -- a
        missing link list must not take down get_task.
    """
    try:
        entries = await prismind.search_knowledge(
            query=f"utid:{utid}",
            category="task_doc_link",
            project=project,
            limit=50,
            user=user,
        )
    except Exception as e:
        logger.warning("Failed to search document links", utid=utid, error=str(e))
        return []

    linked: list[dict[str, Any]] = []
    seen: set[str] = set()

    for entry in entries:
        try:
            info = json.loads(entry.get("content", ""))
        except (json.JSONDecodeError, TypeError):
            continue

        if not isinstance(info, dict) or info.get("utid") != utid:
            continue

        doc_id = info.get("doc_id", "")
        if not doc_id or doc_id in seen:
            continue

        seen.add(doc_id)
        linked.append({
            "doc_id": doc_id,
            "knowledge_id": entry.get("id", entry.get("knowledge_id", "")),
        })

    return linked


async def _refresh_task_attachments(
    settings: Settings,
    prismind: PrismindAdapter,
    utid: str,
    project: str,
    user: str,
) -> dict[str, Any]:
    """Check and refresh file attachments for a task.

    Compares current file hashes with stored hashes and re-summarizes
    changed files.

    Args:
        settings: Application settings.
        prismind: Prismind adapter instance.
        utid: UTID for the task.
        project: Project identifier.
        user: User identifier.

    Returns:
        Dict with attachment_status containing updated, unchanged, deleted, and errors.
    """
    status: dict[str, Any] = {
        "updated": [],
        "unchanged": [],
        "deleted": [],
        "errors": [],
    }

    # Find all attachments for this task by UTID tag
    try:
        attachments = await prismind.search_knowledge(
            query=f"utid:{utid}",
            category="task_attachment",
            project=project,
            limit=50,
            user=user,
        )
    except Exception as e:
        logger.warning("Failed to search attachments", error=str(e))
        status["errors"].append(f"Failed to search attachments: {e}")
        return status

    if not attachments:
        return status

    cognilens = CognilensAdapter(
        sse_url=settings.cognilens_url,
        timeout=settings.cognilens_timeout,
    )

    for attachment_entry in attachments:
        try:
            # Parse the attachment info from knowledge content
            content = attachment_entry.get("content", "")
            try:
                attachment_info = json.loads(content)
            except (json.JSONDecodeError, TypeError):
                continue

            # The search above is semantic, so it can return attachments
            # recorded for other tasks. The UTID stored inside the entry is
            # what decides membership -- the same rule _get_linked_documents
            # applies, and for a sharper reason here: an unfiltered sibling
            # is not only reported under this task, it is re-recorded under
            # this task's UTID further down (tags and source are rebuilt
            # from `utid`) while its own content still names the other one,
            # leaving a knowledge entry that contradicts its own tags.
            if not isinstance(attachment_info, dict) or attachment_info.get("utid") != utid:
                continue

            file_path = attachment_info.get("file_path", "")
            stored_hash = attachment_info.get("file_hash", "")
            doc_id = attachment_info.get("doc_id", "")
            knowledge_id = attachment_entry.get("id", attachment_entry.get("knowledge_id", ""))

            if not file_path:
                continue

            path = Path(file_path)

            # Check if file still exists
            if not path.exists():
                status["deleted"].append({
                    "file_path": file_path,
                    "file_name": path.name,
                    "doc_id": doc_id,
                })
                logger.warning(
                    "Attached file has been deleted",
                    file_path=file_path,
                    utid=utid,
                )
                continue

            # Calculate current hash
            try:
                current_content = path.read_bytes()
                current_hash = _calculate_file_hash(current_content)
            except Exception as e:
                status["errors"].append(f"Failed to read {file_path}: {e}")
                continue

            # Compare hashes
            if current_hash == stored_hash:
                status["unchanged"].append({
                    "file_path": file_path,
                    "file_name": path.name,
                })
                continue

            # File has changed - re-summarize and update
            logger.info(
                "Refreshing changed attachment",
                file_path=file_path,
                utid=utid,
            )

            try:
                text_content = path.read_text(encoding="utf-8", errors="replace")
                new_summary = await _attachment_summary(cognilens, text_content)

                # Update the document content
                await prismind.call(
                    "update_document",
                    doc_id=doc_id,
                    content=f"# File: {path.name}\n\n## Summary\n{new_summary}\n\n## Original Content\n```\n{text_content[:5000]}\n```",
                    project=project,
                    user=user,
                )

                # Update the knowledge entry with new hash
                new_attachment_info = {
                    **attachment_info,
                    "file_hash": current_hash,
                    "file_size": path.stat().st_size,
                }

                # Delete old knowledge and add new one
                try:
                    await prismind.delete_knowledge(knowledge_id=knowledge_id, project=project, user=user)
                except Exception:
                    pass  # May not have delete permission

                await prismind.add_knowledge(
                    content=json.dumps(new_attachment_info),
                    category="task_attachment",
                    project=project,
                    tags=[f"utid:{utid}", f"hash:{current_hash[:16]}", path.name],
                    source=f"attachment:{utid}:{path.name}",
                    user=user,
                )

                status["updated"].append({
                    "file_path": file_path,
                    "file_name": path.name,
                    "doc_id": doc_id,
                    "old_hash": stored_hash[:16],
                    "new_hash": current_hash[:16],
                })

            except Exception as e:
                logger.warning(
                    "Failed to refresh attachment",
                    file_path=file_path,
                    error=str(e),
                )
                status["errors"].append(f"Failed to refresh {path.name}: {e}")

        except Exception as e:
            status["errors"].append(f"Error processing attachment: {e}")

    return status


async def start_task_impl(
    settings: Settings,
    task_id: str,
    phase: str = "",
    project: str = "",
    force: bool = False,
    refresh_attachments: bool = True,
    user: str = "",
) -> dict[str, Any]:
    """Start a task with dependency check, context retrieval, and attachment refresh.

    Args:
        settings: Application settings
        task_id: Task ID to start
        phase: Phase name (specify if task_id exists in multiple phases)
        project: Project ID
        force: Start even if dependencies not met
        refresh_attachments: If True, check and refresh changed file attachments
        user: User identifier for multi-user support

    Returns:
        Dict with task info, related context, and attachment status
    """
    # Auto-detect user if not specified
    effective_user = user or get_current_user()

    prismind = PrismindAdapter(
        sse_url=settings.prismind_url,
        timeout=settings.prismind_timeout,
    )

    # The read -> start_task section holds the task write lock; the slower
    # context / attachment steps after it do not.
    async with _get_task_write_lock():
        # Get current progress
        try:
            progress = await prismind.get_progress(project=project, user=effective_user)
            all_tasks = _extract_tasks_from_progress(progress)
        except Exception as e:
            logger.error("Failed to get progress", error=str(e))
            return {
                "success": False,
                "error": f"Failed to get task info: {e}",
            }

        # Find target task (consider phase if specified)
        target_task = None
        matching_tasks = []
        for task in all_tasks:
            if task.get("task_id") == task_id:
                if phase and task.get("phase") != phase:
                    continue
                matching_tasks.append(task)

        if not matching_tasks:
            return {
                "success": False,
                "error": f"Task {task_id} not found" + (f" in phase {phase}" if phase else ""),
            }

        if len(matching_tasks) > 1:
            phases = [t.get("phase") for t in matching_tasks]
            return {
                "success": False,
                "error": f"Task {task_id} is ambiguous (exists in phases: {phases}). Specify phase parameter.",
            }

        target_task = matching_tasks[0]

        # Check dependencies
        warnings: list[str] = []
        blocked_by = target_task.get("blocked_by", [])
        if blocked_by:
            completed_ids = {
                t.get("task_id")
                for t in all_tasks
                if t.get("status") == "completed"
            }
            incomplete_deps = [dep for dep in blocked_by if dep not in completed_ids]
            if incomplete_deps:
                if not force:
                    return {
                        "success": False,
                        "error": f"Dependencies not completed: {incomplete_deps}",
                        "incomplete_dependencies": incomplete_deps,
                        "hint": "Use force=True to start anyway",
                    }
                warnings.append(f"Starting with incomplete dependencies: {incomplete_deps}")

        # Start the task (pass phase to avoid ambiguity)
        task_phase = target_task.get("phase", "")
        try:
            result = await prismind.start_task(
                task_id=task_id,
                phase=task_phase,
                project=project,
                user=effective_user,
            )
        except Exception as e:
            logger.error("Failed to start task", error=str(e))
            return {
                "success": False,
                "error": f"Failed to start task: {e}",
            }

    # Get related context
    context: dict[str, Any] = {}
    try:
        task_name = target_task.get("name", "")
        task_desc = target_task.get("notes", target_task.get("description", ""))
        search_query = f"{task_name} {task_desc}"[:200]

        related_knowledge = await prismind.search_knowledge(
            query=search_query,
            project=project,
            limit=5,
            user=effective_user,
        )
        context["related_knowledge"] = related_knowledge

        # Get dependency completion notes
        if blocked_by:
            dep_notes = []
            for task in all_tasks:
                if task.get("task_id") in blocked_by:
                    if task.get("notes"):
                        dep_notes.append({
                            "task_id": task.get("task_id"),
                            "name": task.get("name"),
                            "notes": task.get("notes"),
                        })
            context["dependency_notes"] = dep_notes

    except Exception as e:
        logger.warning("Failed to get related context", error=str(e))

    # Both linked documents and file attachments hang off the task's UTID,
    # so resolve it once.
    project_uid = progress.get("project_uid") or progress.get("root_folder_id", "")
    utid = generate_utid(project_uid, task_phase, task_id) if project_uid else ""

    attachment_status: dict[str, Any] = {}

    if not utid:
        # Say it out loud. Silently returning an empty context here is what
        # made attach_docs look like it had linked the documents to nothing.
        skipped = "document links"
        if refresh_attachments:
            skipped = "document links and attachment refresh"
        warnings.append(
            f"Skipped {skipped}: they require project_uid, which get_progress "
            f"did not return for this project."
        )
    else:
        # Documents linked to this task when it was added
        context["linked_docs"] = await _get_linked_documents(
            prismind=prismind,
            utid=utid,
            project=project,
            user=effective_user,
        )

        # Refresh file attachments if enabled
        if refresh_attachments:
            attachment_status = await _refresh_task_attachments(
                settings=settings,
                prismind=prismind,
                utid=utid,
                project=project,
                user=effective_user,
            )

            # Add warnings for deleted files
            if attachment_status.get("deleted"):
                for deleted in attachment_status["deleted"]:
                    warnings.append(
                        f"Attached file was deleted: {deleted.get('file_name', 'unknown')}"
                    )

            # Log updated files
            if attachment_status.get("updated"):
                logger.info(
                    "Refreshed attachments",
                    updated_count=len(attachment_status["updated"]),
                    task_id=task_id,
                )

    return {
        "success": True,
        "task_id": task_id,
        "task": target_task,
        "context": context,
        "attachment_status": attachment_status,
        "warnings": warnings,
        "message": result.get("message", f"Task {task_id} started"),
    }


async def _complete_task_unlocked(
    settings: Settings,
    task_id: str,
    phase: str = "",
    notes: str = "",
    learnings: str = "",
    project: str = "",
    user: str = "",
) -> dict[str, Any]:
    """Complete a task with knowledge recording.

    Args:
        settings: Application settings
        task_id: Task ID to complete
        phase: Phase name (specify if task_id exists in multiple phases)
        notes: Completion notes
        learnings: Learnings to record as knowledge
        project: Project ID
        user: User identifier for multi-user support

    Returns:
        Dict with completion info and unblocked tasks
    """
    # Auto-detect user if not specified
    effective_user = user or get_current_user()

    prismind = PrismindAdapter(
        sse_url=settings.prismind_url,
        timeout=settings.prismind_timeout,
    )

    # Get current progress
    try:
        progress = await prismind.get_progress(project=project, user=effective_user)
        all_tasks = _extract_tasks_from_progress(progress)
    except Exception as e:
        logger.error("Failed to get progress", error=str(e))
        return {
            "success": False,
            "error": f"Failed to get task info: {e}",
        }

    # Find target task (consider phase if specified)
    target_task = None
    matching_tasks = []
    for task in all_tasks:
        if task.get("task_id") == task_id:
            if phase and task.get("phase") != phase:
                continue
            matching_tasks.append(task)

    if not matching_tasks:
        return {
            "success": False,
            "error": f"Task {task_id} not found" + (f" in phase {phase}" if phase else ""),
        }

    if len(matching_tasks) > 1:
        phases = [t.get("phase") for t in matching_tasks]
        return {
            "success": False,
            "error": f"Task {task_id} is ambiguous (exists in phases: {phases}). Specify phase parameter.",
        }

    target_task = matching_tasks[0]

    # Complete the task (pass phase to avoid ambiguity)
    task_phase = target_task.get("phase", "")
    try:
        result = await prismind.complete_task(
            task_id=task_id,
            phase=task_phase,
            project=project,
            notes=notes,
            user=effective_user,
        )
    except Exception as e:
        logger.error("Failed to complete task", error=str(e))
        return {
            "success": False,
            "error": f"Failed to complete task: {e}",
        }

    # Record learnings as knowledge
    if learnings:
        try:
            task_name = target_task.get("name", "")
            phase = target_task.get("phase", "")

            knowledge_content = (
                f"Task {task_id} ({task_name}) completed.\n\n"
                f"Learnings:\n{learnings}"
            )
            if notes:
                knowledge_content += f"\n\nNotes:\n{notes}"

            await prismind.add_knowledge(
                content=knowledge_content,
                category="task_completion",
                project=project,
                tags=[task_id, phase, "completed"],
                source=f"task:{task_id}:completion",
                user=effective_user,
            )
        except Exception as e:
            logger.warning("Failed to record learnings", error=str(e))

    # Find unblocked tasks
    unblocked_tasks = _find_tasks_blocked_by(all_tasks, task_id)

    # Check which are now fully unblocked
    completed_ids = {
        t.get("task_id")
        for t in all_tasks
        if t.get("status") == "completed"
    }
    completed_ids.add(task_id)  # Include just-completed task

    newly_unblocked = []
    for task in unblocked_tasks:
        blocked_by = task.get("blocked_by", [])
        if all(dep in completed_ids for dep in blocked_by):
            newly_unblocked.append(task)

    # Find next recommended task
    # Update all_tasks with new completion status
    for task in all_tasks:
        if task.get("task_id") == task_id:
            task["status"] = "completed"
            break

    recommended = _find_recommended_task(all_tasks)

    return {
        "success": True,
        "task_id": task_id,
        "task": target_task,
        "newly_unblocked": newly_unblocked,
        "recommended_next": recommended,
        "message": result.get("message", f"Task {task_id} completed"),
    }


async def block_task_impl(
    settings: Settings,
    task_id: str,
    reason: str,
    phase: str = "",
    blocked_by: list[str] | None = None,
    project: str = "",
    user: str = "",
) -> dict[str, Any]:
    """Block task under the task write lock; see ``_block_task_unlocked``."""
    async with _get_task_write_lock():
        return await _block_task_unlocked(
            settings=settings,
            task_id=task_id,
            reason=reason,
            phase=phase,
            blocked_by=blocked_by,
            project=project,
            user=user,
        )


async def _block_task_unlocked(
    settings: Settings,
    task_id: str,
    reason: str,
    phase: str = "",
    blocked_by: list[str] | None = None,
    project: str = "",
    user: str = "",
) -> dict[str, Any]:
    """Block a task with reason recording.

    Args:
        settings: Application settings
        task_id: Task ID to block
        reason: Reason for blocking
        phase: Phase name (specify if task_id exists in multiple phases)
        blocked_by: Task IDs causing the block
        project: Project ID
        user: User identifier for multi-user support

    Returns:
        Dict with block info and impact analysis
    """
    # Auto-detect user if not specified
    effective_user = user or get_current_user()

    prismind = PrismindAdapter(
        sse_url=settings.prismind_url,
        timeout=settings.prismind_timeout,
    )

    # Get current progress
    try:
        progress = await prismind.get_progress(project=project, user=effective_user)
        all_tasks = _extract_tasks_from_progress(progress)
    except Exception as e:
        logger.error("Failed to get progress", error=str(e))
        return {
            "success": False,
            "error": f"Failed to get task info: {e}",
        }

    # Find target task (consider phase if specified)
    target_task = None
    matching_tasks = []
    for task in all_tasks:
        if task.get("task_id") == task_id:
            if phase and task.get("phase") != phase:
                continue
            matching_tasks.append(task)

    if not matching_tasks:
        return {
            "success": False,
            "error": f"Task {task_id} not found" + (f" in phase {phase}" if phase else ""),
        }

    if len(matching_tasks) > 1:
        phases = [t.get("phase") for t in matching_tasks]
        return {
            "success": False,
            "error": f"Task {task_id} is ambiguous (exists in phases: {phases}). Specify phase parameter.",
        }

    target_task = matching_tasks[0]

    # Block the task (pass phase to avoid ambiguity)
    task_phase = target_task.get("phase", "")
    try:
        result = await prismind.block_task(
            task_id=task_id,
            reason=reason,
            phase=task_phase,
            project=project,
            user=effective_user,
        )
    except Exception as e:
        logger.error("Failed to block task", error=str(e))
        return {
            "success": False,
            "error": f"Failed to block task: {e}",
        }

    # Record blocker as knowledge
    try:
        task_name = target_task.get("name", "")
        phase = target_task.get("phase", "")

        knowledge_content = (
            f"Task {task_id} ({task_name}) blocked.\n\n"
            f"Reason: {reason}"
        )
        if blocked_by:
            knowledge_content += f"\n\nBlocked by: {', '.join(blocked_by)}"

        await prismind.add_knowledge(
            content=knowledge_content,
            category="blocker",
            project=project,
            tags=[task_id, phase, "blocked"],
            source=f"task:{task_id}:blocked",
            user=effective_user,
        )
    except Exception as e:
        logger.warning("Failed to record blocker", error=str(e))

    # Analyze impact - find tasks that depend on this blocked task
    impacted_tasks = _find_tasks_blocked_by(all_tasks, task_id)

    # Find cascade impact (tasks blocked by impacted tasks)
    cascade_impact: list[dict[str, Any]] = []
    checked = {task_id}
    to_check = [t.get("task_id") for t in impacted_tasks]

    while to_check:
        check_id = to_check.pop(0)
        if check_id in checked:
            continue
        checked.add(check_id)

        downstream = _find_tasks_blocked_by(all_tasks, check_id)
        for task in downstream:
            if task.get("task_id") not in checked:
                cascade_impact.append(task)
                to_check.append(task.get("task_id"))

    return {
        "success": True,
        "task_id": task_id,
        "task": target_task,
        "reason": reason,
        "directly_impacted": impacted_tasks,
        "cascade_impact": cascade_impact,
        "total_impacted": len(impacted_tasks) + len(cascade_impact),
        "message": result.get("message", f"Task {task_id} blocked"),
    }


async def _resolve_linked_docs_for_task(
    prismind: PrismindAdapter,
    task_id: str,
    phase: str,
    project: str,
    user: str,
) -> list[dict[str, Any]]:
    """Resolve a task's UTID, then read its document links.

    get_task talks to Prismind's get_task, which does not carry the
    project id, so the id has to be fetched separately before a UTID can
    be built. Returns [] when the id or the phase is unavailable -- a
    task with no resolvable UTID has no links by definition.
    """
    if not phase:
        return []

    project_uid = await get_project_uid(project, prismind, user)
    if not project_uid:
        logger.warning(
            "Cannot resolve document links without project_uid",
            project=project,
            task_id=task_id,
        )
        return []

    return await _get_linked_documents(
        prismind=prismind,
        utid=generate_utid(project_uid, phase, task_id),
        project=project,
        user=user,
    )


async def get_task_impl(
    settings: Settings,
    task_id: str,
    phase: str = "",
    project: str = "",
    include_related_knowledge: bool = False,
    include_linked_docs: bool = True,
    user: str = "",
) -> dict[str, Any]:
    """Get a single task by ID with its linked documents.

    Note that include_related_knowledge and include_linked_docs answer
    different questions. The former is a semantic search over the task's
    name and notes -- whatever happens to read as similar. The latter is
    an exact lookup of the documents attach_docs was told to link, which
    is the only way to get those back out.

    Args:
        settings: Application settings
        task_id: Task ID to retrieve
        phase: Phase name (specify if task_id exists in multiple phases)
        project: Project ID
        include_related_knowledge: Include semantically similar knowledge
        include_linked_docs: Include documents linked via attach_docs.
            Costs one extra Prismind round-trip to resolve the project id;
            pass False on hot paths that do not need them.
        user: User identifier for multi-user support

    Returns:
        Dict with task details, linked documents, and optional related knowledge
    """
    effective_user = user or get_current_user()

    prismind = PrismindAdapter(
        sse_url=settings.prismind_url,
        timeout=settings.prismind_timeout,
    )

    # Get task from Prismind
    try:
        raw_result = await prismind.call(
            "get_task",
            task_id=task_id,
            phase=phase,
            project=project,
            user=effective_user,
        )
        result = _parse_json_result(raw_result)
    except Exception as e:
        logger.error("Failed to get task", error=str(e))
        return {
            "success": False,
            "error": f"Failed to get task: {e}",
        }

    if not result.get("success"):
        return result

    response = {
        "success": True,
        "task": result.get("task"),
        "phase": result.get("phase"),
        "project": result.get("project"),
        "message": result.get("message"),
    }

    # Read back the documents attach_docs linked to this task
    if include_linked_docs:
        response["linked_docs"] = await _resolve_linked_docs_for_task(
            prismind=prismind,
            task_id=task_id,
            phase=result.get("phase") or phase,
            project=project,
            user=effective_user,
        )

    # Get related knowledge if requested
    if include_related_knowledge:
        try:
            task = result.get("task") or {}
            task_name = task.get("name", "") if isinstance(task, dict) else ""
            task_notes = task.get("notes", "") if isinstance(task, dict) else ""
            search_query = f"{task_name} {task_notes}"[:200]

            related = await prismind.search_knowledge(
                query=search_query,
                project=project,
                limit=5,
                user=effective_user,
            )
            response["related_knowledge"] = related
        except Exception as e:
            logger.warning("Failed to get related knowledge", error=str(e))
            response["related_knowledge"] = []

    return response


async def delete_task_impl(
    settings: Settings,
    task_id: str,
    phase: str = "",
    project: str = "",
    check_dependencies: bool = True,
    cascade_unblock: bool = True,
    user: str = "",
) -> dict[str, Any]:
    """Delete task under the task write lock; see ``_delete_task_unlocked``."""
    async with _get_task_write_lock():
        return await _delete_task_unlocked(
            settings=settings,
            task_id=task_id,
            phase=phase,
            project=project,
            check_dependencies=check_dependencies,
            cascade_unblock=cascade_unblock,
            user=user,
        )


async def _delete_task_unlocked(
    settings: Settings,
    task_id: str,
    phase: str = "",
    project: str = "",
    check_dependencies: bool = True,
    cascade_unblock: bool = True,
    user: str = "",
) -> dict[str, Any]:
    """Delete a task with dependency impact analysis.

    Args:
        settings: Application settings
        task_id: Task ID to delete
        phase: Phase name (specify if task_id exists in multiple phases)
        project: Project ID
        check_dependencies: Check and warn about dependent tasks
        cascade_unblock: Automatically remove from blocked_by lists
        user: User identifier for multi-user support

    Returns:
        Dict with deletion result and impact info
    """
    effective_user = user or get_current_user()

    prismind = PrismindAdapter(
        sse_url=settings.prismind_url,
        timeout=settings.prismind_timeout,
    )

    # Get current progress for impact analysis
    if check_dependencies:
        try:
            progress = await prismind.get_progress(project=project, user=effective_user)
            all_tasks = _extract_tasks_from_progress(progress)
            impacted_tasks = _find_tasks_blocked_by(all_tasks, task_id)

            if impacted_tasks and not cascade_unblock:
                return {
                    "success": False,
                    "error": f"Task {task_id} has dependent tasks",
                    "impacted_tasks": impacted_tasks,
                    "hint": "Use cascade_unblock=True to automatically update dependent tasks",
                }
        except Exception as e:
            logger.warning("Failed to check dependencies", error=str(e))

    # Delete task via Prismind
    try:
        raw_result = await prismind.call(
            "delete_task",
            task_id=task_id,
            phase=phase,
            project=project,
            user=effective_user,
        )
        result = _parse_json_result(raw_result)
    except Exception as e:
        logger.error("Failed to delete task", error=str(e))
        return {
            "success": False,
            "error": f"Failed to delete task: {e}",
        }

    return {
        "success": result.get("success", False),
        "task_id": result.get("task_id"),
        "phase": result.get("phase"),
        "project": result.get("project"),
        "dependent_tasks_updated": result.get("dependent_tasks_updated", []),
        "message": result.get("message"),
    }


async def _update_task_unlocked(
    settings: Settings,
    task_id: str,
    phase: str = "",
    name: str | None = None,
    description: str | None = None,
    status: str | None = None,
    priority: str | None = None,
    category: str | None = None,
    blocked_by: list[str] | None = None,
    blockers: list[str] | None = None,
    new_phase: str | None = None,
    project: str = "",
    user: str = "",
) -> dict[str, Any]:
    """Update a task with any combination of fields.

    Args:
        settings: Application settings
        task_id: Task ID to update
        phase: Current phase name (specify if task_id exists in multiple phases)
        name: New task name
        description: New description (stored in notes)
        status: New status (not_started/in_progress/completed/blocked)
        priority: New priority (high/medium/low)
        category: New category
        blocked_by: New blocked_by list
        blockers: New blockers list
        new_phase: Target phase for moving the task
        project: Project ID
        user: User identifier for multi-user support

    Returns:
        Dict with update result including phase move info
    """
    effective_user = user or get_current_user()

    prismind = PrismindAdapter(
        sse_url=settings.prismind_url,
        timeout=settings.prismind_timeout,
    )

    # Validate blocked_by if provided
    if blocked_by:
        try:
            progress = await prismind.get_progress(project=project, user=effective_user)
            all_tasks = _extract_tasks_from_progress(progress)
            existing_ids = {t.get("task_id") for t in all_tasks}

            invalid_deps = [dep for dep in blocked_by if dep not in existing_ids]
            if invalid_deps:
                return {
                    "success": False,
                    "error": f"Invalid blocked_by task IDs: {invalid_deps}",
                    "existing_task_ids": list(existing_ids),
                }
        except Exception as e:
            logger.warning("Failed to validate dependencies", error=str(e))

    # Update task via Prismind. Drop None-valued optional fields so the
    # MCP-layer JSON schema validator on Prismind's side (which declares
    # these as plain `string`/`array`, not nullable) doesn't reject the
    # call before our tool handler runs.
    update_args: dict[str, Any] = {
        "task_id": task_id,
        "phase": phase,
        "project": project,
        "user": effective_user,
    }
    optional_args = {
        "name": name,
        "description": description,
        "status": status,
        "priority": priority,
        "category": category,
        "blocked_by": blocked_by,
        "blockers": blockers,
        "new_phase": new_phase,
    }
    for key, value in optional_args.items():
        if value is not None:
            update_args[key] = value

    try:
        raw_result = await prismind.call("update_task", **update_args)
        result = _parse_json_result(raw_result)
    except Exception as e:
        logger.error("Failed to update task", error=str(e))
        return {
            "success": False,
            "error": f"Failed to update task: {e}",
        }

    return {
        "success": result.get("success", False),
        "task_id": result.get("task_id"),
        "project": result.get("project"),
        "updated_fields": result.get("updated_fields", []),
        "phase_moved": result.get("phase_moved", False),
        "old_phase": result.get("old_phase", ""),
        "new_phase": result.get("new_phase", ""),
        "message": result.get("message"),
        "error": result.get("error"),
    }


async def complete_task_impl(
    settings: Settings,
    task_id: str,
    phase: str = "",
    notes: str = "",
    learnings: str = "",
    project: str = "",
    user: str = "",
    auto_unblock: bool = False,
) -> dict[str, Any]:
    """Complete a task under the task write lock; optionally release dependents.

    With ``auto_unblock=True`` and an explicit ``project``, the completed
    task's id is removed from the ``blocked_by`` of the tasks that list it,
    inside the same lock (P-4). status is never changed. The completion
    result and the release result are reported separately: a release that
    fails does not turn a successful completion into a failure, and
    ``release_satisfied_dependencies`` is the retry entry point.

    ``auto_unblock=True`` with ``project=""`` completes the task and skips
    the release, reporting ``unblock_skipped`` (Obj-3-1).
    """
    async with _get_task_write_lock():
        result = await _complete_task_unlocked(
            settings=settings,
            task_id=task_id,
            phase=phase,
            notes=notes,
            learnings=learnings,
            project=project,
            user=user,
        )
        if not auto_unblock or not result.get("success"):
            return result
        if not project:
            result["unblock_skipped"] = "project is required for auto_unblock"
            return result

        effective_user = user or get_current_user()
        prismind = PrismindAdapter(
            sse_url=settings.prismind_url,
            timeout=settings.prismind_timeout,
        )
        try:
            progress = await prismind.get_progress(project=project, user=effective_user)
            all_tasks = _extract_tasks_from_progress(progress)
        except Exception as e:
            result["unblock"] = {
                "success": False,
                "error": f"Failed to re-read progress for release: {e}",
                "released": [],
                "failed": [],
                "dependencies_satisfied_but_blocked": [],
            }
            return result
        result["unblock"] = await _release_satisfied_dependencies_locked(
            settings=settings,
            all_tasks=all_tasks,
            project=project,
            user=effective_user,
            scope_task_id=task_id,
        )
        return result


async def update_task_impl(
    settings: Settings,
    task_id: str,
    phase: str = "",
    name: str | None = None,
    description: str | None = None,
    status: str | None = None,
    priority: str | None = None,
    category: str | None = None,
    blocked_by: list[str] | None = None,
    blockers: list[str] | None = None,
    new_phase: str | None = None,
    project: str = "",
    user: str = "",
    expected_status: str | None = None,
    expected_notes_sha256: str | None = None,
) -> dict[str, Any]:
    """Update a task under the task write lock, optionally conditionally (P-1).

    With neither ``expected_*`` given, this is the unconditional update it
    always was (``project=""`` still means the current project).

    With either given, ``project`` must be explicit; the task is read with
    that project id, compared, and written with the same id. A mismatch
    writes nothing and returns ``conflict: true`` with the current values.
    ``expected_notes_sha256`` is the hex SHA-256 of the notes as UTF-8
    (see ``_notes_sha256``).
    """
    async with _get_task_write_lock():
        conditional = expected_status is not None or expected_notes_sha256 is not None
        if conditional:
            if not project:
                return {
                    "success": False,
                    "error": "project is required for conditional update",
                }
            effective_user = user or get_current_user()
            prismind = PrismindAdapter(
                sse_url=settings.prismind_url,
                timeout=settings.prismind_timeout,
            )
            try:
                progress = await prismind.get_progress(project=project, user=effective_user)
                all_tasks = _extract_tasks_from_progress(progress)
            except Exception as e:
                return {
                    "success": False,
                    "error": f"Failed to read task for conditional update: {e}",
                }
            current_task, error = _find_unique_task(all_tasks, task_id, phase)
            if current_task is None:
                return {"success": False, "error": error}
            current = {
                "status": current_task.get("status", ""),
                "notes_sha256": _notes_sha256(current_task.get("notes")),
            }
            if (
                (expected_status is not None and current["status"] != expected_status)
                or (
                    expected_notes_sha256 is not None
                    and current["notes_sha256"] != expected_notes_sha256
                )
            ):
                return {
                    "success": False,
                    "conflict": True,
                    "task_id": task_id,
                    "project": project,
                    "current": current,
                    "error": "task changed since the expected values were read",
                }
            phase = current_task.get("phase", phase)

        return await _update_task_unlocked(
            settings=settings,
            task_id=task_id,
            phase=phase,
            name=name,
            description=description,
            status=status,
            priority=priority,
            category=category,
            blocked_by=blocked_by,
            blockers=blockers,
            new_phase=new_phase,
            project=project,
            user=user,
        )


async def append_task_notes_impl(
    settings: Settings,
    task_id: str,
    text: str,
    project: str,
    phase: str = "",
    separator: str = "\n",
    expected_status: str | None = None,
    user: str = "",
) -> dict[str, Any]:
    """Append ``text`` to a task's notes in one locked read-join-write (P-2).

    Inside the task write lock: read the notes as ``old``, write
    ``expected = old + separator + text`` (just ``text`` when ``old`` is
    empty), re-read, and report ``success: true`` only when the re-read
    notes equal ``expected`` in full. ``notes_sha256`` is the SHA-256 of
    ``expected`` as UTF-8. ``project`` must be explicit and the same id is
    used for the read, the write and the re-read (Obj-3-1).

    Guarantee: the re-read is what was visible at that moment. A writer
    outside this process that overwrites the notes afterwards is not
    detected (P-3).
    """
    if not project:
        return {"success": False, "error": "project is required for append_task_notes"}
    if not text:
        return {"success": False, "error": "text must not be empty"}

    effective_user = user or get_current_user()
    prismind = PrismindAdapter(
        sse_url=settings.prismind_url,
        timeout=settings.prismind_timeout,
    )
    async with _get_task_write_lock():
        try:
            progress = await prismind.get_progress(project=project, user=effective_user)
            all_tasks = _extract_tasks_from_progress(progress)
        except Exception as e:
            return {"success": False, "error": f"Failed to read task notes: {e}"}
        current_task, error = _find_unique_task(all_tasks, task_id, phase)
        if current_task is None:
            return {"success": False, "error": error}
        if expected_status is not None and current_task.get("status", "") != expected_status:
            return {
                "success": False,
                "conflict": True,
                "task_id": task_id,
                "project": project,
                "current": {
                    "status": current_task.get("status", ""),
                    "notes_sha256": _notes_sha256(current_task.get("notes")),
                },
                "error": "task status differs from expected_status",
            }

        task_phase = current_task.get("phase", "")
        old = current_task.get("notes") or ""
        expected = f"{old}{separator}{text}" if old else text

        write = await _update_task_unlocked(
            settings=settings,
            task_id=task_id,
            phase=task_phase,
            description=expected,
            project=project,
            user=effective_user,
        )
        if not write.get("success"):
            return {
                "success": False,
                "task_id": task_id,
                "project": project,
                "error": write.get("error") or write.get("message") or "update_task failed",
            }

        try:
            verify = await prismind.get_progress(project=project, user=effective_user)
            verify_task, verify_error = _find_unique_task(
                _extract_tasks_from_progress(verify), task_id, task_phase
            )
        except Exception as e:
            verify_task, verify_error = None, f"Failed to re-read task notes: {e}"
        if verify_task is None:
            return {
                "success": False,
                "task_id": task_id,
                "project": project,
                "error": f"write not confirmed: {verify_error}",
            }
        observed = verify_task.get("notes") or ""
        if observed != expected:
            return {
                "success": False,
                "task_id": task_id,
                "project": project,
                "error": "write not confirmed: re-read notes differ from the value written",
                "observed_notes_sha256": _notes_sha256(observed),
                "expected_notes_sha256": _notes_sha256(expected),
            }
        return {
            "success": True,
            "task_id": task_id,
            "phase": task_phase,
            "project": project,
            "notes_sha256": _notes_sha256(expected),
        }


async def _release_satisfied_dependencies_locked(
    settings: Settings,
    all_tasks: list[dict[str, Any]],
    project: str,
    user: str,
    scope_task_id: str | None = None,
) -> dict[str, Any]:
    """Remove completed ids from ``blocked_by``. Caller MUST hold the task write lock.

    Takes no lock itself, so ``complete_task_impl`` can call it from inside
    the lock it already holds (Obj-2-2); ``release_satisfied_dependencies_impl``
    is the public entry point that takes the lock.

    For every task whose ``blocked_by`` lists a completed task (only the
    ``scope_task_id`` when given), write ``blocked_by`` without the
    completed ids. status is never changed (Obj-1-5): tasks touched here
    whose ``blocked_by`` is now empty but whose status is ``blocked`` are
    listed in ``dependencies_satisfied_but_blocked``. A task with nothing
    to remove is not written, so calling this again is safe.
    """
    completed_ids = {
        t.get("task_id") for t in all_tasks if t.get("status") == "completed"
    }
    if scope_task_id is not None:
        removable = {scope_task_id} & completed_ids
    else:
        removable = completed_ids

    released: list[dict[str, Any]] = []
    failed: list[dict[str, Any]] = []
    satisfied_but_blocked: list[str] = []
    for t in all_tasks:
        blocked_by = [d for d in (t.get("blocked_by") or []) if d]
        removed = [d for d in blocked_by if d in removable]
        if not removed:
            continue
        remaining = [d for d in blocked_by if d not in removable]
        tid = t.get("task_id", "")
        try:
            write = await _update_task_unlocked(
                settings=settings,
                task_id=tid,
                phase=t.get("phase", ""),
                blocked_by=remaining,
                project=project,
                user=user,
            )
        except Exception as e:  # defensive: the unlocked update already catches
            write = {"success": False, "error": str(e)}
        if not write.get("success"):
            failed.append({
                "task_id": tid,
                "phase": t.get("phase", ""),
                "error": write.get("error") or write.get("message") or "update_task failed",
            })
            continue
        released.append({
            "task_id": tid,
            "phase": t.get("phase", ""),
            "removed": removed,
            "remaining": remaining,
        })
        if not remaining and t.get("status") == "blocked":
            satisfied_but_blocked.append(tid)

    return {
        "success": not failed,
        "released": released,
        "failed": failed,
        "dependencies_satisfied_but_blocked": satisfied_but_blocked,
    }


async def release_satisfied_dependencies_impl(
    settings: Settings,
    project: str,
    task_id: str | None = None,
    user: str = "",
) -> dict[str, Any]:
    """Public, repeatable release of satisfied dependencies (P-4 retry entry).

    Takes the task write lock, reads the project with the explicit
    ``project`` id, and removes completed ids from ``blocked_by`` (only
    ``task_id`` when given). status is never changed.
    """
    if not project:
        return {
            "success": False,
            "error": "project is required for release_satisfied_dependencies",
        }
    effective_user = user or get_current_user()
    prismind = PrismindAdapter(
        sse_url=settings.prismind_url,
        timeout=settings.prismind_timeout,
    )
    async with _get_task_write_lock():
        try:
            progress = await prismind.get_progress(project=project, user=effective_user)
            all_tasks = _extract_tasks_from_progress(progress)
        except Exception as e:
            return {"success": False, "error": f"Failed to get progress: {e}"}
        result = await _release_satisfied_dependencies_locked(
            settings=settings,
            all_tasks=all_tasks,
            project=project,
            user=effective_user,
            scope_task_id=task_id or None,
        )
    result["project"] = project
    return result


# === Shortcut/Convenience Functions ===


async def move_task_to_phase_impl(
    settings: Settings,
    task_id: str,
    from_phase: str,
    to_phase: str,
    project: str = "",
    user: str = "",
) -> dict[str, Any]:
    """Move a task from one phase to another.

    Shortcut for update_task with new_phase.

    Args:
        settings: Application settings
        task_id: Task ID to move
        from_phase: Current phase name
        to_phase: Target phase name
        project: Project ID
        user: User identifier

    Returns:
        Dict with move result
    """
    return await update_task_impl(
        settings=settings,
        task_id=task_id,
        phase=from_phase,
        new_phase=to_phase,
        project=project,
        user=user,
    )


async def set_task_priority_impl(
    settings: Settings,
    task_id: str,
    priority: str,
    phase: str = "",
    project: str = "",
    user: str = "",
) -> dict[str, Any]:
    """Set task priority.

    Shortcut for update_task with priority.

    Args:
        settings: Application settings
        task_id: Task ID
        priority: New priority (high/medium/low)
        phase: Phase name (if needed)
        project: Project ID
        user: User identifier

    Returns:
        Dict with update result
    """
    valid_priorities = ["high", "medium", "low"]
    if priority not in valid_priorities:
        return {
            "success": False,
            "error": f"Invalid priority. Valid values: {valid_priorities}",
        }

    return await update_task_impl(
        settings=settings,
        task_id=task_id,
        phase=phase,
        priority=priority,
        project=project,
        user=user,
    )


async def set_task_blockers_impl(
    settings: Settings,
    task_id: str,
    blocked_by: list[str],
    phase: str = "",
    project: str = "",
    validate: bool = True,
    user: str = "",
) -> dict[str, Any]:
    """Set task dependencies (blocked_by).

    Shortcut for update_task with blocked_by.

    Args:
        settings: Application settings
        task_id: Task ID
        blocked_by: List of task IDs this depends on
        phase: Phase name (if needed)
        project: Project ID
        validate: Validate that blocked_by IDs exist
        user: User identifier

    Returns:
        Dict with update result
    """
    # update_task_impl already validates blocked_by; the outer validation
    # here would be a redundant get_progress round-trip. The `validate`
    # parameter is kept for backward compatibility but is now a no-op
    # because the inner validation always runs.
    _ = validate

    return await update_task_impl(
        settings=settings,
        task_id=task_id,
        phase=phase,
        blocked_by=blocked_by,
        project=project,
        user=user,
    )


async def detect_task_duplicates_impl(
    settings: Settings,
    project: str = "",
    user: str = "",
) -> dict[str, Any]:
    """Find task_ids that occur more than once in a project.

    Walks every phase in get_progress and reports:
    - within_phase_duplicates: same task_id appearing more than once in
      the same phase (most concerning — a true id collision)
    - cross_phase_repeats: same task_id appearing in multiple phases
      (less concerning if phase scopes the id, but still ambiguous for
      tools that use task_id as a primary key)

    Args:
        settings: Application settings
        project: Project ID (empty for current)
        user: User identifier (auto-detected if empty)

    Returns:
        Dict with per-phase counts, cross-phase repeats, top-N
        globally-repeated ids, and a total redundancy score.
    """
    effective_user = user or get_current_user()

    prismind = PrismindAdapter(
        sse_url=settings.prismind_url,
        timeout=settings.prismind_timeout,
    )

    try:
        progress = await prismind.get_progress(project=project, user=effective_user)
    except Exception as e:
        logger.error("Failed to get progress for duplicate detection", error=str(e))
        return {
            "success": False,
            "error": f"Failed to get progress: {e}",
        }

    all_tasks = _extract_tasks_from_progress(progress)
    total_tasks = len(all_tasks)

    per_phase_counts: dict[str, Counter[str]] = defaultdict(Counter)
    global_counts: Counter[str] = Counter()
    by_id_phases: dict[str, list[str]] = defaultdict(list)

    for task in all_tasks:
        tid = task.get("task_id", "")
        ph = task.get("phase", "")
        per_phase_counts[ph][tid] += 1
        global_counts[tid] += 1
        by_id_phases[tid].append(ph)

    within_phase: list[dict[str, Any]] = []
    redundant_count = 0
    for ph, counts in per_phase_counts.items():
        for tid, n in counts.items():
            if n > 1:
                names = [
                    t.get("name", "")
                    for t in all_tasks
                    if t.get("task_id") == tid and t.get("phase") == ph
                ]
                within_phase.append({
                    "task_id": tid,
                    "phase": ph,
                    "count": n,
                    "names": names,
                })
                redundant_count += n - 1

    cross_phase: list[dict[str, Any]] = []
    for tid, phases_list in by_id_phases.items():
        unique_phases = sorted(set(phases_list))
        if len(unique_phases) > 1:
            cross_phase.append({
                "task_id": tid,
                "occurrences": len(phases_list),
                "phases": unique_phases,
            })

    top_repeated = [
        {"task_id": tid, "count": n}
        for tid, n in global_counts.most_common(10)
        if n > 1
    ]

    return {
        "success": True,
        "project": progress.get("project") or project,
        "total_tasks": total_tasks,
        "distinct_task_ids": len(global_counts),
        "redundant_count": redundant_count,
        "within_phase_duplicates": sorted(
            within_phase, key=lambda d: -d["count"]
        ),
        "cross_phase_repeats": sorted(
            cross_phase, key=lambda d: -d["occurrences"]
        ),
        "top_repeated_globally": top_repeated,
    }


def register_tools(mcp: FastMCP, settings: Settings) -> None:
    """Register task management tools with the MCP server.

    Args:
        mcp: FastMCP server instance
        settings: Application settings
    """
    global _settings
    _settings = settings

    @mcp.tool()
    async def add_task(
        name: str,
        description: str = "",
        phase: str = "",
        priority: str = "medium",
        category: str = "",
        blocked_by: list[str] | None = None,
        attach_files: list[str] | None = None,
        attach_docs: list[str] | None = None,
        project: str = "",
        user: str = "",
    ) -> dict[str, Any]:
        """Add a new task with automatic ID generation, UTID, and file attachments.

        USE THIS WHEN: Adding a new task to the project backlog.
        This tool:
        - Auto-generates task ID (T01, T02, etc.)
        - Generates UTID for global task identification
        - Checks for duplicate/similar tasks
        - Validates dependency task IDs
        - Attaches source files (summarizes and stores in RAG)
        - Links existing documents
        - Records task info as searchable knowledge

        Args:
            name: Task name (required)
            description: Detailed description
            phase: Phase name (empty for current phase)
            priority: Priority level (high/medium/low)
            category: Category (bug/feature/refactor/design/test)
            blocked_by: Task IDs this depends on
            attach_files: File paths to attach (will be summarized and stored in RAG)
            attach_docs: Existing document IDs to link to this task
            project: Project ID (empty for current)
            user: User identifier for multi-user support (auto-detected if empty)

        Returns:
            Dict with task_id, utid, attached_files, linked_docs, warnings, and status
        """
        if _settings is None:
            raise RuntimeError("Settings not initialized")

        return await add_task_impl(
            settings=_settings,
            name=name,
            description=description,
            phase=phase,
            priority=priority,
            category=category,
            blocked_by=blocked_by,
            attach_files=attach_files,
            attach_docs=attach_docs,
            project=project,
            user=user,
        )

    @mcp.tool()
    async def list_tasks(
        phase: str = "",
        status: str = "",
        priority: str = "",
        project: str = "",
        include_blocked: bool = True,
        user: str = "",
    ) -> dict[str, Any]:
        """List tasks with smart sorting and recommendations.

        USE THIS WHEN: Reviewing project tasks or deciding what to work on next.
        This tool:
        - Sorts by priority and blocked status
        - Recommends next task to work on
        - Provides task statistics

        Args:
            phase: Filter by phase
            status: Filter by status (not_started/in_progress/completed/blocked)
            priority: Filter by priority (high/medium/low)
            project: Project ID (empty for current)
            include_blocked: Include blocked tasks in results
            user: User identifier for multi-user support (auto-detected if empty)

        Returns:
            Dict with sorted tasks, recommended task, and stats
        """
        if _settings is None:
            raise RuntimeError("Settings not initialized")

        return await list_tasks_impl(
            settings=_settings,
            phase=phase,
            status=status,
            priority=priority,
            project=project,
            include_blocked=include_blocked,
            user=user,
        )

    @mcp.tool()
    async def start_task(
        task_id: str,
        phase: str,
        project: str = "",
        force: bool = False,
        refresh_attachments: bool = True,
        user: str = "",
    ) -> dict[str, Any]:
        """Start a task with dependency validation, context retrieval, and attachment refresh.

        USE THIS WHEN: Beginning work on a task.
        This tool:
        - Checks if dependencies are completed
        - Retrieves related knowledge and context
        - Gets completion notes from dependency tasks
        - Refreshes file attachments (detects changes, re-summarizes if needed)

        Args:
            task_id: Task ID to start (required)
            phase: Phase name (required; pass empty string to auto-resolve when task_id is unique across all phases)
            project: Project ID (empty for current)
            force: Start even if dependencies incomplete
            refresh_attachments: If True, check and refresh changed file attachments
            user: User identifier for multi-user support (auto-detected if empty)

        Returns:
            Dict with task info, related context, attachment_status, and warnings
        """
        if _settings is None:
            raise RuntimeError("Settings not initialized")

        return await start_task_impl(
            settings=_settings,
            task_id=task_id,
            phase=phase,
            project=project,
            force=force,
            refresh_attachments=refresh_attachments,
            user=user,
        )

    @mcp.tool()
    async def complete_task(
        task_id: str,
        phase: str,
        notes: str = "",
        learnings: str = "",
        project: str = "",
        user: str = "",
        auto_unblock: bool = False,
    ) -> dict[str, Any]:
        """Complete a task with knowledge recording.

        USE THIS WHEN: Finishing work on a task.
        This tool:
        - Marks task as completed
        - Records learnings as searchable knowledge
        - Identifies newly unblocked tasks
        - Recommends next task to work on

        Args:
            task_id: Task ID to complete (required)
            phase: Phase name (required; pass empty string to auto-resolve when task_id is unique across all phases)
            notes: Completion notes
            learnings: Key learnings to record as knowledge
            project: Project ID (empty for current; auto_unblock needs it explicit)
            user: User identifier for multi-user support (auto-detected if empty)
            auto_unblock: Also remove this task's id from dependents' blocked_by
                (status is not changed). Default False. With project="" the
                release is skipped and reported as unblock_skipped.

        Returns:
            Dict with completion status, unblocked tasks, and next recommendation
        """
        if _settings is None:
            raise RuntimeError("Settings not initialized")

        return await complete_task_impl(
            settings=_settings,
            task_id=task_id,
            phase=phase,
            notes=notes,
            learnings=learnings,
            project=project,
            user=user,
            auto_unblock=auto_unblock,
        )

    @mcp.tool()
    async def block_task(
        task_id: str,
        reason: str,
        phase: str,
        blocked_by: list[str] | None = None,
        project: str = "",
        user: str = "",
    ) -> dict[str, Any]:
        """Block a task with reason and impact analysis.

        USE THIS WHEN: A task cannot proceed due to blockers.
        This tool:
        - Marks task as blocked with reason
        - Records blocker as searchable knowledge
        - Analyzes impact on dependent tasks
        - Shows cascade effect

        Args:
            task_id: Task ID to block (required)
            reason: Reason for blocking (required)
            phase: Phase name (required; pass empty string to auto-resolve when task_id is unique across all phases)
            blocked_by: Task IDs causing the block
            project: Project ID (empty for current)
            user: User identifier for multi-user support (auto-detected if empty)

        Returns:
            Dict with block status, impacted tasks, and cascade analysis
        """
        if _settings is None:
            raise RuntimeError("Settings not initialized")

        return await block_task_impl(
            settings=_settings,
            task_id=task_id,
            reason=reason,
            phase=phase,
            blocked_by=blocked_by,
            project=project,
            user=user,
        )

    @mcp.tool()
    async def get_task(
        task_id: str,
        phase: str,
        project: str = "",
        include_related_knowledge: bool = False,
        include_linked_docs: bool = True,
        user: str = "",
    ) -> dict[str, Any]:
        """Get a single task by ID with full details.

        USE THIS WHEN: You need detailed information about a specific task,
        including which design documents it was linked to.
        This tool:
        - Retrieves task with all fields (name, status, priority, etc.)
        - Returns the documents linked via add_task(attach_docs=...)
        - Optionally includes semantically related knowledge entries

        Args:
            task_id: Task ID to retrieve (required)
            phase: Phase name (required; pass empty string to auto-resolve when task_id is unique across all phases)
            project: Project ID (empty for current)
            include_related_knowledge: Include semantically similar knowledge
            include_linked_docs: Include documents linked via attach_docs
                (one extra round-trip; pass False if you do not need them)
            user: User identifier for multi-user support (auto-detected if empty)

        Returns:
            Dict with task details, linked_docs, and optional related knowledge
        """
        if _settings is None:
            raise RuntimeError("Settings not initialized")

        return await get_task_impl(
            settings=_settings,
            task_id=task_id,
            phase=phase,
            project=project,
            include_related_knowledge=include_related_knowledge,
            include_linked_docs=include_linked_docs,
            user=user,
        )

    @mcp.tool()
    async def delete_task(
        task_id: str,
        phase: str,
        project: str = "",
        check_dependencies: bool = True,
        cascade_unblock: bool = True,
        user: str = "",
    ) -> dict[str, Any]:
        """Delete a task with dependency handling.

        USE THIS WHEN: Removing a task that is no longer needed.
        This tool:
        - Checks for dependent tasks (tasks blocked by this one)
        - Automatically updates blocked_by references if cascade_unblock=True
        - Records deletion impact

        Args:
            task_id: Task ID to delete (required)
            phase: Phase name (required; pass empty string to auto-resolve when task_id is unique across all phases)
            project: Project ID (empty for current)
            check_dependencies: Check and warn about dependent tasks
            cascade_unblock: Automatically remove from blocked_by lists
            user: User identifier for multi-user support (auto-detected if empty)

        Returns:
            Dict with deletion status and updated dependent tasks
        """
        if _settings is None:
            raise RuntimeError("Settings not initialized")

        return await delete_task_impl(
            settings=_settings,
            task_id=task_id,
            phase=phase,
            project=project,
            check_dependencies=check_dependencies,
            cascade_unblock=cascade_unblock,
            user=user,
        )

    @mcp.tool()
    async def update_task(
        task_id: str,
        phase: str,
        name: str | None = None,
        description: str | None = None,
        status: str | None = None,
        priority: str | None = None,
        category: str | None = None,
        blocked_by: list[str] | None = None,
        blockers: list[str] | None = None,
        new_phase: str | None = None,
        project: str = "",
        user: str = "",
        expected_status: str | None = None,
        expected_notes_sha256: str | None = None,
    ) -> dict[str, Any]:
        """Update a task with any combination of fields.

        USE THIS WHEN: Modifying task details, changing status, or moving phases.
        This tool:
        - Updates any combination of task fields
        - Supports moving task to a different phase
        - Validates dependencies if blocked_by is provided

        Args:
            task_id: Task ID to update (required)
            phase: Current phase name (required; pass empty string to auto-resolve when task_id is unique across all phases)
            name: New task name
            description: New description (stored in notes)
            status: New status (not_started/in_progress/completed/blocked)
            priority: New priority (high/medium/low)
            category: New category
            blocked_by: New blocked_by list (task dependencies)
            blockers: New blockers list (obstacles)
            new_phase: Target phase for moving the task
            project: Project ID (empty for current; required when expected_* is set)
            user: User identifier for multi-user support (auto-detected if empty)
            expected_status: Write only if the current status equals this
            expected_notes_sha256: Write only if SHA-256 (hex, UTF-8) of the
                current notes equals this. On mismatch nothing is written and
                the result carries conflict=true and the current values.

        Returns:
            Dict with updated fields and phase move info
        """
        if _settings is None:
            raise RuntimeError("Settings not initialized")

        return await update_task_impl(
            settings=_settings,
            task_id=task_id,
            phase=phase,
            name=name,
            description=description,
            status=status,
            priority=priority,
            category=category,
            blocked_by=blocked_by,
            blockers=blockers,
            new_phase=new_phase,
            project=project,
            user=user,
            expected_status=expected_status,
            expected_notes_sha256=expected_notes_sha256,
        )

    @mcp.tool()
    async def append_task_notes(
        task_id: str,
        text: str,
        project: str,
        phase: str = "",
        separator: str = "\n",
        expected_status: str | None = None,
        user: str = "",
    ) -> dict[str, Any]:
        """Append text to a task's notes in one serialized read-join-write.

        USE THIS WHEN: Adding to a task's notes without losing a concurrent
        append (update_task's description overwrites the notes).

        Args:
            task_id: Task ID (required)
            text: Text to append (must not be empty)
            project: Project ID (required; empty is refused)
            phase: Phase name (empty to auto-resolve a unique task_id)
            separator: Inserted between the existing notes and text
            expected_status: Append only if the current status equals this
            user: User identifier (auto-detected if empty)

        Returns:
            Dict with success and notes_sha256 (SHA-256 of the notes written).
            success is true only when the re-read notes equal the value written.
        """
        if _settings is None:
            raise RuntimeError("Settings not initialized")

        return await append_task_notes_impl(
            settings=_settings,
            task_id=task_id,
            text=text,
            project=project,
            phase=phase,
            separator=separator,
            expected_status=expected_status,
            user=user,
        )

    @mcp.tool()
    async def release_satisfied_dependencies(
        project: str,
        task_id: str = "",
        user: str = "",
    ) -> dict[str, Any]:
        """Remove completed task ids from blocked_by; safe to call repeatedly.

        USE THIS WHEN: Retrying a failed auto_unblock, or clearing stale
        dependencies across a project. status is never changed; tasks left
        blocked with no remaining dependencies are listed for a person.

        Args:
            project: Project ID (required; empty is refused)
            task_id: Only release dependencies on this completed task (empty for all)
            user: User identifier (auto-detected if empty)

        Returns:
            Dict with released, failed, and dependencies_satisfied_but_blocked.
        """
        if _settings is None:
            raise RuntimeError("Settings not initialized")

        return await release_satisfied_dependencies_impl(
            settings=_settings,
            project=project,
            task_id=task_id or None,
            user=user,
        )

    @mcp.tool()
    async def move_task_to_phase(
        task_id: str,
        from_phase: str,
        to_phase: str,
        project: str = "",
        user: str = "",
    ) -> dict[str, Any]:
        """Move a task from one phase to another.

        USE THIS WHEN: Reorganizing tasks between phases.
        Shortcut for update_task with new_phase.

        Args:
            task_id: Task ID to move (required)
            from_phase: Current phase name (required)
            to_phase: Target phase name (required)
            project: Project ID (empty for current)
            user: User identifier for multi-user support (auto-detected if empty)

        Returns:
            Dict with move result
        """
        if _settings is None:
            raise RuntimeError("Settings not initialized")

        return await move_task_to_phase_impl(
            settings=_settings,
            task_id=task_id,
            from_phase=from_phase,
            to_phase=to_phase,
            project=project,
            user=user,
        )

    @mcp.tool()
    async def set_task_priority(
        task_id: str,
        priority: str,
        phase: str,
        project: str = "",
        user: str = "",
    ) -> dict[str, Any]:
        """Set task priority.

        USE THIS WHEN: Changing task priority level.
        Shortcut for update_task with priority.

        Args:
            task_id: Task ID (required)
            priority: New priority (high/medium/low) (required)
            phase: Phase name (required; pass empty string to auto-resolve when task_id is unique across all phases)
            project: Project ID (empty for current)
            user: User identifier for multi-user support (auto-detected if empty)

        Returns:
            Dict with update result
        """
        if _settings is None:
            raise RuntimeError("Settings not initialized")

        return await set_task_priority_impl(
            settings=_settings,
            task_id=task_id,
            priority=priority,
            phase=phase,
            project=project,
            user=user,
        )

    @mcp.tool()
    async def set_task_blockers(
        task_id: str,
        blocked_by: list[str],
        phase: str,
        project: str = "",
        validate: bool = True,
        user: str = "",
    ) -> dict[str, Any]:
        """Set task dependencies (blocked_by).

        USE THIS WHEN: Updating task dependencies.
        Shortcut for update_task with blocked_by.

        Args:
            task_id: Task ID (required)
            blocked_by: List of task IDs this depends on (required)
            phase: Phase name (required; pass empty string to auto-resolve when task_id is unique across all phases)
            project: Project ID (empty for current)
            validate: Validate that blocked_by IDs exist
            user: User identifier for multi-user support (auto-detected if empty)

        Returns:
            Dict with update result
        """
        if _settings is None:
            raise RuntimeError("Settings not initialized")

        return await set_task_blockers_impl(
            settings=_settings,
            task_id=task_id,
            blocked_by=blocked_by,
            phase=phase,
            project=project,
            validate=validate,
            user=user,
        )

    @mcp.tool()
    async def detect_task_duplicates(
        project: str = "",
        user: str = "",
    ) -> dict[str, Any]:
        """Detect duplicated task_ids within a project.

        USE THIS WHEN: Auditing data integrity, before migrations, or
        whenever a task_id reference looks ambiguous.

        Args:
            project: Project ID (empty for current)
            user: User identifier (auto-detected if empty)

        Returns:
            Dict with within_phase_duplicates, cross_phase_repeats,
            top_repeated_globally, and totals.
        """
        if _settings is None:
            raise RuntimeError("Settings not initialized")

        return await detect_task_duplicates_impl(
            settings=_settings,
            project=project,
            user=user,
        )
