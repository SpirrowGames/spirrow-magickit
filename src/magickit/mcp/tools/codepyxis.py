"""CodePyxis, the evidence-backed code findings store, through Magickit.

spirrow-codepyxis T-codepyxis-v1, stage 3 (msg-064 and msg-065, Takahito
approved 2026-12-18). CodePyxis's own rules: spirrow-codepyxis
``docs/design.md`` sections 7, 13 and 14.

- **Seven tools, on both instances** (msg-064 ruling 2). Four reads:
  ``codepyxis_search`` / ``codepyxis_get_finding`` / ``codepyxis_list_sources``
  / ``codepyxis_list_review_queue``. Three writes: ``codepyxis_add_finding`` /
  ``codepyxis_verify_finding`` / ``codepyxis_flag_finding``.
- **One Unix socket**, ``settings.codepyxis_socket`` (``codepyxis.socket`` in
  the config yaml). Empty: every tool answers ``CodePyxisNotConfigured``
  before it looks at its arguments or asks the identity registry, and
  ``service_health`` reports ``disabled``. CodePyxis checks the connecting
  uid with ``SO_PEERCRED``; this process's uid (sgadmin) is in its
  ``CODEPYXIS_PEER_UIDS`` (msg-065).
- **Writes name the entry they came through.** The authenticated instance
  sends ``X-CodePyxis-Entry: public`` and the verified principal of the
  request (``google:<email>``, read only from the access token, never from an
  argument) as ``X-CodePyxis-Principal``. The unauthenticated (tailnet /
  loop) instance sends ``tailnet`` and no principal. CodePyxis records both in
  its append-only audit. They prove no more than "Magickit said so": any
  sgadmin process can reach the socket (design section 14).
- **Writes need identity, role and embodiment.** The identity is
  self-declared, as in the chatroom (msg-064). The role is checked against the
  identity's ``allowed_roles`` by the chatroom's own gate
  (``chatroom._check_role_allowed``). An identity the registry does not know
  is refused here, unlike a chatroom post, because CodePyxis stores the role
  and the role must have been checked. Identity ``human`` (by its ADR-11 key)
  is refused: only the CodePyxis CLI on the server writes as ``human``.
- **Bodies pass through unchanged.** CodePyxis owns their shape; choosing
  fields here would drop the ones it adds later. A refusal from CodePyxis
  comes back as ``{"error_type": "CodePyxisRefused", "status": n, "body":
  ...}``: ``body`` is the decoded JSON value as it was, whatever it is (an
  object, a list, a string), or ``null`` when the body does not decode as
  JSON (an HTML page, a bare stack trace). This is a JSON / non-JSON rule,
  not a filter: text inside a JSON value is passed on. A socket that cannot
  be reached
  comes back as ``CodePyxisUnavailable`` with a fixed category and no
  exception text (``service_health`` and the reads are on the
  unauthenticated instance too).
"""

from __future__ import annotations

import asyncio
import re
from typing import Any, Literal
from urllib.parse import quote

import httpx
from fastmcp import FastMCP

from magickit.config import Settings
from magickit.core.identity_normalize import normalize_identity_key
from magickit.mcp.tools import chatroom as _chatroom
from magickit.mcp.tools.chatroom_relay import current_principal
from magickit.utils.logging import get_logger

logger = get_logger(__name__)

ENTRY_HEADER = "X-CodePyxis-Entry"
PRINCIPAL_HEADER = "X-CodePyxis-Principal"
ENTRIES = ("public", "tailnet")

READ_TOOLS = (
    "codepyxis_search",
    "codepyxis_get_finding",
    "codepyxis_list_sources",
    "codepyxis_list_review_queue",
)
WRITE_TOOLS = ("codepyxis_add_finding", "codepyxis_verify_finding", "codepyxis_flag_finding")
TOOL_NAMES = READ_TOOLS + WRITE_TOOLS

#: The host part of every request URL. Over a Unix socket it names nothing;
#: CodePyxis ignores it.
BASE_URL = "http://codepyxis"

#: Tests put an ``httpx.MockTransport`` here. None in production: the socket.
_transport: httpx.AsyncBaseTransport | None = None

# CodePyxis's finding id, ``F-<n>``. Checked here so that nothing a caller
# sends can change the request path (``F-1/../../admin/...``).
_FINDING_ID = re.compile(r"F-[1-9][0-9]{0,18}", re.ASCII)


def _error(error_type: str, message: str, **extra: Any) -> dict[str, Any]:
    return {"error_type": error_type, "error": message, **extra}


def _error_category(exc: Exception) -> str:
    """A fixed word for a transport failure. The exception text stays in the log."""
    if isinstance(exc, httpx.TimeoutException):
        return "timeout"
    if isinstance(exc, httpx.ConnectError):
        return "connect_error"
    if isinstance(exc, httpx.HTTPError):
        return "http_error"
    return "unexpected_error"


def _client(settings: Settings) -> httpx.AsyncClient:
    transport = _transport or httpx.AsyncHTTPTransport(uds=settings.codepyxis_socket)
    return httpx.AsyncClient(
        base_url=BASE_URL, transport=transport, timeout=settings.codepyxis_timeout
    )


async def _call(
    settings: Settings,
    method: str,
    path: str,
    *,
    params: list[tuple[str, str]] | None = None,
    json: dict[str, Any] | None = None,
    headers: dict[str, str] | None = None,
) -> dict[str, Any]:
    """One request to CodePyxis; its body unchanged, or an error envelope."""
    if (off := _not_configured(settings)) is not None:
        return off
    try:
        async with _client(settings) as client:
            response = await client.request(method, path, params=params, json=json, headers=headers)
    except Exception as exc:  # noqa: BLE001 - reported as a value
        logger.warning("codepyxis: request failed", path=path, error=str(exc))
        return _error("CodePyxisUnavailable", _error_category(exc))
    try:
        body: Any = response.json()
    except ValueError:
        body = None
    if response.is_success and isinstance(body, dict):
        return body
    if response.is_success:
        return _error("CodePyxisMalformed", "CodePyxis answered with something other than a JSON object")
    return {"error_type": "CodePyxisRefused", "status": response.status_code, "body": body}


def _finding_path(finding_id: str, suffix: str = "") -> str | None:
    if not isinstance(finding_id, str) or not _FINDING_ID.fullmatch(finding_id):
        return None
    return f"/findings/{quote(finding_id, safe='')}{suffix}"


def _bad_finding_id(finding_id: object) -> dict[str, Any]:
    return _error(
        "InvalidFindingId",
        f"not a finding id: {finding_id!r} (expected F- and a positive decimal number "
        "without leading zeros, at most 19 digits, e.g. F-12)",
    )


def _not_configured(settings: Settings) -> dict[str, Any] | None:
    """The disabled answer, checked first by every tool: before the arguments,
    the identity registry and the principal (PR #189 gate round 1 Obj-1)."""
    if settings.codepyxis_socket:
        return None
    return _error("CodePyxisNotConfigured", "codepyxis.socket is empty: CodePyxis is not wired in")


async def _writer(
    *, identity: str, role: str, embodiment: str, entry: str
) -> tuple[dict[str, Any] | None, dict[str, Any] | None, dict[str, str] | None]:
    """Check the actor and build the entry headers: (error, actor, headers)."""
    for name, value in (("identity", identity), ("role", role), ("embodiment", embodiment)):
        if not isinstance(value, str) or not value.strip():
            return _error("ActorRequired", f"{name} is required for a CodePyxis write"), None, None
    if normalize_identity_key(identity) in _chatroom.HUMAN_IDENTITY_NAMES:
        return (
            _error(
                "HumanWritesAreCliOnly",
                "identity 'human' writes to CodePyxis only with its CLI on the server "
                "(T-codepyxis-v1 msg-064); a relay never acts as human",
            ),
            None,
            None,
        )
    decision = await _chatroom._check_role_allowed(author=identity, role=role)
    if decision.error is not None:
        return decision.error, None, None
    if decision.role is None:
        return (
            _error(
                "IdentityNotRegistered",
                f"identity {identity!r} is not in the identity registry, so its role "
                "cannot be checked; CodePyxis records the role, so the write is refused",
            ),
            None,
            None,
        )
    headers = {ENTRY_HEADER: entry}
    if entry == "public":
        principal = current_principal()
        if principal is None:
            return (
                _error(
                    "PrincipalUnavailable",
                    "this instance authenticates its callers, but this request carries no "
                    "verified principal; CodePyxis needs it to record the write",
                ),
                None,
                None,
            )
        headers[PRINCIPAL_HEADER] = principal
    actor = {"identity": identity, "role": decision.role, "embodiment": embodiment}
    return None, actor, headers


def _list_params(**lists: list[str] | None) -> list[tuple[str, str]]:
    return [(name, value) for name, values in lists.items() for value in (values or [])]


async def check_health(settings: Settings) -> dict[str, Any]:
    """``service_health``'s item: ``GET /health`` over the socket.

    ``healthy`` only for 200 with ``status: ok`` (CodePyxis says ``degraded``
    when its store is unusable). ``disabled`` (outside the health ratio) when
    the socket is not configured.
    """
    socket = settings.codepyxis_socket
    if not socket:
        return {"status": "disabled", "reason": "codepyxis.socket is empty"}
    loop = asyncio.get_running_loop()
    start = loop.time()
    out: dict[str, Any] = {"socket": socket}
    try:
        async with _client(settings) as client:
            response = await client.get("/health")
    except Exception as exc:  # noqa: BLE001 - health reports, it does not raise
        logger.warning("codepyxis: /health failed", error=str(exc))
        out.update(status="error", error=_error_category(exc))
    else:
        try:
            reported = response.json().get("status")
        except (ValueError, AttributeError):
            reported = None
        healthy = response.status_code == 200 and reported == "ok"
        out["status"] = "healthy" if healthy else "unhealthy"
        if not healthy:
            out["error"] = f"HTTP {response.status_code}, status {reported!r}"
    out["response_time_ms"] = round((loop.time() - start) * 1000, 2)
    return out


def register_tools(mcp: FastMCP, settings: Settings, *, entry: str) -> None:
    """Register the seven tools. ``entry`` is ``public`` on the authenticated
    instance and ``tailnet`` on the unauthenticated one (``mcp_server.py``)."""
    if entry not in ENTRIES:
        raise ValueError(f"unknown CodePyxis entry {entry!r}")

    @mcp.tool(name="codepyxis_search")
    async def codepyxis_search(
        q: str = "",
        source: list[str] | None = None,
        state: list[str] | None = None,
        tag: list[str] | None = None,
        license_class: list[str] | None = None,
        version: str | None = None,
        verified_only: bool = False,
        limit: int = 20,
    ) -> dict[str, Any]:
        """Search CodePyxis findings: code facts with evidence pinned to file and line.

        USE THIS WHEN: you need what is already known about a code question
        (Unreal Engine, Box3D, VoxelWorld): how something works, where it is
        defined, why it behaves so. Read a hit with ``codepyxis_get_finding``.

        Keyword search for now (no embeddings until stage 4; the result's
        ``notice`` says so). Results carry locations, never quoted code.

        Args:
            q: Words to search for (question, conclusion, tags, evidence
                paths and symbols). Empty lists by recency.
            source: Only findings with evidence in these sources (e.g. "ue").
            state: Only these states (draft, unverified, verified,
                refuted, superseded). Default: unverified and verified.
                "Possibly stale" and "disputed" are not states but marks,
                in each result's ``flags`` (``stale`` / ``disputed``).
            tag: Only findings with these tags.
            license_class: Only these license classes (ue-eula, mit, internal).
            version: Only findings whose evidence cites this snapshot (e.g.
                "5.7.3"), combined with ``source`` on the same source.
            verified_only: Only verified findings.
            limit: At most this many results.

        Returns:
            CodePyxis's ``/search`` body unchanged (``results``, ``notice``,
            ...), or an error envelope (see the module docstring).
        """
        if (off := _not_configured(settings)) is not None:
            return off
        params = _list_params(source=source, state=state, tag=tag, license_class=license_class)
        params += [("q", q), ("verified_only", "true" if verified_only else "false"), ("limit", str(limit))]
        if version is not None:
            params.append(("version", version))
        return await _call(settings, "GET", "/search", params=params)

    @mcp.tool(name="codepyxis_get_finding")
    async def codepyxis_get_finding(finding_id: str, public_safe: bool = False) -> dict[str, Any]:
        """Read one CodePyxis finding: its conclusion, state, evidence and history.

        USE THIS WHEN: a search hit or a reference names a finding (F-<n>)
        and you need its evidence before relying on it. Check ``state``
        (only ``verified`` has been confirmed by a second identity) and
        ``flags`` (``stale``: the code may have moved; ``disputed``: someone
        raised a doubt that is not resolved).

        Args:
            finding_id: The finding's id, e.g. "F-1".
            public_safe: Leave out the quoted code (paths, symbols and the
                conclusion only), e.g. when the answer goes somewhere the
                source's license does not reach.

        Returns:
            CodePyxis's ``/findings/{id}`` body unchanged, or an error envelope.
        """
        if (off := _not_configured(settings)) is not None:
            return off
        path = _finding_path(finding_id)
        if path is None:
            return _bad_finding_id(finding_id)
        return await _call(
            settings, "GET", path, params=[("public_safe", "true" if public_safe else "false")]
        )

    @mcp.tool(name="codepyxis_list_sources")
    async def codepyxis_list_sources() -> dict[str, Any]:
        """List the code sources CodePyxis knows (repository, license class,
        attribution) and their snapshots (the versions evidence may cite).

        USE THIS WHEN: you are about to save evidence and need the source
        name and a commit or version it accepts.

        Returns:
            CodePyxis's ``/sources`` body unchanged, or an error envelope.
        """
        if (off := _not_configured(settings)) is not None:
            return off
        return await _call(settings, "GET", "/sources")

    @mcp.tool(name="codepyxis_list_review_queue")
    async def codepyxis_list_review_queue(limit: int = 50) -> dict[str, Any]:
        """List CodePyxis findings waiting for a second look: unverified,
        possibly stale, and disputed.

        USE THIS WHEN: you have time to verify or refute other identities'
        findings (``codepyxis_verify_finding``).

        Args:
            limit: At most this many per list.

        Returns:
            CodePyxis's ``/review-queue`` body unchanged, or an error envelope.
        """
        if (off := _not_configured(settings)) is not None:
            return off
        return await _call(settings, "GET", "/review-queue", params=[("limit", str(limit))])

    @mcp.tool(name="codepyxis_add_finding")
    async def codepyxis_add_finding(
        identity: str,
        role: str,
        embodiment: str,
        question: str,
        conclusion: str,
        evidence: list[dict[str, Any]] | None = None,
        sources: list[str] | None = None,
        tags: list[str] | None = None,
        supersedes: str | None = None,
        origin: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        """Save a code finding with its evidence in CodePyxis.

        USE THIS WHEN: you established a fact about code that others will
        need again, and you can point at the lines that show it. Put judgment
        and history in Prismind instead; CodePyxis holds what code positions
        can show.

        The evidence is checked against the code at once. Without evidence,
        or while any evidence fails the check, the finding stays a draft.
        Another identity must verify it before it counts as verified. Do not
        paste code into the conclusion (more than 6 lines in a code block is
        refused): cite it as evidence.

        Args:
            identity: Who writes (e.g. "Bohr"). Not "human": a person writes
                with the CodePyxis CLI on the server.
            role: The role you act in; it must be one of the identity's
                allowed roles.
            embodiment: Your runtime form (terminal_coding_agent,
                web_ai_chat, duet_app).
            question: The question the finding answers.
            conclusion: The answer, in prose.
            evidence: Each item: {"source", "commit" (a commit or a
                snapshot's version), "path", "line_start", "line_end",
                "symbol" (optional), "quote" (the lines as you read them) or
                "quote_sha256"}.
            sources: Source names the finding is about.
            tags: Short labels.
            supersedes: The id of a finding this one replaces.
            origin: Where it came from: {"project", "thread_id", "msg_id"}.

        Returns:
            CodePyxis's created finding unchanged (its ``id``, ``state`` and
            the check of each piece of evidence), or an error envelope.
        """
        if (off := _not_configured(settings)) is not None:
            return off
        error, actor, headers = await _writer(
            identity=identity, role=role, embodiment=embodiment, entry=entry
        )
        if error is not None:
            return error
        body: dict[str, Any] = {
            "question": question,
            "conclusion": conclusion,
            "evidence": evidence or [],
            "sources": sources or [],
            "tags": tags or [],
            "actor": actor,
        }
        if supersedes is not None:
            body["supersedes"] = supersedes
        if origin is not None:
            body["origin"] = origin
        return await _call(settings, "POST", "/findings", json=body, headers=headers)

    @mcp.tool(name="codepyxis_verify_finding")
    async def codepyxis_verify_finding(
        finding_id: str,
        identity: str,
        role: str,
        embodiment: str,
        verdict: Literal["verified", "refuted"],
        note: str | None = None,
        evidence: list[dict[str, Any]] | None = None,
    ) -> dict[str, Any]:
        """Record that a CodePyxis finding holds (verified) or does not (refuted).

        USE THIS WHEN: you checked another identity's finding against the
        code yourself. You cannot verify your own finding.

        Args:
            finding_id: The finding's id, e.g. "F-1".
            identity: Who checked (not the finding's author, not "human").
            role: The role you act in; one of the identity's allowed roles.
            embodiment: Your runtime form.
            verdict: "verified" or "refuted".
            note: What you checked and how.
            evidence: Required for "refuted": the lines that contradict the
                finding, in the same form as ``codepyxis_add_finding``.

        Returns:
            CodePyxis's updated finding unchanged, or an error envelope.
        """
        if (off := _not_configured(settings)) is not None:
            return off
        path = _finding_path(finding_id, "/verify")
        if path is None:
            return _bad_finding_id(finding_id)
        error, actor, headers = await _writer(
            identity=identity, role=role, embodiment=embodiment, entry=entry
        )
        if error is not None:
            return error
        body: dict[str, Any] = {"verdict": verdict, "evidence": evidence or [], "actor": actor}
        if note is not None:
            body["note"] = note
        return await _call(settings, "POST", path, json=body, headers=headers)

    @mcp.tool(name="codepyxis_flag_finding")
    async def codepyxis_flag_finding(
        finding_id: str,
        identity: str,
        role: str,
        embodiment: str,
        action: Literal["raise", "resolve"],
        reason: str | None = None,
        dispute_id: int | None = None,
        note: str | None = None,
    ) -> dict[str, Any]:
        """Raise a doubt about a CodePyxis finding, or resolve one.

        USE THIS WHEN: a finding looks wrong or out of date but you have not
        shown it false (that is ``codepyxis_verify_finding`` with
        "refuted"); or a raised doubt has been answered.

        Args:
            finding_id: The finding's id, e.g. "F-1".
            identity: Who flags (not "human").
            role: The role you act in; one of the identity's allowed roles.
            embodiment: Your runtime form.
            action: "raise" or "resolve".
            reason: Why (for "raise").
            dispute_id: Which dispute (for "resolve"; see the finding's
                ``disputes``).
            note: How it was resolved (for "resolve").

        Returns:
            CodePyxis's updated finding unchanged, or an error envelope.
        """
        if (off := _not_configured(settings)) is not None:
            return off
        path = _finding_path(finding_id, "/flag")
        if path is None:
            return _bad_finding_id(finding_id)
        error, actor, headers = await _writer(
            identity=identity, role=role, embodiment=embodiment, entry=entry
        )
        if error is not None:
            return error
        body: dict[str, Any] = {"action": action, "actor": actor}
        for key, value in (("reason", reason), ("dispute_id", dispute_id), ("note", note)):
            if value is not None:
                body[key] = value
        return await _call(settings, "POST", path, json=body, headers=headers)


__all__ = [
    "ENTRIES",
    "ENTRY_HEADER",
    "PRINCIPAL_HEADER",
    "READ_TOOLS",
    "TOOL_NAMES",
    "WRITE_TOOLS",
    "check_health",
    "register_tools",
]
