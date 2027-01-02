"""MCP Server entry point for Magickit.

This module exposes Magickit's orchestration capabilities as an MCP server,
allowing Claude Code and other MCP clients to use multi-service workflows.
"""

from __future__ import annotations

import os

from fastmcp import FastMCP

from magickit.config import get_settings
from magickit.identity_claim import tools as identity_claim_tools
from magickit.mcp import confined_principal, principal_allowlist

# Import tool modules (will be registered via decorators)
from magickit.mcp.tools import (
    agent_session,
    chatroom,
    chatroom_relay,
    codepyxis,
    decision_inbox,
    decision_material,
    deploy,
    document,
    document_maintenance,
    escalation_label,
    execution,
    executor,
    generation,
    health,
    host,
    knowledge,
    lifecycle,
    loop_control,
    orchestration,
    precedents,
    progress,
    project,
    quality,
    remediation_ledger,
    reporting,
    research,
    session,
    smart_read,
    specification,
    summon,
    task,
    tierc_rules,
    verimend,
)
from magickit.adapters.prismind import set_prismind_entry_point
from magickit.mcp.prismind_meta_guard import PrismindReservedMetaMiddleware
from magickit.utils.logging import configure_logging, get_logger

logger = get_logger(__name__)


def auth_disabled() -> bool:
    """Is this the unauthenticated instance?

    One reading of the environment, used by two callers: the auth
    provider, and the decision about whether this instance may approve
    deploys. They have to agree -- an instance that skipped OAuth but
    still registered `deploy_approve` would put a service restart behind
    an open door -- so the question is asked in one place.
    """
    return os.environ.get("MAGICKIT_AUTH_DISABLED") == "1"


def _build_auth_provider():
    """Build the FastMCP auth provider.

    Returns None when MAGICKIT_AUTH_DISABLED=1 so the server can boot before
    GCP OAuth credentials are provisioned.
    """
    if auth_disabled():
        logger.warning("Auth disabled via MAGICKIT_AUTH_DISABLED=1")
        return None

    from pathlib import Path

    from fastmcp.server.auth.providers.google import GoogleProvider
    from key_value.aio.stores.disk import DiskStore

    # GoogleProvider's default storage uses platformdirs (~/.local/share/...),
    # which is read-only under systemd ProtectHome=read-only. Pin storage under
    # an explicit ReadWritePaths-allowed location instead.
    storage_dir = Path(
        os.environ.get(
            "MAGICKIT_OAUTH_STORAGE_DIR",
            "/home/sgadmin/services/spirrow/spirrow-magickit/data/oauth-storage",
        )
    )
    storage_dir.mkdir(parents=True, exist_ok=True)

    return GoogleProvider(
        client_id=os.environ["GOOGLE_OAUTH_CLIENT_ID"],
        client_secret=os.environ["GOOGLE_OAUTH_CLIENT_SECRET"],
        base_url=os.environ["GOOGLE_OAUTH_BASE_URL"],
        required_scopes=[
            "openid",
            "https://www.googleapis.com/auth/userinfo.email",
        ],
        allowed_client_redirect_uris=[
            "https://claude.ai/api/mcp/auth_callback",
            "https://claude.com/api/mcp/auth_callback",
        ],
        jwt_signing_key=os.environ["JWT_SIGNING_KEY"],
        client_storage=DiskStore(directory=storage_dir),
    )


def _install_github(mcp: FastMCP) -> None:
    """Expose the github-mcp container via a passthrough dispatcher.

    The 35 github-mcp tools are collapsed into a single dispatcher tool plus
    an on-demand schema lookup (see magickit.mcp.github_dispatch) rather than
    mounted individually: Claude connectors freeze the tool list at connection
    time, so a large always-on tool surface is the only lever on context cost.
    No-op unless GITHUB_MCP_PAT is set.

    Args:
        mcp: The Magickit FastMCP server.
    """
    from magickit.mcp.github_dispatch import install_github_dispatch

    install_github_dispatch(mcp)


def create_mcp_server() -> FastMCP:
    """Create and configure the FastMCP server.

    Returns:
        Configured FastMCP server instance.
    """
    settings = get_settings()
    # Q-1 (r2 Obj-1-6): inconsistent Prismind endpoint settings stop startup
    # here rather than at the first Prismind call.
    from magickit.adapters.prismind_factory import check_startup_settings

    check_startup_settings(settings)

    # Configure logging
    configure_logging(
        level=settings.log_level,
        format_type=settings.log_format,
    )

    # Create MCP server
    mcp = FastMCP(
        name="magickit",
        instructions="""Magickit is an orchestration layer for the Spirrow Platform.
It provides tools that combine multiple services (Cognilens, Prismind, Lexora)
into optimized workflows. Use these tools when you need multi-service operations
rather than calling individual services separately.""",
        auth=_build_auth_provider(),
    )

    # T-oauth-principal-allowlist: on the OAuth instance the eight
    # on_request MCP methods (see magickit.mcp.principal_allowlist) are
    # checked against the principal allowlist file. Added first, so it is
    # the outermost middleware and wraps every tool registered below,
    # github dispatch and the M-4 relay confinement included. The tailnet
    # instance is unchanged: its trust boundary is the tailnet.
    if not auth_disabled():
        principal_allowlist.install(mcp, settings)
        # T-system-alert-self-close-carve-out v0.4: a principal in
        # ``system_alert_self_close.confined_principals`` may call
        # chatroom_close_thread and nothing else (see
        # magickit.mcp.confined_principal).
        confined_principal.install(mcp, settings)

    # Q-1 (r1 §3-6): ``prismind/*`` in an inbound ``_meta`` is refused.
    mcp.add_middleware(PrismindReservedMetaMiddleware())
    # Q-1 (r4 §2.3): the entry point named in the ``prismind.call`` log.
    set_prismind_entry_point("mcp-tailnet" if auth_disabled() else "mcp-oauth")

    # Register tools from modules
    health.register_tools(mcp, settings)
    research.register_tools(mcp, settings)
    orchestration.register_tools(mcp, settings)
    generation.register_tools(mcp, settings)
    session.register_tools(mcp, settings)
    project.register_tools(mcp, settings)
    document.register_tools(mcp, settings)
    document_maintenance.register_tools(mcp, settings)
    specification.register_tools(mcp, settings)
    execution.register_tools(mcp, settings)
    task.register_tools(mcp, settings)
    lifecycle.register_tools(mcp, settings)
    progress.register_tools(mcp, settings)
    quality.register_tools(mcp, settings)
    reporting.register_tools(mcp, settings)
    smart_read.register_tools(mcp, settings)
    chatroom.register_tools(mcp, settings)
    loop_control.register_tools(mcp, settings)
    summon.register_tools(mcp, settings)
    agent_session.register_tools(mcp, settings)

    # R-3: filing a deploy request is available everywhere; approving one
    # -- which is what actually restarts a service and applies migrations
    # -- is registered only where the caller had to authenticate. On the
    # tailnet instance the approval tool simply does not exist.
    deploy.register_tools(mcp, settings, allow_approval=not auth_disabled())

    # T-human-work-labels-and-discretion-precedents A-7: writing a label is
    # registered only where the caller authenticated (same split as
    # deploy_approve). The loop instance has no such tool.
    escalation_label.register_tools(mcp, settings, allow_write=not auth_disabled())
    # A-4: the remediation ledger is written only from the dashboard and the
    # OAuth instance; the loop instance gets neither a write nor a read tool.
    remediation_ledger.register_tools(mcp, settings, allow_write=not auth_disabled())
    # B-3 / B-5: precedents_active (read) is on both instances;
    # precedent_propose (candidates only) only where the caller authenticated.
    # No instance gets a tool that approves or withdraws a precedent (ruling 2).
    # 6a (T-precedent-hints-on-decision-cards): precedent_search is a read
    # tool, but only the OAuth instance gets it; the loop instance does not,
    # and it is not added to mindwire-readonly (ADR-2026-12-06-26).
    # One evaluation for both flags (round-1 advisory 2), so they cannot diverge.
    caller_authenticated = not auth_disabled()
    precedents.register_tools(
        mcp, settings, allow_write=caller_authenticated, allow_search=caller_authenticated
    )

    # T-duet-secretary-decision-api PR-1: the read-only decision inbox for
    # Duet, only where the caller authenticated (ruling A msg-3047: the same
    # condition as chatroom_get_thread; M-4 still confines the relay
    # credential). Not on the loop instance, not in mindwire-readonly.
    decision_inbox.register_tools(mcp, settings, allow_read=caller_authenticated)

    # T-knowledge-category-voxel-mesh-inspection (msg-2417): searching is on
    # both instances; adding and deleting only where the caller
    # authenticated, so the loop cannot write or delete knowledge.
    knowledge.register_tools(mcp, settings, allow_write=not auth_disabled())

    # T-chatroom-relay-post-project-qualified-target (ruling msg-365):
    # chatroom_relay_post is on both instances, so the conductor can call it
    # over its tailnet connection; unauthenticated there, it sends no
    # authenticated_principal. Still not in mindwire-readonly (that proxy
    # lists tools by name; ADR-2026-12-06-26).
    chatroom_relay.register_tools(mcp, settings)

    # T-chatroom-relay-authenticated-post M-4: the middleware confining the
    # relay credential exists only where the caller had to authenticate.
    # T-verimend-m4-b-service-health: get_reconciliation_status returns
    # verimend's /runs/latest body unchanged, so it is only there too.
    # Not on the tailnet / loop instance, and not in mindwire-readonly.
    if not auth_disabled():
        chatroom_relay.register_scope_middleware(mcp, settings)
        verimend.register_tools(mcp, settings)

    # CodePyxis (spirrow-codepyxis T-codepyxis-v1 msg-064 ruling 2): the same
    # seven tools on both instances. Writes name the entry they came through:
    # public (OAuth; the verified principal goes with it) or tailnet.
    codepyxis.register_tools(
        mcp, settings, entry="tailnet" if auth_disabled() else "public"
    )

    # Host tasks, step 1 (T-host-task-request-with-human-approval): typed,
    # read-only probes. Registered on both instances: nothing here changes
    # the host, and the cost is bounded by hosts.limits.
    host.register_tools(mcp, settings)

    # Tier-C rules (T-tierc-rules-served-by-magickit rev.2): read-only git
    # plumbing on the spirrow-docs checkout. Both instances, like host.
    tierc_rules.register_tools(mcp, settings)

    # T-decision-material-readonly-tool: one thread's stored decision
    # material as five fixed fields. SELECT only, so both instances; the
    # schema is created once in main(), not on a read.
    decision_material.register_tools(mcp, settings)

    # ADR-2026-10-09-23 unit 4 (Magickit side). INV-0: registers nothing
    # unless settings.executor_pool_enabled is true.
    executor.register_tools(mcp, settings)

    # T48 stage 1 (spirrow-magickit/T-T48-stage1-identity-exclusive-claim):
    # registers nothing unless settings.identity_claim_enabled is true.
    identity_claim_tools.register_tools(mcp, settings)

    # Expose github-mcp via passthrough dispatcher (no-op unless PAT set)
    _install_github(mcp)

    logger.info(
        "MCP server created",
        name="magickit",
        cognilens_url=settings.cognilens_url,
        prismind_endpoint=settings.prismind_endpoint_resolved().display,
        lexora_url=settings.lexora_url,
    )

    return mcp


# Global MCP instance
mcp = create_mcp_server()


def main() -> None:
    """Run the MCP server."""
    settings = get_settings()

    host = os.environ.get("MAGICKIT_HOST", settings.host)
    port = int(os.environ.get("MAGICKIT_MCP_PORT", getattr(settings, "mcp_port", 8114)))
    transport_mode = os.environ.get("MAGICKIT_TRANSPORT_MODE", "http")

    logger.info(
        "Starting Magickit MCP server",
        host=host,
        port=port,
        transport=transport_mode,
        auth_disabled=auth_disabled(),
    )

    # T-decision-material-readonly-tool §4/§5: the decision-material and
    # label read paths are SELECT only, so the schema is made here, once,
    # before serving (the web app does the same in its lifespan).
    from magickit.core.escalation_labels import EscalationLabelStore

    decision_material.ensure_schema()
    EscalationLabelStore(db_path=settings.db_path).ensure_schema()

    if transport_mode == "http":
        # stateless_http=True: each POST /mcp is an independent transport,
        # so clients (claude.ai connector, Claude Code) don't need to
        # re-initialize after a service restart -- restart used to leave
        # stale session-ids client-side, producing 400 "Missing session ID"
        # on every subsequent POST until the user reconnected the connector.
        # Magickit has no per-session state to lose (each tool call builds
        # its own adapters), so statelessness is free.
        mcp.run(transport="http", host=host, port=port, stateless_http=True)
    elif transport_mode == "sse":
        mcp.run(transport="sse", host=host, port=port)
    else:
        raise ValueError(f"Unknown MAGICKIT_TRANSPORT_MODE: {transport_mode}")


if __name__ == "__main__":
    main()
