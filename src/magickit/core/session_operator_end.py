"""Stage 1 of the operator_end relay: principal + UDS relay, nothing exposed.

T-magickit-session-operator-end-relay (design v3 msg-3275, v3.1 msg-3277,
go msg after it; human ruling msg-3268, option B / stage 1).

``relay_operator_end`` builds Conclair's
``POST /v1/agent_sessions/{uuid}/operator_end`` body with a principal taken
only from the verified access token of the current request, and sends it over
Conclair's principal surface (UDS). It is an internal function: no MCP tool,
dashboard route or CLI entry calls it in stage 1, only tests do. Publishing it
is stage 2, gated on the four conditions of msg-3268.

Contract:

- The principal comes only from ``current_principal()``, read inside the
  function; no parameter selects it or the relay credential it is compared
  with. There is no principal parameter, so ``authenticated_principal=`` (or any other unknown
  keyword) is a ``TypeError`` raised before the body runs. The top-level keys
  ``authenticated_principal`` / ``principal`` / ``principal_id`` of
  ``evidence`` and of a dict ``ruling`` are refused as
  ``PrincipalFieldForbidden``: they are not an override path (those values
  are independent fields of the body, and the outer
  ``authenticated_principal`` is set directly from ``current_principal()``),
  but accepting them would tell a caller that a principal can be chosen.
  Nested values are not inspected and are sent unchanged.
- ``cc_session_uuid`` must be a hyphenated hex UUID (``8-4-4-4-12``, either
  case), so no value can carry a path segment such as ``.`` or ``..``
  (``InvalidArgument``, nothing sent).
- Order: argument checks, principal checks, then the socket check, then one UDS send. Nothing
  is ever sent over TCP.
- Every return value has an ``outcome`` of ``not_sent`` (refused here,
  nothing sent), ``result_unknown`` (the send failed in transport; whether
  Conclair ended the row is unknown) or ``upstream_response`` (the HTTP status
  and the whole JSON body, unchanged; a non-JSON body is dropped to ``None``
  and only its ``content_type`` is returned).
- Stateless: nothing is stored. The log line carries the uuid, the outcome and
  the HTTP status only -- never the body, the evidence or the principal.

``result_unknown`` and calling again: Conclair is idempotent per row, but a
second call is NOT a reconciliation of the first. It is a re-execution that
ends the row if it is still open. Its answer is about the second call only:
``ended`` means the second call performed the transition (the first may
still have reached Conclair and failed before committing), and
``already_ended`` means the row was already ended, by the first call or by
another operator. Neither says whether the first call reached Conclair.
Before calling again the caller must confirm the ruling is still in force.

Not covered: this ends a Conclair session row only. It does not release or
recover a Magickit identity claim (ADR-2026-12-08-27 is a separate concern).
The relay does not vouch for ``evidence`` / ``claimed_os_user`` (untrusted
input that Conclair checks against the row), nor for ``ruling``: whether the
ruling covers this row is the caller's responsibility.

Reader and fallback surface (OBL-CHATROOM-PRODUCER-READER-SURFACE): this posts
into no chatroom thread. The reader of the result is the caller, to whom it is
returned directly.
"""

from __future__ import annotations

import json
from typing import Any

import httpx

from magickit.adapters.chatroom import (
    ChatroomAdapter,
    PrincipalSurfaceUnavailable,
    is_session_uuid,
)
from magickit.utils.logging import get_logger

logger = get_logger(__name__)

PRINCIPAL_KEYS: frozenset[str] = frozenset(
    {"authenticated_principal", "principal", "principal_id"}
)


def _current_principal() -> str | None:
    """The verified principal of the current request (indirection for tests)."""
    from magickit.mcp.tools.chatroom_relay import current_principal

    return current_principal()


def _configured_relay_principal() -> str:
    """The configured ``chatroom_relay_principal`` (indirection for tests)."""
    from magickit.config import get_settings

    return get_settings().chatroom_relay_principal


def _not_sent(error_type: str, error: str) -> dict[str, Any]:
    return {"outcome": "not_sent", "error_type": error_type, "error": error}


def _principal_field_refusal(evidence: Any, ruling: Any) -> dict[str, Any] | None:
    """Refuse a principal key at the top level of ``evidence`` / dict ``ruling``.

    Pinned by tests/unit/test_session_operator_end_relay.py::test_principal_key_in_dict_refused.
    """
    for name, value in (("evidence", evidence), ("ruling", ruling)):
        if isinstance(value, dict):
            found = sorted(PRINCIPAL_KEYS.intersection(value))
            if found:
                return _not_sent(
                    "PrincipalFieldForbidden",
                    f"{name} must not carry {', '.join(found)}: the principal "
                    "comes only from the authenticated request",
                )
    return None


async def relay_operator_end(
    cc_session_uuid: str,
    evidence: Any,
    ruling: Any,
    claimed_os_user: str,
    *,
    adapter: ChatroomAdapter,
) -> dict[str, Any]:
    """Relay one operator_end to Conclair's principal surface.

    ``adapter`` (the Conclair adapter carrying the socket) is the only
    keyword-only dependency. The principal is read from ``current_principal()``
    and the relay credential from settings, both inside this function; the
    relay credential is refused here because the M-4 middleware does not run
    for an internal call. Passing ``principal_source=`` or
    ``relay_principal=`` is a ``TypeError``
    (tests/unit/test_session_operator_end_relay.py::test_removed_dependency_keywords_are_type_error).

    See the module docstring for the contract. Pinned by
    tests/unit/test_session_operator_end_relay.py.
    """
    refusal = _principal_field_refusal(evidence, ruling)
    if refusal is None and not is_session_uuid(cc_session_uuid):
        refusal = _not_sent("InvalidArgument", "cc_session_uuid must be a hyphenated hex UUID")
    principal = _current_principal() if refusal is None else None
    if refusal is None and principal is None:
        refusal = _not_sent("PrincipalMissing", "no verified principal on this request")
    relay_principal = _configured_relay_principal() if refusal is None else ""
    if refusal is None and relay_principal and principal == relay_principal:
        refusal = _not_sent(
            "RelayPrincipalForbidden", "the relay credential may not end sessions"
        )
    if refusal is None:
        body = {
            "authenticated_principal": principal,
            "claimed_os_user": claimed_os_user,
            "ruling": ruling,
            "evidence": evidence,
        }
        try:
            content = json.dumps(body, allow_nan=False).encode("utf-8")
        except (TypeError, ValueError):
            refusal = _not_sent("BodyNotSerializable", "the request body is not JSON")
    if refusal is not None:
        _log(cc_session_uuid, refusal["outcome"], None)
        return refusal

    try:
        status, payload, content_type = await adapter.operator_end(cc_session_uuid, content)
    except PrincipalSurfaceUnavailable:
        out = _not_sent(
            "PrincipalSurfaceUnavailable",
            "operator_end needs conclair_principal_socket; there is no TCP path",
        )
        _log(cc_session_uuid, out["outcome"], None)
        return out
    except httpx.HTTPError as e:
        out = {
            "outcome": "result_unknown",
            "error_type": type(e).__name__,
            "error": "the request may or may not have reached Conclair; calling "
            "again re-executes (ends the row if still open), it does not "
            "reconcile this call",
        }
        _log(cc_session_uuid, out["outcome"], None)
        return out

    _log(cc_session_uuid, "upstream_response", status)
    return {
        "outcome": "upstream_response",
        "http_status": status,
        "body": payload,
        "content_type": content_type,
    }


def _log(cc_session_uuid: Any, outcome: str, http_status: int | None) -> None:
    logger.info(
        "operator_end relay",
        cc_session_uuid=cc_session_uuid if isinstance(cc_session_uuid, str) else None,
        outcome=outcome,
        http_status=http_status,
    )
