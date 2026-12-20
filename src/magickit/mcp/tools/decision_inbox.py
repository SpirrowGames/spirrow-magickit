"""Read-only decision inbox tools for Duet — OAuth instance only.

thread: spirrow-magickit ``T-duet-secretary-decision-api`` (PR-1; Bohr v2–v8,
Takahito ruling A msg-3047, Einstein's go).

Two tools, ``decision_inbox_list`` and ``decision_card_get``. Both are
registered only where the caller authenticated (``allow_read`` is
``not auth_disabled()``, the same split as ``precedent_search``): the loop
instance does not get them, and they are not on the mindwire-readonly proxy
(ADR-2026-12-06-26 lists tools by name). Pinned through the production
``create_mcp_server()`` by
``tests/unit/test_decision_inbox_api.py::test_production_unauthenticated_server_has_no_decision_tools``.

Authorisation is ruling A: the same condition as ``chatroom_get_thread`` (an
authenticated OAuth principal). The relay credential is refused by M-4
(``RelayCredentialScopeMiddleware``) unchanged, pinned through the production
auth provider by
``tests/unit/test_chatroom_relay_auth_integration.py::test_relay_credential_refused_decision_inbox_tools``.

The verified principal, the tool name and the verified token's ``client_id``
of each call are logged (event ``decision inbox read``), pinned by
``tests/unit/test_chatroom_relay_auth_integration.py::test_relay_credential_refused_decision_inbox_tools``.
That ``client_id`` is the one ``get_access_token()`` returns, the same value
``escalation_label_write`` records. Under FastMCP's ``OAuthProxy`` it is the
upstream (Google) OAuth client of the token, not the MCP client that
registered with the proxy: the test above pins that it is the upstream client
id. It therefore does not by itself tell Duet apart from another connector;
the principal and the call times are what this log adds to the parent
thread's measurement. Nothing else is recorded and nothing is written.
"""

from __future__ import annotations

from typing import Any

from fastmcp import FastMCP

from magickit.config import Settings
from magickit.mcp.tools import chatroom as chatroom_tools
from magickit.mcp.tools.chatroom_relay import current_principal
from magickit.utils.logging import get_logger
from magickit.web import decision_inbox_api

logger = get_logger(__name__)


def _log_caller(tool: str) -> None:
    client_id = None
    try:
        from fastmcp.server.dependencies import get_access_token

        token = get_access_token()
        client_id = getattr(token, "client_id", None) if token is not None else None
    except Exception:  # noqa: BLE001 - logging only
        client_id = None
    logger.info(
        "decision inbox read", tool=tool, principal=current_principal(), client_id=client_id
    )


def register_tools(mcp: FastMCP, settings: Settings, *, allow_read: bool) -> None:
    """Register both tools when ``allow_read`` (the OAuth instance); otherwise nothing."""
    if not allow_read:
        logger.info("Decision inbox tools not registered (unauthenticated instance)")
        return

    @mcp.tool()
    async def decision_inbox_list(type: str = "", project: str = "") -> dict[str, Any]:  # noqa: A002
        """List the cards waiting for Takahito now (judgements and human tasks). Read-only.

        Returns every current card each call; there is no cursor. Comparing
        `key` and `head_msg_id` with the previous call finds cards that are new
        and cards whose thread received a new message, and nothing more: the
        judgement material can be saved again (or appear for the first time)
        under an unchanged head, which that comparison does not show. Compare
        the returned fields (material_state, title, note) as well, and call
        decision_card_get again before acting on material-dependent fields.
        Nothing is marked read and nothing is written.

        Args:
            type: "" (both), "decision" or "human_task".
            project: "" for all projects, or one project name.

        Returns:
            {"ok": true, "items": [{key, project, thread_id, head_msg_id,
            card_ref, inbox_type, ask, material_state, since, since_meaning,
            title, note, human_task}], "partial": bool, "notices": [...]}.
            material_state is "fresh" / "stale" / "absent", or null when the
            material store could not be read. since is set only when
            material_state is "absent" (since_meaning "thread_last_msg_at");
            otherwise both are null. When "partial" is true some sources could not be
            read or some cards were withheld: a card missing from such a
            response has NOT necessarily been resolved.
        """
        _log_caller("decision_inbox_list")
        adapter = chatroom_tools._adapter()
        try:
            return await decision_inbox_api.inbox_list(
                settings, adapter, type_=type, project=project
            )
        finally:
            await adapter.close()

    @mcp.tool()
    async def decision_card_get(project: str, thread_id: str) -> dict[str, Any]:
        """Read one card of the current inbox in detail. Read-only.

        Refused with error_type "not_in_inbox" unless the thread is a card in
        the current inbox; with "membership_unavailable" when the inbox could
        not be read completely (the card may or may not be there); with
        "head_moved" when the thread received a new message after the inbox
        was read (list again); with "material_changed" when the judgement
        material was saved, re-saved or removed after the inbox was read,
        under the same head (list again); with "thread_unreadable" when the thread could
        not be read. Material-derived fields (choices_display,
        next_participant_default / next_participant_choices, next_by_choice,
        unknowns, jev) are returned only when material_state is "fresh".
        choices_display is for display only: it is not a submission format.
        decision_summary is always null in this version. Nothing is marked
        read and nothing is written.

        Args:
            project: the project name.
            thread_id: the thread id.

        Returns:
            {"ok": true, key, project, thread_id, head_msg_id, card_ref,
            inbox_type, ask, material_state, since, since_meaning,
            thread_write_state, label_form_possible, decision_summary, title,
            human_task, ...fresh-only fields, "partial", "notices"} or
            {"ok": false, "error_type", "message"}.
        """
        _log_caller("decision_card_get")
        adapter = chatroom_tools._adapter()
        try:
            return await decision_inbox_api.card_get(
                settings, adapter, project=project, thread_id=thread_id
            )
        finally:
            await adapter.close()
