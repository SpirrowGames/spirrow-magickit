"""The deploy runner: lock, pin, back up, run the agent, restart, verify.

Runs as its own transient unit, started by
:mod:`magickit.deploy.launcher` when a human approves a request. It is
outside the MCP server's sandbox, which is the point: the MCP server
cannot restart a service or write to a repo (measured -- ``sudo`` is
blocked by ``NoNewPrivileges`` and the trees are read-only to it), so
the ability to deploy is not reachable from the surface that files
requests. Reaching the unauthenticated MCP tool gets you a queued
request and nothing else.

The order of steps is the design. Everything that can refuse happens
before anything that changes state:

1. lock the target (R-9), and mark any deploy left ``running`` by a
   dead runner as ``interrupted``; then, for a target that declares
   one, take the service's own exclusive lock
   (:mod:`magickit.deploy.exclusive`) without waiting. It is held to the
   end -- diagnosis and the recording of a failure or a crash included
   -- so the service's own work cannot start on a half-deployed tree
   while the runner is alive. Two cases release it before the result is
   recorded, and both leave the same window: (a) the runner process dies
   abruptly (``SIGKILL``, OOM, host loss) while holding it and before
   the result is recorded -- the kernel releases the lock; (b) recording
   a crash fails on both of the attempts made while it is held -- the
   error propagates and the lock is released. Either way the request is
   left ``running`` until the next deploy of the target reaps it as
   ``interrupted``, and between those two moments the service's own work
   can start on whatever tree the runner left. A runner that dies after
   the result is recorded but before the lock is released leaves that
   recorded result as it is; there is nothing ``running`` to reap
2. pick the directory to work in -- the *standby* slot for a two-slot
   target (:mod:`magickit.deploy.releases`), the live tree otherwise
3. pin it to the approved commit -- refuses on a dirty tree, an
   unresolvable ref, or a non-fast-forward, all before any write
4. read the current migration revision, so a later one can be compared
5. back up (R-2), unconditionally, before the agent exists, using the
   *live* release's script rather than the one being deployed
6. re-check the migration gate against ``origin/main`` and run the agent
   with migrations allowed or denied accordingly
7. switch the symlink -- for a two-slot target, this is the moment the
   deploy becomes real, and it is the last thing before the restart
8. restart -- the runner's step, never the agent's
9. check health, read back the sha through the path systemd uses, and if
   it is bad, hand the wreckage to a read-only agent for a diagnosis

Step 7 is why this design needs no automatic rollback to be safe: for a
two-slot target every step before it happens in a directory nothing is
serving, so a refusal anywhere above leaves the live release untouched
and there is nothing to undo.

Steps 6 and 7 are the runner's rather than the agent's for two reasons.
The unit name is already magickit's (R-4 puts it in the registry), so
nothing rots by keeping the restart here; and with the restart out of
the agent's job description the agent needs no privilege at all, which
is what lets its unit set ``NoNewPrivileges=true`` and turn "must not
escalate" from an instruction into a kernel refusal.
"""

from __future__ import annotations

import os
import subprocess
import sys
import time
from contextlib import ExitStack
from dataclasses import replace
from datetime import UTC, datetime
from pathlib import Path

import httpx

from magickit.deploy import agent as agent_mod
from magickit.deploy import exclusive, records, releases
from magickit.deploy import pin as pin_mod
from magickit.deploy.records import (
    SERVICE_DOWN,
    SERVICE_UNKNOWN,
    SERVICE_UP_NEW,
    SERVICE_UP_PREVIOUS,
    SERVICE_UP_UNKNOWN_VERSION,
    STATUS_APPROVED,
    STATUS_FAILED,
    STATUS_RUNNING,
    STATUS_SUCCEEDED,
    DeployRequest,
    DeployResult,
    DeployStore,
    StepResult,
    utcnow,
)
from magickit.deploy.registry import DEPLOY_REF, DeployTarget, TargetNotAllowedError, resolve_target
from magickit.utils.logging import get_logger

logger = get_logger(__name__)

BACKUP_TIMEOUT_S = 900.0
RESTART_TIMEOUT_S = 300.0
#: lexora's pre-restart waits up to 300s for in-flight codex runs.
PRE_RESTART_TIMEOUT_S = 360.0
#: lexora's post-restart may run verify_codex (seconds) and polls status.
POST_RESTART_TIMEOUT_S = 600.0
HEALTH_POLL_INTERVAL_S = 2.0
#: One attempt. lexora's /health is known to take 20-30s sometimes, and
#: a timeout shorter than that turns a slow service into a failed deploy.
HEALTH_REQUEST_TIMEOUT_S = 40.0


class _Steps:
    """Accumulates step results so a failure keeps the ones before it."""

    def __init__(self) -> None:
        self.items: list[StepResult] = []

    def record(self, name: str, ok: bool, detail: str = "") -> StepResult:
        step = StepResult(name=name, ok=ok, detail=detail[:2000], finished_at=utcnow())
        self.items.append(step)
        logger.info("Deploy step", step=name, ok=ok, detail=detail[:200])
        return step

    def as_dicts(self) -> list[dict]:
        return [s.to_dict() for s in self.items]


def run(request_id: str, *, store: DeployStore | None = None) -> DeployResult:
    """Execute one approved deploy request. Never raises for deploy failure.

    The one exception: for a target with an exclusive lock, if the crash
    could not be recorded on either of two attempts made while the lock
    was held, the error propagates rather than being recorded unlocked
    (see the outer handler below).
    """
    store = store or records.get_store()
    request = store.load(request_id)
    steps = _Steps()

    # R-3 held here as well as at the call site. Until now the guarantee
    # rested entirely on `deploy_approve` being the only caller of the
    # launcher, so `python -m magickit.deploy.runner <id>` would deploy a
    # request nobody had approved. The invariant belongs where it is
    # relied upon.
    if request.status != STATUS_APPROVED or not (request.approved_by or "").strip():
        return _fail(
            store,
            request,
            steps,
            error=(
                f"request {request.request_id} is {request.status} and was not "
                "approved by anyone; the runner only executes approved requests. "
                "Nothing was changed."
            ),
            service_state=SERVICE_UNKNOWN,
        )

    try:
        target = resolve_target(request.target)
    except TargetNotAllowedError as exc:
        return _fail(
            store,
            request,
            steps,
            error=str(exc),
            service_state=SERVICE_UNKNOWN,
        )

    # `outcome` is set the moment a result has been recorded, so an error
    # from releasing a lock afterwards cannot be mistaken for a crash of
    # the deploy and overwrite what was recorded. Pinned by
    # tests/unit/test_deploy_runner.py::
    # test_a_failing_lock_release_does_not_overwrite_a_recorded_success.
    outcome: DeployResult | None = None
    # Set once the target's exclusive lock is held. From then on a failure
    # is recorded only while the lock is still held: the outer handler,
    # which runs after the lock is gone, must not record it instead.
    exclusive_held = False
    try:
        with store.target_lock(request.target):
            store.reap_interrupted(request.target, excluding=request.request_id)
            request.status = STATUS_RUNNING
            request.started_at = utcnow()
            store.save(request)
            store.audit(
                "started",
                request_id=request.request_id,
                target=request.target,
                ref=request.ref,
                approved_by=request.approved_by,
            )
            with ExitStack() as held:
                if target.exclusive_lock is not None:
                    # Only the taking is caught here. Everything that runs
                    # while the lock is held -- the deploy, the diagnosis,
                    # and the crash record below -- is outside this `try`,
                    # so an error there can never be reported as "the lock
                    # was not taken, nothing was changed". Pinned by
                    # tests/unit/test_deploy_runner.py::
                    # test_an_oserror_while_held_is_a_crash_not_a_lock_refusal and
                    # test_an_oserror_inside_the_crash_record_is_recorded_while_held.
                    try:
                        held.enter_context(exclusive.hold(target.exclusive_lock))
                    except exclusive.ExclusiveLockError as exc:
                        steps.record("exclusive-lock", False, str(exc))
                        outcome = _fail(
                            store,
                            request,
                            steps,
                            error=(
                                f"{target.name}'s own exclusive lock could not be "
                                f"taken: {exc}. Nothing was changed."
                            ),
                            service_state=SERVICE_UNKNOWN,
                            services=list(target.services),
                        )
                        return outcome
                    exclusive_held = True
                    steps.record("exclusive-lock", True, str(target.exclusive_lock))
                try:
                    outcome = _run_locked(store, request, target, steps)
                except Exception as exc:  # noqa: BLE001 -- see _crashed
                    # Recorded while the exclusive lock is still held: a
                    # crash after the switch leaves the tree in whatever
                    # state it reached, and the service's own work must not
                    # start on it before the failure is on record. Pinned by
                    # tests/unit/test_deploy_runner.py::
                    # test_the_lock_is_held_while_a_crash_after_the_switch_is_recorded.
                    outcome = _crashed_twice(store, request, target, steps, exc)
                return outcome
    except records.DeployLockedError as exc:
        return _fail(
            store,
            request,
            steps,
            error=f"{exc}. Nothing was changed.",
            service_state=SERVICE_UNKNOWN,
            services=list(target.services),
        )
    except Exception as exc:  # noqa: BLE001 -- see _crashed
        if outcome is not None:
            # The deploy's result is already on record; this came from
            # letting go of a lock afterwards. Reporting it as a deploy
            # crash would overwrite a true result with a false one.
            logger.exception(
                "Releasing a deploy lock failed after the result was recorded",
                request_id=request.request_id,
            )
            return outcome
        if exclusive_held:
            # Both recording attempts failed while the exclusive lock was
            # held. A third, made here, would run with the lock released
            # and the request still `running` -- the window the lock
            # exists to close. Let it escape: the request stays `running`
            # and the next deploy of this target reaps it as
            # `interrupted` (tests/unit/test_deploy_runner.py::
            # test_taking_the_lock_reaps_a_deploy_whose_runner_died), and
            # the runner unit's own failure is the loud signal. Pinned by
            # tests/unit/test_deploy_runner.py::
            # test_a_crash_that_cannot_be_recorded_is_not_recorded_unlocked.
            logger.exception(
                "Deploy runner crashed and its failure could not be recorded",
                request_id=request.request_id,
            )
            raise
        return _crashed(store, request, target, steps, exc)


def _crashed_twice(
    store: DeployStore,
    request: DeployRequest,
    target: DeployTarget,
    steps: _Steps,
    exc: Exception,
) -> DeployResult:
    """:func:`_crashed`, retried once if recording the crash itself fails.

    Called while the locks are still held, so both attempts happen before
    anything else may touch the target. The retry records the *original*
    crash, ``exc``: the recording error is logged on its own and never
    stands in for the deploy's diagnosis (tests/unit/test_deploy_runner.py::
    test_an_oserror_inside_the_crash_record_is_recorded_while_held). A
    second failure propagates.
    """
    try:
        return _crashed(store, request, target, steps, exc)
    except Exception as recording_exc:  # noqa: BLE001 -- the retry is the handling
        logger.exception(
            "Recording the deploy crash failed; retrying while the locks are held",
            request_id=request.request_id,
            exc_info=recording_exc,
        )
    # The retry runs outside the handler above, so no recording error is
    # "being handled" while it logs; and _crashed names its exception
    # explicitly anyway. Each log event carries its own exception: pinned by
    # tests/unit/test_deploy_runner.py::
    # test_an_oserror_inside_the_crash_record_is_recorded_while_held.
    return _crashed(store, request, target, steps, exc)


def _crashed(
    store: DeployStore,
    request: DeployRequest,
    target: DeployTarget,
    steps: _Steps,
    exc: Exception,
) -> DeployResult:
    """Turn an unexpected exception into a recorded failure.

    The request may already be marked `running`, so an escaping exception
    would leave it that way with no process behind it, and nothing would
    reap it until an unrelated deploy of the same target happened along.
    A crash has to become a recorded failure, whatever it was.
    """
    logger.exception("Deploy runner crashed", request_id=request.request_id, exc_info=exc)
    return _fail(
        store,
        request,
        steps,
        error=(
            f"the deploy runner failed unexpectedly ({type(exc).__name__}: {exc}). "
            "Check the service directly -- the state at the moment of the crash "
            "was not recorded."
        ),
        service_state=SERVICE_UNKNOWN,
        services=list(target.services),
    )


def _run_locked(
    store: DeployStore,
    request: DeployRequest,
    target: DeployTarget,
    steps: _Steps,
) -> DeployResult:
    # ── 0. where does this deploy do its work? ───────────────────
    #
    # For a two-slot target that is the *standby* directory, while the
    # live one keeps serving untouched; the deploy becomes real at the
    # symlink switch, after the agent has had its say. For an in-place
    # target it is the live tree, as before, and the switch step is a
    # no-op. Everything between here and the restart is written against
    # `work` so the two cases do not fork.
    slots = None
    if target.uses_releases:
        try:
            slots = releases.resolve(target.releases_root)
        except releases.ReleaseLayoutError as exc:
            return _fail(
                store,
                request,
                steps,
                error=(
                    f"{target.name} is configured for release directories but the "
                    f"layout is not usable: {exc}. Refusing to guess which directory "
                    "is live. Nothing was changed."
                ),
                service_state=_observe_service(target, steps, restarted=False)[0],
                services=list(target.services),
            )
        steps.record(
            "release-slots", True, f"current={slots.current}, preparing={slots.standby}"
        )

    work = slots.standby_path if slots else target.repo_path
    repo = work

    # What is serving *right now*, captured before anything moves.
    #
    # Not the same thing as the pin's `previous_sha`, which is the HEAD
    # of the directory being pinned. For an in-place target those
    # coincide; for a two-slot target the pin reports what the *standby*
    # was at, which is one release older than what is live. Reporting
    # that as "the version this replaced" was wrong in two ways: R-7's
    # reader was told the wrong thing, and `deploy_rollback` takes its
    # target commit from this field, so undoing a deploy would have
    # skipped a release and gone two back. Observed in production on the
    # third real deploy -- 466bb28 was reported while 1605720 was live.
    live_sha_before = _safe_head(slots.current_path) if slots else None

    # ── 1. pin (nothing is restarted if this refuses) ────────────
    try:
        pinned = pin_mod.pin(repo, request.ref)
    except pin_mod.PinRefusedError as exc:
        return _fail(
            store,
            request,
            steps,
            error=f"could not pin {request.ref}: {exc}",
            service_state=_observe_service(target, steps, restarted=False)[0],
            services=list(target.services),
        )
    steps.record(
        "pin",
        True,
        f"{work.name}: {pinned.previous_sha[:12]} -> {pinned.sha[:12]} ({pinned.ref})"
        + (" [detached: ref override]" if pinned.detached else ""),
    )

    # ── 2. the migration gate (R-2) ──────────────────────────────
    revision_before = _alembic_revision(repo)
    migration_allowed, gate_reason = _migration_gate(repo, request, pinned.sha)
    steps.record(
        "migration-gate",
        True,
        ("allowed: " if migration_allowed else "blocked: ") + gate_reason,
    )

    # ── 2b. a shut gate must also bind the restart ───────────────
    #
    # Denying alembic to the agent is not sufficient, because the agent
    # is not the only thing that runs it. conclair's unit carries
    # `ExecStartPre=.../alembic upgrade head`, so *restarting the
    # service* applies whatever migrations are in the tree -- systemd
    # would walk straight through a gate that only constrained the
    # agent. So when the gate is shut, the deploy refuses code that has
    # migrations waiting, before anything is backed up, prepared or
    # restarted. That is also the honest position: shipping code that
    # needs a migration without the migration is broken anyway.
    if not migration_allowed:
        pending = _alembic_pending(repo)
        if pending is not False:
            unknown = pending is None
            return _fail(
                store,
                request,
                steps,
                error=(
                    f"migrations are not allowed for this run ({gate_reason}), and "
                    + (
                        "whether this commit has migrations waiting could not be "
                        "determined (alembic is present but its revision could not "
                        "be read -- the venv may not exist yet). Failing closed"
                        if unknown
                        # Deliberately not "migrations are waiting": the
                        # revisions differing is all that is known, and
                        # on a rollback it is the database that is ahead.
                        else "this commit's migration head does not match the "
                        "database's revision"
                    )
                    + ". The service unit runs `alembic upgrade head` on start, so "
                    "restarting would apply them anyway -- the deploy stopped "
                    "instead. Nothing was restarted. Approve the ref override with "
                    "migrations explicitly, or deploy origin/main."
                ),
                service_state=_observe_service(target, steps, restarted=False)[0],
                deployed_sha=pinned.sha,
                previous_sha=live_sha_before or pinned.previous_sha,
                pinned=pinned,
                migration_allowed=False,
                services=list(target.services),
            )
        steps.record("migration-pending-check", True, "no unapplied migrations in this commit")

    # ── 3. backup, before anything can touch state ───────────────
    backup_detail: str | None = None
    if target.backup_script is not None:
        # Deliberately the *live* slot's script, not the one being
        # deployed. The backup is the safety net for the code that is
        # about to run; taking it with that same unverified code is
        # backwards.
        backup_home = slots.current_path if slots else target.repo_path
        script = backup_home / target.backup_script
        if not script.exists():
            return _fail(
                store,
                request,
                steps,
                error=(
                    f"{target.name} declares a backup script at {target.backup_script} "
                    "and it is not there. Refusing to deploy: the snapshot is the only "
                    "thing standing between a bad migration and restoring from a "
                    "day-old dump. Nothing was changed except the pinned tree."
                ),
                service_state=_observe_service(target, steps, restarted=False)[0],
                deployed_sha=pinned.sha,
                previous_sha=live_sha_before or pinned.previous_sha,
                pinned=pinned,
                services=list(target.services),
            )
        ok, detail = _run_backup(script, backup_home)
        steps.record("backup", ok, detail)
        if not ok:
            return _fail(
                store,
                request,
                steps,
                error=f"the backup failed, so the deploy stopped before the agent ran: {detail}",
                service_state=_observe_service(target, steps, restarted=False)[0],
                deployed_sha=pinned.sha,
                previous_sha=live_sha_before or pinned.previous_sha,
                pinned=pinned,
                services=list(target.services),
            )
        backup_detail = detail
    else:
        steps.record("backup", True, "target declares no backup script")

    # ── 4. the agent prepares the code ───────────────────────────
    scratch = store.root / "runs" / request.request_id
    # The agent is pointed at the directory being prepared. For a
    # release target that is the standby, so its sandbox cannot write to
    # what is currently serving -- the confinement and the layout agree.
    work_target = replace(target, repo_path=work)
    brief = agent_mod.render_prepare_brief(
        target=work_target,
        sha=pinned.sha,
        ref=pinned.ref,
        default_ref=DEPLOY_REF,
        migration_allowed=migration_allowed,
        migration_block_reason=gate_reason,
        backup_path=backup_detail,
        stable_path=str(target.repo_path) if slots else None,
    )
    # A rollback onto a slot that is already at that commit needs no
    # preparation: that directory was serving this exact code until the
    # deploy being undone replaced it, venv and all. Running the agent
    # again would cost minutes and could only change something.
    if request.is_rollback and not pinned.changed:
        outcome = agent_mod.AgentOutcome(
            ok=True,
            summary=(
                f"skipped preparation: {work.name} is already at {pinned.sha[:12]}, "
                "which it was serving until the deploy being undone replaced it"
            ),
        )
    else:
        outcome = agent_mod.run_agent(
            target=work_target,
            scratch=scratch,
            unit=f"magickit-deploy-agent-{request.request_id}",
            brief=brief,
            migration_allowed=migration_allowed,
        )

    steps.record(
        "agent-prepare",
        outcome.ok,
        outcome.summary or outcome.error or "",
    )
    for step in outcome.steps:
        steps.record(
            f"agent:{step.get('name', '?')}",
            bool(step.get("ok")),
            str(step.get("detail", "")),
        )

    # ── 5. did a migration happen that was not allowed? ──────────
    revision_after = _alembic_revision(repo)
    migration_applied = _migration_applied(revision_before, revision_after, outcome)
    if migration_applied and not migration_allowed:
        return _fail(
            store,
            request,
            steps,
            error=(
                "a migration was applied while the migration gate was shut "
                f"({revision_before} -> {revision_after}). The service was NOT "
                "restarted. This is a containment failure, not a deploy failure: "
                "check the alembic history against origin/main before doing "
                "anything else."
            ),
            service_state=_observe_service(target, steps, restarted=False)[0],
            deployed_sha=pinned.sha,
            previous_sha=live_sha_before or pinned.previous_sha,
            pinned=pinned,
            services=list(target.services),
            outcome=outcome,
            migration_allowed=migration_allowed,
            migration_applied=True,
        )

    if not outcome.ok:
        state, health_ok, health_detail = _observe_service(target, steps, restarted=False)
        error = outcome.error or "the agent did not report success"
        if outcome.undetermined:
            error = (
                "the agent could not determine this repository's deploy procedure "
                f"and stopped without acting: {error}"
            )
        return _fail(
            store,
            request,
            steps,
            error=error,
            service_state=state,
            health_ok=health_ok,
            health_detail=health_detail,
            deployed_sha=pinned.sha,
            previous_sha=live_sha_before or pinned.previous_sha,
            pinned=pinned,
            services=list(target.services),
            outcome=outcome,
            migration_allowed=migration_allowed,
            migration_applied=migration_applied,
        )

    # ── 5b. switch (only now does the deploy become real) ────────
    #
    # Last, and after the agent has reported success. Everything before
    # this point happened in a directory nothing was serving, so a
    # refusal anywhere above leaves the live release exactly as it was
    # and there is nothing to undo -- which is why this layout needs no
    # automatic rollback to be safe.
    if slots:
        try:
            releases.switch(slots.root, slots.standby)
        except (releases.ReleaseLayoutError, OSError) as exc:
            return _fail(
                store,
                request,
                steps,
                error=(
                    f"the release was prepared but the switch to {slots.standby} "
                    f"failed: {exc}. The service was NOT restarted and is still "
                    f"serving {slots.current}."
                ),
                service_state=_observe_service(target, steps, restarted=False)[0],
                deployed_sha=_safe_head(target.repo_path),
                previous_sha=live_sha_before or pinned.previous_sha,
                pinned=pinned,
                outcome=outcome,
                migration_allowed=migration_allowed,
                migration_applied=migration_applied,
                services=list(target.services),
            )
        steps.record("switch", True, f"{slots.current} -> {slots.standby}")

    # ── 6. restart (the runner's step) ───────────────────────────
    if target.pre_restart_script is not None:
        # Advisory: recorded, never stops the deploy (registry docstring).
        pre_ok, pre_detail = _run_hook(
            target.repo_path / target.pre_restart_script,
            target.repo_path,
            timeout_s=PRE_RESTART_TIMEOUT_S,
            env={"MAGICKIT_DEPLOY_REQUEST_ID": request.request_id},
        )
        steps.record("pre-restart", pre_ok, pre_detail)
    # Microsecond precision, not the audit's seconds: the post-restart hook
    # tells runs of the old process from runs of the new one by these.
    restart_started_at = datetime.now(UTC).isoformat()
    restart_ok, restart_detail = _restart(target)
    restart_finished_at = datetime.now(UTC).isoformat()
    steps.record("restart", restart_ok, restart_detail)

    # ── 7. verify ────────────────────────────────────────────────
    state, health_ok, health_detail = _observe_service(target, steps, restarted=restart_ok)
    # Read through the path systemd uses, not through the slot we
    # prepared: for a release target that verifies the switch took
    # effect as well as the pin.
    deployed_sha = _safe_head(target.repo_path)

    # A unit that could not be confirmed `active` at verify time fails the
    # deploy, whatever HTTP health said (with several units, health_url
    # speaks for one of them; with none, it never ran). `succeeded` beside
    # `service_state=down` would hide exactly the stopped side unit the
    # multi-unit target exists to catch. Single-unit targets follow the same
    # rule, so a failed deploy also skips post_restart_script and gets the
    # diagnosis. Pinned by tests/unit/test_deploy_runner.py::
    # test_every_inactive_unit_is_named_and_every_unit_is_asked and
    # test_a_single_unit_target_that_is_not_active_fails_skips_post_hook_and_is_diagnosed
    ok = (
        restart_ok
        and state != SERVICE_DOWN
        and (health_ok is not False)
        and deployed_sha == pinned.sha
    )
    post_restart_error: str | None = None
    if ok and target.post_restart_script is not None:
        # ── 7b. post-restart (part of the deploy) ────────────────
        post_ok, post_detail = _run_hook(
            target.repo_path / target.post_restart_script,
            target.repo_path,
            timeout_s=POST_RESTART_TIMEOUT_S,
            env={
                "MAGICKIT_DEPLOY_REQUEST_ID": request.request_id,
                "MAGICKIT_DEPLOY_RESTART_STARTED_AT": restart_started_at,
                "MAGICKIT_DEPLOY_RESTART_FINISHED_AT": restart_finished_at,
            },
        )
        steps.record("post-restart", post_ok, post_detail)
        if not post_ok:
            ok = False
            post_restart_error = (
                f"the service restarted on {deployed_sha} and is healthy, but the post-restart "
                f"step ({target.post_restart_script}) failed: {post_detail}"
            )
    diagnosis = ""
    if not ok and post_restart_error is None:
        diagnosis = _diagnose(
            store,
            request,
            target,
            pinned.sha,
            observed=(
                f"restart: {'ok' if restart_ok else 'FAILED'} ({restart_detail}); "
                f"health: {health_detail}; "
                f"tree is on {deployed_sha}, expected {pinned.sha}"
            ),
        )

    result = DeployResult(
        request_id=request.request_id,
        target=request.target,
        ok=ok,
        status=STATUS_SUCCEEDED if ok else STATUS_FAILED,
        ref=pinned.ref,
        is_default_ref=request.is_default_ref,
        requested_sha=pinned.sha,
        deployed_sha=deployed_sha,
        previous_sha=live_sha_before or pinned.previous_sha,
        migration_allowed=migration_allowed,
        migration_applied=migration_applied,
        service_state=state,
        services=list(target.services),
        health_ok=health_ok,
        health_detail=health_detail,
        steps=steps.as_dicts(),
        agent_summary=outcome.summary,
        agent_denials=outcome.denials,
        diagnosis=diagnosis,
        error=None
        if ok
        else (
            post_restart_error
            or _terminal_error(restart_ok, health_ok, deployed_sha, pinned.sha, state)
        ),
        started_at=request.started_at,
        finished_at=utcnow(),
    )
    return _finish(store, request, result)


# ── the migration gate ───────────────────────────────────────────


def _migration_gate(repo: Path, request: DeployRequest, sha: str) -> tuple[bool, str]:
    """R-2: may this run apply migrations, and why (not)?

    Two conditions, both required. The tree has to be on exactly what
    ``origin/main`` points at -- a migration applied from anywhere else
    forks the revision graph, and the next legitimate deploy inherits
    the fork with no way back except a restore, which throws away
    everything written since. And if a human overrode the ref, they have
    to have said separately that migrations are still in scope: the
    override says "deploy this code", which is recoverable, not "write
    to the database from an unmerged branch", which is not.
    """
    if not pin_mod.matches_remote_main(repo, sha, default_ref=DEPLOY_REF):
        return False, (
            f"the tree is on {sha[:12]}, which is not what {DEPLOY_REF} points at"
        )
    if request.is_rollback:
        return False, (
            f"this is a rollback to {request.rollback_to_sha[:12]}; going back to "
            "older code never means writing to the database"
        )
    if not request.is_default_ref and not request.override_allows_migration:
        return False, (
            f"ref override to {request.override_ref!r} was approved, but migrations "
            "were not separately approved for it"
        )
    return True, f"the tree is exactly {DEPLOY_REF}"


def _run_alembic(repo: Path, *args: str) -> str | None:
    """Run a read-only alembic command, or ``None`` if not applicable."""
    if not (repo / "alembic.ini").exists():
        return None
    alembic = repo / ".venv" / "bin" / "alembic"
    if not alembic.exists():
        return None
    try:
        proc = subprocess.run(
            [str(alembic), *args],
            cwd=repo,
            capture_output=True,
            text=True,
            timeout=120,
        )
    except (OSError, subprocess.TimeoutExpired) as exc:
        logger.warning("Could not run alembic", repo=str(repo), args=args, error=str(exc))
        return None
    if proc.returncode != 0:
        return None
    lines = [ln.strip() for ln in (proc.stdout or "").splitlines() if ln.strip()]
    return lines[-1] if lines else None


def _alembic_revision(repo: Path) -> str | None:
    """The DB's current migration revision, or ``None`` if not applicable.

    Read before and after the agent phase so that "a migration happened"
    is something the runner *observes* rather than something it trusts
    the agent to have declared. That is what makes the blocked case
    enforceable rather than merely requested.
    """
    return _run_alembic(repo, "current")


def _alembic_id(line: str | None) -> str | None:
    """The revision id out of an alembic line like ``0006 (head)``."""
    if not line:
        return None
    token = line.split()[0].strip()
    return token or None


def _has_alembic(repo: Path) -> bool:
    return (repo / "alembic.ini").exists()


def _alembic_pending(repo: Path) -> bool | None:
    """Does this commit carry migrations the database has not applied?

    Three answers, not two, because two conflated the case that matters:

    - ``False`` -- this target has no alembic at all, or nothing is
      waiting. Safe to deploy behind a shut gate.
    - ``True``  -- migrations are waiting.
    - ``None``  -- there *is* an alembic here and the revision could not
      be read. **Unknown, and the caller fails closed.**

    The old version returned ``None`` for all three and the caller read
    it as "not proven pending". That opened the hole this check exists
    to close: the ``.venv`` is created by the agent's ``uv sync``, which
    runs *after* this check, so a target without one yet answered
    "unknown" and was let through -- and then the runner's own restart
    applied every waiting migration via ``ExecStartPre``.
    """
    if not _has_alembic(repo):
        return False
    current = _alembic_id(_alembic_revision(repo))
    head = _alembic_id(_run_alembic(repo, "heads"))
    if current is None or head is None:
        return None
    return current != head


def _migration_applied(before: str | None, after: str | None, outcome) -> bool | None:
    if before is None and after is None:
        # No alembic here at all; fall back to what the agent said,
        # which for a repo without migrations should be false or null.
        return outcome.migration_applied
    if before is None or after is None:
        # One side unreadable. Comparing them would call "unreadable ->
        # 0006" a migration and abort a healthy deploy with a false
        # containment failure, which is exactly what happened when the
        # venv was created during the run.
        return None
    return before != after


# ── privileged and observational steps ───────────────────────────


def _run_backup(script: Path, repo: Path) -> tuple[bool, str]:
    try:
        proc = subprocess.run(
            ["/bin/bash", str(script)],
            cwd=repo,
            capture_output=True,
            text=True,
            timeout=BACKUP_TIMEOUT_S,
        )
    except (OSError, subprocess.TimeoutExpired) as exc:
        return False, f"backup script did not complete: {exc}"
    output = ((proc.stdout or "") + (proc.stderr or "")).strip()
    if proc.returncode != 0:
        return False, f"exit {proc.returncode}: {output[-600:]}"
    return True, output.splitlines()[-1][:400] if output else "ok"


def _run_hook(
    script: Path, repo: Path, *, timeout_s: float, env: dict[str, str]
) -> tuple[bool, str]:
    """Run a target's pre/post-restart script. ``(ok, last lines of output)``.

    A missing script is a failure, not a skip: the registry names it, so
    its absence means the release being deployed is not the one the
    registry was written for.
    """
    if not script.exists():
        return False, f"{script} is declared by the registry and is not there"
    try:
        proc = subprocess.run(
            ["/bin/bash", str(script)],
            cwd=repo,
            capture_output=True,
            text=True,
            timeout=timeout_s,
            env={**os.environ, **env},
        )
    except (OSError, subprocess.TimeoutExpired) as exc:
        return False, f"{script.name} did not complete: {exc}"
    output = ((proc.stdout or "") + (proc.stderr or "")).strip()
    tail = "\n".join(output.splitlines()[-6:])[-1200:] if output else ""
    if proc.returncode != 0:
        return False, f"exit {proc.returncode}: {tail}"
    return True, tail or "ok"


def _restart(target: DeployTarget) -> tuple[bool, str]:
    details = []
    for unit in target.services:
        try:
            proc = subprocess.run(
                ["sudo", "-n", "systemctl", "restart", unit],
                capture_output=True,
                text=True,
                timeout=RESTART_TIMEOUT_S,
            )
        except (OSError, subprocess.TimeoutExpired) as exc:
            return False, f"{unit}: restart did not complete ({exc})"
        if proc.returncode != 0:
            return False, f"{unit}: exit {proc.returncode}: {(proc.stderr or '').strip()[:400]}"
        details.append(f"{unit}: restarted")
    return True, "; ".join(details)


def _is_active(unit: str) -> bool:
    try:
        proc = subprocess.run(
            ["systemctl", "is-active", unit], capture_output=True, text=True, timeout=30
        )
    except (OSError, subprocess.TimeoutExpired):
        return False
    return (proc.stdout or "").strip() == "active"


def _observe_service(
    target: DeployTarget, steps: _Steps, *, restarted: bool
) -> tuple[str, bool | None, str]:
    """What is serving right now, and is it answering (R-7).

    The distinction that matters to whoever reads this at 2am is not
    "did the deploy succeed" but "is anything up". A failed deploy that
    never restarted leaves the previous process running -- note the
    working tree is nevertheless already on the new commit, because on
    this host the tree *is* production, so templates and other files
    read at request time have already changed while Python has not.
    """
    health_ok: bool | None = None
    health_detail = "target declares no health endpoint"
    if target.health_url:
        health_ok, health_detail = _poll_health(
            target.health_url,
            grace_s=target.health_grace_s if restarted else 0.0,
        )

    # Read `is-active` *after* the health poll, not before it. A unit
    # with Restart=on-failure is `activating` for the first moments after
    # `systemctl restart` returns, so sampling first and polling second
    # produced results that said `down` and `ok: true` at once.
    #
    # Every unit is asked once -- no `all()` short-circuit -- so the names
    # of *all* the inactive units land in health_detail (and from there in
    # the verify step, the result and the diagnosis brief). Recording only
    # the first would let "main down" read as "principal up" when the
    # principal was never asked. Pinned by tests/unit/test_deploy_runner.py::
    # test_every_inactive_unit_is_named_and_every_unit_is_asked
    inactive = [unit for unit in target.services if not _is_active(unit)]
    if inactive:
        health_detail += f"; inactive units: {', '.join(inactive)}"

    if inactive:
        state = SERVICE_DOWN
    elif not restarted:
        state = SERVICE_UP_PREVIOUS
        health_detail += (
            " -- note the working tree is already on the new commit, so any file "
            "read per-request (templates, static assets) is new while the running "
            "Python is not"
        )
    elif health_ok is True:
        state = SERVICE_UP_NEW
    else:
        state = SERVICE_UP_UNKNOWN_VERSION

    steps.record(
        "verify",
        state in (SERVICE_UP_NEW, SERVICE_UP_PREVIOUS),
        f"{state}: {health_detail}",
    )
    return state, health_ok, health_detail


def _poll_health(url: str, *, grace_s: float) -> tuple[bool, str]:
    """Ask for the status line and nothing else.

    ``httpx.get`` reads the body, and two of the targets answer on an
    MCP SSE mount whose body never ends -- measured: a plain GET against
    cognilens and prismind times out every time while the service is
    perfectly healthy, so the deploy would have declared a working
    service dead. Streaming and looking only at the status code works
    for both kinds of endpoint.

    The per-attempt timeout is generous because lexora's /health is
    documented to stall for 20-30s; a tighter one would turn a slow
    answer into a failed deploy.
    """
    deadline = time.monotonic() + max(grace_s, 0.0)
    last = ""
    while True:
        try:
            with httpx.stream("GET", url, timeout=HEALTH_REQUEST_TIMEOUT_S) as response:
                if response.status_code < 400:
                    return True, f"{url} -> {response.status_code}"
                last = f"{url} -> {response.status_code}"
        except httpx.HTTPError as exc:
            last = f"{url} -> {type(exc).__name__}: {exc}"
        if time.monotonic() >= deadline:
            return False, last
        time.sleep(HEALTH_POLL_INTERVAL_S)


def _safe_head(repo: Path) -> str | None:
    try:
        return pin_mod.head_sha(repo)
    except pin_mod.PinRefusedError:
        return None


def _diagnose(
    store: DeployStore,
    request: DeployRequest,
    target: DeployTarget,
    sha: str,
    *,
    observed: str,
) -> str:
    """Ask a read-only agent what went wrong. Advisory only."""
    try:
        outcome = agent_mod.run_agent(
            target=target,
            scratch=store.root / "runs" / request.request_id,
            unit=f"magickit-deploy-diagnose-{request.request_id}",
            brief=agent_mod.render_diagnose_brief(target=target, sha=sha, observed=observed),
            migration_allowed=False,
            read_only=True,
            timeout_s=min(agent_mod.AGENT_TIMEOUT_S, 420.0),
        )
    except Exception as exc:  # diagnosis must never mask the real failure
        logger.warning("Diagnosis agent failed", error=str(exc))
        return ""
    return outcome.summary or (outcome.error or "")


def _terminal_error(
    restart_ok: bool,
    health_ok: bool | None,
    deployed_sha: str | None,
    wanted_sha: str,
    service_state: str | None = None,
) -> str:
    if not restart_ok:
        return "the restart failed; see the restart step"
    if deployed_sha != wanted_sha:
        return (
            f"the tree is on {deployed_sha} but {wanted_sha} was approved; "
            "something moved it during the deploy"
        )
    if service_state == SERVICE_DOWN:
        # Observation only: no claim about HTTP health (it may not have run,
        # health_ok=None) and no unit names (they are in health_detail).
        return (
            "at verify time, not every unit of the target could be confirmed "
            "active; see health_detail for which"
        )
    return "the service restarted but did not become healthy within its grace period"


# ── persistence ──────────────────────────────────────────────────


def _fail(
    store: DeployStore,
    request: DeployRequest,
    steps: _Steps,
    *,
    error: str,
    service_state: str,
    health_ok: bool | None = None,
    health_detail: str = "",
    deployed_sha: str | None = None,
    previous_sha: str | None = None,
    pinned=None,
    outcome=None,
    migration_allowed: bool = False,
    migration_applied: bool | None = None,
    services: list[str] | None = None,
) -> DeployResult:
    result = DeployResult(
        request_id=request.request_id,
        target=request.target,
        ok=False,
        status=STATUS_FAILED,
        ref=pinned.ref if pinned else request.ref,
        is_default_ref=request.is_default_ref,
        requested_sha=pinned.sha if pinned else None,
        deployed_sha=deployed_sha,
        previous_sha=previous_sha,
        migration_allowed=migration_allowed,
        migration_applied=migration_applied,
        service_state=service_state,
        # R-7's 2am reader is told the service is down; they need the
        # unit name to act on, and an empty list was the one field that
        # withheld it.
        services=services or [],
        health_ok=health_ok,
        health_detail=health_detail,
        steps=steps.as_dicts(),
        agent_summary=outcome.summary if outcome else "",
        agent_denials=outcome.denials if outcome else [],
        error=error,
        started_at=request.started_at,
        finished_at=utcnow(),
    )
    return _finish(store, request, result)


def _finish(store: DeployStore, request: DeployRequest, result: DeployResult) -> DeployResult:
    request.status = result.status
    request.finished_at = result.finished_at
    request.result = result.to_dict()
    store.save(request)
    store.audit(
        "finished",
        request_id=request.request_id,
        target=request.target,
        ok=result.ok,
        status=result.status,
        ref=result.ref,
        deployed_sha=result.deployed_sha,
        previous_sha=result.previous_sha,
        service_state=result.service_state,
        health_ok=result.health_ok,
        migration_applied=result.migration_applied,
        agent_denials=result.agent_denials,
        error=result.error,
    )
    logger.info(
        "Deploy finished",
        request_id=request.request_id,
        target=request.target,
        ok=result.ok,
        service_state=result.service_state,
    )
    return result


def main(argv: list[str] | None = None) -> int:
    args = list(sys.argv[1:] if argv is None else argv)
    if len(args) != 1:
        print("usage: python -m magickit.deploy.runner <request_id>", file=sys.stderr)
        return 2
    result = run(args[0])
    print(result.status)
    return 0 if result.ok else 1


if __name__ == "__main__":
    raise SystemExit(main())
