"""Escalation label write tool — OAuth instance only.

thread: spirrow-magickit ``T-human-work-labels-and-discretion-precedents``
(Bohr 設計 v1 A-7 msg-2312、v2 A-7 改 / B-3 改 msg-2314、Einstein の go msg-2317)。

``escalation_label_write`` lets Fermi (the claude.ai connector, which reaches
the OAuth instance) record a label for a card **only where Takahito's words
exist** (Takahito ruling 5, 2026-12-08). It is registered the same way as
``deploy_approve``: on the OAuth instance only. On the unauthenticated loop
instance the tool does not exist, so the loop cannot label its own escalations.

The checks are the dashboard's (``_write_label`` in
:mod:`magickit.web.escalation_labels`), plus two that only this door has:

- the writer is the verified OAuth subject (``sub``); without one the call is
  refused and nothing is written -- including when the token context is
  unavailable or carries no token
  (``tests/unit/test_human_work_labels.py::test_registered_tool_refuses_without_verified_subject``;
  the recorded identity is pinned by
  ``tests/unit/test_human_work_labels.py::test_registered_tool_records_the_token_subject``);
- the basis msg exists in that project/thread and the quote is a substring of
  its body; if Conclair cannot be read the call is refused
  (``tests/unit/test_human_work_labels.py::test_oauth_basis_refusals``).
"""

from __future__ import annotations

from typing import Any

from fastmcp import FastMCP

from magickit.config import Settings
from magickit.utils.logging import get_logger
from magickit.web import escalation_labels as labels

logger = get_logger(__name__)


def _token_actor() -> dict[str, Any] | None:
    """The verified OAuth subject of this call, or ``None``."""
    from fastmcp.server.dependencies import get_access_token

    try:
        token = get_access_token()
    except Exception as e:  # noqa: BLE001 - no token = not verified
        logger.warning("escalation_label_write: access token unavailable", error=str(e))
        return None
    if token is None:
        return None
    return labels.oauth_actor(
        getattr(token, "claims", None) or {}, getattr(token, "client_id", None)
    )


def register_tools(mcp: FastMCP, settings: Settings, *, allow_write: bool) -> None:
    """Register ``escalation_label_write`` when ``allow_write`` is true.

    ``allow_write`` is false on the unauthenticated instance, and then the
    tool is *not registered* (``deploy_approve`` の分け方と同じ)
    (``tests/unit/test_human_work_labels.py::test_label_write_tool_absent_without_auth``).
    """
    del settings  # 読む設定は無い (形を他の register_tools と揃える)
    if not allow_write:
        logger.info("Escalation label write tool not registered (unauthenticated instance)")
        return

    @mcp.tool()
    async def escalation_label_write(
        project: str,
        thread_id: str,
        target_msg_id: str,
        label: str,
        basis_project: str,
        basis_thread_id: str,
        basis_msg_id: str,
        basis_quote: str,
        anchor_msg_id: str = "",
        cause: str = "",
        note: str = "",
        tags: list[str] | None = None,
        fix_ref: str = "",
    ) -> dict[str, Any]:
        """Record whether a card that reached the human needed the human.

        USE THIS ONLY WHEN Takahito has said, in a chatroom message, how this
        card should be labelled. Quote his words in `basis_quote` and name that
        message in `basis_*`. Without such words, do not call this.

        Args:
            project / thread_id: the thread the card belongs to.
            target_msg_id: the label target (the three-role msg).
            label: "should_ask" (人が必要だった) / "should_not_ask"
                (不要だった) / "borderline" (微妙) / "cleared".
            anchor_msg_id: the stop msg the card was raised on, for cards
                that did not end in an explicit human handoff.
            cause: why the human was not needed. One of cross_thread_post,
                thread_open, readonly_check, redecided,
                mechanism_false_positive, discretion, human_only, other.
                Required for should_not_ask / borderline on every route
                except next_human; `other` requires `note`.
            note: one line, up to 200 characters.
            tags: reason tags, as on the dashboard form.
            fix_ref: optional, the root fix that covers this card, as
                "<project>/<thread_id>".
            basis_project / basis_thread_id / basis_msg_id: the message
                that carries Takahito's words.
            basis_quote: Takahito's words, 1-200 characters, copied from that
                message's body (checked as a substring).

        Returns:
            {"ok": true, "wrote": bool, "row": {...}} or
            {"ok": false, "error_type", "message"}. Nothing is written on a
            refusal.
        """
        return await labels.oauth_label_write(
            actor=_token_actor(),
            project=project,
            thread_id=thread_id,
            target_msg_id=target_msg_id,
            label=label,
            anchor_msg_id=anchor_msg_id,
            cause=cause,
            note=note,
            tags=tags,
            basis_project=basis_project,
            basis_thread_id=basis_thread_id,
            basis_msg_id=basis_msg_id,
            basis_quote=basis_quote,
            fix_ref=fix_ref,
        )
