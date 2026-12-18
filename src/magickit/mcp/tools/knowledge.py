"""knowledge_search / knowledge_add / knowledge_delete — knowledge for the connector.

thread: spirrow-magickit ``T-knowledge-category-voxel-mesh-inspection``
(plan msg-2417, Takahito 承認済み 2026-12-10). Prismind already had add /
search / delete; Magickit used them internally but did not expose them, so
the claude.ai connector could neither put a precedent in nor find one.

Three rules shape this module:

- **Only hand-written categories can be written or deleted**
  (``settings.knowledge_writable_categories``). The other categories are
  records Magickit's own tools write in a fixed shape and read back by
  category (``decision`` / ``velocity`` / ``milestone`` / ``quality_gate`` /
  ``task`` / ``precedent`` ...); a hand-written row there would be read as a
  real record. Searching is not restricted.
- **Writing and deleting exist only on the authenticated instance**, the same
  split as ``deploy_approve`` / ``escalation_label_write``: on the
  unauthenticated loop instance the two tools are not registered. Both also
  refuse a call without a verified OAuth subject.
- **Delete = physical delete + an archive row** (:mod:`magickit.core.knowledge_deletions`).
  The store and the archive cannot share a transaction, so the order is the
  guard: read the entry by id -> check category and project -> write the
  archive row and commit (no row, no delete) -> delete with Prismind's own
  category check -> record the outcome.
"""

from __future__ import annotations

from typing import TYPE_CHECKING, Any

from fastmcp import FastMCP

from magickit.adapters.prismind import PrismindCallError, opt_in_drop
from magickit.adapters.prismind_factory import prismind_adapter, request_call_auth


if TYPE_CHECKING:  # annotations only; build adapters with prismind_adapter()
    from magickit.adapters.prismind import PrismindAdapter
from magickit.config import Settings
from magickit.core import knowledge_deletions as deletions
from magickit.utils.logging import get_logger
from magickit.utils.user import get_current_user

logger = get_logger(__name__)

QUERY_MAX_CHARS = 2000
CONTENT_MAX_CHARS = 20000
SOURCE_MAX_CHARS = 1000
REASON_MAX_CHARS = 500
TAGS_MAX = 20
TAG_MAX_CHARS = 64
SEARCH_LIMIT_MAX = 50

#: Prismind's ``type`` values that a knowledge row may carry. Rows written
#: straight to the RAG server before ``type`` existed have none ("").
_KNOWLEDGE_TYPES = frozenset({"knowledge", ""})


def _error(error_type: str, message: str, **extra: Any) -> dict[str, Any]:
    return {"ok": False, "error_type": error_type, "message": message, **extra}


def _adapter(settings: Settings) -> PrismindAdapter:
    return prismind_adapter(
        settings,
        request_call_auth(settings),
        opt_in_categories=settings.knowledge_opt_in_categories,
    )


def _store(settings: Settings) -> deletions.KnowledgeDeletionStore:
    return deletions.KnowledgeDeletionStore(db_path=settings.db_path)


def _token_actor() -> dict[str, Any] | None:
    """The verified OAuth subject of this call, or ``None``."""
    from fastmcp.server.dependencies import get_access_token

    from magickit.web.escalation_labels import oauth_actor

    try:
        token = get_access_token()
    except Exception as e:  # noqa: BLE001 - no token = not verified
        logger.warning("knowledge: access token unavailable", error=str(e))
        return None
    if token is None:
        return None
    return oauth_actor(getattr(token, "claims", None) or {}, getattr(token, "client_id", None))


def _text(value: str | None) -> str:
    return value.strip() if isinstance(value, str) else ""


def _check_tags(tags: list[str] | None) -> list[str] | str:
    """Return the cleaned tags, or an error message."""
    if tags is None:
        return []
    if not isinstance(tags, list) or not all(isinstance(t, str) for t in tags):
        return "tags must be a list of strings"
    cleaned = [t.strip() for t in tags]
    if any(not t for t in cleaned):
        return "tags must not contain empty strings"
    if len(cleaned) > TAGS_MAX:
        return f"at most {TAGS_MAX} tags"
    if any(len(t) > TAG_MAX_CHARS for t in cleaned):
        return f"each tag is at most {TAG_MAX_CHARS} characters"
    return cleaned


def _writable(settings: Settings, category: str) -> str | None:
    """``None`` when ``category`` may be written / deleted, else the refusal."""
    allowed = list(settings.knowledge_writable_categories)
    if not allowed:
        return "no category is writable on this server (knowledge.writable_categories is empty)"
    if category not in allowed:
        return f"category {category!r} cannot be written or deleted here; writable: {', '.join(allowed)}"
    return None


def _entry_from_reply(knowledge_id: str, raw: dict[str, Any]) -> deletions.DeletedEntry | str:
    """The entry to archive, or why the reply cannot be archived as it is.

    The archive row is the only copy once the entry is deleted, so every field
    ``knowledge_add`` needs to put it back must be in the reply as it was
    stored. A missing or mistyped field is not filled in with a default: an
    empty ``content`` or ``tags`` in the archive would look like a faithful
    copy and the text would be gone (PR #171 gate round 1).
    """
    if raw.get("knowledge_id") != knowledge_id:
        return f"the reply is for {raw.get('knowledge_id')!r}"
    content = raw.get("content")
    if not isinstance(content, str):
        return "no content"
    for key in ("category", "project", "source", "type"):
        if not isinstance(raw.get(key), str):
            return f"no {key}"
    tags = raw.get("tags")
    if not isinstance(tags, list) or not all(isinstance(t, str) for t in tags):
        return "no tag list"
    created_at = raw.get("created_at")
    return deletions.DeletedEntry(
        knowledge_id=knowledge_id,
        content=content,
        category=raw["category"],
        project=raw["project"],
        tags=list(tags),
        source=raw["source"],
        created_at=created_at if isinstance(created_at, str) else "",
        doc_type=raw["type"],
    )


async def search_impl(
    settings: Settings,
    *,
    query: str,
    category: str = "",
    project: str = "",
    tags: list[str] | None = None,
    limit: int = 10,
    include_general: bool = True,
    adapter: PrismindAdapter | None = None,
) -> dict[str, Any]:
    """Search knowledge. See ``knowledge_search`` for the contract."""
    query = _text(query)
    category = _text(category)
    project = _text(project)
    if not query:
        return _error("InvalidArgument", "query is required")
    if len(query) > QUERY_MAX_CHARS:
        return _error("InvalidArgument", f"query is at most {QUERY_MAX_CHARS} characters")
    if isinstance(limit, bool) or not isinstance(limit, int) or not 1 <= limit <= SEARCH_LIMIT_MAX:
        return _error("InvalidArgument", f"limit must be an integer from 1 to {SEARCH_LIMIT_MAX}")
    checked_tags = _check_tags(tags)
    if isinstance(checked_tags, str):
        return _error("InvalidArgument", checked_tags)

    arguments: dict[str, Any] = {
        "query": query,
        "limit": limit,
        "include_general": bool(include_general),
    }
    if category:
        arguments["category"] = category
    if project:
        arguments["project"] = project
    if checked_tags:
        arguments["tags"] = checked_tags
    if user := get_current_user():
        arguments["user"] = user

    prismind = adapter or _adapter(settings)
    try:
        reply, plan = await prismind.search_knowledge_reply(arguments, category)
    except PrismindCallError as e:
        return _error("KnowledgeUnavailable", f"could not search knowledge: {e}")
    if not reply["success"]:
        return _error(
            "KnowledgeUnavailable",
            f"Prismind did not search: {reply.get('message') or reply.get('error') or reply}",
        )
    rows = reply.get("knowledge")
    if not isinstance(rows, list):
        return _error("KnowledgeUnavailable", "Prismind's search reply has no result list")

    # One pass, one verdict per row, and no cut here: ``limit`` is what
    # Prismind was asked for, so a row already fetched is never thrown away
    # to make room (gate objection Obj-1-2 of the opt-in thread; pinned by
    # tests/unit/test_knowledge_opt_in.py::
    # test_tool_does_not_drop_fetched_rows_before_the_category_check).
    results: list[dict[str, Any]] = []
    dropped = 0
    dropped_opt_in = 0
    for row in rows:
        if not isinstance(row, dict):
            continue
        row_category = row.get("category") or ""
        # Re-check the category here. Prismind before prismind#44 drops it
        # whenever a project is set, and returns rows of every category.
        if category and row_category != category:
            dropped += 1
            continue
        if opt_in_drop(row_category, category, plan.opt_in):
            dropped_opt_in += 1
            continue
        results.append(
            {
                "knowledge_id": row.get("knowledge_id") or "",
                "content": row.get("content") or "",
                "category": row_category,
                "project": row.get("project") or "",
                "tags": row.get("tags") if isinstance(row.get("tags"), list) else [],
                "source": row.get("source") or "",
                "score": row.get("relevance_score"),
            }
        )
    return {
        "ok": True,
        "count": len(results),
        "results": results,
        "dropped_other_category": dropped,
        "dropped_opt_in": dropped_opt_in,
        "opt_in_exclusion": plan.status,
    }


async def add_impl(
    settings: Settings,
    *,
    actor: dict[str, Any] | None,
    content: str,
    category: str,
    project: str,
    tags: list[str] | None = None,
    source: str = "",
    adapter: PrismindAdapter | None = None,
) -> dict[str, Any]:
    """Add one knowledge entry. See ``knowledge_add`` for the contract."""
    if actor is None:
        return _error("ActorUnverified", "no verified OAuth subject; nothing was written")
    content = content.strip() if isinstance(content, str) else ""
    category = _text(category)
    project = _text(project)
    source = _text(source)
    if not content:
        return _error("InvalidArgument", "content is required")
    if len(content) > CONTENT_MAX_CHARS:
        return _error("InvalidArgument", f"content is at most {CONTENT_MAX_CHARS} characters")
    if not project:
        return _error("InvalidArgument", "project is required")
    if len(source) > SOURCE_MAX_CHARS:
        return _error("InvalidArgument", f"source is at most {SOURCE_MAX_CHARS} characters")
    if refusal := _writable(settings, category):
        return _error("CategoryNotWritable", refusal)
    checked_tags = _check_tags(tags)
    if isinstance(checked_tags, str):
        return _error("InvalidArgument", checked_tags)

    arguments: dict[str, Any] = {
        "content": content,
        "category": category,
        "project": project,
    }
    if checked_tags:
        arguments["tags"] = checked_tags
    if source:
        arguments["source"] = source
    if user := get_current_user():
        arguments["user"] = user

    prismind = adapter or _adapter(settings)
    try:
        reply = await prismind.call_knowledge_tool("add_knowledge", arguments)
    except PrismindCallError as e:
        # The call may or may not have reached the store.
        return _error(
            "AddOutcomeUnknown",
            f"Prismind did not answer; the entry may or may not have been added: {e}",
        )
    if not reply["success"]:
        return _error(
            "PrismindRefused",
            f"Prismind did not add the entry: {reply.get('message') or reply.get('error') or reply}",
        )
    knowledge_id = reply.get("knowledge_id") or ""
    logger.info(
        "knowledge_add",
        knowledge_id=knowledge_id,
        category=category,
        project=project,
        actor_sub=actor.get("actor_sub"),
        actor_email=actor.get("actor_email"),
    )
    return {
        "ok": True,
        "knowledge_id": knowledge_id,
        "tags": reply.get("tags") if isinstance(reply.get("tags"), list) else [],
        "message": reply.get("message") or "",
    }


async def delete_impl(
    settings: Settings,
    *,
    actor: dict[str, Any] | None,
    knowledge_id: str,
    category: str,
    project: str,
    reason: str,
    adapter: PrismindAdapter | None = None,
    store: deletions.KnowledgeDeletionStore | None = None,
) -> dict[str, Any]:
    """Delete one knowledge entry, archiving it first. See ``knowledge_delete``."""
    if actor is None:
        return _error("ActorUnverified", "no verified OAuth subject; nothing was deleted")
    knowledge_id = _text(knowledge_id)
    category = _text(category)
    project = _text(project)
    reason = _text(reason)
    if not knowledge_id:
        return _error("InvalidArgument", "knowledge_id is required")
    if not project:
        return _error("InvalidArgument", "project is required")
    if not reason:
        return _error("InvalidArgument", "reason is required")
    if len(reason) > REASON_MAX_CHARS:
        return _error("InvalidArgument", f"reason is at most {REASON_MAX_CHARS} characters")
    if refusal := _writable(settings, category):
        return _error("CategoryNotWritable", refusal)

    prismind = adapter or _adapter(settings)
    user = get_current_user()

    # 1. Read the entry. "Could not read" is not "not found": refuse both,
    #    but say which.
    get_args: dict[str, Any] = {"knowledge_id": knowledge_id}
    if user:
        get_args["user"] = user
    try:
        got = await prismind.call_knowledge_tool("get_knowledge", get_args)
    except PrismindCallError as e:
        return _error("KnowledgeUnavailable", f"could not read the entry; nothing was deleted: {e}")
    if not got["success"]:
        return _error(
            "KnowledgeUnavailable",
            f"could not read the entry; nothing was deleted: {got.get('message') or got.get('error') or got}",
        )
    if got.get("found") is not True:
        return _error("NotFound", f"no knowledge entry {knowledge_id!r}")
    raw = got.get("knowledge")
    if not isinstance(raw, dict):
        return _error(
            "KnowledgeUnavailable", "Prismind said found but returned no entry; nothing was deleted"
        )

    # 2. Check the reply holds everything needed to restore the entry, then
    #    that it is the entry the caller means.
    entry = _entry_from_reply(knowledge_id, raw)
    if isinstance(entry, str):
        return _error(
            "KnowledgeUnavailable",
            f"Prismind's entry cannot be archived as it is ({entry}); nothing was deleted",
        )
    if entry.category != category:
        return _error(
            "EntryMismatch",
            f"the entry's category is {entry.category or '(none)'!r}, not {category!r}; nothing was deleted",
        )
    if entry.project != project:
        return _error(
            "EntryMismatch",
            f"the entry's project is {entry.project or '(none)'!r}, not {project!r}; nothing was deleted",
        )
    if entry.doc_type not in _KNOWLEDGE_TYPES:
        return _error(
            "EntryMismatch",
            f"the entry is a {entry.doc_type!r} record, not knowledge; nothing was deleted",
        )

    # 3. Archive first. No archive row, no delete.
    archive = store or _store(settings)
    try:
        archive_id = await archive.record_pending(entry=entry, reason=reason, actor=actor)
    except Exception as e:  # noqa: BLE001 - any failure here must stop the delete
        logger.error(
            "knowledge_delete: archive write failed", knowledge_id=knowledge_id, error=str(e)
        )
        return _error(
            "ArchiveUnavailable", f"could not archive the entry; nothing was deleted: {e}"
        )

    # 4. Delete, with Prismind checking the category as well.
    del_args: dict[str, Any] = {
        "knowledge_id": knowledge_id,
        "project": project,
        "category": category,
    }
    if user:
        del_args["user"] = user
    try:
        reply = await prismind.call_knowledge_tool("delete_knowledge", del_args)
    except PrismindCallError as e:
        status, detail = deletions.STATUS_UNKNOWN, f"delete call failed: {e}"
    else:
        if reply["success"] and reply.get("rag_deleted") is True:
            status, detail = deletions.STATUS_DELETED, None
        elif not reply["success"]:
            status = deletions.STATUS_NOT_DELETED
            detail = str(reply.get("message") or reply.get("error") or reply)
        else:
            status, detail = deletions.STATUS_UNKNOWN, f"unexpected reply: {reply}"

    # 5. Record the outcome. The archive row already holds the content, so a
    #    failure here loses only the status.
    recorded = True
    try:
        await archive.finish(archive_id, status=status, detail=detail)
    except Exception as e:  # noqa: BLE001
        recorded = False
        logger.error(
            "knowledge_delete: could not record the outcome",
            archive_id=archive_id,
            status=status,
            error=str(e),
        )

    logger.info(
        "knowledge_delete",
        knowledge_id=knowledge_id,
        category=category,
        project=project,
        archive_id=archive_id,
        status=status,
        actor_sub=actor.get("actor_sub"),
        actor_email=actor.get("actor_email"),
    )
    common = {
        "knowledge_id": knowledge_id,
        "archive_id": archive_id,
        "archive_status_recorded": recorded,
    }
    if status == deletions.STATUS_DELETED:
        return {"ok": True, "deleted": True, **common}
    if status == deletions.STATUS_NOT_DELETED:
        return _error(
            "NotDeleted", f"Prismind did not delete the entry: {detail}", deleted=False, **common
        )
    return _error(
        "DeleteOutcomeUnknown",
        f"the entry may or may not have been deleted; read it with knowledge_search to check: {detail}",
        **common,
    )


def register_tools(mcp: FastMCP, settings: Settings, *, allow_write: bool) -> None:
    """Register ``knowledge_search``, and ``knowledge_add`` / ``knowledge_delete``
    when ``allow_write`` is true.

    ``allow_write`` is false on the unauthenticated instance; there the two
    writing tools are *not registered* (``deploy_approve`` の分け方と同じ).
    """

    @mcp.tool()
    async def knowledge_search(
        query: str,
        category: str = "",
        project: str = "",
        tags: list[str] | None = None,
        limit: int = 10,
        include_general: bool = True,
    ) -> dict[str, Any]:
        """Search Prismind knowledge entries and return them as they are stored.

        USE THIS WHEN: you need stored knowledge entries themselves (content,
        tags, source, id), e.g. to find precedents in a category. Unlike
        research_and_summarize, nothing is summarized or merged, and each row
        carries its knowledge_id (needed by knowledge_delete).

        Args:
            query: What to look for (semantic search), 1-2000 characters.
            category: Only this category, e.g. "voxel-mesh-inspection".
                Empty = every category except the opt-in ones (server
                setting knowledge.opt_in_categories, default
                "voxel-mesh-inspection"): rows of an opt-in category come
                back only when you name that category here.
            project: Only this project (plus general entries with no project,
                unless include_general is false). Empty = Prismind's current
                project.
            tags: Every tag must be present (AND).
            limit: 1-50 rows.
            include_general: Include entries that have no project.

        Returns:
            {"ok": true, "count", "results": [{knowledge_id, content, category,
            project, tags, source, score}], "dropped_other_category",
            "dropped_opt_in", "opt_in_exclusion"} or
            {"ok": false, "error_type", "message"}. KnowledgeUnavailable means
            the search could not be run; it is not "no results".
            dropped_other_category counts rows Prismind returned in another
            category (dropped here; non-zero means Prismind ignored the
            filter). Each returned row is counted at most once, and the
            category check comes first: a row in another category than the
            one you named counts in dropped_other_category even when its
            category is opt-in. dropped_opt_in counts the rows that passed
            the category check and were dropped here because their category
            is opt-in (only possible with category empty); it is about the
            rows Prismind returned, not the whole store.
            opt_in_exclusion: "server" = Prismind was asked to leave the
            opt-in categories out before it cut the result to limit;
            "post_filter" = this Prismind cannot be asked, so they were
            dropped after the cut and the result may have fewer than limit
            rows; "none_needed" = nothing to leave out (you named the only
            opt-in category, or there are none).
        """
        return await search_impl(
            settings,
            query=query,
            category=category,
            project=project,
            tags=tags,
            limit=limit,
            include_general=include_general,
        )

    if not allow_write:
        logger.info("knowledge_add / knowledge_delete not registered (unauthenticated instance)")
        return

    @mcp.tool()
    async def knowledge_add(
        content: str,
        category: str,
        project: str,
        tags: list[str] | None = None,
        source: str = "",
    ) -> dict[str, Any]:
        """Add one knowledge entry to Prismind.

        USE THIS WHEN: you are asked to record a piece of knowledge, such as a
        ruling to be found again later as a precedent.

        Only hand-written categories are accepted (問題解決 / 技術Tips /
        ベストプラクティス / 落とし穴 / 設計パターン / その他 /
        voxel-mesh-inspection on the default configuration). Categories that
        Magickit's own tools write and read back (decision, velocity,
        milestone, task, precedent ...) are refused.

        Args:
            content: The entry, 1-20000 characters.
            category: One of the writable categories.
            project: The project the entry belongs to, e.g. "spirrow-voxelworld".
            tags: Up to 20 tags (each up to 64 characters). Omitted = Prismind
                generates tags from the content.
            source: Where the record of truth is, e.g. the ledger row this
                entry indexes. Up to 1000 characters.

        Returns:
            {"ok": true, "knowledge_id", "tags", "message"} or
            {"ok": false, "error_type", "message"}. Nothing is written on a
            refusal. AddOutcomeUnknown means Prismind did not answer: search
            before adding again.
        """
        return await add_impl(
            settings,
            actor=_token_actor(),
            content=content,
            category=category,
            project=project,
            tags=tags,
            source=source,
        )

    @mcp.tool()
    async def knowledge_delete(
        knowledge_id: str,
        category: str,
        project: str,
        reason: str,
    ) -> dict[str, Any]:
        """Delete one knowledge entry. A copy is kept in Magickit's archive.

        USE THIS WHEN: an entry is wrong or its record of truth was withdrawn
        (e.g. a ledger rule was revised). Find the id with knowledge_search.

        The entry is read first and must have exactly this category and
        project; only writable categories can be deleted. Its content is
        archived before the delete, and nothing is deleted if the archive
        cannot be written. One entry per call.

        Args:
            knowledge_id: The entry's id, from knowledge_search.
            category: The entry's category (checked, not trusted).
            project: The entry's project (checked, not trusted).
            reason: Why it is deleted, 1-500 characters. Kept in the archive.

        Returns:
            {"ok": true, "deleted": true, "knowledge_id", "archive_id",
            "archive_status_recorded"} or {"ok": false, "error_type",
            "message", ...}. NotFound / EntryMismatch / CategoryNotWritable /
            KnowledgeUnavailable / ArchiveUnavailable: nothing was deleted.
            NotDeleted: Prismind refused; the entry is still there.
            DeleteOutcomeUnknown: check with knowledge_search before retrying.
        """
        return await delete_impl(
            settings,
            actor=_token_actor(),
            knowledge_id=knowledge_id,
            category=category,
            project=project,
            reason=reason,
        )
