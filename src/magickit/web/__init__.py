"""Human-facing web surface served by Magickit.

Magickit is the front door for the browser (see ``chatroom_proxy`` for
why). Conclair stays a loopback-only leaf service.
"""

from __future__ import annotations

from magickit.web.board import router as board_router
from magickit.web.chatroom_digest import router as digest_router
from magickit.web.chatroom_proxy import close_client, router
from magickit.web.chatroom_view import router as chatroom_view_router
from magickit.web.chatroom_writes import router as writes_router
from magickit.web.decision_bulk import router as decision_bulk_router
from magickit.web.decision_summary import router as decision_summary_router
from magickit.web.decisions import router as decisions_router
from magickit.web.deploys import router as deploys_router
from magickit.web.escalation_labels import router as escalation_labels_router
from magickit.web.ledger import router as ledger_router
from magickit.web.nav import router as nav_router
from magickit.web.ops import router as ops_router
from magickit.web.precedents import router as precedents_router
from magickit.web.prs import router as prs_router
from magickit.web.stops import router as stops_router
from magickit.web.stops_view import router as stops_view_router

__all__ = [
    "router",
    "writes_router",
    "digest_router",
    "decision_summary_router",
    "decisions_router",
    "deploys_router",
    "escalation_labels_router",
    "precedents_router",
    "ops_router",
    "board_router",
    "decision_bulk_router",
    "prs_router",
    "stops_router",
    "stops_view_router",
    "nav_router",
    "ledger_router",
    "chatroom_view_router",
    "close_client",
]
