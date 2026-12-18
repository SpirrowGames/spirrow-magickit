# Principal offboarding and the OAuth principal allowlist

Thread: spirrow-magickit / T-oauth-principal-allowlist (design v6, msg-3064).

> Real infrastructure values (the service user) live in [[platform:infra-registry]];
> this document refers to them as `{{PLACEHOLDER}}` (conventions §3.1).

This is the one place that says how a person (or a credential) is removed from
Magickit. There are two doors and both must be shut:

1. **OAuth** (the public Magickit MCP instance, `not MAGICKIT_AUTH_DISABLED`):
   the allowlist file `/etc/magickit/oauth-principals`.
2. **tailnet** (the dashboard and the tailnet instance): the Tailscale admin
   console.

An offboarding is **complete only when both are done and both checks below
pass**. If either fails, record the offboarding as *incomplete* and retry the
failed side; do not call it done.

## What the allowlist guarantees (and what it does not)

The OAuth instance reads the allowlist file on every MCP request (no cache).
A principal not in the file is refused, from the next request on, with the
token it already holds, on these eight methods:

`initialize`, `tools/list`, `tools/call`, `resources/list`, `resources/read`,
`resources/templates/list`, `prompts/list`, `prompts/get`.

Not guaranteed to be refused by the allowlist: `ping`, notifications,
`logging/setLevel` (which may change that session's log level) and
`completion/complete` (no completion handler is registered; a test fails if one
is added). The OAuth endpoints (`/authorize`, `/token`, `/auth/callback`,
`/.well-known/*`) are not MCP requests and are not affected: an unlisted Google
account can still obtain a token, but no guaranteed method answers it.

Zero principals in the file (a comment-only file) means the eight methods
above are refused for everyone, the relay included. A missing, unreadable or
invalid file has the same effect (fail-closed). In every one of these cases
token issuance and the methods outside the eight are unchanged: the allowlist
is authorization for the eight methods, not a switch for all OAuth access.

## The file

- Path (production convention): `/etc/magickit/oauth-principals`.
  The code reads the path from `MAGICKIT_OAUTH_PRINCIPALS_FILE`; unset or empty
  refuses the eight protected methods to everyone (see "What the allowlist
  guarantees").
- Ownership: file `root:root 0644`, directory `/etc/magickit` `root:root 0755`.
  The service user (`{{USER_SERVICES}}`) only reads it. **No symlinks.** The code does not
  check ownership or mode; this runbook does (`stat` below), on every change.
- Syntax: one principal per line, `google:<local>@<domain>`; surrounding
  whitespace is ignored; empty lines and lines starting with `#` are ignored.
  One invalid line makes the whole file invalid (the eight protected methods
  are refused to everyone).
  Matching is exact; case is not folded.
- The relay principal (`MAGICKIT_CHATROOM_RELAY_PRINCIPAL`) must be listed
  explicitly like anyone else; it is not implied. Removing its line revokes
  the relay credential.

## Rules for every change

- **One person, one change at a time.** Do not start a change while another
  is in progress (there is no lock). Today the only administrator is Takahito.
- **Never edit the file in place.** Write a temporary file in the same
  directory, check it, then rename it over the original.
- Do not print the file to a shared log. The CLI below prints counts only.

## Procedure A — change the list (add or remove a line)

Run in a shell with `set -eu`; stop at the first failure. The directory is
checked **before** any privileged write: a temporary file is only trusted while
no one but root can replace entries in `/etc/magickit`.

```bash
set -eu
PY=<venv python of the Magickit service>
# 0. Prepare the new content in a file you own, e.g. ./oauth-principals.edit
# 1. The directory must be a real directory (not a symlink), root:root 755,
#    and its parent /etc root-owned and not group/other-writable.
[ -d /etc/magickit ] && [ ! -L /etc/magickit ] || exit 1
[ "$(stat -c '%U:%G %a' /etc/magickit)" = "root:root 755" ] || exit 1
[ "$(stat -c '%U:%G %a' /etc)" = "root:root 755" ] || exit 1
T=$(sudo mktemp -p /etc/magickit .oauth-principals.XXXXXX)
sudo install -o root -g root -m 0644 ./oauth-principals.edit "$T"
sudo -u {{USER_SERVICES}} "$PY" -m magickit.mcp.principal_allowlist --check "$T"
#    -> "ok: N principals" (exit 0). As {{USER_SERVICES}}, so readability is checked too.
sudo mv -T "$T" /etc/magickit/oauth-principals
[ "$(stat -c '%U:%G %a' /etc/magickit/oauth-principals)" = "root:root 644" ] || exit 1
[ "$(stat -c '%U:%G %a' /etc/magickit)" = "root:root 755" ] || exit 1
[ ! -L /etc/magickit/oauth-principals ] || exit 1
```

`--check` exits 2 with `error: ...` (a line number, never a line's content) if
the file is invalid or unreadable. To remove the last principal, or to refuse
the eight protected methods to everyone at once, publish a comment-only file
(an empty allowlist): `--check` then reports `ok: 0 principals`. This does
**not** stop OAuth token issuance or the methods outside the eight (see
"What the allowlist guarantees" above).

## Procedure B — offboard a person

Order: OAuth first (it takes effect on the next request and is under our
control), then tailnet.

1. **OAuth**: remove the person's `google:<email>` line with Procedure A.
2. **Check the running instance enforces that file.** Run steps 2 and 3 in
   **one** shell (the variables carry over). Both checks are mandatory and are
   tied to the unit's current invocation, not only to a PID. The block sets
   every variable steps 2 and 3 use, so a retry in a fresh shell starts here:

   ```bash
   set -euo pipefail
   UNIT=<magickit OAuth unit>
   PY=<venv python of the Magickit service>
   INV=$(systemctl show -p InvocationID --value "$UNIT")
   [ -n "$INV" ] || exit 1
   PID=$(systemctl show -p MainPID --value "$UNIT")
   [ -n "$PID" ] && [ "$PID" != 0 ] || exit 1
   # 2a. The process received the expected path.
   COUNT=$(sudo grep -zFxc \
     'MAGICKIT_OAUTH_PRINCIPALS_FILE=/etc/magickit/oauth-principals' \
     "/proc/$PID/environ") || exit 1
   [ "$COUNT" = 1 ] || exit 1
   # 2b. This invocation's main process logged the allowlist activation.
   ACTIVE=$(sudo journalctl _SYSTEMD_INVOCATION_ID="$INV" _PID="$PID" \
     -o cat --no-pager | grep -cF 'oauth principal allowlist active') || exit 1
   [ "$ACTIVE" -ge 1 ] || exit 1
   ```

   2a reads the environment the running process actually received
   (`Environment=` and `EnvironmentFile=` both end up there) and prints only a
   count. 2a alone is not enough: a process of a release from before the
   allowlist can carry the same variable and ignore it. 2b is the evidence that
   this process installed the middleware: `install()` logs the event
   `oauth principal allowlist active` once at startup, after adding the
   middleware (the event and the literal string above are pinned by
   `tests/unit/test_principal_allowlist.py::test_install_logs_activation_event`
   and `::test_runbook_greps_the_activation_event`). The journal is filtered
   by both the unit's current `InvocationID` and the main PID; the two
   journal fields are ANDed. A PID alone is not enough: PIDs are reused and
   the journal keeps entries across process lifetimes, so an activation line
   from an earlier process that had the same PID would otherwise count. The
   invocation ID is new for every start of the unit. If 2b finds nothing
   (including because the journal has rotated past the start), restart the service and run step 2 again; until it
   passes, the offboarding is *incomplete*. If the path is ever changed,
   restart the service and repeat both checks before relying on the new path.

3. **Check the person is gone, as the parser sees it.** The principal is read
   from stdin so it does not land in shell history or the process list.

   ```bash
   set -eu
   read -r P || exit 1          # type: google:<email>
   [ -n "$P" ] || exit 1
   printf '%s\n' "$P" | sudo -u {{USER_SERVICES}} "$PY" -m magickit.mcp.principal_allowlist \
     --check /etc/magickit/oauth-principals --assert-absent
   ```

   Then, still in the same shell, confirm the service was not restarted
   during steps 2–3 (otherwise the checks describe a process that is gone):

   ```bash
   [ "$(systemctl show -p InvocationID --value "$UNIT")" = "$INV" ] || exit 1
   [ "$(systemctl show -p MainPID --value "$UNIT")" = "$PID" ] || exit 1
   ```

   If either differs (the `exit 1` ends the shell), run steps 2 and 3 again
   from the start of step 2, in a new shell.

   Exit codes of the `--assert-absent` call: `0` = not in the list
   (`present: 0 of 1`), `1` = still listed (`present: 1 of 1`), `2` = invalid file or invalid input (stdin must hold
   exactly one valid `google:<email>` line; empty input, a missing prefix or two
   lines are all exit 2). Only `0` passes.

4. **Positive check (only if a listed administrator principal remains):** from
   your own connector, `tools/list` succeeds. If only the relay remains, or the
   list is now empty, the count from step 3 / Procedure A is the check.
5. **The person's own token** is checked only if you already hold it. Do not
   collect anyone's token for this. That an existing token is refused on the
   next request is pinned by
   `tests/unit/test_principal_allowlist_integration.py::test_removed_principal_refused_same_token`.
6. **tailnet**: remove the user / device in the Tailscale admin console and
   confirm it is gone there.
7. Record the offboarding as complete only when steps 1–6 all passed.

## First deployment (production, by Takahito's instruction only)

Activating the new release before the file exists refuses the eight protected
methods for everyone, the relay included. The release that is running before
this deployment has no `magickit.mcp.principal_allowlist` module, so its `$PY`
cannot run `--check`: the file is validated with the **new** release, staged
beside the live one, before the service is restarted. Order:

1. **Stage the new release without activating it.** Check out the commit to be
   deployed in a separate directory that nothing serves (`STAGE=<that
   checkout>`). Do not touch the live checkout and do not restart.
2. **Create the directory** (`sudo install -d -o root -g root -m 0755
   /etc/magickit`) and the file with Procedure A, except that the `--check`
   line runs the staged code:

   ```bash
   sudo -u {{USER_SERVICES}} env PYTHONPATH="$STAGE/src" "$PY" \
     -m magickit.mcp.principal_allowlist --check "$T"
   ```

   List Takahito's `google:` principal and the relay principal. `PYTHONPATH`
   puts the staged `src` ahead of the live install, so the live venv's
   dependencies run the new module. This holds only while the release adds no
   dependency the live venv lacks; if it does, build a venv for the staged
   release and use its python as `$PY` instead.
3. Set `MAGICKIT_OAUTH_PRINCIPALS_FILE=/etc/magickit/oauth-principals` for the
   OAuth unit.
4. Deploy the staged commit to the live checkout and restart; run Procedure B
   step 2 (both 2a and 2b); confirm `tools/list` from Takahito's connector and
   a relay post. From here on Procedure A runs with the live `$PY` unchanged.
5. Record the current state of the GCP OAuth consent screen (publishing
   status, test users). It is an extra layer; the allowlist is required either
   way.

The startup log warns if the relay principal is configured but not listed, or
if the file is unusable; startup itself is never blocked (the eight protected
methods are refused instead).
