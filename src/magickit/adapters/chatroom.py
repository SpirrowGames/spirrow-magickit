"""Adapter for spirrow-conclair chatroom backend."""

from __future__ import annotations

import re
from datetime import datetime
from typing import Any
from urllib.parse import quote

import httpx

from magickit.adapters.base import BaseAdapter
from magickit.utils.logging import get_logger

logger = get_logger(__name__)


_UUID_RE = re.compile(
    r"[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12}"
)


def is_session_uuid(value: Any) -> bool:
    """True only for a hyphenated hex UUID string (no path segment can pass).

    Pinned by tests/unit/test_session_operator_end_relay.py::test_non_uuid_session_id_sends_nothing.
    """
    return isinstance(value, str) and _UUID_RE.fullmatch(value) is not None



class PrincipalSurfaceUnavailable(RuntimeError):
    """A principal-bearing write was attempted with no principal socket."""


class ChatroomAdapter(BaseAdapter):
    """HTTP adapter for spirrow-conclair (port 8115).

    Thin wrapper that delegates each chatroom operation to the
    corresponding REST endpoint and returns the response JSON as a dict.
    Conclair's error envelope (`{error_type, error, details?}`) is
    forwarded unchanged when status >= 400; callers / MCP tools surface
    it to the user.
    """

    def __init__(
        self,
        base_url: str,
        timeout: float = 30.0,
        *,
        principal_socket: str | None = None,
        principal_transport: httpx.AsyncBaseTransport | None = None,
    ) -> None:
        """Build the adapter.

        Args:
            base_url: Conclair's TCP API. Never carries a principal.
            timeout: Request timeout in seconds.
            principal_socket: Path of Conclair's Unix-socket app, the only
                surface that accepts ``authenticated_principal`` and the
                relay route (T-chatroom-relay-authenticated-post v3 §1).
                None means this adapter cannot write a principal at all.
            principal_transport: Test seam replacing the UDS transport.
        """
        super().__init__(base_url, timeout)
        self.principal_socket = principal_socket or None
        self._principal_transport = principal_transport
        self._principal_client: httpx.AsyncClient | None = None

    def _principal_http(self) -> httpx.AsyncClient:
        """The client for Conclair's principal surface (UDS).

        Raises ``PrincipalSurfaceUnavailable`` when no socket is configured:
        a write that carries a principal must neither fall back to TCP nor be
        written with the principal dropped (design v1 §3).
        Pinned by tests/unit/test_chatroom_relay.py::test_principal_write_without_socket_refused.
        """
        if self._principal_transport is None and self.principal_socket is None:
            raise PrincipalSurfaceUnavailable(
                "a principal-bearing write needs conclair_principal_socket"
            )
        if self._principal_client is None or self._principal_client.is_closed:
            transport = self._principal_transport or httpx.AsyncHTTPTransport(
                uds=self.principal_socket
            )
            self._principal_client = httpx.AsyncClient(
                transport=transport,
                base_url="http://conclair",
                timeout=httpx.Timeout(self.timeout),
            )
        return self._principal_client

    async def close(self) -> None:
        await super().close()
        if self._principal_client is not None and not self._principal_client.is_closed:
            await self._principal_client.aclose()
        self._principal_client = None

    async def health_check(self) -> bool:
        try:
            response = await self._get("/health")
            return response.status_code == 200
        except httpx.HTTPError as e:
            logger.warning("Conclair health check failed", error=str(e))
            return False

    # --- helpers --------------------------------------------------------

    @staticmethod
    def _isoformat(value: datetime | str | None) -> str | None:
        if value is None:
            return None
        if isinstance(value, str):
            return value
        if value.tzinfo is None:
            return value.isoformat() + "Z"
        return value.isoformat()

    async def _write_json(
        self,
        path: str,
        body: dict[str, Any],
        authenticated_principal: str | None,
    ) -> dict[str, Any]:
        """POST a write, over UDS iff it carries a principal.

        Without a principal the request is exactly what it was before the
        field existed (TCP, no ``authenticated_principal`` key). With one it
        goes only to the principal surface; with no socket configured the
        write is refused with a ``PrincipalSurfaceUnavailable`` envelope and
        nothing is sent anywhere.
        Pinned by tests/unit/test_chatroom_relay.py::test_write_routing_by_principal
        and ::test_principal_write_without_socket_refused.
        """
        if authenticated_principal is None:
            return await self._request_json("POST", path, json=body)
        try:
            client = self._principal_http()
        except PrincipalSurfaceUnavailable as e:
            return {"error_type": "PrincipalSurfaceUnavailable", "error": str(e)}
        return await self._request_json(
            "POST",
            path,
            json={**body, "authenticated_principal": authenticated_principal},
            client=client,
        )

    async def _request_json(
        self,
        method: str,
        path: str,
        *,
        client: httpx.AsyncClient | None = None,
        **kwargs: Any,
    ) -> dict[str, Any]:
        try:
            response = await (client or self.client).request(method, path, **kwargs)
        except httpx.HTTPError as e:
            logger.error("Conclair request failed", method=method, path=path, error=str(e))
            raise
        if response.status_code >= 400:
            # Pass conclair's structured error envelope through. MCP tools
            # / callers can branch on `error_type` to surface the right
            # affordance to users.
            try:
                return response.json()
            except ValueError:
                return {
                    "error_type": "ConclairUpstreamError",
                    "error": f"non-JSON {response.status_code} response",
                    "details": {"text": response.text[:500]},
                }
        return response.json()

    async def _request_json_with_status(
        self,
        method: str,
        path: str,
        *,
        client: httpx.AsyncClient,
        **kwargs: Any,
    ) -> tuple[int, Any, str | None]:
        """Send one request and keep the HTTP status next to the body.

        Returns ``(status_code, parsed_json_or_None, content_type)``. Unlike
        :meth:`_request_json` it never reshapes the body, never logs (neither
        the path nor a non-JSON body), and lets transport exceptions
        propagate, so the caller can tell "an answer" from "no answer".
        A body that is not JSON comes back as None; its text is dropped here.
        Pinned by tests/unit/test_session_operator_end_relay.py::test_non_json_body_is_dropped.
        """
        response = await client.request(method, path, **kwargs)
        try:
            payload: Any = response.json()
        except ValueError:
            payload = None
        return response.status_code, payload, response.headers.get("content-type")

    async def operator_end(
        self, cc_session_uuid: str, content: bytes
    ) -> tuple[int, Any, str | None]:
        """``POST /v1/agent_sessions/{uuid}/operator_end`` over the UDS only.

        ``content`` is the already-serialized JSON body, sent byte for byte.
        Raises ``PrincipalSurfaceUnavailable`` before any I/O when no socket
        is configured; there is no TCP path for this route.
        Pinned by tests/unit/test_session_operator_end_relay.py::test_no_socket_sends_nothing.
        A ``cc_session_uuid`` that is not a hyphenated hex UUID raises
        ``ValueError`` before any I/O, so no dot segment can redirect the POST
        (tests/unit/test_session_operator_end_relay.py::test_adapter_refuses_non_uuid).
        """
        if not is_session_uuid(cc_session_uuid):
            raise ValueError("cc_session_uuid must be a hyphenated hex UUID")
        client = self._principal_http()
        return await self._request_json_with_status(
            "POST",
            f"/v1/agent_sessions/{quote(cc_session_uuid, safe='')}/operator_end",
            client=client,
            content=content,
            headers={"content-type": "application/json"},
        )

    # --- write endpoints ------------------------------------------------

    async def open_thread(
        self,
        *,
        project: str,
        thread_id: str,
        title: str,
        owner: str,
        propose_content: str,
        tags: list[str] | None = None,
        commit_ref: str | None = None,
        timestamp: datetime | str | None = None,
        embodiment: str | None = None,
        role: str | None = None,
        next_participant: str | None = None,
        authenticated_principal: str | None = None,
    ) -> dict[str, Any]:
        body: dict[str, Any] = {
            "thread_id": thread_id,
            "title": title,
            "owner": owner,
            "propose_content": propose_content,
        }
        if tags is not None:
            body["tags"] = tags
        if commit_ref is not None:
            body["commit_ref"] = commit_ref
        if timestamp is not None:
            body["timestamp"] = self._isoformat(timestamp)
        if embodiment is not None:
            body["embodiment"] = embodiment
        if role is not None:
            body["role"] = role
        # T-handoff-target-structured-field msg-068 §4-1. Forward the
        # structured handoff target when the caller supplied one; the meaning
        # of the value (registered identity vs. reserved word) is decided at
        # the enforcement layer above, this adapter is a thin wrapper.
        # Passthrough is unconditional-on-non-None so a stale client that
        # never learned about the field cannot force the receipt into "field
        # accepted but never actually sent" (msg-068 §5 the role trap).
        if next_participant is not None:
            body["next_participant"] = next_participant
        return await self._write_json(
            f"/v1/projects/{project}/threads", body, authenticated_principal
        )

    async def post_message(
        self,
        *,
        project: str,
        thread_id: str,
        type: str,
        author: str,
        content: str,
        reply_to: str | None = None,
        references_threads: list[str] | None = None,
        related_tasks: list[str] | None = None,
        closes_thread: str | None = None,
        tags: list[str] | None = None,
        commit_ref: str | None = None,
        timestamp: datetime | str | None = None,
        embodiment: str | None = None,
        role: str | None = None,
        owner_override: bool = False,
        owner_override_reason: str | None = None,
        close_sanction: dict[str, str] | None = None,
        next_participant: str | None = None,
        disposition: dict[str, Any] | None = None,
        authenticated_principal: str | None = None,
        idempotency_key: str | None = None,
        idempotency_request: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        body: dict[str, Any] = {
            "type": type,
            "author": author,
            "content": content,
        }
        if owner_override:
            body["owner_override"] = True
        if owner_override_reason is not None:
            body["owner_override_reason"] = owner_override_reason
        # T-integrity-flags-sanctioned-force-close D-2. Additive: a Conclair
        # that predates the field ignores it (no request model forbids extras),
        # so Magickit may ship first and the close is simply recorded as
        # `unspecified` until Conclair catches up.
        if close_sanction is not None:
            body["close_sanction"] = close_sanction
        if reply_to is not None:
            body["reply_to"] = reply_to
        if references_threads is not None:
            body["references_threads"] = references_threads
        if related_tasks is not None:
            body["related_tasks"] = related_tasks
        if closes_thread is not None:
            body["closes_thread"] = closes_thread
        if tags is not None:
            body["tags"] = tags
        if commit_ref is not None:
            body["commit_ref"] = commit_ref
        if timestamp is not None:
            body["timestamp"] = self._isoformat(timestamp)
        if embodiment is not None:
            body["embodiment"] = embodiment
        if role is not None:
            body["role"] = role
        # T-handoff-target-structured-field msg-068 §4-1. See the twin
        # comment on ``open_thread``.
        if next_participant is not None:
            body["next_participant"] = next_participant
        # T-magickit-stop-disposition-intake. Validated by the MCP tool before
        # it gets here; additive like ``close_sanction`` (a Conclair that
        # predates the field ignores it).
        if disposition is not None:
            body["disposition"] = disposition
        # T-unit4-turn-request-idempotency PR-C. Sent only with a key, so an
        # un-keyed post is byte-identical to what it was (pinned by
        # tests/unit/test_chatroom_idempotency.py::test_unkeyed_post_sends_no_idempotency_fields).
        if idempotency_key is not None:
            body["idempotency_key"] = idempotency_key
            if idempotency_request is not None:
                body["idempotency_request"] = idempotency_request
        return await self._write_json(
            f"/v1/projects/{project}/threads/{thread_id}/messages",
            body,
            authenticated_principal,
        )

    async def replay_check(
        self,
        *,
        project: str,
        thread_id: str,
        idempotency_key: str,
        idempotency_request: dict[str, Any],
    ) -> dict[str, Any]:
        """Ask Conclair whether a post with this key and request was written.

        Read-only on Conclair's side (spirrow-conclair ``replay_check`` at
        ``5cc7534``): ``{"match": {msg_id, author, closes_thread,
        owner_override, close_sanction_kind}}``, ``{"absent": true}``, or an
        error envelope (409 ``IdempotencyKeyReused``, 404, 422). It carries no
        principal, so it goes over the TCP API like every other read.
        """
        return await self._request_json(
            "POST",
            f"/v1/projects/{project}/threads/{thread_id}/messages/replay-check",
            json={
                "idempotency_key": idempotency_key,
                "idempotency_request": idempotency_request,
            },
        )

    async def close_thread(
        self,
        *,
        project: str,
        thread_id: str,
        summary_content: str,
        author: str,
        affects_threads: list[str] | None = None,
        related_tasks: list[str] | None = None,
        tags: list[str] | None = None,
        commit_ref: str | None = None,
        timestamp: datetime | str | None = None,
        embodiment: str | None = None,
        role: str | None = None,
        owner_override: bool = False,
        owner_override_reason: str | None = None,
        close_sanction: dict[str, str] | None = None,
        authenticated_principal: str | None = None,
    ) -> dict[str, Any]:
        body: dict[str, Any] = {
            "summary_content": summary_content,
            "author": author,
        }
        if owner_override:
            body["owner_override"] = True
        if owner_override_reason is not None:
            body["owner_override_reason"] = owner_override_reason
        # See post_message: additive, and the route the carve-out actually uses.
        if close_sanction is not None:
            body["close_sanction"] = close_sanction
        if affects_threads is not None:
            body["affects_threads"] = affects_threads
        if related_tasks is not None:
            body["related_tasks"] = related_tasks
        if tags is not None:
            body["tags"] = tags
        if commit_ref is not None:
            body["commit_ref"] = commit_ref
        if timestamp is not None:
            body["timestamp"] = self._isoformat(timestamp)
        if embodiment is not None:
            body["embodiment"] = embodiment
        if role is not None:
            body["role"] = role
        return await self._write_json(
            f"/v1/projects/{project}/threads/{thread_id}/close",
            body,
            authenticated_principal,
        )

    async def relay_post(
        self,
        *,
        origin_project: str,
        origin_thread: str,
        head_msg_id: str,
        persona: str,
        target: str,
        content: str,
        authenticated_principal: str | None,
    ) -> dict[str, Any]:
        """Relay a report from ``origin_thread`` into ``target`` (UDS only).

        Wire contract with Conclair (T-chatroom-relay-authenticated-post v3,
        X-3 / X-5a of T-conclair-cross-project-references-and-relay-target):
        ``POST /v1/projects/{origin_project}/threads/{origin_thread}/relay``
        on the principal socket, body ``{head_msg_id, persona, target,
        content[, authenticated_principal]}``. ``target`` is a thread id in
        ``origin_project`` or ``<project>/<thread-id>``. A None principal
        (unauthenticated caller) omits the key; no placeholder is sent.
        Conclair performs M-3 under the thread locks, builds the M-5 header,
        fixes the relay message's fields, and answers
        ``{msg_id, target, relay_origin}`` or a ``Relay*`` error envelope.

        Pinned by tests/unit/test_chatroom_relay.py::test_relay_post_wire_contract
        and ::test_relay_post_wire_contract_without_principal.
        """
        client = self._principal_http()
        body: dict[str, Any] = {
            "head_msg_id": head_msg_id,
            "persona": persona,
            "target": target,
            "content": content,
        }
        if authenticated_principal is not None:
            body["authenticated_principal"] = authenticated_principal
        return await self._request_json(
            "POST",
            f"/v1/projects/{quote(origin_project, safe='')}/threads/"
            f"{quote(origin_thread, safe='')}/relay",
            json=body,
            client=client,
        )

    # --- read endpoints -------------------------------------------------

    async def list_threads(
        self,
        *,
        project: str,
        status_filter: list[str] | None = None,
        owner: str | None = None,
        limit: int = 100,
        offset: int = 0,
        identity_name: str | None = None,
    ) -> dict[str, Any]:
        params: list[tuple[str, str | int]] = [("limit", limit), ("offset", offset)]
        if status_filter:
            for s in status_filter:
                params.append(("status", s))
        if owner:
            params.append(("owner", owner))
        if identity_name:
            # Self-declared reader, passed through as-is (T-chatroom-ops-pass-
            # identity D-1). Conclair only counts it; a listing moves no cursor.
            params.append(("identity_name", identity_name))
        return await self._request_json(
            "GET", f"/v1/projects/{project}/threads", params=params
        )

    async def list_project_summaries(self) -> dict[str, Any]:
        """Per-project thread counts across every project, in one request.

        The cross-project counterpart to ``list_threads``. Used by the
        dashboard, which needs to rank projects rather than read any one
        of them; going through ``list_threads`` would cost a round trip
        per project and still not say which projects exist.
        """
        return await self._request_json("GET", "/v1/projects")

    async def get_thread(
        self,
        *,
        project: str,
        thread_id: str,
        mode: str = "full",
        include_digest: bool = False,
        identity_name: str | None = None,
    ) -> dict[str, Any]:
        params: dict[str, Any] = {"mode": mode}
        if include_digest:
            # Orthogonal to `mode`. `mode=summary` filters the *messages*
            # (decide-only on a resolved thread); the digest is a separate
            # object. Only sent when asked, so nothing changes for the
            # callers that do not read it.
            params["include_digest"] = "true"
        if identity_name:
            # Self-declared reader, passed through as-is (T-chatroom-ops-pass-
            # identity D-1). Conclair advances this identity's cursor over the
            # msgs whose body it returns; which ones is Conclair's call, not
            # this adapter's. Empty or None sends no identity_name at all.
            # Pinned by tests/unit/test_chatroom_adapter.py::
            # test_read_paths_forward_identity_name_only_when_given.
            params["identity_name"] = identity_name
        return await self._request_json(
            "GET",
            f"/v1/projects/{project}/threads/{thread_id}",
            params=params,
        )

    # --- thread digests (LLM summaries) ---------------------------------
    #
    # Magickit is the producer and Conclair the store: the digest is
    # computed here (Cognilens -> Lexora light) and PUT back. That is the
    # only allowed direction -- Conclair must stay a leaf that calls
    # nothing, which is also why it cannot make a digest itself.

    async def get_thread_digest(
        self,
        *,
        project: str,
        thread_id: str,
        scope: str = "thread",
        target_msg_id: str | None = None,
        style: str | None = None,
    ) -> dict[str, Any]:
        """Read a thread's stored digest and how far behind it is.

        A thread with no digest yet answers **200** with
        ``present: false``, not an error envelope. Branch on ``present``:
        reading "not digested yet" as an outage means never digesting
        anything, and reading an outage as "not digested yet" costs one
        light-tier call. Conclair 404s only when the *thread* is missing.

        Args:
            project: Project identifier.
            thread_id: Thread whose digest to read.
            scope: ``thread`` for the whole-thread digest, ``message`` for one msg.
            target_msg_id: The msg, when ``scope`` is ``message``.
            style: Which digest to read; producers may store several.

        Returns:
            Conclair's ``ThreadDigestResponse``, or its error envelope.
        """
        params: dict[str, Any] = {"scope": scope}
        if target_msg_id is not None:
            params["target_msg_id"] = target_msg_id
        if style is not None:
            params["style"] = style
        return await self._request_json(
            "GET",
            f"/v1/projects/{project}/threads/{thread_id}/digest",
            params=params,
        )

    async def put_thread_digest(
        self,
        *,
        project: str,
        thread_id: str,
        digest: str,
        source_last_msg_id: str,
        source_msg_count: int,
        producer: str,
        scope: str = "thread",
        target_msg_id: str | None = None,
        style: str | None = None,
        truncated: bool | None = None,
        model: str | None = None,
        tier: str | None = None,
        source_chars: int | None = None,
        input_tokens: int | None = None,
        output_tokens: int | None = None,
        duration_ms: int | None = None,
    ) -> dict[str, Any]:
        """Store (upsert) a finished digest.

        ``source_last_msg_id`` is the freshness key: messages are
        append-only, so the digest is stale iff it differs from the
        thread's current ``last_msg_id``. **It must come from the same
        read the digest was computed from** -- reusing an id from an
        earlier listing marks the digest as covering messages it never
        saw. Conclair rejects an id that is not in this thread (409),
        which also catches a sibling thread's id (``msg_id`` is allocated
        project-wide) and an over-padded one.

        Args:
            project: Project identifier.
            thread_id: Thread the digest describes.
            digest: The summary text.
            source_last_msg_id: Newest msg the digest covers.
            source_msg_count: Msgs the producer actually read (provenance;
                Conclair derives staleness from the log, not from this).
            producer: Who wrote it. A record, not a credential.
            scope: ``thread`` or ``message``.
            target_msg_id: The msg, when ``scope`` is ``message``.
            style: Style label; part of the storage key.
            truncated: The producer shortened the input before summarizing.
            model: Model that served the request, when observable.
            tier: Lexora tier that was *requested*.
            source_chars: Characters actually fed to the model.
            input_tokens: Prompt tokens, when reported.
            output_tokens: Completion tokens, when reported.
            duration_ms: Wall clock for the summarize call.

        Returns:
            Conclair's ``ThreadDigestResponse``, or its error envelope.
        """
        body: dict[str, Any] = {
            "digest": digest,
            "source_last_msg_id": source_last_msg_id,
            "source_msg_count": source_msg_count,
            "producer": producer,
            "scope": scope,
        }
        # Optional fields are omitted rather than sent as null so Conclair's
        # own defaults apply -- the same convention as `mark_read`.
        if target_msg_id is not None:
            body["target_msg_id"] = target_msg_id
        if style is not None:
            body["style"] = style
        if truncated is not None:
            body["truncated"] = truncated
        if model is not None:
            body["model"] = model
        if tier is not None:
            body["tier"] = tier
        if source_chars is not None:
            body["source_chars"] = source_chars
        if input_tokens is not None:
            body["input_tokens"] = input_tokens
        if output_tokens is not None:
            body["output_tokens"] = output_tokens
        if duration_ms is not None:
            body["duration_ms"] = duration_ms
        return await self._request_json(
            "PUT",
            f"/v1/projects/{project}/threads/{thread_id}/digest",
            json=body,
        )

    async def list_events(
        self,
        *,
        project: str,
        thread_id: str | None = None,
        action: str | None = None,
        since: datetime | str | None = None,
        until: datetime | str | None = None,
        limit: int = 100,
        offset: int = 0,
        identity_name: str | None = None,
    ) -> dict[str, Any]:
        params: list[tuple[str, str | int]] = [("limit", limit), ("offset", offset)]
        if thread_id:
            params.append(("thread_id", thread_id))
        if identity_name:
            # Passed through as-is (D-1); Conclair only counts it.
            params.append(("identity_name", identity_name))
        if action:
            params.append(("action", action))
        if since is not None:
            iso = self._isoformat(since)
            assert iso is not None
            params.append(("since", iso))
        if until is not None:
            iso = self._isoformat(until)
            assert iso is not None
            params.append(("until", iso))
        return await self._request_json(
            "GET", f"/v1/projects/{project}/events", params=params
        )

    async def check_integrity(self, *, project: str) -> dict[str, Any]:
        return await self._request_json(
            "GET", f"/v1/projects/{project}/integrity"
        )

    # --- identity registry copy (T-chatroom-ops-pass-identity PR-A1) -----

    async def put_identities(
        self, *, generation: int, names: list[str]
    ) -> dict[str, Any]:
        """``PUT /v1/identities``: replace Conclair's registry copy.

        Thin wrapper. ``{"applied", "generation", "count"}`` on 2xx (a stale or
        repeated generation is a 2xx with ``applied=False``); Conclair's error
        envelope on >= 400 (``error_type="RegistryGenerationConflict"`` for a
        409). The only caller is ``core.identity_registry_sender``.
        """
        return await self._request_json(
            "PUT",
            "/v1/identities",
            json={"generation": generation, "names": list(names)},
        )

    async def get_identities(self) -> dict[str, Any]:
        """``GET /v1/identities``: the copy as stored, with its generation."""
        return await self._request_json("GET", "/v1/identities")

    # --- read cursor (per-identity inbox / mark_read) -------------------

    async def mark_read(
        self,
        *,
        project: str,
        thread_id: str,
        identity_name: str,
        up_to_msg_id: str | None = None,
    ) -> dict[str, Any]:
        """Advance ``identity_name``'s read cursor on ``thread_id``.

        ``up_to_msg_id=None`` advances to the thread's current latest msg
        (catch-up shortcut). The endpoint is monotonic-forward only: a
        request pointing at the current cursor or earlier returns
        ``advanced=False`` without writing.
        """
        body: dict[str, Any] = {"identity_name": identity_name}
        # Forward the field only when supplied so the catch-up case
        # serializes as a JSON object without a stray ``"up_to_msg_id":
        # null`` -- the server's Pydantic schema treats absent and null
        # the same way (both advance to latest), but the cleaner payload
        # matches the existing thin-wrapper pattern in this adapter.
        if up_to_msg_id is not None:
            body["up_to_msg_id"] = up_to_msg_id
        return await self._request_json(
            "POST",
            f"/v1/projects/{project}/threads/{thread_id}/read",
            json=body,
        )

    async def mark_all_read(
        self, *, project: str, identity_name: str
    ) -> dict[str, Any]:
        """``POST /v1/projects/{project}/read-all``: every thread read (D-4).

        Thin wrapper. Conclair answers ``{"project", "identity_name",
        "threads_seen", "advanced", "skipped"}``; ``skipped="unknown"`` means
        the identity is not in Conclair's registry copy and nothing was
        written. Which cursors move is Conclair's decision, not this adapter's.
        """
        return await self._request_json(
            "POST",
            f"/v1/projects/{project}/read-all",
            json={"identity_name": identity_name},
        )

    async def list_unread(
        self,
        *,
        project: str,
        identity_name: str,
        include_resolved: bool = False,
        limit: int = 100,
        offset: int = 0,
    ) -> dict[str, Any]:
        """Inbox: threads with at least one msg this identity has not read.

        Sort order on the server is "most unread first", so the first
        page is already actionable.
        """
        params: list[tuple[str, str | int]] = [
            ("identity_name", identity_name),
            ("include_resolved", "true" if include_resolved else "false"),
            ("limit", limit),
            ("offset", offset),
        ]
        return await self._request_json(
            "GET", f"/v1/projects/{project}/unread", params=params,
        )

    # --- loop control (HOLD / RESUME) ------------------------------------
    #
    # Two writers, two methods, on purpose. `set_loop_control` is the
    # operator's; `report_loop_control_observed` is the loop's. Conclair
    # keeps the two in separate columns, and collapsing them here would
    # put the "a loop can resume itself" failure back one layer up.

    async def get_loop_control(self, *, project: str) -> dict[str, Any]:
        """Read the project's loop control state.

        Never 404s upstream: an unconfigured project answers 200 with
        ``configured=false`` and the ``run`` default. An error envelope
        from here therefore means the read genuinely failed, and callers
        must treat that as ``hold`` rather than fall back to a default.
        """
        return await self._request_json("GET", f"/v1/projects/{project}/control")

    async def set_loop_control(
        self,
        *,
        project: str,
        state: str,
        actor: str,
        note: str | None = None,
    ) -> dict[str, Any]:
        """Set the *desired* state. Operator action; records ``actor``."""
        body: dict[str, Any] = {"state": state, "actor": actor}
        if note is not None:
            body["note"] = note
        return await self._request_json(
            "PUT", f"/v1/projects/{project}/control", json=body
        )

    async def report_loop_control_observed(
        self,
        *,
        project: str,
        state: str,
        actor: str,
    ) -> dict[str, Any]:
        """Report the state the loop observed. Never touches ``desired``."""
        return await self._request_json(
            "POST",
            f"/v1/projects/{project}/control/observed",
            json={"state": state, "actor": actor},
        )

    # --- Summon (human call) ---------------------------------------------
    #
    # Operator-only, like `set_loop_control`. Conclair's 404 / 409 / 422
    # envelopes (`summon_conflict`, `summon_mismatch`,
    # `summon_thread_not_open`, `invalid_argument`) come back unaltered.

    async def set_summon(
        self,
        *,
        project: str,
        thread_id: str,
        by: str,
        note: str | None = None,
    ) -> dict[str, Any]:
        """Mark ``thread_id`` as the project's active Summon."""
        body: dict[str, Any] = {"thread_id": thread_id, "by": by}
        if note is not None:
            body["note"] = note
        return await self._request_json(
            "PUT", f"/v1/projects/{project}/control/summon", json=body
        )

    async def clear_summon(
        self,
        *,
        project: str,
        thread_id: str,
        by: str,
        note: str | None = None,
    ) -> dict[str, Any]:
        """Compare-and-clear: clears only if ``thread_id`` is the active mark."""
        body: dict[str, Any] = {"thread_id": thread_id, "by": by}
        if note is not None:
            body["note"] = note
        return await self._request_json(
            "POST", f"/v1/projects/{project}/control/summon/clear", json=body
        )

    # --- agent sessions (T45 PR2) ----------------------------------------

    async def declare_agent_session(
        self, cc_session_uuid: str, body: dict[str, Any]
    ) -> tuple[int, Any]:
        """``PUT /v1/agent_sessions/{cc_session_uuid}``.

        Returns ``(status_code, parsed_json_or_None)`` instead of going
        through ``_request_json``, for two reasons: the caller must see the
        status code (409 is a contract answer, not a generic error), and
        ``_request_json`` logs the request path and a non-JSON body, neither
        of which ``session_declare`` may let into a log. Nothing is logged
        here; transport exceptions propagate unchanged so the tool can tell
        "never connected" from "outcome unknown".
        """
        response = await self.client.request(
            "PUT",
            f"/v1/agent_sessions/{quote(cc_session_uuid, safe='')}",
            json=body,
        )
        try:
            payload: Any = response.json()
        except ValueError:
            payload = None
        return response.status_code, payload

    async def list_agent_sessions(
        self, project: str, identity: str | None = None
    ) -> tuple[int, Any]:
        """``GET /v1/agent_sessions?project=&identity=`` (T45 PR2b).

        Same contract as :meth:`declare_agent_session`: returns
        ``(status_code, parsed_json_or_None)``, never calls
        ``raise_for_status()`` (a non-2xx answer is returned, not raised),
        logs nothing, and lets transport exceptions propagate so the tool can
        tell "no answer" from "an error answer".
        """
        params: dict[str, str] = {"project": project}
        if identity is not None:
            params["identity"] = identity
        response = await self.client.request("GET", "/v1/agent_sessions", params=params)
        try:
            payload: Any = response.json()
        except ValueError:
            payload = None
        return response.status_code, payload
