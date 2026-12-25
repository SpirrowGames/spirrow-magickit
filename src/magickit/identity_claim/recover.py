"""Release an identity claim from the Magickit host (T48 stage 1, v1 §3)::

    python -m magickit.identity_claim.recover <claim_id> --by <name> --reason <text>
    python -m magickit.identity_claim.recover --list [--project <p>] [--all]
        [--limit <n>] [--cursor <next_cursor>]

This is the only way a human releases a claim, and the only way to release
a claim with no recorded owner. Since stage 2 the MCP tool
``identity_release`` releases only the caller's own claim (by its verified
principal). The loop
cannot use this command for the same reason it cannot use ssh -- it is a
process on the host, not a tool on the MCP surface (the same boundary as
:mod:`magickit.deploy.approval`).

``--by`` is a record, not a credential. A shell on this host can already
write the SQLite file directly; this command grants nothing new. What it
buys is that the release goes through the store (only an ``active`` claim
moves, to ``released_by_human``) and leaves an audit row with
``via=host-cli`` in the same transaction.
"""

from __future__ import annotations

import argparse
import asyncio
import json
import sys
from typing import Any

from magickit.identity_claim.store import (
    DEFAULT_LIST_LIMIT,
    ClaimStoreError,
    IdentityClaimStore,
)


async def _run(store: IdentityClaimStore, args: argparse.Namespace,
               stale_seconds: int) -> dict[str, Any]:
    if args.list:
        try:
            page = await store.list_claims(
                project=args.project or None,
                include_inactive=args.all,
                stale_seconds=stale_seconds,
                limit=args.limit,
                after=args.cursor or None,
            )
        except ClaimStoreError as exc:
            return {"ok": False, "error": exc.error, "message": exc.message}
        return {"ok": True, **page}
    if not args.claim_id:
        return {"ok": False, "error": "claim_id_required",
                "message": "give a claim_id, or --list"}
    try:
        result = await store.release_by_human(
            args.claim_id, released_by=args.by or "", reason=args.reason or ""
        )
    except ClaimStoreError as exc:
        return {"ok": False, "error": exc.error, "message": exc.message}
    if result["result"] == "released":
        return {"ok": True, "state": "released_by_human",
                "claim_id": args.claim_id,
                "request_id": result["row"]["request_id"]}
    if result["result"] == "stale":
        return {"ok": False, "error": "stale", "state": result["row"]["state"],
                "message": "the claim is not active; nothing changed"}
    return {"ok": False, "error": "not_found", "message": "no such claim_id"}


def main(argv: list[str] | None = None,
         store: IdentityClaimStore | None = None) -> int:
    parser = argparse.ArgumentParser(
        prog="python -m magickit.identity_claim.recover",
        description="Release an active identity claim from this host, or list claims.",
    )
    parser.add_argument("claim_id", nargs="?", default="")
    parser.add_argument("--by", default="",
                        help="who is releasing. A record, not a credential.")
    parser.add_argument("--reason", default="", help="why; kept in the audit row")
    parser.add_argument("--list", action="store_true", help="list claims instead")
    parser.add_argument("--project", default="", help="with --list: one project")
    parser.add_argument("--all", action="store_true",
                        help="with --list: include inactive rows")
    parser.add_argument("--limit", type=int, default=DEFAULT_LIST_LIMIT,
                        help="with --list: rows per page (max 1000). The output "
                             "says truncated=true and next_cursor when more match")
    parser.add_argument("--cursor", default="",
                        help="with --list: continue after this next_cursor")
    args = parser.parse_args(argv)

    from magickit.config import get_settings  # noqa: PLC0415

    settings = get_settings()
    if store is None:
        store = IdentityClaimStore(settings.db_path)
    result = asyncio.run(_run(store, args, settings.identity_claim_stale_seconds))
    print(json.dumps(result, ensure_ascii=False, indent=2))
    return 0 if result.get("ok") else 1


if __name__ == "__main__":
    sys.exit(main())
