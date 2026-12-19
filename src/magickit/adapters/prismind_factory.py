"""The one place a Prismind adapter is built (Q-1, r1 §3-2/§3-4).

T-magickit-asserts-prismind-principal. Every Prismind adapter in ``src/``
comes from :func:`prismind_adapter`. ``tests/unit/test_prismind_factory_guard.py``
is a syntactic check, and its module docstring is the contract: in short,
outside ``adapters/prismind.py`` and this module ``PrismindAdapter`` may be
imported only under ``TYPE_CHECKING`` and named only in annotations (plus the
deprecated re-export in ``adapters/__init__.py``); ``prismind_url`` is read
only in ``config.py`` and ``adapters/prismind_transport.py``; the factory is
only ever called by its plain name, with the process settings. Since every
site builds through the factory, an explicit ``tcp:`` endpoint is honoured
everywhere and
:func:`check_startup_settings` accepts it; a ``uds:`` endpoint is still
refused at startup until the principal is asserted on the wire.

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
  Measured by reading the call sites on 2026-12-19 when this module was
  added: every site calls the factory inside a tool function or request
  handler, and none keeps an adapter at module level.
- Binding is all this module does. Nothing here puts the principal on the
  wire: the session ``PrismindAdapter._get_session`` opens does not read
  ``auth``, and tool calls keep their own ``user`` arguments. Asserting the
  principal downstream (``_meta`` on each ``tools/call``) is the next Q-1
  increment, in ``PrismindAdapter.call_tool``; until it lands, a ``uds:``
  endpoint must not be deployed.
- Callers that have no authenticated principal of their own pass
  ``auth=None`` on purpose: the identity gates (``GateRead`` was cut, r2
  Obj-1-1; pinned by ::test_gate_adapter_carries_no_principal), the web
  dashboard (the web principal was cut, r2 Obj-1-2) and the health probes.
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

    Refuses inconsistent endpoint settings (r2 Obj-1-6). An explicit ``tcp:``
    endpoint is accepted: every construction site goes through
    :func:`prismind_adapter`, so it is the endpoint every call uses (pinned by
    tests/unit/test_prismind_factory_guard.py::test_explicit_tcp_endpoint_reaches_every_migrated_site).
    A ``uds:`` endpoint is refused until the principal is asserted on the
    wire (``_meta`` on each ``tools/call``): Prismind's principal socket must
    not be used by a Magickit that does not assert one.
    Pinned by tests/unit/test_prismind_settings.py::test_startup_accepts_tcp_refuses_uds_until_principal
    and ::test_startup_refuses_uds_endpoint_in_both_entry_points.
    """
    endpoint = settings.prismind_endpoint_resolved()
    if endpoint.is_uds:
        raise PrismindConfigError(
            "prismind_endpoint uds: is not accepted yet: Magickit does not "
            "assert a principal on Prismind calls, so use a tcp: endpoint or "
            "prismind_url"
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
