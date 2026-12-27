# System-alert self-close: confining the sweeper credential

Thread: spirrow-magickit / T-system-alert-self-close-carve-out
(design v0.4 msg-3328, v0.5 msg-3330; naysayer go msg-3331;
emergency rollback exception: ruling msg-3490, design v0.7 msg-3507, go msg-3508).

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

### Normal operation

While the sweeper principal can authenticate, both of these hold:

- it is listed in `confined_principals`;
- the running binary has the confinement (`2364463` or later) and reads that
  setting.

"Can authenticate" includes the time after its line is removed from the
OAuth allowlist during which an already issued token is still accepted at
the OAuth layer (see "Revoking" below).

### Emergency exception (approved by Takahito, 2026-12-22, msg-3490)

A rollback to a release without the confinement is allowed only as an
emergency exception, and only under all of these conditions (details in
"Recovery and rollback" below):

1. Before the rollback, the principal is removed from the OAuth allowlist and
   its token is confirmed refused.
2. For the whole time the rollback target runs, the allowlist keeps refusing
   that token. During the exception the allowlist is the **only** thing that
   stops the token, so a rollback target that cannot keep refusing it is not
   covered by the exception.
3. After the exception has been used, the principal is not added back to the
   allowlist by this runbook at all (see "After the exception").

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

In normal operation, while the sweeper principal can authenticate, do **not**:

- restore a config in which `confined_principals` is missing or does not list
  it (an incident restore keeps the `system_alert_self_close` block with
  `confined_principals` in it);
- roll the binary back to a release without the confinement (older than
  `2364463`).

### Emergency rollback to a release without the confinement

This is the emergency exception above. Allowed targets: releases that
contain `1c77a3c` (the OAuth allowlist release) and do not contain
`2364463`. Follow this order:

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
     (`git merge-base --is-ancestor 1c77a3c <target>` exits 0; otherwise the
     exception does not apply, see below); the target's unit environment
     (`Environment=` / `EnvironmentFile=` as installed for the restart) sets
     `MAGICKIT_OAUTH_PRINCIPALS_FILE=/etc/magickit/oauth-principals` and
     nothing else for that variable; and `--assert-absent` for the sweeper
     principal (Procedure B step 3) exits 0 on that file;
   - after starting it: run Procedure B steps 2–3 again against the new
     invocation (2a, 2b and `--assert-absent`). If any check fails, stop the
     service at once.
5. For as long as the rollback target (or any other release without the
   confinement) runs, keep the exclusion in place through every later change:
   - every change to the allowlist file, and every restore of it or of a
     config or unit environment from a backup or snapshot, keeps the sweeper
     principal out. The file is read on every request (see "Revoking"
     below), so a change to it takes effect at once, and a check run after
     the change comes too late: a request made in between has already been
     accepted. So the sweeper principal is checked **before** the change
     can serve a request:
     - a change or restore of the allowlist file is staged as in Procedure A
       (a temporary file in the same directory). Run `--check <temporary
       file> --assert-absent` for the sweeper principal on the staged file
       (the Procedure B step 3 command with the temporary path) and rename
       it over the original only if that exits 0. The rename publishes it
       in one step. Do not copy, extract or edit into the live file;
     - a restore that cannot be staged and checked that way (a filesystem
       or volume snapshot, a restore that writes the live file directly),
       and every restore of a config or unit environment, is done with the
       service stopped. Repeat step 4: complete its pre-start checks before
       starting the service, and its post-start checks before it serves
       traffic;
     - after every change and restore, also run `--assert-absent` for the
       sweeper principal (Procedure B step 3) on the live file, as an
       extra check. If it does not exit 0, stop the service at once;
   - before every later restart, redeploy or replacement serves traffic,
     repeat step 4 for that invocation: its pre-start checks before
     starting it, and its post-start checks before it serves traffic. If any check fails, stop the service at once.

Step 2 alone is not enough: it is run on the deployment that is about to be
replaced, so it passes whatever the rollback target is. Removing the line
does not revoke the token at the OAuth layer (see "Revoking" below), so a
rollback that brings back an allowlist listing the sweeper — a restored
file, or a config pointing at another file — would accept that token again
with no confinement. Steps 3 and 4 establish that the allowlist refuses the
token when the rollback target starts and on its first invocation; they say
nothing about later restarts, redeploys or restores. Condition 2 of the
exception (refusal for the whole time the rollback target runs) holds only
if step 5 is followed for every one of those as well. In step 5 the check
before publication (or with the service stopped) is what keeps the token
refused; the check after the change only finds a mistake once requests may
already have been accepted, so it does not replace the check before.

**Releases older than `1c77a3c` are outside the exception.** Such a release
has no OAuth allowlist (T-oauth-principal-allowlist, #196, in production
from `1c77a3c`), so after the rollback nothing keeps refusing a token still
valid at the OAuth layer, and condition 2 cannot hold. Step 2 would still
pass there, because it runs on the process being replaced; that is why the
target check in step 4 is required. No way to invalidate already issued
tokens has been verified, so there is no route to such a release while the
sweeper credential exists.

### After the exception

Once the exception has been used, **do not add the principal back to the
OAuth allowlist** (do not run Procedure A for it) — not after returning to
a release with the confinement either. This runbook has no re-registration
procedure: re-registering that principal, or issuing a new principal to
replace it (which would be a second confined principal), needs a new
`security` decision by a human. Reason: the approval (msg-3490) is read in
two ways about when the ban ends, and no way to confirm that already
issued tokens have expired has been verified (design v0.7, msg-3507).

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
