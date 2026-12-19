"""The one place a Prismind adapter is built (Q-1, r1 §3-2/§3-4).

T-magickit-asserts-prismind-principal. Every Prismind adapter in ``src/`` is
to come from :func:`prismind_adapter`. Moving the existing construction sites
here, and the AST guard that holds them here, is a separate change; until it
lands, sites outside this module still build ``PrismindAdapter`` directly
from ``prismind_url`` (TCP only, as before). So that no endpoint can be in
force that those sites ignore, :func:`check_startup_settings` refuses any
non-empty ``prismind_endpoint`` at startup until that change lifts it.

The principal:

- :class:`PrismindCallAuth` is immutable and built only here, from the
  verified principal of the current MCP request (``current_principal()``,
  read from the verified access token -- never from tool arguments or an
  inbound ``_meta``) mapped through ``prismind_principal_users`` by exact
  match. An unmapped principal, an empty map, or no principal at all gives
  ``None``: the call carries no principal.
- The auth is handed to the factory explicitly and bound, frozen, to the
  adapter it builds; each factory call builds a new adapter
  (tests/unit/test_prismind_factory.py::test_each_factory_call_builds_a_new_adapter).
- Binding is all this module does. Nothing here puts the principal on the
  wire: the session ``PrismindAdapter._get_session`` opens does not read
  ``auth``, and tool calls keep their own ``user`` arguments. Asserting the
  principal downstream (``_meta`` on each ``tools/call``) is the next Q-1
  increment, in ``PrismindAdapter.call_tool``; until it lands, a ``uds:``
  endpoint must not be deployed.
- Callers that have no authenticated principal of their own pass
  ``auth=None`` on purpose: the identity-sync sender in ``main.py``.
"""

from __future__ import annotations

from collections.abc import Iterable, Mapping
from dataclasses import dataclass
from typing import TYPE_CHECKING, Literal

from magickit.adapters.prismind import PrismindAdapter
from magickit.adapters.prismind_transport import PrismindConfigError, PrismindEndpoint

if TYPE_CHECKING:
    from magickit.config import Settings


@dataclass(frozen=True)
class PrismindCallAuth:
    """A principal Magickit itself authenticated, mapped to a Prismind user."""

    principal: str
    principal_kind: Literal["oauth"]
    user: str


def call_auth_for_principal(
    principal: str | None, users: Mapping[str, str]
) -> PrismindCallAuth | None:
    """Map a verified principal to a Prismind user. Exact match only.

    Pinned by tests/unit/test_prismind_factory.py::test_mapping_exact_match_only.
    """
    if not principal:
        return None
    user = users.get(principal)
    if not user:
        return None
    return PrismindCallAuth(principal=principal, principal_kind="oauth", user=user)


def request_call_auth(settings: "Settings") -> PrismindCallAuth | None:
    """The auth for the current MCP request, from its verified access token."""
    from magickit.mcp.tools.chatroom_relay import current_principal

    return call_auth_for_principal(current_principal(), settings.prismind_principal_users)


def check_startup_settings(settings: "Settings") -> PrismindEndpoint:
    """Startup check for both entry points; raises ``PrismindConfigError``.

    Refuses inconsistent endpoint settings (r2 Obj-1-6) and, until every
    construction site goes through :func:`prismind_adapter`, any non-empty
    ``prismind_endpoint``: the unmigrated sites read ``prismind_url`` only,
    so another endpoint would be reported while they talk to the legacy one.
    Pinned by tests/unit/test_prismind_settings.py::test_startup_refuses_explicit_endpoint_until_migration
    and ::test_mcp_server_startup_refuses_explicit_endpoint /
    ::test_api_startup_refuses_explicit_endpoint.
    """
    endpoint = settings.prismind_endpoint_resolved()
    if settings.prismind_endpoint.strip():
        raise PrismindConfigError(
            "prismind_endpoint is not accepted yet: some Prismind adapters are "
            "still built from prismind_url, so set prismind_url instead"
        )
    return endpoint


def prismind_adapter(
    settings: "Settings",
    auth: PrismindCallAuth | None,
    *,
    opt_in_categories: Iterable[str] | None = None,
) -> PrismindAdapter:
    """Build a Prismind adapter for the endpoint in force, bound to ``auth``."""
    endpoint = settings.prismind_endpoint_resolved()
    return PrismindAdapter(
        sse_url=endpoint.sse_url,
        timeout=settings.prismind_timeout,
        opt_in_categories=opt_in_categories,
        endpoint=endpoint,
        auth=auth,
    )
