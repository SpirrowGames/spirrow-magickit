"""T48 stage 1: identity exclusive claim (Magickit side).

Thread: spirrow-magickit/T-T48-stage1-identity-exclusive-claim (design v2,
Bohr msg-2373, go Einstein). Parent: spirrow-mindwire/T48-identity-exclusive-claim.
ADR-2026-12-08-27 is the basis for the claim living in Magickit; liveness,
expiry and recovery follow T48 v4 and ruling B, not that ADR.

- :mod:`.store` -- SQLite state (``identity_claims`` + an append-only audit).
- :mod:`.tools` -- the MCP tools, registered only when
  ``identity_claim_enabled`` is true.
- :mod:`.recover` -- the host CLI, the only release path in stage 1.
"""
