"""Authenticated relay post: the Magickit-side checks.

T-chatroom-relay-authenticated-post (design v3, msg-2276; go msg after it).
The relay lets the mindwire daemon, holding a dedicated credential, post a
``report`` into a thread that the origin thread references, on behalf of the
persona whose turn it is on the origin thread.

The checks that decide whether a relay is legitimate (origin not terminal,
``head_msg_id`` is the last non-relay message, its ``next_participant`` is the
persona, ``target`` was referenced by an authenticated non-relay message,
duplicate key) are performed by Conclair inside one transaction, under the
same thread lock ordinary posts take. Magickit cannot perform them correctly:
it does not hold that lock. What Magickit checks here is:

- the caller's principal (derived only from the verified access token, never
  from an argument) is the configured relay principal;
- the persona is on the relay allow-list, compared by exact canonical name
  with no normalization (ADR-11 point in msg-2263);
- every identifier that goes into the server-built header is representable
  (whole-string match, no CR/LF);
- the body does not already carry the relay marker.

Conclair repeats the persona, identifier and marker checks itself (v0.6
Obj-5-1: the server verifies on its own); the Magickit copies fail early with
the same ``error_type`` so the caller sees one vocabulary.

ADR-09 D-4 (msg-2263 addition): the principal is compared only with the
configured principal value. It is never written to ``author`` and never
compared with ``author``.
"""

from __future__ import annotations

import re
from typing import Any

RELAY_TOOL_NAME = "chatroom_relay_post"

# Obj-1-4 (fix_cut): Bohr only. Widening this set is a contract change and
# goes through a PR, not configuration.
RELAY_PERSONAS: frozenset[str] = frozenset({"Bohr"})

RELAY_MARKER = "mindwire:relay"

# Obj-1-5 / Obj-2-1: identifiers that end up in the header. Always applied
# with ``fullmatch`` and ``re.ASCII`` -- ``$`` with ``match`` would accept a
# trailing newline, and ``[0-9]`` without ASCII is still ASCII-only but
# ``\d`` would not be, so the classes are spelled out.
_NAME_RE = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]{0,199}", re.ASCII)
_HEAD_RE = re.compile(r"msg-[0-9]+", re.ASCII)

PRINCIPAL_GOOGLE_PREFIX = "google:"


def relay_error(error_type: str, message: str, **details: Any) -> dict[str, Any]:
    """The error envelope Conclair uses, so both layers read the same."""
    out: dict[str, Any] = {"error_type": error_type, "error": message}
    if details:
        out["details"] = details
    return out


def identifier_representable(value: object, *, kind: str) -> bool:
    """Can ``value`` be written into the relay header unambiguously?

    ``kind`` is ``"head"`` for a msg id, anything else for a
    project / thread / persona name. CR and LF are refused on their own,
    independently of the pattern, so a later edit to the pattern cannot
    reopen a multi-line header (Obj-2-1).

    Pinned by tests/unit/test_chatroom_relay.py::test_identifier_rejects_line_breaks_and_lookalikes.
    """
    if not isinstance(value, str):
        return False
    if "\r" in value or "\n" in value:
        return False
    pattern = _HEAD_RE if kind == "head" else _NAME_RE
    return pattern.fullmatch(value) is not None


def principal_from_access_token(token: Any) -> str | None:
    """``google:<email>`` from a verified Google access token, else None.

    Only a verified email counts: Google's userinfo reports
    ``verified_email``; anything other than ``True`` yields None, which every
    caller treats as "no principal" (fail-closed).

    Pinned by tests/unit/test_chatroom_relay.py::test_principal_requires_verified_email.
    """
    if token is None:
        return None
    claims = getattr(token, "claims", None)
    if not isinstance(claims, dict):
        return None
    email = claims.get("email")
    if not isinstance(email, str) or not email.strip():
        return None
    user_data = claims.get("google_user_data")
    if not isinstance(user_data, dict) or user_data.get("verified_email") is not True:
        return None
    return PRINCIPAL_GOOGLE_PREFIX + email.strip()


def check_relay_principal(principal: str | None, configured: str) -> dict[str, Any] | None:
    """Refuse unless ``principal`` equals the configured relay principal.

    An empty configuration refuses every relay (fail-closed). Exact match.

    Pinned by tests/unit/test_chatroom_relay.py::test_principal_check_fail_closed.
    """
    if not configured:
        return relay_error(
            "RelayPrincipalNotAllowed",
            "relay is disabled: chatroom_relay_principal is not configured",
        )
    if principal is None or principal != configured:
        return relay_error(
            "RelayPrincipalNotAllowed",
            "the authenticated principal is not the relay principal",
        )
    return None


def check_relay_request(
    *,
    origin_project: str,
    origin_thread: str,
    head_msg_id: str,
    persona: str,
    target: str,
    content: str,
) -> dict[str, Any] | None:
    """The request-shape checks Magickit can do without the thread lock.

    Returns the first refusal, or None. Pinned by the
    ``test_request_check_*`` tests in tests/unit/test_chatroom_relay.py.
    """
    for kind, field, value in (
        ("name", "origin_project", origin_project),
        ("name", "origin_thread", origin_thread),
        ("head", "head_msg_id", head_msg_id),
        ("name", "persona", persona),
        ("name", "target", target),
    ):
        if not identifier_representable(value, kind=kind):
            return relay_error(
                "RelayIdentifierNotRepresentable",
                f"{field} cannot be written into the relay header",
                field=field,
            )
    # ADR-11 point (msg-2263): exact canonical name, no normalization.
    if persona not in RELAY_PERSONAS:
        return relay_error(
            "RelayRoleNotAllowed",
            f"persona {persona!r} may not be relayed",
            persona=persona,
        )
    if not isinstance(content, str) or RELAY_MARKER in content.lower():
        return relay_error(
            "RelayMarkerInBody",
            f"content must not contain {RELAY_MARKER!r}",
        )
    return None
