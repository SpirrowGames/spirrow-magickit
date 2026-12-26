"""FastAPI application entry point for Magickit."""

from __future__ import annotations

import asyncio
from contextlib import asynccontextmanager
from pathlib import Path
from typing import AsyncGenerator

import uvicorn
from fastapi import FastAPI
from fastapi.middleware.cors import CORSMiddleware
from fastapi.staticfiles import StaticFiles
from fastapi.templating import Jinja2Templates

from magickit import __version__
from magickit.adapters.prismind import set_prismind_entry_point
from magickit.api.routes import router, set_dependencies
from magickit.api.routes_v2 import router as router_v2, set_v2_dependencies
from magickit.api.websocket import router as ws_router, broadcast_to_project
from magickit.auth.jwt import JWTHandler
from magickit.auth.middleware import AuthMiddleware
from magickit.config import get_settings
from magickit.core.digest_producer import DigestProducer, sweep_forever
from magickit.core.gpu_gate import GpuGateBounds, GpuIdleGate
from magickit.core.event_publisher import EventPublisher
from magickit.core.lock_manager import LockManager
from magickit.core.migrations import MigrationManager
from magickit.core.notification_manager import NotificationManager
from magickit.core.project_manager import ProjectManager
from magickit.core.quota_codex_collector import start_quota_observe
from magickit.core.state_manager import StateManager
from magickit.core.stop_ledger import StopLedgerStore
from magickit.core.stop_ledger_watch import (
    StopLedgerStaleWatcher,
    discord_webhook_sender,
    watch_forever,
)
from magickit.core.task_queue import TaskQueue
from magickit.core.workspace_manager import WorkspaceManager
from magickit.utils.logging import configure_logging, get_logger
from magickit.mcp.tools import chatroom as chatroom_tools
from magickit.web import close_client as close_chatroom_ui_client
from magickit.web import digest_router as chatroom_digest_router
from magickit.web import (
    board_router,
    chatroom_view_router,
    decision_summary_router,
    decisions_router,
    deploys_router,
    escalation_labels_router,
    ledger_router,
    ops_router,
    nav_router,
    prs_router,
    stops_router,
    stops_view_router,
)
from magickit.web import router as chatroom_ui_router
from magickit.web.decision_bulk import router as decision_bulk_router
from magickit.web.label_stats import router as label_stats_router
from magickit.web.ownership_records import router as ownership_records_router
from magickit.web.tierc_rules import router as tierc_rules_router
from magickit.web.precedents_view import router as precedents_view_router
from magickit.web.precedent_usages import router as precedent_usages_router
from magickit.web import writes_router as chatroom_writes_router

logger = get_logger(__name__)

# Template directory path
TEMPLATES_DIR = Path(__file__).parent / "templates"
STATIC_DIR = Path(__file__).parent / "static"

# Templates instance (will be set during startup)
templates: Jinja2Templates | None = None


@asynccontextmanager
async def lifespan(app: FastAPI) -> AsyncGenerator[None, None]:
    """Application lifespan manager.

    Handles startup and shutdown events.
    """
    global templates

    settings = get_settings()

    # Configure logging
    configure_logging(
        level=settings.log_level,
        format_type=settings.log_format,
    )

    logger.info(
        "Starting Magickit",
        version=__version__,
        host=settings.host,
        port=settings.port,
    )

    # Bind settings for the chatroom gates. The MCP process does this via
    # register_tools; this process serves the browser write path, which runs
    # the same gates and would otherwise find them unconfigured.
    chatroom_tools.configure(settings)

    # Initialize state manager
    state_manager = StateManager(db_path=settings.db_path)
    await state_manager.initialize()

    # Run migrations
    logger.info("Running database migrations...")
    migration_manager = MigrationManager(db_path=settings.db_path)
    applied = await migration_manager.migrate()
    if applied:
        logger.info("Migrations applied", migrations=applied)
    else:
        logger.info("No new migrations to apply")

    # T-decision-material-readonly-tool §4/§5 (msg-11697 point 3): the
    # decision-material and label read paths are SELECT only, so the schema
    # (and the data directory) is created here, once, on the process-wide
    # stores the routes use.
    from magickit.web import decisions as decisions_web
    from magickit.web import escalation_labels as escalation_labels_web

    decisions_web._get_material_store().ensure_schema()
    escalation_labels_web._get_label_store().ensure_schema()

    # Initialize task queue
    task_queue = TaskQueue(
        state_manager=state_manager,
        max_concurrent=settings.task_max_concurrent,
        default_priority=settings.task_default_priority,
        max_retries=settings.task_max_retries,
    )
    await task_queue.initialize()

    # Phase 2: Initialize JWT handler
    jwt_handler = JWTHandler(
        secret_key=settings.jwt_secret,
        algorithm=settings.jwt_algorithm,
        access_token_expire_minutes=settings.jwt_expire_minutes,
        refresh_token_expire_days=settings.jwt_refresh_expire_days,
    )

    # Phase 2: Initialize managers
    workspace_manager = WorkspaceManager(state_manager)
    project_manager = ProjectManager(state_manager, workspace_manager)
    lock_manager = LockManager(state_manager)

    # Phase 2: Initialize notification manager
    notification_manager = NotificationManager(
        state_manager=state_manager,
        timeout=settings.webhook_timeout,
        max_retries=settings.webhook_max_retries,
    )

    # Phase 2: Initialize event publisher
    event_publisher = EventPublisher(
        state_manager=state_manager,
        notification_manager=notification_manager,
    )
    # Connect WebSocket broadcasting
    event_publisher.set_ws_broadcast(broadcast_to_project)

    # Set router dependencies
    set_dependencies(task_queue, settings)

    # Set Phase 2 router dependencies
    set_v2_dependencies(
        state_manager=state_manager,
        jwt_handler=jwt_handler,
        workspace_manager=workspace_manager,
        project_manager=project_manager,
        lock_manager=lock_manager,
    )

    # Store instances on app.state for access from routes
    app.state.state_manager = state_manager
    app.state.task_queue = task_queue
    app.state.jwt_handler = jwt_handler
    app.state.workspace_manager = workspace_manager
    app.state.project_manager = project_manager
    app.state.lock_manager = lock_manager
    app.state.notification_manager = notification_manager
    app.state.event_publisher = event_publisher
    app.state.auth_enabled = settings.auth_enabled

    # Chatroom thread digests. The producer is built unconditionally: the
    # on-demand route uses it even when the sweeper is off, and the
    # concurrency semaphore it holds is what keeps ten button presses from
    # becoming ten concurrent vLLM requests on the one GPU.
    app.state.digest_producer = DigestProducer(settings)

    # The sweeper is the only thing in Magickit that consumes the GPU
    # unprompted, so it is opt-in -- and it is started here and ONLY here.
    # `mcp_server.py` runs as two systemd units, so registering it there
    # would give three sweepers sharing one card and three disjoint
    # failure memories (the backoff table is in-memory by design; see
    # core/digest_producer.py).
    #
    # The task reference is held on app.state for two reasons: it is the
    # cancellation handle, and without a reference a long-lived task can be
    # garbage collected mid-flight. The existing `asyncio.create_task` sites
    # (notification_manager, event_publisher) do not hold one -- tolerable
    # for a fire-and-forget notification, not for this.
    #
    # The gate is built whether or not it is enabled: a disabled gate answers
    # "idle, gate_off" to everything, so there is one code path through the
    # sweeper rather than two. It is held on app.state because its per-reason
    # tally is the evidence for deciding whether the gate can eventually come
    # off -- see core/gpu_gate.py.
    app.state.digest_gpu_gate = GpuIdleGate(GpuGateBounds.from_settings(settings))

    app.state.digest_sweeper = None
    if settings.digest_sweeper_enabled:
        interval = settings.digest_sweep_interval_minutes * 60
        app.state.digest_sweeper = asyncio.create_task(
            sweep_forever(
                app.state.digest_producer,
                interval=interval,
                # A cycle that outlives its own interval is the
                # ops.PROBE_TIMEOUT lesson applied here.
                cycle_timeout=interval * 0.8,
                gate=app.state.digest_gpu_gate,
            )
        )
        logger.info(
            "Digest sweeper started",
            interval_minutes=settings.digest_sweep_interval_minutes,
            max_threads_per_cycle=settings.digest_max_threads_per_cycle,
            # Logged at startup so a sweeper that never runs can be told apart
            # from a sweeper that is being refused, before reading a single
            # cycle's line.
            gpu_idle_only=settings.digest_sweeper_gpu_idle_only,
            gpu_metrics_url=settings.digest_gpu_metrics_url,
            gpu_idle_samples=settings.digest_gpu_idle_samples,
        )
    else:
        # Logged rather than silent: "why is there no digest" must have an
        # answer in the log.
        logger.info(
            "Digest sweeper disabled", reason="digest.sweeper_enabled=false"
        )

    # Stall-ledger stale notice (core/stop_ledger_watch.py): the board's red
    # band for a host that stopped reporting is only seen by someone who opens
    # the board, so the same check runs here and posts to Discord. Started
    # here and ONLY here for the same reason as the digest sweeper above:
    # `mcp_server.py` runs as two systemd units, and starting it there would
    # post every notice three times. It always runs; with no webhook it sends
    # nothing, and says so once.
    webhook_url = settings.stop_ledger_discord_webhook_url
    if not webhook_url:
        logger.warning(
            "stop ledger stale notice disabled: no webhook",
            setting="MAGICKIT_STOP_LEDGER_DISCORD_WEBHOOK_URL",
        )
    stop_ledger_watcher = StopLedgerStaleWatcher(
        StopLedgerStore(db_path=settings.db_path),
        discord_webhook_sender(
            webhook_url,
            timeout=settings.webhook_timeout,
            max_retries=settings.webhook_max_retries,
        )
        if webhook_url
        else None,
    )
    app.state.stop_ledger_watcher = asyncio.create_task(
        watch_forever(
            stop_ledger_watcher,
            interval=settings.stop_ledger_watch_interval_seconds,
        )
    )

    # Quota observation, stage 1 (core/quota_codex_collector.py). Started here
    # and ONLY here, like the digest sweeper: `mcp_server.py` serves MCP and
    # must never wait on a log scan. With quota_observe unset this returns
    # None and touches neither the filesystem nor the database (INV-0).
    app.state.quota_collector = start_quota_observe(settings)

    # Registry sender (core/identity_registry_sender.py, T-chatroom-ops-pass-
    # identity PR-A1). Started here and ONLY here, like the digest sweeper:
    # `mcp_server.py` runs as two systemd units. Off by default; the OS lock
    # in the sender keeps a second process on the same host from sending.
    app.state.identity_sync = None
    app.state.identity_sync_conclair = None
    if settings.conclair_identity_sync_enabled:
        from magickit.adapters.chatroom import ChatroomAdapter
        from magickit.adapters.prismind_factory import prismind_adapter
        from magickit.core.identity_registry_sender import (
            IdentityRegistrySender,
            ProcessLock,
            StateFile,
            run_forever as identity_sync_forever,
        )

        state_path = settings.conclair_identity_sync_state_path
        conclair = ChatroomAdapter(
            base_url=settings.conclair_url, timeout=settings.conclair_timeout
        )
        # A background sender, not a request: no authenticated principal.
        prismind = prismind_adapter(settings, None)
        sender = IdentityRegistrySender(
            source=prismind.list_identities,
            conclair=conclair,
            state_file=StateFile(state_path),
            lock=ProcessLock(state_path + ".lock"),
            resend_seconds=settings.conclair_identity_sync_resend_seconds,
        )
        app.state.identity_sync_conclair = conclair
        app.state.identity_sync = asyncio.create_task(
            identity_sync_forever(
                sender, poll_seconds=settings.conclair_identity_sync_poll_seconds
            )
        )
        logger.info(
            "Identity registry sender started",
            poll_seconds=settings.conclair_identity_sync_poll_seconds,
            resend_seconds=settings.conclair_identity_sync_resend_seconds,
        )
    else:
        logger.info(
            "Identity registry sender disabled",
            reason="identity_sync.enabled=false",
        )

    # Initialize templates
    if TEMPLATES_DIR.exists():
        # web/ のページと同じ環境 (フィルタと global を共有する)。別の
        # 環境を作ると、共通の base.html が使う ``jst`` / ``now_utc`` が
        # Projects / Tasks ページでだけ無いことになる。
        from magickit.web.deps import templates as web_templates

        templates = web_templates

    logger.info("Magickit initialized successfully")

    yield

    # Shutdown
    logger.info("Shutting down Magickit")
    if app.state.digest_sweeper is not None:
        app.state.digest_sweeper.cancel()
        # `sweep_forever` re-raises CancelledError, so gather it rather than
        # awaiting it directly.
        await asyncio.gather(app.state.digest_sweeper, return_exceptions=True)
    if app.state.quota_collector is not None:
        app.state.quota_collector.cancel()
        await asyncio.gather(app.state.quota_collector, return_exceptions=True)
    if app.state.identity_sync is not None:
        app.state.identity_sync.cancel()
        await asyncio.gather(app.state.identity_sync, return_exceptions=True)
        await app.state.identity_sync_conclair.close()
    app.state.stop_ledger_watcher.cancel()
    await asyncio.gather(app.state.stop_ledger_watcher, return_exceptions=True)
    await close_chatroom_ui_client()
    await state_manager.close()


def create_app() -> FastAPI:
    """Create and configure the FastAPI application.

    Returns:
        Configured FastAPI app.
    """
    settings = get_settings()
    # Q-1 (r2 Obj-1-6): inconsistent Prismind endpoint settings stop startup
    # here rather than at the first Prismind call.
    from magickit.adapters.prismind_factory import check_startup_settings

    check_startup_settings(settings)
    # Q-1 (r4 §2.3): the entry point named in the ``prismind.call`` log
    # (the REST API and the web dashboard share this process).
    set_prismind_entry_point("api-web")

    app = FastAPI(
        title="Spirrow-Magickit",
        description="Orchestration layer for Spirrow Platform",
        version=__version__,
        lifespan=lifespan,
    )

    # CORS middleware
    app.add_middleware(
        CORSMiddleware,
        allow_origins=["*"],
        allow_credentials=True,
        allow_methods=["*"],
        allow_headers=["*"],
    )

    # Phase 2: Add auth middleware (will be configured in lifespan)
    # Note: We need to defer JWT handler creation to lifespan
    # For now, middleware will check app.state for configuration

    # Gated chatroom writes. Registered before the proxy so the three POST
    # routes are handled here -- with the role / naysayer / embodiment gates
    # -- instead of being forwarded to Conclair's own ungated form handlers.
    app.include_router(chatroom_writes_router)

    # On-demand digest generation. Same reason as the writes router above:
    # registered before the proxy so this POST is answered here -- Magickit
    # is the producer, and Cognilens and the GPU live on this side --
    # instead of being forwarded to a Conclair that has no such route and,
    # being a leaf, cannot have one.
    app.include_router(chatroom_digest_router)

    # 稼働状況 (ops) view. Claims "/dashboard" itself -- it answers the
    # question a human opens the dashboard to ask ("is anything running?"),
    # which the queue view below cannot: that one reports Magickit's own
    # SQLite task table, not the autonomous loop. The former companion page
    # `/dashboard/system` was retired by the Tier-C decision recorded on
    # T-dashboard-system-page-retirement-unfiled (msg-741, 2026-09-17); its
    # HTMX fragment endpoints and the Chatroom summary panel that only fed
    # into it were removed with it.
    app.include_router(ops_router)
    app.include_router(deploys_router)

    # The judgement page. Registered alongside ops (not inside it) because
    # the URL `/dashboard/decisions/{project}/{thread_id}` is the contract
    # the Discord alerts point at. Keeping the module separate makes "do
    # not fold this into ops" a structural fact instead of a comment
    # somebody has to remember.
    app.include_router(decisions_router)
    # PR ownership の判定記録の受け取り (T-pr-page-ownership-command-not-
    # wired 段階 C1)。`/v1/ownership/...` は他の route と重ならない。
    app.include_router(ownership_records_router)
    # 3 セグメント ∴ 判断ページ本体 (2) とも板 (1) とも衝突しない。
    app.include_router(decision_summary_router)
    # 「聞くべきだったか」ラベル: ラベル画面 (`/{project}/{thread_id}/label`、
    # 3 セグメント) と export (`/v1/escalation-labels`)。T-decision-page-
    # escalation-feedback-label 単位 A。
    app.include_router(escalation_labels_router)
    # ラベルの集計と根本対応の台帳 (`/dashboard/decisions/label-stats`、1
    # セグメントで param を持たない ∴ 判断ページ (2) とも板とも衝突しない)。
    # T-human-work-labels-and-discretion-precedents A2。
    app.include_router(label_stats_router)
    # まとめて承認 (`/dashboard/decisions/bulk`、1 セグメントで param を持たない
    # ∴ 判断ページ (2) とも板とも衝突しない)。T-precedent-hints-on-decision-cards D。
    app.include_router(decision_bulk_router)
    # 六ヶ条の配布口 (`GET /api/tierc-rules`、T-tierc-rules-served-by-magickit
    # rev.2 §2)。認証必須、PUBLIC_PATHS には入れない。
    app.include_router(tierc_rules_router)
    # 裁量の判例の承認画面 (`/dashboard/precedents`、人の扉)。承認の操作は
    # ここの POST だけが受け、どの MCP にも出さない (裁定 2)。
    # T-human-work-labels-and-discretion-precedents B2 (B-4)。
    app.include_router(precedents_view_router)
    # 判例の使用の記録の受け口 (`POST /v1/precedents/usages`、B-7)。
    app.include_router(precedent_usages_router)

    # The board: 「僕を待って止まっているもの」を 1 枚に。Claims
    # `/dashboard/decisions` itself, which used to be a 302 stub inside the
    # decisions router. The two routers share the prefix and do not
    # overlap: the board's paths are one segment (`/_board`, `/_lane`),
    # the judgement page's are two (`/{project}/{thread_id}`) -- so the
    # split is by shape, not by registration order.
    app.include_router(board_router)

    # PR 一覧: org の open PR から「マージ待ち」と「停滞」を。The board
    # reads an allowlist; this page reads the whole org (web/prs.py says why).
    app.include_router(prs_router)

    # 停止一覧の受け口 (`PUT /v1/stops/{host}`): mindwire の stall ledger が
    # 毎 tick に置く集合。停止ページ (`web/stops_view.py`) がこれを読む。
    app.include_router(stops_router)
    # 停止ページ (`/dashboard/stops`): stall ledger と動きのないループ。
    app.include_router(stops_view_router)
    # サイドバーの件数バッジ (全ページ)。
    app.include_router(nav_router)
    # Projects / Tasks (再設計 ③): Conclair のプロジェクトと Prismind の
    # タスク台帳。以前の 2 ページ (自前 SQLite の workspace / 実行キュー) の
    # 置き換え。そのデータと REST API (`/tasks`, `/workspaces`, `/projects/{id}`,
    # `/dashboard/stats`) は残してある。
    app.include_router(ledger_router)
    # Chatroom (再設計 ④): Conclair のスレッドを Magickit の見た目で読む・書く。
    # 書き込みはフォームから /ui/.../messages (chatroom_writes の gate) に送る。
    app.include_router(chatroom_view_router)

    # ADR-2026-10-09-23 unit 3: executor reports, turn requests, reservations.
    # INV-0: off (the default) means the router is not included -- every
    # /v1/executor-pool path is 404 and the store, and so its tables, are
    # never created. Imported here so the module is not even loaded when off.
    if settings.executor_pool_enabled:
        from magickit.executor_pool.api import router as executor_pool_router

        app.include_router(executor_pool_router)

    # Chatroom UI proxy. Registered BEFORE the /static mount on purpose:
    # Starlette matches routes in insertion order, and this router claims the
    # two Conclair assets (conclair.css / conclair.js) that would otherwise
    # fall into Magickit's own /static mount and 404 there.
    app.include_router(chatroom_ui_router)

    # Mount static files if directory exists
    if STATIC_DIR.exists():
        app.mount("/static", StaticFiles(directory=str(STATIC_DIR)), name="static")

    # Include Phase 1 routes
    app.include_router(router)

    # Include Phase 2 routes
    app.include_router(router_v2)

    # Include WebSocket routes
    app.include_router(ws_router)

    # Dashboard HTML routes.
    #
    # The former `/dashboard/system` page (and its per-panel HTMX fragments
    # `_stats` / `events` / `locks` / `queue`, plus the Chatroom summary
    # served by `web/chatroom_dashboard.py`) was retired by the Tier-C
    # decision on T-dashboard-system-page-retirement-unfiled (msg-741,
    # 2026-09-17). `/dashboard` itself is answered by `web/ops.py`.

    # `/dashboard/projects` と `/dashboard/tasks` は `web/ledger.py` (再設計 ③)。
    # 以前ここにあった 2 ページと、その部品の HTMX 断片 (`_projects` /
    # `_tasks` / `_task_stats` / `_tasks/{id}`) は外した。どれも古い 2 ページ
    # からしか呼ばれていなかった。自前 SQLite の workspace / project /
    # 実行キューのデータと REST API は残してある。

    # `/dashboard/events`, `/dashboard/locks`, `/dashboard/queue`: retired
    # with `/dashboard/system` — see the note above the ops router include.
    # State is still reachable via `/v1/tasks` and the state_manager.

    return app


# Create app instance
app = create_app()


def main() -> None:
    """Run the application."""
    settings = get_settings()

    uvicorn.run(
        "magickit.main:app",
        host=settings.host,
        port=settings.port,
        reload=settings.debug,
    )


if __name__ == "__main__":
    main()
