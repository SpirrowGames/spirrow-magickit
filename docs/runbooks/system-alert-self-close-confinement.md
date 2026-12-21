# System-alert self-close: confining the sweeper credential

Thread: spirrow-magickit / T-system-alert-self-close-carve-out
(design v0.4 msg-3328, v0.5 msg-3330; naysayer go msg-3331).

> This runbook describes code that ships **inert**. Nothing in it is done yet:
> issuing the sweeper credential, adding it to the OAuth allowlist, binding it
> in `principals` and setting `enabled: true` each wait for a separate
> `security` decision by a human (design v0.5, step 3). Until then
> `confined_principals` stays empty and nothing changes.

## What the code guarantees

A principal listed in `system_alert_self_close.confined_principals` is
confined in two stages (`src/magickit/mcp/confined_principal.py`):

1. **Middleware** (OAuth instance only): it may call `chatroom_close_thread`
   and no other tool; resource reads and prompt fetches are refused.
2. **Inside `chatroom_close_thread`**: only a close the self-close carve-out
   admitted goes through. A close with `role`, `owner_override_reason`,
   `naysayer_override_reason`, `settled_head_msg_id`, or under any other
   author is refused (the carve-out's original refusal, or
   `ConfinedCredentialCloseRefused` when no earlier stage refused).

Both stages read only `confined_principals`. They do **not** depend on
`enabled` or on `principals`: with the carve-out disabled, or with the
binding dropped from `principals`, the credential is still confined.
Pinned through the production auth provider and a real HTTP request by
`tests/unit/test_confined_principal_auth_integration.py`.

Not covered by the middleware (the same as the relay confinement):
`tools/list`, `resources/list`, `prompts/list`, `ping`,
notifications, `logging/setLevel`, `completion/complete`. The three listings
are not filtered: the sweeper credential can read every tool's name,
description and input schema, every resource's URI, name, description and
MIME type, and every prompt's name, description and argument definitions.
The listings carry no data from Conclair or Prismind, but treat everything
they describe as visible to whoever holds the credential.

Load errors (the process does not start):

- a `principals` value that is not in `confined_principals`;
- a `confined_principals` entry equal to `chatroom_relay_principal`.

## What the code does NOT guarantee

Load errors check that the settings agree with each other. They cannot see
the OAuth allowlist, and they cannot stop an operator from restoring a config
or binary that has no confinement at all. **Restoring a config without the
`confined_principals` entry, or a binary older than this change, silently
turns the sweeper credential into an ordinary credential** (every tool,
including the human override path). That is what the rules below are for.

## The invariant

While the sweeper principal can authenticate, it is listed in
`confined_principals`, and the running binary reads that setting.

"Can authenticate" includes the time after its line is removed from the
OAuth allowlist during which an already issued token is still accepted (see
"Revoking" below).

## Order to add (step 3, only after the `security` decision)

1. Add the principal to `confined_principals` and deploy. Confirm the running
   process loaded it (the setting is read at startup).
2. Add the principal to the OAuth allowlist (`principal-offboarding.md`,
   Procedure A).
3. Add it to `principals` under `orchestrator`.
4. Set `enabled: true`.

Step 1 comes first, so the credential is confined from the first request it
can make.

## Disabling

The only way to disable the carve-out is `enabled: false` **with
`confined_principals` left as it is**. Do not remove the principal from
`confined_principals` while it can authenticate.

## Recovery and rollback

While the sweeper principal can authenticate, do **not**:

- restore a config in which `confined_principals` is missing or does not list
  it (an incident restore keeps the `system_alert_self_close` block with
  `confined_principals` in it);
- roll the binary back to a release without the confinement.

If a rollback of that kind is unavoidable, in this order:

1. Remove the principal from the OAuth allowlist (`principal-offboarding.md`,
   Procedure A).
2. Confirm its existing token is refused (Procedure B steps 2–3: the running
   process enforces the file, and `--assert-absent` exits 0).
3. Roll back the binary and config **only**. The allowlist file
   (`/etc/magickit/oauth-principals`) is **not** part of the restore: do not
   restore it from a backup or snapshot, and do not restore a config or unit
   environment that sets `MAGICKIT_OAUTH_PRINCIPALS_FILE` to any other path.
   The file updated in step 1 must be the one the rollback target reads.
4. Before the rollback target serves traffic, check **its** effective
   allowlist, not the one checked in step 2:
   - before starting it: the target commit contains the allowlist release
     (`git merge-base --is-ancestor 1c77a3c <target>` exits 0; otherwise this
     rollback is forbidden, see below); the target's unit environment
     (`Environment=` / `EnvironmentFile=` as installed for the restart) sets
     `MAGICKIT_OAUTH_PRINCIPALS_FILE=/etc/magickit/oauth-principals` and
     nothing else for that variable; and `--assert-absent` for the sweeper
     principal (Procedure B step 3) exits 0 on that file;
   - after starting it: run Procedure B steps 2–3 again against the new
     invocation (2a, 2b and `--assert-absent`). If any check fails, stop the
     service at once.

Step 2 alone is not enough: it describes the deployment that is about to be
replaced. Removing the line does not revoke the token at the OAuth layer
(see "Revoking" below), so a rollback that brings back an allowlist listing
the sweeper — a restored file, or a config pointing at another file — would
accept that token again with no confinement. Steps 3 and 4 close that.
While the rollback target runs, do not add the sweeper principal back to the
allowlist: it would be an ordinary credential there.

This order works only for a rollback to a release that **has** the OAuth
allowlist (T-oauth-principal-allowlist, #196, in production from `1c77a3c`).
A release older than that has no allowlist, so step 1 does nothing there and
any token still valid at the OAuth layer is accepted. Rolling back below the
allowlist release while the sweeper credential exists is **forbidden** by this
runbook: no way to invalidate already issued tokens has been verified for it.

## Revoking (what step 1 of the design found)

Read on `develop` at `1c77a3c` (the production release), 2026-12-20:

- The OAuth allowlist file is read on **every** MCP request, with no cache. A
  principal removed from it is refused from the next request on, **with the
  token it already holds**, on the eight `on_request` methods. Pinned by
  `tests/unit/test_principal_allowlist_integration.py::test_removed_principal_refused_same_token`.
- So on a release with the allowlist, "an issued token is still accepted
  after removal" does not happen for those eight methods; the token itself is
  not revoked at the OAuth layer.
- An allowlist line cannot carry a purpose mark: the parser accepts exactly
  `google:<local>@<domain>` and one other token on a line makes the whole file
  invalid. The confinement therefore lives in `confined_principals`, as
  designed in v0.5.
