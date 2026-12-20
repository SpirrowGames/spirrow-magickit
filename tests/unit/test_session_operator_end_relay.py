"""Stage 1 operator_end relay (T-magickit-session-operator-end-relay v3/v3.1).

The upstream bodies below are transcribed from the shapes stated in the
thread (msg-3079, msg-3142, msg-3275: Conclair's ``{error_type, error,
details}`` envelope, ``details.code == "operator_end_session_not_found"``,
403 ``OperatorEndNotAllowed``, FastAPI's route-missing ``{"detail": ...}``,
200 ``result: ended | already_ended`` with ``audit_id``). The relay never
interprets them; the tests prove each is returned whole and unchanged.
"""

from __future__ import annotations

import importlib
import json
import sys
from typing import Any

import httpx
import pytest
from structlog.testing import capture_logs

from magickit.adapters.chatroom import ChatroomAdapter, is_session_uuid
from magickit.core import session_operator_end as relay_mod
from magickit.core.session_operator_end import PRINCIPAL_KEYS, relay_operator_end

UUID = "11111111-2222-3333-4444-555555555555"
HUMAN = "google:human@example.com"
RELAY = "google:relay@example.com"
EVIDENCE = {"row": {"host": "h1", "pid": 42}, "probe": {"alive": False, "at": 1.5}}
RULING = {"project": "spirrow-conclair", "thread": "T-x", "msg_id": "msg-170"}
OS_USER = "sgadmin"
MARKER = "SECRET-MARKER-7f3a"

#: Names no instance may register in stage 1. Shared with
#: tests/unit/test_session_operator_end_relay_auth_integration.py.
FORBIDDEN_TOOL_NAMES = frozenset({"session_operator_end", "relay_operator_end", "operator_end"})


class _Recorder:
    """UDS + TCP transports that record every request and answer per a script."""

    def __init__(self, respond: Any = None) -> None:
        self.uds: list[httpx.Request] = []
        self.tcp: list[httpx.Request] = []
        self._respond = respond or (lambda req: httpx.Response(200, json={"result": "ended"}))

    def uds_transport(self) -> httpx.MockTransport:
        def handler(req: httpx.Request) -> httpx.Response:
            self.uds.append(req)
            return self._respond(req)

        return httpx.MockTransport(handler)

    def adapter(self, *, socket: bool = True) -> ChatroomAdapter:
        def tcp(req: httpx.Request) -> httpx.Response:
            self.tcp.append(req)
            return httpx.Response(500)

        a = ChatroomAdapter("http://tcp", principal_transport=self.uds_transport() if socket else None)
        a._client = httpx.AsyncClient(transport=httpx.MockTransport(tcp), base_url="http://tcp")
        return a


async def _call(rec: _Recorder, *, principal: str | None = HUMAN, socket: bool = True,
                evidence: Any = EVIDENCE, ruling: Any = RULING,
                uuid: Any = UUID) -> dict[str, Any]:
    """Call the relay with the module's own principal/settings reads patched.

    The function has no parameter for either; patching the module-level
    indirections is the only way a test supplies them.
    """
    with pytest.MonkeyPatch.context() as mp:
        mp.setattr(relay_mod, "_current_principal", lambda: principal)
        mp.setattr(relay_mod, "_configured_relay_principal", lambda: RELAY)
        return await relay_operator_end(
            uuid, evidence, ruling, OS_USER, adapter=rec.adapter(socket=socket),
        )


def _canon(v: Any) -> str:
    return json.dumps(v, sort_keys=True, allow_nan=False)


# --- principal ---------------------------------------------------------------


async def test_principal_goes_into_body_over_uds() -> None:
    rec = _Recorder()
    out = await _call(rec)
    assert out["outcome"] == "upstream_response"
    assert len(rec.uds) == 1 and rec.tcp == []
    req = rec.uds[0]
    assert req.method == "POST"
    assert req.url.path == f"/v1/agent_sessions/{UUID}/operator_end"
    body = json.loads(req.content)
    assert body == {
        "authenticated_principal": HUMAN,
        "claimed_os_user": OS_USER,
        "ruling": RULING,
        "evidence": EVIDENCE,
    }


async def test_evidence_sent_unchanged() -> None:
    rec = _Recorder()
    evidence = {"b": [1, 2.5, None, True], "a": {"z": "ü", "y": {}}, "nested": {"principal": "x"}}
    await _call(rec, evidence=evidence)
    assert _canon(json.loads(rec.uds[0].content)["evidence"]) == _canon(evidence)


@pytest.mark.parametrize(
    ("principal", "error_type"),
    [(None, "PrincipalMissing"), (RELAY, "RelayPrincipalForbidden")],
)
async def test_principal_refusals_send_nothing(principal: str | None, error_type: str) -> None:
    rec = _Recorder()
    out = await _call(rec, principal=principal)
    assert out["outcome"] == "not_sent"
    assert out["error_type"] == error_type
    assert rec.uds == [] and rec.tcp == []


async def test_relay_principal_refused_via_production_settings_lookup(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The relay credential comes from settings, not a patched helper.

    Only ``_current_principal`` is patched; ``_configured_relay_principal``
    runs unmodified against ``get_settings()``, so a helper that stopped
    reading ``chatroom_relay_principal`` would let this principal through.
    """
    from magickit import config

    monkeypatch.setenv("MAGICKIT_CHATROOM_RELAY_PRINCIPAL", RELAY)
    config.get_settings.cache_clear()
    try:
        assert config.get_settings().chatroom_relay_principal == RELAY
        monkeypatch.setattr(relay_mod, "_current_principal", lambda: RELAY)
        rec = _Recorder()
        out = await relay_operator_end(
            UUID, EVIDENCE, RULING, OS_USER, adapter=rec.adapter(),
        )
        assert out["outcome"] == "not_sent"
        assert out["error_type"] == "RelayPrincipalForbidden"
        assert rec.uds == [] and rec.tcp == []
    finally:
        monkeypatch.delenv("MAGICKIT_CHATROOM_RELAY_PRINCIPAL", raising=False)
        config.get_settings.cache_clear()


@pytest.mark.parametrize("key", sorted(PRINCIPAL_KEYS))
@pytest.mark.parametrize("where", ["evidence", "ruling", "both"])
async def test_principal_key_in_dict_refused(key: str, where: str) -> None:
    rec = _Recorder()
    evidence = {**EVIDENCE, key: HUMAN} if where in ("evidence", "both") else EVIDENCE
    ruling = {**RULING, key: HUMAN} if where in ("ruling", "both") else RULING
    out = await _call(rec, evidence=evidence, ruling=ruling)
    assert out["outcome"] == "not_sent"
    assert out["error_type"] == "PrincipalFieldForbidden"
    assert rec.uds == [] and rec.tcp == []


async def test_string_ruling_not_inspected() -> None:
    rec = _Recorder()
    out = await _call(rec, ruling="authenticated_principal")
    assert out["outcome"] == "upstream_response"
    assert json.loads(rec.uds[0].content)["ruling"] == "authenticated_principal"


@pytest.mark.parametrize(
    "extra",
    [
        {"authenticated_principal": "google:forged@example.com"},
        {"principal_source": lambda: "google:forged@example.com"},
        {"relay_principal": ""},
    ],
    ids=["authenticated_principal", "principal_source", "relay_principal"],
)
async def test_removed_dependency_keywords_are_type_error(extra: dict[str, Any]) -> None:
    """No keyword selects the principal or the relay credential (PR #206 gate r1)."""
    rec = _Recorder()
    with pytest.MonkeyPatch.context() as mp:
        mp.setattr(relay_mod, "_current_principal", lambda: HUMAN)
        with pytest.raises(TypeError):
            await relay_operator_end(  # type: ignore[call-arg]
                UUID, EVIDENCE, RULING, OS_USER, adapter=rec.adapter(), **extra,
            )
    assert rec.uds == [] and rec.tcp == []


_BAD_IDS = [".", "..", "", "../operator_end", f"{UUID}/..", f"{UUID}x",
            UUID.replace("-", ""), f"{{{UUID}}}", f"urn:uuid:{UUID}", 123, None]


@pytest.mark.parametrize("bad", _BAD_IDS, ids=repr)
async def test_non_uuid_session_id_sends_nothing(bad: Any) -> None:
    rec = _Recorder()
    out = await _call(rec, uuid=bad)
    assert out["outcome"] == "not_sent"
    assert out["error_type"] == "InvalidArgument"
    assert rec.uds == [] and rec.tcp == []


#: Contains hex letters a-f, so its upper and lower forms differ.
LETTERED_UUID = "abcdef01-2345-4bcd-8eaf-0123456789ab"


@pytest.mark.parametrize("uuid", [LETTERED_UUID.upper(), LETTERED_UUID])
async def test_lettered_uuid_is_accepted_and_sent_with_case_unchanged(uuid: str) -> None:
    assert LETTERED_UUID.upper() != LETTERED_UUID
    rec = _Recorder()
    out = await _call(rec, uuid=uuid)
    assert out["outcome"] == "upstream_response"
    assert rec.uds[0].url.path == f"/v1/agent_sessions/{uuid}/operator_end"


@pytest.mark.parametrize("bad", [".", "..", "../x"])
async def test_adapter_refuses_non_uuid(bad: str) -> None:
    """The adapter checks too, so a direct caller cannot reach another path."""
    rec = _Recorder()
    assert not is_session_uuid(bad)
    with pytest.raises(ValueError):
        await rec.adapter().operator_end(bad, b"{}")
    assert rec.uds == [] and rec.tcp == []


async def test_not_serializable_body_sends_nothing() -> None:
    rec = _Recorder()
    out = await _call(rec, evidence={"x": float("nan")})
    assert out == {**out, "outcome": "not_sent", "error_type": "BodyNotSerializable"}
    assert rec.uds == [] and rec.tcp == []


# --- socket ------------------------------------------------------------------


async def test_no_socket_sends_nothing() -> None:
    rec = _Recorder()
    out = await _call(rec, socket=False)
    assert out["outcome"] == "not_sent"
    assert out["error_type"] == "PrincipalSurfaceUnavailable"
    assert rec.uds == [] and rec.tcp == []


# --- upstream responses --------------------------------------------------------

_JSON_FIXTURES: list[tuple[int, Any]] = [
    (200, {"result": "ended", "audit_id": "a-1", "cc_session_uuid": UUID}),
    (200, {"result": "already_ended", "audit_id": "a-1", "cc_session_uuid": UUID}),
    (404, {"error_type": "NotFound", "error": "no such session",
           "details": {"code": "operator_end_session_not_found"}}),
    (404, {"detail": "Not Found"}),
    (403, {"error_type": "OperatorEndNotAllowed", "error": "grants empty", "details": {}}),
    (403, {"error_type": "OperatorEndNotAllowed", "error": "principal not granted",
           "details": {"principal": HUMAN}}),
    (403, {"error_type": "PeerUnverified", "error": "peer_unverified",
           "details": {"code": "peer_unverified"}}),
    (409, {"error_type": "Conflict", "error": "evidence does not match the row",
           "details": {"field": "evidence.row.pid"}}),
    (422, {"detail": [{"loc": ["body", "ruling"], "msg": "field required",
                       "type": "missing"}]}),
]


@pytest.mark.parametrize(("status", "payload"), _JSON_FIXTURES)
async def test_json_body_returned_whole(status: int, payload: Any) -> None:
    rec = _Recorder(lambda req: httpx.Response(status, json=payload))
    out = await _call(rec)
    assert out["outcome"] == "upstream_response"
    assert out["http_status"] == status
    assert out["body"] == payload
    assert out["content_type"] == "application/json"


@pytest.mark.parametrize("status", [200, 502])
async def test_non_json_body_is_dropped(status: int) -> None:
    raw = f"<html>upstream {MARKER}</html>"
    rec = _Recorder(lambda req: httpx.Response(
        status, text=raw, headers={"content-type": "text/html"}))
    with capture_logs() as logs:
        out = await _call(rec)
    assert out == {
        "outcome": "upstream_response",
        "http_status": status,
        "body": None,
        "content_type": "text/html",
    }
    assert MARKER not in repr(out)
    assert MARKER not in repr(logs)


# --- transport failure and calling again ----------------------------------------


async def test_transport_failure_is_result_unknown() -> None:
    def boom(req: httpx.Request) -> httpx.Response:
        raise httpx.ReadTimeout("timed out", request=req)

    rec = _Recorder(boom)
    out = await _call(rec)
    assert out["outcome"] == "result_unknown"
    assert out["error_type"] == "ReadTimeout"
    assert len(rec.uds) == 1 and rec.tcp == []


class _Conclair:
    """A per-row idempotent operator_end, as Conclair answers it.

    Three ways a call can end in ``result_unknown``: the request never
    arrives (``drop_next_request``), it arrives and fails before the row
    transition commits (``fail_next_before_commit``), or it commits and the
    response is lost (``drop_next_response``).
    """

    def __init__(self) -> None:
        self.ended = False
        self.audit_id: str | None = None
        self.received = 0
        self.drop_next_request = False
        self.fail_next_before_commit = False
        self.drop_next_response = False

    def end_by_other(self) -> None:
        self.ended, self.audit_id = True, "a-other"

    def __call__(self, req: httpx.Request) -> httpx.Response:
        if self.drop_next_request:
            self.drop_next_request = False
            raise httpx.ConnectError("refused", request=req)
        self.received += 1
        if self.fail_next_before_commit:
            self.fail_next_before_commit = False
            raise httpx.ReadError("connection reset before commit", request=req)
        if self.ended:
            resp = httpx.Response(200, json={"result": "already_ended", "audit_id": self.audit_id})
        else:
            self.ended, self.audit_id = True, "a-1"
            resp = httpx.Response(200, json={"result": "ended", "audit_id": self.audit_id})
        if self.drop_next_response:
            self.drop_next_response = False
            raise httpx.ReadError("connection reset", request=req)
        return resp


async def test_second_call_after_unreached_first_ends_the_row() -> None:
    """Calling again is a re-execution: here the first call never reached Conclair."""
    conclair = _Conclair()
    conclair.drop_next_request = True
    rec = _Recorder(conclair)
    first = await _call(rec)
    assert first["outcome"] == "result_unknown"
    second = await _call(rec)
    assert second["body"] == {"result": "ended", "audit_id": "a-1"}


async def test_ended_after_received_uncommitted_first_call() -> None:
    """The first call reached Conclair yet ``ended`` still comes back second.

    So ``ended`` says only that the second call performed the transition.
    """
    conclair = _Conclair()
    conclair.fail_next_before_commit = True
    rec = _Recorder(conclair)
    assert (await _call(rec))["outcome"] == "result_unknown"
    second = await _call(rec)
    assert second["body"] == {"result": "ended", "audit_id": "a-1"}
    assert conclair.received == 2  # the first call did reach Conclair


async def test_already_ended_does_not_prove_first_call_ran() -> None:
    """Request lost before Conclair, then another operator ended the row."""
    conclair = _Conclair()
    conclair.drop_next_request = True
    rec = _Recorder(conclair)
    assert (await _call(rec))["outcome"] == "result_unknown"
    conclair.end_by_other()
    second = await _call(rec)
    assert second["body"] == {"result": "already_ended", "audit_id": "a-other"}


async def test_lost_response_then_second_call_returns_same_audit_id() -> None:
    """The first call committed and only its response was lost."""
    conclair = _Conclair()
    conclair.drop_next_response = True
    rec = _Recorder(conclair)
    assert (await _call(rec))["outcome"] == "result_unknown"
    second = await _call(rec)
    assert second["body"] == {"result": "already_ended", "audit_id": "a-1"}


# --- logging -------------------------------------------------------------------


@pytest.mark.parametrize("principal", [HUMAN, None])
async def test_log_carries_uuid_outcome_status_only(principal: str | None) -> None:
    rec = _Recorder(lambda req: httpx.Response(200, json={"result": "ended", "note": MARKER}))
    evidence = {**EVIDENCE, "mark": MARKER}
    with capture_logs() as logs:
        await _call(rec, principal=principal, evidence=evidence)
    mine = [e for e in logs if e.get("event") == "operator_end relay"]
    assert len(mine) == 1
    assert set(mine[0]) <= {"event", "log_level", "cc_session_uuid", "outcome", "http_status"}
    assert MARKER not in repr(logs)
    assert HUMAN not in repr(logs)


# --- not registered anywhere -----------------------------------------------------

async def test_no_instance_registers_the_function(monkeypatch: pytest.MonkeyPatch) -> None:
    from fastmcp import Client

    from magickit import config

    monkeypatch.setenv("MAGICKIT_AUTH_DISABLED", "1")
    monkeypatch.delenv("GITHUB_MCP_PAT", raising=False)
    config.get_settings.cache_clear()
    sys.modules.pop("magickit.mcp_server", None)
    try:
        mcp = importlib.import_module("magickit.mcp_server").mcp
        async with Client(mcp) as c:
            names = {t.name for t in await c.list_tools()}
        assert "chatroom_post_message" in names  # the server did build
        assert not names & FORBIDDEN_TOOL_NAMES
    finally:
        sys.modules.pop("magickit.mcp_server", None)
        config.get_settings.cache_clear()
